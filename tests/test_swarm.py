"""압축 메모리 기반 Swarm (agent.swarm). 가짜 LLM 만 쓴다 (네트워크 없음)."""
from __future__ import annotations

import dataclasses
import datetime as dt
import json

from spending_agent.agent.memory import MAX_BOUNCE, MAX_HOPS, Board
from spending_agent.agent.swarm import FALLBACK_MESSAGE, SwarmAgent, calculated_numbers, dry_run_llm
from spending_agent.baseline import __main__ as cli
from spending_agent.baseline.harness import run
from spending_agent.baseline.llm import ScriptedLLM, Step, ToolCall, tool_outputs
from spending_agent.baseline.score import score

D = dt.date
ONBOARD = D(2026, 12, 1)


def _role(system: str) -> str:
    for r in ("counselor", "analyst", "strategist", "reviewer"):
        if f"({r})" in system:
            return r
    raise AssertionError(system[:80])


def _understand_reply():
    return Step(text=json.dumps({"profile_updates": [{"field": "보호 지출", "value": "씨네박스", "kind": "사실"}],
                                 "patterns": ["주말 배달"], "questions_for_next": []}, ensure_ascii=False))


def _call(name, args, i="c"):
    return Step(calls=[ToolCall(f"{name}-{i}", name, args)])


def c08_policy():
    """P1-C08: 구독만으로 부족 → 리뷰어 반려 → 배달 추가 → 통과 → 상담이 전달."""
    visits = {"strategist": 0, "reviewer": 0}

    def policy(system, transcript, tools):
        if not tools:
            return _understand_reply()
        role, outs = _role(system), tool_outputs(transcript)
        if role == "analyst":
            if not outs:
                return _call("update_issue", {"type": "정기결제 중복", "target": "구독", "status": "새로 생김"})
            return _call("handoff_to_strategist", {"reason": "부족분을 채울 대안 필요"})
        if role == "strategist":
            if not outs:
                visits["strategist"] += 1
                expr = "13500 + 12800" if visits["strategist"] == 1 else "242400 / 10"
                return _call("calculate", {"expression": expr})
            if len(outs) == 1:
                saving = outs[0]["value"]["result"]
                target, action = ("무비온·소리랑", "해지") if visits["strategist"] == 1 else ("주말 배달", "줄이기")
                return _call("propose_action", {"target": target, "action": action, "per_week": 1,
                                                "saving_monthly": saving, "text": f"{target} 조정"})
            return _call("handoff_to_reviewer", {"reason": "검증 요청"})
        if role == "reviewer":
            if not outs:
                return _call("calculate", {"expression": "240000 - 200000"})
            if len(outs) == 1:
                return _call("check_gap_coverage", {"monthly_shortfall": 40000})
            if len(outs) == 2:
                visits["reviewer"] += 1
                ok = outs[1]["covered"]
                return _call("record_review", {"ok": ok, "reason": "충분" if ok else f"남은 {outs[1]['remaining_gap']}"})
            return _call("handoff_to_counselor" if outs[1]["covered"] else "handoff_to_strategist",
                         {"reason": "통과" if outs[1]["covered"] else "구독만으로 부족, 배달 추가"})
        return _call("respond_to_user", {"message": "부족분을 채울 두 가지를 골라 봤어요.", "goal_on_track": False})
    return policy


def _onboarding(policy):
    llm = ScriptedLLM(policy)
    rec = dataclasses.asdict(run("P1", SwarmAgent(llm), ONBOARD))
    return rec, rec["feedbacks"][0], next(c for c in rec["calls"] if c["mode"] == "feedback")["meta"]


def test_reviewer_rejects_then_strategist_combines_issues():
    _, fb, meta = _onboarding(c08_policy())
    path = [(t["from_agent"], t["to_agent"]) for t in meta["trace"]]
    assert path == [("analyst", "strategist"), ("strategist", "reviewer"), ("reviewer", "strategist"),
                    ("strategist", "reviewer"), ("reviewer", "counselor")]
    assert meta["bounces"] == 1 and meta["hops"] == 5 and not meta["forced"]
    assert [s["target"] for s in fb["output"]["suggestions"]] == ["무비온·소리랑", "주말 배달"]
    assert fb["validation_final"]["ok"]
    assert set(meta["by_agent"]) == {"analyst", "strategist", "reviewer", "counselor"}
    gap = next(t["output"]["value"] for t in reversed(fb["tools"]) if t["name"] == "check_gap_coverage")
    assert gap == {"monthly_shortfall": 40000, "proposed_saving_sum": 26300 + 24240, "remaining_gap": 0,
                   "covered": True, "calc": "40,000 − (26,300 + 24,240) = 남은 부족분 0"}


def test_pre_run_flags_rules_before_llm():
    seen = []

    def policy(system, transcript, tools):
        if not tools:
            return _understand_reply()
        seen.append(transcript[0]["text"])
        return _call("respond_to_user", {"message": "확인했어요."}) if _role(system) == "counselor" \
            else _call("handoff_to_counselor", {"reason": "바꿀 것 없음"})

    llm = ScriptedLLM(policy)
    rec = dataclasses.asdict(run("P1", SwarmAgent(llm), D(2026, 12, 6)))
    weekly = rec["feedbacks"][1]
    assert [t["name"] for t in weekly["tools"][:4]] == ["recurring_payments", "card_bills", "goal_progress",
                                                       "unnamed_transfers"]
    first_weekly = next(t for t in seen if "주간 피드백" in t or "웹툰패스" in t)
    board = json.loads(first_weekly.split("[작업판]\n", 1)[1].split("\n[받은 바통]", 1)[0])["규칙 전처리"]
    assert [x["merchant"] for x in board["새 결제(온보딩 이후 처음)"]] == ["웹툰패스"]           # C05
    assert {"merchant": "씨네박스", "month": "2026-11", "from": 9900, "to": 12900, "diff": 3000} in board["가격 변화"]  # C04
    assert "regular" in first_weekly                                           # 정형 이체 표시 (질문 낭비 줄이기)


def test_hop_limit_forces_counselor():
    def policy(system, transcript, tools):
        if not tools:
            return _understand_reply()
        role = _role(system)
        if role == "counselor":
            return _call("respond_to_user", {"message": "지금까지 본 걸 정리했어요."})
        return _call("handoff_to_strategist" if role == "analyst" else "handoff_to_analyst", {"reason": "핑퐁"})

    _, fb, meta = _onboarding(policy)
    assert meta["forced"] and "한도" in meta["forced"] and meta["hops"] <= MAX_HOPS + 1
    assert fb["output"]["message"] == "지금까지 본 걸 정리했어요."


def test_bounce_limit():
    def policy(system, transcript, tools):
        if not tools:
            return _understand_reply()
        role = {"analyst": "handoff_to_strategist", "strategist": "handoff_to_reviewer",
                "reviewer": "handoff_to_strategist"}.get(_role(system))
        return _call(role, {"reason": "반려"}) if role else _call("respond_to_user", {"message": "보류할게요."})

    _, _, meta = _onboarding(policy)
    assert meta["bounces"] == MAX_BOUNCE + 1 and "반려" in meta["forced"]


