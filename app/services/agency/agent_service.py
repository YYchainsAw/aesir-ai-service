"""主入口：心跳与指令统一处理（SDD T013/T054 / FR-021，协议 v0.3）。

UE 以固定间隔携带世界快照调用 ``/v1/agent/step``：
- 纯心跳（无 ``text``）：受最小间隔限流，超频返回 429；随后走自主行为
  编排——禁打断判定 → 候选生成 → 目录校验 → 跨域仲裁 → 节流 → 指令输出
  （T054，全部规则驱动、不虚构行为 FR-028）。
- 玩家指令（有 ``text``）：与 ``/v1/tactical/command`` 共用同一决策层
  （T075：``parse_intent_with_source`` → 按域路由）。战斗意图走
  ``resolve_intent`` 战术决策（含 US2 关系调制），非战斗意图映射到 agency
  行为目录并按当前场景做目录/距离校验；未命中意图时（FIX-11）降级到陪伴
  对话链路自然应答（action 仍为 none，不猜测执行指令）。

系统 MUST NOT 主动向客户端推送：一切产出经本响应返回。
"""

import threading
import time
from collections import OrderedDict
from typing import Any

from fastapi import HTTPException
from pydantic import ValidationError

from app.config import get_settings
from app.schemas.agent_step import (
    PROTOCOL_VERSION,
    AgentStepObservability,
    AgentStepRequest,
    AgentStepResponse,
)
from app.schemas.directives.common import (
    DirectiveEnvelope,
    DirectivePresentation,
    ExpiresBeforeSeconds,
)
from app.services.agency.arbiter import arbitrate
from app.services.agency.behavior_catalog import (
    AgencyPolicyError,
    behaviors_allowed,
    generate_candidates,
    get_agency_policy,
)
from app.services.agency.domain import domain_for, no_interrupt_reason, resolve_scene
from app.services.agency.throttle import get_throttle
from app.services.games.capability_gate import FEATURE_AGENT_STEP, require_l3
from app.services.companion.profile_repository import (
    CompanionProfileError,
    UnknownCompanionError,
    get_registered_profile,
)




def _policy_revision() -> str:
    """当前策略版本（agency_policy.yaml 的 revision，归因用）。"""
    return get_agency_policy().revision


# ---------------------------------------------------------------------------
# 心跳限流（FR-022）：按角色记录最近一次心跳时刻，间隔不足即 429。
# 有界缓存防长会话膨胀（与 event_policy 同一做法）。
# ---------------------------------------------------------------------------
_MAX_TRACKED = 256

_last_heartbeat: "OrderedDict[str, float]" = OrderedDict()
_heartbeat_lock = threading.Lock()


def _heartbeat_too_soon(companion_id: str, min_interval: float) -> bool:
    from app.scoped.storage import runtime_key

    companion_id = runtime_key(companion_id)
    now = time.monotonic()
    with _heartbeat_lock:
        last = _last_heartbeat.get(companion_id)
        if last is not None and (now - last) < min_interval:
            return True
        _last_heartbeat[companion_id] = now
        if len(_last_heartbeat) > _MAX_TRACKED:
            _last_heartbeat.popitem(last=False)
    return False


def _reset_heartbeat_tracker() -> None:
    """清空限流状态（仅测试用）。"""
    with _heartbeat_lock:
        _last_heartbeat.clear()


def _relationship_stage_or_empty(companion_id: str) -> str:
    """读取当前关系阶段（US2 / T042）；关系体系故障降级为空字符串。"""
    from app.services.relationship.state import (
        RelationshipStoreError,
        get_relationship_store,
    )

    try:
        game_id = get_registered_profile(companion_id).game_name.lower()
    except CompanionProfileError:
        game_id = "aesir"
    try:
        return get_relationship_store(companion_id, game_id=game_id).state().stage
    except RelationshipStoreError:
        return ""


def _relationship_stage_display_or_empty(companion_id: str) -> str:
    """FIX-05：读取关系阶段中文展示名；故障降级为空字符串。"""
    from app.services.relationship.policy import get_stage_display_name

    return get_stage_display_name(_relationship_stage_or_empty(companion_id))


def _persona_revision_or_empty(companion_id: str) -> str:
    """人设 YAML 的 profile_version（US7 / T076）；读取失败降级为空字符串。"""
    try:
        profile = get_registered_profile(companion_id)
    except CompanionProfileError:
        return ""
    return str(profile.raw.get("profile_version", ""))


