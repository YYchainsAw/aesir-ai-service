from uuid import UUID

from fastapi import APIRouter, Depends

from app.persistence.database import database_enabled
from app.persistence.journal import get_durable_event_store
from app.schemas.scoped import (
    ScopedExecutionRequest,
    ScopedExecutionResponse,
    ScopedWorldEventRequest,
    ScopedWorldEventResponse,
)
from app.scoped.directives import registry
from app.scoped.idempotency import get_event_store
from app.scoped.identity import Principal, require_permission
from app.scoped.storage import commit_guard
from app.scoped.timing import current_budget

from .execution import execute, register_directive, response_base

router = APIRouter()


def _event_directive(response):
    from app.schemas.directives.common import DirectiveEnvelope
    from app.services.agency.agent_service import COMBAT_ACTION_TYPE
    action = response.companion_action
    if action is None or action.type not in ("cast_ability", "follow", "retreat"):
        return None
    kind = action.type if action.type in ("follow", "retreat") else COMBAT_ACTION_TYPE.get((action.ability_id or "").rsplit(".", 1)[-1], "")
    # 未有同义映射的旧建议仅保留reaction，绝不编造新动作。
    if not kind:
        return None
    expires = action.expires.model_dump(exclude_none=True)
    return DirectiveEnvelope(
        directive_id=UUID(action.order_id), agent_id=action.agent_id, domain="combat",
        action_type=kind, priority=action.priority, expires=expires, source="event",
        reason_codes=response.observability.reason_codes,
        policy_revision=response.observability.policy_revision,
        payload={k: v for k, v in {"ability_id": action.ability_id, "target_id": action.target_id}.items() if v},
    )


@router.post("/combat/events", response_model=ScopedWorldEventResponse)
@router.post("/world/events", response_model=ScopedWorldEventResponse)
def world_event(request: ScopedWorldEventRequest, principal: Principal = Depends(require_permission("npc:use"))):
    from app.schemas.world_event import WorldEventRequest
    from app.services.tactical.world_service import report_world_event

    def run(scope):
        if database_enabled():
            from app.persistence.sync import lookup_fact
            known = lookup_fact(scope.npc, scope.run_id, scope.encounter_id, request.event,
                                origin_memory_epoch=scope.memory_epoch)
            if known is not None:
                return {**response_base(scope, request.request_id, request.world_context),
                        "event_id": request.event.event_id, "duplicate": True,
                        "action": "none", "directive": None, "reaction": None,
                        "recommendation_text": None,
                        "observability": {"source": "rule", "used_snapshot_id": request.world_context.snapshot_id,
                                          "reason_codes": ["FACT_ALREADY_CONFIRMED"]}}

        def produce():
            legacy = WorldEventRequest(request_id=str(request.request_id), companion_id=request.companion_id,
                                       event=request.event, world_context=request.world_context)
            response = report_world_event(legacy)
            directive = register_directive(scope, request, _event_directive(response))
            output = response.model_dump(mode="json", exclude={"protocol_version", "companion_id", "request_id", "companion_action"})
            if database_enabled():
                from app.persistence.sync import stage_fact_confirmation
                stage_fact_confirmation(scope.npc, scope.run_id, scope.encounter_id, request.event,
                                        {"relationship_status": "processed",
                                         "relationship_delta": response.observability.relationship_delta,
                                         "memory_status": "processed"},
                                        origin_memory_epoch=scope.memory_epoch, source="ue")
            return {**output, "action": "directive" if directive else "none", "directive": directive,
                    "_origin_request_id": str(request.request_id),
                    "_timing": {"valid_for_ms": current_budget().valid_for_ms}}
        payload = request.model_dump(mode="json", exclude={"request_id"})
        event_store = get_durable_event_store() if database_enabled() else get_event_store()
        result = event_store.execute(
            (*scope.key, str(scope.encounter_id or ""), request.event.event_id), payload, produce,
            validate=lambda: _validate(scope), timing=current_budget(), request_id=request.request_id,
            conflict_code="EVENT_ID_CONFLICT",
        )
        origin = result.pop("_origin_request_id")
        original_timing = result.pop("_timing")
        if origin != str(request.request_id):
            # A new logical request has no first-send clock for the old directive.
            # Replay the fact, never give the original action a fresh clock.
            result.update(action="none", directive=None, duplicate=True)
            result["observability"]["reason_codes"].append("EVENT_ALREADY_PROCESSED")
        return {**result, **response_base(scope, request.request_id, request.world_context), "timing": original_timing}
    return execute(request, principal, "event", run)


def _validate(scope):
    with commit_guard(scope):
        pass


@router.post("/tactical/executions", status_code=202, response_model=ScopedExecutionResponse)
def execution(request: ScopedExecutionRequest, principal: Principal = Depends(require_permission("npc:use"))):
    def run(scope):
        return {**response_base(scope, request.request_id), "stored": registry.record(scope, request.all_receipts)}
    return execute(request, principal, "executions", run)
