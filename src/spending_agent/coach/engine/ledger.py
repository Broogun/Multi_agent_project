"""쟁점 장부의 상태 (docs/11 §6). 열린 쟁점마다 '유지'나 '해결'을 낸다. 추가와 종료는 판단 구간이 정한다.

- 해결: 최근 4주 합이 평소의 65% 이하이고 최근 2주가 각각 75% 이하. 좋아짐·나빠짐(방향)은 최근 2주로 먼저 알린다.
  처음 안이던 '2주 연속 25% 감소'는 한 번 볼 때 10%지만 8주 동안 매주 보면 변화가 없어도 42%가 한 번은 걸렸다.
  지금 규칙은 15%이고, 실제로 절반으로 준 습관은 88%를 찾는다 (coach.sim.measure).
- 주 1회가 안 되는 용도는 흔들림이 커서 월간에만, 최근 8주 합이 절반 이하일 때만 해결로 본다.
- 정기결제는 예정일이 지나도 결제가 없으면 해결이다. 중복은 하나만 남으면 해결이다.
- 같은 이유의 반복은 3주 동안 그 이유가 없으면 해결이다. 코멘트가 하나도 없으면 판단하지 않는다.
- 해결된 쟁점이 2주 연속 평소 이상이면 같은 ID 로 '유지'로 돌아온다.
- 주는 일요일에 끝난다. 주중 말일(월간)에는 새로 판정하지 않고 지난 일요일까지의 값을 쓴다.
문턱값은 초기값이다.
"""
from __future__ import annotations

import datetime as dt
from collections.abc import Callable

from .. import schedule
from ..types import Issue, LedgerEntry, Tx, View
from .candidates import BIG, DUPLICATE, NEW, PRICE, REPEAT, SEP
from .facts import fixed_items, is_active
from .flows import DAY, between, flow, is_purchase, use_of
from .patterns import WEEK, baseline, label_by_tx, stat, today_of, variable_rows, week_end, week_stats
from .questions import covers

DOWN, UP = 0.75, 1.25        # 방향: 최근 2주 평균이 평소의 75% 이하면 좋아짐, 125% 이상이면 나빠짐
SOLVED_WEEKS, SOLVED_SUM = 4, 0.65           # 해결: 4주 합 65% 이하 + 최근 2주 각각 75% 이하
SPARSE_WEEKS, SPARSE_SUM = 8, 0.5            # 주 1회가 안 되는 용도: 8주 합 절반 이하
REPEAT_WEEKS = 3             # 같은 이유가 3주 없으면 해결
BACK = 1.0                   # 해결 뒤 2주 연속 평소 이상이면 되살린다


def solved(weeks: list[int], base: float) -> bool:
    """주 금액(앞이 최근)과 평소 주 금액으로 해결인지 본다."""
    return (base > 0 and len(weeks) >= SOLVED_WEEKS and sum(weeks[:SOLVED_WEEKS]) <= SOLVED_SUM * SOLVED_WEEKS * base
            and all(w <= DOWN * base for w in weeks[:2]))


def _entry(issue: Issue, view: View, status: str, direction: str | None, value: int | None, base: int | None) -> LedgerEntry:
    return LedgerEntry(issue_id=issue["issue_id"], feedback_at=view.cutoff, status=status, direction=direction, value=value,
                       base=base, close_reason=None)


def _keep(issue: Issue, view: View, value: int | None = None, base: int | None = None, direction: str = "그대로") -> LedgerEntry:
    return _entry(issue, view, "유지", direction, value, base)


def _first(issue: Issue, view: View, key: str) -> int | None:
    """장부에 처음 적힌 값 (쟁점을 추가할 때 계산 코드가 붙인 것)."""
    return next((e[key] for e in view.ledger if e["issue_id"] == issue["issue_id"]), None)    # type: ignore[literal-required]


def _days_open(issue: Issue, today: dt.date) -> int:
    return (today - dt.date.fromisoformat(issue["found_at"][:10])).days