def _llm_degraded() -> bool:
    """共享 LLM 熔断器是否处于非 CLOSED 状态（OPEN/HALF_OPEN）。

    UE 侧据此感知「LLM 链路已降级、本轮走规则兜底」。熔断器读失败时
    保守视为未降级（不因观测故障误伤正常响应）。
    """
    try:
        from app.services.llm.factory import get_llm_circuit_breaker

        return get_llm_circuit_breaker().state != "closed"
    except Exception:
        return False


def _degraded_flag(reason_codes: list[str], *, extra: bool = False) -> bool:
    """汇总本轮是否处于降级态：熔断器打开，或命中已知降级原因码。"""
    degraded_reasons = {
        "AGENCY_POLICY_ERROR",      # 策略文件故障，候选生成降级
        "RELATIONSHIP_UNAVAILABLE", # 关系存储故障
        "COMBAT_CONTEXT_MISSING",    # 快照缺战斗上下文，不虚构执行
    }
    return extra or _llm_degraded() or any(c in degraded_reasons for c in reason_codes)


def _empty_response(request: AgentStepRequest, reason_codes: list[str]) -> AgentStepResponse:
    """空动作轻量返回（FR-025：不虚构行为；FR-021 判定无产出时快速返回）。"""
    return AgentStepResponse(
        protocol_version=PROTOCOL_VERSION,
        request_id=request.request_id,
        companion_id=request.companion_id,
        action="none",
        observability=AgentStepObservability(
            source="rule",
            reason_codes=reason_codes,
            policy_revision=_policy_revision(),
            used_snapshot_id=request.world_context.snapshot_id,
            relationship_stage=_relationship_stage_or_empty(request.companion_id),
            relationship_stage_display=_relationship_stage_display_or_empty(request.companion_id),
            persona_revision=_persona_revision_or_empty(request.companion_id),
            degraded=_degraded_flag(reason_codes),
        ),
    )


def _build_directive(
    agent_id: str,
    domain: str,
    action_type: str,
    priority: int,
    source: str,
    reason_codes: list[str],
    policy_revision: str,
    payload: dict[str, str],
    presentation: DirectivePresentation | None,
    expires: ExpiresBeforeSeconds | None = None,
) -> DirectiveEnvelope | None:
    """构造统一信封；``action_type`` 越界时返回 ``None``，由调用方降级为空动作。

    把 schema 校验从 FastAPI 自动响应的 422 转化为服务内部降级，符合
    BR-01「越界一律拒绝、不得静默替换」与 NFR-03「降级可用」原则。
    """
    try:
        kwargs: dict[str, Any] = {
            "agent_id": agent_id,
            "domain": domain,
            "action_type": action_type,
            "priority": priority,
            "source": source,
            "reason_codes": reason_codes,
            "policy_revision": policy_revision,
            "payload": payload,
            "presentation": presentation,
        }
        if expires is not None:
            kwargs["expires"] = expires
        return DirectiveEnvelope(**kwargs)
    except ValidationError:
        return None


def _presentation_for(
    companion_id: str, gaze_target_id: str | None
) -> tuple[DirectivePresentation | None, str]:
    """表现块：台词模板取角色默认对话表现；表现 ID 已由人设 YAML 白名单校验。

    人设读取失败（IO/校验）时降级：presentation=None + 简短 reply_text
    （章程原则 V，降级不中断自主行为输出）。
    """
    try:
        profile = get_registered_profile(companion_id)
    except CompanionProfileError:
        return None, "……（她安静地待在你身边。）"
    default = profile.default_dialogue_response
    return (
        DirectivePresentation(
            reply_text=default.reply_text,
            emotion_id=default.emotion_id,
            gesture_id=default.gesture_id,
            facial_expression_id=default.facial_expression_id,
            interruptible=True,
            gaze_target_id=gaze_target_id,
        ),
        "",
    )


