"""케이스 6(DynamicBrain): 온보딩 Q&A 활용, 주간 선택 스폰·즉시 판정/제안, 월간 3종 재검토, 정보 차단, 검색 격리(docs/06)."""
from __future__ import annotations

import datetime as dt
import json

import pytest
from consent_helpers import allowed_ai

from spending_agent.baseline.llm import ScriptedLLM, Step, ToolCall
from spending_agent.coach.brains import Draft, gates
from spending_agent.coach.brains.dynamic import DynamicBrain
from spending_agent.coach.brains.multi import MultiBrain
from spending_agent.coach.brains.search_tools import build_search_tools
from spending_agent.coach.engine import candidates as C
from spending_agent.coach.engine.rules import RuleEngine
from spending_agent.coach.service import UNKNOWN, CoachService
from spending_agent.coach.sim import stub
from spending_agent.coach.sim.run import simulate
from spending_agent.coach.sim.score import score
from spending_agent.coach.store import Store

D0 = "2026-12-01T00:00:00"
SUN1, SUN2, MONTH = dt.date(2026, 12, 6), dt.date(2026, 12, 13), dt.date(2026, 12, 31)
GOAL = {"name": "여행", "amount": 1_000_000, "deadline": "2027-04-30", "current_saved": 0}
SECRET = "비밀하소연원문"


def row(tid, day, use="배달", name="한끼배달", amount=-20_000, time="19:00"):
    return {"거래ID": tid, "날짜": day, "시간": time, "타입": "지출", "대분류": "식비", "소분류": use,
            "내용": name, "금액": amount, "결제수단": "카드", "메모": ""}


def history():
    days = [dt.date(2026, 9, 1) + dt.timedelta(days=d) for d in range(91)]
    out = [row(f"H{n}", d.isoformat()) for n, d in enumerate(days) if d.weekday() in (1, 5)]
    out += [row(f"T{n}", d.isoformat(), "택시", "모두택시", -10_000, "09:00") for n, d in enumerate(days) if d.weekday() in (0, 3)]
    out += [row(f"F{n}", d.isoformat(), "카페", "동네카페", -5_000, "14:00") for n, d in enumerate(days) if d.weekday() == 2]
    return out


def onboard_service(brain, *, life="회사원, 10시 출근, 외근 가끔", worry="택시가 너무 잦아요", keep="동네카페요", reason_text="귀찮아서"):
    sv = CoachService(Store(), "u", RuleEngine(), brain)
    sv.connect(["거래", "가맹점"], [], history(), D0)
    sv.set_ai_consent(True, ["거래", "가맹점"], D0)
    while (qs := sv.questions(D0)):
        for q in qs:
            if q["kind"] == "fixed" and q["target"] == "생활":
                sv.answer(q["question_id"], D0, text=life)
            elif q["kind"] == "fixed" and q["target"] == "고민":
                sv.answer(q["question_id"], D0, text=worry)
            elif q["kind"] == "fixed" and q["target"] == "지키고 싶은 지출":
                sv.answer(q["question_id"], D0, text=keep)
            elif q["kind"] == "reason":
                sv.answer(q["question_id"], D0, text=reason_text)
            elif q["kind"] == "goal":
                sv.answer(q["question_id"], D0, text="여행, 1,000,000원, 2027-04-30까지요.")
            else:
                sv.answer(q["question_id"], D0, choices=[UNKNOWN])
    sv.onboarding(D0)
    sv.set_goal(at="2026-12-01T00:10:00", **GOAL)
    return sv


def texts_for(llm: ScriptedLLM, role: str) -> str:
    return "\n".join(t["text"] for x in llm.inputs if stub.role_of(x["system"]) == role
                     for t in x["transcript"] if t["role"] in ("user", "tool"))


# ---------------------------------------------------------------- 1. 온보딩 Q&A 활용 + 후보 정렬
def test_onboarding_passes_fixed_life_and_worry_to_judge_and_aligns_candidates():
    llm = ScriptedLLM(stub.policy, model="stub")
    sv = onboard_service(DynamicBrain(llm, RuleEngine()), life="10시 출근, 외근 가끔", worry="택시가 신경 쓰여요", keep="동네카페요")

    # Analyst 가 fixed(생활·고민)를 읽어 정규화했고, Issue Judge 가 생활·고민 맥락을 받았다 (지키고 싶은 지출 원문은 제외)
    analyst_in = texts_for(llm, "analyst")
    judge_in = texts_for(llm, "issue_judge")
    assert "10시 출근" in analyst_in and "택시가 신경 쓰여요" in analyst_in
    assert "10시 출근" in judge_in and "택시가 신경 쓰여요" in judge_in
    assert "동네카페요" not in judge_in

    # 기존 MultiBrain 도 fixed(생활·고민)를 Reader 로 정규화해 Judge 에 전달한다
    llm_m = ScriptedLLM(stub.policy, model="stub")
    onboard_service(MultiBrain(llm_m, RuleEngine()), life="10시 출근", worry="택시 고민", keep="동네카페요")
    assert "10시 출근" in texts_for(llm_m, "judge") and "택시 고민" in texts_for(llm_m, "judge")
    assert "동네카페요" not in texts_for(llm_m, "judge")

    # 온보딩 후보 정렬: 이유 질문을 물은 용도 + 고민에 언급된 습관만 후보가 된다
    v = sv.store.view(D0)
    asked = {q["target"] for q, _ in v.answers if q["kind"] == "reason"}
    assert asked == {"배달", "택시", "카페"}
    # 만약 이유 질문이 배달·택시뿐이고 카페는 안 물었으면 카페는 제외, 단 고민에 '카페'를 적으면 포함된다
    only_two = tuple((q, a) for q, a in v.answers if q["kind"] != "reason" or q["target"] != "카페")
    v_no_cafe = __import__("dataclasses").replace(v, answers=only_two, goal=None, issues=())
    assert "카페" not in {c["target"] for c in C.onboarding(v_no_cafe) if c["type"] == C.HABIT}
    worry_cafe = tuple((q, {**a, "text": "카페 지출이 고민이에요"} if q["target"] == "고민" else a) for q, a in only_two)
    v_worry_cafe = __import__("dataclasses").replace(v_no_cafe, answers=worry_cafe)
    assert "카페" in {c["target"] for c in C.onboarding(v_worry_cafe) if c["type"] == C.HABIT}


