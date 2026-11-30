"""coach 계산 엔진: 흐름 분류, 사실표, 질문 고르기, 패턴, 후보, 장부, 예상. 측정값 재현."""
from __future__ import annotations

import dataclasses
import datetime as dt

import pytest

from spending_agent.coach.engine import candidates as C
from spending_agent.coach.engine import facts as F
from spending_agent.coach.engine import forecast as FC
from spending_agent.coach.engine import ledger as L
from spending_agent.coach.engine import patterns as P
from spending_agent.coach.engine import questions as Q
from spending_agent.coach.engine.flows import flow, month_flow
from spending_agent.coach.engine.rules import RuleEngine
from spending_agent.coach.service import UNKNOWN
from spending_agent.coach.sim import measure
from spending_agent.coach.sim.legacy import load
from spending_agent.coach.sim.replay import AdoptAll, replay
from spending_agent.coach.store import Store
from spending_agent.demo.generator import build_world, load_persona

D0 = dt.date(2026, 12, 1)
DAY = dt.timedelta(days=1)
_n = iter(range(10**6))


def row(day, amount=-10_000, use="배달", name="가게", kind="지출", main="식비", time="19:00"):
    return {"거래ID": f"T{next(_n)}", "날짜": str(day), "시간": time, "타입": kind, "대분류": main, "소분류": use, "내용": name,
            "금액": amount, "결제수단": "카드", "메모": ""}


def transfer(day, amount, main, name):
    return row(day, amount, "", name, "이체", main)


def income(day, amount, main="급여"):
    return row(day, amount, "", main, "수입", main)


def weekly(start, weeks, amount=-10_000, per_week=2, **kw):
    """start 주부터 한 주에 per_week 번 (월·화·…)."""
    return [row(start + (7 * w + d) * DAY, amount, **kw) for w in range(weeks) for d in range(per_week)]


BASE_START = dt.date(2026, 8, 31)                     # 월요일. 12/1 앞 13주 + 하루
HIST = weekly(BASE_START, 13)                          # 배달 주 2번 × 1만 원 = 주 2만 원


def view(history, live=(), comments=(), at="2026-12-06T21:00:00", issues=(), goal=None, labels=None):
    """연결(12/1) → 운영 거래·코멘트 → at 시점 보기. 사실표도 실제 엔진으로 만든다."""
    u = Store().user("u")
    u.add_rows([r for r in history if r["날짜"] < "2026-12-01"], "2026-12-01T00:00:00")
    u.add_facts(F.build(u.view("2026-12-01T00:00:00")), "2026-12-01T00:00:00")
    for r in live:
        u.add_rows([r], f"{r['날짜']}T21:00:00")
    for r, text in comments:
        u.add_comment(r["거래ID"], text, f"{r['날짜']}T23:00:00")
    v = u.view(at)
    said = {c["comment_id"]: {"comment_id": c["comment_id"], "purpose": None, "reason": c["text"]} for c in v.comments}
    heads, entries = [], []
    for k, (kind, target, found, *rest) in enumerate(issues, 1):
        heads.append({"issue_id": f"I{k}", "type": kind, "target": target, "found_at": f"{found}T21:00:00", "certainty": "확정",
                      "evidence": []})
        value, base = rest if rest else (None, None)
        entries.append({"issue_id": f"I{k}", "feedback_at": f"{found}T21:00:00", "status": "추가", "direction": None, "value": value,
                        "base": base, "close_reason": None})
    return dataclasses.replace(v, labels=said if labels is None else labels, issues=tuple(heads), ledger=tuple(entries),
                               goal=goal or {"name": "g", "amount": 1_000_000, "deadline": "2027-04-30", "current_saved": 0,
                                             "monthly_target": 100_000, "created_at": "2026-12-01T00:10:00"})


# ---------------------------------------------------------------- 흐름
@pytest.mark.parametrize(("r", "want"), [
    (row(D0, -5000), ("spend", 5000)),
    (row(D0, 5000), ("spend", -5000)),                                     # 환불
    (income(D0, 100), ("income", 100)),
    (income(D0, 100, "정산"), ("spend", -100)),                            # 대신 낸 돈을 돌려받음
    (transfer(D0, -100, "저축", "적금"), ("saving", 100)),
    (transfer(D0, -100, "주거", "월세"), ("spend", 100)),
    (transfer(D0, -100, "카드대금", "카드"), ("skip", 0)),
    (transfer(D0, -100, "충전", "머니"), ("skip", 0)),
    (transfer(D0, 100, "저축", "적금 해지"), ("saving", -100)),
])
def test_flow(r, want):
    assert flow(r) == want


