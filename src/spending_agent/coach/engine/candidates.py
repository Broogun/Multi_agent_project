"""새 쟁점 후보. 숫자와 근거는 여기서 붙고, 채택할지는 판단 구간이 정한다 (docs/12 §3.1).

- 온보딩: 정기결제 중복·가격 변경, 큰 습관 지출. 추세는 후보로 만들지 않는다 (거짓 경보 44%, docs/11 §5).
- 운영: 2주 연속 급증, 같은 이유의 반복, 이유가 여러 이름으로 나뉜 반복 습관(4주 4건 이상 + 미추적 이유 합 3건 이상), 새 결제, 정기결제 가격 변경, 코멘트 없는 큰 지출.
  결제 한 번에서 나오는 것(새 결제·가격 변경·큰 지출)은 4주 동안 후보로 둔다. 그 주에 고르지 않으면 영영 사라지던 것을 막는다.
- 코멘트가 생겨서 처음 보인 이유는 후보가 아니다. 4주 안에 3번 이상 되풀이될 때만 후보가 되고, 과거와 비교하지 않는다(base 없음).
- 이미 있는 쟁점(유형·대상이 같음)은 다시 만들지 않는다. 해결된 것이 다시 늘면 장부가 같은 ID 로 되살린다.
"""
from __future__ import annotations

from collections import defaultdict

from ..types import View
from .facts import fixed_items, is_active
from .flows import DAY, between, is_purchase, use_of
from .patterns import (
    WEEK,
    baseline,
    connected_on,
    label_by_tx,
    today_of,
    variable_rows,
    week_end,
    week_stats,
)
from .questions import covers

DUPLICATE, PRICE, HABIT = "정기결제 중복", "정기결제 가격 변경", "습관 지출"
SPIKE, REPEAT, NEW, BIG = "지출 급증", "이유 반복", "새 결제", "큰 지출"
TYPES = (DUPLICATE, PRICE, HABIT, SPIKE, REPEAT, NEW, BIG)
SEP = " · "                  # 이유 반복의 대상 = "용도 · 이유"

# 초기값
NO_ISSUE = {"대중교통", "교통", "보험", "휴대폰", "통신", "주거", "관리비", "공과금", "병원", "약국", "의료"}
HABITS_MAX = 5               # 온보딩 습관 후보는 큰 것부터. 이유 질문 수(5)와 맞춘다: 물어본 것만 쟁점 후보가 된다
SPIKE_RATIO, SPIKE_MIN = 1.5, 20_000         # 2주 모두 평소의 1.5배 이상이고 주 2만 원 이상 늘었을 때
REPEAT_MIN = 3               # 4주 안에 같은 이유 3번
HABIT_MIN = 4                # 운영 중 습관 지출 재후보: 4주 4번 이상 (주 1회 이상, facts.py 의 습관 기준과 같음)
SUBSCRIPTION = {"구독", "OTT", "음악"}
BIG_MIN = 100_000
KEEP_DAYS = 28               # 결제 한 번에서 나온 후보를 보여 주는 기간. 다음 달 결제 전까지다


def _c(type_: str, target: str, evidence: list[str], value: int | None, base: int | None, calc: str, **more) -> dict:
    return {"type": type_, "target": target, "evidence": evidence, "value": value, "base": base, "calc": calc, **more}


