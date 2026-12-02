"""coach 계산 엔진: 흐름 분류, 사실표, 질문 고르기, 패턴, 후보, 장부, 예상. 측정값 재현."""
from __future__ import annotations

import dataclasses
import datetime as dt

import pytest

from spending_agent.coach.engine import candidates as C
from spending_agent.coach.engine import effects as E
from spending_agent.coach.engine import facts as F
from spending_agent.coach.engine import followup as FU
from spending_agent.coach.engine import forecast as FC
from spending_agent.coach.engine import ledger as L
from spending_agent.coach.engine import patterns as P
from spending_agent.coach.engine import questions as Q
from spending_agent.coach.engine import tone as T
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


def test_split_reasons_repropose_untracked_habit():
    """이유 이름이 나뉘어 개별 3번을 못 채워도 4주 4건 이상 + 미추적 이유 합 3건 이상이면 습관 지출 후보가 된다."""
    taxi = [row(f"2026-12-0{d}", -9000, "택시", "택시") for d in (2, 3, 4, 5)]
    comments = [(taxi[0], "늦잠"), (taxi[1], "늦잠"), (taxi[2], "늦어서"), (taxi[3], "늦어서")]
    v = view(HIST, taxi, comments, "2026-12-06T21:00:00")
    c = next(c for c in C.candidates(v, P.patterns(v)) if c["type"] == C.HABIT and c["target"] == "택시")
    assert (c["value"], c["base"], len(c["evidence"]), L.can_confirm(c, v)) == (9000, None, 4, True)
    assert {r["reason"] for r in c["reasons"]} == {"늦잠", "늦어서"}

    # 과거 기준선이 있는 용도는 base 와 평소 주 금액이 붙는다
    deliv = [row(f"2026-12-0{d}", -10_000, "배달", "가게") for d in (2, 3, 4, 5)]
    v2 = view(HIST, deliv, [(deliv[0], "귀찮음"), (deliv[1], "귀찮음"), (deliv[2], "피곤")], "2026-12-06T21:00:00")
    c2 = next(c for c in C.candidates(v2, P.patterns(v2)) if c["type"] == C.HABIT and c["target"] == "배달")
    assert c2["base"] and "평소 주" in c2["calc"] and L.can_confirm(c2, v2)

    # 다른 이유('비' 3번)가 이유 반복이 되어도 나뉜 이유('늦잠' 2 + '늦어서' 1)는 습관 지출 후보로 남는다
    rain = [row(f"2026-12-1{d}", -9000, "택시", "택시") for d in (0, 1, 2)]
    got = live_candidates(taxi[:3] + rain, comments[:3] + [(r, "비") for r in rain], at="2026-12-13T21:00:00")
    assert {(C.REPEAT, "택시 · 비"), (C.HABIT, "택시")} <= set(got)


def test_split_habit_candidate_guards():
    taxi = [row(f"2026-12-0{d}", -9000, "택시", "택시") for d in (2, 3, 5, 6)]
    split4 = [(taxi[0], "늦잠"), (taxi[1], "늦잠"), (taxi[2], "늦어서"), (taxi[3], "늦어서")]
    assert (C.HABIT, "택시") not in live_candidates(taxi[:3], split4[:3])                                     # 4주 3건 (습관 미만)
    assert (C.HABIT, "택시") not in live_candidates(taxi, [(taxi[0], "늦잠"), (taxi[2], "늦어서")])          # 이유 합 2건
    assert (C.HABIT, "택시") not in live_candidates(taxi, [(r, "늦잠") for r in taxi])                       # 단일 이유 4건 → REPEAT 만
    assert (C.HABIT, "택시") not in live_candidates(taxi, split4, issues=[(C.HABIT, "택시", "2026-12-01")])  # 이미 추적 중
    assert (C.HABIT, "택시") not in live_candidates(taxi, split4[:3], issues=[(C.REPEAT, "택시 · 늦잠", "2026-12-01")])  # 열린 이유 반복 제외
    hosp = [row(f"2026-12-0{d}", -9000, "병원", "병원") for d in (2, 3, 5, 6)]
    assert (C.HABIT, "병원") not in live_candidates(hosp, [(hosp[0], "아픔"), (hosp[1], "아픔"), (hosp[2], "검진")])     # 제외 용도

    # 같은 주에 지출 급증이 뜨면 습관 지출을 중복으로 올리지 않는다
    spiked = burst(0, 1)
    got = live_candidates(spiked, [(spiked[0], "야근"), (spiked[1], "야근"), (spiked[2], "귀찮음")])
    assert (C.SPIKE, "배달") in got and (C.HABIT, "배달") not in got


