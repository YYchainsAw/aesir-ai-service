from uuid import UUID

from fastapi import APIRouter, Depends, Query

from app.persistence.auth import reserve_request_quota, use_principal, validate_principal
from app.persistence.database import database_enabled, read_document, state_version
from app.persistence.journal import get_durable_request_store, stage_active_result
from app.persistence.uow import use_unit_of_work
from app.schemas.recovery import (
    RecoveryDirectiveResponse,
    RecoveryOperationResponse,
    RecoveryReceiptsRequest,
    RecoveryReceiptsResponse,
    RecoveryStateResponse,
)
from app.scoped.errors import ScopeError
from app.scoped.identity import Principal, require_permission, resolve_npc_scope
from app.scoped.runtime import get_runtime

router = APIRouter()


def _recovery_npc(principal, save_id, companion_id):
    if not database_enabled():
        raise ScopeError(404, "RECOVERY_UNAVAILABLE", "Persistent recovery is not enabled")
    npc = resolve_npc_scope(principal, save_id, companion_id)
    validate_principal(principal, npc)
    return npc


def _recovery_base(npc):
    return {"protocol_version": "0.4", "scope": npc.as_dict(),
            "service_instance_id": str(get_runtime().service_instance_id),
            "state_version": state_version(npc.key)}


@router.get("/recovery/state", response_model=RecoveryStateResponse)
def recovery_state(save_id: UUID, companion_id: str,
                   principal: Principal = Depends(require_permission("npc:use"))):
    from app.scoped.storage import scope_lock
    with use_principal(principal):
        npc = _recovery_npc(principal, save_id, companion_id)
        with scope_lock(npc):
            validate_principal(principal, npc)
            memory = read_document("memory", npc.key)
            generation = read_document("save-generation", npc.save_key)
            if memory is None or generation is None:
                raise ScopeError(404, "STATE_UNKNOWN", "No authoritative snapshot has been initialized")
            relationship = read_document("relationship", npc.key)
            return {**_recovery_base(npc), "save_generation": generation["generation"],
                    "memory_epoch": memory["memory_epoch"],
                    "memory": {key: value for key, value in memory.items()
                               if key in {"archive", "summaries", "short_term", "impressions"}},
                    "relationship": relationship}


@router.get("/recovery/operations/{request_id}", response_model=RecoveryOperationResponse)
def recovery_operation(request_id: UUID, save_id: UUID, companion_id: str, run_id: UUID,
                       operation: str = Query(min_length=1, max_length=32, pattern=r"^[a-z][a-z0-9-]*$"),
                       principal: Principal = Depends(require_permission("npc:use"))):
    from app.scoped.storage import scope_lock
    with use_principal(principal):
        npc = _recovery_npc(principal, save_id, companion_id)
        with scope_lock(npc):
            validate_principal(principal, npc)
            result = get_durable_request_store().recover(npc, run_id, operation, request_id)
            return {**_recovery_base(npc), **result}


@router.get("/recovery/directives/{directive_id}", response_model=RecoveryDirectiveResponse)
def recovery_directive(directive_id: UUID, save_id: UUID, companion_id: str, run_id: UUID,
                       principal: Principal = Depends(require_permission("npc:use"))):
    from app.persistence.directives import sql_registry
    from app.scoped.storage import scope_lock
    with use_principal(principal):
        npc = _recovery_npc(principal, save_id, companion_id)
        with scope_lock(npc):
            validate_principal(principal, npc)
            return {**_recovery_base(npc), **sql_registry.recover(npc, run_id, directive_id)}


@router.post("/recovery/receipts", response_model=RecoveryReceiptsResponse)
def archive_receipts(request: RecoveryReceiptsRequest,
                     principal: Principal = Depends(require_permission("npc:use"))):
    from app.persistence.directives import sql_registry
    from app.scoped.storage import scope_lock
    with use_principal(principal):
        npc = _recovery_npc(principal, request.save_id, request.companion_id)

        def validate_archive():
            validate_principal(principal, npc)

        def apply():
            reserve_request_quota(principal, npc.game_id)
            with scope_lock(npc), use_unit_of_work(npc) as unit:
                validate_archive()
                generation = read_document("save-generation", npc.save_key)
                history = read_document("run-history", (*npc.save_key, str(request.origin_run_id)))
                if generation is None or generation["generation"] != str(request.save_generation):
                    raise ScopeError(409, "SAVE_GENERATION_STALE", "The historical receipt save generation is not current")
                if history is None or history["generation"] != str(request.save_generation):
                    raise ScopeError(409, "ORIGIN_RUN_UNKNOWN", "The original run was not registered for this save generation")
                stored, duplicate = sql_registry.archive(
                    npc, request.origin_run_id, request.origin_memory_epoch, request.receipts,
                    expected_state_version=request.expected_state_version,
                )
                output = {**_recovery_base(npc), "request_id": str(request.request_id),
                          "origin_run_id": str(request.origin_run_id), "stored": stored,
                          "duplicate": duplicate}
                validate_archive()
                stage_active_result(output, confirmed_state_version=True)
                unit.commit()
                return output

        return get_durable_request_store().execute(
            (*npc.key, str(request.origin_run_id), "receipt-archive", str(request.request_id)),
            request, apply, validate=validate_archive, request_id=request.request_id,
            allow_historical_replay=True,
        )
