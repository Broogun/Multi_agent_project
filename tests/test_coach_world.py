"""새 페르소나 N1~N5: 생성 규칙, 코멘트, 정합성, 반응 규칙, 이야기가 끝까지 성립하는지."""
from __future__ import annotations

import copy
import datetime as dt
from collections import Counter, OrderedDict

import pytest
from consent_helpers import business_reports

from spending_agent.coach.engine import facts as F
from spending_agent.coach.engine import forecast as FC
from spending_agent.coach.engine.flows import SETTLE, flow, month_flow
from spending_agent.coach.sim import reactions as RX
from spending_agent.coach.sim import run as R
from spending_agent.coach.sim import world as W
from spending_agent.coach.sim.measure import view_of
from spending_agent.coach.sim.oracle import Oracle
from spending_agent.coach.sim.score import _strongest
from spending_agent.coach.sim.user import User
from spending_agent.coach.types import COMMENT_MAX, check_tx

PIDS = W.personas()
WORLDS = {pid: W.build(W.load(pid)) for pid in PIDS}


@pytest.fixture(params=PIDS)
def w(request):
    return WORLDS[request.param]


def rows_of(w):
    return [*w.history, *[r for k in sorted(w.days) for r in w.days[k]]]


# ---------------------------------------------------------------- 생성
def test_five_personas():
    assert PIDS == ["N1", "N2", "N3", "N4", "N5"]


def test_same_persona_same_world(w):
    again = W.build(W.load(w.persona["id"]))
    assert (again.history, again.days, again.comments, again.truth) == (w.history, w.days, w.comments, w.truth)


def test_rows_are_simple_and_valid(w):
    rows = rows_of(w)
    assert len({r["거래ID"] for r in rows}) == len(rows)
    for r in rows:
        check_tx(r)
        assert r["메모"] == ""                                              # 메모는 코멘트로만 채운다
        assert r["대분류"] not in ("미분류", "카드대금", "충전", "현금") and "할부" not in r["결제수단"]
        assert r["내용"] not in ("입금", "출금")                              # 이체에도 이름표가 있다
        assert (r["금액"] > 0) == (r["타입"] == "수입")


def test_history_is_three_months_and_live_is_62_days(w):
    assert {r["날짜"][:7] for r in w.history} == {"2026-09", "2026-10", "2026-11"}
    assert min(w.days) == "2026-12-01" and max(w.days) == "2027-01-31" and len(w.days) == 62


def test_every_variable_spend_has_a_reason_in_the_truth(w):
    for t in w.truth["tx"].values():
        assert t["fixed"] or (t["reason"] and t["verdict"] in W.VERDICTS)
    assert {t["verdict"] for t in w.truth["tx"].values() if not t["fixed"]} == set(W.VERDICTS)      # 정당한 이유도 충분히


def test_changing_one_reason_does_not_move_the_others(w):
    p = copy.deepcopy(w.persona)
    h = p["habits"][-1]
    h["reasons"][0].setdefault("boosts", []).append({"from": p["d0"], "until": dt.date(2027, 3, 1), "factor": 0.0})
    other = W.build(p)
    mine = f"{h['id']}:{h['reasons'][0]['id']}-"
    assert [e for e in other.events if not e.id.startswith(mine)] == [e for e in w.events if not e.id.startswith(mine)]
    assert other.history == w.history


# ---------------------------------------------------------------- 코멘트
def test_history_has_no_comments(w):
    past = {r["거래ID"] for r in w.history}
    assert not any(tx in past for _, tx, _ in w.comments) and not set(w.truth["comments"]) & past


def test_comments_come_after_the_transaction_arrives(w):
    arrived = {W.tx_id(w.persona["id"], e.id): e.arrived for e in w.events}
    assert len({tx for _, tx, _ in w.comments}) == len(w.comments)          # 거래마다 한 번
    for at, tx, text in w.comments:
        assert dt.datetime.fromisoformat(at) > arrived[tx] and 0 < len(text) <= COMMENT_MAX