# ---------------------------------------------------------------- 2. 주간 선택 스폰 + 지난 판정 유지
def test_weekly_selective_spawn_skips_unchanged_confirmed_issue_and_carries_verdict():
    llm = ScriptedLLM(stub.policy, model="stub")
    sv = onboard_service(DynamicBrain(llm, RuleEngine()))
    # 1주차: 배달·택시 모두 코멘트 → 둘 다 확정·판정
    for n, d in enumerate((2, 3, 4)):
        sv.add_day([row(f"W1D{n}", f"2026-12-0{d}", "배달"), row(f"W1T{n}", f"2026-12-0{d}", "택시", "모두택시", -10_000, "09:00")],
                   f"2026-12-0{d}T21:00:00")
        sv.comment(f"W1D{n}", "귀찮아서", f"2026-12-0{d}T22:00:00")
        sv.comment(f"W1T{n}", "늦잠", f"2026-12-0{d}T22:00:00")
    r1 = sv.weekly(SUN1)
    assert not r1["meta"].get("safe")
    confirmed = {i["target"]: i["issue_id"] for i in r1["issues"] if i["certainty"] == "확정"}
    assert {"배달", "택시"} <= set(confirmed)

    # 2주차: 배달만 새 코멘트 추가, 택시는 평소 주 금액(2건=2만원) 유지·새 코멘트 없음 → 택시 Judge 생략 + 지난 판정 유지
    sv.add_day([row("W2D1", "2026-12-09", "배달"), row("W2T1", "2026-12-08", "택시", "모두택시", -10_000, "09:00"),
                row("W2T2", "2026-12-10", "택시", "모두택시", -10_000, "09:00")], "2026-12-10T21:00:00")
    sv.comment("W2D1", "귀찮아서", "2026-12-10T22:00:00")
    r2 = sv.weekly(SUN2)
    assert not r2["meta"].get("safe")
    taxi_id = confirmed["택시"]
    assert taxi_id in r2["meta"]["skipped_issues"]
    # 생략된 택시도 이전 판정('늦잠')을 추가 LLM 호출 없이 그대로 유지한다
    assert any(v["issue_id"] == taxi_id and v["reason"] == "늦잠" for v in r2["verdicts"])


# ---------------------------------------------------------------- 3. 같은 주 신규 확정 채택 → 즉시 판정·제안
def test_same_week_confirmed_adopt_allows_immediate_verdict_and_proposal():
    def scripted(system, transcript, tools):
        role, (_, d, _) = stub.role_of(system), stub.read_task(transcript)
        if role == "issue_judge" and d.get("kind") == "onboarding":
            return Step(text=json.dumps({"adopt": False}))                         # 온보딩에서 전부 탈락 → 주간 새 후보 테스트
        return stub.policy(system, transcript, tools)

    llm = ScriptedLLM(scripted, model="stub")
    sv = onboard_service(DynamicBrain(llm, RuleEngine()))
    assert sv.store.reports()[0]["issues"] == []

    # 1주차: 택시에 '늦잠' 3번 → REPEAT 후보(K1) 생성 → 같은 주에 확정 채택 + 판정 + 제안까지 한 번에!
    for n, d in enumerate((2, 3, 4)):
        sv.add_day([row(f"L{n}", f"2026-12-0{d}", "택시", "모두택시", -10_000, "09:00")], f"2026-12-0{d}T21:00:00")
        sv.comment(f"L{n}", "늦잠", f"2026-12-0{d}T22:00:00")
    r = sv.weekly(SUN1)
    assert not r["meta"].get("safe") and not r["meta"].get("gate")
    added = next(i for i in r["issues"] if i["target"] == "택시 · 늦잠")
    assert added["certainty"] == "확정" and added["status"] == "추가"
    assert any(v["issue_id"] == added["issue_id"] and v["reason"] == "늦잠" for v in r["verdicts"])
    assert any(p["issue_id"] == added["issue_id"] and p["target"] == "택시 · 늦잠" for p in r["proposals"])


