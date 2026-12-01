"""규칙 엔진: 계산 모듈을 묶어 Engine 약속을 지킨다."""
from __future__ import annotations

from ..types import Goal, LedgerEntry, View
from . import candidates as cand
from . import effects, facts, followup, forecast, ledger, patterns, questions
from . import tone as tones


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

    def readings(self, view: View) -> dict[str, dict]:
        return ledger.readings(view)

    def unknown(self, view: View) -> list[str]:
        return questions.unknown(view)

    def follow_ups(self, view: View) -> list[dict]:
        return followup.follow_ups(view)

    def tone(self, view: View, ledger: list[LedgerEntry], follow_ups: list[dict]) -> dict | None:
        return tones.tone(view, ledger, follow_ups)

    def effect(self, view: View, proposal: dict) -> dict | None:
        return effects.effect(view, proposal)

    def goal_plan(self, view: View, amount: int, deadline: str) -> dict | None:
        return effects.goal_plan(view, amount, deadline)

    def forecast(self, view: View) -> dict | None:
        return forecast.forecast(view)

    def achievement(self, view: View) -> dict | None:
        return forecast.achievement(view)

    def trajectory(self, view: View) -> dict | None:
        return ledger.trajectory(view)
