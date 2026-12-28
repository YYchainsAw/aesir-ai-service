import re
from dataclasses import dataclass
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from app.config import get_settings
from app.persistence.auth import reserve_request_quota, use_principal, validate_principal
from app.persistence.database import database_enabled, read_document, write_document
from app.schemas.scoped import (
    BindRunRequest,
    EncounterControlRequest,
    EndRunRequest,
    ScopedContextResponse,
    ScopedControlResponse,
)
from app.scoped.context import safe_segment
from app.scoped.errors import ScopeError
from app.scoped.identity import Principal, require_permission, resolve_npc_scope
from app.scoped.runtime import get_runtime
from app.scoped.storage import memory_epoch

router = APIRouter()


@router.post("/guest/bootstrap", include_in_schema=False)
def guest_bootstrap(request: Request):
    from app.persistence.auth import bootstrap_guest

    # Only use the ASGI peer. The trusted local reverse proxy sets the forwarding chain.
    auth = request.headers.get("authorization", "")
    if (request.query_params or request.headers.get("content-length", "0") != "0"
            or request.headers.get("transfer-encoding") or not request.client
            or not re.fullmatch(r"AesirInstall [A-Fa-f0-9]{64}", auth)):
        raise ScopeError(400, "INVALID_INSTALLATION", "An installation credential is required.")
    result = bootstrap_guest(bytes.fromhex(auth.split()[1]), request.client.host)
    return JSONResponse(result, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


@dataclass(frozen=True)
class _SaveScope:
    game_id: str
    player_id: UUID
    save_id: UUID

    @property
    def key(self):
        return self.game_id, str(self.player_id), str(self.save_id)

    def as_dict(self):
        return dict(zip(("game_id", "player_id", "save_id"), self.key))


def _save(principal, save_id):
    if save_id not in principal.save_ids:
        raise ScopeError(403, "SCOPE_FORBIDDEN", "The save is not owned by this player")
    try:
        game_id = safe_segment(get_settings().game_id)
    except ValueError as error:
        raise ScopeError(503, "STATE_UNAVAILABLE", "Invalid configured game identity") from error
    return _SaveScope(game_id, principal.player_id, save_id)


@router.get("/context", response_model=ScopedContextResponse)
def context(save_id: UUID, companion_id: str, principal: Principal = Depends(require_permission("npc:use"))):
    npc = resolve_npc_scope(principal, save_id, companion_id)
    with use_principal(principal), get_runtime().lock:
        validate_principal(principal, npc)
        return {"protocol_version": "0.4", "scope": npc.as_dict(),
                **get_runtime().context(npc), "memory_epoch": memory_epoch(npc)}


@router.post("/runs/bind", response_model=ScopedControlResponse)
def bind_run(request: BindRunRequest, principal: Principal = Depends(require_permission("npc:use"))):
    scope = _save(principal, request.save_id)
    with use_principal(principal), get_runtime().lock:
        validate_principal(principal, scope)
        reserve_request_quota(principal, scope.game_id)
        if database_enabled():
            from app.persistence.sync import get_save_generation
            generation = get_save_generation(scope)
            history_key = (*scope.key, str(request.run_id))
            history = read_document("run-history", history_key)
            if history is not None and history["generation"] != str(generation):
                raise ScopeError(409, "SAVE_GENERATION_STALE", "A historical run cannot enter a different save generation")
        result = get_runtime().bind_run(scope, **request.model_dump(exclude={"protocol_version", "save_id"}))
        if database_enabled():
            write_document("run-history", history_key,
                           {"run_id": str(request.run_id), "generation": str(generation)}, scope_parts=scope.key)
        return {"protocol_version": "0.4", "request_id": request.request_id, "scope": scope.as_dict(), **result}


@router.post("/runs/end", response_model=ScopedControlResponse)
def end_run(request: EndRunRequest, principal: Principal = Depends(require_permission("npc:use"))):
    scope = _save(principal, request.save_id)
    with use_principal(principal), get_runtime().lock:
        validate_principal(principal, scope)
        reserve_request_quota(principal, scope.game_id)
        result = get_runtime().end_run(scope, **request.model_dump(exclude={"protocol_version", "save_id"}))
        return {"protocol_version": "0.4", "request_id": request.request_id, "scope": scope.as_dict(), **result}


@router.post("/encounters/control", response_model=ScopedControlResponse)
def control_encounter(request: EncounterControlRequest, principal: Principal = Depends(require_permission("npc:use"))):
    scope = _save(principal, request.save_id)
    with use_principal(principal), get_runtime().lock:
        validate_principal(principal, scope)
        reserve_request_quota(principal, scope.game_id)
        result = get_runtime().control_encounter(scope, **request.model_dump(exclude={"protocol_version", "save_id"}))
        if database_enabled() and request.op == "begin":
            from app.persistence.sync import get_save_generation
            write_document("encounter-history", (*scope.key, str(request.run_id), str(request.encounter_id)),
                           {"run_id": str(request.run_id), "encounter_id": str(request.encounter_id),
                            "generation": str(get_save_generation(scope))}, scope_parts=scope.key)
        return {"protocol_version": "0.4", "request_id": request.request_id, "scope": scope.as_dict(), **result}
