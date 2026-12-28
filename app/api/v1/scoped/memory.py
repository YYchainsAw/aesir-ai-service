from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request

from app.persistence.auth import reserve_request_quota, use_principal, validate_principal
from app.persistence.database import database_enabled
from app.persistence.journal import get_durable_request_store, stage_active_result
from app.persistence.uow import use_unit_of_work
from app.schemas.scoped import (
    ScopedConsoleStateResponse,
    ScopedForgetRequest,
    ScopedForgetResponse,
    ScopedMemoryEntriesResponse,
    ScopedMemoryViewResponse,
    ScopedResetRequest,
    ScopedResetResponse,
)
from app.scoped.context import use_scope
from app.scoped.errors import ScopeError
from app.scoped.idempotency import get_request_store
from app.scoped.identity import Principal, require_permission
from app.scoped.runtime import get_runtime
from app.scoped.storage import commit_guard, forget_memory, memory_epoch, read_memory_document, reset_memory

from .execution import query_scope, request_scope, response_base

router = APIRouter()


@router.get("/console/state", response_model=ScopedConsoleStateResponse)
@router.get("/console/memory", response_model=ScopedMemoryViewResponse)
def console_view(
    request: Request, save_id: UUID, companion_id: str, run_id: UUID, run_binding_id: UUID, service_instance_id: UUID,
    memory_epoch_value: UUID = Query(alias="memory_epoch"), session_id: UUID | None = None,
    encounter_id: UUID | None = None, principal: Principal = Depends(require_permission("console:read")),
):
    from app.services.console.query_service import console_state, view_memory
    scope = query_scope(save_id, companion_id, run_id, run_binding_id, service_instance_id,
                         memory_epoch_value, session_id, encounter_id, principal)
    with use_principal(principal), use_scope(scope), commit_guard(scope):
        output = (view_memory if request.url.path.endswith("/memory") else console_state)(companion_id)
        data = output.model_dump(mode="json", exclude={"companion_id"})
        return {**data, **response_base(scope)}


@router.post("/console/memory/reset", response_model=ScopedResetResponse)
def memory_reset(request: ScopedResetRequest, principal: Principal = Depends(require_permission("memory:reset"))):
    return _memory_change(request, principal)


@router.post('/console/memory/forget', response_model=ScopedForgetResponse)
def memory_forget(request: ScopedForgetRequest, principal: Principal = Depends(require_permission('memory:reset'))):
    return _memory_change(request, principal, entry_ids=request.entry_ids)


@router.get('/console/memory/entries', response_model=ScopedMemoryEntriesResponse)
def memory_entries(save_id: UUID, companion_id: str, run_id: UUID, run_binding_id: UUID,
                   service_instance_id: UUID, memory_epoch_value: UUID = Query(alias='memory_epoch'),
                   session_id: UUID | None = None, encounter_id: UUID | None = None,
                   principal: Principal = Depends(require_permission('console:read'))):
    scope = query_scope(save_id, companion_id, run_id, run_binding_id, service_instance_id,
                         memory_epoch_value, session_id, encounter_id, principal)
    with use_principal(principal), use_scope(scope), commit_guard(scope):
        _, snapshot = read_memory_document(scope.npc)
        return {**response_base(scope), 'entries': [*snapshot.archive, *snapshot.summaries, *snapshot.short_term]}


def _memory_change(request, principal, entry_ids=None):
    scope = request_scope(request, principal)
    with use_principal(principal), use_scope(scope):
        def apply_reset():
            with commit_guard(scope):
                result = (reset_memory(scope.npc, scope.memory_epoch) if entry_ids is None
                          else forget_memory(scope.npc, scope.memory_epoch, entry_ids))
                output = {**response_base(scope, request.request_id), 'memory_epoch': str(result['memory_epoch']),
                          'cleared_sessions': result['cleared_sessions']}
                output.update({'reset': True} if entry_ids is None else
                              {'forgotten_entry_ids': result['forgotten_entry_ids']})
                if database_enabled():
                    # The old epoch was checked on guard entry; the staged
                    # replacement intentionally has a new epoch now.
                    stage_active_result(output)
                    from app.persistence.uow import current_uow
                    current_uow().commit()
                return output

        def run():
            reserve_request_quota(principal, scope.npc.game_id)
            if database_enabled():
                with use_unit_of_work(scope):
                    return apply_reset()
            return apply_reset()
        # reset 回放允许请求的旧epoch，但仅可返回本次reset产生且仍为当前的epoch。
        def validate_reset():
            validate_principal(principal, scope)
            get_runtime().validate_binding(scope)

        reset_store = get_durable_request_store() if database_enabled() else get_request_store()
        result = reset_store.execute(
            (*scope.key, 'memory-reset' if entry_ids is None else 'memory-forget', str(request.request_id)), request, run,
            validate=validate_reset, request_id=request.request_id,
        )
        with get_runtime().guard(scope):
            validate_principal(principal, scope)
            if str(memory_epoch(scope.npc)) != result["memory_epoch"]:
                raise ScopeError(409, "MEMORY_EPOCH_STALE", "Another reset superseded the original reset")
        return result