def test_invented_numbers_are_refused():
    def policy(system, transcript, tools):
        if not tools:
            return _understand_reply()
        role, outs = _role(system), tool_outputs(transcript)
        if role == "analyst":
            return _call("handoff_to_strategist", {"reason": "대안"})
        if role == "strategist":
            if not outs:
                return _call("propose_action", {"target": "배달", "action": "줄이기", "per_week": 1,
                                                "saving_monthly": 123457, "text": "배달 줄이기"})
            assert outs[0]["ok"] is False and "계산" in outs[0]["error"]
            return _call("handoff_to_counselor", {"reason": "근거 있는 후보 없음"})
        return _call("respond_to_user", {"message": "이번엔 제안 없이 정리만 할게요."})

    _, fb, _ = _onboarding(policy)
    assert fb["output"]["suggestions"] == []


def test_unreviewed_proposals_cannot_be_sent():
    agent = SwarmAgent(ScriptedLLM(lambda *a: Step()))
    b = Board(proposals=[{"target": "배달", "action": "줄이기", "saving_monthly": 24240, "text": "x"}])
    assert agent._respond(b, {"message": "hi"})["ok"] is False
    b.review = {"ok": True, "reason": "충분"}
    assert agent._respond(b, {"message": "hi"})["out"]["suggestions"][0]["target"] == "배달"


def test_message_with_made_up_number_is_rewritten_once():
    tries = []

    def policy(system, transcript, tools):
        if not tools:
            return _understand_reply()
        if _role(system) != "counselor":
            return _call("handoff_to_counselor", {"reason": "전달"})
        tries.append(transcript[0]["text"])
        msg = "매달 98,765원을 아낄 수 있어요." if len(tries) == 1 else "내역을 정리했어요."
        return _call("respond_to_user", {"message": msg})

    _, fb, meta = _onboarding(policy)
    assert meta["retries"] == 1 and "98765" in tries[1] and fb["validation_final"]["ok"]


def test_full_run_with_memory_and_score():
    llm = ScriptedLLM(c08_policy())
    agent = SwarmAgent(llm)
    rec = dataclasses.asdict(run("P1", agent, D(2026, 12, 14)))
    assert rec["agent"] == "swarm" and len(rec["feedbacks"]) == 3
    assert agent.memory["profile"]["보호 지출"]["value"] == "씨네박스"            # 유저 이해가 메모리에 남김
    assert agent.memory["active_issues"]                                        # 쟁점 보드가 다음 피드백으로 이어짐
    s = score(rec)
    assert s["suggestions"]["protected_violations"] == 0 and s["numbers"]["final_ok"] == s["numbers"]["feedbacks"]
    biggest = max(c["meta"].get("input_tokens", 0) for c in rec["calls"])
    assert biggest == 0                                                         # 가짜 LLM: 토큰 0 (형식 확인용)


