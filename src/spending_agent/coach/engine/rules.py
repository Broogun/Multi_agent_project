"""규칙 엔진: 계산 모듈을 묶어 Engine 약속을 지킨다."""
from __future__ import annotations

from ..types import Goal, LedgerEntry, View
from . import candidates as cand
from . import facts, forecast, ledger, patterns, questions


class RuleEngine:
    def facts(self, view: View) -> dict:
        return facts.build(view)

    def pick_questions(self, view: View, limit: int) -> list[dict]:
        return questions.pick(view, limit)

    def monthly_target(self, goal: Goal, today: str) -> int | None:
        return forecast.monthly_target(goal["amount"], goal["current_saved"], goal["deadline"], today)

    def patterns(self, view: View) -> list[dict]:
        return patterns.patterns(view)

    def candidates(self, view: View, patterns: list[dict]) -> list[dict]:
        return cand.candidates(view, patterns)

    def ledger(self, view: View, kind: str) -> list[LedgerEntry]:
        return ledger.entries(view)

    def unknown(self, view: View) -> list[str]:
        return questions.unknown(view)

    def forecast(self, view: View) -> dict | None:
        return forecast.forecast(view)

    def achievement(self, view: View) -> dict | None:
        return forecast.achievement(view)

    def trajectory(self, view: View) -> dict | None:
        return ledger.trajectory(view)