def onboarding(view: View) -> list[dict]:
    facts, out = view.facts or {}, []
    active = [i for i in facts.get("fixed", []) if i["kind"] == "spend" and i["active"]]
    by: dict[str, list[dict]] = defaultdict(list)
    for i in active:
        by[i["use"]].append(i)
    for use, xs in by.items():
        if len(xs) >= 2 and use not in NO_ISSUE:
            total = sum(x["amount"] for x in xs)
            out.append(_c(DUPLICATE, use, [x["tx"][-1] for x in xs], total, None,
                          " + ".join(f"{x['label']} {x['amount']:,}" for x in xs) + f" = {total:,}",
                          items=[x["label"] for x in xs]))
    for i in active:
        ch = i["price_change"]
        if ch and ch["to"] > ch["from"] and i["use"] not in NO_ISSUE:
            out.append(_c(PRICE, i["label"], i["tx"][-2:], ch["to"], ch["from"],
                          f"{ch['to']:,} − {ch['from']:,} = {ch['to'] - ch['from']:,}"))
    asked = {q["target"] for q, _ in view.answers if q["kind"] == "reason"}
    worry = " ".join(a["text"] for q, a in view.answers if q["kind"] == "fixed" and q["target"] == "고민")
    habits = [h for h in facts.get("habits", []) if h["use"] not in NO_ISSUE]
    if asked:
        # 온보딩에서 이유를 물었거나 유저가 고민으로 직접 언급한 습관만 후보로 올린다 (물어본 것과 후보를 맞춤)
        habits = [h for h in habits if any(covers(t, h["use"]) for t in asked) or h["use"] in worry]
    for x in habits[:HABITS_MAX]:
        out.append(_c(HABIT, x["use"], x["tx"][-5:], x["weekly"], x["weekly"], x["calc"], focus=x["focus"], splits=x["splits"]))
    return out


def live(view: View, pats: list[dict]) -> list[dict]:
    end, rows, out = today_of(view), variable_rows(view), []
    sunday = week_end(end)
    # 같은 용도의 쟁점이 이미 있으면 급증을 새로 만들지 않는다. 장부의 방향(나빠짐)과 되살리기가 알린다
    alive = [i for i in view.issues if (view.status_of(i["issue_id"]) or {}).get("status") != "종료"]
    tracked = {i["target"] for i in alive if i["type"] in (HABIT, SPIKE)}
    repeated = {i["target"] for i in alive if i["type"] == REPEAT}
    recent = {r["거래ID"] for r in between(view.rows, max(connected_on(view), end - (KEEP_DAYS - 1) * DAY), end)}
    for p in pats:
        if p["use"] in NO_ISSUE:
            continue
        mine = [r for r in rows if use_of(r) == p["use"]]
        base = baseline(view, lambda r, u=p["use"]: use_of(r) == u)
        two = week_stats(mine, sunday, 2)
        started = sunday - (2 * WEEK - 1) * DAY >= connected_on(view) - DAY      # 운영 2주가 차야 본다 (첫 주는 하루 모자라도 된다)
        spiked = started and p["use"] not in tracked and base["count"] >= 1 and all(
            w["amount"] >= SPIKE_RATIO * base["amount"] and w["amount"] - base["amount"] >= SPIKE_MIN for w in two)
        if spiked:
            tx = [r["거래ID"] for r in between(mine, sunday - (2 * WEEK - 1) * DAY, sunday) if is_purchase(r)]
            out.append(_c(SPIKE, p["use"], tx, two[0]["amount"], round(base["amount"]),
                          f"최근 2주 {two[1]['amount']:,}·{two[0]['amount']:,}, 평소 주 {round(base['amount']):,}"))
        if p["use"] not in tracked:                                              # 용도의 쟁점이 있으면 그 안의 의도로 본다 (쟁점을 둘로 나누지 않는다)
            for x in p["reasons"]:
                if x["count"] >= REPEAT_MIN:
                    out.append(_c(REPEAT, f"{p['use']}{SEP}{x['reason']}", x["tx"], x["amount"], None,
                                  f"최근 4주 '{x['reason']}' {x['count']}번, {x['amount']:,}"))
            # 온보딩에서 놓친 습관 지출의 이유 이름이 여러 개로 나뉘어 개별 3번을 못 채울 때 용도 단위로 다시 올린다
            left = [x for x in p["reasons"] if x["count"] < REPEAT_MIN and f"{p['use']}{SEP}{x['reason']}" not in repeated]
            if not spiked and p["four_weeks"]["count"] >= HABIT_MIN and sum(x["count"] for x in left) >= REPEAT_MIN:
                tx = [t for x in left for t in x["tx"]]
                parts = " · ".join(f"'{x['reason']}' {x['count']}번" for x in left)
                base_amt = round(base["amount"]) or None
                calc = f"최근 4주 {p['four_weeks']['count']}번 {p['four_weeks']['amount']:,} ({parts})" + (
                    f", 평소 주 {base_amt:,}" if base_amt else "")
                out.append(_c(HABIT, p["use"], tx, round(p["four_weeks"]["amount"] / 4), base_amt, calc,
                              reasons=[{k: x[k] for k in ("reason", "count", "amount")} for x in p["reasons"]]))
    labels = label_by_tx(view)
    seen_before = {r["내용"] for r in view.rows if r["거래ID"] not in recent}
    for r in view.rows:
        if r["거래ID"] not in recent or not is_purchase(r) or r["타입"] != "지출":
            continue
        if use_of(r) in SUBSCRIPTION and r["내용"] not in seen_before:
            out.append(_c(NEW, r["내용"], [r["거래ID"]], -r["금액"], None, f"{r['날짜']} 처음 {-r['금액']:,}"))
        elif -r["금액"] >= BIG_MIN and use_of(r) not in NO_ISSUE and not (labels.get(r["거래ID"]) or {}).get("reason") \
                and r["거래ID"] in {v["거래ID"] for v in rows}:
            out.append(_c(BIG, f"{r['날짜']} {r['내용']}", [r["거래ID"]], -r["금액"], None, f"이유 없는 {-r['금액']:,}"))
    for i in fixed_items(view.rows):
        ch = i["price_change"]
        if i["kind"] == "spend" and ch and ch["to"] > ch["from"] and i["tx"][-1] in recent and i["use"] not in NO_ISSUE \
                and is_active(i, end):
            out.append(_c(PRICE, i["label"], i["tx"][-2:], ch["to"], ch["from"],
                          f"{ch['to']:,} − {ch['from']:,} = {ch['to'] - ch['from']:,}"))
    return out