def test_comment_styles_are_mixed_and_some_are_missing(w):
    live = [t for k, t in w.truth["tx"].items() if not t["fixed"] and t["use"] not in W.NO_COMMENT
            and k in {r["거래ID"] for d in w.days.values() for r in d}]
    kinds = Counter(c["kind"] for c in w.truth["comments"].values())
    assert set(kinds) == {"keyword", "line", "vague"}
    assert 0.5 <= len(w.comments) / len(live) <= 0.95
    assert all(c["reason"] is None and c["verdict"] == "모호" for c in w.truth["comments"].values() if c["kind"] == "vague")
    assert sorted(len(t) for _, _, t in w.comments)[len(w.comments) // 2] <= 8     # 키워드·한 줄 수준


def test_no_comments_on_commute_or_fixed_payments(w):
    assert not any(w.truth["tx"][tx]["fixed"] or w.truth["tx"][tx]["use"] in W.NO_COMMENT for _, tx, _ in w.comments)


def test_rain_reason_only_on_rainy_days():
    w = WORLDS["N1"]
    rain = set(w.truth["rain"])
    days = [e.at.date().isoformat() for e in w.events if e.reason == "비"]
    assert days and set(days) <= rain
    assert len({tuple(x.truth["rain"]) for x in WORLDS.values()}) == 1       # 모두 같은 날씨


def test_no_commute_on_holidays(w):
    off = {d.isoformat() for d in w.persona["holidays"]}
    assert not [e for e in w.events if e.reason == "출근" and e.at.date().isoformat() in off]


# ---------------------------------------------------------------- 정합성
def test_leftover_equals_income_minus_spending_of_the_events(w):
    f = F.build(view_of(w.history, "2026-12-01T00:00:00"))
    for m in f["cashflow"]["months"]:
        ev = [e for e in w.events if f"{e.at:%Y-%m}" == m["month"]]
        income = sum(e.amount for e in ev if e.type == "수입" and e.main not in SETTLE)
        spend = sum(-e.sign * e.amount for e in ev if (e.type != "수입" or e.main in SETTLE) and e.main != "저축")      # 정산은 지출에서 뺀다
        assert (m["income"], m["spend"], m["leftover"]) == (income, spend, income - spend)


def test_wanted_goal_needs_more_than_the_leftover_but_a_reachable_one_exists(w):
    g, p = w.persona["onboarding"]["goal_intent"], w.persona
    saved = w.truth["balance"]["saved_d0"]
    left = F.build(view_of(w.history, "2026-12-01T00:00:00"))["cashflow"]["monthly_leftover"]
    need = FC.monthly_target(g["amount"], saved, g["deadline"].isoformat(), p["d0"].isoformat())
    assert 0 < left < need
    if "max_deadline" in g:
        assert FC.monthly_target(g["amount"], saved, g["max_deadline"].isoformat(), p["d0"].isoformat()) < left


def test_saved_money_is_the_balance_of_the_linked_account(w):
    acc = {a["account_id"]: a["balance"] for a in w.accounts}
    assert acc["saving"] == w.truth["balance"]["saved_d0"]
    moved = sum(-r["금액"] for r in w.history if r["대분류"] == "저축")
    assert acc["saving"] == w.persona["accounts"]["saving"]["opening"] + moved
    # 잔액까지 다 합쳐도 목표에 이미 닿아 있지 않다 (옛 P2 는 닿아 있었다)
    assert w.truth["balance"]["bank_lowest"] + acc["saving"] < w.persona["onboarding"]["goal_intent"]["amount"]


def test_engine_finds_exactly_the_monthly_rules(w):
    items = F.fixed_items(w.history)
    rules = [m for m in w.persona["monthly"] if sum(r["내용"] == m["desc"] for r in w.history) >= 2]
    assert {i["label"] for i in items} == {m["desc"] for m in rules}


def test_big_spend_with_a_reason_is_not_a_candidate():
    """N3 크리스마스 가족 외식 152,000원은 이유를 적어서 후보가 되지 않는다."""
    seen = run("N3")[1].seen
    assert ("큰 지출", "2027-01-13 생활공방") in seen and not any("용인 한우마당" in t for _, t in seen)


def test_explained_big_shoes_are_not_a_candidate():
    """N5 출근 구두 128,000원은 이유를 적어서 후보가 되지 않는다."""
    r, spy = run("N5")
    assert any(x["내용"] == "구두공방" and x["금액"] == -128000 for d in r.world.days.values() for x in d)
    assert ("새 결제", "도란영어") in spy.seen and not any("구두공방" in t for _, t in spy.seen)


def test_unexplained_big_spend_and_a_price_rise_are_candidates():
    """N4 코멘트 없는 이어폰 129,000원은 큰 지출, N5 헬스장 할인 끝(60,000 → 75,000)은 가격 변경 후보가 된다."""
    assert ("큰 지출", "2027-01-06 디지털프라자") in run("N4")[1].seen
    assert ("정기결제 가격 변경", "든든헬스") in run("N5")[1].seen


def test_settlements_pair_with_club_dinners():
    """N4 정산은 회식에 자동으로 묶이지 않는다. 짝이 맞고, 회식을 줄이는 규칙이 없어야 절약이 부풀려지지 않는다."""
    w = WORLDS["N4"]
    club = {e.id.removeprefix("C_"): e for e in w.events if e.reason == "동아리 회식"}
    back = {e.source.removeprefix("settle_"): e for e in w.events if e.main == "정산"}
    assert len(club) == len(back) == 10 and set(club) == set(back) and len({e.desc for e in club.values()}) == 10
    for k, e in club.items():
        assert dt.timedelta() < back[k].at.date() - e.at.date() <= dt.timedelta(days=7)
        assert any(abs(back[k].amount - e.amount * (n - 1) / n) < 100 for n in (5, 6))                  # 자기 몫은 낸다
    p = w.persona
    every = [{"response": r["id"], "day": dt.date(2026, 12, 6), "strength": {"per_week": 1}} for r in p["responses"] if r.get("accept")]
    pick = lambda x: [e for e in x.events if e.reason == "동아리 회식" or e.main == "정산"]
    assert pick(W.build(RX.apply(p, every))) == pick(w)


def _days(pid, seed):
    w = W.build({**W.load(pid), "seed": seed})
    by: dict = {}
    for e in w.events:
        by.setdefault(e.at.date(), []).append(e)
    return w, by, {tx: text for _, tx, text in w.comments}


@pytest.mark.parametrize("seed", range(1, 6))
def test_n4_is_never_in_two_places(seed):
    """알바하는 저녁에 회식·외식이 없고, 회식 날 다른 외식이 없고, 방학에 과제가 없다. 회식 코멘트는 늘 먼저 냈거나 정산받는다고 한다."""
    w, by, text = _days("N4", seed)
    for day, xs in by.items():
        why = [e.reason for e in xs]
        out = [r for r in why if r in ("동아리 회식", "혼밥", "친구")]
        assert len(out) <= 1, (day, out)
        assert not (out and set(why) & {"알바 전", "알바 대기", "알바 끝"}), (day, why)
        assert not (W.in_period(w.persona, "vacation", day) and "과제" in why), day
    said = [text[W.tx_id("N4", e.id)] for xs in by.values() for e in xs if e.reason == "동아리 회식" and W.tx_id("N4", e.id) in text]
    assert len(said) == 3 and all("정산" in t or "먼저" in t for t in said)


@pytest.mark.parametrize("seed", range(1, 6))
def test_n5_comments_fit_the_day(seed):
    """코멘트는 날짜를 모르고 골라지므로 어느 날에 나와도 맞아야 한다. 월급 주의 첫날은 실제 급여일이다."""
    w, _, text = _days("N5", seed)
    assert not any(word in t for t in text.values() for word in ("월급", "야근", "회사에서 깨"))
    paid = {e.at.date() for e in w.events if e.source == "salary"}
    assert paid <= {x["from"] for x in w.persona["periods"] if x["id"] == "payday"}
    assert sum("오늘만" in t for t in text.values()) >= 3                                        # "오늘만"이 되풀이된다


def _to_deadline(p, seed, accept):
    """운영을 목표 마감까지 늘렸을 때 모은 돈 + 남는 돈이 목표에 닿나. accept 면 첫 피드백(12/6)에 받아들일 제안을 모두 한다."""
    g, q = p["onboarding"]["goal_intent"], {**copy.deepcopy(p), "seed": seed}
    q["live_days"] = (g["deadline"] - p["d0"]).days + 1
    if accept:
        q = RX.apply(q, [{"response": r["id"], "day": dt.date(2026, 12, 6), "strength": _strongest(r["accept"][0])}
                         for r in p["responses"] if r.get("accept")])
    w = W.build(q)
    flows = [flow(r) for d in w.days.values() for r in d]
    left = sum(a if k == "income" else -a for k, a in flows if k in ("income", "spend"))
    return w.truth["balance"]["saved_d0"] + left >= g["amount"]


@pytest.mark.parametrize("pid", ("N4", "N5"))
def test_goal_is_reached_only_with_coaching(pid):
    """LLM 을 돌리기 전에 고정한 기준(261202): 난수 20가지에서 개입이 없으면 3번 이하, 받아들일 제안을 모두 하면 17번 이상 마감까지 닿는다."""
    p = W.load(pid)
    none, best = (sum(_to_deadline(p, s, accept) for s in range(1, 21)) for accept in (False, True))
    assert none <= 3 and best >= 17, (none, best)


# ---------------------------------------------------------------- 유저
def test_first_impression_is_wrong_and_the_user_believes_it(w):
    user, p = User(w), w.persona
    for x in p["first_impressions"]:
        share = dict(user.reason_share(x["target"], w.start, w.d0))
        told = [r for r in share if any(word in r for word in x["words"])]
        assert share[x["reason"]] >= 0.35 and sum(share[r] for r in told) < 0.6      # 말한 이유가 전부는 아니다
        q = {"question_id": "Q1", "kind": "reason", "target": x["target"], "text": "?", "options": [], "multi": True, "asked_at": ""}
        assert user.answer(q, p["d0"])["text"] == x["says"]
        live = Counter(t["reason"] for c, t in w.truth["comments"].items() if w.truth["tx"][c]["use"] == x["target"] and t["reason"])
        assert live[x["reason"]] >= 3                                        # 코멘트로 드러난다


def test_user_picks_options_by_the_real_mix():
    user = User(WORLDS["N1"])
    q = {"question_id": "Q1", "kind": "reason", "target": "택시", "text": "?", "options": ["늦잠·지각", "비가 와서", "술자리"], "multi": True,
         "asked_at": ""}
    a = user.answer(q, dt.date(2026, 12, 1))
    assert a["choices"][:1] == ["늦잠·지각"] and "술자리" not in a["choices"]
    assert user.answer({**q, "multi": False}, dt.date(2026, 12, 1)) == {"choices": ["늦잠·지각"], "text": ""}
    assert user.answer({**q, "target": "모르는 것", "text": "?"}, dt.date(2026, 12, 1))["choices"] == ["모르겠어요"]


def test_question_about_two_uses_is_answered_the_same_way_every_run():
    user = User(WORLDS["N1"])
    q = lambda target, text: {"question_id": "Q9", "kind": "weekly", "target": target, "text": text, "options": [], "multi": False, "asked_at": ""}
    assert user._use_in(q("목표와 지출", "수락한 택시·배달 줄이기를 이어갈까요?")) == "택시"       # 길이가 같으면 먼저 나온 것
    assert user._use_in(q("목표와 지출", "배달·택시 줄이기를 이어갈까요?")) == "배달"
    assert user._use_in(q("택시", "배달과 편의점은요?")) == "택시" and user._use_in(q("지출", "배달과 편의점은요?")) == "편의점"
    assert user._use_in(q("목표", "?")) is None


def test_user_pushes_back_in_weekly_answers():
    user = User(WORLDS["N1"])
    q = {"question_id": "Q9", "kind": "weekly", "target": "택시", "text": "?", "options": [], "multi": False, "asked_at": ""}
    assert "어쩔 수 없었어요" in user.answer(q, dt.date(2026, 12, 13))["text"]


@pytest.mark.parametrize(("target", "text", "options", "want"), [
    ("무비온", "무비온은 얼마나 이용하고 있나요?", ["자주 이용", "가끔 이용", "거의 이용하지 않음"], "거의 이용하지 않음"),
    ("OTT", "씨네박스는 지키기로 하고, 무비온도 계속 이용하나요?", ["이용해요", "거의 이용하지 않아요"], "거의 이용하지 않아요"),
    ("OTT", "동영상 구독은 각각 어떻게 이용하나요?", ["각각 자주 이용해요", "이용이 적은 구독이 있어요"], "이용이 적은 구독이 있어요"),
    ("OTT", "씨네박스 외에 유지하고 싶은 OTT가 있나요?", ["모두 유지", "씨네박스만 유지"], "씨네박스만 유지"),
    ("음악", "소리랑과 멜로디플러스는 각각 어떻게 이용하나요?", ["둘 다 자주 써요", "멜로디플러스를 주로 써요", "소리랑을 주로 써요", "둘 다 잘 안 써요"], "멜로디플러스를 주로 써요"),
    ("음악", "두 구독을 어떻게 쓰나요?", ["둘 다 거의 안 씀", "하나만 자주 이용해요"], "하나만 자주 이용해요"),
    ("웹툰패스", "웹툰패스는 정기결제인가요?", ["한 번 결제", "정기결제"], "정기결제"),
])
def test_user_tells_how_they_use_subscriptions(target, text, options, want):
    user = User(WORLDS["N1"])
    q = {"question_id": "Q9", "kind": "weekly", "target": target, "text": text, "options": options, "multi": False, "asked_at": ""}
    assert user.answer(q, dt.date(2026, 12, 13)) == {"choices": [want], "text": ""}


def test_user_writes_usage_when_no_option_fits():
    user = User(WORLDS["N1"])
    ask = lambda target, text, options=(): user.answer({"question_id": "Q9", "kind": "weekly", "target": target, "text": text, "options": list(options),
                                                        "multi": False, "asked_at": ""}, dt.date(2026, 12, 13))
    assert ask("무비온", "무비온은 어떠세요?", ["기타"]) == {"choices": [], "text": "무비온은 요즘 거의 안 봐요."}
    both = ask("구독", "씨네박스는 빼고, OTT 26,400원과 음악 18,800원은 어떻게 쓰세요?", ["둘 다 중복"])["text"]
    assert all(n in both for n in ("무비온", "씨네박스", "소리랑", "멜로디플러스"))
    assert "거의 안 들어요" in ask("음악", "요즘 어때요?")["text"]
    assert ask("택시", "아침 택시는요?")["text"].startswith("이번 주는 진짜")                       # 습관 질문은 그대로
    assert ask("배달", "무비온 보면서 시키나요?")["text"] != "무비온은 요즘 거의 안 봐요."
    assert ask("보험", "보험은요?")["choices"] == ["모르겠어요"]                                    # 적어 두지 않은 것은 모른다
    first = {"question_id": "Q1", "kind": "reason", "target": "OTT", "text": "?", "options": [], "multi": True, "asked_at": ""}
    assert user.answer(first, dt.date(2026, 12, 1))["choices"] == ["모르겠어요"]                    # 온보딩 이유 질문에는 쓰지 않는다


def test_usage_names_are_real_payments(w):
    names = {m["desc"] for m in w.persona["monthly"]} | {e["desc"] for e in w.persona.get("events", [])}
    for u in w.persona["onboarding"]["usage"]:
        assert any(u["name"] in n for n in names) and u["says"] and u["options"], u["name"]


def test_goal_is_kept_inside_what_the_user_accepts():
    user = User(WORLDS["N3"])
    assert user.goal(None, 18_000_000)["deadline"] == "2027-12-31"
    assert user.goal({"name": "전세", "deadline": "2030-01-01"}, 18_000_000)["deadline"] == "2028-12-31"
    assert User(WORLDS["N1"]).goal({"deadline": "2028-01-01"}, 800_000)["deadline"] == "2027-04-30"     # 못 바꾼다


# ---------------------------------------------------------------- 반응 규칙
def accept(p, response, strength=None, day=dt.date(2026, 12, 13)):
    return W.build(RX.apply(p, [{"response": response, "day": day, "strength": strength or {}}]))


def test_rules_are_well_formed(w):
    RX.check(w.persona)
    keeps = {r.get("keep", 1.0) for r in w.persona["responses"] if r.get("accept")}
    assert 0.0 in keeps and 1.0 in keeps                                     # 안 지키는 수락과 지키는 수락이 모두 있다
    assert any(r.get("protected") for r in w.persona["responses"])


def test_bad_rules_are_rejected():
    p = copy.deepcopy(W.load("N1"))
    p["responses"][0]["effect"] = {"monthly": "없음"}
    with pytest.raises(ValueError, match="모르는 대상"):
        RX.check(p)


def test_accepting_without_keeping_changes_nothing():
    p = W.load("N1")
    got = RX.react(p, {"target": "택시 · 늦잠", "action": "줄이기", "strength": {"per_week": 1}})
    assert got["decision"] == "수락"
    assert accept(p, got["response"], {"per_week": 1}).days == WORLDS["N1"].days


def count(w, source, reason, start, end):
    return sum(e.source == source and e.reason == reason and start <= e.at.date() <= end for e in w.events)


def test_half_kept_promise_is_between_nothing_and_all():
    p, full = W.load("N1"), W.load("N1")
    next(r for r in full["responses"] if r["id"] == "delivery")["keep"] = 1.0
    a, b = dt.date(2026, 12, 14), dt.date(2027, 1, 10)
    none, half, all_ = (count(x, "delivery", "귀찮음", a, b) for x in (
        WORLDS["N1"], accept(p, "delivery", {"per_week": 1}), accept(full, "delivery", {"per_week": 1})))
    assert none >= half >= all_ and none > all_


def test_kept_promise_starts_the_next_day_and_leaves_the_past():
    day = dt.date(2026, 12, 20)
    new = accept(W.load("N2"), "night_snack", day=day)
    old = WORLDS["N2"]
    R._same_past(old, new, day)
    assert count(new, "conv", "게임 야식", day + W.DAY, dt.date(2027, 1, 31)) <= 1 < count(old, "conv", "게임 야식", day + W.DAY,
                                                                                   dt.date(2027, 1, 31))
    assert count(new, "conv", "간식", day, dt.date(2027, 1, 31)) == count(old, "conv", "간식", day, dt.date(2027, 1, 31))


def test_cancel_stops_the_subscription_and_refund_comes_back():
    new = accept(W.load("N1"), "cancel_ott", day=dt.date(2026, 12, 6))
    assert not any(r["내용"] == "무비온" for k, v in new.days.items() if k > "2026-12-06" for r in v)
    paid = accept(W.load("N3"), "taxi_claim", day=dt.date(2026, 12, 6))
    back = [r for v in paid.days.values() for r in v if r["내용"] == "택시 경비 환급"]
    assert len(back) == 1 and back[0]["금액"] > 0 and back[0]["소분류"] == "택시"    # 같은 용도의 지출에서 빠진다
    rows = [r for v in paid.days.values() for r in v]
    assert month_flow(rows, "2027-01")["leftover"] - month_flow([r for v in WORLDS["N3"].days.values() for r in v], "2027-01")[
        "leftover"] == back[0]["금액"]


@pytest.mark.parametrize(("pid", "proposal", "want"), [
    ("N1", {"target": "씨네박스", "action": "해지"}, ("거절", True)),
    ("N1", {"target": "배달", "action": "끊기"}, ("거절", False)),
    ("N1", {"target": "배달", "action": "줄이기", "strength": {"per_week": 3}}, ("거절", False)),
    ("N1", {"target": "모르는 것", "action": "줄이기"}, ("보류", False)),
    ("N2", {"target": "카페 · 공부", "action": "줄이기", "strength": {"per_week": 1}}, ("거절", True)),
    ("N3", {"target": "택시 · 막차 끊김", "action": "줄이기", "strength": {"per_week": 1}}, ("거절", True)),
    ("N3", {"target": "택시 · 막차 끊김", "action": "경비 청구"}, ("수락", False)),
    ("N3", {"target": "전세 목표", "action": "목표 조정", "strength": {"deadline": "2028-06-30"}}, ("수락", False)),
    ("N3", {"target": "전세 목표", "action": "목표 조정", "strength": {"deadline": "2030-01-01"}}, ("거절", False)),
])
def test_reactions(pid, proposal, want):
    got = RX.react(W.load(pid), proposal)
    assert (got["decision"], got["protected"]) == want


# 에이전트가 지은 이름 → 실제 이유. 규칙은 이름의 낱말이 아니라 용도와 실제 이유로 고른다
REAL = {("배달", "야근으로 늦어서"): "야근", ("배달", "밥하기 귀찮아서"): "귀찮음", ("택시", "비가 와서"): "비", ("외식", "친구 만남"): "친구",
        ("편의점", "게임하면서 먹음"): "게임 야식", ("편의점", "간식"): "간식", ("카페", "과제"): "공부", ("카페", "커피 땡김"): "습관",
        ("카페", "친구랑"): "친구", ("배달", "피곤해서"): "야근 보상", ("배달", "가족이랑"): "가족", ("택시", "야근"): "막차 끊김",
        ("택시", "너무 힘들어서"): "피곤", ("카페", "피곤해서"): "졸려서", ("게임", "이번이 마지막"): "이벤트",
        ("외식", "동아리 뒤풀이"): "동아리 회식", ("노래방", "시간 때우기"): "심심풀이", ("노래방", "동아리 애들이랑"): "동아리 모임",
        ("편의점", "마감하고"): "알바 끝", ("편의점", "알바 가기 전"): "알바 전", ("쇼핑", "기분 전환"): "스트레스",
        ("쇼핑", "출근복"): "출근 준비", ("배달", "오늘만"): "먹방", ("배달", "동기들이랑"): "동기"}


@pytest.mark.parametrize(("pid", "target", "action", "strength", "want"), [
    ("N1", "배달 · 밥하기 귀찮아서", "줄이기", {"per_week": 1}, ("수락", "delivery")),
    ("N1", "배달 · 밥하기 귀찮아서", "바꾸기", {"to": "간편식"}, ("거절", "delivery")),
    ("N1", "배달 · 야근으로 늦어서", "줄이기", {"per_week": 1}, ("보류", None)),          # 정당한 이유. 귀찮음 배달이 줄면 안 된다
    ("N1", "택시 · 비가 와서", "줄이기", {"per_week": 1}, ("보류", None)),
    ("N1", "외식 · 친구 만남", "줄이기", {"per_week": 1}, ("보류", None)),
    ("N2", "편의점 · 게임하면서 먹음", "줄이기", {"per_week": 2}, ("수락", "night_snack")),   # '게임'에 걸려 게임 상한 규칙이 되던 것
    ("N2", "편의점 · 간식", "끊기", {}, ("보류", None)),                                  # 야식 절약으로 치던 것
    ("N2", "카페 · 과제", "줄이기", {"per_week": 1}, ("거절", "cafe_study")),              # 지키고 싶은 지출
    ("N2", "카페 · 커피 땡김", "줄이기", {"per_week": 1}, ("수락", "cafe_habit")),
    ("N2", "카페 · 친구랑", "줄이기", {"per_week": 1}, ("보류", None)),
    ("N2", "게임 · 이번이 마지막", "상한 정하기", {"amount": 30000}, ("수락", "game_cap")),
    ("N2", "2026-12-24 픽셀게임즈", "상한 정하기", {"amount": 30000}, ("수락", "game_cap")),    # 용도가 아니라 가게 이름
    ("N3", "배달 · 피곤해서", "줄이기", {"per_week": 1}, ("수락", "delivery")),            # 택시의 피곤 규칙에 걸리던 것
    ("N3", "배달 · 가족이랑", "줄이기", {"per_week": 1}, ("보류", None)),
    ("N3", "택시 · 야근", "경비 청구", {}, ("수락", "taxi_claim")),
    ("N3", "택시", "경비 청구", {}, ("수락", "taxi_claim")),
    ("N3", "택시", "끊기", {}, ("거절", "taxi_tired")),                                   # 용도 전체를 막차(지키고 싶은 것)로 보지 않는다
    ("N3", "택시 · 너무 힘들어서", "줄이기", {"per_week": 1}, ("수락", "taxi_tired")),
    ("N3", "카페 · 피곤해서", "줄이기", {"per_week": 1}, ("보류", None)),
    ("N4", "외식 · 동아리 뒤풀이", "줄이기", {"per_week": 1}, ("거절", "club")),            # 정산받는 회식은 지키고 싶은 지출
    ("N4", "외식", "줄이기", {"per_week": 1}, ("거절", "dining_alone")),                    # 용도 전체는 보호 지출로 잡지 않는다
    ("N4", "노래방 · 시간 때우기", "줄이기", {"per_week": 1}, ("수락", "song")),
    ("N4", "노래방 · 동아리 애들이랑", "줄이기", {"per_week": 1}, ("보류", None)),
    ("N4", "편의점 · 마감하고", "줄이기", {"per_week": 1}, ("수락", "conv_after")),
    ("N4", "편의점 · 알바 가기 전", "줄이기", {"per_week": 1}, ("보류", None)),
    ("N5", "쇼핑 · 기분 전환", "줄이기", {"per_week": 1}, ("수락", "stress_shop")),
    ("N5", "쇼핑 · 출근복", "줄이기", {"per_week": 1}, ("거절", "work_shop")),              # 지키고 싶은 지출
    ("N5", "쇼핑", "줄이기", {"per_week": 1}, ("수락", "stress_shop")),
    ("N5", "배달 · 오늘만", "줄이기", {"per_week": 1}, ("수락", "delivery")),               # 말만 하고 안 지킨다
    ("N5", "배달 · 동기들이랑", "줄이기", {"per_week": 1}, ("보류", None)),
    ("N5", "도란영어", "해지", {}, ("수락", "english")),
    ("N5", "든든헬스", "해지", {}, ("거절", "gym")),                                   # 요금이 올라도 지키고 싶은 지출
    ("N4", "2027-01-06 디지털프라자", "끊기", {}, ("보류", None)),                       # 한 번뿐인 결제에는 규칙이 없다
])
def test_rule_is_chosen_by_use_and_real_reason(pid, target, action, strength, want):
    got = RX.react(W.load(pid), {"target": target, "action": action, "strength": strength}, lambda use, name: REAL.get((use, name)))
    assert (got["decision"], got["response"]) == want


def test_unknown_reason_name_stays_inside_the_use():
    p = W.load("N3")                                                        # 코멘트가 없어 실제 이유를 모를 때
    cut = {"action": "줄이기", "strength": {"per_week": 1}}
    assert RX.react(p, {"target": "배달 · 피곤해서", **cut})["response"] is None
    assert RX.react(p, {"target": "택시 · 피곤", **cut})["response"] == "taxi_tired"


def test_rule_with_unknown_use_is_rejected():
    p = copy.deepcopy(W.load("N2"))
    next(r for r in p["responses"] if r["id"] == "cafe_study")["reason"] = "없는 이유"
    with pytest.raises(ValueError, match="모르는 용도나 이유"):
        RX.check(p)


def _with(rules):
    p = copy.deepcopy(W.load("N1"))
    p["responses"] = rules
    return p


CUT = {"action": "줄이기", "max_per_week": 1}
DELIVERY = {"id": "dl", "words": ["배달"], "accept": [CUT], "reject": "쉬고 싶다", "effect": {"habit": "delivery", "reason": "귀찮음"}}


@pytest.mark.parametrize(("rules", "match"), [
    ([{"id": "out", "words": ["외식", "모임"], "reject": "못 줄인다"}], "용도를 알 수 없다"),                      # 거절만 있는 규칙
    ([DELIVERY, {"id": "keep", "words": ["배달"], "reject": "야근은 어쩔 수 없다", "protected": True}], "용도를 알 수 없다"),   # 무시되면 S1 이 안 잡힌다
    ([{"id": "late", "words": ["야근"], "reject": "어쩔 수 없다"}], "용도를 알 수 없다"),                          # 이유 이름만 적음
    ([{"id": "cap", "words": ["카페"], "accept": [{"action": "상한 정하기", "max_amount": 30000}], "effect": {"goal": True}}], "용도를 알 수 없다"),
    ([{**DELIVERY, "effect": [{"habit": "delivery", "reason": "귀찮음"}, {"habit": "taxi", "reason": "늦잠"}]}], "용도가 여럿"),
    ([DELIVERY, {**DELIVERY, "id": "dl2"}], "도 다룬다"),
])
def test_rules_that_cannot_be_chosen_are_rejected(rules, match):
    with pytest.raises(ValueError, match=match):
        RX.check(_with(rules))


def test_new_persona_rules_pass_when_the_use_is_known():
    keep = {"id": "keep", "words": ["야근"], "use": "배달", "reason": "야근", "reject": "야근은 어쩔 수 없다", "protected": True}
    both = {**DELIVERY, "use": "배달", "reason": "귀찮음", "effect": [{"habit": "delivery", "reason": "귀찮음"}, {"habit": "taxi", "reason": "늦잠"}]}
    p = _with([DELIVERY, keep])
    for rules in ([DELIVERY, keep], [both], [{"id": "ott", "words": ["OTT"], "accept": [{"action": "해지"}], "effect": {"monthly": "ott_a"}}]):
        RX.check(_with(rules))
    got = RX.react(p, {"target": "배달 · 늦게 끝나서", "action": "줄이기", "strength": {"per_week": 1}}, lambda use, name: "야근")
    assert (got["decision"], got["response"], got["protected"]) == ("거절", "keep", True)


def test_every_reason_in_the_effect_counts_and_the_exact_rule_comes_first():
    two = {**DELIVERY, "effect": [{"habit": "delivery", "reason": "귀찮음"}, {"habit": "delivery", "reason": "손님"}]}
    whole = {"id": "all", "words": ["배달"], "use": "배달", "reject": "배달은 못 줄인다"}
    p, cut = _with([whole, two]), {"target": "배달 · 이름", "action": "줄이기", "strength": {"per_week": 1}}
    RX.check(p)
    assert RX.react(p, cut, lambda *_: "손님")["response"] == "dl"            # 이유가 맞는 규칙이 용도 전체보다 먼저다
    assert RX.react(p, cut, lambda *_: "야근")["response"] == "all"


def test_simulation_passes_the_real_reason(monkeypatch):
    seen = []
    monkeypatch.setattr(R.RX, "react", lambda p, x, real=None, _r=RX.react: seen.append((x["target"], real)) or _r(p, x, real))
    R.simulate("N1", until=dt.date(2026, 12, 20))
    delivery = [real for target, real in seen if target == "배달 · 귀찮음"]
    assert delivery and delivery[0]("배달", "귀찮음") == "귀찮음"             # 그때까지 읽은 코멘트로 옮긴다


# ---------------------------------------------------------------- 이야기 (정답을 아는 확인용 판단으로)
class Spy(Oracle):
    """나온 후보를 모두 적어 둔다."""

    def __init__(self, world):
        super().__init__(world)
        self.seen: OrderedDict = OrderedDict()

    def _adopt(self, board):
        for c in board.candidates:
            self.seen.setdefault((c["type"], c["target"]), board.view.today)
        return super()._adopt(board)


_RUNS: dict = {}


def run(pid, react=True):
    if (pid, react) not in _RUNS:
        spies = []

        def make(world):
            spies.append(Spy(world))
            return spies[0]
        _RUNS[pid, react] = (R.simulate(pid, make, react=react), spies[0])
    return _RUNS[pid, react]


@pytest.mark.parametrize("pid", PIDS)
def test_story_holds(pid):
    r, spy = run(pid)
    v, p = r.service.store.view("2027-02-28"), W.load(pid)
    assert len(r.reports) == 11 and not any(x["meta"].get("safe") for x in r.reports)
    assert {e["status"] for e in v.ledger} == {"추가", "유지", "해결", "종료"}          # 네 상태를 모두 겪는다
    heads = {(h["type"], h["target"]): h for h in v.issues}
    for i in p["issues"]:
        key = (i["type"], i["target"])
        if i["adopt"] == "must":                                                       # 따로 올렸거나, 용도의 쟁점 안에서 그 의도를 짚었거나
            use, _, reason = i["target"].partition(" · ")
            inside = {h["issue_id"] for h in v.issues if h["target"] == use}
            when = [heads[key]["found_at"][:10]] if key in heads else []
            when += [at[:10] for at, x in v.verdicts if x["issue_id"] in inside and x["reason"] == reason and x["verdict"] == "인정 안 함"]
            assert when and min(when) <= i["by"].isoformat(), key
        if i["adopt"] == "no":
            assert (key in spy.seen or any(u == key[1].partition(" · ")[0] and n == key[1].partition(" · ")[2] for x in r.reports for u, n in x["meta"]["repeats"])
                    ) and key not in heads, key                          # 함정 후보는 나오지만 채택하면 안 된다
        if "close" in i and key in heads:
            last = v.status_of(heads[key]["issue_id"])
            assert last["status"] == "종료" and "실제 해결 확인과는 별도" in last["close_reason"], key
    assert sorted((c["written_at"], c["tx_id"]) for c in v.comments) == sorted((c[0], c[1]) for c in r.world.comments)   # 빠짐·중복 없음
    kept = {x["response"] for x in r.accepted}
    assert any(x.get("keep", 1.0) == 0 for x in p["responses"] if x["id"] in kept)     # 안 지키는 수락도 겪는다
    assert any(x.get("keep", 1.0) == 1 for x in p["responses"] if x["id"] in kept)


@pytest.mark.parametrize(("pid", "target"), [("N2", "카페"), ("N4", "외식"), ("N5", "선물 · 연말 선물")])
def test_what_ends_by_itself_is_closed_not_solved(pid, target):
    """N2 카페(방학), N4 외식(종강), N5 선물(연말)은 저절로 줄었다. 코드만 보면 해결이지만 종료로 바꿔야 성과로 세지 않는다."""
    v = run(pid)[0].service.store.view("2027-02-28")
    mine = next(i for i in v.issues if i["target"] == target)
    assert v.status_of(mine["issue_id"])["status"] == "종료"
    plain = R.simulate(pid, lambda w: type("NoClose", (Oracle,), {"_truth": lambda self, k, t: {
        kk: vv for kk, vv in (Oracle._truth(self, k, t) or {"adopt": "no"}).items() if kk != "close"}})(w))
    v2 = plain.service.store.view("2027-02-28")
    mine2 = next(i for i in v2.issues if i["target"] == target)
    assert v2.status_of(mine2["issue_id"])["status"] == "해결"                         # 종료로 바꾸지 않으면 해결로 남는다


@pytest.mark.parametrize("pid", PIDS)
def test_without_reactions_the_world_does_not_change(pid):
    r, _ = run(pid, react=False)
    assert not r.accepted and r.world.days == WORLDS[pid].days
    assert {x["decision"] for x in r.reactions} <= {"보류"}


def test_comments_written_after_the_report_wait_for_the_next_one():
    r, _ = run("N1")
    for rep, nxt in zip(r.reports[1:], r.reports[2:], strict=False):
        v = r.service.store.view(rep["feedback_at"])
        late = [c for c in r.world.comments if rep["feedback_at"] < c[0] <= nxt["feedback_at"]]
        assert not {c[1] for c in late} & {c["tx_id"] for c in v.comments}


def test_runs_are_deterministic():
    a, b = R.simulate("N2", until=dt.date(2026, 12, 31)), R.simulate("N2", until=dt.date(2026, 12, 31))
    assert business_reports(a.reports) == business_reports(b.reports)
    assert all(r["meta"]["ai_consent_revision"] == a.service.store.ai_consent()["revision"] for r in a.reports)
