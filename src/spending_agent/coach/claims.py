"""M1 사용자 문장 경계. 핵심 주장은 현재 근거로, 연결 표현은 검토한 문장으로 만든다.

모델의 사유 해석이 옳다는 보장은 아니다. 상태 문장은 계산 규칙의 판정임을
밝힌다. 사용자·가맹점 이름은 인용 데이터이며 명령이나 실행 권한이 아니다.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass

from . import money
from .engine.flows import use_of
from .types import Board, View

POLICY = "coach-claims-v1"
SAFE_MESSAGE = "이번 점검은 확인된 내용만 보여 드려요. 나머지는 다음에 다시 살펴볼게요."
# 완전 일치하는 검토 문장만 허용한다. 사용자 입력·모델 출력으로 이 목록을 늘리지 않는다.
PHRASES = (
    "안녕하세요", "확인했어요", "내역을 확인했어요.", "지난 내역을 확인했어요.", "지난 내역을 확인했어요",
    "이번 기록을 확인했어요.", "이번 점검이에요.", "점검이에요.", "이번 주예요.",
    "사정을 알려 주셔서 고마워요.", "함께 살펴볼게요.",
    "고쳤어요", "다시 썼어요", "뺐어요", "제안의 계산 카드를 확인해 보세요",
    "별도 검색 창에서 직접 확인해 보세요.", SAFE_MESSAGE,
)
REF = re.compile(r"\[\[claim:(cf_[a-f0-9]{20})\]\]")
MAX_LINES = 6
# 주관적 사유의 자유 입력은 계속 가능하다. 모델이 만드는 선택지 문장은 검토한 것만 쓴다.
OPTIONS = frozenset((
    "귀찮아서", "약속", "약속·모임", "일 때문에", "계획한 지출", "충동적으로",
    "시간이 없어서", "시간이 부족해서", "스트레스 때문에", "기분 전환", "습관처럼",
    "점심·저녁 끼니", "혼자 간단히 때우려고", "동료와 같이", "요리하기 귀찮아서", "일정이 빠듯해서",
    "집에 먹을 게 없어서", "야근·늦은 귀가", "할인·쿠폰이 있어서", "일하러", "잔돈 쓰려고",
    "막차를 놓쳐서", "급해서", "날씨가 나빠서", "꼭 필요해서", "세일해서", "선물", "스트레스 풀려고",
    "급하게 필요해서", "간식·야식", "모르겠어요", "비", "늦잠", "야근", "야근해서", "막차", "피곤해서",
))


@dataclass(frozen=True)
class ClaimFact:
    fact_id: str
    kind: str
    subject: str
    state: str
    period: tuple[str, str]
    source_ref: str
    as_of: str

    @property
    def token(self) -> str:
        return f"[[claim:{self.fact_id}]]"

    def sentence(self) -> str:
        name = json.dumps(self.subject, ensure_ascii=False)
        what = "쟁점 상태" if self.kind == "issue_state" else "제안 이행 상태"
        return f"{self.as_of[:10]} 점검에서 {name}의 {what}는 계산 규칙상 ‘{self.state}’예요."


def catalog(board: Board) -> dict[str, ClaimFact]:
    # 비교 조건 ①에서는 코드 상태를 숨긴다. 새 문장 메뉴로 숨긴 답을 흘리지 않는다.
    if board.own_states:
        return {}
    v = board.view
    basis = [POLICY, board.kind, v.cutoff, v.rows, v.goal, v.answers, v.issues, v.ledger,
             v.proposals, v.reactions, v.labels, board.ledger, board.follow_ups]
    digest = hashlib.sha256(json.dumps(basis, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    heads = {i["issue_id"]: i for i in v.issues}
    proposals = {p["proposal_id"]: p for p in v.proposals}
    out = {}

    def add(kind: str, subject: str, state: str, source: str) -> None:
        key = json.dumps([digest, kind, subject, state, source], ensure_ascii=False)
        fid = "cf_" + hashlib.sha256(key.encode()).hexdigest()[:20]
        out[fid] = ClaimFact(fid, kind, subject, state, (board.since or v.cutoff, v.cutoff), source, v.cutoff)

    for e in board.ledger:
        if e["issue_id"] in heads and e["status"] in ("유지", "해결"):
            add("issue_state", heads[e["issue_id"]]["target"], e["status"], "ledger." + e["issue_id"])
    for f in board.follow_ups:
        if f.get("proposal_id") in proposals and f.get("state") in ("지킴", "일부 지킴", "안 지킴", "아직 모름"):
            add("follow_up", proposals[f["proposal_id"]]["target"], f["state"], "follow_ups." + f["proposal_id"])
    return out


def refs(board: Board, subjects: set[str] | None = None) -> list[dict]:
    return [{"ref": f.token, "kind": f.kind, "subject": f.subject, "state": f.state}
            for f in catalog(board).values() if subjects is None or f.subject in subjects]


def render(text: str, board: Board) -> tuple[str, list[dict], list[dict]]:
    """검토 문장 또는 근거 ID만 한 줄씩. ID 앞뒤에 뜻을 바꾸는 글을 붙일 수 없다."""
    lines = [s.strip() for s in text.splitlines() if s.strip()]
    if not lines or len(lines) > MAX_LINES or len(lines) != len(set(lines)):
        raise ValueError("메시지는 검토 문장·서로 다른 근거 ID를 한 줄씩 선택한다")
    current, spoken, money_facts, claim_facts = catalog(board), [], [], []
    for line in lines:
        if line in PHRASES:
            spoken.append(line)
        elif money.REF.fullmatch(line):
            words, records = money.render(line, board)
            spoken.append(words)
            money_facts.extend(records)
        elif match := REF.fullmatch(line):
            if match[1] not in current:
                raise ValueError("현재 스냅샷에 없는 상태 근거 ID다")
            fact = current[match[1]]
            spoken.append(fact.sentence())
            claim_facts.append(asdict(fact))
        else:
            raise ValueError("자유 주장은 쓰지 않는다. message_phrases의 문장 또는 money_refs·claim_refs의 현재 근거 ID를 고른다")
    if len(money_facts) > money.MAX_REFS:
        raise ValueError("금액 근거는 서로 다른 ID 3개까지 고른다")
    return "\n".join(spoken), money_facts, claim_facts


def proposal_text(proposal: dict) -> str:
    subject = json.dumps(str(proposal["target"]), ensure_ascii=False)
    action = {"해지": "해지를 검토하는", "줄이기": "이용을 줄이는", "끊기": "이용 중단을 검토하는",
              "바꾸기": "대안으로 변경을 검토하는", "상한 정하기": "지출 상한을 정하는",
              "저축 늘리기": "저축을 늘리는", "목표 조정": "목표 조정을 검토하는", "경비 청구": "경비 청구를 확인하는"}
    s, kind = strength(proposal), proposal["action"]
    detail = ""
    if kind == "줄이기":
        detail = f" 제안한 감축 횟수는 주 {s['per_week']:g}회예요."
    elif kind in ("상한 정하기", "저축 늘리기"):
        what = "지출 상한" if kind == "상한 정하기" else "추가 저축액"
        detail = f" 제안한 월 {what}은 {s['amount']:,}원이에요. 절약 실적이 아니에요."
    elif kind == "목표 조정":
        if s.get("amount") is not None:
            detail += f" 제안한 목표 금액은 {s['amount']:,}원이에요."
        if s.get("deadline") is not None:
            detail += f" 제안한 목표 기한은 {s['deadline']}이에요."
    elif kind == "바꾸기":
        detail = " 변경 후보의 조건은 직접 확인해 주세요."
    return f"{subject}: {action[kind]} 제안이에요.{detail} 수락 여부는 직접 결정해 주세요."


def strength(proposal: dict) -> dict:
    """표시·저장용 강도. 행동에 속하지 않는 임의 설명 칸과 날짜 뒤의 글은 복사하지 않는다."""
    keys = {"줄이기": ("per_week",), "상한 정하기": ("amount",), "저축 늘리기": ("amount",),
            "바꾸기": ("to",), "목표 조정": ("amount", "deadline")}.get(proposal["action"], ())
    s = proposal.get("strength") or {}
    out = {key: s[key] for key in keys if key in s}
    if out.get("deadline") is not None:
        out["deadline"] = str(out["deadline"])[:10]
    return out


def question_text(target: str) -> str:
    return f"{json.dumps(target, ensure_ascii=False)}에 쓴 돈은 주로 어떤 때인가요?"


def options(values: list[str]) -> list[str]:
    return [s for s in dict.fromkeys(values) if s in OPTIONS]


def question_target(target: str, view: View) -> str:
    known = {use_of(r) for r in view.rows} | {r["내용"] for r in view.rows}
    known |= {i["target"] for i in view.issues} | {
        "생활", "목표", "고민", "지키고 싶은 지출", "확인", "식비", "식사", "배달", "외식", "카페", "택시", "쇼핑", "편의점",
    }
    return target if target in known else "생활"


def goal_name(name: str, view: View) -> str:
    said = [a["text"] for q, a in view.answers if q["kind"] == "goal"]
    return name if name and len(name) <= 40 and any(name in s for s in said) else "저축 목표"