def _autonomous_step(request: AgentStepRequest) -> AgentStepResponse:
    """纯心跳的自主行为编排（T054）：禁打断 → 候选 → 目录 → 仲裁 → 节流。"""
    ctx = request.world_context
    companion_id = request.companion_id

    # 禁打断（FR-023）：命中即静止，不发起任何自主行为
    interrupt = no_interrupt_reason(ctx)
    if interrupt is not None:
        return _empty_response(request, [f"INTERRUPT_FORBIDDEN:{interrupt}"])

    scene = resolve_scene(ctx)
    # 候选生成内含目录域过滤与不可执行防护（FR-019/FR-025/FR-040）
    try:
        candidates = generate_candidates(
            ctx, relationship_stage=_relationship_stage_or_empty(companion_id)
        )
    except AgencyPolicyError:
        return _empty_response(request, ["AGENCY_POLICY_ERROR"])

    if not candidates:
        return _empty_response(request, ["NO_AUTONOMOUS_CANDIDATE"])

    # 防御式目录校验（策略文件即法律；生成层已过滤，此处兜底）
    allowed_names = {spec.name for spec in behaviors_allowed(scene)}
    candidates = [c for c in candidates if c.behavior in allowed_names]
    if not candidates:
        return _empty_response(request, ["NOT_ACTIONABLE"])

    result = arbitrate(candidates)
    if result.winner is None:
        return _empty_response(request, result.reason_codes or ["NO_AUTONOMOUS_CANDIDATE"])

    winner = result.winner
    decision = get_throttle().admit(companion_id, winner)
    if not decision.allowed:
        return _empty_response(request, ["THROTTLED", *decision.reason_codes])

    presentation, fallback_text = _presentation_for(companion_id, winner.target_id)
    directive = _build_directive(
        agent_id=companion_id,
        domain=domain_for(scene),
        action_type=winner.behavior,
        priority=winner.priority,
        expires=ExpiresBeforeSeconds(remaining_seconds=get_agency_policy().directives.autonomy_expires_seconds),
        source="autonomy",
        reason_codes=[*winner.reason_codes, f"ARB_WON:{winner.category}"],
        policy_revision=_policy_revision(),
        payload=winner.payload,
        presentation=presentation,
    )
    if directive is None:
        return _empty_response(
            request, ["INVALID_ACTION_TYPE", f"ACTION:{winner.behavior}"]
        )
    return AgentStepResponse(
        protocol_version=PROTOCOL_VERSION,
        request_id=request.request_id,
        companion_id=companion_id,
        action="directive",
        directive=directive,
        reply_text=fallback_text,
        observability=AgentStepObservability(
            source="rule",
            reason_codes=[f"ARB_WON:{winner.category}", *winner.reason_codes],
            policy_revision=_policy_revision(),
            used_snapshot_id=ctx.snapshot_id,
            relationship_stage=_relationship_stage_or_empty(companion_id),
            relationship_stage_display=_relationship_stage_display_or_empty(companion_id),
            persona_revision=_persona_revision_or_empty(companion_id),
            degraded=_llm_degraded(),
        ),
    )


def agent_step(request: AgentStepRequest, *, voice_command: bool = False) -> AgentStepResponse:
    # S4/T029：自主行为主入口属完整链路，L0 游戏显式拒绝（不产生越界下发）。
    require_l3(FEATURE_AGENT_STEP)
    try:
        get_registered_profile(request.companion_id)
    except UnknownCompanionError as error:
        # FR-044：未登记角色明确拒绝，不回退默认角色人格。
        raise HTTPException(status_code=404, detail=str(error)) from error

    # US7（T077）：记录最近观测（场景 + 快照时间），调试台数据源
    from app.services.console.runtime_state import record_observation

    record_observation(
        request.companion_id,
        scene=request.world_context.scene,
        last_seen=request.world_context.captured_at,
    )
    response = _voice_command_step(request) if voice_command else _dispatch_step(request)
    if voice_command and response.directive and response.directive.presentation:
        # Default persona greetings are misleading when the user issued an order.
        lines = {"follow": "好，我跟着你。", "wait": "好，我在这里等你。",
                 "basic_attack": "收到，瞄准目标。", "burst": "收到，准备施放爆裂魔法。"}
        presentation = response.directive.presentation
        presentation.reply_text = lines.get(response.directive.action_type, presentation.reply_text)
    # T38：决策埋点（SC-005 行为类型分布 / SC-006 相邻重复率 / SC-013 可解释
    # 覆盖率）。主汇合点一次覆盖心跳自主步、文本指令步与空响应全部分支；
    # record_agent_step 内部已全量静默，此处不再包 try。
    from app.services.companion.agent_step_signals import record_agent_step

    directive_action = (
        getattr(response.directive.action_type, "value", response.directive.action_type)
        if response.directive is not None
        else None
    )
    record_agent_step(
        request.companion_id,
        game_id=get_registered_profile(request.companion_id).game_name.lower(),
        scene=request.world_context.scene,
        action=response.action,
        directive_action_type=directive_action,
        reason_codes=list(response.observability.reason_codes),
        observability_source=response.observability.source,
        degraded=response.observability.degraded,
    )
    if response.directive and response.directive.presentation:
        record_observation(
            request.companion_id, emotion_id=response.directive.presentation.emotion_id
        )
    return response


