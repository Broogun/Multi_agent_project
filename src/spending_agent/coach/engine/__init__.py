"""계산 (LLM 없음). 금액·횟수·상태·예상은 모두 여기서 만든다 (docs/05 §3).

약속(Engine)과 빈 구현(NullEngine). 실제 계산은 rules.RuleEngine 이 모듈을 묶어 낸다.
"""
from __future__ import annotations

from typing import Protocol

from ..types import Goal, LedgerEntry, View


class Engine(Protocol):
    """service 가 부르는 계산. 같은 입력이면 같은 결과를 내야 하고, View 밖의 것을 읽지 않는다."""

    def facts(self, view: View) -> dict:
        """3개월 사실표: fixed / habits / occasional / one_off."""
        ...

    def pick_questions(self, view: View, limit: int) -> list[dict]:
        """이유를 물을 항목 [{target, ...}]. 금액이 크고 이유에 따라 조언이 갈리는 것부터."""
        ...

    def monthly_target(self, goal: Goal, today: str) -> int | None:
        """월 목표 = 필요 월 저축액."""
        ...

    def patterns(self, view: View) -> list[dict]:
        """이유별 집계. 맥락은 view.contexts 를 그대로 쓴다: 이번 주 코멘트에서 나온 맥락은 피드백 끝에 저장되므로
        아직 들어 있지 않다 (지난주까지의 맥락, docs/11 §4)."""
        ...

    def candidates(self, view: View, patterns: list[dict]) -> list[dict]:
        """새 쟁점 후보 [{candidate_id, type, target, evidence, value, base}]. 숫자는 여기서만 붙는다."""
        ...

    def ledger(self, view: View, kind: str) -> list[LedgerEntry]:
        """열린 쟁점마다 이번 상태 (유지·해결). 추가·종료는 판단 구간이 정한 뒤 service 가 적는다."""
        ...

    def readings(self, view: View) -> dict[str, dict]:
        """종료되지 않은 쟁점마다 이번 값과 기준 {value, base}. 상태는 없다 (상태를 스스로 정하는 조건에서 쓴다)."""
        ...

    def unknown(self, view: View) -> list[str]:
        """아직 모르는 것 (온보딩 보고서)."""
        ...

    def follow_ups(self, view: View) -> list[dict]:
        """수락한 제안을 지켰나 [{proposal_id, issue_id, target, action, accepted_on, state, calc}]."""
        ...

    def tone(self, view: View, ledger: list[LedgerEntry], follow_ups: list[dict]) -> dict | None:
        """말투 단계 {level, name, rule, why}."""
        ...

    def effect(self, view: View, proposal: dict) -> dict | None:
        """제안을 지키면 한 달에 덜 쓰는 돈 {monthly, calc}."""
        ...

    def goal_plan(self, view: View, amount: int, deadline: str) -> dict | None:
        """목표 금액·시점의 필요 월 저축액과 부족분 {monthly_target, leftover, gap, calc}."""
        ...

    def forecast(self, view: View) -> dict | None:
        """이번 달 예상 남는 돈 (범위). 1주차는 판정하지 않는다."""
        ...

    def achievement(self, view: View) -> dict | None:
        """이번 달 달성 정도 = 남는 돈 ÷ 월 목표."""
        ...

    def trajectory(self, view: View) -> dict | None:
        """이번 달 쟁점 궤적 (주차별 상태와 값)."""
        ...


class NullEngine:
    """빈 구현. 흐름이 이어지는지 볼 때 쓴다. 열린 쟁점은 모두 '유지'로 둔다."""

    def facts(self, view: View) -> dict:
        return {"fixed": [], "habits": [], "occasional": [], "one_off": [], "rows": len(view.rows)}

    def pick_questions(self, view: View, limit: int) -> list[dict]:
        return []

    def monthly_target(self, goal: Goal, today: str) -> int | None:
        return None

    def patterns(self, view: View) -> list[dict]:
        return []

    def candidates(self, view: View, patterns: list[dict]) -> list[dict]:
        return []

    def ledger(self, view: View, kind: str) -> list[LedgerEntry]:
        return [LedgerEntry(issue_id=i["issue_id"], feedback_at=view.cutoff, status="유지", direction="그대로",
                            value=None, base=None, close_reason=None) for i in view.open_issues()]

    def readings(self, view: View) -> dict[str, dict]:
        return {i["issue_id"]: {"value": None, "base": None} for i in view.open_issues()}

    def unknown(self, view: View) -> list[str]:
        return []

    def follow_ups(self, view: View) -> list[dict]:
        return []

    def tone(self, view: View, ledger: list[LedgerEntry], follow_ups: list[dict]) -> dict | None:
        return None

    def effect(self, view: View, proposal: dict) -> dict | None:
        return None

    def goal_plan(self, view: View, amount: int, deadline: str) -> dict | None:
        return None

    def forecast(self, view: View) -> dict | None:
        return None

    def achievement(self, view: View) -> dict | None:
        return None

    def trajectory(self, view: View) -> dict | None:
        return None
