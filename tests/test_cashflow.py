"""월 남는 돈 코드 계산 (개선 계획 A2). 정답(facts.cashflow)은 채점 기준이라 비교만 하고 코드는 읽지 않는다."""
import pytest

from spending_agent.agent.cashflow import monthly_report
from spending_agent.baseline.harness import load_persona
from spending_agent.demo.generator import build_world

# 페르소나별로 유저가 '저축'이라고 답할 매달 출금 (숨은 사실·온보딩 답에서). P2·P5 는 저축 이체가 없다
SAVING = {"P1": [200000], "P2": [], "P3": [700000], "P4": [100000], "P5": []}


@pytest.mark.parametrize("pid", list(SAVING))
def test_code_matches_truth_once_saving_transfers_are_known(pid):
    p = load_persona(pid)
    w = build_world(p)
    r = monthly_report(w.batches["onboarding"], str(p["d0"]), SAVING[pid])
    cf = w.truth["facts"]["cashflow"]
    assert r["monthly_leftover"] in (cf["avg_net"], cf["spread"]["avg_net"])
    assert all(m["income"] - m["spending"] == m["leftover"] for m in r["months"])


def test_p1_without_saving_answer_flags_unknown_outflows():
    p = load_persona("P1")
    r = monthly_report(build_world(p).batches["onboarding"], str(p["d0"]))
    assert r["monthly_leftover"] == 26567                           # 적금 20만 원을 쓴 돈으로 본 값
    assert {g["amount"] for g in r["unknown_outflows"]} == {200000, 650000}
    assert any("저축이면" in c for c in r["caveats"])
