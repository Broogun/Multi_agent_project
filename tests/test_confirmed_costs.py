"""출처를 확인하지 않은 금액을 본인 비용·저축으로 사용하지 않는 회귀 테스트."""
from types import SimpleNamespace

import pytest

from spending_agent.agent.duo import DuoAgent
from spending_agent.agent.memory import Board
from spending_agent.baseline.llm import ScriptedLLM, Step
from spending_agent.search import smartchoice
from spending_agent.search.compare_plans import compare, own_cost


@pytest.mark.parametrize("fields", [{}, {"shared": None}, {"lines": 4}, {"shared": True, "lines": 4}])
def test_unknown_own_cost_never_produces_saving_candidates(fields):
    out = compare({"charged": 132000, **fields}, smartchoice.fake_search({}), {"data_gb_min": 10})
    assert out["status"] == "needs_info"
    assert out["own_cost"] is None and out["candidates"] == []


@pytest.mark.parametrize("amount", [-1, 132001, True, 99000.5, "99000"])
def test_invalid_reimbursement_never_becomes_a_calculated_cost(amount):
    assert own_cost({"charged": 132000, "reimbursed": amount})[0] is None


def test_zero_and_full_reimbursement_are_explicit_known_values():
    assert own_cost({"charged": 132000, "reimbursed": 0})[0] == 132000
    assert own_cost({"charged": 132000, "reimbursed": 132000})[0] == 0
    assert own_cost({"charged": True, "shared": False})[0] is None


def _agent():
    return DuoAgent(ScriptedLLM(lambda *_: Step()))


def _ctx(questions=()):
    rows = []
    for month in ("2026-10", "2026-11"):
        for day, kind, cat, amount in ((25, "수입", "급여", 2000000),
                                       (26, "이체", "미분류", -200000),
                                       (27, "이체", "미분류", -650000)):
            rows.append({"날짜": f"{month}-{day}", "타입": kind, "대분류": cat, "금액": amount})
    return SimpleNamespace(today="2026-12-01", tools=SimpleNamespace(view=SimpleNamespace(rows=rows),
                                                                  log=[], questions=list(questions)))


def test_existing_rent_amount_is_not_enough_to_classify_it_as_saving():
    agent, ctx = _agent(), _ctx()
    agent.memory["transfers"]["출금|650000"] = {"purpose": "적금", "is_saving": True, "evidence": "LLM 추정"}
    out = agent._c_cashflow_report(ctx, Board(), {"saving_amounts": [650000]})
    assert not out["ok"] and out["status"] == "needs_info"
    assert ctx.tools.log == [] and agent._savings() == []


@pytest.mark.parametrize("answer", ["월세예요.", "적금이 아니에요.", "잘 모르겠어요.",
                                   "아마 적금인 것 같아요.", "아직 저축할 계획이에요."])
def test_non_saving_or_uncertain_answers_do_not_confirm_saving(answer):
    ctx = _ctx([{"target": "매달 650,000원 출금", "question": "적금인가요?", "answer": answer}])
    out = _agent()._c_cashflow_report(ctx, Board(), {"saving_amounts": [650000]})
    assert not out["ok"] and out["status"] == "needs_info"


def test_same_answer_can_confirm_saving_and_exclude_rent_by_date():
    answer = "26일은 여행 적금이고 27일은 월세예요."
    ctx = _ctx([{"target": "매달 26일 200,000원 출금", "answer": answer},
                {"target": "매달 27일 650,000원 출금", "answer": answer}])
    agent = _agent()
    out = agent._c_cashflow_report(ctx, Board(), {"saving_amounts": [200000]})
    assert out["ok"] and out["monthly_leftover"] == 1350000
    assert agent._savings() == [200000]
    assert agent.memory["transfers"]["출금|200000"]["confirmed_by"]["answer"] == answer
    rent = agent._c_cashflow_report(ctx, Board(), {"saving_amounts": [650000]})
    assert not rent["ok"] and rent["status"] == "needs_info"


def test_clear_confirmation_survives_qa_eviction_and_understanding_refresh():
    agent = _agent()
    ctx = _ctx([{"target": "매달 200,000원 출금", "question": "적금인가요?", "answer": "네."}])
    assert agent._c_cashflow_report(ctx, Board(), {"saving_amounts": [200000]})["ok"]
    agent.memory["answered"] = []
    agent._apply_understanding({"transfer_purposes": [
        {"direction": "출금", "amount": 200000, "purpose": "여행 적금", "is_saving": True}]})
    out = agent._c_cashflow_report(_ctx(), Board(), {})
    assert out["ok"] and out["monthly_leftover"] == 1350000


