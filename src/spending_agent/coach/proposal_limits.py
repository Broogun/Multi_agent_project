"""지출 상한 제안의 수치 정책. 관측 자료의 추정치이며 지급 능력이나 실제 절약을 보장하지 않는다."""
from __future__ import annotations

from .engine.effects import usual_monthly
from .engine.facts import MONTH_DAYS
from .types import View

VERSION = "coach-proposal-limits-v1"


def basis(view: View, proposal: dict) -> dict | None:
    if proposal.get("action") != "상한 정하기":
        return None
    target = str(proposal.get("target") or "")
    return {"policy": VERSION, "metric": "usual_monthly_spend", "target": target,
            "maximum": usual_monthly(view, target), "unit": "KRW", "period_days": MONTH_DAYS,
            "source": "engine.effects.usual", "as_of": view.cutoff, "nature": "estimate"}


def problem(view: View, proposal: dict) -> str | None:
    if proposal.get("action") != "상한 정하기":
        return None
    strength = proposal.get("strength")
    amount = strength.get("amount") if isinstance(strength, dict) else None
    if type(amount) is not int or amount <= 0:
        return "월 지출 상한은 양의 정수 원 단위여야 한다"
    limit = basis(view, proposal)["maximum"]
    if limit is None or limit <= 0:
        return "평소 지출 근거가 없어 지출 상한 제안을 보류한다"
    if amount > limit:
        return "제안한 지출 상한이 해당 대상의 평소 월 지출보다 크다"
    return None
