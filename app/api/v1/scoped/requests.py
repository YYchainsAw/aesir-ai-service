from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from app.persistence.auth import use_principal, validate_principal
from app.persistence.database import database_enabled
from app.persistence.journal import stage_cancel_target
from app.schemas.loop import (
    ScopedCancelRequest,
    ScopedCancelResponse,
    ScopedDirectiveStateResponse,
    ScopedRequestStatusResponse,
)
from app.scoped.context import RequestScope, use_scope
from app.scoped.directives import registry
from app.scoped.errors import ScopeError
from app.scoped.identity import Principal, require_permission
from app.scoped.requests import get_coordinator
from app.scoped.storage import commit_guard

from .execution import execute, query_scope, response_base

router = APIRouter()


def read_loop_scope(
    save_id: UUID, companion_id: str, run_id: UUID, run_binding_id: UUID, service_instance_id: UUID,
    memory_epoch_value: UUID = Query(alias="memory_epoch"), session_id: UUID | None = None,
    encounter_id: UUID | None = None, principal: Principal = Depends(require_permission("npc:use")),
):
    with use_principal(principal):
        scope = query_scope(save_id, companion_id, run_id, run_binding_id, service_instance_id,
                             memory_epoch_value, session_id, encounter_id, principal)
        validate_principal(principal, scope)
        return scope


@router.post("/requests/cancel", response_model=ScopedCancelResponse)
async def cancel_request(request: ScopedCancelRequest, principal: Principal = Depends(require_permission("npc:use"))):
    # A short control path stays outside the worker-bound generation queue.
    def cancel(scope):
        with commit_guard(scope):
            state = get_coordinator().cancel(scope, request.operation, request.target_request_id, request.reason_code)
            if database_enabled() and state["cancel_requested"]:
                stage_cancel_target(scope, request.operation, request.target_request_id)
        fields = {key: state[key] for key in ("target_request_id", "operation", "state", "cancel_requested", "reason_code")}
        return {**response_base(scope, request.request_id), **fields}
    return execute(request, principal, "request-cancel", cancel)


@router.get("/requests/{target_request_id}", response_model=ScopedRequestStatusResponse)
async def request_status(target_request_id: UUID, operation: Literal["chat", "agent-step"],
                         scope: RequestScope = Depends(read_loop_scope),
                         principal: Principal = Depends(require_permission("npc:use"))):
    with use_principal(principal), use_scope(scope), commit_guard(scope):
        record = get_coordinator().status(scope, operation, target_request_id)
        result = record.get("result")
        if result is not None:
            # A journal lookup after restart has no in-memory RequestScope.
            # Only a historical chat may be read after restoring the same run.
            # Never attach an old action to a replacement binding or epoch.
            old_instance = result.get("service_instance_id") != str(scope.service_instance_id)
            expected = {
                "scope": scope.npc.as_dict(), "request_id": str(target_request_id),
                "run_id": str(scope.run_id), "session_id": str(scope.session_id),
                "memory_epoch": str(scope.memory_epoch),
                "encounter_id": str(scope.encounter_id) if scope.encounter_id else None,
            }
            if not old_instance or operation != "chat":
                expected["run_binding_id"] = str(scope.run_binding_id)
                expected["service_instance_id"] = str(scope.service_instance_id)
            if any(result.get(key) != value for key, value in expected.items()):
                raise ScopeError(409, "REQUEST_ID_CONFLICT",
                                 "The recorded response belongs to another request context.", target_request_id)
        return {**response_base(scope), **record}


@router.get("/directives/{directive_id}", response_model=ScopedDirectiveStateResponse)
async def directive_status(directive_id: UUID, scope: RequestScope = Depends(read_loop_scope),
                           principal: Principal = Depends(require_permission("npc:use"))):
    with use_principal(principal), use_scope(scope), commit_guard(scope):
        return {**response_base(scope), **registry.state(scope, directive_id)}