def test_later_answer_can_retract_a_saving_confirmation():
    agent = _agent()
    first = _ctx([{"target": "매달 200,000원 출금", "answer": "여행 적금이에요."}])
    assert agent._c_cashflow_report(first, Board(), {"saving_amounts": [200000]})["ok"]
    corrected = _ctx([{"target": "매달 200,000원 출금", "answer": "적금이 아니라 생활비예요."}])
    out = agent._c_cashflow_report(corrected, Board(), {"saving_amounts": [200000]})
    assert not out["ok"] and agent._savings() == []


def test_unknown_own_cost_does_not_call_external_plan_search():
    called = []
    agent = DuoAgent(ScriptedLLM(lambda *_: Step()), plan_search=lambda q: called.append(q))
    ctx = _ctx()
    ctx.tools.log = [{"name": "recurring_payments", "output": {"value": {"recurring": [
        {"category": "휴대폰", "charges": [{"amount": 132000}]}]}}}]
    out = agent._c_compare_plans(ctx, Board(), {"activities": ["sns_web"], "lines": 4})
    assert out["status"] == "needs_info" and not out["ok"]
    assert called == [] and agent.memory["plan_check"]["status"] == "질문 대기"     # 쿨다운이 아니라 다음에 다시 확인


def test_same_amount_for_multiple_outflows_in_one_month_is_ambiguous():
    ctx = _ctx([{"target": "매달 26일 200,000원 출금", "answer": "26일은 적금이에요."}])
    ctx.tools.view.rows.append({"날짜": "2026-11-27", "타입": "이체", "대분류": "미분류", "금액": -200000})
    out = _agent()._c_cashflow_report(ctx, Board(), {"saving_amounts": [200000]})
    assert not out["ok"] and out["status"] == "needs_info"


def test_unknown_answer_does_not_mark_the_outflow_as_a_known_purpose():
    agent = _agent()
    ctx = _ctx([{"target": "매달 200,000원 출금", "answer": "적금인지 잘 모르겠어요."}])
    assert not agent._c_cashflow_report(ctx, Board(), {"saving_amounts": [200000]})["ok"]
    assert "출금|200000" not in agent.memory["transfers"]


def test_saved_confirmation_cannot_exclude_new_same_amount_outflows():
    agent = _agent()
    ctx = _ctx([{"target": "매달 200,000원 출금", "answer": "여행 적금이에요."}])
    assert agent._c_cashflow_report(ctx, Board(), {"saving_amounts": [200000]})["ok"]
    ctx.tools.questions = []
    ctx.tools.view.rows.append({"날짜": "2026-11-27", "타입": "이체", "대분류": "미분류", "금액": -200000})
    out = agent._c_cashflow_report(ctx, Board(), {"saving_amounts": [200000]})
    assert not out["ok"] and agent._savings() == []


def test_later_sentence_without_amount_does_not_flip_saving():
    # 리뷰 #33: "한 번도 빠진 적 없어요" 의 "없" 이 앞 문장의 "적금" 을 뒤집으면 안 된다
    ctx = _ctx([{"target": "매달 26일 200,000원 출금", "question": "이건 뭔가요?", "answer": "적금이에요. 한 번도 빠진 적 없어요."}])
    agent = _agent()
    out = agent._c_cashflow_report(ctx, Board(), {"saving_amounts": [200000]})
    assert out["ok"] and agent._savings() == [200000]


def test_mixed_saving_and_negation_in_one_answer_stays_unconfirmed():
    ctx = _ctx([{"target": "매달 26일 200,000원 출금", "question": "이건 뭔가요?", "answer": "적금이요. 아 근데 저축은 아니에요."}])
    out = _agent()._c_cashflow_report(ctx, Board(), {"saving_amounts": [200000]})
    assert not out["ok"] and out["status"] == "needs_info"


def test_cashflow_gives_ask_targets_with_amount_and_day():
    agent = _agent()
    out = agent._c_cashflow_report(_ctx(), Board(), {})
    assert out["ok"] and "매달 26일 200,000원 출금" in out["ask_targets"] and "매달 27일 650,000원 출금" in out["ask_targets"]
    need = agent._c_cashflow_report(_ctx(), Board(), {"saving_amounts": [200000]})
    assert need["ask_targets"] == ["매달 26일 200,000원 출금"]
    # 그 문구로 물으면 답이 거래에 연결된다
    ctx = _ctx([{"target": need["ask_targets"][0], "question": "이 돈은 뭔가요?", "answer": "여행 적금이에요."}])
    assert agent._c_cashflow_report(ctx, Board(), {"saving_amounts": [200000]})["ok"]