@pytest.mark.parametrize("pid", measure.PIDS)
def test_leftover_matches_the_truth_without_asking(pid):
    """이체에 이름표가 있으면 남는 돈은 묻지 않아도 정답과 같다. 예전 구조는 P1 에서 8번 모두 틀렸다."""
    data = load(pid, clean=True)
    f = F.build(measure.view_of(data.history, "2026-12-01T00:00:00"))
    truth = build_world(load_persona(pid)).truth["facts"]["cashflow"]
    assert [(m["income"], m["spend"], m["leftover"]) for m in f["cashflow"]["months"]] == [
        (m["income"], m["spend"], m["net"]) for m in truth["months"]]
    assert f["cashflow"]["monthly_leftover"] == truth["avg_net"]


# ---------------------------------------------------------------- 고정
def monthly(days, amounts=None, months=("09", "10", "11"), **kw):
    amounts = amounts or [-9900] * len(months)
    return [row(f"2026-{m}-{d:02d}", a, **{"use": "OTT", "name": "영상", **kw}) for m, d, a in zip(months, days, amounts, strict=True)]


def test_fixed_is_found_with_price_change():
    item, = F.fixed_items(monthly([3, 4, 3], [-9900, -9900, -12900]))
    assert (item["label"], item["amount"], item["day"], item["kind"]) == ("영상", 12900, 3, "spend")
    assert item["price_change"] == {"from": 9900, "to": 12900, "date": "2026-11-03"}


@pytest.mark.parametrize("rows", [
    monthly([3, 10, 3]),                                                    # 날짜가 흩어짐
    monthly([3, 3, 3], [-9900, -9900, -20000]),                             # 금액이 1.5배를 넘음
    [*monthly([3, 3, 3]), row("2026-11-20", -9900, "OTT", "영상")],          # 한 달에 두 번
    monthly([3], months=("11",)),                                           # 한 달뿐
])
def test_not_fixed(rows):
    assert F.fixed_items(rows) == []


def test_month_end_and_start_are_next_to_each_other():
    rows = [row(d, -5000, "구독", "앱") for d in ("2026-09-30", "2026-11-01", "2026-12-01")]
    assert len(F.fixed_items(rows)) == 1


def test_income_may_change_and_ended_items_are_marked():
    alba = [income(f"2026-{m}-10", a, "알바") for m, a in (("09", 609_000), ("10", 560_000), ("11", 300_000))]
    ended = [transfer(f"2026-{m}-11", -100_000, "저축", "적금") for m in ("09", "10")]
    f = view([*HIST, *alba, *ended]).facts
    assert {(i["label"], i["kind"], i["active"]) for i in f["fixed"]} == {("알바", "income", True), ("적금", "saving", False)}


# ---------------------------------------------------------------- 용도
def test_uses_are_split_into_habit_occasional_and_one_off():
    rows = [*HIST, *[row(d, -30_000, "미용", "헤어") for d in ("2026-09-05", "2026-10-25")], row("2026-10-05", -80_000, "선물", "꽃집"),
            row("2026-10-20", -300_000, "배달", "단체주문")]
    f = view(rows).facts
    assert [(x["use"], x["count"], x["per_week"], x["weekly"]) for x in f["habits"]] == [("배달", 26, 1.98, 19783)]
    assert [x["use"] for x in f["occasional"]] == ["미용"]
    assert [(x["use"], x["amount"]) for x in f["one_off"]] == [("배달", 300_000), ("선물", 80_000)]   # 유난히 큰 것은 습관에서 뺀다


def test_refund_reduces_the_amount_but_not_the_count():
    f = view([*HIST, row("2026-10-07", 10_000)]).facts
    assert (f["habits"][0]["count"], f["habits"][0]["amount"]) == (26, 250_000)


