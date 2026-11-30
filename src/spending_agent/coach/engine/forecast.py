"""목표와 이번 달 예상 (docs/11 §7). 룰베이스이고 LLM 은 숫자를 만들지 않는다.

    이번 달 예상 남는 돈 = 지금까지 (수입 − 지출) + 남은 고정 수입 − 남은 고정 지출 − 남은 날의 요일별 기준선 지출

범위는 지난 13주 변동지출의 주별 흔들림으로 잡는다. 1주차(7일까지)는 달성 여부를 판정하지 않는다.
"""
from __future__ import annotations

import datetime as dt
import math
import statistics

from ..types import Goal, Tx, View
from .facts import LATE_DAYS, fixed_items, fixed_tx
from .flows import DAY, add_month, between, day_of, flow, month_end, month_flow, month_start, spend_of
from .patterns import today_of

BASE_DAYS = 91               # 기준선: 이번 달 앞 13주
FIRST_WEEK = 7
BAND = 2.2                   # 범위 폭 (주별 표준편차의 배수). P1~P5 와 N1~N3 에서 실제 값의 80% 안팎이 든다 (초기값, coach.sim.measure)


def monthly_target(amount: int, saved: int, deadline: str, today: str) -> int:
    """필요 월 저축액. 이번 달과 마감 달을 모두 센다. 원 단위 올림."""
    a, b = dt.date.fromisoformat(today), dt.date.fromisoformat(deadline)
    months = max(1, (b.year - a.year) * 12 + b.month - a.month + 1)
    return math.ceil((amount - saved) / months)


def remaining_fixed(rows: list[Tx], today: dt.date) -> list[dict]:
    """이번 달에 아직 안 나온 고정 항목 (수입·지출·이체). 예정일에서 LATE_DAYS 지나면 끊긴 것으로 본다. 저축은 뺀다."""
    out = []
    for i in fixed_items(rows):
        if i["kind"] == "saving":
            continue
        last = dt.date.fromisoformat(i["last_date"])
        due = add_month(last, i["day"])
        if last < month_start(today) and month_start(due) == month_start(today) and today <= due + LATE_DAYS * DAY:
            out.append({"label": i["label"], "kind": i["kind"], "amount": i["amount"], "due": due.isoformat()})
    return sorted(out, key=lambda x: (x["due"], x["label"]))


def forecast(view: View) -> dict | None:
    today = today_of(view)
    start, end = month_start(today), month_end(today)
    rows = list(view.rows)
    if not rows or min(r["날짜"] for r in rows) > (start - 28 * DAY).isoformat():
        return None                                          # 기준선을 만들 내역이 모자란다
    now = month_flow(rows, start.isoformat()[:7])
    left = remaining_fixed(rows, today)
    fin = sum(x["amount"] for x in left if x["kind"] == "income")
    fout = sum(x["amount"] for x in left if x["kind"] == "spend")
    fixed = fixed_tx(fixed_items(rows))
    base_from = max(start - BASE_DAYS * DAY, dt.date.fromisoformat(min(r["날짜"] for r in rows)))
    past = [r for r in between(rows, base_from, start - DAY) if flow(r)[0] == "spend" and r["거래ID"] not in fixed]
    n_days = (start - base_from).days
    by_wd, cnt = [0] * 7, [0] * 7
    for k in range(n_days):
        cnt[(base_from + k * DAY).weekday()] += 1
    for r in past:
        by_wd[day_of(r).weekday()] += spend_of(r)
    days_left = (end - today).days
    rest = sum(by_wd[(today + k * DAY).weekday()] / max(1, cnt[(today + k * DAY).weekday()]) for k in range(1, days_left + 1))
    rest = round(rest)
    expected = now["leftover"] + fin - fout - rest
    weeks = [sum(spend_of(r) for r in between(past, base_from + 7 * k * DAY, base_from + (7 * k + 6) * DAY))
             for k in range(n_days // 7)]
    sd = statistics.pstdev(weeks) if len(weeks) >= 2 else 0
    band = round(BAND * sd * math.sqrt(days_left / 7))
    low, high = expected - band, expected + band
    target = view.goal["monthly_target"] if view.goal else None
    judge = None
    if target is not None and today.day > FIRST_WEEK:
        judge = "닿을 것 같음" if low >= target else "모자랄 것 같음" if high < target else "아직 모름"
    return {"month": start.isoformat()[:7], "through": today.isoformat(), "so_far": now["leftover"], "fixed_left": left,
            "baseline_left": rest, "expected": expected, "low": low, "high": high, "target": target, "judge": judge,
            "days_left": days_left, "gap": None if target is None else max(0, target - expected),
            "calc": f"지금까지 {now['leftover']:,} + 남은 고정 수입 {fin:,} − 남은 고정 지출 {fout:,} − 남은 {days_left}일 기준선 {rest:,}"
                    f" = {expected:,} (범위 {low:,} ~ {high:,})"}


def achievement(view: View) -> dict | None:
    """월말: 이번 달 남는 돈 ÷ 월 목표, 목표를 정한 달부터의 누적."""
    g: Goal | None = view.goal
    if g is None or not g["monthly_target"]:
        return None
    today = today_of(view)
    first = month_start(dt.date.fromisoformat(g["created_at"][:10]))
    months, d = [], first
    while d <= today:
        months.append(month_flow(view.rows, d.isoformat()[:7]))
        d = month_end(d) + DAY
    now, target = months[-1], g["monthly_target"]
    saved = sum(m["leftover"] for m in months)
    return {"month": now["month"], "leftover": now["leftover"], "target": target,
            "ratio": round(now["leftover"] / target, 2), "months": len(months), "saved_since": saved,
            "needed_since": target * len(months), "total": g["current_saved"] + saved, "goal": g["amount"],
            "calc": f"이번 달 {now['leftover']:,} ÷ 월 목표 {target:,}, 누적 {saved:,} / 필요 {target * len(months):,}"}