def test_new_subscription_and_big_spend_without_reason():
    new, big = row("2026-12-08", -4900, "구독", "웹툰"), row("2026-12-09", -150_000, "쇼핑", "옷집")
    assert {(C.NEW, "웹툰"), (C.BIG, "2026-12-09 옷집")} <= set(live_candidates([new, big]))
    assert (C.BIG, "2026-12-09 옷집") not in live_candidates([big], [(big, "출근 구두")])     # 이유가 있으면 묻지 않는다
    assert (C.BIG, "2026-12-09 병원") not in live_candidates([row("2026-12-09", -150_000, "병원", "병원")])


def test_a_missed_payment_candidate_is_shown_for_four_weeks():
    """결제 한 번에서 나온 후보는 그 주에 고르지 않아도 다음 달 결제 전까지 남는다."""
    new, big = row("2026-12-08", -4900, "구독", "웹툰"), row("2026-12-09", -150_000, "쇼핑", "옷집")
    for at, shown in (("2026-12-13", True), ("2026-12-27", True), ("2027-01-03", True), ("2027-01-10", False)):
        got = live_candidates([new, big], at=f"{at}T21:00:00")
        assert ((C.NEW, "웹툰") in got) == ((C.BIG, "2026-12-09 옷집") in got) == shown, at
    assert (C.NEW, "웹툰") not in live_candidates([new, row("2027-01-08", -4900, "구독", "웹툰")], at="2027-01-10T21:00:00")   # 두 번째부터는 새 결제가 아니다
    assert (C.BIG, "2026-12-09 옷집") not in live_candidates([big], [(big, "출근 구두")], at="2026-12-27T21:00:00")            # 이유를 적으면 빠진다
    rise = row("2026-12-15", -12_900, "OTT", "영상")
    hist = HIST + monthly([15, 15, 15])
    assert (C.PRICE, "영상") in live_candidates([rise], at="2026-12-20T21:00:00", hist=hist)
    assert (C.PRICE, "영상") in live_candidates([rise], at="2027-01-10T21:00:00", hist=hist)
    assert (C.NEW, "영상") not in live_candidates([rise], at="2026-12-20T21:00:00", hist=hist)


def test_payments_before_the_connection_are_not_new():
    old = row("2026-11-25", -4900, "구독", "웹툰")
    assert (C.NEW, "웹툰") not in live_candidates([], at="2026-12-06T21:00:00", hist=[*HIST, old])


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


# ---------------------------------------------------------------- 코드 판단자: 지켰나
def kept(target, action, live=(), at="2026-12-31T21:00:00", strength=None, on="2026-12-06", comments=(), hist=HIST, decision="수락"):
    """on 에 수락한 제안의 이행 (상태, 계산)."""
    p = {"proposal_id": "S1", "issue_id": "I1", "target": target, "action": action, "strength": strength or {}, "text": "", "effect": None,
         "proposed_at": f"{on}T21:00:00"}
    v = dataclasses.replace(view(hist, live, comments, at), proposals=(p,),
                            reactions=({"proposal_id": "S1", "decision": decision, "reacted_at": f"{on}T21:05:00"},))
    got = FU.follow_ups(v)
    return (got[0]["state"], got[0]["calc"]) if got else None