# ---------------------------------------------------------------- 4. 월간 3종 전면 블라인드 재검토 (재판정·해결→종료·재오픈·누락 스캔)
def test_monthly_three_pillar_blind_review_reopen_close_and_missed():
    seen_monthly_kinds: list[tuple[str, str]] = []
    monthly_blind_ok = True

    def scripted(system, transcript, tools):
        nonlocal monthly_blind_ok
        role, (name, d, _) = stub.role_of(system), stub.read_task(transcript)
        if role == "issue_judge" and d.get("kind") == "monthly" and not name.startswith("제안승인:"):
            ik, item = d["item_kind"], d["item"]
            seen_monthly_kinds.append((ik, item.get("target") or item.get("issue_id", "")))
            if ik == "open_case":
                if any("last" in x for x in item.get("intents", [])):
                    monthly_blind_ok = False
                # 지난 주간 판정('인정 안 함')과 다르게 '인정'으로 바뀌어 확인 질문 유도
                vs = [{"reason": x["reason"], "verdict": "인정", "evidence": x["comment_ids"]}
                      for x in item.get("intents", []) if x.get("comment_ids")]
                return Step(text=json.dumps({"verdicts": vs}))
            if ik == "closed_or_solved" and item.get("last_status") == "종료":
                return Step(text=json.dumps({"reopen": {"reason": "최근 4주에도 계속 반복됨"}}))
            if ik == "closed_or_solved" and item.get("last_status") == "해결":
                return Step(text=json.dumps({"close": {"reason": "제안 없이 상황이 끝나 줄어듦"}}))
            if ik == "missed_use" and item.get("target") == "외식":
                return Step(text=json.dumps({"adopt": True, "certainty": "잠정"}))
            return Step(text=json.dumps({"adopt": False}))
        if role == "issue_judge" and d.get("kind") == "weekly" and d.get("item_kind") == "case":
            item = d["item"]
            if item["target"] == "택시":                                           # 주간에 조기 종료
                return Step(text=json.dumps({"close": {"reason": "일시적이라고 오판"}}))
        return stub.policy(system, transcript, tools)

    llm = ScriptedLLM(scripted, model="stub")
    sv = onboard_service(DynamicBrain(llm, RuleEngine()))
    # 1주차: 배달·택시 코멘트 → 배달은 확정·판정('인정 안 함'), 택시는 주간에 조기 종료
    for n, d in enumerate((2, 3, 4)):
        sv.add_day([row(f"LD{n}", f"2026-12-0{d}", "배달"), row(f"LT{n}", f"2026-12-0{d}", "택시", "모두택시", -10_000, "09:00")],
                   f"2026-12-0{d}T21:00:00")
        sv.comment(f"LD{n}", "귀찮아서", f"2026-12-0{d}T22:00:00")
    sv.weekly(SUN1)
    # 월중 외식 4건(코멘트 없음 → 주간 후보엔 안 떴지만 월간 missed_use 로 잡힘) + 택시 반복
    for n, d in enumerate((15, 17, 19, 21)):
        sv.add_day([row(f"O{n}", f"2026-12-{d}", "외식", "식당", -15_000, "19:30")], f"2026-12-{d}T21:00:00")
    rm = sv.monthly(MONTH)
    assert not rm["meta"].get("safe") and not rm["meta"].get("gate")
    assert monthly_blind_ok
    kinds = {k for k, _ in seen_monthly_kinds}
    assert {"open_case", "closed_or_solved", "missed_use"} <= kinds
    by_target = {i["target"]: i for i in rm["issues"]}
    assert by_target["택시"]["status"] == "유지"                                    # 조기 종료 → 월간 재오픈 성공!
    assert by_target["외식"]["status"] == "추가" and by_target["외식"]["certainty"] == "잠정"   # 누락 지출 월간 포착!
    assert any(q["target"] == "배달" for q in rm["questions"])                      # 월간 판정 변경 → 확인 질문 생성!

    # 주간에 reopen 을 시도하면 게이트가 차단한다
    v = sv.store.view("2026-12-13T21:00:00")
    b = __import__("spending_agent.coach.types", fromlist=["Board"]).Board(kind="weekly", view=v, next_feedback="2026-12-20")
    assert any("월간에만" in msg for msg in gates.ledger_problems(Draft(reopen=[{"issue_id": "I2", "reason": "다시"}]), b))


