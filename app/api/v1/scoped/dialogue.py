from fastapi import APIRouter, Depends, Header

from app.schemas.scoped import (
    ScopedAgentRequest,
    ScopedAgentResponse,
    ScopedChatRequest,
    ScopedChatResponse,
    ScopedVoiceAgentRequest,
)
from app.scoped.identity import Principal, require_permission

from .execution import execute, register_directive, response_base

router = APIRouter()


@router.post("/agent/step", response_model=ScopedAgentResponse)
def agent_step(request: ScopedAgentRequest, principal: Principal = Depends(require_permission("npc:use")),
               x_aesir_dialogue_presentation: str | None = Header(default=None)):
    return execute(request, principal, "agent-step",
                    lambda scope: agent_result(scope, request, request.text, x_aesir_dialogue_presentation == "1"))


def agent_result(scope, request, text, include_presentation=False):
    from app.schemas.agent_step import AgentStepRequest
    from app.services.agency.agent_service import agent_step as legacy_step

    legacy = AgentStepRequest(request_id=request.request_id, companion_id=request.companion_id,
                              world_context=request.world_context, text=text,
                              session_id=str(request.session_id))
    if isinstance(request, ScopedVoiceAgentRequest):
        result = legacy_step(legacy, voice_command=True)
    else:
        result = legacy_step(legacy)
    output = result.model_dump(mode="json", exclude={"protocol_version", "companion_id"})
    if include_presentation and result.presentation is not None:
        output["presentation"] = result.presentation.model_dump(mode="json")
    directive = register_directive(scope, request, output.pop("directive"))
    return {**output, **response_base(scope, request.request_id, request.world_context), "directive": directive}


@router.post("/companion/chat", response_model=ScopedChatResponse)
def chat(request: ScopedChatRequest, principal: Principal = Depends(require_permission("npc:use"))):
    return execute(request, principal, "chat", lambda scope: chat_result(scope, request, request.text))


def chat_result(scope, request, text):
    from app.schemas.companion_dialogue import CompanionDialogueRequest
    from app.services.companion.dialogue_service import create_dialogue_reply

    message = CompanionDialogueRequest(
        companion_id=request.companion_id,
        text=text,
        game_state=request.game_state,
        session_id=str(request.session_id),
        world_context=request.world_context,
    )
    output = create_dialogue_reply(message).model_dump(mode="json", exclude={"protocol_version", "companion_id"})
    return {**output, **response_base(scope, request.request_id, request.world_context)}
