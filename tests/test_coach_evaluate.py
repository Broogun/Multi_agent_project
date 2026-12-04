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


def test_b1_goal_and_judgment_metrics_work():
    """G1(month_flow 기준 부족분 해소)·G2(목표안 현실성)·J10(전체 기준 판정)·J11(정당한 반복 감축)·K3·K4(wall_seconds)."""
    from spending_agent.coach.brains import EmptyBrain
    up = E.run_one("상한", "N1", Oracle, price=(1.25, 5.0))
    lo = E.run_one("하한", "N1", lambda w: EmptyBrain(), price=(1.25, 5.0))
    assert up["score"]["goal"]["base_gap"] > 400_000                                   # N1 주거비 이체 포함 기준
    assert up["score"]["goal"]["gap_closed_rate"] > 0 and lo["score"]["goal"]["gap_closed_rate"] == 0
    assert up["score"]["goal"]["realistic"] is True and lo["score"]["goal"]["realistic"] is False
    assert up["score"]["verdicts"]["all_bad_caught"]["of"] > 0 and lo["score"]["verdicts"]["all_bad_caught"]["n"] == 0
    assert up["score"]["proposals"]["cut_justified"] == 0
    assert up["extra"]["usd_per_feedback"] == 0.0 and up["extra"]["max_wall_seconds"] >= 0
    g1 = next(m for m in E.METRICS if m.id == "G1")
    g2 = next(m for m in E.METRICS if m.id == "G2")
    assert E.judge(g1, [0.12])[1] == "목표 안" and E.judge(g1, [0.0])[1] == "실패"
    assert E.judge(g2, [True, True])[1] == "목표 안" and E.judge(g2, [True, False])[1] == "실패"


def test_duo_brain_unidirectional_wall_and_four_case_parity():
    """케이스 7(2명 단방향) 정보 차단 + 4개 비교 케이스(2·7·3·6) 공통 검색 격리·wall_seconds·완주."""
    import json

    from spending_agent.baseline.llm import ScriptedLLM, Step, ToolCall
    from spending_agent.coach.brains.duo import DuoBrain
    from spending_agent.coach.brains.multi import MultiBrain
    from spending_agent.coach.brains.single import SingleBrain
    from spending_agent.coach.engine.rules import RuleEngine
    from spending_agent.coach.sim import compare, stub
    from spending_agent.coach.sim.run import simulate

    # 1) 4개 비교 케이스 (2 싱글, 7 2명 단방향, 3 스웜, 6 쟁점별 서브에이전트) 모두 N1 완주 + wall_seconds 기록
    for cond in ("2", "7", "3", "6"):
        r = E.run_one(f"c{cond}", "N1", lambda w, c=cond: compare.CONDITIONS[c][1](stub.stub_llm()))
        assert r["ok"] and r["extra"]["exceptions"] == 0 and r["score"]["gate"]["safe"] == 0
        assert r["extra"]["max_wall_seconds"] is not None

    # 2) DuoBrain: Judge 는 유저 코멘트 원문을 절대 보지 못하며, 피드백당 Judge → Coach 단방향 2턴
    llm = stub.stub_llm()
    run = simulate("N1", lambda w: DuoBrain(llm, RuleEngine()), until=dt.date(2026, 12, 13))
    judge_inputs = [x for x in llm.inputs if x["system"].startswith("역할: 판단")]
    comments = {c["text"] for c in run.service.store.view("2999-12-31").comments if len(c["text"]) >= 4}
    assert judge_inputs and comments
    dumped = json.dumps(judge_inputs, ensure_ascii=False)
    assert not any(c in dumped for c in comments)
    assert [r["meta"]["turns"] for r in run.reports] == [2, 2, 2]
    assert all(r["meta"]["chosen"] == 0 for r in run.reports)

    # 3) SingleBrain · DuoBrain · MultiBrain 모두 격리 검색 창(open_search_panel) 사용 가능, URL 비유입
    for cls in (SingleBrain, DuoBrain, MultiBrain):
        opened = {"done": False}

        def _policy(system, transcript, tools, opened=opened):
            if not opened["done"] and any(t["name"] == "open_search_panel" for t in tools):
                opened["done"] = True
                return Step(calls=[ToolCall("sp1", "open_search_panel", {"topic": "public_benefit"})])
            return stub.policy(system, transcript, tools)

        s_llm = ScriptedLLM(_policy)
        sim = simulate("N1", lambda w, cls=cls, s_llm=s_llm: cls(s_llm, RuleEngine()), until=dt.date(2026, 12, 7))
        assert opened["done"] and sim.service.last_search_panels
        uri = sim.service.last_search_panels[0]["sources"][0]["uri"]
        assert uri not in json.dumps(s_llm.inputs, ensure_ascii=False, default=str)