@pytest.mark.parametrize(("per_week_after", "state"), [
    ([1, 1, 1, 1], "지킴"), ([2, 1, 2, 1, 0], "일부 지킴"), ([2, 2, 2, 2, 2], "안 지킴"), ([0, 0, 0, 0, 0], "지킴"), ([4, 4, 4, 4, 4], "안 지킴")])
def test_cutting_down_is_checked_by_counts(per_week_after, state):
    live = [r for r in per_week([2, *per_week_after]) if r["날짜"] > "2026-12-06"]
    assert kept("배달", "줄이기", live, "2027-01-03T21:00:00", {"per_week": 1})[0] == state


def test_cutting_down_needs_two_weeks_and_a_usual_count():
    assert kept("배달", "줄이기", [], "2026-12-19T21:00:00", {"per_week": 1}) == ("아직 모름", "수락한 지 13일")
    assert kept("배달", "줄이기", [], "2026-12-20T21:00:00", {"per_week": 1})[0] == "지킴"
    assert kept("카페", "줄이기", [], "2026-12-20T21:00:00", {"per_week": 1})[0] == "아직 모름"
    # 주 2번을 주 5번 줄이기로 해도 0번이면 다 지킨 것이다
    assert kept("배달", "줄이기", [], "2026-12-20T21:00:00", {"per_week": 5})[0] == "지킴"


def test_relapse_shows_after_four_weeks():
    """지키다가 되돌아가면 최근 4주로 드러난다."""
    live = [r for r in per_week([2, 0, 0, 0, 0, 2, 2, 2, 2]) if r["날짜"] > "2026-12-06"]
    assert kept("배달", "줄이기", live, "2027-01-03T21:00:00", {"per_week": 1})[0] == "지킴"
    assert kept("배달", "줄이기", live, "2027-01-31T21:00:00", {"per_week": 1})[0] == "안 지킴"


def test_quitting_means_all_of_it():
    live = [r for r in per_week([2, 1, 1, 1, 1]) if r["날짜"] > "2026-12-06"]
    assert kept("배달", "끊기", live, "2027-01-03T21:00:00")[0] == "일부 지킴"
    assert kept("배달", "끊기", [], "2027-01-03T21:00:00")[0] == "지킴"


def test_reason_proposals_count_only_that_reason():
    """수락 앞 운영 기간(2주)의 늦잠과 비교한다. 비 오는 날은 세지 않는다."""
    late = [row(f"2026-12-{d:02d}", -9000, "택시", "택시") for d in (1, 3, 8, 10, 12)]                # 앞 13일에 5번 = 주 2.7
    rain = [row(f"2026-12-{d:02d}", -9000, "택시", "택시") for d in (15, 17, 22, 24, 26)]
    said = [(r, "늦잠") for r in late] + [(r, "비") for r in rain]
    got = kept("택시 · 늦잠", "줄이기", late + rain[:1], "2026-12-27T21:00:00", {"per_week": 1}, "2026-12-13", said[:6])
    assert got == ("지킴", "주 2.7번 → 0.0번 (줄이기로 한 것 주 1.0번)")
    hidden = kept("택시 · 늦잠", "줄이기", late + rain, "2026-12-27T21:00:00", {"per_week": 1}, "2026-12-13", said)
    assert hidden[0] == "아직 모름" and "택시 전체는" in hidden[1]        # 늦잠이 안 보여도 택시를 그대로 타면 지켰다고 하지 않는다
    said = [(r, "늦잠") for r in late + rain[:4]]
    assert kept("택시 · 늦잠", "줄이기", late + rain[:4], "2026-12-27T21:00:00", {"per_week": 1}, "2026-12-13", said)[0] == "일부 지킴"


