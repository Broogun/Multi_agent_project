"""제안의 효과와 목표 계산 (LLM 이 어림하지 않게). 제안에는 service 가 이 값을 붙이고, 판단 구간은 도구로 미리 볼 수 있다.

효과는 '지키면 한 달에 얼마 덜 쓰나'이고 30일 기준이다. 거래가 안 바뀌는 제안(저축 늘리기·목표 조정)은 효과가 없다.
"""
from __future__ import annotations

import datetime as dt
from collections.abc import Callable

from ..types import Tx, View
from .candidates import SEP
from .facts import MONTH_DAYS, fixed_items, is_active
from .flows import DAY, between, is_purchase, use_of
from .forecast import monthly_target
from .patterns import WEEK, baseline, connected_on, label_by_tx, stat, today_of, variable_rows

RECENT = 4 * WEEK


def matcher(target: str, view: View) -> Callable[[Tx], bool]:
    """제안 대상이 가리키는 거래. "용도 · 이유" / 용도 / 가맹점."""
    use, sep, reason = target.partition(SEP)
    if sep:
        labels = label_by_tx(view)
        return lambda r: use_of(r) == use and (labels.get(r["거래ID"]) or {}).get("reason") == reason
    if any(use_of(r) == target for r in view.rows):
        return lambda r: use_of(r) == target
    return lambda r: r["내용"] == target


def usual(target: str, view: View, on: dt.date | None = None) -> dict:
    """평소 주 {count, amount}. 이유는 코멘트가 생긴 뒤만 알 수 있어 on(없으면 오늘)까지 4주(운영이 짧으면 그만큼)로 본다."""
    match = matcher(target, view)
    if SEP not in target:
        return baseline(view, match)
    today = on or today_of(view)
    start = max(connected_on(view), today - (RECENT - 1) * DAY)
    days = (today - start).days + 1
    if days < WEEK - 1:                                     # 운영 첫 주는 하루 모자랄 수 있다
        return {"count": 0.0, "amount": 0.0}
    s = stat(r for r in between(variable_rows(view), start, today) if match(r))
    return {"count": s["count"] * WEEK / days, "amount": s["amount"] * WEEK / days}


def _none(calc: str) -> dict:
    return {"monthly": None, "calc": calc}


def usual_monthly(view: View, target: str) -> int | None:
    """같은 대상의 평소 지출을 30일로 환산한다. 자료가 없으면 상한을 추측하지 않는다."""
    amount = usual(target, view)["amount"]
    return round(amount * MONTH_DAYS / WEEK) if amount > 0 else None


def effect(view: View, proposal: dict) -> dict:
    """{monthly: 한 달에 덜 쓰는 돈 | None, calc}."""
    target, action, s = str(proposal.get("target") or ""), proposal.get("action"), proposal.get("strength") or {}
    if action == "해지":
        item = next((i for i in fixed_items(view.rows) if i["label"] == target and i["kind"] == "spend"
                     and is_active(i, today_of(view))), None)
        if item:
            return {"monthly": item["amount"], "calc": f"{target} 월 {item['amount']:,}"}
        last = next((r for r in reversed(view.rows) if r["내용"] == target and is_purchase(r)), None)
        return _none("결제 내역 없음" if last is None else f"마지막 결제 {-last['금액']:,}, 다음 결제는 아직 모름")
    if action in ("줄이기", "끊기"):
        u = usual(target, view)
        if u["count"] <= 0:
            return _none("평소 횟수를 알 수 없음")
        one, cut = u["amount"] / u["count"], u["count"]
        if action == "줄이기":
            cut = min(cut, float(s.get("per_week") or 0))
        monthly = round(one * cut * MONTH_DAYS / WEEK)
        return {"monthly": monthly, "calc": f"한 번 {round(one):,} × 주 {cut:.1f}번 × {MONTH_DAYS} ÷ {WEEK}일 = 월 {monthly:,}"}
    if action == "상한 정하기":
        now, limit = usual_monthly(view, target), s.get("amount")
        if now is None or not isinstance(limit, (int, float)):
            return _none("평소 금액을 알 수 없음")
        left = max(0, now - int(limit))
        return {"monthly": left, "calc": f"평소 월 {now:,}, 상한 {int(limit):,}, 줄어드는 돈 {left:,}"}
    if action == "경비 청구":
        now = round(usual(target, view)["amount"] * MONTH_DAYS / WEEK)
        return {"monthly": now, "calc": f"평소 월 {now:,}"} if now > 0 else _none("평소 금액을 알 수 없음")
    if action == "목표 조정" and view.goal:
        plan = goal_plan(view, s.get("amount") or view.goal["amount"], str(s.get("deadline") or view.goal["deadline"]))
        return _none(plan["calc"])
    return _none("거래가 바뀌지 않는 제안")


def saved_now(view: View) -> int:
    """모아 둔 돈: 목표를 정했으면 그때 값, 아니면 적금 잔액 합."""
    if view.goal:
        return view.goal["current_saved"]
    return sum(a["balance"] or 0 for a in view.accounts if a["kind"] == "적금")


def goal_plan(view: View, amount: int, deadline: str) -> dict:
    """목표 금액·시점이면 달마다 얼마가 필요하고, 3개월 남는 돈과 얼마나 차이 나나. 날짜가 틀리면 ValueError."""
    saved, deadline = saved_now(view), dt.date.fromisoformat(str(deadline)[:10]).isoformat()
    need = max(0, monthly_target(int(amount), saved, deadline, view.today))
    left = ((view.facts or {}).get("cashflow") or {}).get("monthly_leftover")
    gap = None if left is None else max(0, need - left)
    calc = f"({int(amount):,} − {saved:,}) ÷ 남은 달 = 월 {need:,}" + ("" if left is None else f", 남는 돈 {left:,}, 부족분 {gap:,}")
    return {"amount": int(amount), "deadline": deadline, "current_saved": saved, "monthly_target": need, "leftover": left, "gap": gap,
            "calc": calc}
