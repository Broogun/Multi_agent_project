"""월 남는 돈을 코드로 계산한다 (개선 계획 A2). LLM 은 애매한 이체가 저축인지만 유저 답으로 정한다.

규칙 (통합 내역 행 기준, 끝난 달만):
    남는 돈 = 수입 + 그 밖에 들어온 돈 − 쓴 돈
    수입          타입 '수입' 중 대분류가 정해진 것 (급여·용돈·알바 등)
    그 밖에 들어온 돈 타입 '수입' 중 이름 없는 입금 (정산·용돈일 수 있다. 어느 쪽이든 남는 돈에는 같다)
    쓴 돈         타입 '지출' (환불·취소는 + 금액이라 빠진다) + 이름 없는 출금 (저축으로 확인된 금액은 뺀다) + 현금 인출
    빼는 것       카드대금·머니 충전 (이미 센 결제의 돈), 저축 이체 (내 돈의 이동)
할부는 결제한 달에 전액이다 (통합 내역에 찍힌 그대로). 숫자는 모두 이 모듈이 만들고 계산식을 남긴다.
"""
from __future__ import annotations

import datetime as dt
from collections import defaultdict
from typing import TypedDict

SKIP_TRANSFERS = ("카드대금", "충전")          # 이미 센 돈의 이동
UNNAMED = "미분류"
CASH = "현금"


class MonthFlow(TypedDict):
    month: str
    income: int             # 정해진 수입 + 그 밖에 들어온 돈 (보고서의 '수입')
    spending: int
    leftover: int
    named_income: int
    other_in: int
    unnamed_out: int
    saving_out: int
    calc: str


class CashflowReport(TypedDict):
    months: list[MonthFlow]
    monthly_leftover: int | None
    calc: str
    saving_amounts: list[int]
    unknown_outflows: list[dict]
    caveats: list[str]


def _won(n: int) -> str:
    return f"{n:,}"


def monthly_report(rows: list[dict], today: str, saving_amounts: list[int] = ()) -> CashflowReport:
    """끝난 달(오늘이 속한 달 이전)의 달별 수입·쓴 돈·남는 돈과 평균. saving_amounts: 저축으로 확인된 이름 없는 출금 금액."""
    cur = today[:7]
    saving = {int(x) for x in saving_amounts}
    acc: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    out_groups: dict[int, set[str]] = defaultdict(set)
    for r in rows:
        m, kind, cat, amt = r["날짜"][:7], r["타입"], r["대분류"], int(r["금액"])
        if m >= cur:
            continue
        b = acc[m]
        if kind == "수입":
            b["other_in" if cat == UNNAMED else "named_income"] += amt
        elif kind == "지출":
            b["spend"] += -amt                       # 지출은 −, 환불·취소는 + 로 찍힌다
        elif kind == "이체" and cat in SKIP_TRANSFERS:
            continue
        elif kind == "이체" and cat == UNNAMED and amt < 0:
            if -amt in saving:
                b["saving_out"] += -amt
            else:
                b["unnamed_out"] += -amt
                out_groups[-amt].add(m)
        elif cat == CASH or (kind == "이체" and amt < 0):
            b["spend"] += -amt
    months: list[MonthFlow] = []
    for m in sorted(acc):
        b = acc[m]
        income = b["named_income"] + b["other_in"]
        spending = b["spend"] + b["unnamed_out"]
        left = income - spending
        months.append({"month": m, "income": income, "spending": spending, "leftover": left,
                       "named_income": b["named_income"], "other_in": b["other_in"], "unnamed_out": b["unnamed_out"],
                       "saving_out": b["saving_out"],
                       "calc": (f"{m}: 수입 {_won(b['named_income'])} + 들어온 돈 {_won(b['other_in'])} − (지출 {_won(b['spend'])}"
                                f" + 이름 없는 출금 {_won(b['unnamed_out'])}) = {_won(left)}"
                                + (f" (저축 이체 {_won(b['saving_out'])} 은 빼지 않음)" if b["saving_out"] else ""))})
    avg = round(sum(x["leftover"] for x in months) / len(months)) if months else None
    unknown = [{"amount": a, "months": len(ms)} for a, ms in sorted(out_groups.items(), key=lambda kv: -kv[0])
               if len(ms) >= 2][:5]
    caveats = ["카드대금·머니 충전은 이미 센 결제라 뺐다", "할부는 결제한 달에 전액으로 셌다"]
    if unknown:
        caveats.append("매달 나가는 이름 없는 출금이 있다. 저축이면 saving_amounts 로 알려 다시 계산하라 (남는 돈이 그만큼 커진다)")
    return {"months": months, "monthly_leftover": avg,
            "calc": (f"끝난 달 {len(months)}개의 남는 돈 평균 = {_won(avg)}" if avg is not None else "끝난 달이 없다"),
            "saving_amounts": sorted(saving), "unknown_outflows": unknown, "caveats": caveats}


def months_before(today: str) -> str:
    """보고서 기준: 오늘이 속한 달 이전 (끝난 달)."""
    return (dt.date.fromisoformat(today).replace(day=1) - dt.timedelta(days=1)).strftime("%Y-%m")