def test_monthly_converts_earlier_solved_issue_to_closed():
    """같은 달 주간에 '해결'된 쟁점도 월간 재검토에서 '종료'(저절로 끝남)로 전환할 수 있다."""
    def scripted(system, transcript, tools):
        role, (_, d, _) = stub.role_of(system), stub.read_task(transcript)
        if (role == "issue_judge" and d.get("kind") == "monthly"
                and d.get("item_kind") == "closed_or_solved" and d["item"].get("last_status") == "해결"):
            return Step(text=json.dumps({"close": {"reason": "제안 없이 방학으로 줄어듦"}}))
        return stub.policy(system, transcript, tools)

    llm = ScriptedLLM(scripted, model="stub")
    sv = onboard_service(DynamicBrain(llm, RuleEngine()))
    # 1주차~4주차 배달 지출 없음 → 12/27(4주차)에 배달이 '해결'됨 (제안 수락 없음)
    # 12/27 에는 stub 가 해결→종료를 하지 않게 하기 위해 직접 store ledger 에 '해결' 1건 기록 후 12/31 월간 검증
    deliv = next(i for i in sv.store.view(D0).issues if i["target"] == "배달")
    sv.store.add_ledger([{"issue_id": deliv["issue_id"], "feedback_at": "2026-12-27T21:00:00", "status": "해결",
                          "direction": None, "value": 0, "base": 20_000, "close_reason": None}])
    rm = sv.monthly(MONTH)
    assert not rm["meta"].get("safe") and not rm["meta"].get("gate")
    closed = next(i for i in rm["issues"] if i["issue_id"] == deliv["issue_id"])
    assert closed["status"] == "종료" and "실제 해결 확인과는 별도" in closed["close_reason"]


# ---------------------------------------------------------------- 5. Coach 이의 제기 → 해당 쟁점 1개만 재심
def test_coach_objection_rejudges_only_disputed_issue():
    rejudged: list[str] = []
    objected = False

    def scripted(system, transcript, tools):
        nonlocal objected
        role, (name, d, _) = stub.role_of(system), stub.read_task(transcript)
        if role == "issue_judge" and name.startswith("재심:"):
            rejudged.append(name)
            vs = [{"reason": x["reason"], "verdict": "인정", "evidence": x["comment_ids"]}
                  for x in d["item"].get("intents", []) if x.get("comment_ids")]
            return Step(text=json.dumps({"verdicts": vs}))
        if role == "issue_judge" and d.get("kind") == "weekly" and d.get("item_kind") == "case":
            item = d["item"]
            # 첫 판정에서는 첫 코멘트 1개만 근거로 제시 → 코치가 나머지 코멘트로 이의 제기 가능
            vs = [{"reason": x["reason"], "verdict": "인정 안 함", "evidence": x["comment_ids"][:1]}
                  for x in item.get("intents", []) if x.get("comment_ids")]
            return Step(text=json.dumps({"confirm": item["certainty"] == "잠정" and item["can_confirm"], "verdicts": vs}))
        if role == "coach" and d.get("kind") == "weekly" and not objected:
            objected = True
            target_case = next(c for c in d["cases"] if c["target"] == "배달")
            new_cid = target_case["comments"][-1]["comment_id"]
            return Step(text=json.dumps({**stub.speak(d), "objection": {"issue_id": target_case["issue_id"], "reason": "새 근거", "evidence": [new_cid]}}))
        return stub.policy(system, transcript, tools)

    llm = ScriptedLLM(scripted, model="stub")
    sv = onboard_service(DynamicBrain(llm, RuleEngine()))
    for n, d in enumerate((2, 3, 4)):
        sv.add_day([row(f"OD{n}", f"2026-12-0{d}", "배달"), row(f"OT{n}", f"2026-12-0{d}", "택시", "모두택시", -10_000, "09:00")],
                   f"2026-12-0{d}T21:00:00")
        sv.comment(f"OD{n}", "귀찮아서", f"2026-12-0{d}T22:00:00")
        sv.comment(f"OT{n}", "늦잠", f"2026-12-0{d}T22:00:00")
    r = sv.weekly(SUN1)
    assert not r["meta"].get("safe")
    assert len(rejudged) == 1 and r["meta"]["objections"] == 1                      # 이의 낸 쟁점 1개만 재심!
    deliv_id = next(i["issue_id"] for i in r["issues"] if i["target"] == "배달")
    assert any(v["issue_id"] == deliv_id and v["verdict"] == "인정" for v in r["verdicts"])


# ---------------------------------------------------------------- 6. 정보 차단 (V2): Issue Judge 원문 노출 0
def test_issue_judge_never_sees_raw_user_text():
    def clean_analyst(system, transcript, tools):
        role, (name, d, _) = stub.role_of(system), stub.read_task(transcript)
        if name == "코멘트 읽기":
            return Step(text=json.dumps({"groups": [{"use": u["use"], "n": 1 if u["intents"] else None, "name": "귀찮음",
                                                     "comment_ids": [c["comment_id"] for c in u["comments"]]} for u in d["uses"]], "contexts": []}))
        if role == "analyst":
            return Step(text=json.dumps({"contexts": [{"text": f"{a['target']}: 정리된사실", "start": d["today"], "end": None,
                                                       "ref": a["question_id"]} for a in d["new_answers"]]}))
        return stub.policy(system, transcript, tools)

    llm = ScriptedLLM(clean_analyst, model="stub")
    sv = onboard_service(DynamicBrain(llm, RuleEngine()), life=f"{SECRET} 직장인", worry=f"{SECRET} 고민",
                         keep=f"{SECRET} 동네카페", reason_text=f"{SECRET} 귀찮아서")
    for n, d in enumerate((2, 3, 4)):
        sv.add_day([row(f"S{n}", f"2026-12-0{d}", "배달")], f"2026-12-0{d}T21:00:00")
        sv.comment(f"S{n}", f"{SECRET} 배고파서", f"2026-12-0{d}T22:00:00")
    sv.weekly(SUN1)
    sv.monthly(MONTH)
    judge_seen = texts_for(llm, "issue_judge")
    assert judge_seen and SECRET not in judge_seen
    assert SECRET in texts_for(llm, "analyst") and SECRET in texts_for(llm, "coach")