def _spending(issue: Issue, view: View, rows: list[Tx], match: Callable[[Tx], bool]) -> LedgerEntry:
    """용도·가맹점 쟁점: 주 금액을 3개월 기준선과 비교한다."""
    today = today_of(view)
    end, open_days = week_end(today), _days_open(issue, week_end(today))
    mine, base = [r for r in rows if match(r)], baseline(view, match)
    b = round(base["amount"])
    weeks = [w["amount"] for w in week_stats(mine, end, SPARSE_WEEKS)]
    if b <= 0:
        return _keep(issue, view, weeks[0], None)
    if base["count"] < 1:                                    # 드문 지출: 한 달에 한 번, 8주를 합쳐서
        enough = schedule.kind_on(today) == "monthly" and open_days >= SPARSE_WEEKS * WEEK - 1
        four = sum(weeks[:4])
        if enough and sum(weeks) <= SPARSE_SUM * SPARSE_WEEKS * b:
            return _entry(issue, view, "해결", None, four, 4 * b)
        return _keep(issue, view, four, 4 * b)
    if open_days >= SOLVED_WEEKS * WEEK - 1 and solved(weeks, b):
        return _entry(issue, view, "해결", None, weeks[0], b)
    if open_days < 2 * WEEK - 1:                             # 두 주가 차기 전에는 방향을 말하지 않는다
        return _keep(issue, view, weeks[0], b)
    mean = sum(weeks[:2]) / 2
    direction = "좋아짐" if mean <= DOWN * b else "나빠짐" if mean >= UP * b else "그대로"
    return _keep(issue, view, weeks[0], b, direction)


def _recurring(issue: Issue, view: View) -> LedgerEntry:
    """정기결제 쟁점 (가격 변경·새 결제): 예정일이 지나도 결제가 없으면 해지된 것으로 본다."""
    today, base = today_of(view), _first(issue, view, "base")
    charges = [r for r in view.rows if r["내용"] == issue["target"] and is_purchase(r)]
    if not charges:
        return _keep(issue, view, None, base)
    last = max(charges, key=lambda r: (r["날짜"], r["시간"]))
    item = {"last_date": last["날짜"], "day": int(last["날짜"][8:])}
    if not is_active(item, today):
        return _entry(issue, view, "해결", None, 0, base)
    return _keep(issue, view, -last["금액"], base)


def _duplicate(issue: Issue, view: View) -> LedgerEntry:
    """정기결제 중복: 그 용도의 살아 있는 정기결제가 하나 이하면 해결."""
    active = [i for i in fixed_items(view.rows) if i["kind"] == "spend" and i["use"] == issue["target"]
              and is_active(i, today_of(view))]
    total = sum(i["amount"] for i in active)
    base = _first(issue, view, "value")
    if len(active) <= 1:
        return _entry(issue, view, "해결", None, total, base)
    return _keep(issue, view, total, base, "좋아짐" if base is not None and total < base else "그대로")


def _repeat(issue: Issue, view: View, rows: list[Tx]) -> LedgerEntry:
    """같은 이유의 반복: 최근 3주에 그 이유가 없고, 그 용도에 이유를 단 거래가 있거나 거래 자체가 없으면 해결."""
    today, labels = week_end(today_of(view)), label_by_tx(view)
    use, _, reason = issue["target"].partition(SEP)
    recent = [r for r in between(rows, today - (REPEAT_WEEKS * WEEK - 1) * DAY, today) if use_of(r) == use and is_purchase(r)]
    told = [r for r in recent if (labels.get(r["거래ID"]) or {}).get("reason")]
    hit = [r for r in told if labels[r["거래ID"]]["reason"] == reason]
    value = stat(r for r in hit if r["날짜"] > (today - WEEK * DAY).isoformat())["amount"]
    if _days_open(issue, today) >= REPEAT_WEEKS * WEEK - 1 and not hit and (told or not recent):
        return _entry(issue, view, "해결", None, 0, None)
    return _keep(issue, view, value)


