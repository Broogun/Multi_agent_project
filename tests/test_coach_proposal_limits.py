"""M6: 지출 상한의 코드 근거·정수 범위·도구·저장 경계. 실제 API 없음."""
from __future__ import annotations

import dataclasses
import json

import pytest
from test_coach_brains import ADOPT, SUN, Fixed, board_of, live_week, prop, start

from spending_agent.coach import consent, proposal_limits, provenance
from spending_agent.coach.brains import Draft, gates, sight, toolbox
from spending_agent.coach.brains.loop import _run
from spending_agent.coach.engine.rules import RuleEngine


def setup():
    sv = start(Fixed(onboarding=ADOPT, labels={"귀찮아서": "귀찮음"}))
    live_week(sv)
    return sv, board_of(sv)


def cap(amount, target="배달"):
    return prop(action="상한 정하기", target=target, strength={"amount": amount}, text="상한을 정해 볼까요?")


def draft(proposal, **kw):
    return Draft(message="확인했어요", confirm=["I1"], proposals=[proposal], **kw)


def effect_tool(board, engine=None):
    return {t.name: t for t in toolbox.build(sight.SINGLE, board, engine or RuleEngine())}["effect"]


def test_cap_boundary_uses_the_same_amount_as_the_effect_calculation():
    _, board = setup()
    maximum = proposal_limits.basis(board.view, cap(1))["maximum"]
    assert type(maximum) is int and maximum > 1
    assert gates.check(draft(cap(maximum)), board) == []
    assert gates.check(draft(cap(maximum + 1)), board)
    result = effect_tool(board).run({"target": "배달", "action": "상한 정하기", "amount": maximum - 1})
    assert result["effect"]["monthly"] == 1
    assert result["proposal_limit"]["maximum"] == maximum
    assert result["proposal_limit"]["nature"] == "estimate"


@pytest.mark.parametrize("amount", [0, -1, True, 1.5, 30000.0, "30000", None, float("inf"), float("nan"), 10 ** 400])
def test_invalid_cap_numbers_are_rejected_by_gate_and_tool(amount):
    _, board = setup()
    assert gates.check(draft(cap(amount)), board)
    tool = effect_tool(board)
    result = _run({tool.name: tool}, "effect", {"target": "배달", "action": "상한 정하기", "amount": amount})
    assert "error" in result and "effect" not in result


def test_over_limit_tool_call_does_not_invoke_the_calculator():
    _, board = setup()
    class MustNotCalculate(RuleEngine):
        def effect(self, *_):
            raise AssertionError("invalid proposal reached calculator")
    tool = effect_tool(board, MustNotCalculate())
    result = tool.run({"target": "배달", "action": "상한 정하기", "amount": 987654321})
    assert "error" in result and "effect" not in result
    assert result["proposal_limit"]["maximum"] < 987654321


@pytest.mark.parametrize("target", ["없는 대상", "배달 · 없는 이유"])
def test_other_targets_cannot_supply_the_missing_spending_basis(target):
    _, board = setup()
    assert proposal_limits.basis(board.view, cap(1))["maximum"] > 0
    assert proposal_limits.basis(board.view, cap(1, target))["maximum"] is None
    result = effect_tool(board).run({"target": target, "action": "상한 정하기", "amount": 1})
    assert "error" in result and "effect" not in result


def test_missing_history_cannot_be_replaced_with_a_fixed_global_limit():
    _, board = setup()
    board = dataclasses.replace(board, view=dataclasses.replace(board.view, facts=None))
    assert proposal_limits.basis(board.view, cap(1))["maximum"] is None
    assert proposal_limits.problem(board.view, cap(1))


def test_merchant_and_reason_targets_use_their_own_data():
    _, board = setup()
    use = proposal_limits.basis(board.view, cap(1))
    merchant = proposal_limits.basis(board.view, cap(1, "한끼배달"))
    reason = proposal_limits.basis(board.view, cap(1, "배달 · 귀찮음"))
    assert merchant["maximum"] == use["maximum"]
    assert reason["maximum"] > 0 and reason["target"] == "배달 · 귀찮음"


def test_correcting_history_recomputes_the_cap_basis():
    sv, old = setup()
    old_maximum = proposal_limits.basis(old.view, cap(1))["maximum"]
    row = next(r for r in old.view.rows if r["거래ID"].startswith("H"))
    sv.amend_transaction("cap-correction", row["거래ID"], {**row, "금액": -1000}, "2026-12-06T20:00:00")
    current = board_of(sv)
    assert proposal_limits.basis(current.view, cap(1))["maximum"] < old_maximum
    assert gates.check(draft(cap(old_maximum)), old) == []
    assert gates.check(draft(cap(old_maximum)), current)


def test_normal_cap_is_saved_with_server_owned_basis():
    sv, board = setup()
    maximum = proposal_limits.basis(board.view, cap(1))["maximum"]
    sv.brain = Fixed(draft(cap(maximum - 1), meta={"proposal_limits_policy": "FORGED", "proposal_limit_bases": [{"maximum": 987654321}]}),
                     labels={"귀찮아서": "귀찮음"})
    report = sv.weekly(SUN)
    assert len(report["proposals"]) == 1, report["meta"]["gate"]
    assert report["proposals"][0]["effect"]["monthly"] == 1
    assert report["meta"]["proposal_limits_policy"] == proposal_limits.VERSION
    basis = report["meta"]["proposal_limit_bases"][0]
    assert basis["maximum"] == maximum and basis["as_of"] == report["feedback_at"]
    assert basis["proposal_id"] == report["proposals"][0]["proposal_id"] and basis["nature"] == "estimate"
    assert provenance.build()["policies"]["proposal_limits"] == proposal_limits.VERSION


def test_repeated_invalid_caps_are_not_stored():
    sv, _ = setup()
    bad = draft(cap(987654321))
    sv.brain = Fixed(bad, bad, labels={"귀찮아서": "귀찮음"})
    report = sv.weekly(SUN)
    assert report["message"] and not report["proposals"] and not sv.store.view(report["feedback_at"]).proposals
    assert report["meta"]["gate"] and not report["meta"]["proposal_limit_bases"]
    assert all(any("상한" in why for why in problems) for problems in report["meta"]["gate"])


def test_storage_boundary_refuses_an_invalid_cap_even_without_the_draft_gate():
    sv, board = setup()
    before = (sv.store.reports(), sv.store.view(board.view.cutoff))
    with pytest.raises(ValueError, match="상한"):
        sv._save(board, draft(cap(987654321)), [])
    assert before == (sv.store.reports(), sv.store.view(board.view.cutoff))


def test_transmission_policy_keeps_only_the_declared_calculated_basis():
    sv, board = setup()
    result = effect_tool(board).run({"target": "배달", "action": "상한 정하기", "amount": 1})
    state = sv.store.ai_consent()
    scope = consent.EgressScope(sv.store, "feedback", state["revision"], True, frozenset(state["scopes"]), "test")
    with consent.bind(scope):
        transmitted = json.loads(scope.tool_output("effect", json.dumps({**result, "unexpected": "PRIVATE_MARKER"})))
    assert transmitted["proposal_limit"]["maximum"] == result["proposal_limit"]["maximum"]
    assert "PRIVATE_MARKER" not in json.dumps(transmitted)
