"""판단 구간: 싱글과 멀티를 갈아 끼운다 (docs/12 §3.1).

약속(Brain)만 지키면 service 가 그대로 부른다. 입력(Board)·게이트·저장은 구조와 상관없이 같다.
싱글(single.py)과 멀티(multi.py)가 있고, 흐름만 볼 때는 빈 구현(EmptyBrain)을 쓴다.
own_states 가 참인 구현은 상태·이행·말투를 코드 대신 스스로 정한다 (비교 조건 ①).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from ..types import Board, Comment, Question, ReasonLabel, View


@dataclass
class Draft:
    """판단 구간이 내는 것. ID 와 숫자 칸은 없다 (service 와 계산 코드가 채운다)."""
    # 새 쟁점: 후보에서 고르면 {candidate_id, certainty}, 직접 찾으면 {type, target, evidence, certainty} (숫자는 못 넣는다)
    adopt: list[dict] = field(default_factory=list)
    confirm: list[str] = field(default_factory=list)      # 잠정 → 확정으로 바꿀 쟁점 ID
    close: list[dict] = field(default_factory=list)       # 종료 {issue_id, reason}
    reopen: list[dict] = field(default_factory=list)      # 월간 재검토: 조기 종료 쟁점 재오픈 {issue_id, reason}
    verdicts: list[dict] = field(default_factory=list)    # 이유 판정 {issue_id, reason, verdict, evidence}
    proposals: list[dict] = field(default_factory=list)   # 제안 {issue_id, target, action, strength, text}
    questions: list[dict] = field(default_factory=list)   # 질문 {target, text, options, multi}
    contexts: list[dict] = field(default_factory=list)    # 코멘트·답에서 나온 맥락 {text, start, end, ref}
    relabels: list[dict] = field(default_factory=list)    # 고친 이유 {comment_id, purpose, reason}. 다음 피드백부터 쓴다
    addressed: list[str] = field(default_factory=list)    # 메시지에서 짚은, 안 지킨 제안의 ID
    seen: list = field(default_factory=list)              # 이번에 부른 도구의 결과 (숫자 검증에 쓴다. LLM 이 쓰는 칸이 아니다)
    search_panels: list[dict] = field(default_factory=list)  # UI 직행 검색 창 이벤트 (docs/06: DB·State·에이전트·숫자검증 비유입)
    goal_proposal: dict | None = None                     # 온보딩 목표안 {name, amount, deadline}
    # 상태를 스스로 정하는 조건(board.own_states)에서만 쓴다. 다른 조건에서 내면 버려진다
    states: list[dict] | None = None                      # 쟁점 상태 {issue_id, status, direction}
    kept: list[dict] | None = None                        # 수락한 제안의 이행 {proposal_id, state}
    tone_level: int | None = None                         # 말투 단계 1~3
    message: str = ""
    meta: dict = field(default_factory=dict)


class Brain(Protocol):
    name: str

    def question_options(self, view: View, items: list[dict]) -> list[dict]:
        """물을 항목(계산 코드가 고름)에 질문 문장과 보기를 붙인다 [{target, text, options, multi}]."""
        ...

    def confirm_statements(self, view: View) -> list[dict]:
        """"이렇게 이해했어요" 문장 [{target, text}]."""
        ...

    def label(self, view: View, comments: list[Comment], known_reasons: list[str]) -> list[ReasonLabel]:
        """코멘트에 용도·이유를 붙인다. 모르면 None."""
        ...

    def onboarding(self, board: Board, problems: list[str]) -> Draft:
        """보고서와 목표안. problems: 게이트가 되돌린 이유 (처음이면 빈 목록)."""
        ...

    def review(self, board: Board, problems: list[str]) -> Draft:
        """주간·월간 판단."""
        ...


def _topic(word: str) -> str:
    """받침이 있으면 '은', 없으면 '는'. 한글로 끝나지 않으면 '은(는)'."""
    last = word.strip()[-1:] if word.strip() else ""
    if not ("가" <= last <= "힣"):
        return "은(는)"
    return "은" if (ord(last) - 0xAC00) % 28 else "는"


def eun(word: str) -> str:
    """대상 이름에 주제 조사를 붙인다. PR #61의 조사 규칙을 공통으로 쓴다."""
    return word + _topic(word)


REASON_OPTIONS = ["귀찮아서", "약속·모임", "일 때문에", "계획한 지출", "충동적으로"]     # 확인용 판단기가 쓰는 기본 보기. 실제 판단기는 거래를 보고 직접 만든다


class EmptyBrain:
    """아무 판단도 하지 않는 구현. 흐름이 이어지는지 볼 때 쓴다."""
    name = "empty"

    def question_options(self, view: View, items: list[dict]) -> list[dict]:
        return [{"target": i["target"], "text": f"{eun(i["target"])} 주로 왜 쓰셨나요?", "options": [], "multi": True}
                for i in items]

    def confirm_statements(self, view: View) -> list[dict]:
        return []

    def label(self, view: View, comments: list[Comment], known_reasons: list[str]) -> list[ReasonLabel]:
        return [ReasonLabel(comment_id=c["comment_id"], purpose=None, reason=None) for c in comments]

    def onboarding(self, board: Board, problems: list[str]) -> Draft:
        return Draft(message="내역을 확인했어요.")

    def review(self, board: Board, problems: list[str]) -> Draft:
        return Draft(message="이번 기록을 확인했어요.")


__all__ = ["Brain", "Draft", "EmptyBrain", "Question"]