def test_cli_runs_swarm(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    cli.main(["run", "P1", "--llm", "dry", "--agent", "swarm", "--until", "2026-12-06"])
    rec = json.loads(next(tmp_path.glob("baseline_P1_swarm_dry_*.json")).read_text(encoding="utf-8"))
    assert all(not c["meta"].get("forced") for c in rec["calls"] if c["mode"] == "feedback")   # 연습 정책이 정상 종료
    assert "P1 · swarm" in capsys.readouterr().out


# ------------------------------------------------------------------ Codex 리뷰 반영
def _ok(name, value):
    return {"name": name, "output": {"status": "ok", "value": value}}


def test_only_calculated_values_are_allowed():
    log = [_ok("list_transactions", {"rows": [{"날짜": "2026-12-12", "거래ID": "T13700", "금액": -26800}]}),
           _ok("check_gap_coverage", {"remaining_gap": 13700}),
           _ok("calculate", {"result": 0.75}), _ok("calculate", {"result": 24240}),
           _ok("forecast_goal", {"monthly_required": 240000, "gap": 1200000, "months_left": 5})]
    assert calculated_numbers(log) == {24240, 240000, 1200000}       # 날짜·거래ID·개별 금액·검산 기록·소수는 안 됨


def test_changing_proposals_clears_stale_gap():
    from types import SimpleNamespace
    agent = SwarmAgent(ScriptedLLM(lambda *a: Step()))
    ctx = SimpleNamespace(tools=SimpleNamespace(log=[_ok("calculate", {"result": 10000})]))
    b = Board(proposals=[{"saving_monthly": 40000}], gap={"covered": True, "proposed_saving_sum": 40000},
              review={"ok": True})
    agent._c_drop_action(ctx, b, {"index": 0})
    assert b.gap == {} and b.review == {}
    agent._c_propose_action(ctx, b, {"target": "배달", "action": "줄이기", "saving_monthly": 10000, "text": "x"})
    assert b.gap == {}
    assert agent._c_record_review(ctx, b, {"ok": True, "reason": "?"})["ok"] is False      # 다시 검산해야 통과


def test_one_off_settlement_is_not_regular():
    seen = []

    def policy(system, transcript, tools):
        if not tools:
            return _understand_reply()
        seen.append(transcript[0]["text"])
        return _call("respond_to_user", {"message": "확인했어요."}) if _role(system) == "counselor" \
            else _call("handoff_to_counselor", {"reason": "끝"})

    run("P4", SwarmAgent(ScriptedLLM(policy)), ONBOARD)
    board = json.loads(seen[0].split("[작업판]\n", 1)[1].split("\n[받은 바통]", 1)[0])
    groups = {(g["direction"], g["amount"]): g["regular"] for g in board["규칙 전처리"]["이름 없는 이체"]}
    assert groups.get(("입금", 13900)) is False and groups.get(("입금", 12200)) in (False, None)   # 동아리 정산 묶음


def test_swarm_dry_run_ends_with_response():
    rec = dataclasses.asdict(run("P1", SwarmAgent(dry_run_llm()), D(2026, 12, 6)))
    metas = [c["meta"] for c in rec["calls"] if c["mode"] == "feedback"]
    assert all(not m["forced"] and m["hops"] == 1 for m in metas)
    assert all(f["output"]["message"] == "내역을 확인했어요." for f in rec["feedbacks"])


# ------------------------------------------------------------------ PR #17 리뷰 반영 (KIM-YUNHO)
def _ctx(*log):
    from types import SimpleNamespace
    return SimpleNamespace(today="2026-12-13", tools=SimpleNamespace(log=list(log)))


def test_uncalculated_saving_and_shortfall_are_refused():
    agent = SwarmAgent(ScriptedLLM(lambda *a: Step()))
    ctx = _ctx(_ok("check_gap_coverage", {"remaining_gap": 13700}),
               _ok("list_transactions", {"rows": [{"날짜": "2026-12-12"}]}))
    b = Board()
    r = agent._c_propose_action(ctx, b, {"target": "배달", "action": "줄이기", "saving_monthly": 13700, "text": "x"})
    assert r["ok"] is False and b.proposals == []                    # 검산 기록의 남은 부족분을 그대로 쓰면 안 됨
    assert agent._c_check_gap_coverage(ctx, b, {"monthly_shortfall": 12})["ok"] is False     # 날짜 조각


def test_switch_and_goal_adjust_carry_strengths():
    agent = SwarmAgent(ScriptedLLM(lambda *a: Step()))
    ctx, b = _ctx(_ok("calculate", {"result": 9000})), Board()
    bad = agent._c_propose_action(ctx, b, {"target": "카페", "action": "바꾸기", "saving_monthly": 9000, "text": "x"})
    assert bad["ok"] is False                                        # 바꾸기는 to 필요
    assert agent._c_propose_action(ctx, b, {"target": "카페", "action": "바꾸기", "to": "집커피", "saving_monthly": 9000,
                                            "text": "집커피로"})["ok"]
    assert agent._c_propose_action(ctx, b, {"target": "여행", "action": "목표 조정", "deadline": "2027-06-30",
                                            "text": "두 달 미루기"})["ok"]
    b.review = {"ok": True}
    out = SwarmAgent._approved(b)
    assert out[0]["to"] == "집커피" and out[1]["deadline"] == "2027-06-30" and "saving_monthly" not in out[1]


def test_review_string_false_is_rejection():
    agent = SwarmAgent(ScriptedLLM(lambda *a: Step()))
    b = Board(proposals=[{"saving_monthly": 1}], gap={"covered": False})
    agent._c_record_review(_ctx(), b, {"ok": "false", "reason": "부족"})
    assert b.review["ok"] is False and agent._approved(b) == []


def test_suggestion_text_with_bad_number_is_fixed_by_counselor():
    seen = []

    def policy(system, transcript, tools):
        if not tools:
            return _understand_reply()
        role, outs = _role(system), tool_outputs(transcript)
        if role == "analyst":
            return _call("handoff_to_strategist", {"reason": "대안"})
        if role == "strategist":
            if not outs:
                return _call("calculate", {"expression": "242400 / 10"})
            if len(outs) == 1:
                return _call("propose_action", {"target": "주말 배달", "action": "줄이기", "per_week": 1,
                                                "saving_monthly": 24240, "text": "주 1회 줄이면 매달 77,777원"})
            return _call("handoff_to_reviewer", {"reason": "검증"})
        if role == "reviewer":
            if not outs:
                return _call("calculate", {"expression": "24240 * 1"})
            if len(outs) == 1:
                return _call("check_gap_coverage", {"monthly_shortfall": 24240})
            if len(outs) == 2:
                return _call("record_review", {"ok": True, "reason": "충분"})
            return _call("handoff_to_counselor", {"reason": "통과"})
        seen.append(transcript[0]["text"])
        if len(seen) == 2 and not outs:
            return _call("edit_suggestion_text", {"index": 0, "text": "주 1회만 줄여 볼까요?"})
        return _call("respond_to_user", {"message": "작게 시작해 봐요."})

    _, fb, meta = _onboarding(policy)
    assert meta["retries"] == 1 and "제안 0" in seen[1]
    assert fb["output"]["suggestions"][0]["text"] == "주 1회만 줄여 볼까요?" and fb["validation_final"]["ok"]


def test_forced_counselor_cannot_hand_off_and_message_is_not_empty():
    tools_seen = []

    def policy(system, transcript, tools):
        if not tools:
            return _understand_reply()
        role = _role(system)
        if role == "counselor":
            tools_seen.append({t["name"] for t in tools})
            return Step(text="...")                                   # 아무것도 안 함 → 멈춤
        return _call("handoff_to_strategist" if role == "analyst" else "handoff_to_analyst", {"reason": "핑퐁"})

    _, fb, meta = _onboarding(policy)
    assert not any(n.startswith("handoff_to_") for n in tools_seen[-1])
    assert fb["output"]["message"] == FALLBACK_MESSAGE
    assert meta["blocked_handoffs"]
    assert len(meta["trace"]) == meta["hops"] - len(meta["blocked_handoffs"])          # 막힌 이동은 바통 기록에 없음


def test_memory_keeps_newest_issues_and_drops_resolved():
    from types import SimpleNamespace
    agent = SwarmAgent(ScriptedLLM(lambda *a: Step()))
    issues = [{"type": "t", "target": f"x{i}", "status": "그대로"} for i in range(25)]
    issues.append({"type": "t", "target": "done", "status": "해결"})
    agent._pre_run = lambda ctx: {}
    agent._swarm = lambda ctx, board, meta: {"issues": issues, "goal": None, "suggestions": [], "message": ""}
    agent.feedback(SimpleNamespace(fixed_answers=None, tools=SimpleNamespace(log=[])))
    kept = [i["target"] for i in agent.memory["active_issues"]]
    assert kept == [f"x{i}" for i in range(18, 25)] and "done" not in kept       # 상한 7개, 최근순


def test_string_evidence_is_not_split():
    agent = SwarmAgent(ScriptedLLM(lambda *a: Step()))
    b = Board()
    agent._c_update_issue(_ctx(), b, {"type": "새 정기결제", "target": "웹툰패스", "status": "새로 생김", "evidence": "TABC123"})
    assert next(iter(b.issues.values()))["evidence"] == ["TABC123"]


def test_harness_tool_calls_counted_separately():
    _, fb, meta = _onboarding(c08_policy())
    assert meta["harness_tool_calls"] == 4
    assert meta["tool_calls"] == sum(1 for t in fb["tools"][4:] if t["name"] != "check_gap_coverage")


# ------------------------------------------------------------------ 비용 줄이기 (P1 실측 338만 토큰 뒤)
def test_calculate_many_logs_each_and_allows_proposal():
    def policy(system, transcript, tools):
        if not tools:
            return _understand_reply()
        role, outs = _role(system), tool_outputs(transcript)
        if role == "analyst":
            return _call("handoff_to_strategist", {"reason": "대안"})
        if role == "strategist":
            if not outs:
                return _call("calculate_many", {"expressions": ["240000 - 200000", "13500 + 12800", "242400 / 10"]})
            if len(outs) == 1:
                vals = [r["result"] for r in outs[0]["results"]]
                return Step(calls=[ToolCall("p1", "propose_action", {"target": "구독", "action": "해지", "saving_monthly": vals[1],
                                                                   "text": "구독 두 개 해지"}),
                                   ToolCall("p2", "propose_action", {"target": "주말 배달", "action": "줄이기", "per_week": 1,
                                                                   "saving_monthly": vals[2], "text": "주 1회만"})])
            return _call("handoff_to_reviewer", {"reason": "검증"})
        if role == "reviewer":
            if not outs:
                return _call("calculate_many", {"expressions": ["240000 - 200000"]})
            if len(outs) == 1:
                return _call("check_gap_coverage", {"monthly_shortfall": 40000})
            if len(outs) == 2:
                return _call("record_review", {"ok": True, "reason": "충분"})
            return _call("handoff_to_counselor", {"reason": "통과"})
        return _call("respond_to_user", {"message": "두 가지를 골랐어요."})

    _, fb, meta = _onboarding(policy)
    assert [s["target"] for s in fb["output"]["suggestions"]] == ["구독", "주말 배달"]
    assert sum(t["name"] == "calculate" for t in fb["tools"]) == 4                 # 식마다 log (숫자 근거)
    assert meta["llm_calls"] <= 10


def test_repeated_lookups_are_cached_per_feedback():
    calls = []

    def policy(system, transcript, tools):
        if not tools:
            return _understand_reply()
        role, outs = _role(system), tool_outputs(transcript)
        if role in ("analyst", "strategist") and len(outs) < 2:
            calls.append(role)
            return _call("recurring_payments", {}, i=str(len(outs)))
        if role == "analyst":
            assert outs[0].get("value") and outs[1].get("cached") is True        # 처음엔 결과, 같은 역할의 두 번째는 안내만
            return _call("handoff_to_strategist", {"reason": "대안"})
        if role == "strategist":
            assert outs[0].get("value") and outs[1].get("cached") is True        # 다른 역할은 처음 한 번 결과를 받는다
            return _call("handoff_to_counselor", {"reason": "제안 없음"})
        return _call("respond_to_user", {"message": "확인했어요."})

    _, fb, _ = _onboarding(policy)
    assert sum(t["name"] == "recurring_payments" for t in fb["tools"]) == 1    # 전처리 1번만 실제로 실행


def test_transaction_lookups_are_narrow_and_slim():
    seen = {}

    def policy(system, transcript, tools):
        if not tools:
            return _understand_reply()
        role, outs = _role(system), tool_outputs(transcript)
        if role == "analyst" and not outs:
            return _call("list_transactions", {"limit": 100})
        if role == "analyst":
            seen.update(outs[0])
            return _call("handoff_to_counselor", {"reason": "끝"})
        return _call("respond_to_user", {"message": "확인했어요."})

    _, fb, _ = _onboarding(policy)
    rows = seen["value"]["rows"]
    assert len(rows) == 30 and set(rows[0]) == {"거래ID", "날짜", "내용", "금액", "소분류"}
    full = next(t for t in fb["tools"] if t["name"] == "list_transactions")["output"]["value"]["rows"][0]
    assert "결제수단" in full                                                   # log 에는 원본 그대로


def test_bounce_limit_delivers_checked_proposals_with_gap():
    def policy(system, transcript, tools):
        if not tools:
            return _understand_reply()
        role, outs = _role(system), tool_outputs(transcript)
        if role == "analyst":
            return _call("handoff_to_strategist", {"reason": "대안"})
        if role == "strategist":
            if not outs:
                return _call("calculate_many", {"expressions": ["13500 + 12800", "240000 - 200000"]})
            if len(outs) == 1:
                return _call("propose_action", {"target": "구독", "action": "해지", "saving_monthly": 26300, "text": "구독 해지"})
            return _call("handoff_to_reviewer", {"reason": "검증"})
        if role == "reviewer":
            if not outs:
                return _call("calculate_many", {"expressions": ["240000 - 200000"]})
            if len(outs) == 1:
                return _call("check_gap_coverage", {"monthly_shortfall": 40000})
            if len(outs) == 2:
                return _call("record_review", {"ok": False, "reason": "부족"})
            return _call("handoff_to_strategist", {"reason": "반려"})
        return _call("respond_to_user", {"message": "구독부터 정리해 봐요. 남은 부족분은 다음에 같이 봐요."})

    _, fb, meta = _onboarding(policy)
    assert "반려" in meta["forced"]
    assert [s["target"] for s in fb["output"]["suggestions"]] == ["구독"]       # 핑퐁으로 끝나도 검산한 제안은 나간다


def test_counselor_sees_slim_memory_and_board():
    prompts = {}

    def policy(system, transcript, tools):
        if not tools:
            return _understand_reply()
        role = _role(system)
        prompts.setdefault(role, transcript[0]["text"])
        if role == "analyst":
            return _call("handoff_to_counselor", {"reason": "끝"})
        return _call("respond_to_user", {"message": "확인했어요."})

    _onboarding(policy)
    assert "규칙 전처리" in prompts["analyst"] and "규칙 전처리" not in prompts["counselor"]
    assert len(prompts["counselor"]) < len(prompts["analyst"])


# ------------------------------------------------------------------ 온보딩: 목표 대화 → 보고서 → 목표안 → 검산 (261127)
P1_GOAL = {"name": "일본 여행 (2주)", "amount": 2100000, "deadline": "2027-04-30", "current_saved": 800000}


def onboarding_goal_policy(seen=None):
    """analyst 확인 질문 → counselor 목표 대화 → strategist 보고서·목표안·제안 → reviewer 목표 검산 → counselor 전달."""
    seen = seen if seen is not None else {}

    def policy(system, transcript, tools):
        if not tools:
            return _understand_reply()
        role, outs, board = _role(system), tool_outputs(transcript), transcript[0]["text"]
        if "지금은" not in board and "[온보딩]" not in system:                     # 주간: 바로 마무리
            seen.setdefault("weekly", board)
            return _call("respond_to_user", {"message": "확인했어요."}) if role == "counselor" \
                else _call("handoff_to_counselor", {"reason": "주간"})
        if role == "analyst":
            if not outs:
                return _call("ask_user", {"target": "무비온", "question": "무비온은 요즘도 보세요?"})
            return _call("handoff_to_counselor", {"reason": "목표 대화 부탁"})
        if role == "counselor" and '"목표안"' not in board:
            if not outs:
                return _call("ask_user", {"target": "목표", "question": "어떤 목표로 언제까지 얼마를 모으고 싶으세요?"})
            return _call("handoff_to_strategist", {"reason": f"목표: {outs[0]['user_answer']}"})
        if role == "counselor":
            return _call("respond_to_user", {"message": "여행까지 매달 260,000원이 필요해요. 구독과 주말 배달을 같이 볼게요."})
        if role == "strategist":
            steps = [lambda: _call("calculate_many", {"expressions": ["(353500 + 145400 + 180800) // 3",
                                                                       "13500 + 12800", "242400 / 10"]}),
                     lambda: _call("set_report", {"monthly_leftover": outs[0]["results"][0]["result"],
                                                  "patterns": ["주말 저녁 배달이 잦다"]}),
                     lambda: _call("propose_goal", P1_GOAL),
                     lambda: _call("propose_action", {"target": "무비온·소리랑", "action": "해지", "saving_monthly": 26300,
                                                      "text": "안 쓰는 구독 두 개를 정리해요"}),
                     lambda: _call("propose_action", {"target": "주말 배달", "action": "줄이기", "per_week": 1,
                                                      "saving_monthly": 24240, "text": "토요일 배달을 한 번 줄여요"}),
                     lambda: _call("handoff_to_reviewer", {"reason": "검산 부탁"})]
            return steps[len(outs)]()
        if role == "reviewer":
            if not outs:
                return _call("check_goal", {})
            if len(outs) == 1:
                seen["check"] = outs[0]
                return _call("record_review", {"ok": outs[0]["feasible"], "reason": "남는 돈 + 제안으로 닿는다"})
            return _call("handoff_to_counselor", {"reason": "통과"})
        raise AssertionError(role)
    return policy


def test_onboarding_sets_report_and_goal_then_user_creates_it():
    seen = {}
    rec = dataclasses.asdict(run("P1", SwarmAgent(ScriptedLLM(onboarding_goal_policy(seen))), D(2026, 12, 6)))
    fb = rec["feedbacks"][0]
    meta = next(c for c in rec["calls"] if c["mode"] == "feedback")["meta"]
    out = fb["output"]
    assert [(t["from_agent"], t["to_agent"]) for t in meta["trace"]] == [
        ("analyst", "counselor"), ("counselor", "strategist"), ("strategist", "reviewer"), ("reviewer", "counselor")]
    assert out["report"]["monthly_leftover"] == 226566 and out["report"]["required_cut"] == 260000 - 226566
    assert out["goal_proposal"] == P1_GOAL | {"monthly_required": 260000}           # 필요 월 저축액은 코드가 계산
    assert seen["check"]["remaining_gap"] == 0 and seen["check"]["feasible"]
    assert fb["validation_final"]["ok"] and [q["fact"] for q in fb["questions"]] == ["H2", "G1"]
    assert rec["goal"] == P1_GOAL and rec["goal_source"] == "agent" and rec["goal_edits"] == []
    assert not any(t["name"] == "check_goal" for t in fb["tools"][:meta["harness_tool_calls"]])
    assert meta["tool_calls"] == sum(1 for t in fb["tools"][meta["harness_tool_calls"]:] if t["name"] != "check_goal")
    assert '"목표": {"name": "일본 여행 (2주)"' in seen["weekly"]                        # 주간은 만든 목표를 기준으로
    s = score(rec)
    assert s["report"]["ok"] and s["goal"]["asked"] == ["goal"] and s["goal"]["monthly_required"] == 260000


def _onboarding_ctx(today=ONBOARD):
    from spending_agent.baseline.harness import FeedbackCtx, verify_feedback
    from spending_agent.baseline.tools import ToolBox, View
    from spending_agent.demo.generator import build_world, load_persona
    from spending_agent.demo.responses import with_goal
    p = with_goal(load_persona("P1"), None)
    w = build_world(p)
    box = ToolBox(View(p, w, list(w.batches["onboarding"]), today - dt.timedelta(days=1), today), max_questions=5)
    return FeedbackCtx(today.isoformat(), "onboarding", "2026-12-06", box, lambda o: verify_feedback(o, box.results()))


def test_onboarding_gates_need_report_numbers_and_goal_check():
    agent, board, ctx = SwarmAgent(dry_run_llm()), Board(), _onboarding_ctx()
    assert "set_report" in agent._c_propose_goal(ctx, board, P1_GOAL)["error"]              # 보고서 먼저
    assert "300000" in agent._c_set_report(ctx, board, {"monthly_leftover": 300000})["error"]   # 계산 안 한 숫자
    agent._c_calculate_many(ctx, board, {"expressions": ["(353500 + 145400 + 180800) // 3"]})
    assert agent._c_set_report(ctx, board, {"monthly_leftover": 226566})["ok"]
    assert "deadline" in agent._c_propose_goal(ctx, board, P1_GOAL | {"deadline": "4월 말"})["error"]
    assert agent._c_propose_goal(ctx, board, P1_GOAL)["required_cut"] == 33434
    assert "check_goal" in agent._c_record_review(ctx, board, {"ok": True, "reason": "좋다"})["error"]
    assert "리뷰" in agent._respond(board, {"message": "목표안이에요"})["error"]            # 리뷰 전 목표안은 못 보낸다
    check = agent._c_check_goal(ctx, board, {})
    assert check["remaining_gap"] == 33434 and not check["feasible"]                     # 제안이 없으면 못 닿는다
    assert agent._c_record_review(ctx, board, {"ok": True, "reason": "여지 없음, 남은 부족분 33,434원"})["ok"]
    out = agent._respond(board, {"message": "목표안이에요"})["out"]
    assert out["goal_proposal"]["monthly_required"] == 260000 and out["report"]["required_cut"] == 33434
    agent._c_calculate_many(ctx, board, {"expressions": ["226566 - 10000"]})
    agent._c_set_report(ctx, board, {"monthly_leftover": 216566})                           # 남는 돈이 바뀌면
    assert board.goal_proposal == {} and board.review == {}                                # 목표안·리뷰를 다시 한다



# ------------------------------------------------------------------ PR #22 사후 리뷰 반영
def test_report_leftover_must_be_calculated_not_raw_tool_number():
    agent, board, ctx = SwarmAgent(dry_run_llm()), Board(), _onboarding_ctx()
    ctx.tools.call("flow_summary", {})
    raw = ctx.tools.log[-1]["output"]["value"]["months"][-1]["수입"]                 # 가공 전 합계 (도구 결과에는 있다)
    assert "직접 계산" in agent._c_set_report(ctx, board, {"monthly_leftover": raw})["error"]


def test_report_months_must_be_consistent():
    agent, board, ctx = SwarmAgent(dry_run_llm()), Board(), _onboarding_ctx()
    agent._c_calculate_many(ctx, board, {"expressions": ["2330000 - 1976500", "2330000 - 2149200", "(353500 + 180800) // 2"]})
    bad = {"monthly_leftover": 267150, "months": [{"month": "2026-10", "income": 2330000, "spending": 1976500, "leftover": 180800}]}
    assert "다르다" in agent._c_set_report(ctx, board, bad)["error"]                   # 수입 − 지출 ≠ 남는 돈
    avg_bad = {"monthly_leftover": 353500, "months": [
        {"month": "2026-10", "income": 2330000, "spending": 1976500, "leftover": 353500},
        {"month": "2026-11", "income": 2330000, "spending": 2149200, "leftover": 180800}]}
    assert "평균" in agent._c_set_report(ctx, board, avg_bad)["error"]
    ok = {**avg_bad, "monthly_leftover": 267150}
    assert agent._c_set_report(ctx, board, ok)["ok"]


def test_goal_uses_fixed_saved_not_llm_value():
    agent, board, ctx = SwarmAgent(dry_run_llm()), Board(), _onboarding_ctx()
    agent.memory["fixed_answers"] = {"saved": 800000}
    agent._c_calculate_many(ctx, board, {"expressions": ["(353500 + 145400 + 180800) // 3"]})
    agent._c_set_report(ctx, board, {"monthly_leftover": 226566})
    agent._c_propose_goal(ctx, board, P1_GOAL | {"current_saved": 100000})
    assert board.goal_proposal["current_saved"] == 800000


# ------------------------------------------------------------------ 월 저축 기억 (P1: 26일 적금을 끝까지 몰라 검산 불가)
def _board_texts(pid, until, understand_reply):
    seen = []

    def policy(system, transcript, tools):
        if not tools:
            return understand_reply()
        seen.append(transcript[0]["text"])
        return _call("respond_to_user", {"message": "확인했어요."}) if _role(system) == "counselor" \
            else _call("handoff_to_counselor", {"reason": "끝"})

    agent = SwarmAgent(ScriptedLLM(policy))
    run(pid, agent, until)
    boards = [json.loads(t.split("[작업판]\n", 1)[1].split("\n[받은 바통]", 1)[0])["규칙 전처리"]
              for t in seen if "규칙 전처리" in t]
    return agent, boards


def test_unknown_regular_outflow_is_flagged_for_one_question():
    _, boards = _board_texts("P1", ONBOARD, _understand_reply)
    need = boards[0]["목표"]["용도 확인 필요"]
    assert {"amount": 200000, "days_of_month": [26]} in need          # 여행 적금 (아직 모름)
    assert "확인된 월 저축" not in boards[0]["목표"]


def test_confirmed_saving_transfer_is_remembered_and_summed_by_code():
    def reply():
        return Step(text=json.dumps({"profile_updates": [], "patterns": [], "questions_for_next": [],
                                     "transfer_purposes": [
                                         {"direction": "출금", "amount": "200,000", "purpose": "여행 적금", "is_saving": True},
                                         {"direction": "출금", "amount": 650000, "purpose": "월세", "is_saving": "false"},
                                         {"direction": "출금", "amount": "많이", "purpose": "?"}]},
                                    ensure_ascii=False))

    agent, boards = _board_texts("P1", D(2026, 12, 6), reply)
    assert agent.memory["transfers"]["출금|200000"]["is_saving"] is True
    assert agent.memory["transfers"]["출금|650000"]["is_saving"] is False
    assert len(agent.memory["transfers"]) == 2                       # 금액이 숫자가 아니면 버린다
    weekly = boards[-1]["목표"]
    assert weekly["확인된 월 저축"] == 200000 and "여행 적금 200,000" in weekly["확인된 월 저축 계산"]
    assert all(g["amount"] not in (200000, 650000) for g in weekly.get("용도 확인 필요", []))
    groups = {g["amount"]: g.get("purpose") for g in boards[-1]["이름 없는 이체"] if g["direction"] == "출금"}
    assert groups[200000] == "여행 적금"


def test_transfer_purposes_survive_qa_cap():
    agent = SwarmAgent(ScriptedLLM(lambda *a: Step()))
    agent._apply_understanding({"transfer_purposes": [{"direction": "출금", "amount": 200000, "purpose": "적금",
                                                       "is_saving": True}]}, "replies-2026-12-01")
    for i in range(20):                                               # 질문·답이 상한(5)을 넘게 쌓여도
        agent.memory["qa"] = (agent.memory["qa"] + [{"q": i}])[-5:]
    assert agent.memory["transfers"]["출금|200000"]["evidence"] == "replies-2026-12-01"
    assert "이체 용도" in agent._memory_text("analyst") and "적금" in agent._memory_text("strategist")


# ------------------------------------------------------------------ 같은 질문 막기 (P1: 웹툰패스 7번, 소리랑 4번)
def _ask_ctx(questions=()):
    from types import SimpleNamespace
    calls = []
    box = SimpleNamespace(questions=list(questions), log=[],
                          call=lambda name, args: calls.append(args) or {"ok": True, "user_answer": "새 답"})
    return SimpleNamespace(today="2026-12-13", tools=box), calls


def test_same_target_is_not_asked_again_across_feedbacks():
    agent = SwarmAgent(ScriptedLLM(lambda *a: Step()))
    agent._today = "2026-12-13"
    agent.memory["answered"] = [{"date": "2026-12-06", "target": "웹툰패스 2026-12-05 결제",
                                 "answer": "무료체험만 하려고 했는데 결제됐네요."}]
    ctx, calls = _ask_ctx()
    out = agent._domain("analyst", ctx, Board(), "ask_user",
                        {"target": "웹툰패스 무료체험 후 결제 TB8D00984B3", "question": "계속 쓰실 건가요?"})
    assert out["duplicate"] and out["user_answer"].startswith("무료체험만") and out["asked_on"] == "2026-12-06"
    assert calls == []                                               # 유저에게 다시 묻지 않음, 질문 한도도 그대로
    out = agent._domain("analyst", ctx, Board(), "ask_user",
                        {"target": "매달 26일 200,000원 출금", "question": "저축인가요?"})
    assert out == {"ok": True, "user_answer": "새 답"} and len(calls) == 1   # 다른 대상은 묻는다


def test_same_target_within_one_feedback_and_unknown_retried_once():
    agent = SwarmAgent(ScriptedLLM(lambda *a: Step()))
    agent._today = "2026-12-13"
    ctx, _ = _ask_ctx([{"target": "소리랑 뮤직 정기결제", "question": "해지하셨나요?", "answer": "해지를 안 했네요."}])
    assert agent._domain("analyst", ctx, Board(), "ask_user", {"target": "소리랑·무비온 해지 진행"})["duplicate"]
    agent.memory["answered"] = [{"date": "2027-01-10", "target": "2027-01-16 출금 100,000원", "answer": "잘 모르겠어요."}]
    ask = {"target": "이름 없는 100,000원 출금 TAC7BF9014A", "question": "용도가 뭔가요?"}
    assert "duplicate" not in agent._domain("analyst", ctx, Board(), "ask_user", ask)   # 모르겠다 → 한 번은 다시
    agent.memory["answered"].append({"date": "2027-01-17", "target": ask["target"], "answer": "잘 모르겠어요."})
    assert agent._domain("analyst", ctx, Board(), "ask_user", ask)["duplicate"]         # 두 번 모르면 그만


def test_answered_is_kept_longer_than_qa():
    def reply():
        return _understand_reply()
    agent, _ = _board_texts("P1", D(2026, 12, 20), reply)
    assert len(agent.memory["qa"]) <= 5 and len(agent.memory["answered"]) >= len(agent.memory["qa"])


# ------------------------------------------------------------------ 보호 지출 · 쿨다운 (reviewer 대신 코드가 막는다)
def _propose_agent(today="2027-01-10"):
    agent = SwarmAgent(ScriptedLLM(lambda *a: Step()))
    agent._today = today
    ctx = _ctx(_ok("calculate", {"result": 13500}))
    return agent, ctx


def _propose(agent, ctx, target, action="해지"):
    return agent._c_propose_action(ctx, Board(), {"target": target, "action": action, "saving_monthly": 13500,
                                                  "per_week": 1, "text": "t"})


def test_protected_spending_is_blocked_by_code():
    agent, ctx = _propose_agent()
    agent._protect("씨네박스", "고정 답변")
    agent._apply_understanding({"protected_items": ["보험 (갱신형이어도 유지)"]}, "replies-2027-01-24")
    out = _propose(agent, ctx, "씨네박스 OTT")
    assert not out["ok"] and "보호 지출(씨네박스" in out["error"]
    assert not _propose(agent, ctx, "든든생명보험(주)")["ok"]                 # '보험' 이 이름에 들어 있음
    assert _propose(agent, ctx, "무비온")["ok"]


def test_cooldown_after_reject_accept_hold():
    agent, ctx = _propose_agent("2027-01-10")
    agent.memory["decisions"] = [
        {"date": "2026-12-20", "target": "옷장마켓", "action": "상한 정하기", "decision": "거절"},
        {"date": "2026-12-13", "target": "한끼배달 주말 이용", "action": "줄이기", "decision": "수락"},
        {"date": "2026-12-20", "target": "카페·간식/커피", "action": "줄이기", "decision": "보류"}]
    assert "거절" in _propose(agent, ctx, "옷장마켓", "줄이기")["error"]          # 거절: 그 대상 전체
    assert "수락" in _propose(agent, ctx, "주말 한끼배달", "줄이기")["error"]     # 수락: 같은 행동
    assert _propose(agent, ctx, "한끼배달", "상한 정하기")["ok"]     # 다른 행동은 된다
    assert _propose(agent, ctx, "커피", "줄이기")["ok"]                          # 보류 14일 지남
    agent._today = "2026-12-27"
    assert "보류" in _propose(agent, ctx, "커피", "줄이기")["error"]


def test_fixed_answer_protected_synced_on_onboarding():
    agent = SwarmAgent(ScriptedLLM(c08_policy()))
    run("P1", agent, ONBOARD)
    assert any(p["name"] == "씨네박스" and p["source"] == "고정 답변" for p in agent.memory["protected"])
    assert "보호 지출 (제안 금지)" in agent._memory_text("strategist")


# ------------------------------------------------------------------ LLM 2명 (상담·관리) + 코드 게이트 (실험)
def test_duo_runs_with_advisor_then_manager():
    from spending_agent.agent.duo import DuoAgent
    roles = []

    def policy(system, transcript, tools):
        if not tools:
            return _understand_reply()
        roles.append("advisor" if "(advisor)" in system else "manager")
        return _call("respond_to_user", {"message": "확인했어요."})

    rec = dataclasses.asdict(run("P1", DuoAgent(ScriptedLLM(policy)), D(2026, 12, 6)))
    k = roles.index("manager")                                       # 게이트가 되돌리면 같은 역할이 한 번 더 응답한다
    assert set(roles[:k]) == {"advisor"} and set(roles[k:]) == {"manager"}
    assert all(f["output"]["message"] == "확인했어요." for f in rec["feedbacks"])
    assert all(not any(t["name"].startswith("handoff_to_") for t in f["tools"]) for f in rec["feedbacks"])


def test_duo_gate_needs_gap_check_once_then_allows():
    from types import SimpleNamespace

    from spending_agent.agent.duo import DuoAgent
    agent = DuoAgent(ScriptedLLM(lambda *a: Step()))
    ctx = SimpleNamespace(kind="weekly", today="2026-12-13", tools=SimpleNamespace(log=[]))
    board, nudged = Board(), set()
    board.proposals = [{"target": "무비온", "action": "해지", "saving_monthly": 13500}]
    assert "check_gap_coverage" in agent._gate(ctx, board, nudged)["error"]
    assert agent._gate(ctx, board, nudged) is None and board.review["auto"]         # 두 번째는 조건부로 통과
    board.gap = {"remaining_gap": 5000, "calc": "c"}
    board.issues = {"a": {"target": "주말 배달", "status": "그대로"}}
    assert "주말 배달" in agent._gate(ctx, board, set())["error"]                     # 후보 남음 → 한 번 되돌림


def test_duo_flags_due_charges_and_onboarding_allows_only_due_cancel():
    from types import SimpleNamespace

    from spending_agent.agent.duo import DuoAgent, _next_charge
    assert _next_charge("2026-11-03") == "2026-12-03" and _next_charge("2027-01-31") == "2027-02-28"
    seen = []

    def policy(system, transcript, tools):
        if not tools:
            return _understand_reply()
        seen.append(transcript[0]["text"])
        return _call("respond_to_user", {"message": "확인했어요."})

    run("P1", DuoAgent(ScriptedLLM(policy)), ONBOARD)
    board = json.loads(seen[0].split("[작업판]\n", 1)[1].split("\n[하네스 메모]", 1)[0])["규칙 전처리"]
    due = {d["merchant"]: d["next_date"] for d in board["결제 임박"]}
    assert due.get("무비온") == "2026-12-03"                       # 12/1 가입 → 12/6 피드백 전에 결제

    agent = DuoAgent(ScriptedLLM(lambda *a: Step()))
    agent._today = "2026-12-01"
    b = Board()
    b.precomputed = {"결제 임박": [{"merchant": "무비온", "next_date": "2026-12-03"}]}
    ctx = SimpleNamespace(kind="onboarding", today="2026-12-01", tools=SimpleNamespace(log=[
        {"name": "calculate", "args": {}, "output": {"status": "ok", "value": {"result": 13500}}}]))
    args = {"action": "해지", "saving_monthly": 13500, "text": "t"}
    assert agent._c_propose_action(ctx, b, {**args, "target": "무비온"})["ok"]
    assert not agent._c_propose_action(ctx, b, {**args, "target": "주말 배달", "action": "줄이기", "per_week": 1})["ok"]
    b2 = Board()
    b2.precomputed = b.precomputed
    b2.issues = {"x": {"target": "무비온 OTT", "status": "새로 생김"}}
    assert "결제 임박: 무비온 2026-12-03" in agent._gate(ctx, b2, set())["error"]       # 제안 없으면 한 번 되돌림


def test_duo_manager_compares_plans_with_code_numbers_and_attribution():
    from spending_agent.agent.duo import DuoAgent
    from spending_agent.search import smartchoice
    outs = []

    def policy(system, transcript, tools):
        if not tools:
            return _understand_reply()
        if "(advisor)" in system:
            return _call("respond_to_user", {"message": "확인했어요."})
        done = tool_outputs(transcript)
        if not done:
            return _call("compare_plans", {"activities": ["sns_web"], "outside": "1h", "wifi": "half", "shared": False})
        if len(done) == 1:
            return _call("compare_plans", {"activities": ["sns_web"], "outside": "1h", "wifi": "half",
                                           "shared": True, "reimbursed": 12345})
        outs.extend(done)
        return _call("respond_to_user", {"message": "요금제를 비교해 봤어요."})

    rec = dataclasses.asdict(run("P1", DuoAgent(ScriptedLLM(policy)), D(2026, 12, 6)))
    first, invented = outs[0], outs[1]
    assert first["ok"] and "132,000" in first["own_cost_calc"]                    # 거래에서 찾은 통신비
    assert first["spec"]["data_gb_min"] > 0 and first["status"] in ("saving", "current_cheaper", "no_match")
    assert not invented["ok"] and "reimbursed" in invented["error"]                  # 지어낸 금액은 거부
    weekly = rec["feedbacks"][1]
    assert weekly["output"]["message"].endswith(smartchoice.ATTRIBUTION)
    assert any(t["name"] == "compare_plans" for t in weekly["tools"])


def test_duo_plan_compare_can_be_turned_off():
    from types import SimpleNamespace

    from spending_agent.agent.duo import DuoAgent
    agent = DuoAgent(ScriptedLLM(lambda *a: Step()), plan_search=None)
    out = agent._c_compare_plans(SimpleNamespace(tools=SimpleNamespace(log=[])), Board(), {})
    assert not out["ok"] and "링크" in out["error"]


def test_duo_advisor_uses_code_cashflow_for_report():
    from spending_agent.agent.duo import DuoAgent
    outs = []

    def policy(system, transcript, tools):
        if not tools:
            return _understand_reply()
        done = tool_outputs(transcript)
        if not done:
            return _call("cashflow_report", {"saving_amounts": [123456]})
        if len(done) == 1:
            return _call("ask_user", {"target": "매달 26일 200,000원 출금",
                                      "question": "매달 26일 200,000원 출금은 어떤 용도인가요?"})
        if len(done) == 2:
            return _call("cashflow_report", {"saving_amounts": [200000]})
        if len(done) == 3:
            r = done[2]
            return _call("set_report", {"monthly_leftover": r["monthly_leftover"],
                                        "months": [{k: m[k] for k in ("month", "income", "spending", "leftover")}
                                                   for m in r["months"]]})
        outs.extend(done)
        return _call("respond_to_user", {"message": "보고서를 만들었어요."})

    rec = dataclasses.asdict(run("P1", DuoAgent(ScriptedLLM(policy)), ONBOARD))
    assert not outs[0]["ok"] and "200,000" in outs[0]["error"]           # 없는 출금 금액은 거부
    assert outs[2]["monthly_leftover"] == 226567 and outs[3]["ok"]       # 확인 답 뒤 코드 계산값은 set_report 통과
    assert rec["feedbacks"][0]["output"]["report"]["monthly_leftover"] == 226567


def test_duo_plan_check_signal_nudges_once_then_waits():
    from spending_agent.agent.duo import DuoAgent
    replies = []

    def policy(system, transcript, tools):
        if not tools:
            return _understand_reply()
        replies.append([o for o in tool_outputs(transcript) if o.get("error")])
        return _call("respond_to_user", {"message": "확인했어요."})

    agent = DuoAgent(ScriptedLLM(policy))
    run("P1", agent, D(2026, 12, 13))
    nudges = [e for r in replies for e in r if "요금제 점검 후보" in e["error"]]
    assert len(nudges) == 2                                   # 비교를 못 했으면 쿨다운 없이 다음 주에도 권한다
    assert agent.memory["plan_check"] == {"date": "2026-12-13", "status": "권유", "tries": 2}
    replies.clear()
    run("P1", agent2 := DuoAgent(ScriptedLLM(policy)), D(2026, 12, 27))
    nudges = [e for r in replies for e in r if "요금제 점검 후보" in e["error"]]
    assert len(nudges) == 3 and agent2.memory["plan_check"]["status"] == "보류"   # 세 번 권해도 안 되면 보류 → 8주 조용
    assert DuoAgent(ScriptedLLM(policy), plan_search=None)._plan_signal(None) is None    # 비교를 끄면 신호도 없음


def _rows_ctx(today, kind, rows):
    from types import SimpleNamespace
    return SimpleNamespace(today=today, kind=kind, next_feedback=None,
                           tools=SimpleNamespace(view=SimpleNamespace(rows=rows), log=[]))


def _row(date, kind, cat, amount, name="x"):
    return {"날짜": date, "타입": kind, "대분류": cat, "소분류": "", "내용": name, "금액": amount, "결제수단": ""}


def test_duo_weekly_budget_and_month_surplus_by_code():
    from spending_agent.agent.duo import DuoAgent
    agent = DuoAgent(ScriptedLLM(lambda *a: Step()))
    rows = [_row("2026-11-25", "수입", "급여", 2000000), _row("2026-11-05", "지출", "식비", -600000, "식당"),
            _row("2026-11-03", "지출", "문화·여가", -10000, "OTT"),                      # 반복결제는 변동 지출에서 뺀다
            _row("2026-12-02", "지출", "식비", -70000, "식당"), _row("2026-12-25", "수입", "급여", 2000000),
            _row("2026-12-20", "지출", "식비", -300000, "식당")]
    rec = {"recurring": [{"merchant": "OTT"}]}
    w = agent._weekly_budget(_rows_ctx("2026-12-06", "weekly", rows), rec, 1500000)
    # 11월 남는 돈 1,390,000 → 모자란 월 금액 110,000. 변동 지출 600,000 → (600,000 − 110,000) × 7 / 30 ≈ 114,300
    assert w["이번 주 목표"] == 114300 and w["지난 7일 변동 지출"] == 70000 and w["남거나 넘은 돈"] == 44300
    s = agent._month_surplus(_rows_ctx("2026-12-31", "monthly", rows), rec, 1500000)
    assert s["이번 달 남는 돈"] == 1630000 and s["더 모을 수 있는 돈"] == 130000             # 2,000,000 − 370,000 − 1,500,000
    assert agent._month_surplus(_rows_ctx("2026-12-31", "monthly", rows), rec, 1700000) is None
    assert agent._month_surplus(_rows_ctx("2026-12-27", "weekly", rows), rec, 1500000) is None


def test_duo_compare_plans_rejects_empty_usage_and_hints_settlement():
    from spending_agent.agent.duo import DuoAgent
    outs = []

    def policy(system, transcript, tools):
        if not tools:
            return _understand_reply()
        if "(advisor)" in system:
            return _call("respond_to_user", {"message": "확인했어요."})
        done = tool_outputs(transcript)
        steps = [{"activities": [], "measured_gb_monthly": 0},
                 {"activities": ["sns_web"], "outside": "1h", "wifi": "half", "shared": True},
                 {"activities": ["sns_web"], "outside": "1h", "wifi": "half", "shared": True, "reimbursed": 99000,
                  "contract_left_months": 0}]
        if len(done) < len(steps):
            return _call("compare_plans", steps[len(done)])
        outs.extend(done)
        return _call("respond_to_user", {"message": "확인했어요."})

    run("P1", DuoAgent(ScriptedLLM(policy)), D(2026, 12, 6))
    empty, hinted, done = outs[:3]
    assert empty["status"] == "needs_info" and "지어내지" in empty["error"]           # 실측 0GB 는 답이 아니다
    assert hinted["settlement_candidate"]["monthly"] == 99000                       # 33,000 × 3건이 매달
    assert done["ok"] and done["own_cost"] == 33000                                 # 후보 금액은 계산값으로 인정


def test_duo_onboarding_due_nudge_without_issue():
    from types import SimpleNamespace

    from spending_agent.agent.duo import DuoAgent
    agent = DuoAgent(ScriptedLLM(lambda *a: Step()))
    agent._today = "2026-12-01"
    b = Board()
    b.precomputed = {"결제 임박": [{"merchant": "무비온", "next_date": "2026-12-03"}]}
    ctx = SimpleNamespace(kind="onboarding", today="2026-12-01", tools=SimpleNamespace(log=[]))
    assert "무비온 2026-12-03" in agent._gate(ctx, b, set())["error"]               # 쟁점이 없어도 가입 때는 되돌림
    weekly = SimpleNamespace(kind="weekly", today="2026-12-06", tools=SimpleNamespace(log=[]))
    assert agent._gate(weekly, Board(), set()) is None


def test_duo_safe_finish_drops_unverified_numbers():
    from types import SimpleNamespace

    from spending_agent.agent.duo import SAFE_MESSAGE, DuoAgent
    out = {"message": "월 99,999원 아껴요", "suggestions": [{"text": "배달 줄이면 월 99,999원"}, {"text": "무비온 해지"}],
           "report": {"monthly_leftover": 226567}, "issues": []}
    ctx = SimpleNamespace(verify=lambda o: {"ok": "99,999" not in str(o) and "99999" not in str(o)})
    meta = {}
    safe = DuoAgent._safe_finish(ctx, out, {"bad": ["99999"]}, meta)
    assert safe["message"] == SAFE_MESSAGE and [x["text"] for x in safe["suggestions"]] == ["무비온 해지"]
    assert safe["report"] == out["report"] and meta["safe_finish"]["dropped_suggestions"] == 1