def test_time_split_and_weekend_focus():
    taxi = [row(f"2026-10-{d:02d}", -9000, "택시", "택시", time=t) for d, t in ((1, "08:10"), (2, "08:20"), (6, "08:30"), (7, "23:10"),
                                                                             (8, "23:30"), (9, "23:50"))]
    deliver = [row(dt.date(2026, 9, 4) + 7 * i * DAY, -10_000, "주말배달", "주말", time="19:00") for i in range(12)]   # 금요일
    f = view([*taxi, *deliver]).facts
    by = {x["use"]: x for k in ("habits", "occasional") for x in f[k]}
    assert {p["label"] for p in by["택시"]["splits"]} == {"아침", "밤"}
    assert by["주말배달"]["focus"]["share"] == 1.0 and by["택시"]["focus"] is None


# ---------------------------------------------------------------- 질문
def test_questions_are_the_biggest_uses_worth_asking():
    rows = [*HIST, *weekly(BASE_START, 13, -3000, 5, use="대중교통", name="버스"), *weekly(BASE_START, 13, -30_000, 1, use="외식", name="식당"),
            *[row(f"2026-{m}-20", -48_000, "보험", "보험사") for m in ("09", "10", "11")], row("2026-10-05", -900_000, "가전", "마트")]
    v = view(rows)
    assert [x["target"] for x in Q.pick(v, 5)] == ["가전", "외식", "배달"]    # 출퇴근·보험은 묻지 않는다
    assert [x["target"] for x in Q.pick(v, 1)] == ["가전"]
    assert Q.pick(dataclasses.replace(v, facts=None), 5) == []


def test_unknown_lists_uses_without_an_answer():
    v = view([*HIST, *weekly(BASE_START, 13, -30_000, 1, use="외식", name="식당")])
    q = {"question_id": "Q1", "kind": "reason", "target": "외식", "text": "?", "options": [], "multi": True, "asked_at": ""}
    said = dataclasses.replace(v, answers=((q, {"question_id": "Q1", "choices": [], "text": "약속", "answered_at": ""}),))
    dunno = dataclasses.replace(v, answers=((q, {"question_id": "Q1", "choices": [UNKNOWN], "text": "", "answered_at": ""}),))
    assert not any(x.startswith("외식") for x in Q.unknown(said)) and any(x.startswith("배달") for x in Q.unknown(said))
    assert any(x.startswith("외식") for x in Q.unknown(dunno))
    assert any("늘고 있는지" in x for x in Q.unknown(v))                     # 추세는 말하지 않는다


# ---------------------------------------------------------------- 패턴
def test_patterns_count_reasons_from_comments_only_after_connection():
    live = [row("2026-12-02"), row("2026-12-04"), row("2026-12-05")]
    v = view(HIST, live, [(live[0], "귀찮음"), (live[1], "귀찮음")])
    p, = P.patterns(v)
    assert p["use"] == "배달" and p["week"] == {"count": 3, "amount": 30_000} and p["base"]["amount"] == 19783
    assert [(x["reason"], x["count"], x["amount"]) for x in p["reasons"]] == [("귀찮음", 2, 20_000)] and p["no_reason"] == 1
    assert P.patterns(view(HIST, at="2026-12-01T00:00:00")) == []             # 온보딩에는 이유가 없다


def test_last_comment_decides_the_reason():
    r = row("2026-12-02")
    u = Store().user("u")
    u.add_rows([r], "2026-12-02T21:00:00")
    for t, at in (("비", "2026-12-02T22:00:00"), ("늦음", "2026-12-03T22:00:00")):
        u.add_comment(r["거래ID"], t, at)
    u.add_labels([{"comment_id": "C1", "purpose": None, "reason": "비"}, {"comment_id": "C2", "purpose": None, "reason": "늦음"}],
                 "2026-12-06T21:00:00")
    assert P.label_by_tx(u.view("2026-12-06T21:00:00"))[r["거래ID"]]["reason"] == "늦음"


# ---------------------------------------------------------------- 후보
def onboarding_candidates(rows):
    v = dataclasses.replace(view(rows, at="2026-12-01T00:00:00"), goal=None)
    return C.candidates(v, [])


