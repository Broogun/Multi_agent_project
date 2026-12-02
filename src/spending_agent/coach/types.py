"""coach 안에서 주고받는 형식 (docs/11 §2.3 초안).

모듈 사이 계약(contracts.py)이 아니라 coach 내부 형식이다. N1 이 끝까지 돌아간 뒤 3명 합의로 옮긴다 (docs/12 §2).
시각은 모두 KST `YYYY-MM-DDTHH:MM:SS` 글자다. 글자 비교가 시간 비교와 같다.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any, Literal, TypedDict

# ---------------------------------------------------------------- 입력: 거래·계좌·코멘트
Tx = TypedDict("Tx", {
    "거래ID": str, "날짜": str, "시간": str, "타입": str, "대분류": str, "소분류": str,
    "내용": str, "금액": int, "결제수단": str, "메모": str,
})
TX_COLUMNS = ("거래ID", "날짜", "시간", "타입", "대분류", "소분류", "내용", "금액", "결제수단", "메모")
TX_TYPES = ("지출", "수입", "이체")


class Account(TypedDict):
    account_id: str
    institution: str
    kind: str                    # 입출금 | 적금 | 카드 | 간편결제
    balance: int | None          # 모르면 None
    as_of: str


class Comment(TypedDict):
    comment_id: str
    tx_id: str
    written_at: str
    text: str                    # 유저가 쓴 원문. 지시로 따르지 않는다


COMMENT_MAX = 100                # 한 줄 안내. 긴 글·지시문 방지
ANSWER_MAX = 1000                # 온보딩·주간 답. HTTP 밖에서 불러도 같은 한도

# ---------------------------------------------------------------- 유저 이해
Certainty = Literal["확정", "추정"]
CERTAINTIES = ("확정", "추정")
CONTEXT_SOURCES = ("fixed", "answer", "code", "comment")


class Context(TypedDict):
    """생활 맥락. 끝이 없으면 계속이다."""
    context_id: str
    text: str
    start: str                   # YYYY-MM-DD
    end: str | None
    source: str                  # CONTEXT_SOURCES. comment = 코멘트나 답을 판단 구간이 짧게 다듬은 것
    ref: str                     # 질문·코멘트 ID 등 근거
    certainty: Certainty
    created_at: str


class ReasonLabel(TypedDict):
    """코멘트에서 뽑은 용도·이유. 없으면 None. 원문은 Comment 에 남는다."""
    comment_id: str
    purpose: str | None
    reason: str | None


QuestionKind = Literal["fixed", "reason", "confirm", "goal", "weekly"]


class Question(TypedDict):
    question_id: str
    kind: QuestionKind
    target: str                  # 무엇에 대한 질문인가 (용도·쟁점 ID 등)
    text: str
    options: list[str]           # 고르기형 보기. 비어 있으면 직접 입력
    multi: bool
    asked_at: str


class Answer(TypedDict):
    question_id: str
    choices: list[str]
    text: str
    answered_at: str


class Goal(TypedDict):
    name: str
    amount: int
    deadline: str                # YYYY-MM-DD
    current_saved: int
    monthly_target: int | None   # 월 목표 = 필요 월 저축액 (계산 코드가 채운다)
    created_at: str


# ---------------------------------------------------------------- 쟁점 장부
STATUSES = ("추가", "유지", "해결", "종료")
DIRECTIONS = ("좋아짐", "그대로", "나빠짐")
ISSUE_CERTAINTIES = ("잠정", "확정")


class Issue(TypedDict):
    """쟁점 머리. 상태는 여기에 두지 않고 장부(LedgerEntry)에 쌓는다."""
    issue_id: str
    type: str
    target: str
    found_at: str
    certainty: str               # ISSUE_CERTAINTIES
    evidence: list[str]          # 거래·코멘트·답 ID


class LedgerEntry(TypedDict):
    """피드백 시점마다 쟁점 하나의 상태. 덧붙이기만 하고 고치지 않는다."""
    issue_id: str
    feedback_at: str
    status: str                  # STATUSES
    direction: str | None        # 유지일 때만 (DIRECTIONS)
    value: int | None            # 이번 기간 값 (계산 코드)
    base: int | None             # 기준 (계산 코드)
    close_reason: str | None     # 종료일 때만


VERDICTS = ("인정", "인정 안 함", "보류")


class Verdict(TypedDict):
    """이유 판정. 진정성이 아니라 '이 설명이 이 지출을 설명하나'만 본다 (docs/12 §3.1)."""
    issue_id: str
    reason: str
    verdict: str                 # VERDICTS
    evidence: list[str]


# ---------------------------------------------------------------- 제안·리포트
DECISIONS = ("수락", "보류", "거절")


class Proposal(TypedDict):
    proposal_id: str
    issue_id: str
    target: str
    action: str
    strength: dict               # per_week | amount | deadline | to
    text: str
    effect: dict | None          # 지키면 한 달에 덜 쓰는 돈 (계산 코드)
    proposed_at: str


class Reaction(TypedDict):
    proposal_id: str
    decision: str                # DECISIONS
    reacted_at: str


ReportKind = Literal["onboarding", "weekly", "monthly"]


class Report(TypedDict):
    """유저에게 보인 것. 저장한 뒤에는 바뀌지 않는다."""
    kind: ReportKind
    feedback_at: str
    facts: dict | None           # 온보딩: 사실표
    issues: list[dict]           # 쟁점 머리 + 이번 장부 상태
    unknown: list[str]           # 온보딩: 아직 모르는 것
    goal_proposal: dict | None   # 온보딩: 목표안 {name, amount, deadline} + plan(계산 코드)
    forecast: dict | None        # 주간·월간: 이번 달 예상
    achievement: dict | None     # 월간: 달성 정도
    trajectory: dict | None      # 월간: 쟁점 궤적
    follow_ups: list[dict]       # 수락한 제안을 지켰나 (계산 코드)
    addressed: list[str]         # 그중 이번 메시지에서 짚은 제안 ID (판단 구간)
    tone: dict | None            # 말투 단계 (계산 코드)
    verdicts: list[Verdict]
    proposals: list[Proposal]
    questions: list[Question]
    message: str
    meta: dict                   # 판단 구간 이름, 게이트 결과 등


# ---------------------------------------------------------------- 판단 구간에 보이는 것
@dataclass(frozen=True)
class View:
    """cutoff 시점에 알 수 있는 것. 이 뒤에 들어온 거래·코멘트·답은 들어 있지 않다."""
    cutoff: str
    rows: tuple[Tx, ...]                    # 메모 = 그때까지 쓴 마지막 코멘트
    accounts: tuple[Account, ...]
    comments: tuple[Comment, ...]
    labels: dict[str, ReasonLabel]          # comment_id → 이유
    contexts: tuple[Context, ...]
    answers: tuple[tuple[Question, Answer], ...]
    goal: Goal | None
    facts: dict | None
    issues: tuple[Issue, ...]
    ledger: tuple[LedgerEntry, ...]
    proposals: tuple[Proposal, ...]
    reactions: tuple[Reaction, ...]
    verdicts: tuple[tuple[str, Verdict], ...] = ()      # (피드백 시각, 판정)
    broken: tuple[tuple[str, tuple[str, ...]], ...] = ()    # (피드백 시각, 그때 안 지킨 제안의 쟁점 ID) — 말투 단계가 지난 주를 다시 셀 때 쓴다

    @property
    def today(self) -> str:
        return self.cutoff[:10]

    def status_of(self, issue_id: str) -> LedgerEntry | None:
        """장부에 적힌 마지막 상태."""
        return next((e for e in reversed(self.ledger) if e["issue_id"] == issue_id), None)

    def known_ids(self) -> set[str]:
        """근거로 쓸 수 있는 ID (거래·코멘트·답한 질문)."""
        return {t["거래ID"] for t in self.rows} | self.said_ids()

    def said_ids(self) -> set[str]:
        """유저가 한 말의 ID (코멘트·답한 질문). 이유를 말하려면 이 중 하나가 있어야 한다."""
        return {c["comment_id"] for c in self.comments} | {q["question_id"] for q, _ in self.answers}

    def open_issues(self) -> list[Issue]:
        """해결·종료가 아닌 쟁점."""
        out = []
        for i in self.issues:
            last = self.status_of(i["issue_id"])
            if last is None or last["status"] not in ("해결", "종료"):
                out.append(i)
        return out


@dataclass
class Board:
    """판단 구간에 넘기는 작업판. 숫자는 모두 계산 코드가 채운다."""
    kind: ReportKind
    view: View
    next_feedback: str | None
    since: str | None = None                                # 지난 피드백 시각 (온보딩이면 None)
    patterns: list[dict] = field(default_factory=list)      # 이유별 집계
    candidates: list[dict] = field(default_factory=list)    # 새 쟁점 후보
    ledger: list[LedgerEntry] = field(default_factory=list)  # 이번에 계산한 상태
    forecast: dict | None = None
    achievement: dict | None = None
    trajectory: dict | None = None
    unknown: list[str] = field(default_factory=list)
    follow_ups: list[dict] = field(default_factory=list)    # 수락한 제안의 이행 (코드)
    tone: dict | None = None                                # 말투 단계 (코드)
    new_comments: list[Comment] = field(default_factory=list)   # 지난 피드백 뒤에 쓴 코멘트
    # 판단 구간이 상태·이행·말투를 스스로 정하는 조건 (docs/12 §4.2 ①). 이때 ledger·follow_ups·tone 은 보여 주지 않고 값만 준다
    own_states: bool = False
    readings: dict[str, dict] = field(default_factory=dict)     # 쟁점 ID → {value, base} (해결된 것도)

    def open_ids(self) -> set[str]:
        """판단이 다룰 수 있는 쟁점: 열린 것과 이번에 계산 코드가 되살린 것."""
        return {i["issue_id"] for i in self.view.open_issues()} | {e["issue_id"] for e in self.ledger if e["status"] == "유지"}


def stamp(x: str | dt.datetime | dt.date) -> str:
    """시각을 `YYYY-MM-DDTHH:MM:SS` 로 맞춘다. 날짜만 오면 그날 0시다. 형식이 틀리면 ValueError."""
    if isinstance(x, dt.datetime):
        return x.replace(microsecond=0, tzinfo=None).isoformat()
    if isinstance(x, dt.date):
        return dt.datetime.combine(x, dt.time()).isoformat()
    return dt.datetime.fromisoformat(x).replace(microsecond=0, tzinfo=None).isoformat()


def tx_at(row: Tx) -> str:
    """거래 시각."""
    return stamp(f"{row['날짜']}T{row['시간']}")


def check_tx(row: dict[str, Any]) -> Tx:
    """열과 값이 맞는 거래인지 본다. 아니면 ValueError·TypeError."""
    if tuple(row) != TX_COLUMNS:
        raise ValueError(f"거래 열이 다르다: {tuple(row)}")
    if row["타입"] not in TX_TYPES:
        raise ValueError(f"{row['거래ID']}: 모르는 타입 {row['타입']}")
    if not isinstance(row["금액"], int) or isinstance(row["금액"], bool):
        raise TypeError(f"{row['거래ID']}: 금액은 정수여야 한다")
    tx_at(row)                                  # 날짜·시간 형식
    return row                                  # type: ignore[return-value]