def test_cancelling_is_checked_at_the_due_date():
    hist = [*HIST, *monthly([3, 3, 3])]
    assert kept("영상", "해지", [], "2026-12-08T21:00:00", hist=hist, on="2026-12-01")[0] == "아직 모름"      # 예정일 12/3 + 5일 안
    assert kept("영상", "해지", [], "2026-12-09T21:00:00", hist=hist, on="2026-12-01")[0] == "지킴"
    paid = [row("2026-12-03", -9900, "OTT", "영상")]
    assert kept("영상", "해지", paid, "2026-12-09T21:00:00", hist=hist, on="2026-12-01")[0] == "안 지킴"
    assert kept("영상", "해지", paid, "2026-12-09T21:00:00", hist=hist, on="2026-12-03")[0] == "아직 모름"     # 수락한 날의 결제는 어긴 것이 아니다
    assert kept("없는 것", "해지")[0] == "아직 모름"


def test_cap_is_checked_by_the_month():
    spend = lambda *days: [row(f"2026-12-{d:02d}", -20_000) for d in days]
    cap = {"amount": 50_000}
    assert kept("배달", "상한 정하기", spend(2, 10, 12), "2026-12-13T21:00:00", cap)[0] == "안 지킴"
    assert kept("배달", "상한 정하기", spend(2, 10), "2026-12-13T21:00:00", cap)[0] == "아직 모름"
    assert kept("배달", "상한 정하기", spend(2, 10), "2026-12-31T21:00:00", cap)[0] == "지킴"
    assert kept("배달", "상한 정하기", spend(1, 2, 3), "2026-12-13T21:00:00", cap)[0] == "아직 모름"          # 수락하기 전에 이미 넘었다
    assert kept("배달", "상한 정하기", spend(10), "2026-12-31T21:00:00")[0] == "아직 모름"


def test_claim_is_checked_by_the_refund():
    ride = row("2026-12-07", -15_000, "택시", "택시")
    back = row("2026-12-15", 15_000, "택시", "환급")
    assert kept("택시 · 막차", "경비 청구", [ride, back], "2026-12-20T21:00:00", comments=[(ride, "막차")])[0] == "지킴"
    assert kept("택시 · 막차", "경비 청구", [ride], "2026-12-20T21:00:00", comments=[(ride, "막차")])[0] == "아직 모름"
    assert kept("택시 · 막차", "경비 청구", [ride], "2027-01-20T21:00:00", comments=[(ride, "막차")])[0] == "안 지킴"       # 45일


@pytest.mark.parametrize("action", ["바꾸기", "저축 늘리기", "목표 조정"])
def test_other_actions_are_not_judged_by_transactions(action):
    assert kept("배달", action)[0] == "아직 모름"


def test_only_accepted_proposals_are_followed():
    assert kept("배달", "끊기", decision="거절") is None and kept("배달", "끊기", decision="보류") is None


# ---------------------------------------------------------------- 코드 판단자: 말투
def tone_after(weeks, certainty="확정", accepted=(), refused=(), broken=()):
    """weeks: 주마다 쟁점 방향. 마지막 주가 이번 피드백이다. accepted·refused = 이유를 인정한·안 한 주 번호."""
    at = [f"{dt.date(2026, 12, 6) + 7 * n * DAY}T21:00:00" for n in range(len(weeks))]
    led = [{"issue_id": "I1", "feedback_at": t, "status": "유지", "direction": d, "value": 1, "base": 1, "close_reason": None}
           for t, d in zip(at, weeks, strict=True)]
    v = view(HIST, at=at[-1])
    v = dataclasses.replace(v, issues=({"issue_id": "I1", "type": C.HABIT, "target": "배달", "found_at": at[0], "certainty": certainty, "evidence": []},),
                            ledger=tuple(led[:-1]),
                            verdicts=tuple((at[n], {"issue_id": "I1", "reason": "비", "verdict": said, "evidence": []})
                                           for said, ns in (("인정", accepted), ("인정 안 함", refused)) for n in ns))
    return T.tone(v, led[-1:], [{"issue_id": "I1", "state": s} for s in broken])


BAD, SAME = "나빠짐", "그대로"


