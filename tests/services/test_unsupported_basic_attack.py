import json
from pathlib import Path

import pytest

from app.schemas.agent_step import AgentStepRequest
from app.services.agency.agent_service import agent_step
from app.services.tactical.intent_parser import parse_text_to_intent


@pytest.mark.parametrize('text', ['艾莉，普通攻击Boss。', '艾莉，普攻！', 'alice, basic attack boss', '艾莉，立即发射奥术弹'])
def test_basic_attack_resolves_intent_without_combat_hallucination(text, monkeypatch):
    monkeypatch.setenv('AESIR_INTENT_BACKEND', 'rule')

    def unexpected_dialogue(*args, **kwargs):
        raise AssertionError('explicit basic attack must not fall through to dialogue')

    monkeypatch.setattr('app.services.companion.dialogue_service.create_dialogue_reply', unexpected_dialogue)
    data = json.loads(Path('data/golden/scoped/agent_step_request.json').read_text(encoding='utf-8'))
    for key in ('save_id', 'run_id', 'run_binding_id', 'memory_epoch', 'service_instance_id', 'timing'):
        data.pop(key, None)
    data.update(protocol_version='0.3', text=text)
    response = agent_step(AgentStepRequest.model_validate(data))
    assert response.action == 'none' and response.directive is None
    assert response.observability.source == 'rule'
    assert 'COMBAT_CONTEXT_MISSING' in response.observability.reason_codes
    assert 'CHITCHAT_DIALOGUE' not in response.observability.reason_codes


@pytest.mark.parametrize('text', ['布鲁诺，普攻Boss', '艾莉，普通攻击是什么？', '艾莉，不要普攻', '今天天气不错'])
def test_questions_other_persona_and_negations_stay_dialogue(text):
    assert parse_text_to_intent(text, wake_words=('艾莉', 'alice')) is None


@pytest.mark.parametrize('text', ['艾莉，爆破', '艾莉，爆裂魔法'])
def test_burst_aliases_parse_to_burst_boss(text):
    intent = parse_text_to_intent(text, wake_words=('艾莉', 'alice'))
    assert intent is not None and intent.intent_id == 'burst_boss'


@pytest.mark.parametrize('text', ['艾莉，跟紧我', '艾莉，跟着我', 'alice follow'])
def test_follow_aliases_parse_to_follow_player(text):
    intent = parse_text_to_intent(text, wake_words=('艾莉', 'alice'))
    assert intent is not None and intent.intent_id == 'follow_player'
