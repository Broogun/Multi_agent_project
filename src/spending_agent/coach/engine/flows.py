"""거래를 돈의 흐름으로 나눈다. 다른 계산은 모두 여기 정의를 쓴다.

    수입   타입 '수입' (정산 제외)
    지출   타입 '지출' (환불은 +라서 빠진다) + 나가는 '이체' 중 저축·카드대금·충전이 아닌 것 (월세 등) − 정산 입금
    저축   '이체/저축'. 내 돈의 이동이라 지출이 아니다
    남는 돈 = 수입 − 지출   (저축 이체는 남는 돈에 들어 있다, docs/10 §3 팀 결정 261127)
"""
from __future__ import annotations

import calendar
import datetime as dt
from collections.abc import Iterable

from ..types import Tx

SAVING = {"저축"}
SKIP = {"카드대금", "충전", "내부이체"}          # 이미 센 결제 또는 명시적으로 분류된 내 계좌 간 이동
SETTLE = {"정산"}                    # 대신 낸 돈을 돌려받은 것 → 지출에서 뺀다
DAY = dt.timedelta(days=1)


def day_of(row: Tx) -> dt.date:
    return dt.date.fromisoformat(row["날짜"])


def use_of(row: Tx) -> str:
    """용도 이름. 플랫폼 소분류, 없으면 대분류."""
    return row["소분류"] or row["대분류"]


def flow(row: Tx) -> tuple[str, int]:
    """(income | spend | saving | skip, 금액). 지출은 쓴 만큼 +, 환불·정산은 −."""
    kind, main, amount = row["타입"], row["대분류"], row["금액"]
    if kind == "지출":
        return "spend", -amount
    if kind == "수입":
        return ("spend", -amount) if main in SETTLE else ("income", amount)
    if main in SAVING:
        return "saving", -amount
    if main in SKIP or amount >= 0:
        return "skip", 0
    return "spend", -amount


def spend_of(row: Tx) -> int:
    kind, amount = flow(row)
    return amount if kind == "spend" else 0


def is_purchase(row: Tx) -> bool:
    """횟수로 세는 지출 (환불·정산은 빼고)."""
    return flow(row)[0] == "spend" and row["금액"] < 0


def between(rows: Iterable[Tx], start: dt.date, end: dt.date) -> list[Tx]:
    """start ~ end (둘 다 포함)."""
    a, b = start.isoformat(), end.isoformat()
    return [r for r in rows if a <= r["날짜"] <= b]


def month_start(d: dt.date) -> dt.date:
    return d.replace(day=1)


def month_end(d: dt.date) -> dt.date:
    return d.replace(day=calendar.monthrange(d.year, d.month)[1])


def add_month(d: dt.date, day: int) -> dt.date:
    """다음 달의 day 일 (그 달에 없으면 말일)."""
    nxt = month_end(d) + DAY
    return nxt.replace(day=min(day, month_end(nxt).day))


def month_flow(rows: Iterable[Tx], ym: str) -> dict:
    """한 달의 수입·지출·저축·남는 돈."""
    sums = {"income": 0, "spend": 0, "saving": 0, "skip": 0}
    for r in rows:
        if r["날짜"].startswith(ym):
            kind, amount = flow(r)
            sums[kind] += amount
    left = sums["income"] - sums["spend"]
    return {"month": ym, "income": sums["income"], "spend": sums["spend"], "saving": sums["saving"], "leftover": left,
            "calc": f"{ym}: 수입 {sums['income']:,} − 지출 {sums['spend']:,} = {left:,}"}
