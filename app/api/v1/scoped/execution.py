from fastapi import HTTPException
from fastapi.responses import JSONResponse

from app.persistence.auth import reserve_request_quota, use_principal
from app.persistence.database import database_enabled
from app.persistence.journal import get_durable_request_store, stage_active_result
from app.persistence.uow import use_unit_of_work
from app.schemas.scoped import (
    ScopedVoiceAgentRequest,
)
from app.scoped import async_pool
from app.scoped.context import RequestScope, use_scope
from app.scoped.directives import registry
from app.scoped.errors import ScopeError
from app.scoped.idempotency import get_request_store
from app.scoped.identity import resolve_npc_scope
from app.scoped.requests import final_commit, get_coordinator
from app.scoped.storage import commit_guard
from app.scoped.timing import TimingBudget, current_budget
from app.scoped.trace import request_trace


def request_scope(request, principal):
    npc = resolve_npc_scope(principal, request.save_id, request.companion_id)
    return RequestScope(npc, request.run_id, request.session_id,
                        request.service_instance_id, request.run_binding_id,
                        request.memory_epoch, request.encounter_id)


def response_base(scope, request_id=None, world=None):
    result = {
        "protocol_version": "0.4", "scope": scope.npc.as_dict(),
        "service_instance_id": str(scope.service_instance_id), "run_id": str(scope.run_id),
        "run_binding_id": str(scope.run_binding_id), "memory_epoch": str(scope.memory_epoch),
        "session_id": str(scope.session_id),
        "encounter_id": str(scope.encounter_id) if scope.encounter_id else None,
        "used_snapshot_id": world.snapshot_id if world else None,
    }
    if request_id is not None:
        result["request_id"] = str(request_id)
    budget = current_budget()
    if budget:
        result["timing"] = {"valid_for_ms": budget.valid_for_ms}
    return result


def execute(request, principal, operation, action):
    scope = request_scope(request, principal)
    timing = getattr(request, "timing", None)
    # 初次校验发生在占位前；最终校验在各副作用以及缓存回放前再次进行。
    with use_principal(principal), use_scope(scope), request_trace(scope, operation, request.request_id):
        with commit_guard(scope):
            pass
        budget = TimingBudget(timing, has_snapshot=getattr(request, "world_context", None) is not None) if timing else None

        def validate():
            with commit_guard(scope):
                pass

        def business():
            try:
                if database_enabled():
                    with use_unit_of_work(scope) as unit:
                        result = action(scope)
                        with commit_guard(scope), final_commit():
                            stage_active_result(result)
                            unit.commit()
                        return result
                return action(scope)
            except HTTPException as error:
                code = "HEARTBEAT_RATE_LIMITED" if error.status_code == 429 else "BUSINESS_REJECTED"
                raise ScopeError(error.status_code, code, str(error.detail), request.request_id) from error

        # 阶段 2 v0.5：opt-in 异步提交。仅 chat/agent-step 且 protocol_version="0.5"
        # 进入此分支；其余入口与 "0.4" 请求走同步路径（下方），契约永久保留。
        async_mode = (
            getattr(request, "protocol_version", "0.4") == "0.5"
            and operation in {"chat", "agent-step"}
        )
        if async_mode:
            return _execute_async(
                request, principal, operation, action, scope,
                validate=validate, budget=budget, business=business,
            )

        def invoke():
            reserve_request_quota(principal, scope.npc.game_id)
            if operation in {"chat", "agent-step"}:
                serial = operation == "chat" or isinstance(request, ScopedVoiceAgentRequest) or request.text is not None
                return get_coordinator().execute(
                    scope, operation, request.request_id, business, serial=serial,
                    budget=current_budget(), validate=validate,
                )
            return business()

        store = get_durable_request_store() if database_enabled() else get_request_store()
        return store.execute(
            (*scope.key, operation, str(request.request_id)), request, invoke,
            validate=validate, timing=budget, request_id=request.request_id,
            propagate_not_started=(operation in {"event", "chat", "agent-step"}),
            on_failure=(
                lambda error: get_coordinator().failure_after_operation(
                    scope, operation, request.request_id, error
                )
            ) if operation in {"chat", "agent-step"} else None,
        )


def _execute_async(request, principal, operation, action, scope, *,
                   validate, budget, business):
    """阶段 2 v0.5：提交线程只做校验/配额/容量准入，立即 202；业务闭包进后台池。

    不做跨进程 work-stealing：闭包只活在接收进程，跨进程只经 Redis 槽位仲裁。
    UE 轮询 ``GET /v1/scoped/requests/{target_request_id}`` 拿终态（completed 时
    ``result`` 与同步响应逐字段相同）。
    """
    reserve_request_quota(principal, scope.npc.game_id)

    key = (*scope.key, operation, str(request.request_id))
    coordinator = get_coordinator()
    serial = operation == "chat" or request.text is not None

    def admit(**options):
        return coordinator.submit(
            scope, operation, request.request_id, serial=serial, budget=budget, validate=validate, **options,
        )

    def run():
        return coordinator.run_submitted(scope, operation, request.request_id, business)

    if database_enabled():
        # Claim the durable ID before reserving a worker. Neither retries nor
        # payload conflicts may leave an unowned slot in the local scheduler.
        def dispatch(task):
            async_pool.get_pool()
            return admit(enqueue=lambda: async_pool.submit(task))

        queued_state = get_durable_request_store().execute(
            key, request, run, dispatch=dispatch, timing=budget, validate=validate,
            request_id=request.request_id, propagate_not_started=True,
            on_failure=lambda error: coordinator.failure_after_operation(
                scope, operation, request.request_id, error),
        )
        if isinstance(queued_state, dict):
            return queued_state  # completed replay, same envelope as synchronous POST
    else:
        store = get_request_store()
        queued_state = admit()
        idem_state, replay = store.begin(key, request, timing=budget, request_id=request.request_id)
        if idem_state == "complete":
            return replay

        def background_task():
            try:
                store.settle(key, run())
            except Exception as error:
                store.settle_failure(key, error)

        if idem_state == "accepted":
            async_pool.submit(background_task)

    # 202 受理信封：不含业务结果；state 只能是 queued/running。
    # response_base 读 current_budget() 取 valid_for_ms——提交线程内需先包进 contextvar
    # （后台池跑业务时由 coordinator.run_submitted 自行管理 budget context）。
    from app.scoped.timing import use_budget
    with use_budget(budget):
        envelope = {
            **response_base(scope, request.request_id, getattr(request, "world_context", None)),
            "protocol_version": "0.5",
            "state": queued_state,
        }
    return JSONResponse(status_code=202, content=envelope)


def register_directive(scope, request, directive):
    if directive is None:
        return None
    data = directive.model_dump(mode="json") if hasattr(directive, "model_dump") else dict(directive)
    data["protocol_version"] = "0.4"
    budget = current_budget()
    expires = data["expires"]
    if budget and expires["type"] == "before_seconds":
        budget.limit_validity(int(expires["remaining_seconds"] * 1000))
    with commit_guard(scope), final_commit():
        registry.register(scope, request.request_id, data)
    return data


def query_scope(save_id, companion_id, run_id, run_binding_id, service_instance_id,
                 memory_epoch_value, session_id, encounter_id, principal):
    npc = resolve_npc_scope(principal, save_id, companion_id)
    return RequestScope(npc, run_id, session_id or run_id, service_instance_id, run_binding_id,
                        memory_epoch_value, encounter_id)