@pytest.mark.parametrize(("weeks", "level"), [
    ([SAME], 1), ([BAD], 1), ([BAD, BAD], 2), ([BAD, SAME, BAD], 2), ([BAD, BAD, BAD], 3), ([BAD, BAD, SAME, BAD], 3),
    ([BAD, SAME, SAME, SAME, BAD], 1),                        # 4주 안에 두 번이 아니다
    ([BAD, BAD, SAME], 2), ([BAD, BAD, SAME, SAME], 2),       # 아직 최근 4주에 두 번
    ([BAD, BAD, SAME, SAME, SAME], 1), ([BAD, BAD, BAD, SAME, SAME], 2), ([BAD, BAD, BAD, SAME], 3),
    ([BAD, BAD, SAME, BAD, SAME], 3)])                        # 2주 연속 조용해야 내려간다
def test_tone_goes_up_by_signals_and_down_slowly(weeks, level):
    got = tone_after(weeks)
    assert (got["level"], got["name"]) == (level, T.NAMES[level]) and got["rule"] == T.RULES[level]


def test_tone_signal_is_an_unaccepted_reason_not_a_missing_comment():
    assert tone_after([BAD, BAD, BAD], accepted=[0, 1])["level"] == 1                  # 지난 두 주는 이유가 인정됐다
    assert tone_after([BAD, BAD, BAD], accepted=[0, 1], refused=[0, 1])["level"] == 3   # 인정한 이유가 있어도 인정 안 한 이유가 있다
    assert tone_after([BAD, BAD, BAD], certainty="잠정")["level"] == 1                  # 확정된 쟁점만
    assert tone_after([SAME], broken=["안 지킴"])["why"] == ["배달 제안을 안 지킴"]
    assert tone_after([SAME], broken=["지킴", "일부 지킴", "아직 모름"])["why"] == []
    assert tone_after([BAD, SAME], broken=["안 지킴"])["level"] == 2


def test_tone_counts_broken_promises_of_past_weeks():
    """약속을 연속으로 놓치면 이번 주만이 아니라 지난 주 것도 신호로 센다 (이전에는 단계가 1에 머물렀다)."""
    at = [f"{dt.date(2026, 12, 6) + 7 * n * DAY}T21:00:00" for n in range(4)]
    v = dataclasses.replace(view(HIST, at=at[-1]), broken=tuple((t, ("I1",)) for t in at[:3]),
                            issues=({"issue_id": "I1", "type": C.HABIT, "target": "배달", "found_at": at[0], "certainty": "확정", "evidence": []},))
    got = T.tone(v, [], [{"issue_id": "I1", "state": "안 지킴"}])
    assert got["recent"] == [True] * 4 and got["level"] == 3


def test_tone_counts_a_week_once():
    """12/27(일) 주간과 12/31(목) 월간은 다른 주다. 같은 주에 두 번 나가면 뒤의 것만 센다."""
    v = view(HIST, at="2026-12-13T21:00:00")
    led = [{"issue_id": "I1", "feedback_at": t, "status": "유지", "direction": BAD, "value": 1, "base": 1, "close_reason": None}
           for t in ("2026-12-10T21:00:00", "2026-12-13T21:00:00")]
    v = dataclasses.replace(v, issues=({"issue_id": "I1", "type": C.HABIT, "target": "배달", "found_at": "", "certainty": "확정", "evidence": []},),
                            ledger=tuple(led[:1]))
    assert T.tone(v, led[1:], [])["level"] == 1 and T.tone(v, led[1:], [])["recent"] == [True]


# ---------------------------------------------------------------- 제안의 효과
def effect(target, action, strength=None, live=(), comments=(), hist=HIST, at="2026-12-13T21:00:00"):
    return E.effect(view(hist, live, comments, at), {"target": target, "action": action, "strength": strength or {}})


