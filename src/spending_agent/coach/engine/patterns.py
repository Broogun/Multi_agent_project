"""소비 패턴: 용도별 이번 주·최근 4주와 기준선, 코멘트에서 나온 이유별 집계 (docs/11 §1).

- 과거(3개월 내역)와는 금액·횟수만 비교한다. 이유는 코멘트가 생긴 뒤의 것만 센다 (docs/11 §6).
- 한 주 = 피드백 날까지 7일. 기준선 = 사실표의 3개월 주 평균.
"""
from __future__ import annotations

import datetime as dt
from collections import defaultdict
from collections.abc import Callable, Iterable

from ..types import ReasonLabel, Tx, View
from .facts import fixed_items, fixed_tx
from .flows import DAY, between, flow, is_purchase, spend_of, use_of

WEEK = 7


def today_of(view: View) -> dt.date:
    return dt.date.fromisoformat(view.today)


def week_end(today: dt.date) -> dt.date:
    """판정에 쓰는 마지막 주의 끝 (가장 가까운 지난 일요일). 주중 말일에 겹치는 7일로 한 번 더 판정하지 않으려고 맞춘다."""
    return today - ((today.weekday() + 1) % 7) * DAY


def connected_on(view: View) -> dt.date:
    """연결한 날 (운영 첫날). 사실표 기간 다음 날."""
    period = (view.facts or {}).get("period")
    return dt.date.fromisoformat(period["to"]) + DAY if period else today_of(view)


def label_by_tx(view: View) -> dict[str, ReasonLabel]:
    """거래마다 마지막 코멘트의 이유."""
    last = {c["tx_id"]: c["comment_id"] for c in view.comments}
    return {tx: view.labels[cid] for tx, cid in last.items() if cid in view.labels}


def variable_rows(view: View) -> list[Tx]:
    """고정을 뺀 지출. 고정은 지금까지의 모든 내역으로 찾는다."""
    fixed = fixed_tx(fixed_items(view.rows))
    return [r for r in view.rows if flow(r)[0] == "spend" and r["거래ID"] not in fixed]


def stat(rows: Iterable[Tx]) -> dict:
    rows = list(rows)
    return {"count": sum(is_purchase(r) for r in rows), "amount": sum(spend_of(r) for r in rows)}


def week_stats(rows: list[Tx], end: dt.date, n: int) -> list[dict]:
    """end 로 끝나는 주부터 거꾸로 n 주 (앞이 최근)."""
    return [stat(between(rows, end - (WEEK * (i + 1) - 1) * DAY, end - WEEK * i * DAY)) for i in range(n)]


def baseline(view: View, match: Callable[[Tx], bool]) -> dict:
    """연결 전 3개월의 주 평균 (한 번뿐인 큰 지출 제외)."""
    facts = view.facts or {}
    if not facts.get("period"):
        return {"count": 0.0, "amount": 0.0}
    skip = {x["tx"] for x in facts["one_off"]} | {t for i in facts["fixed"] for t in i["tx"]}
    days = facts["period"]["days"]
    s = stat(r for r in view.rows if r["날짜"] <= facts["period"]["to"] and r["거래ID"] not in skip and match(r)
             and flow(r)[0] == "spend")
    return {"count": s["count"] * WEEK / days, "amount": s["amount"] * WEEK / days}


def patterns(view: View) -> list[dict]:
    """용도별 [{use, week, four_weeks, base, reasons, no_comment}]. 운영을 시작한 뒤 쓴 용도만."""
    end, start = today_of(view), connected_on(view)
    if end < start:
        return []
    labels, since = label_by_tx(view), max(start, end - (4 * WEEK - 1) * DAY)
    by: dict[str, list[Tx]] = defaultdict(list)
    for r in between(variable_rows(view), since, end):
        by[use_of(r)].append(r)
    out = []
    for use, rows in sorted(by.items()):
        reasons: dict[str, list[Tx]] = defaultdict(list)
        silent = []
        for r in (r for r in rows if is_purchase(r)):
            label = labels.get(r["거래ID"])
            (reasons[label["reason"]] if label and label["reason"] else silent).append(r)
        week = between(rows, end - (WEEK - 1) * DAY, end)
        base = baseline(view, lambda r, u=use: use_of(r) == u)
        out.append({
            "use": use, "week": stat(week), "four_weeks": stat(rows),
            "base": {"count": round(base["count"], 2), "amount": round(base["amount"])},
            "reasons": sorted(({"reason": k, **stat(v), "tx": [r["거래ID"] for r in v]} for k, v in reasons.items()),
                              key=lambda x: (-x["count"], x["reason"])),
            "no_reason": len(silent)})
    return sorted(out, key=lambda x: (-x["four_weeks"]["amount"], x["use"]))
