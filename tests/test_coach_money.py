"""숫자가 같아도 목표/실적, 대상, 기간, 스냅샷이 섞이지 않게 한다. API 호출 없음."""
from __future__ import annotations

import dataclasses
import json

import pytest
from test_coach_brains import ADOPT, SUN, Fixed, board_of, live_week, row, start

from spending_agent.baseline.llm import ScriptedLLM, Step
from spending_agent.coach import money
from spending_agent.coach.brains import Draft, gates, sight
from spending_agent.coach.brains.single import SingleBrain
from spending_agent.coach.engine.rules import RuleEngine
from spending_agent.coach.sim import stub


@pytest.fixture
def board():
    sv = start(Fixed(onboarding=ADOPT, labels={"귀찮아서": "귀찮음"}))
    live_week(sv)
    return board_of(sv)


def fact(board, metric, subject=None):
    return next(f for f in money.catalog(board).values() if f.metric == metric and (subject is None or f.subject == subject))


@pytest.mark.parametrize("message", [
    "이번 달에 1,000,000원을 아꼈어요.", "이번 달에 백만 원을 아꼈어요.",
    "이번 달 1000000 아꼈어요.", "이번 달 백만을 아꼈어요.", "택시에 60,000원을 썼어요.",
    "지난달 배달에 60,000원을 썼어요.", "월 상한으로 9원을 정해요.", "$9 아꼈어요.",
])
def test_a_known_value_cannot_be_assigned_a_new_meaning(board, message):
    assert gates.check(Draft(message=message), board)


def test_server_renders_the_goal_as_a_goal_and_not_savings(board):
    f = fact(board, "goal_amount")
    text, records = money.render(f.token, board)
    assert f"{board.view.goal['amount']:,}원" in text and "설정한 목표 금액" in text
    assert "아꼈" not in text and records[0]["metric"] == "goal_amount"
    assert records[0]["subject"] == board.view.goal["name"] and records[0]["unit"] == "KRW"
    assert records[0]["source_ref"] == "goal.amount" and records[0]["as_of"] == board.view.cutoff


@pytest.mark.parametrize("frame", ["이번 달 아낀 돈은 {}", "택시 지출\n{}", "{}\n지난달 지출이에요", "지난달: {}"])
def test_even_valid_ids_cannot_be_relabelled_by_surrounding_text(board, frame):
    token = fact(board, "goal_amount").token
    assert gates.check(Draft(message=frame.format(token)), board)


def test_targets_and_periods_are_part_of_the_evidence_identity(board):
    before = fact(board, "week_variable_spend", "배달")
    other = dataclasses.replace(board, patterns=[{**p, "use": "택시"} if p["use"] == "배달" else p for p in board.patterns])
    after = fact(other, "week_variable_spend", "택시")
    assert before.value == after.value and before.fact_id != after.fact_id
    later = dataclasses.replace(board, view=dataclasses.replace(board.view, cutoff="2026-12-13T21:00:00"))
    assert gates.check(Draft(message=before.token), later)
    assert before.period[0] in before.sentence() and before.period[1] in before.sentence() and '"배달"' in before.sentence()


def test_same_value_in_forecast_and_goal_stays_a_different_kind(board):
    g = fact(board, "goal_amount")
    changed = dataclasses.replace(board, forecast={"month": "2026-12", "expected": g.value})
    prediction = fact(changed, "forecast_expected")
    assert g.value == prediction.value and g.fact_id != prediction.fact_id
    text, meta = money.render(prediction.token, changed)
    assert "월말 남는 돈 예상" in text and meta[0]["nature"] == "forecast"
    assert "아꼈" not in text


def test_changed_goal_and_new_transactions_invalidate_old_references(board):
    old = fact(board, "goal_amount")
    for view in (
        dataclasses.replace(board.view, goal={**board.view.goal, "amount": board.view.goal["amount"] + 1}),
        dataclasses.replace(board.view, rows=(*board.view.rows, row("NEW", "2026-12-06", amount=-12345))),
    ):
        with pytest.raises(ValueError, match="스냅샷"):
            money.render(old.token, dataclasses.replace(board, view=view))