def test_onboarding_candidates_come_from_facts_not_trends():
    rows = [*HIST, *monthly([3, 3, 3]), *monthly([9, 9, 9], [-5000, -5000, -7000], name="영상2"),
            *monthly([20, 20, 20], [-48_000, -48_000, -52_800], use="보험", name="보험사"),
            *[r for k, u in enumerate("가나다라마바") for r in weekly(BASE_START, 13, -5000 - k, 2, use=u, name=u)]]
    got = [(c["type"], c["target"], c["value"], c["base"]) for c in onboarding_candidates(rows)]
    assert got[:2] == [("정기결제 중복", "OTT", 16_900, None), ("정기결제 가격 변경", "영상2", 7000, 5000)]
    assert [g[1] for g in got[2:]] == ["배달", "바", "마", "라", "다"]           # 큰 습관 5개까지, 보험 인상은 후보가 아니다
    assert [c["candidate_id"] for c in onboarding_candidates(rows)] == [f"K{i}" for i in range(1, 8)]


def test_price_cut_is_not_an_issue():
    assert not [c for c in onboarding_candidates(monthly([3, 3, 3], [-9900, -9900, -8000])) if c["type"] == C.PRICE]


def live_candidates(live, comments=(), at="2026-12-13T21:00:00", issues=(), hist=HIST):
    v = view(hist, live, comments, at, issues)
    return [(c["type"], c["target"]) for c in C.candidates(v, P.patterns(v))]


def burst(*weeks, n=5):
    """주마다 배달 n 번 (월요일 시작). weeks = 주 번호 (0 = 11/30 주, 1 = 12/7 주 …)."""
    return [row(dt.date(2026, 11, 30) + (7 * w + d) * DAY) for w in weeks for d in range(1, n + 1)]


def test_spike_needs_two_weeks_in_a_row():
    assert (C.SPIKE, "배달") in live_candidates(burst(0, 1))
    assert (C.SPIKE, "배달") not in live_candidates(burst(1))                  # 한 주만
    assert (C.SPIKE, "배달") not in live_candidates(burst(0), at="2026-12-06T21:00:00")      # 첫 주
    assert (C.SPIKE, "배달") not in live_candidates(burst(0, 1, n=3))          # 1.5배지만 2만 원 미만


def test_tracked_use_does_not_spike_again():
    for kind in (C.HABIT, C.SPIKE):
        assert (C.SPIKE, "배달") not in live_candidates(burst(0, 1), issues=[(kind, "배달", "2026-12-01")])


def test_reason_must_repeat_to_become_a_candidate():
    live = [row(f"2026-12-0{d}", -9000, "택시", "택시") for d in (2, 3, 4)]
    assert (C.REPEAT, "택시 · 늦잠") not in live_candidates(live, [(r, "늦잠") for r in live[:2]])      # 처음 보인 이유일 뿐
    v = view(HIST, live, [(r, "늦잠") for r in live], "2026-12-06T21:00:00")
    c = next(c for c in C.candidates(v, P.patterns(v)) if c["type"] == C.REPEAT)
    assert (c["target"], c["value"], c["base"], len(c["evidence"])) == ("택시 · 늦잠", 27_000, None, 3)     # 과거와 비교하지 않는다


def test_new_subscription_and_big_spend_without_reason():
    new, big = row("2026-12-08", -4900, "구독", "웹툰"), row("2026-12-09", -150_000, "쇼핑", "옷집")
    assert {(C.NEW, "웹툰"), (C.BIG, "2026-12-09 옷집")} <= set(live_candidates([new, big]))
    assert (C.BIG, "2026-12-09 옷집") not in live_candidates([big], [(big, "출근 구두")])     # 이유가 있으면 묻지 않는다
    assert (C.BIG, "2026-12-09 병원") not in live_candidates([row("2026-12-09", -150_000, "병원", "병원")])


def test_known_issue_is_not_proposed_again():
    new = row("2026-12-08", -4900, "구독", "웹툰")
    assert (C.NEW, "웹툰") not in live_candidates([new], issues=[(C.NEW, "웹툰", "2026-12-06")])


# ---------------------------------------------------------------- 장부
def status(issue, live, at, comments=(), hist=HIST):
    e, = L.entries(view(hist, live, comments, at, [issue]))
    return e["status"], e["direction"], e["value"], e["base"]


