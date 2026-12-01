"""수락한 제안을 지켰나 (코드 판단자, docs/12 §3.1). 제안을 만든 쪽이 스스로 채점하지 않게 한다.

    지킴 / 일부 지킴 / 안 지킴 / 아직 모름

- 해지: 다음 예정일이 지나도록 결제가 없으면 지킴, 결제됐으면 안 지킴.
- 줄이기·끊기: 수락 전 주당 횟수와 수락 뒤(2주 이상, 최근 4주까지) 주당 횟수를 비교한다. 줄이기로 한 만큼의 70% 이상이면 지킴,
  30% 미만이면 안 지킴. 최근 4주로 보는 것은 지키다가 되돌아간 것도 보려는 것이다. "용도 · 이유"는 이유를 단 코멘트만 센다.
  이때 그 용도의 횟수도 줄지 않았으면 아직 모름이다: 이유 이름이 바뀌었거나 코멘트를 안 달아서 안 보이는 것일 수 있다.
- 상한 정하기: 그달에 상한을 넘으면 안 지킴, 그달이 끝났는데 안 넘었으면 지킴.
- 경비 청구: 같은 용도의 환급이 들어오면 지킴, 45일이 지나도 없으면 안 지킴.
- 나머지(바꾸기·저축 늘리기·목표 조정)는 거래로 확인하지 않는다 (아직 모름).
문턱값은 초기값이다.
"""
from __future__ import annotations

import datetime as dt

from ..types import Proposal, View
from .candidates import SEP
from .effects import RECENT, matcher, usual
from .facts import is_active
from .flows import DAY, between, flow, is_purchase, month_end, spend_of, use_of
from .patterns import WEEK, connected_on, today_of, variable_rows

KEPT, PARTLY, BROKEN, UNKNOWN = "지킴", "일부 지킴", "안 지킴", "아직 모름"
STATES = (KEPT, PARTLY, BROKEN, UNKNOWN)
FULL, NONE = 0.7, 0.3
MIN_DAYS = 14
CLAIM_DAYS = 45


def _result(state: str, calc: str) -> dict:
    return {"state": state, "calc": calc}


def _cancel(p: Proposal, view: View, since: dt.date) -> dict:
    today = today_of(view)
    rows = [r for r in view.rows if r["내용"] == p["target"] and is_purchase(r)]
    after = [r for r in rows if r["날짜"] > since.isoformat()]
    if after:
        return _result(BROKEN, f"{after[0]['날짜']} 다시 결제 {-after[0]['금액']:,}")
    if not rows:
        return _result(UNKNOWN, "결제 내역 없음")
    last = max(rows, key=lambda r: r["날짜"])
    if is_active({"last_date": last["날짜"], "day": int(last["날짜"][8:])}, today):
        return _result(UNKNOWN, f"마지막 결제 {last['날짜']}, 다음 예정일 전")
    return _result(KEPT, f"마지막 결제 {last['날짜']} 뒤 예정일이 지나도 결제 없음")


def _less(p: Proposal, view: View, since: dt.date) -> dict:
    today = today_of(view)
    if (today - since).days < MIN_DAYS:
        return _result(UNKNOWN, f"수락한 지 {(today - since).days}일")
    match = matcher(p["target"], view)
    start = max(since + DAY, today - (RECENT - 1) * DAY)
    rows = [r for r in between(variable_rows(view), start, today) if match(r) and is_purchase(r)]
    before = usual(p["target"], view, since)["count"]        # 용도는 3개월 기준선, 이유는 수락 앞 4주
    after = len(rows) * WEEK / ((today - start).days + 1)
    want = before if p["action"] == "끊기" else min(before, float(p["strength"].get("per_week") or 1))
    if want <= 0:
        return _result(UNKNOWN, "수락 전 횟수를 알 수 없음")
    got = (before - after) / want
    calc = f"주 {before:.1f}번 → {after:.1f}번 (줄이기로 한 것 주 {want:.1f}번)"
    if SEP in p["target"] and got >= NONE:
        use = p["target"].partition(SEP)[0]
        first = max(connected_on(view), since - (RECENT - 1) * DAY)             # 이유의 수락 전 횟수를 센 기간과 같게
        all_before, all_after = _per_week(view, use, first, since), _per_week(view, use, start, today)
        if (all_before - all_after) / want < NONE:
            return _result(UNKNOWN, f"{calc}, 그런데 {use} 전체는 주 {all_before:.1f}번 → {all_after:.1f}번")
    return _result(KEPT if got >= FULL else BROKEN if got < NONE else PARTLY, calc)


def _per_week(view: View, use: str, start: dt.date, end: dt.date) -> float:
    """그 용도의 주당 횟수."""
    rows = [r for r in between(variable_rows(view), start, end) if use_of(r) == use and is_purchase(r)]
    return len(rows) * WEEK / ((end - start).days + 1)


def _cap(p: Proposal, view: View, since: dt.date) -> dict:
    today, limit = today_of(view), p["strength"].get("amount")
    if not isinstance(limit, (int, float)) or limit <= 0:
        return _result(UNKNOWN, "상한 금액이 없음")
    match = matcher(p["target"], view)
    m = since.replace(day=1)
    worst = None
    while m <= today:
        spent = sum(spend_of(r) for r in between(view.rows, m, month_end(m)) if match(r) and flow(r)[0] == "spend")
        late = [r for r in between(view.rows, max(m, since + DAY), month_end(m)) if match(r) and is_purchase(r)]
        if spent > limit and late:
            return _result(BROKEN, f"{m:%Y-%m} {spent:,} > 상한 {int(limit):,}")
        if month_end(m) <= today:
            worst = _result(KEPT, f"{m:%Y-%m} {spent:,} ≤ 상한 {int(limit):,}")
        m = month_end(m) + DAY
    return worst or _result(UNKNOWN, "이번 달이 아직 안 끝남")


def _claim(p: Proposal, view: View, since: dt.date) -> dict:
    use = p["target"].partition(SEP)[0]
    back = [r for r in view.rows if use_of(r) == use and r["타입"] == "지출" and r["금액"] > 0 and r["날짜"] > since.isoformat()]
    if back:
        return _result(KEPT, f"{back[0]['날짜']} 환급 {back[0]['금액']:,}")
    days = (today_of(view) - since).days
    return _result(BROKEN if days >= CLAIM_DAYS else UNKNOWN, f"수락한 지 {days}일, 환급 없음")


def follow_ups(view: View) -> list[dict]:
    """수락한 제안마다 [{proposal_id, issue_id, target, action, accepted_on, state, calc}]."""
    last = {r["proposal_id"]: r for r in view.reactions}                    # 다시 반응하면 마지막 것
    out = []
    for p in view.proposals:
        r = last.get(p["proposal_id"])
        if r is None or r["decision"] != "수락":
            continue
        since = dt.date.fromisoformat(r["reacted_at"][:10])
        fn = {"해지": _cancel, "줄이기": _less, "끊기": _less, "상한 정하기": _cap, "경비 청구": _claim}.get(p["action"])
        got = fn(p, view, since) if fn else _result(UNKNOWN, "거래로 확인하지 않는 제안")
        out.append({"proposal_id": p["proposal_id"], "issue_id": p["issue_id"], "target": p["target"], "action": p["action"],
                    "accepted_on": since.isoformat(), **got})
    return out