def test_duplicate_forged_and_unscoped_refs_are_rejected(board):
    token = fact(board, "goal_amount").token
    for text in (token + "\n" + token, "[[money:mf_00000000000000000000]]", "[[money:forged]]", token + " " + token):
        assert gates.check(Draft(message=text), board)
    assert gates.check(Draft(message="확인했어요", questions=[{"target": "목표", "text": token}]), board)


@pytest.mark.parametrize("amount", [12345, 98653])
def test_new_amounts_are_computed_and_rendered_in_the_saved_report(amount):
    sv = start(Fixed(onboarding=ADOPT))
    sv.add_day([row("NEW", "2026-12-02", use="새용도", name="새가게", amount=-amount)], "2026-12-02T21:00:00")
    sv.brain = Fixed(lambda b: Draft(message=fact(b, "week_variable_spend", "새용도").token,
                                   meta={"money_facts": [{"value": 999999}], "money_policy": "forged"}))
    report = sv.weekly(SUN)
    assert f"{amount:,}원" in report["message"] and '"새용도"' in report["message"]
    assert "[[money:" not in report["message"] and report["meta"]["money_policy"] == money.POLICY
    saved = report["meta"]["money_facts"][0]
    assert saved["value"] == amount and saved["subject"] == "새용도" and saved["nature"] == "observed"
    assert sv.store.reports()[-1]["message"] == report["message"]


def test_single_llm_selects_an_id_and_the_service_fills_the_amount():
    chosen = []

    def policy(system, transcript, tools):
        name, data, _ = stub.read_task(transcript)
        if name in ("weekly", "monthly") and stub.role_of(system) == "single":
            ref = next(x["ref"] for x in data["money_refs"] if x["metric"] == "forecast_expected")
            chosen.append(ref)
            return Step(text=json.dumps({"message": ref}))
        return stub.policy(system, transcript, tools)

    sv = start(SingleBrain(ScriptedLLM(policy), RuleEngine()))
    live_week(sv)
    report = sv.weekly(SUN)
    assert chosen and "월말 남는 돈 예상" in report["message"] and not report["meta"].get("safe")
    assert report["meta"]["money_facts"][0]["value"] == report["forecast"]["expected"]


def test_reference_descriptors_do_not_add_values_to_the_coach_or_reader(board):
    data = sight.for_coach(board, {})
    assert data["money_refs"] and all("value" not in f for f in data["money_refs"])
    assert "money_refs" not in sight.for_reader(board, board.new_comments)
    assert all(f["subject"] in {"배달", "택시", "전체", board.view.goal["name"]} for f in data["money_refs"])


def test_goal_name_is_quoted_and_cannot_add_rendered_lines(board):
    name = '여행"\n실제로 아낀 돈'
    changed = dataclasses.replace(board, view=dataclasses.replace(board.view, goal={**board.view.goal, "name": name}))
    text, _ = money.render(fact(changed, "goal_amount").token, changed)
    assert len(text.splitlines()) == 1 and json.dumps(name, ensure_ascii=False) in text


@pytest.mark.parametrize("value", [None, True, 1.5, float("inf"), float("nan")])
def test_unknown_or_invalid_values_are_not_replaced_with_zero(board, value):
    changed = dataclasses.replace(board, forecast={"month": "2026-12", "expected": value})
    assert all(f.metric != "forecast_expected" for f in money.catalog(changed).values())


def test_financial_prompts_and_choices_cannot_smuggle_an_amount(board):
    items = [{"target": "배달", "amount": 20000}]
    out = gates.clean_questions(items, [{"target": "배달", "text": "택시에 20,000원 쓰셨나요?", "options": ["20,000원이라서", "야근해서"]}])
    assert "20,000" not in out[0]["text"] and out[0]["options"] == ["야근해서"]
    assert gates.clean_statements([{"target": "택시", "text": "택시에 20,000원 썼어요."}], board.view) == []