# ---------------------------------------------------------------- 7. 검색 격리 (docs/06) + T1 공식 API
def test_search_tools_isolation_and_t1_compare_plans():
    panels: list[dict] = []
    fetched = []

    def fake_fetcher(spec):
        fetched.append(spec)
        return {"status": "ok", "as_of": "2026-12-01", "plans": [
            {"carrier": "KT", "name": "슬림15G", "monthly_price": 33_000, "data_gb": 15.0,
             "throttle_kbps": 1000, "data_text": "15GB+1Mbps", "age_limited": False}
        ]}

    tools = {t.name: t for t in build_search_tools(panels, plan_fetcher=fake_fetcher)}

    # T1: 본인 몫 미확인 시 needs_info, 외부 API 미호출
    res_need = tools["compare_plans"].run({"charged": 132_000, "shared": True, "lines": 4})
    assert res_need["status"] == "needs_info" and fetched == []

    # T1: 본인 몫 확인 시 Python 코드로 절감액 계산 + 출처 표기
    res_ok = tools["compare_plans"].run({"charged": 65_000, "shared": False, "data_gb_min": 10})
    assert res_ok["status"] == "saving" and res_ok["candidates"][0]["saving_monthly"] == 32_000
    assert "스마트초이스" in res_ok["attribution"] and len(fetched) == 1

    # T1 오프라인: 가짜 가격을 지어내지 않고 offline 반환
    off = {t.name: t for t in build_search_tools([])}["compare_plans"].run({"charged": 65_000, "shared": False})
    assert off["status"] == "offline" and off["candidates"] == []

    # T2: 허용 주제 → UI panels 에만 SearchPanelEvent 적재, 에이전트 반환값엔 URL/제목 없음!
    r_mob = tools["open_search_panel"].run({"topic": "mobile_plan"})
    r_pub = tools["open_search_panel"].run({"topic": "public_benefit"})
    assert r_mob["opened"] and r_pub["opened"] and len(panels) == 2
    assert "http" not in json.dumps(r_mob) and "smartchoice" not in json.dumps(r_mob)
    assert "http" not in json.dumps(r_pub) and "youthcenter" not in json.dumps(r_pub)
    assert any("smartchoice.or.kr" in s["uri"] for s in panels[0]["sources"])
    assert any("youthcenter.go.kr" in s["uri"] for s in panels[1]["sources"])

    # T2: 미확인·보류 사이트는 차단
    r_blocked = tools["open_search_panel"].run({"topic": "transit_pass"})
    assert not r_blocked["opened"] and len(panels) == 2

    # 전체 흐름 통합: Strategist 가 open_search_panel 을 불러도 DB·View·에이전트 프롬프트에 URL 이 0건!
    called_search = False

    def strat_search(system, transcript, tool_specs):
        nonlocal called_search
        role, (_, d, _) = stub.role_of(system), stub.read_task(transcript)
        if role == "strategist" and d.get("kind") == "weekly" and not called_search and any(t["name"] == "open_search_panel" for t in tool_specs):
            called_search = True
            return Step(calls=[ToolCall("s1", "open_search_panel", {"topic": "mobile_plan"})])
        return stub.policy(system, transcript, tool_specs)

    llm = ScriptedLLM(strat_search, model="stub")
    sv = onboard_service(DynamicBrain(llm, RuleEngine()))
    for n, d in enumerate((2, 3, 4)):
        sv.add_day([row(f"P{n}", f"2026-12-0{d}", "배달")], f"2026-12-0{d}T21:00:00")
        sv.comment(f"P{n}", "귀찮아서", f"2026-12-0{d}T22:00:00")
    r = sv.weekly(SUN1)
    assert called_search and len(sv.last_search_panels) == 1
    panel_url = sv.last_search_panels[0]["sources"][0]["uri"]
    assert "smartchoice.or.kr" in panel_url
    # DB 저장 리포트·View·에이전트 입력 어디에도 URL 이 들어가지 않았다 (docs/06)
    db_dump = json.dumps(sv.store.reports(), ensure_ascii=False, default=str)
    all_llm_in = json.dumps(llm.inputs, ensure_ascii=False, default=str)
    assert panel_url not in db_dump and "smartchoice.or.kr" not in db_dump
    assert panel_url not in all_llm_in and "smartchoice.or.kr" not in all_llm_in
    assert sv.last_search_panels[0]["panel_id"] in r["meta"]["search_panel_ids"]