def _dispatch_step(request: AgentStepRequest) -> AgentStepResponse:
    """心跳与文本指令的分发（限流只约束心跳）。"""
    if request.text is None:
        # 纯心跳：限流 + 自主行为编排（T054）
        settings = get_settings()
        if _heartbeat_too_soon(request.companion_id, settings.heartbeat_min_interval_seconds):
            raise HTTPException(
                status_code=429,
                detail=(
                    "心跳过频：最小间隔 "
                    f"{settings.heartbeat_min_interval_seconds} 秒（AESIR_HEARTBEAT_MIN_INTERVAL_SECONDS）"
                ),
            )
        return _autonomous_step(request)

    return _command_step(request)


# ---------------------------------------------------------------------------
# 玩家文本指令（T075）：与 /v1/tactical/command 共用同一意图解析与决策层
# ---------------------------------------------------------------------------
# 战斗意图 → 战术决策动作 → 指令 action_type（combat.py 白名单）
COMBAT_ACTION_TYPE = {
    "basic_attack": "basic_attack",
    "major_heal": "major_heal",
    "quick_heal": "quick_heal",
    "shield": "shield",
    "explosion": "burst",
}

# 非战斗意图 → agency 行为目录行为名
_NON_COMBAT_BEHAVIOR = {
    "follow_player": "follow",
    "inspect_interactable": "inspect",
    "pickup_item": "pickup",
    "rest_here": "rest",
    "wait_here": "wait",
}


def _intent_observability(
    request: AgentStepRequest, source: str, reason_codes: list[str], snapshot_id: str
) -> AgentStepObservability:
    return AgentStepObservability(
        source=source,
        reason_codes=reason_codes,
        policy_revision=_policy_revision(),
        used_snapshot_id=snapshot_id,
        relationship_stage=_relationship_stage_or_empty(request.companion_id),
        relationship_stage_display=_relationship_stage_display_or_empty(request.companion_id),
        persona_revision=_persona_revision_or_empty(request.companion_id),
        # source=rule_fallback 表示 LLM 解析失败已回退规则，本轮即降级。
        degraded=_degraded_flag(reason_codes, extra=(source == "rule_fallback")),
    )


def _voice_command_step(request: AgentStepRequest) -> AgentStepResponse:
    """No chat fallback or fuzzy matching on the push-to-command route."""
    from app.services.tactical.voice_commands import parse_voice_command

    ctx = request.world_context
    intent = parse_voice_command(request.text or "", request.companion_id)
    combat = ctx.combat
    if intent is None:
        reason, message = "VOICE_COMMAND_UNCLEAR", "没听清指令，请再说一次。"
    elif (ctx.cutscene_playing or ctx.companion.is_casting or ctx.player.is_downed
          or ctx.player.hp_percent <= 0 or ctx.companion.hp_percent <= 0):
        reason, message = "VOICE_ACTOR_UNAVAILABLE", "现在无法行动。"
    elif intent.intent_id in {"follow_player", "wait_here"}:
        if ctx.scene == "exploration" and ctx.player.id == "party.player":
            return _non_combat_command_step(request, intent, "rule")
        reason, message = "VOICE_SCENE_MISMATCH", "请在探索时下达跟随或等待指令。"
    elif combat is None:
        reason, message = "COMBAT_CONTEXT_MISSING", "现在没有战斗目标。"
    elif (combat.boss.id != "encounter.primary_hostile" or combat.boss.hp_percent <= 0
          or combat.player.is_downed or combat.player.hp_percent <= 0 or combat.companion.hp_percent <= 0):
        reason, message = "NO_VALID_TARGET", "现在无法执行攻击。"
    else:
        # Relationship policies can substitute a shield for a low-MP burst.
        # Voice orders must match the exact ability and target accepted by UE.
        response = _combat_command_step(request, intent, "rule")
        directive = response.directive
        if directive is None:
            return response
        allowed = {
            "basic_attack_hostile": ("basic_attack", "ability.alice.basic_attack"),
            "burst_boss": ("burst", "ability.alice.explosion"),
        }
        pair = (directive.action_type, directive.payload.get("ability_id"))
        if pair == allowed.get(intent.intent_id) and directive.payload.get("target_id") == intent.target_id:
            return response
        reason, message = "VOICE_ACTION_MISMATCH", "现在无法使用指定的技能。"

    result = _empty_response(request, [reason])
    result.reply_text = message
    return result


