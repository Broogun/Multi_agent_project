"""사실표: 3개월 내역에서 코드로 알 수 있는 것 (docs/11 §5). 추세와 이유는 여기서 말하지 않는다.

    fixed       고정 (매달 같은 곳, 비슷한 날·금액). 수입·이체도 따로 찾는다
    habits      습관 (주 1회 이상)
    occasional  가끔 (주 1회 미만, 2번 이상)
    one_off     한 번뿐이거나 유난히 큰 지출

숫자 문턱은 초기값이다. 측정은 coach.sim.measure 로 다시 할 수 있다.
"""
from __future__ import annotations

import datetime as dt
import statistics
from collections import defaultdict
from collections.abc import Iterable

from ..types import Tx, View
from .flows import DAY, add_month, day_of, flow, is_purchase, month_flow, spend_of, use_of

DAY_SPREAD = 4               # 고정: 결제일이 이 안에 모인다 (일)
AMOUNT_RATIO = 1.5           # 고정: 가장 큰 금액이 가장 작은 금액의 이 배 이내 (가격 인상은 허용)
LATE_DAYS = 5                # 고정: 예정일에서 이만큼 지나도 없으면 끊긴 것으로 본다
OUTLIER_TIMES, OUTLIER_MIN = 5, 100_000      # 같은 용도의 보통 금액의 5배이고 10만 원 이상이면 한 번뿐인 큰 지출
FOCUS_SHARE, FOCUS_MIN = 0.6, 8              # 금~일에 60% 이상(고르면 43%)이고 8건 이상이면 요일 집중
SPLIT_SHARE, SPLIT_MIN = 0.25, 3             # 시간대가 둘 이상이고 각각 25%·3건 이상이면 나눠서 보여 준다
MONTH_DAYS = 30                              # '월 얼마'는 30일 기준


# ---------------------------------------------------------------- 고정
def _spread(days: list[int]) -> int:
    """결제일이 흩어진 정도. 월말·월초(30일, 1일)는 이어진 것으로 본다."""
    plain = max(days) - min(days)
    moved = [d + 31 if d <= 15 else d for d in days]
    return min(plain, max(moved) - min(moved))


def fixed_items(rows: Iterable[Tx]) -> list[dict]:
    """매달 한 번씩 비슷한 날에 나가거나 들어오는 것. 두 달 이상 봐야 한다.
    지출·이체는 금액도 비슷해야 하고, 수입은 금액이 달라도 된다 (알바비)."""
    groups: dict[tuple[str, str], list[Tx]] = defaultdict(list)
    for r in rows:
        kind = flow(r)[0]
        if kind in ("income", "saving") or (kind == "spend" and r["금액"] < 0):
            groups[("income" if kind == "income" else kind, r["내용"])].append(r)
    out = []
    for (kind, name), xs in groups.items():
        xs = sorted(xs, key=lambda r: (r["날짜"], r["시간"]))
        months = [r["날짜"][:7] for r in xs]
        amounts = [abs(r["금액"]) for r in xs]
        if len(xs) < 2 or len(set(months)) != len(xs) or _spread([day_of(r).day for r in xs]) > DAY_SPREAD:
            continue
        if kind != "income" and max(amounts) > min(amounts) * AMOUNT_RATIO:
            continue
        last, prev = xs[-1], xs[-2]
        day = round(statistics.median(day_of(r).day for r in xs))
        out.append({"key": f"{kind}|{name}", "kind": kind, "label": name, "use": use_of(last), "amount": amounts[-1],
                    "day": day, "first_date": xs[0]["날짜"], "last_date": last["날짜"], "months": months,
                    "price_change": ({"from": amounts[-2], "to": amounts[-1], "date": last["날짜"]}
                                     if abs(prev["금액"]) != amounts[-1] and kind != "income" else None),
                    "tx": [r["거래ID"] for r in xs]})
    return sorted(out, key=lambda x: (-x["amount"], x["key"]))


def next_due(item: dict) -> dt.date:
    """다음 예정일 = 마지막으로 나간 달의 다음 달 같은 날."""
    return add_month(dt.date.fromisoformat(item["last_date"]), item["day"])


def is_active(item: dict, today: dt.date) -> bool:
    return today <= next_due(item) + LATE_DAYS * DAY


def fixed_tx(items: Iterable[dict]) -> set[str]:
    return {t for i in items for t in i["tx"]}