def test_effect_of_each_action():
    per = 26 * 7 / 92                                          # 92일(8/31~11/30)에 26번
    cut = effect("배달", "줄이기", {"per_week": 1})
    assert cut["monthly"] == round(10_000 * 30 / 7) and "한 번 10,000 × 주 1.0번" in cut["calc"]
    assert effect("배달", "줄이기", {"per_week": 9})["monthly"] == effect("배달", "끊기")["monthly"] == round(10_000 * per * 30 / 7)
    month = round(10_000 * per * 30 / 7)
    assert effect("배달", "상한 정하기", {"amount": 50_000})["monthly"] == month - 50_000
    assert effect("배달", "상한 정하기", {"amount": 999_999})["monthly"] == 0
    assert effect("배달", "경비 청구")["monthly"] == month
    assert effect("배달", "바꾸기", {"to": "집밥"})["monthly"] is None and effect("없는 용도", "끊기")["monthly"] is None
    assert effect("없는 용도", "상한 정하기", {"amount": 1})["monthly"] is None and effect("없는 용도", "경비 청구")["monthly"] is None
    assert effect("배달", "상한 정하기", {"amount": "많이"})["monthly"] is None


def test_effect_of_cancelling_uses_the_last_price():
    hist = [*HIST, *monthly([3, 3, 3], [-9900, -9900, -12900])]
    assert effect("영상", "해지", hist=hist, at="2026-12-06T21:00:00") == {"monthly": 12900, "calc": "영상 월 12,900"}
    assert effect("영상", "해지", hist=hist)["monthly"] is None                # 예정일이 지나도록 안 나갔다: 이미 끊겼다
    new = [row("2026-12-05", -4900, "구독", "웹툰")]
    assert effect("웹툰", "해지", live=new) == {"monthly": None, "calc": "마지막 결제 4,900, 다음 결제는 아직 모름"}
    assert effect("모르는 것", "해지")["monthly"] is None


def test_effect_of_a_reason_uses_recent_weeks_only():
    late = [row(f"2026-12-{d:02d}", -9000, "택시", "택시") for d in (2, 4, 9)]
    e = effect("택시 · 늦잠", "끊기", live=late, comments=[(r, "늦잠") for r in late])
    assert e["monthly"] == round(27_000 / 13 * 30)                             # 운영 13일에 3번
    assert effect("택시 · 늦잠", "끊기", live=late[:1], comments=[(late[0], "늦잠")], at="2026-12-05T21:00:00")["monthly"] is None      # 엿새가 안 됐다
    assert effect("택시 · 비", "끊기", live=late, comments=[(r, "늦잠") for r in late])["monthly"] is None


def test_goal_plan_by_hand():
    v = view([*HIST, *[income(f"2026-{m:02d}-25", 400_000) for m in (9, 10, 11)]], at="2026-12-06T21:00:00",
             goal={"name": "g", "amount": 1, "deadline": "2027-01-01", "current_saved": 100_000, "monthly_target": 1, "created_at": ""})
    left = v.facts["cashflow"]["monthly_leftover"]
    got = E.goal_plan(v, 1_000_000, "2027-04-30")
    assert got["monthly_target"] == 180_000 and got["gap"] == max(0, 180_000 - left) and f"{left:,}" in got["calc"]
    assert E.goal_plan(v, 50_000, "2027-04-30")["monthly_target"] == 0          # 이미 다 모았다
    with pytest.raises(ValueError):
        E.goal_plan(v, 1, "내년")
    no_goal = dataclasses.replace(v, goal=None, accounts=({"account_id": "a", "institution": "", "kind": "적금", "balance": 30_000, "as_of": ""},
                                                          {"account_id": "b", "institution": "", "kind": "입출금", "balance": 9, "as_of": ""},
                                                          {"account_id": "c", "institution": "", "kind": "적금", "balance": None, "as_of": ""}))
    assert E.saved_now(no_goal) == 30_000


def test_goal_change_shows_the_new_plan():
    e = effect("목표", "목표 조정", {"deadline": "2027-12-31"})
    assert e["monthly"] is None and "월 76,924" in e["calc"]                    # 100만 ÷ 13달 올림


def test_forecast_gap_is_target_minus_expected():
    f = FC.forecast(view(flat_history(), at="2026-12-13T21:00:00"))
    assert f["gap"] == max(0, f["target"] - f["expected"])