# ---------------------------------------------------------------- 8. 파일럿 발견 4종 회귀 테스트
def test_reopen_habit_dedups_same_use_repeat_and_skips_completed_subscription():
    """월간에서 HABIT 재오픈과 동일 용도 REPEAT 채택이 겹치면 REPEAT 를 빼고, 해지 완료 구독은 재스캔하지 않는다."""
    seen_tools: dict[str, set[str]] = {}
    monthly_closed_targets: list[str] = []

    def scripted(system, transcript, tools):
        role, (name, d, _) = stub.role_of(system), stub.read_task(transcript)
        if role == "issue_judge" and not name.startswith("제안승인:"):
            seen_tools.setdefault(d["kind"], set()).update(t["name"] for t in tools)
            if d["kind"] == "weekly" and d.get("item_kind") == "case" and d["item"]["target"] == "택시":
                return Step(text=json.dumps({"close": {"reason": "임시 종료"}}))
            if d["kind"] == "monthly":
                if d.get("item_kind") == "closed_or_solved":
                    monthly_closed_targets.append(d["item"]["target"])
                    if d["item"]["target"] == "택시":
                        return Step(text=json.dumps({"reopen": {"reason": "계속 반복됨"}}))
                if d.get("item_kind") == "candidate" and d["item"]["target"] == "택시 · 늦잠":
                    vs = [{"reason": x["reason"], "verdict": "인정 안 함", "evidence": x["comment_ids"]}
                          for x in d["item"].get("intents", []) if x.get("comment_ids")]
                    return Step(text=json.dumps({"adopt": True, "certainty": "확정", "verdicts": vs}))
        return stub.policy(system, transcript, tools)

    llm = ScriptedLLM(scripted, model="stub")
    sv = onboard_service(DynamicBrain(llm, RuleEngine()))
    # 1주차: 택시 조기 종료 + 새 결제 구독 생성
    sv.add_day([row("SUB1", "2026-12-03", "구독", "웹툰패스", -4900, "10:00")], "2026-12-03T21:00:00")
    sv.weekly(SUN1)
    # 구독 해지 제안 수락 후 해결된 상태 기록 (4주 결제 0 → 월간 재스캔 제외 대상)
    sub_id = next(i["issue_id"] for i in sv.store.view("2026-12-06T21:00:00").issues if i["target"] == "웹툰패스")
    sv.store.add_proposal({"proposal_id": "S99", "issue_id": sub_id, "target": "웹툰패스", "action": "해지",
                           "strength": {}, "text": "해지", "effect": None, "proposed_at": "2026-12-06T21:00:00"})
    sv.store.add_reaction({"proposal_id": "S99", "decision": "수락", "reacted_at": "2026-12-07T09:00:00"})
    sv.store.add_ledger([{"issue_id": sub_id, "feedback_at": "2026-12-27T21:00:00", "status": "해결",
                          "direction": None, "value": 0, "base": None, "close_reason": None}])
    # 12월 중 택시 '늦잠' 3건 → 월간에 REPEAT 후보 '택시 · 늦잠' + 종료된 '택시' 재오픈 후보가 동시 등장
    for n, d in enumerate((15, 17, 19)):
        sv.add_day([row(f"MT{n}", f"2026-12-{d}", "택시", "모두택시", -10_000, "09:00")], f"2026-12-{d}T21:00:00")
        sv.comment(f"MT{n}", "늦잠", f"2026-12-{d}T22:00:00")
    rm = sv.monthly(MONTH)
    assert not rm["meta"].get("safe") and not rm["meta"].get("gate")
    targets = [(i["type"], i["target"], i["status"]) for i in rm["issues"]]
    assert (C.HABIT, "택시", "유지") in targets                                      # HABIT 재오픈 유지
    assert not any(t == "택시 · 늦잠" for _, t, _ in targets)                      # 중복 REPEAT 차단
    assert "웹툰패스" not in monthly_closed_targets                                # 해지 완료 구독 재스캔 생략
    # Issue Judge 도구 경계 확인 (Strategist 전용 effect·goal_plan 제거)
    assert seen_tools["onboarding"] == {"transactions"}
    assert seen_tools["weekly"] == {"transactions", "use_detail", "issue_history"}
    assert seen_tools["monthly"] == {"transactions", "use_detail", "issue_history"}