def _command_step(request: AgentStepRequest) -> AgentStepResponse:
    """文本指令：意图解析（规则/LLM 门面）→ 按域路由 → 统一信封输出。

    与 ``/v1/tactical/command`` 的前半段完全同源（``parse_intent_with_source``），
    决策层不分叉：战斗意图复用 ``resolve_intent``（含关系调制），非战斗意图
    复用 agency 行为目录的场景/距离校验（FR-025/FR-040：只引用快照中的目标）。
    """
    from app.services.tactical.llm_intent import parse_intent_with_source

    intent, source = parse_intent_with_source(
        request.text, companion_id=request.companion_id
    )
    ctx = request.world_context

    # In exploration an ability question needs an in-character answer. Preserve
    # the normal rejection path for actual commands without a combat snapshot.
    if (intent and ctx.combat is None
            and intent.intent_id in {"support_heal_player", "support_protect_player", "burst_boss"}
            and any(word in request.text for word in ("你会", "能不能", "能否", "什么", "怎么", "吗", "？", "?"))):
        return _chitchat_dialogue_step(request)

    if intent is None:
        # FIX-11（2026-10-19 联调实测）：文本未命中 11 个指令意图时，不再硬拒
        # 「我没听清」——UE 把所有玩家输入（含闲聊）都走 agent/step，硬拒会让
        # 随便说话都被顶回来。降级到陪伴对话链路（与 /v1/companion/chat 同一
        # create_dialogue_reply）：LLM 生成、记忆检索、style_guard、情感信号与
        # 关系推动全部生效。指令不猜测执行的纪律不变（action 仍为 none）。
        return _chitchat_dialogue_step(request)

    # The current JSON contract has no UE condition registration. Only the
    # known stun condition can be satisfied by this exact snapshot; every
    # other conditional intent must remain a clarification, never an action.
    known_stun = intent.intent_id == "prepare_burst_on_stun"
    stun_satisfied = bool(ctx.combat and "state.stunned" in ctx.combat.boss.state_tags)
    if (known_stun and not stun_satisfied) or (intent.timing == "on_condition" and not (known_stun and stun_satisfied)):
        return AgentStepResponse(
            protocol_version=PROTOCOL_VERSION,
            request_id=request.request_id,
            companion_id=request.companion_id,
            action="none",
            reply_text="暂时还不能登记条件指令，请在条件满足后重新告诉我。",
            observability=_intent_observability(
                request, source, ["CONDITION_NOT_SUPPORTED"], ctx.snapshot_id
            ),
        )

    from app.schemas.tactical_intent import COMBAT_INTENT_IDS

    if intent.intent_id in COMBAT_INTENT_IDS:
        return _combat_command_step(request, intent, source)

    return _non_combat_command_step(request, intent, source)


# FIX-11：agent/step 文本未命中指令意图时复用陪伴对话服务。
# agent 请求 session_id 上限 128、对话请求上限 64——超长截断，避免构造时 ValidationError。
_CHITCHAT_CONVERSATION_SCENES = {"conversation"}