def per_week(counts):
    """운영 주마다 배달 횟수 (0 = 11/30 주)."""
    return [row(dt.date(2026, 11, 30) + (7 * w + d) * DAY) for w, n in enumerate(counts) for d in range(1, n + 1)]


HABIT = (C.HABIT, "배달", "2026-12-01")


def test_solved_rule():
    assert L.solved([75, 75, 50, 50], 100) and not L.solved([76, 50, 50, 50], 100)      # 최근 2주 각각
    assert not L.solved([70, 70, 70, 70], 100)                                          # 4주 합 65%
    assert not L.solved([10, 10], 100) and not L.solved([0, 0, 0, 0], 0)


def test_habit_is_solved_only_after_four_low_weeks():
    assert status(HABIT, per_week([1, 1]), "2026-12-13T21:00:00")[0] == "유지"
    assert status(HABIT, per_week([1, 1, 1]), "2026-12-20T21:00:00")[0] == "유지"
    assert status(HABIT, per_week([1, 1, 1, 1, 1]), "2027-01-03T21:00:00")[0] == "해결"
    assert status(HABIT, per_week([1, 1, 1, 2, 1]), "2027-01-03T21:00:00")[0] == "유지"


def test_direction_waits_for_two_weeks():
    assert status(HABIT, per_week([4]), "2026-12-06T21:00:00")[:2] == ("유지", "그대로")
    assert status(HABIT, per_week([4, 4, 4]), "2026-12-20T21:00:00")[:2] == ("유지", "나빠짐")
    assert status(HABIT, per_week([2, 1, 1]), "2026-12-20T21:00:00") == ("유지", "좋아짐", 10_000, 19783)
    assert status(HABIT, per_week([2, 2, 2]), "2026-12-20T21:00:00")[1] == "그대로"


def test_midweek_month_end_keeps_last_sundays_judgement():
    """12/31(목)에 겹치는 7일로 한 번 더 판정하지 않는다."""
    live = per_week([2, 2, 2, 2, 0])
    assert status(HABIT, live, "2026-12-27T21:00:00")[1:] == status(HABIT, live, "2026-12-31T21:00:00")[1:]


def test_sparse_use_is_not_judged_by_a_quiet_month():
    hist = [row(dt.date(2026, 9, 7) + 14 * i * DAY, -30_000, "쇼핑", "옷집") for i in range(6)]
    issue = (C.HABIT, "쇼핑", "2026-12-01")
    assert status(issue, [], "2026-12-31T21:00:00", hist=hist)[0] == "유지"
    assert status(issue, [], "2027-01-31T21:00:00", hist=hist)[0] == "해결"      # 8주 넘게 없음


def test_cancelled_subscription_is_solved_after_the_due_date():
    hist = [*HIST, *monthly([3, 3, 3], [-9900, -9900, -12900])]
    issue = (C.PRICE, "영상", "2026-12-01", 12900, 9900)
    assert status(issue, [], "2026-12-06T21:00:00", hist=hist) == ("유지", "그대로", 12900, 9900)     # 예정일 12/3 + 5일 안
    assert status(issue, [], "2026-12-13T21:00:00", hist=hist) == ("해결", None, 0, 9900)
    paid = [row("2026-12-03", -12900, "OTT", "영상")]
    assert status(issue, paid, "2026-12-13T21:00:00", hist=hist)[0] == "유지"


def test_duplicate_is_solved_when_one_is_left():
    hist = [*HIST, *monthly([3, 3, 3]), *monthly([18, 18, 18], name="영상2")]
    issue = (C.DUPLICATE, "OTT", "2026-12-01", 19800, None)
    assert status(issue, [], "2026-12-06T21:00:00", hist=hist) == ("유지", "그대로", 19800, 19800)
    live = [row("2026-12-18", -9900, "OTT", "영상2")]                          # 영상만 12/3 에 안 나감
    assert status(issue, live, "2026-12-20T21:00:00", hist=hist) == ("해결", None, 9900, 19800)