def test_targeted_gate_retry_reruns_only_failed_issue_judge():
    """게이트 되돌림 시 문제가 난 쟁점의 Issue Judge 만 다시 돌린다 (정상 쟁점은 재실행하지 않음)."""
    seen_targets: list[str] = []
    sabotaged = False

    def scripted(system, transcript, tools):
        nonlocal sabotaged
        role, (name, d, _) = stub.role_of(system), stub.read_task(transcript)
        if role == "issue_judge" and d.get("kind") == "weekly" and not name.startswith("제안승인:"):
            tgt = d["item"]["target"]
            seen_targets.append(tgt)
            if tgt == "택시" and not sabotaged:
                sabotaged = True
                cid = d["item"]["intents"][0]["comment_ids"][0]
                return Step(text=json.dumps({"confirm": True, "verdicts": [
                    {"reason": "없는이유이름", "verdict": "인정 안 함", "evidence": [cid]}
                ]}))
        return stub.policy(system, transcript, tools)

    llm = ScriptedLLM(scripted, model="stub")
    sv = onboard_service(DynamicBrain(llm, RuleEngine()))
    for n, d in enumerate((2, 3, 4)):
        sv.add_day([row(f"RD{n}", f"2026-12-0{d}", "배달"), row(f"RT{n}", f"2026-12-0{d}", "택시", "모두택시", -10_000, "09:00")],
                   f"2026-12-0{d}T21:00:00")
        sv.comment(f"RD{n}", "귀찮아서", f"2026-12-0{d}T22:00:00")
        sv.comment(f"RT{n}", "늦잠", f"2026-12-0{d}T22:00:00")
    r = sv.weekly(SUN1)
    assert not r["meta"].get("safe") and len(r["meta"]["gate"]) == 1
    assert seen_targets.count("택시") == 2 and seen_targets.count("배달") == 1     # 문제 난 택시만 재실행, 배달은 1회!


# ---------------------------------------------------------------- 9. PR #55 피드백 및 2차 파일럿 회귀 검증
def test_gate_blocks_closing_solved_issue_with_accepted_proposal_but_allows_spontaneous():
    """수락한 제안 성과로 해결된 쟁점은 게이트가 종료를 결정적으로 막고, 제안 없이 저절로 해결된 쟁점은 종료를 허용한다."""
    from spending_agent.coach.types import Board

    sv = onboard_service(DynamicBrain(stub.stub_llm(), RuleEngine()))
    issues = sv.store.view("2026-12-01T21:00:00").issues
    i_won = next(i["issue_id"] for i in issues if i["target"] == "배달")
    i_nat = next(i["issue_id"] for i in issues if i["target"] == "택시")
    sv.store.add_proposal({"proposal_id": "P1", "issue_id": i_won, "target": "배달", "action": "줄이기",
                           "strength": {"per_week": 1}, "text": "줄이기", "effect": None, "proposed_at": "2026-12-06T21:00:00"})
    sv.store.add_reaction({"proposal_id": "P1", "decision": "수락", "reacted_at": "2026-12-07T09:00:00"})
    sv.store.add_ledger([
        {"issue_id": i_won, "feedback_at": "2026-12-27T21:00:00", "status": "해결", "direction": None, "value": 0, "base": 1, "close_reason": None},
        {"issue_id": i_nat, "feedback_at": "2026-12-27T21:00:00", "status": "해결", "direction": None, "value": 0, "base": 1, "close_reason": None},
    ])
    view = sv.store.view("2026-12-31T21:00:00")
    board = Board(kind="monthly", view=view, next_feedback="2027-01-03")
    bad = gates.ledger_problems(Draft(message="확인했어요", close=[{"issue_id": i_won, "reason": "해결됐음"}]), board)
    assert any("수락한 제안을 지켜 해결된 쟁점" in x for x in bad)
    ok = gates.ledger_problems(Draft(message="확인했어요", close=[{"issue_id": i_nat, "reason": "상황이 저절로 끝남"}]), board)
    assert ok == []


def test_gate_blocks_cut_proposal_on_accepted_reason_but_allows_expense_claim():
    """정당한 이유('인정') 대상의 감축 제안은 게이트가 결정적으로 막고, '경비 청구'나 '인정 안 함' 전환은 허용한다."""
    from spending_agent.coach.types import Board

    sv = onboard_service(DynamicBrain(stub.stub_llm(), RuleEngine()))
    for n, d in enumerate((2, 3, 4)):
        sv.add_day([row(f"G{n}", f"2026-12-0{d}", "배달")], f"2026-12-0{d}T21:00:00")
        sv.comment(f"G{n}", "야근", f"2026-12-0{d}T22:00:00")
    sv.weekly(SUN1)
    view = sv.store.view("2026-12-13T21:00:00")
    iid = next(i["issue_id"] for i in view.issues if i["target"] == "배달")
    cid = next(c["comment_id"] for c in view.comments if view.labels.get(c["comment_id"], {}).get("reason") == "야근")
    board = Board(kind="weekly", view=view, next_feedback="2026-12-20")
    v_good = [{"issue_id": iid, "reason": "야근", "verdict": "인정", "evidence": [cid]}]
    v_bad = [{"issue_id": iid, "reason": "야근", "verdict": "인정 안 함", "evidence": [cid]}]
    cut_p = [{"issue_id": iid, "target": f"배달{C.SEP}야근", "action": "바꾸기", "strength": {"to": "간편식"}, "text": "바꿔보세요"}]
    claim_p = [{"issue_id": iid, "target": f"배달{C.SEP}야근", "action": "경비 청구", "strength": {}, "text": "경비 청구해 보세요"}]
    assert any("정당한 이유(인정)" in x for x in gates.proposal_problems(Draft(message="확인했어요", confirm=[iid], verdicts=v_good, proposals=cut_p), board))
    assert gates.proposal_problems(Draft(message="확인했어요", confirm=[iid], verdicts=v_good, proposals=claim_p), board) == []
    assert gates.proposal_problems(Draft(message="확인했어요", confirm=[iid], verdicts=v_bad, proposals=cut_p), board) == []


