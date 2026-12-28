import hashlib
import json
from dataclasses import dataclass
from threading import BoundedSemaphore
from uuid import uuid4

from fastapi import APIRouter, Depends, File, Form, UploadFile

from app.config import get_settings
from app.persistence.auth import reserve_guest_asr_quota, use_principal, validate_principal
from app.schemas.scoped import (
    ScopedAgentResponse,
    ScopedTranscriptionResponse,
    ScopedVoiceAgentRequest,
    ScopedVoiceChatRequest,
    ScopedVoiceChatResponse,
)
from app.scoped.errors import PreGenerationError, ScopeError
from app.scoped.identity import Principal, require_permission, resolve_npc_scope
from app.scoped.storage import commit_guard
from app.services.transcribers.base import AudioValidationError, TranscriptionError, validate_pcm_wav
from app.services.transcribers.factory import get_transcriber

from .dialogue import agent_result, chat_result
from .execution import execute, response_base

router = APIRouter()


@router.post("/agent/step/voice", response_model=ScopedAgentResponse)
def voice_agent_step(
    metadata: str = Form(..., description="UTF-8 JSON: v0.4 agent/step body without text"),
    audio: UploadFile = File(..., description="16 kHz mono PCM16 WAV"),
    principal: Principal = Depends(require_permission("npc:use")),
):
    """Turn one recorded command into a standard UE agent response, without a chat turn."""
    from pydantic import ValidationError

    if "guest:alice" in principal.permissions:
        raise ScopeError(403, "PERMISSION_DENIED", "Voice input is unavailable for guests.")
    audio_bytes = _read_audio(audio)
    fields = _parse_form_json(metadata, "metadata")
    if not isinstance(fields, dict) or "audio_sha256" in fields:
        raise ScopeError(422, "INVALID_SCOPE_OR_TIMING", "Invalid voice command metadata")
    try:
        request = ScopedVoiceAgentRequest.model_validate({
            **fields, "audio_sha256": hashlib.sha256(audio_bytes).hexdigest(),
        })
    except ValidationError as error:
        raise ScopeError(422, "INVALID_SCOPE_OR_TIMING", "Invalid voice command metadata") from error

    def run(scope):
        # A fixed test transcript must never authorize gameplay.
        text = _transcribe(audio_bytes, reject_mock=True)
        with commit_guard(scope):
            pass  # The binding or encounter may have changed during recognition.
        return agent_result(scope, request, text)

    return execute(request, principal, "agent-step", run)


@dataclass(frozen=True)
class _VoiceUpload:
    request: ScopedVoiceChatRequest
    principal: Principal
    audio: bytes


def _voice_upload(
    audio: UploadFile = File(..., description="WAV/PCM audio supplied by the game client"),
    metadata: str | None = Form(None, max_length=4096),
    protocol_version: str | None = Form(None),
    request_id: str | None = Form(default=None),
    save_id: str | None = Form(None),
    service_instance_id: str | None = Form(None),
    companion_id: str | None = Form(None),
    run_id: str | None = Form(None),
    run_binding_id: str | None = Form(None),
    memory_epoch: str | None = Form(None),
    session_id: str | None = Form(default=None),
    encounter_id: str | None = Form(default=None),
    game_state: str | None = Form(None),
    timing: str | None = Form(None, description="JSON encoded TimingInput"),
    world_context_json: str | None = Form(default=None),
    principal: Principal = Depends(require_permission("npc:use")),
) -> _VoiceUpload:
    # V sends a single metadata part. Keep flat form fields for existing clients.
    guest = "guest:alice" in principal.permissions
    if guest and get_settings().asr_backend != "faster_whisper":
        raise ScopeError(403, "PERMISSION_DENIED", "Guest speech requires local ASR.")
    if metadata is not None:
        if any(v is not None for v in (protocol_version, request_id, save_id, service_instance_id,
                companion_id, run_id, run_binding_id, memory_epoch, session_id, encounter_id,
                game_state, timing, world_context_json)):
            raise ScopeError(422, "INVALID_SCOPE_OR_TIMING", "Mixed voice request formats")
        request_data = _parse_form_json(metadata, "metadata")
        allowed = {"protocol_version", "request_id", "save_id", "service_instance_id", "companion_id",
                   "run_id", "run_binding_id", "memory_epoch", "session_id", "encounter_id", "timing"}
        if (not isinstance(request_data, dict) or request_data.keys() - allowed
                or request_data.get("protocol_version") != "0.4" or not request_data.get("request_id")):
            raise ScopeError(422, "INVALID_SCOPE_OR_TIMING", "Invalid voice metadata")
        request_data["text"] = "voice_pending"
    else:
        if protocol_version not in (None, "0.4") or timing is None:
            raise ScopeError(422, "INVALID_SCOPE_OR_TIMING", "Expected scoped v0.4 voice timing")
        request_data = {
            "protocol_version": "0.4", "request_id": request_id or str(uuid4()),
            "save_id": save_id, "service_instance_id": service_instance_id, "companion_id": companion_id,
            "run_id": run_id, "run_binding_id": run_binding_id, "memory_epoch": memory_epoch,
            "session_id": session_id, "encounter_id": encounter_id, "timing": _parse_form_json(timing, "timing"),
            "text": "voice_pending", "game_state": game_state or "exploration",
            "world_context": _parse_form_json(world_context_json, "world_context") if world_context_json else None,
        }
    # Bound the read before creating the in-memory Base64 payload for a provider.
    audio_bytes = _read_audio(audio, guest=guest)
    request_data["audio_sha256"] = hashlib.sha256(audio_bytes).hexdigest()
    try:
        request = ScopedVoiceChatRequest.model_validate(request_data)
    except Exception as error:
        raise ScopeError(422, "INVALID_SCOPE_OR_TIMING", "Invalid scoped voice request") from error

    # Resolve ownership and current credential before reading audio into ASR.
    npc = resolve_npc_scope(principal, request.save_id, request.companion_id)
    with use_principal(principal):
        validate_principal(principal, npc)
    return _VoiceUpload(request, principal, audio_bytes)