# ---------------------------------------------------------------- 용도별
def _bucket(time: str) -> str:
    h = int(time[:2])
    return "아침" if 5 <= h < 11 else "낮" if 11 <= h < 17 else "저녁" if 17 <= h < 22 else "밤"


def _splits(xs: list[Tx]) -> list[dict]:
    by: dict[str, list[Tx]] = defaultdict(list)
    for r in xs:
        by[_bucket(r["시간"])].append(r)
    parts = [{"label": k, "count": len(v), "amount": sum(-r["금액"] for r in v)} for k, v in by.items()
             if len(v) >= SPLIT_MIN and len(v) >= SPLIT_SHARE * len(xs)]
    return sorted(parts, key=lambda p: -p["amount"]) if len(parts) >= 2 else []


def _focus(xs: list[Tx]) -> dict | None:
    total = sum(-r["금액"] for r in xs)
    weekend = sum(-r["금액"] for r in xs if day_of(r).weekday() >= 4)
    if len(xs) < FOCUS_MIN or not total or weekend < FOCUS_SHARE * total:
        return None
    return {"label": "금~일", "share": round(weekend / total, 2), "calc": f"금~일 {weekend:,} ÷ {total:,}"}


def uses(rows: Iterable[Tx], fixed: set[str], days: int) -> tuple[list[dict], list[dict], list[dict]]:
    """고정을 뺀 지출을 용도별로 (습관, 가끔, 한 번뿐인 큰 지출) 로 나눈다."""
    by: dict[str, list[Tx]] = defaultdict(list)
    for r in rows:
        if flow(r)[0] == "spend" and r["거래ID"] not in fixed:
            by[use_of(r)].append(r)
    habits, occasional, one_off = [], [], []
    for use, xs in by.items():
        buys = [r for r in xs if is_purchase(r)]
        if len(buys) >= 4:
            mid = statistics.median(-r["금액"] for r in buys)
            big = [r for r in buys if -r["금액"] >= max(OUTLIER_MIN, OUTLIER_TIMES * mid)]
        else:
            big = buys if len(buys) == 1 else []
        big_ids = {r["거래ID"] for r in big}
        buys = [r for r in buys if r["거래ID"] not in big_ids]
        one_off += [{"tx": r["거래ID"], "date": r["날짜"], "use": use, "label": r["내용"], "amount": -r["금액"]} for r in big]
        if not buys:
            continue
        net = sum(spend_of(r) for r in xs if r["거래ID"] not in big_ids)
        item = {"use": use, "count": len(buys), "amount": net, "monthly": round(net * MONTH_DAYS / days),
                "weekly": round(net * 7 / days), "per_week": round(len(buys) * 7 / days, 2),
                "splits": _splits(buys), "focus": _focus(buys), "tx": [r["거래ID"] for r in buys],
                "calc": f"{use}: {net:,} × {MONTH_DAYS} ÷ {days}일 = 월 {round(net * MONTH_DAYS / days):,}"}
        (habits if item["per_week"] >= 1 else occasional).append(item)
    key = lambda x: (-x["amount"], x.get("use", ""))
    return sorted(habits, key=key), sorted(occasional, key=key), sorted(one_off, key=key)


# ---------------------------------------------------------------- 사실표
def build(view: View) -> dict:
    today = dt.date.fromisoformat(view.today)
    rows = [r for r in view.rows if r["날짜"] < view.today]          # 연결하는 날 전까지
    if not rows:
        return {"period": None, "cashflow": {"months": [], "monthly_leftover": None, "calc": ""}, "fixed": [], "habits": [],
                "occasional": [], "one_off": []}
    start, end = dt.date.fromisoformat(min(r["날짜"] for r in rows)), today - DAY
    days = (end - start).days + 1
    items = fixed_items(rows)
    for i in items:
        i["active"] = is_active(i, today)
    habits, occasional, one_off = uses(rows, fixed_tx(items), days)
    months = sorted({r["날짜"][:7] for r in rows})
    flows = [month_flow(rows, m) for m in months]
    avg = round(sum(f["leftover"] for f in flows) / len(flows))
    return {"period": {"from": start.isoformat(), "to": end.isoformat(), "days": days},
            "cashflow": {"months": flows, "monthly_leftover": avg,
                         "calc": f"{len(flows)}개월 남는 돈 평균 = {avg:,}"},
            "fixed": items, "habits": habits, "occasional": occasional, "one_off": one_off}