def test_repeated_reason_is_solved_only_when_we_heard_other_reasons():
    issue = (C.REPEAT, "택시 · 늦잠", "2026-12-01")
    rain = [row(f"2026-12-{d:02d}", -9000, "택시", "택시") for d in (8, 15, 22)]
    assert status(issue, rain, "2026-12-27T21:00:00", [(r, "비") for r in rain])[0] == "해결"
    assert status(issue, rain, "2026-12-27T21:00:00")[0] == "유지"              # 코멘트가 없으면 판단하지 않는다
    assert status(issue, rain, "2026-12-27T21:00:00", [(rain[0], "비"), (rain[2], "늦잠")])[0] == "유지"
    assert status(issue, [], "2026-12-27T21:00:00")[0] == "해결"                # 택시를 안 탔다


def test_solved_issue_comes_back_after_two_normal_weeks():
    v = view(HIST, per_week([0, 0, 0, 0, 0, 2, 2]), at="2027-01-17T21:00:00", issues=[HABIT])
    done = {"issue_id": "I1", "feedback_at": "2027-01-03T21:00:00", "status": "해결", "direction": None, "value": 0, "base": 19783,
            "close_reason": None}
    v = dataclasses.replace(v, ledger=(*v.ledger, done))
    e, = L.entries(v)
    assert (e["issue_id"], e["status"], e["direction"]) == ("I1", "유지", "나빠짐")
    quiet = dataclasses.replace(view(HIST, per_week([0, 0, 0, 0, 0, 2, 1]), at="2027-01-17T21:00:00", issues=[HABIT]), ledger=v.ledger)
    assert L.entries(quiet) == []


# ---------------------------------------------------------------- 목표와 예상
@pytest.mark.parametrize(("args", "want"), [
    ((2_100_000, 800_000, "2027-04-30", "2026-12-01"), 260_000),                # P1
    ((1_300_000, 800_000, "2027-02-28", "2026-12-01"), 166_667),                # P4, 올림
    ((500_000, 0, "2026-12-31", "2026-12-20"), 500_000)])
def test_monthly_target(args, want):
    assert FC.monthly_target(*args) == want


def flat_history():
    """매일 1만 원, 월급 25일 200만 원, 월세 27일 50만 원."""
    days = [dt.date(2026, 9, 1) + i * DAY for i in range(91)]
    return [*[row(d, -10_000) for d in days], *[income(f"2026-{m}-25", 2_000_000) for m in ("09", "10", "11")],
            *[transfer(f"2026-{m}-27", -500_000, "주거", "월세") for m in ("09", "10", "11")]]


def test_forecast_by_hand():
    live = [row(D0 + i * DAY, -20_000) for i in range(13)]                      # 12/1~12/13 하루 2만 원
    f = FC.forecast(view(flat_history(), live, at="2026-12-13T21:00:00"))
    assert f["so_far"] == -260_000 and [x["label"] for x in f["fixed_left"]] == ["급여", "월세"] and f["baseline_left"] == 180_000
    assert f["expected"] == -260_000 + 2_000_000 - 500_000 - 180_000 == 1_060_000
    assert (f["low"], f["high"], f["judge"]) == (1_060_000, 1_060_000, "닿을 것 같음")      # 흔들림이 없는 내역


def test_forecast_does_not_judge_the_first_week_and_needs_history():
    live = [row(D0 + i * DAY, -20_000) for i in range(6)]
    assert FC.forecast(view(flat_history(), live, at="2026-12-06T21:00:00"))["judge"] is None
    assert FC.forecast(view([row("2026-11-20")], at="2026-12-13T21:00:00")) is None


def test_forecast_drops_paid_and_overdue_fixed_items():
    paid = [income("2026-12-25", 2_000_000)]
    f = FC.forecast(view(flat_history(), paid, at="2026-12-27T21:00:00"))
    assert [x["label"] for x in f["fixed_left"]] == ["월세"]                     # 월급은 들어왔다
    hist = [*flat_history(), *monthly([3, 3, 3])]
    f = FC.forecast(view(hist, at="2026-12-13T21:00:00"))
    assert "영상" not in [x["label"] for x in f["fixed_left"]]                   # 예정일에서 5일 지났다