def state(issue: Issue, view: View, rows: list[Tx]) -> LedgerEntry:
    kind, target = issue["type"], issue["target"]
    if kind == DUPLICATE:
        return _duplicate(issue, view)
    if kind in (PRICE, NEW):
        return _recurring(issue, view)
    if kind == REPEAT:
        return _repeat(issue, view, rows)
    if kind == BIG:
        return _keep(issue, view)                            # 한 번뿐이라 줄었는지 볼 수 없다. 끝났는지는 판단 구간이 정한다
    if any(use_of(r) == target for r in view.rows if flow(r)[0] == "spend"):
        return _spending(issue, view, rows, lambda r: use_of(r) == target)
    return _spending(issue, view, rows, lambda r: r["내용"] == target)


CONFIRM_COMMENTS = 3         # 그 용도에 이유를 단 코멘트가 이만큼이면 확정할 수 있다 (docs/11 §5.2)


def can_confirm(issue: Issue, view: View) -> bool:
    """잠정 쟁점을 확정할 근거가 있나: 유저가 이유 질문에 답했거나, 그 용도의 이유 있는 코멘트가 3건.
    정기결제·새 결제·큰 지출은 거래로, 이유 반복은 이미 3번이라 확정할 수 있다."""
    if issue["type"] in (DUPLICATE, PRICE, NEW, BIG, REPEAT):
        return True
    if any(q["kind"] in ("reason", "weekly") and (issue["target"] in q["target"] or covers(q["target"], issue["target"].partition(SEP)[0])) and (a["text"] or a["choices"] != ["모르겠어요"])
           for q, a in view.answers):
        return True
    labels = label_by_tx(view)
    return sum(issue["target"] in (use_of(r), r["내용"]) and bool((labels.get(r["거래ID"]) or {}).get("reason"))
               for r in view.rows) >= CONFIRM_COMMENTS


def _came_back(issue: Issue, view: View, rows: list[Tx]) -> LedgerEntry | None:
    """해결된 용도 쟁점이 2주 연속 평소 이상이면 되살린다."""
    if issue["type"] in (DUPLICATE, PRICE, NEW, REPEAT, BIG):
        return None
    match = (lambda r: use_of(r) == issue["target"])
    base = baseline(view, match)
    last = view.status_of(issue["issue_id"])
    today = week_end(today_of(view))
    if base["count"] < 1 or last is None or (today - dt.date.fromisoformat(last["feedback_at"][:10])).days < 2 * WEEK - 1:
        return None
    two = week_stats([r for r in rows if match(r)], today, 2)
    if all(w["amount"] >= BACK * base["amount"] for w in two):
        return _keep(issue, view, two[0]["amount"], round(base["amount"]), "나빠짐")
    return None


def entries(view: View) -> list[LedgerEntry]:
    rows = variable_rows(view)
    out = [state(i, view, rows) for i in view.open_issues()]
    for i in view.issues:
        last = view.status_of(i["issue_id"])
        if last is not None and last["status"] == "해결" and (e := _came_back(i, view, rows)):
            out.append(e)
    return out


def readings(view: View) -> dict[str, dict]:
    """종료되지 않은 쟁점마다 이번 값과 기준 (상태 없이)."""
    rows, out = variable_rows(view), {}
    for i in view.issues:
        last = view.status_of(i["issue_id"])
        if last is None or last["status"] != "종료":
            e = state(i, view, rows)
            out[i["issue_id"]] = {"value": e["value"], "base": e["base"]}
    return out


def trajectory(view: View) -> dict | None:
    """이번 달 쟁점 궤적: 쟁점마다 피드백 날짜와 상태·방향·값."""
    ym = view.today[:7]
    heads = {i["issue_id"]: i for i in view.issues}
    out: dict[str, dict] = {}
    for e in view.ledger:
        if e["feedback_at"].startswith(ym) and e["issue_id"] in heads:
            h = heads[e["issue_id"]]
            t = out.setdefault(e["issue_id"], {"type": h["type"], "target": h["target"], "points": []})
            t["points"].append({"date": e["feedback_at"][:10], **{k: e[k] for k in ("status", "direction", "value", "base")}})
    return out or None
