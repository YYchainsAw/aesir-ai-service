"""Exact spoken orders supported by the UE v0.4 directive executors."""
import re

from app.schemas.tactical_intent import TacticalIntent


def parse_voice_command(text: str, companion_id: str) -> TacticalIntent | None:
    # Keep question marks, negations and clause boundaries. Substring matching
    # would turn "不要攻击他" and "取消爆发" into positive orders.
    phrase = "".join(text.split()).rstrip("。.!！")
    if companion_id == "companion.alice":
        phrase = re.sub(r"^(?:艾莉|艾丽|艾里|alice)[,，、]?", "", phrase, flags=re.I)
    phrase = phrase.removeprefix("请")
    if phrase in {"跟我来", "跟上我", "跟着我", "跟紧我", "跟随我", "跟上", "回到我身边"}:
        return TacticalIntent(intent_id="follow_player", target_id="party.player")
    if phrase in {"等我", "等一下我", "原地等我", "原地等待", "在这里等我", "停下等我"}:
        return TacticalIntent(intent_id="wait_here", target_id="party.player")
    if re.fullmatch(r"(?:帮我)?(?:攻击|普攻|普通攻击|集火|用奥术弹|奥术弹)(?:他|它|前面的敌人|敌人|目标|boss)?", phrase, re.I):
        return TacticalIntent(intent_id="basic_attack_hostile", target_id="encounter.primary_hostile")
    if phrase in {"爆发", "立即爆发", "开大", "放大招", "释放爆裂魔法", "使用爆裂魔法", "用爆裂魔法"}:
        return TacticalIntent(intent_id="burst_boss", target_id="encounter.primary_hostile")
    return None
