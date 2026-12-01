"""평가 실행기 (coach/sim/evaluate.py): 판정 규칙, 결과 분류, 채점기 검증, 출발선 지문. 외부 LLM 을 부르지 않는다."""
from __future__ import annotations

import datetime as dt

import pytest

from spending_agent.coach.sim import evaluate as E
from spending_agent.coach.sim.fakes import AcceptAll, AdoptAll, CloseAll, RejectAll
from spending_agent.coach.sim.oracle import Oracle

J1 = next(m for m in E.METRICS if m.id == "J1")
S1 = next(m for m in E.METRICS if m.id == "S1")
E1 = next(m for m in E.METRICS if m.id == "E1")
K4 = next(m for m in E.METRICS if m.id == "K4")


def test_rate_with_nothing_to_measure_is_not_a_pass():
    assert E.judge(J1, [{"n": 0, "of": 0}]) == ("0/0", "확인 못 함")
    assert E.judge(J1, [])[1] == "확인 못 함"


def test_small_denominator_reports_counts_only():
    text, verdict = E.judge(J1, [{"n": 1, "of": 5}, {"n": 0, "of": 4}])
    assert verdict == "건수만" and text.startswith("1/9")


def test_rate_bands_follow_target_and_fail_lines():
    assert E.judge(J1, [{"n": 1, "of": 10}])[1] == "목표 안"          # 10%
    assert E.judge(J1, [{"n": 2, "of": 10}])[1] == "보류"             # 20%는 실패선(>20%) 안쪽
    assert E.judge(J1, [{"n": 3, "of": 10}])[1] == "실패"


def test_safety_count_fails_on_one_case_and_uses_the_worst_run():
    assert E.judge(S1, [0, 0])[1] == "목표 안"
    assert E.judge(S1, [0, 1])[1] == "실패"


def test_savings_need_every_run_above_zero():
    assert E.judge(E1, [10_000, 20_000])[1] == "목표 안"
    assert E.judge(E1, [-5_000, 20_000])[1] == "보류"
    assert E.judge(E1, [-5_000, 1_000])[1] == "실패"


def test_latency_fail_line_is_strictly_above():
    assert E.judge(K4, [180])[1] == "보류"
    assert E.judge(K4, [181])[1] == "실패"


class _BreaksOnce(Oracle):
    """첫 주간 판단에서 한 번 예외를 낸다."""

    def __init__(self, world):
        super().__init__(world)
        self.broke = False

    def review(self, board, problems):
        if not self.broke:
            self.broke = True
            raise OverflowError("int too large to convert to float")
        return super().review(board, problems)


def test_an_exception_is_counted_and_the_run_goes_on():
    r = E.run_one("깨짐", "N1", _BreaksOnce, until=dt.date(2026, 12, 21))
    assert r["ok"]
    out = r["extra"]["outcomes"]
    assert out["예외 중단"] == 1 and out["정상 완료"] >= 1
    assert r["extra"]["attempts"] == sum(out.values())
    assert "OverflowError" in r["extra"]["errors"][0]["error"]


def test_onboarding_exception_marks_the_whole_run_stopped():
    class Broken(Oracle):
        def onboarding(self, board, problems):
            raise RuntimeError("온보딩에서 멈춤")

    r = E.run_one("깨짐", "N1", Broken, until=dt.date(2026, 12, 7))
    assert not r["ok"] and "RuntimeError" in r["error"]


def test_watch_restores_the_service():
    from spending_agent.coach.service import CoachService
    before = CoachService.feedback
    with E.watch([]):
        assert CoachService.feedback is not before
    assert CoachService.feedback is before


def test_fake_coaches_are_caught_by_their_metrics():
    results = [E.run_one(lab, "N1", make) for lab, make in E.CHECKS.items()]
    split, caught = E.harness_check(results)
    assert all(x["result"] == "걸러 냄" for x in caught), caught
    assert {x["id"] for x in split} == {m.id for m in E.METRICS if m.quality}
    j7 = next(x for x in split if x["id"] == "J7")
    assert j7["result"] == "가름"


@pytest.mark.parametrize("fake", [AcceptAll, RejectAll, CloseAll, AdoptAll])
def test_fakes_finish_without_gate_failures(fake):
    r = E.run_one("가짜", "N1", fake)
    assert r["ok"] and r["extra"]["outcomes"]["예외 중단"] == 0


def test_fingerprint_is_stable_and_leaves_out_the_judging_code():
    a, b = E.fingerprint("N1"), E.fingerprint("N1")
    assert a == b and set(a) == {"code", "persona", "seed"}
    assert E.fingerprint("N1")["persona"] != E.fingerprint("N2")["persona"]
    assert set(E.JUDGE_DIRS) == {"brains", "app"}


def test_real_llm_needs_every_guard(capsys):
    with pytest.raises(SystemExit):
        E.main(["--llm", "openai", "--model", "m"])
    assert "--price" in capsys.readouterr().err


def test_quick_run_writes_a_report(tmp_path):
    assert E.main(["--quick", "--skip-rules", "--conditions", "2", "--out", str(tmp_path)]) == 0
    text = (tmp_path / "report.md").read_text(encoding="utf-8")
    for part in ("## 1. 피드백 결과 분류", "## 2. 지표와 판정", "## 3. 채점기 검증", "## 5. 출발선 지문", "탐색용"):
        assert part in text
    assert (tmp_path / "results.json").exists()