def candidates(view: View, pats: list[dict]) -> list[dict]:
    """처음(쟁점 기록이 없는 온보딩)에는 사실표에서, 그 뒤에는 운영 기록에서 찾는다."""
    found = onboarding(view) if view.goal is None else live(view, pats)
    have = {(i["type"], i["target"]) for i in view.issues}
    fresh, seen = [], set()
    for c in found:
        key = (c["type"], c["target"])
        if key not in have and key not in seen:
            seen.add(key)
            fresh.append(c)
    fresh.sort(key=lambda c: (TYPES.index(c["type"]), -(c["value"] or 0), c["target"]))
    return [{"candidate_id": f"K{n + 1}", **c} for n, c in enumerate(fresh)]


def monthly_missed(view: View, pats: list[dict], existing: list[dict] = ()) -> list[dict]:     # type: ignore[assignment]
    """월간 재검토용: 주간 후보에서 비껴간 미추적 누적 습관(최근 4주 4건 이상)을 다시 올린다."""
    alive = [i for i in view.issues if (view.status_of(i["issue_id"]) or {}).get("status") != "종료"]
    tracked = {i["target"] for i in alive if i["type"] in (HABIT, SPIKE)}
    have = {(i["type"], i["target"]) for i in view.issues} | {(c["type"], c["target"]) for c in existing}
    end, start = today_of(view), connected_on(view)
    rows = between(variable_rows(view), max(start, end - (4 * WEEK - 1) * DAY), end)
    out = []
    for p in pats:
        if p["use"] in NO_ISSUE or p["use"] in tracked or (HABIT, p["use"]) in have or p["four_weeks"]["count"] < HABIT_MIN:
            continue
        tx = [r["거래ID"] for r in rows if use_of(r) == p["use"] and is_purchase(r)][-5:]
        if not tx:
            continue
        base_amt = p["base"]["amount"] or None
        calc = f"월간 재스캔: 최근 4주 {p['four_weeks']['count']}번 {p['four_weeks']['amount']:,}" + (
            f", 평소 주 {base_amt:,}" if base_amt else "")
        out.append(_c(HABIT, p["use"], tx, round(p["four_weeks"]["amount"] / 4), base_amt, calc,
                      reasons=[{k: x[k] for k in ("reason", "count", "amount")} for x in p["reasons"]], no_reason=p["no_reason"]))
    out.sort(key=lambda c: (-(c["value"] or 0), c["target"]))
    return out