def _chitchat_dialogue_step(request: AgentStepRequest) -> AgentStepResponse:
    """闲聊降级：intent=None → 陪伴对话回复（action 仍为 none，无指令信封）。

    observability.source 映射：对话 llm → "llm"、fallback → "rule_fallback"、
    mock → "rule"。reason_codes 保留 ``INTENT_UNRECOGNIZED``（文本确实未命中
    意图，监控/RL 埋点口径不变）并新增 ``CHITCHAT_DIALOGUE`` 标识本轮走了
    对话降级。对话服务自身故障（人设损坏等）退回澄清口径，绝不 500
    （FR-011 降级纪律同其余子系统）。
    """
    from pydantic import ValidationError

    from app.schemas.companion_dialogue import CompanionDialogueRequest
    from app.services.companion.dialogue_service import create_dialogue_reply

    ctx = request.world_context
    try:
        dialogue = create_dialogue_reply(
            CompanionDialogueRequest(
                text=request.text or "",
                companion_id=request.companion_id,
                game_state=(
                    "conversation"
                    if ctx.scene in _CHITCHAT_CONVERSATION_SCENES
                    else "exploration"
                ),
                session_id=(request.session_id or "")[:64] or None,
                world_context=ctx,
            )
        )
    except (CompanionProfileError, ValidationError):
        return AgentStepResponse(
            protocol_version=PROTOCOL_VERSION,
            request_id=request.request_id,
            companion_id=request.companion_id,
            action="none",
            reply_text="我没听清你想让我做什么，能再说一遍吗？",
            observability=_intent_observability(
                request,
                "rule_fallback",
                ["INTENT_UNRECOGNIZED", "DIALOGUE_UNAVAILABLE"],
                ctx.snapshot_id,
            ),
        )

    obs_source = {"llm": "llm", "fallback": "rule_fallback", "mock": "rule"}.get(
        dialogue.source, "rule"
    )
    reason_codes = ["INTENT_UNRECOGNIZED", "CHITCHAT_DIALOGUE"]
    if dialogue.source == "fallback":
        reason_codes.append("LLM_FALLBACK")
    return AgentStepResponse(
        protocol_version=PROTOCOL_VERSION,
        request_id=request.request_id,
        companion_id=request.companion_id,
        action="none",
        reply_text=dialogue.reply_text,
        presentation=DirectivePresentation(
            reply_text=dialogue.reply_text,
            emotion_id=dialogue.emotion_id,
            gesture_id=dialogue.gesture_id,
            facial_expression_id=dialogue.facial_expression_id,
            interruptible=dialogue.interruptible,
        ) if 0 < len(dialogue.reply_text) <= 500 else None,
        observability=AgentStepObservability(
            source=obs_source,
            reason_codes=reason_codes,
            policy_revision=_policy_revision(),
            used_snapshot_id=ctx.snapshot_id,
            relationship_stage=(
                dialogue.relationship_stage
                or _relationship_stage_or_empty(request.companion_id)
            ),
            relationship_stage_display=(
                dialogue.relationship_stage_display
                or _relationship_stage_display_or_empty(request.companion_id)
            ),
            persona_revision=(
                dialogue.persona_revision
                or _persona_revision_or_empty(request.companion_id)
            ),
            memory_layers=dialogue.memory_layers,
            degraded=dialogue.source == "fallback" or _degraded_flag(reason_codes),
        ),
    )


def _combat_command_step(request: AgentStepRequest, intent, source: str) -> AgentStepResponse:
    """战斗意图：resolve_intent 战术决策 + US2 关系调制（与 /v1/tactical 同层）。"""
    from app.services.tactical.resolver import resolve_intent

    ctx = request.world_context
    if ctx.combat is None:
        # 快照未携带战斗上下文：如实说明，不虚构战况执行（FR-028）
        return AgentStepResponse(
            protocol_version=PROTOCOL_VERSION,
            request_id=request.request_id,
            companion_id=request.companion_id,
            action="none",
            reply_text="现在不在战斗中，我先待命。",
            observability=_intent_observability(
                request, source, ["COMBAT_CONTEXT_MISSING"], ctx.snapshot_id
            ),
        )

    decision = resolve_intent(intent, ctx.combat, _relationship_stage_or_empty(request.companion_id))
    if decision.status != "actionable" or decision.action is None:
        return AgentStepResponse(
            protocol_version=PROTOCOL_VERSION,
            request_id=request.request_id,
            companion_id=request.companion_id,
            action="none",
            reply_text=decision.explanation,
            observability=_intent_observability(
                request, source, decision.reason_codes, ctx.snapshot_id
            ),
        )

    action = decision.action
    if action.type in {"cast_ability", "follow"} and not (action.target_id or "").strip():
        return _empty_response(request, ["NO_VALID_TARGET"])
    if action.type == "retreat":
        action_type = "retreat"
    elif action.type == "follow":
        action_type = "follow"
    else:
        suffix = (action.ability_id or "").rsplit(".", 1)[-1]
        action_type = COMBAT_ACTION_TYPE.get(suffix, action.type)
    presentation, _ = _presentation_for(request.companion_id, action.target_id)
    directive = _build_directive(
        agent_id=request.companion_id,
        domain="combat",
        action_type=action_type,
        priority=action.priority,
        expires=ExpiresBeforeSeconds(remaining_seconds=get_agency_policy().directives.combat_expires_seconds),
        source="player_command",
        reason_codes=decision.reason_codes,
        policy_revision=_policy_revision(),
        payload={
            key: value
            for key, value in {"target_id": action.target_id, "ability_id": action.ability_id}.items()
            if value
        },
        presentation=presentation,
    )
    if directive is None:
        return _empty_response(
            request, ["INVALID_ACTION_TYPE", f"ACTION:{action_type}"]
        )
    return AgentStepResponse(
        protocol_version=PROTOCOL_VERSION,
        request_id=request.request_id,
        companion_id=request.companion_id,
        action="directive",
        directive=directive,
        observability=_intent_observability(
            request, source, decision.reason_codes, ctx.snapshot_id
        ),
    )