@pytest.mark.parametrize(("target", "judge"), [(2_000_000, "모자랄 것 같음"), (900_000, "닿을 것 같음")])
def test_forecast_judges_against_the_monthly_target(target, judge):
    goal = {"name": "g", "amount": 9_000_000, "deadline": "2027-04-30", "current_saved": 0, "monthly_target": target,
            "created_at": "2026-12-01T00:10:00"}
    live = [row(D0 + i * DAY, -20_000) for i in range(13)]
    assert FC.forecast(view(flat_history(), live, at="2026-12-13T21:00:00", goal=goal))["judge"] == judge


def test_achievement_adds_up_from_the_goal_month():
    live = [income("2026-12-25", 300_000), row("2026-12-26", -100_000), income("2027-01-25", 300_000), row("2027-01-26", -250_000)]
    a = FC.achievement(view(HIST, live, at="2027-01-31T21:00:00"))
    assert (a["leftover"], a["target"], a["ratio"]) == (50_000, 100_000, 0.5)
    assert (a["months"], a["saved_since"], a["needed_since"], a["total"]) == (2, 250_000, 200_000, 250_000)


def test_saving_transfer_is_part_of_the_leftover():
    rows = [income("2026-12-25", 300_000), transfer("2026-12-26", -100_000, "저축", "적금")]
    m = month_flow(rows, "2026-12")
    assert (m["leftover"], m["saving"]) == (300_000, 100_000)


# ---------------------------------------------------------------- 끝까지
@pytest.mark.parametrize("pid", measure.PIDS)
def test_engine_runs_to_the_end_and_keeps_the_ledger_whole(pid):
    data = load(pid, clean=True)
    sv, reports = replay(data, pid, RuleEngine(), AdoptAll())
    assert len(reports) == 11 and all(not r["meta"].get("safe") for r in reports)
    v = sv.store.view("2027-02-28T00:00:00")
    when = [r["feedback_at"] for r in reports]
    for i in v.issues:
        marks = [e["feedback_at"] for e in v.ledger if e["issue_id"] == i["issue_id"]]
        expect = [t for t in when if t >= i["found_at"]]
        assert marks[0] == i["found_at"] and marks == expect[:len(marks)] or any(
            e["status"] == "해결" for e in v.ledger if e["issue_id"] == i["issue_id"])
    monthly_reports = [r for r in reports if r["kind"] == "monthly"]
    assert all(r["achievement"] and r["trajectory"] for r in monthly_reports)
    last = monthly_reports[-1]
    for i in last["issues"]:                                                 # 궤적의 마지막 점 = 그 리포트의 상태
        assert last["trajectory"][i["issue_id"]]["points"][-1]["status"] == i["status"]
    assert all(r["forecast"] for r in reports[1:])
    again = replay(data, pid, RuleEngine(), AdoptAll())[1]
    assert again == reports


def test_engine_does_not_change_the_view():
    v = view(HIST, burst(0, 1), at="2026-12-13T21:00:00", issues=[HABIT])
    before = dataclasses.replace(v)
    e = RuleEngine()
    e.candidates(v, e.patterns(v))
    e.ledger(v, "weekly")
    e.forecast(v)
    assert v == before


# ---------------------------------------------------------------- 측정값 재현 (docs/11, 리포트 261130-1749)
def test_onboarding_measurements_hold():
    m = measure.onboarding(8)
    assert m["fixed"]["missed"] == 0 and m["fixed"]["precision"] >= 0.93
    assert m["level"]["주 1회 이상"]["median"] <= 0.10
    assert m["cover"][5] >= 0.80 and m["p1_weekend_found"] == 1.0


def test_noise_and_resolution_measurements_hold():
    n = measure.noise()
    assert (round(n["one_week_down"], 2), round(n["one_week_up"], 2), round(n["two_weeks_down"], 2)) == (0.26, 0.31, 0.1)
    flat, half = measure.resolution(20), measure.resolution(20, 0.5)
    assert flat["now"] <= 0.20 < flat["two_weeks_rule"] and half["now"] >= 0.80     # 처음 안은 거짓 해결이 40% 안팎


def test_forecast_measurements_hold():
    f = measure.forecasts()
    assert f["n"] == 40 and f["mean"] <= 125_000 and f["by_week"][4] <= 75_000 and f["in_range"] >= 0.78


def test_forecast_holds_on_the_new_personas():
    f = measure.forecasts(new=3)
    assert f["n"] >= 60 and f["mean"] <= 130_000 and f["in_range"] >= 0.70
