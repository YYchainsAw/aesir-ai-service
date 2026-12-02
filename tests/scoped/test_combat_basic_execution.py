"""Issue #20 public combat command/receipt loop; no UE or paid model."""
from uuid import uuid4

import pytest

from app.schemas.combat_context import make_combat_context
from tests.scoped.test_scoped_api import h  # noqa: F401


def combat_payload(h, *, text, states=None, stunned=False):
    context = h.bind()
    encounter = str(uuid4())
    control = h.client.post("/v1/scoped/encounters/control", json=dict(
        protocol_version="0.4", request_id=str(uuid4()),
        save_id=context["scope"]["save_id"], service_instance_id=context["service_instance_id"],
        run_id=context["run_id"], run_binding_id=context["run_binding_id"],
        op="begin", expected_encounter_revision=0, expected_encounter_id=None,
        encounter_id=encounter,
    ))
    assert control.status_code == 200, control.text
    combat = make_combat_context(
        player_hp=85, companion_mp=90, encounter_id=encounter,
        ability_states=states or {
            "ability.alice.basic_attack": "ready", "ability.alice.explosion": "ready"
        },
        boss_state_tags=["state.stunned"] if stunned else [],
        stunned_remaining=4 if stunned else None,
    ).model_dump(mode="json")
    payload = h.agent(context, text=text, encounter_id=encounter)
    payload["world_context"].update(
        scene="combat", combat=combat, snapshot_id=combat["snapshot_id"],
        captured_at=combat["captured_at"],
    )
    return context, payload


@pytest.mark.parametrize("text", ["艾莉，普攻", "EIRIN basic attack", "艾莉，普通攻击", "艾莉，奥术弹"])
def test_basic_attack_uses_formal_action_and_stable_directive(h, text):
    context, payload = combat_payload(h, text=text)
    response = h.client.post("/v1/scoped/agent/step", json=payload)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["action"] == "directive", body
    directive = body["directive"]
    assert directive["action_type"] == "basic_attack"
    assert directive["domain"] == "combat"
    assert directive["agent_id"] == "companion.alice"
    assert directive["payload"] == {
        "ability_id": "ability.alice.basic_attack", "target_id": "encounter.primary_hostile"
    }
    assert h.client.post("/v1/scoped/agent/step", json=payload).json() == body

    def receipt(result, sequence):
        item = dict(protocol_version="0.4", order_id=directive["directive_id"],
                    request_id=payload["request_id"], agent_id="companion.alice",
                    ability_id="ability.alice.basic_attack", encounter_id=payload["encounter_id"],
                    result=result, sequence=sequence)
        return h.client.post("/v1/scoped/tactical/executions", json=h.payload(
            context, encounter_id=payload["encounter_id"], receipt=item))

    accepted = receipt("accepted", 0)
    assert accepted.status_code == 202, accepted.text
    assert accepted.json()["stored"] == 1
    completed = receipt("executed", 1)
    assert completed.status_code == 202, completed.text
    assert completed.json()["stored"] == 1
    assert receipt("executed", 1).json()["stored"] == 0
    assert receipt("accepted", 2).json()["stored"] == 0
    params = h.payload(context, encounter_id=payload["encounter_id"])
    params.pop("protocol_version")
    params.pop("request_id")
    state = h.client.get(f"/v1/scoped/directives/{directive['directive_id']}", params=params)
    assert state.status_code == 200, state.text
    assert (state.json()["state"], state.json()["terminal"], state.json()["sequence"]) == ("executed", True, 1)


@pytest.mark.parametrize("text", ["艾莉，爆破", "艾莉，用爆裂魔法", "EIRIN burst"])
def test_burst_uses_formal_action(h, text):
    _, payload = combat_payload(h, text=text)
    response = h.client.post("/v1/scoped/agent/step", json=payload)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["action"] == "directive", body
    assert body["directive"]["action_type"] == "burst"
    assert body["directive"]["payload"] == {
        "ability_id": "ability.alice.explosion", "target_id": "encounter.primary_hostile"
    }


@pytest.mark.parametrize("text", ["艾莉，跟紧我", "艾莉，跟着我", "EIRIN follow"])
def test_follow_aliases_issue_exploration_follow(h, text):
    context = h.bind()
    payload = h.agent(context, text=text)
    response = h.client.post("/v1/scoped/agent/step", json=payload)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["action"] == "directive", body
    assert body["directive"]["domain"] == "exploration"
    assert body["directive"]["action_type"] == "follow"
    assert body["directive"]["payload"] == {"target_id": "party.player"}


@pytest.mark.parametrize("state", ["cooldown", "unavailable", "blocked"])
def test_unavailable_basic_attack_never_fabricates_an_action(h, state):
    _, payload = combat_payload(h, text="艾莉，普攻", states={"ability.alice.basic_attack": state})
    response = h.client.post("/v1/scoped/agent/step", json=payload)
    assert response.status_code == 200, response.text
    assert response.json()["action"] == "none"
    assert response.json()["directive"] is None
    assert "BASIC_ATTACK_NOT_READY" in response.json()["observability"]["reason_codes"]


@pytest.mark.parametrize("text", ["艾莉，等眩晕再爆发", "艾莉，等眩晕再爆破"])
@pytest.mark.parametrize("stunned", [False, True])
def test_stun_condition_only_executes_when_currently_satisfied(h, text, stunned):
    _, payload = combat_payload(h, text=text, stunned=stunned)
    response = h.client.post("/v1/scoped/agent/step", json=payload)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["action"] == ("directive" if stunned else "none"), body
    if stunned:
        assert body["directive"]["action_type"] == "burst"
        assert body["directive"]["payload"]["ability_id"] == "ability.alice.explosion"
        assert body["directive"]["expires"]["type"] != "encounter_end"
    else:
        assert body["directive"] is None
        assert "CONDITION_NOT_SUPPORTED" in body["observability"]["reason_codes"]