@router.post("/speech/transcribe", response_model=ScopedTranscriptionResponse)
def transcribe_speech(upload: _VoiceUpload = Depends(_voice_upload)):
    """Return the transcript for review before a separate agent/step request."""
    return _run_voice(upload, transcribe_only=True)


@router.post("/companion/chat/voice", response_model=ScopedVoiceChatResponse)
def voice_chat(upload: _VoiceUpload = Depends(_voice_upload)):
    if "guest:alice" in upload.principal.permissions:
        raise ScopeError(403, "PERMISSION_DENIED", "Guests can transcribe only.")
    return _run_voice(upload, transcribe_only=False)


def _read_audio(audio: UploadFile, *, guest: bool = False) -> bytes:
    limit = get_settings().asr_max_audio_bytes
    if guest:
        limit = min(limit, 44 + 12 * 16000 * 2)
    data = audio.file.read(limit + 1)
    if len(data) > limit:
        raise ScopeError(413, "AUDIO_TOO_LARGE", "Audio exceeds the configured byte limit")
    return data


# One CPU decoder per worker. Do not queue expensive work beyond the UE deadline.
_local_decoder = BoundedSemaphore(1)


def _transcribe(audio_bytes: bytes, *, reject_mock: bool = False, guest=None) -> str:
    from app.services.transcribers.mock import MockASRTranscriber

    try:
        backend = get_transcriber()
        if reject_mock and isinstance(backend, MockASRTranscriber):
            raise TranscriptionError("Voice commands require a real ASR backend")
        if get_settings().asr_backend == "faster_whisper":
            if not _local_decoder.acquire(blocking=False):
                raise ScopeError(429, "ASR_BUSY", "Local recognizer is busy")
            try:
                if guest is not None:
                    validate_pcm_wav(audio_bytes, max_bytes=384044, max_seconds=12)
                    reserve_guest_asr_quota(guest)
                text = backend.transcribe(audio_bytes)
            finally:
                _local_decoder.release()
        else:
            text = backend.transcribe(audio_bytes)
    except AudioValidationError as error:
        raise ScopeError(error.status_code, error.code, str(error)) from error
    except TranscriptionError as error:
        raise PreGenerationError(502, "ASR_UNAVAILABLE", "Speech transcription is unavailable") from error
    if not text.strip():
        raise ScopeError(422, "ASR_EMPTY", "No speech content was recognized")
    if len(text) > 500:
        raise ScopeError(422, "ASR_TEXT_TOO_LONG", "Please send a shorter recording")
    return text


def _run_voice(upload: _VoiceUpload, *, transcribe_only: bool):
    request, principal, audio_bytes = upload.request, upload.principal, upload.audio
    if transcribe_only:
        # Share chat quotas and scheduling, but never replay a chat as a transcript.
        request = request.model_copy(update={"text": "transcribe_only"})

    def run(scope):
        # Scope, binding, epoch, quota and idempotency are checked before a paid ASR call.
        guest = principal if "guest:alice" in principal.permissions else None
        text = _transcribe(audio_bytes, guest=guest)
        if transcribe_only:
            return {**response_base(scope, request.request_id, request.world_context),
                    "transcribed_text": text}
        return {**chat_result(scope, request, text), "transcribed_text": text}

    return execute(request, principal, "chat", run)


def _parse_form_json(raw: str, field: str):
    try:
        return json.loads(raw)
    except (TypeError, json.JSONDecodeError) as error:
        raise ScopeError(422, "INVALID_SCOPE_OR_TIMING", f"Invalid {field} JSON") from error