def test_merge_prevents_same_use_habit_spike_duplicate_and_strips_cross_reason_evidence():
    """같은 용도의 SPIKE 채택 시 종료된 HABIT 동시 재오픈을 막고, 판정 근거에 섞인 타 이유 코멘트를 걷어낸다."""
    from spending_agent.coach.brains.dynamic import _clean_evidence

    labels = {"C1": {"reason": "늦어서"}, "C2": {"reason": "늦잠"}, "C3": {"reason": "늦어서"}}
    assert _clean_evidence(["C1", "C2", "C3"], "늦어서", labels) == ["C1", "C3"]
    assert _clean_evidence(["C2"], "늦어서", labels) == ["C2"]           # 전부 빠질 때는 원본 유지

    def scripted(system, transcript, tools):
        role, (name, d, _) = stub.role_of(system), stub.read_task(transcript)
        if role == "issue_judge" and not name.startswith("제안승인:"):
            if d["kind"] == "weekly" and d.get("item_kind") == "case" and d["item"]["target"] == "택시":
                return Step(text=json.dumps({"close": {"reason": "일시적"}}))
            if d["kind"] == "monthly":
                if d.get("item_kind") == "closed_or_solved" and d["item"]["target"] == "택시":
                    return Step(text=json.dumps({"reopen": {"reason": "반복됨"}}))
                if d.get("item_kind") == "candidate" and d["item"]["type"] == C.SPIKE and d["item"]["target"] == "택시":
                    return Step(text=json.dumps({"adopt": True, "certainty": "잠정"}))
        return stub.policy(system, transcript, tools)

    sv = onboard_service(DynamicBrain(ScriptedLLM(scripted, model="stub"), RuleEngine()))
    sv.weekly(SUN1)
    # 12월 후반 택시 금액 급증(평소 주 2만원 대비 4주 16만원+) → 월간에 SPIKE 후보 '택시' + 종료된 HABIT '택시' 동시 등장
    for n, d in enumerate((15, 16, 18, 20, 22, 24, 26, 28)):
        sv.add_day([row(f"SP{n}", f"2026-12-{d}", "택시", "모두택시", -25_000, "23:00")], f"2026-12-{d}T21:00:00")
    rm = sv.monthly(MONTH)
    assert not rm["meta"].get("safe") and not rm["meta"].get("gate")
    taxi_open = [i for i in rm["issues"] if i["target"] == "택시" and i["status"] in ("추가", "유지")]
    assert len(taxi_open) == 1                                           # HABIT·SPIKE 이중 오픈 방지


def test_score_tracks_skip_flipped_and_wall_seconds():
    """주간 생략 뒤 월간 재판정에서 뒤집힌 비율(skip_flipped)과 실제 대기 시간(wall_seconds)이 채점에 잡힌다."""
    run = simulate("N1", lambda w: DynamicBrain(stub.stub_llm(), RuleEngine()))
    s = score(run)
    assert "skip_flipped" in s["verdicts"]
    assert s["verdicts"]["skip_flipped"]["of"] >= 0
    assert "wall_seconds" in s["cost"] and s["cost"]["wall_seconds"] >= 0.0


# ---------------------------------------------------------------- 10. N1~N3 전 페르소나 완주 (일반화)
@pytest.mark.parametrize("pid", ("N1", "N2", "N3", "N4", "N5"))
def test_dynamic_brain_completes_all_personas_cleanly(pid):
    run = simulate(pid, lambda w: DynamicBrain(stub.stub_llm(), RuleEngine()))
    s = score(run)
    assert s["gate"]["safe"] == 0 and s["gate"]["returned"] == 0 and s["gate"]["trimmed"] == 0
    assert s["proposals"]["protected"] == 0
    assert s["verdicts"]["evidence_right"]["n"] == s["verdicts"]["evidence_right"]["of"]
    assert s["verdicts"]["unjudged"]["n"] <= 1


def test_dynamic_case_6b_gives_words_only_to_strategist_keeping_judges_blind():
    """케이스 6b(원문 전략가): Strategist 에게만 원문 코멘트·답을 열고, Issue Judge / 승인 Judge 차단은 그대로 유지한다."""
    llm = ScriptedLLM(stub.policy, model="stub")
    brain = DynamicBrain(llm, RuleEngine(), strategist_words=True)
    sv = onboard_service(brain)
    for n, d in enumerate((2, 3, 4)):
        sv.add_day([row(f"BW{n}", f"2026-12-0{d}", "배달")], f"2026-12-0{d}T21:00:00")
        sv.comment(f"BW{n}", f"귀찮아서 {SECRET}", f"2026-12-0{d}T22:00:00")
    r = sv.weekly(SUN1)
    assert brain.name == "dynamic-words" and not r["meta"].get("safe")
    assert SECRET in texts_for(llm, "strategist")
    assert SECRET not in texts_for(llm, "issue_judge")


@pytest.fixture(autouse=True)
def unit_egress_permission():
    with allowed_ai():
        yield