def _non_combat_command_step(request: AgentStepRequest, intent, source: str) -> AgentStepResponse:
    """非战斗意图：映射 agency 行为目录，按场景与距离校验（不虚构目标）。"""
    ctx = request.world_context
    behavior = _NON_COMBAT_BEHAVIOR.get(intent.intent_id)
    if behavior is None:
        return _empty_response(
            request, ["BEHAVIOR_UNMAPPED", f"INTENT:{intent.intent_id}"]
        )

    spec = next(
        (s for s in behaviors_allowed(ctx.scene) if s.name == behavior), None
    )
    if spec is None:
        # 当前场景不允许该行为（如战斗中「休息」）：如实说明（FR-019）
        return AgentStepResponse(
            protocol_version=PROTOCOL_VERSION,
            request_id=request.request_id,
            companion_id=request.companion_id,
            action="none",
            reply_text="现在不方便做这个。",
            observability=_intent_observability(
                request,
                source,
                ["BEHAVIOR_NOT_IN_SCENE", f"INTENT:{intent.intent_id}", f"SCENE:{ctx.scene}"],
                ctx.snapshot_id,
            ),
        )

    # 目标选择：有目标行为取快照中最近的可交互物（类型/距离按目录校验）
    payload: dict[str, str] = {}
    reasons = [f"INTENT:{intent.intent_id}", f"BEHAVIOR:{behavior}"]
    if behavior == "follow":
        if not ctx.player.id.strip():
            return _empty_response(request, [*reasons, "NO_VALID_TARGET"])
        payload["target_id"] = ctx.player.id
    if spec.allowed_kinds:
        candidates = [
            obj
            for obj in ctx.interactables
            if obj.kind in spec.allowed_kinds and obj.distance_m <= spec.max_distance_m
        ]
        if not candidates:
            # 附近没有合适目标：不虚构（FR-040），回复澄清
            return AgentStepResponse(
                protocol_version=PROTOCOL_VERSION,
                request_id=request.request_id,
                companion_id=request.companion_id,
                action="none",
                reply_text="附近没有合适的目标。",
                observability=_intent_observability(
                    request,
                    source,
                    [*reasons, "NO_VALID_TARGET"],
                    ctx.snapshot_id,
                ),
            )
        target = min(candidates, key=lambda o: o.distance_m)
        payload["target_id"] = target.object_id
        reasons.append(f"TARGET:{target.object_id}")

    presentation, _ = _presentation_for(request.companion_id, payload.get("target_id"))
    directive = _build_directive(
        agent_id=request.companion_id,
        domain=domain_for(ctx.scene),
        action_type=behavior,
        priority=spec.priority,
        source="player_command",
        reason_codes=reasons,
        policy_revision=_policy_revision(),
        payload=payload,
        presentation=presentation,
    )
    if directive is None:
        return _empty_response(
            request, ["INVALID_ACTION_TYPE", f"ACTION:{behavior}"]
        )
    return AgentStepResponse(
        protocol_version=PROTOCOL_VERSION,
        request_id=request.request_id,
        companion_id=request.companion_id,
        action="directive",
        directive=directive,
        observability=_intent_observability(request, source, reasons, ctx.snapshot_id),
    )