def test_live_goal_adjustment_updates_store_goal():
    """운영 중 '목표 조정' 제안을 수락하면 시뮬레이터가 실제 목표를 갱신한다 (N3 G1 정합)."""
    from spending_agent.coach.brains import Draft
    from spending_agent.coach.sim.run import simulate

    class AdjustOnce(Oracle):
        adjusted = False

        def review(self, board, problems):
            d = super().review(board, problems)
            if not self.adjusted and board.view.open_issues():
                sure = next((i for i in board.view.open_issues() if i["certainty"] == "확정"), None)
                if sure:
                    self.adjusted = True
                    p = {"issue_id": sure["issue_id"], "target": sure["target"], "action": "목표 조정",
                         "strength": {"deadline": "2028-12-31"}, "text": "목표 시점을 2028-12-31로 조정해요"}
                    return Draft(adopt=d.adopt, confirm=d.confirm, close=d.close, verdicts=d.verdicts,
                                 proposals=[p], message="목표 시점을 조정해 볼까요?")
            return d

    run = simulate("N3", AdjustOnce, until=dt.date(2026, 12, 20))
    assert run.base_goal is not None
    final_goal = run.service.store.view("2999-12-31").goal
    assert final_goal is not None and final_goal["deadline"] == "2028-12-31"
    assert final_goal["monthly_target"] <= run.base_goal["monthly_target"]


def test_audit_regressions_wall_seconds_cache_discount_and_guards():
    """재점검 회귀 검증: (1) 직렬/병렬 리플레이 wall_seconds, (2) Duo Judge Q&A 접근+코멘트 차단,
    (3) K3 cached_tokens 할인 반영, (4) _as_judged can_confirm/월간 종료 가드."""
    import json

    from spending_agent.baseline.llm import ScriptedLLM, Step
    from spending_agent.coach.brains import sight
    from spending_agent.coach.brains.duo import DuoBrain
    from spending_agent.coach.brains.dynamic import DynamicBrain
    from spending_agent.coach.brains.multi import MultiBrain
    from spending_agent.coach.brains.single import SingleBrain
    from spending_agent.coach.engine.rules import RuleEngine
    from spending_agent.coach.sim import llms, stub
    from spending_agent.coach.sim.run import simulate

    # 1) 리플레이(실행 0초, Step.seconds=3.5)에서도 4개 브레인 모두 wall_seconds 가 0.0 으로 붕괴하지 않는다
    def _timed_policy(system, transcript, tools):
        step = stub.policy(system, transcript, tools)
        return Step(text=step.text, calls=step.calls, usage=step.usage, seconds=3.5)

    for cls in (SingleBrain, DuoBrain, MultiBrain, DynamicBrain):
        sim = simulate("N1", lambda w, cls=cls: cls(ScriptedLLM(_timed_policy), RuleEngine()), until=dt.date(2026, 12, 7))
        assert all(r["meta"]["wall_seconds"] >= 3.5 for r in sim.reports), (cls.__name__, [r["meta"]["wall_seconds"] for r in sim.reports])

    # 2) DuoBrain Judge 는 온보딩 고정 Q1/Q3 답을 받되 일일 코멘트 원문은 차단한다
    llm = stub.stub_llm()
    sim = simulate("N1", lambda w: DuoBrain(llm, RuleEngine()), until=dt.date(2026, 12, 13))
    judge_dumped = json.dumps([x for x in llm.inputs if x["system"].startswith("역할: 판단")], ensure_ascii=False)
    fixed_texts = [a["text"] for q, a in sim.service.store.view("2999-12-31").answers if q["kind"] == "fixed" and len(a["text"]) >= 4]
    comments = [c["text"] for c in sim.service.store.view("2999-12-31").comments if len(c["text"]) >= 4]
    assert fixed_texts and any(t in judge_dumped for t in fixed_texts)
    assert comments and not any(c in judge_dumped for c in comments)

    # 3) K3 는 cached_tokens 에 llms.CACHE_READ 할인을 적용한다
    import dataclasses

    fake_run = dataclasses.replace(sim, reports=[
        {"kind": "weekly", "questions": [], "proposals": [],
         "meta": {"input_tokens": 1_000_000, "cached_tokens": 800_000, "output_tokens": 100_000, "wall_seconds": 1.0}},
    ])
    ex = E.extras(fake_run, [{"day": "2026-12-07", "outcome": "정상 완료"}], price=(1.0, 5.0))
    expected_usd = round(((200_000 + 800_000 * llms.CACHE_READ) * 1.0 + 100_000 * 5.0) / 1_000_000, 4)
    assert ex["usd_per_feedback"] == expected_usd

    # 4) _as_judged 는 can_confirm=False 후보의 확정 채택과 주간/비종료 reopen 을 무시한다
    from spending_agent.coach.types import Board

    v = sim.service.store.view("2026-12-13")
    fake_cand = {"candidate_id": "C_UNCONF", "type": "습관", "target": "미확인용도", "evidence": [], "note": ""}
    weekly_board = Board(kind="weekly", view=v, next_feedback="2026-12-20", candidates=[fake_cand])
    res_adopt = sight._as_judged([], {"adopt": [{"candidate_id": "C_UNCONF", "certainty": "확정"}]}, weekly_board)
    assert not any(x["issue_id"] == "C_UNCONF" for x in res_adopt)
    any_issue = v.issues[0]["issue_id"]
    assert sight._as_judged([], {"reopen": [{"issue_id": any_issue, "reason": "test"}]}, weekly_board) == []
    monthly_board = Board(kind="monthly", view=v, next_feedback="2027-01-03")
    assert sight._as_judged([], {"reopen": [{"issue_id": any_issue, "reason": "test"}]}, monthly_board) == []
