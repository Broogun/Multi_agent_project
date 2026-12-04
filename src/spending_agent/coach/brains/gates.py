"""공통 게이트: 판단 구간이 낸 것(Draft)을 검사한다. 싱글·멀티가 같은 게이트를 지난다 (docs/12 §3.1).

- 장부: 모르는 쟁점·중복 쟁점·근거 없는 쟁점을 막는다. 확정은 근거가 있을 때만.
- 이유: 판정에는 유저가 한 말(코멘트·답)의 ID 가 있어야 한다.
- 제안: 확정 쟁점에만, 지키고 싶은 지출 금지, 쿨다운, 행동과 강도 형식.
- 글: 금액·상태는 현재 근거 ID, 연결 표현은 검토 문장만. 제안·질문 문장은 서버가 만든다.
실패하면 service 가 이유를 알려 한 번 되돌리고, 그래도 안 되면 safe() 로 고정 문구만 낸다.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import re
from decimal import Decimal

from ...agent.tools import verify_response
from .. import claims, money, proposal_limits
from ..consent import LABEL_COMMAND
from ..engine.candidates import SEP
from ..engine.flows import use_of
from ..engine.followup import KEPT, STATES, UNKNOWN
from ..engine.ledger import can_confirm
from ..engine.tone import NAMES, RULES
from ..types import (
    DECISIONS,
    DIRECTIONS,
    ISSUE_CERTAINTIES,
    VERDICTS,
    Board,
    Comment,
    Issue,
    LedgerEntry,
    ReasonLabel,
    View,
)
from . import Draft

MAX_PROPOSALS = 3
MAX_QUESTIONS = 3            # 주간·월간 한 번에
MAX_OPTIONS = 6
MESSAGE_MAX = 900
CONTEXT_MAX = 60
LABEL_MAX = 12
TO_MAX = 20                  # 바꿀 것. 판단에게도 가므로 긴 글을 받지 않는다
SAFE_MESSAGE = claims.SAFE_MESSAGE
ACTIONS = ("해지", "줄이기", "끊기", "바꾸기", "상한 정하기", "저축 늘리기", "목표 조정", "경비 청구")
CUTS = ("해지", "줄이기", "끊기", "바꾸기", "상한 정하기")              # 지키고 싶은 지출에는 하지 않는 행동
COOLDOWN_DAYS = dict(zip(DECISIONS, (28, 14, 56), strict=True))      # 수락·보류·거절 뒤 같은 제안을 다시 하지 않는 기간 (초기값)
FOREIGN = re.compile("[぀-ヿ一-鿿]")                 # 일본어·한자
BLAME = ("핑계", "변명", "한심", "낭비벽", "거짓말", "정신 차")
TREND = ("늘고 있", "줄고 있", "증가하고", "감소하고", "증가 추세", "감소 추세", "늘어나는 추세", "점점 늘", "점점 줄")
VAGUE = {"그냥", "ㅇㅇ", "음", "모름", "몰라", "없음", "그냥요", "ㅎㅎ", "ㅋㅋ"}     # 이유가 아닌 말. 판단 구간에 묻지 않고 비운다
NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
ID_KEYS = {"tx", "tx_id", "evidence", "ref", "거래ID", "comment_id", "comment_ids", "question_id", "proposal_id", "issue_id",
           "candidate_id", "context_id", "account_id", "panel_id"}


# ---------------------------------------------------------------- 숫자
def _plain(x):
    """ID 칸을 뺀 것. 거래 ID 에 든 숫자가 금액으로 통과하지 않게 한다."""
    if isinstance(x, dict):
        return {k: _plain(v) for k, v in x.items() if k not in ID_KEYS}
    if isinstance(x, (list, tuple)):
        return [_plain(v) for v in x]
    return x


def allowed_text(board: Board, seen: list) -> str:
    """숫자의 근거: 계산 결과, 구조화된 목표, 이번에 부른 도구 결과(seen).
    유저의 자유 입력은 사실 검증의 근거가 아니다.
    판단 구간이 쓴 글(초안, 판정 이유, 다듬은 맥락)은 근거가 아니다. 지어낸 숫자가 돌아 들어와 통과하지 않게 한다."""
    v = board.view
    told = {c["tx_id"] for c in board.new_comments}
    commented = [[r["금액"], r["날짜"], r["시간"]] for r in v.rows if r["거래ID"] in told]
    contexts = [[c["start"], c["end"]] for c in v.contexts]
    parts = [board.patterns, board.candidates, board.ledger, board.forecast, board.achievement, board.trajectory, board.unknown,
              board.follow_ups, board.tone, v.facts, v.goal, contexts, commented, v.accounts,
             v.proposals, v.reactions, v.cutoff, board.next_feedback, v.ledger, seen]
    return json.dumps(_plain(parts), ensure_ascii=False, default=str)


def grounds(out: dict, args: dict) -> str:
    """도구 결과 중 숫자의 근거가 되는 것. 부르는 쪽이 넣은 숫자는 뺀다 (계산식에 다시 나와도 근거가 아니다)."""
    given = {_bare(n) for n in NUMBER.findall(json.dumps(args, ensure_ascii=False, default=str))}
    return NUMBER.sub(lambda m: " " if _bare(m[0]) in given else m[0], json.dumps(_plain(out), ensure_ascii=False, default=str))


def _bare(number: str) -> str:
    return number.replace(",", "").rstrip(".")


def bad_numbers(text: str, allowed: str) -> list[str]:
    bad = list(verify_response(MONEY.sub(" ", text), [{"status": "ok", "value": {"text": allowed}, "calc": {}, "sources": [], "as_of": None,
                                      "caveats": []}]).get("bad", []))
    # 기존 검사가 건너뛰는 한 자리 금액과 만·억·한글 표기를 원 단위로 대조한다.
    known = {Decimal(_bare(n)) for n in NUMBER.findall(allowed)}
    for m in MONEY.finditer(text):
        value = (Decimal(m["arabic"].replace(",", "")) * SCALES.get(m["scale"], 1)
                 if m["arabic"] else Decimal(_korean_money(m["korean"])))
        if value not in known:
            bad.append(format(value.normalize(), "f"))
    return list(dict.fromkeys(bad))


SCALES = {"십": 10, "백": 100, "천": 1000, "만": 10_000, "억": 100_000_000, "조": 10 ** 12}
MONEY = re.compile(r"(?:(?P<arabic>\d[\d,]*(?:\.\d+)?)\s*(?P<scale>[십백천만억조]?)|"
                   r"(?<![가-힣])(?P<korean>[영공일이삼사오육칠팔구십백천만억조]+))\s*원")


def _korean_money(text: str) -> int:
    digits = dict(zip("영일이삼사오육칠팔구", range(10), strict=True)) | {"공": 0}
    total = section = number = 0
    for char in text:
        if char in digits:
            number = digits[char]
        elif SCALES[char] < 10_000:
            section += (number or 1) * SCALES[char]
            number = 0
        else:
            total += (section + number or 1) * SCALES[char]
            section = number = 0
    return total + section + number


def _own_numbers(d: Draft) -> str:
    """제안의 강도와 목표안은 판단 구간이 고른 값이라 말해도 된다."""
    return json.dumps([[p.get("strength") for p in d.proposals], d.goal_proposal], ensure_ascii=False, default=str)


# ---------------------------------------------------------------- 지키고 싶은 지출·쿨다운
def protected_text(view: View) -> str:
    return " ".join(w for q, a in view.answers if q["kind"] == "fixed" and "지키고" in q["target"]
                    for w in (*(c for c in a["choices"] if c != "모르겠어요"), a["text"]))        # 고른 보기도 글로 쓴 말과 같이 읽는다


def is_protected(target: str, text: str) -> bool:
    """제안 대상의 낱말이 유저가 지키고 싶다고 한 말에 들어 있나. 애매하면 지키는 쪽으로 본다."""
    return any(len(t) >= 2 and t in text for t in re.findall(r"[가-힣A-Za-z0-9]+", target))


def cooling(board: Board, target: str, action: str) -> str | None:
    """쿨다운 중이면 이유. 거절은 그 대상 전체, 수락·보류·아직 답 없음은 같은 행동만.
    수락한 제안은 지키고 있거나 아직 모르는 동안 다시 하지 않는다 (안 지켰을 때만 다시 이야기한다)."""
    view = board.view
    last = {r["proposal_id"]: r for r in view.reactions}
    kept = {f["proposal_id"] for f in board.follow_ups if f["state"] in (KEPT, UNKNOWN)}
    today = dt.date.fromisoformat(view.today)
    for p in reversed(view.proposals):
        if p["target"] != target:
            continue
        r = last.get(p["proposal_id"])
        decision, on = (r["decision"], r["reacted_at"]) if r else ("보류", p["proposed_at"])
        if decision != "거절" and p["action"] != action:
            continue
        if p["proposal_id"] in kept or (today - dt.date.fromisoformat(on[:10])).days < COOLDOWN_DAYS[decision]:
            if decision == "거절":                                   # 대상 전체를 막으므로 그렇게 말한다 (행동만 바꿔 다시 내지 않게)
                return f"{on[:10]}에 거절한 제안이라 '{target}'에는 다른 행동으로도 아직 제안하지 않는다: {target} {p['action']}"
            return f"{on[:10]}에 {decision}한 제안이라 아직 다시 하지 않는다: {target} {p['action']}"
    return None


# ---------------------------------------------------------------- 검사
def check(d: Draft, board: Board) -> list[str]:
    """문제 목록. 비어 있으면 통과."""
    if (bad := shape_problems(d, board)):
        return bad
    if board.own_states:                                            # 나머지는 판단 구간이 정한 상태로 검사한다
        board = with_own_states(d, board)
    return ledger_problems(d, board) + proposal_problems(d, board) + text_problems(d, board)


def shape_problems(d: Draft, board: Board | None = None) -> list[str]:
    """LLM 이 낸 형식이 목록·사전이 아니면 나머지를 볼 수 없다."""
    bad = [f"{k} 은(는) 사전의 목록이어야 한다" for k in ("adopt", "close", "reopen", "verdicts", "proposals", "questions", "contexts", "relabels")
           if not isinstance(getattr(d, k), list) or any(not isinstance(x, dict) for x in getattr(d, k))]
    bad += [f"{k} 은(는) ID 글자의 목록이어야 한다" for k in ("confirm", "addressed")
            if not isinstance(getattr(d, k), list) or any(not isinstance(x, str) for x in getattr(d, k))]
    if not bad:
        bad += ["근거(evidence)는 ID 글자의 목록이어야 한다" for x in (*d.adopt, *d.verdicts)
                if not isinstance(x.get("evidence") or [], list) or any(not isinstance(e, str) for e in x.get("evidence") or [])]
        bad += ["제안 강도(strength)는 사전이어야 한다" for x in d.proposals if not isinstance(x.get("strength") or {}, dict)]
        bad += ["질문 보기(options)는 글자의 목록이어야 한다" for x in d.questions
                if not isinstance(x.get("options") or [], list) or any(not isinstance(o, str) for o in x.get("options") or [])]
        bad += ["ID 는 글자여야 한다" for x in (*d.adopt, *d.close, *d.reopen, *d.verdicts, *d.proposals, *d.contexts)
                for k in ("candidate_id", "issue_id", "ref") if not isinstance(x.get(k) or "", str)]
    if d.goal_proposal is not None and not isinstance(d.goal_proposal, dict):
        bad.append("목표안은 사전이어야 한다")
    if board is not None and board.own_states and not bad:
        bad += state_problems(d, board)
    if not isinstance(d.message, str):
        bad.append("메시지는 글자여야 한다")
    return bad


def ledger_problems(d: Draft, board: Board) -> list[str]:
    """쟁점·판정·맥락 (멀티에서는 판단이 고칠 것)."""
    view, bad = board.view, []
    known = {i["issue_id"]: i for i in view.issues}
    open_ids = board.open_ids()
    candidates = {c["candidate_id"]: c for c in board.candidates}
    ids, said = view.known_ids(), view.said_ids()
    # 해결된 쟁점은 다시 늘면 계산 코드가 같은 ID 로 되살린다. 새로 만들지 않는다
    taken = {(i["type"], i["target"]) for i in view.issues
             if (last := view.status_of(i["issue_id"])) is None or last["status"] != "종료"}

    new_issues: dict[str, dict] = {}
    for x in d.adopt:
        if x.get("candidate_id") is not None and x["candidate_id"] not in candidates:
            bad.append(f"모르는 쟁점 후보 {x['candidate_id']}")
            continue
        c = candidates.get(x.get("candidate_id"), x)
        kind, target = str(c.get("type") or "").strip(), str(c.get("target") or "").strip()
        if not kind or not target:
            bad.append("새 쟁점에 유형이나 대상이 없다")
        if (kind, target) in taken:
            bad.append(f"이미 있는 쟁점이다: {kind} {target}")
        taken.add((kind, target))
        if x.get("certainty") not in ISSUE_CERTAINTIES:
            bad.append(f"새 쟁점의 확정 여부는 {', '.join(ISSUE_CERTAINTIES)} 중 하나")
        if x.get("certainty") == "확정":
            if board.kind == "onboarding":
                bad.append("온보딩 쟁점은 모두 잠정이다")
            elif not can_confirm({"type": kind, "target": target}, view):                  # type: ignore[typeddict-item]
                bad.append(f"아직 확정할 근거가 없다: {target} (이유를 단 코멘트 3건이나 질문 답이 있어야 한다)")
        if not c.get("evidence") or not set(c["evidence"]) <= ids:
            bad.append("새 쟁점의 근거가 없거나 모르는 ID 다")
        if x.get("candidate_id") in candidates:
            new_issues[x["candidate_id"]] = {"issue_id": x["candidate_id"], "type": kind, "target": target,
                                             "certainty": x.get("certainty")}
    for iid in d.confirm:
        if iid not in open_ids:
            bad.append(f"확정할 수 없는 쟁점 {iid}")
        elif not can_confirm(known[iid], view):
            bad.append(f"아직 확정할 근거가 없다: {iid} (이유를 단 코멘트 3건이나 질문 답이 있어야 한다)")
    monthly_solved = ({i["issue_id"] for i in view.issues
                       if (last := view.status_of(i["issue_id"])) is not None
                       and last["status"] == "해결" and last["feedback_at"].startswith(view.today[:7])}
                      if board.kind == "monthly" else set())
    solved_now = {e["issue_id"] for e in board.ledger if e["status"] == "해결"} | monthly_solved
    last_rx = {r["proposal_id"]: r["decision"] for r in view.reactions}
    accepted_issues = {p["issue_id"] for p in view.proposals if last_rx.get(p["proposal_id"]) == "수락"}
    protected_solved = solved_now & accepted_issues
    closable = open_ids | monthly_solved
    for x in d.close:
        # 계산 코드가 해결이라고 한 것도 종료로 바꿀 수 있다: 방학·연말처럼 상황이 끝나 줄어든 것을 성과로 세지 않으려고
        # 단, 수락한 제안이 있어 성과로 해결된 쟁점은 종료로 덮어쓸 수 없다.
        iid = x.get("issue_id")
        if iid not in closable:
            bad.append(f"종료할 수 없는 쟁점 {iid}")
        elif iid in protected_solved:
            bad.append(f"수락한 제안을 지켜 해결된 쟁점은 종료로 덮어쓸 수 없다: {iid}")
        if not str(x.get("reason") or "").strip():
            bad.append("종료 이유가 없다")
    closing_ids = {x.get("issue_id") for x in d.close}
    for x in d.reopen:
        iid = x.get("issue_id")
        last = view.status_of(iid) if iid in known else None
        if board.kind != "monthly":
            bad.append(f"월간에만 종료 쟁점을 다시 열 수 있다: {iid}")
        elif iid not in known or iid in open_ids or last is None or last["status"] != "종료" or iid in closing_ids:
            bad.append(f"다시 열 수 없는 쟁점 {iid}")
        if not str(x.get("reason") or "").strip():
            bad.append("다시 여는 이유가 없다")
    verdict_heads = {**known, **new_issues}
    for x in d.verdicts:
        iid = x.get("issue_id")
        if iid not in verdict_heads:
            bad.append(f"모르는 쟁점의 이유 판정 {iid}")
        if x.get("verdict") not in VERDICTS or not 0 < len(str(x.get("reason") or "").strip()) <= LABEL_MAX:
            bad.append(f"이유 판정은 {', '.join(VERDICTS)} 중 하나이고 이유는 이유 이름({LABEL_MAX}자까지)이어야 한다: {str(x.get('reason') or '')[:30]}")
        if not set(x.get("evidence") or []) & said or not set(x["evidence"]) <= ids:
            bad.append("이유 판정에는 코멘트나 답의 ID 가 있어야 한다")
        elif iid in verdict_heads and (names := reason_names(verdict_heads[iid], view)) and str(x.get("reason")).strip() not in names:   # type: ignore[arg-type]
            bad.append(f"판정의 이유는 그 쟁점의 의도 이름({', '.join(sorted(names))}) 중 하나여야 한다: {str(x.get('reason') or '')[:LABEL_MAX]}")
        elif iid in verdict_heads and not about(verdict_heads[iid], x["evidence"], view):                                                  # type: ignore[arg-type]
            bad.append(f"판정의 근거가 그 쟁점의 지출에 단 코멘트가 아니다: {iid} {str(x.get('reason') or '')[:LABEL_MAX]}")
    seen = [(x.get("issue_id"), x.get("reason")) for x in d.verdicts]
    if len(seen) != len(set(seen)):
        bad.append("같은 쟁점·이유의 판정이 두 번 있다")
    if not all(good_context(x, said) for x in d.contexts):
        bad.append(f"맥락은 코멘트에 근거해야 한다 (코멘트나 답의 ID, 한국어 {CONTEXT_MAX}자까지, 시작 날짜)")
    return bad


# ---------------------------------------------------------------- 상태를 스스로 정하는 조건 (docs/12 §4.2 ①)
def state_problems(d: Draft, board: Board) -> list[str]:
    """열린 쟁점마다 상태 하나, 수락한 제안마다 이행 하나, 말투 단계. 형식만 보고 맞는지는 채점에서 본다."""
    bad: list[str] = []
    if any(not isinstance(x, list) or any(not isinstance(i, dict) for i in x) for x in (d.states, d.kept)):
        return ["states 와 kept 는 사전의 목록이어야 한다"]
    need = {i["issue_id"] for i in board.view.open_issues()}
    got = [x.get("issue_id") for x in d.states]                                               # type: ignore[union-attr]
    if len(got) != len(set(map(str, got))) or need - set(map(str, got)):
        bad.append(f"열린 쟁점마다 상태가 하나씩 있어야 한다: {', '.join(sorted(need))}")
    for x in d.states:                                                                         # type: ignore[union-attr]
        iid, status, direction = x.get("issue_id"), x.get("status"), x.get("direction")
        if iid not in board.readings:
            bad.append(f"상태를 정할 수 없는 쟁점 {iid}")
        elif status not in ("유지", "해결") or (iid not in need and status != "유지"):
            bad.append(f"{iid}: 상태는 유지 또는 해결이고, 해결했던 쟁점은 다시 늘었을 때만 유지로 적는다")
        elif (status == "유지") != (direction in DIRECTIONS):
            bad.append(f"{iid}: 유지면 방향은 {', '.join(DIRECTIONS)} 중 하나이고 해결이면 비운다")
    want = {f["proposal_id"] for f in board.follow_ups}
    ids = [str(x.get("proposal_id")) for x in d.kept]                                          # type: ignore[union-attr]
    if set(ids) != want or len(ids) != len(set(ids)) or any(x.get("state") not in STATES for x in d.kept):  # type: ignore[union-attr]
        bad.append(f"수락한 제안({', '.join(sorted(want)) or '없음'})마다 {', '.join(STATES)} 중 하나")
    if isinstance(d.tone_level, bool) or d.tone_level not in NAMES:
        bad.append("말투 단계(tone_level)는 1~3")
    return bad


def with_own_states(d: Draft, board: Board) -> Board:
    """판단 구간이 정한 상태로 바꾼 작업판. 값은 계산 코드의 것이다. 계산 코드의 이행 계산식은 보여 준 적이 없어 뺀다."""
    entries = [LedgerEntry(issue_id=x["issue_id"], feedback_at=board.view.cutoff, status=x["status"],
                           direction=x["direction"] if x["status"] == "유지" else None, close_reason=None,
                           **{k: board.readings[x["issue_id"]][k] for k in ("value", "base")}) for x in d.states or []]  # type: ignore[typeddict-item]
    state = {x["proposal_id"]: x["state"] for x in d.kept or []}
    n = d.tone_level or 1
    return dataclasses.replace(board, ledger=entries, follow_ups=[{**f, "state": state[f["proposal_id"]], "calc": ""} for f in board.follow_ups],
                               tone={"level": n, "name": NAMES[n], "rule": RULES[n], "why": [], "recent": []})


def reason_names(issue: Issue, view: View) -> set[str]:
    """그 쟁점에서 판정할 수 있는 이유 이름. 아직 코멘트가 없으면 비어 있다 (그때는 유저가 답에서 말한 이유를 판정한다)."""
    use, sep, reason = issue["target"].partition(SEP)
    if sep:
        return {reason}
    return {t.partition(SEP)[2] for t in reason_targets(view) if t.partition(SEP)[0] == use}


def about(issue: Issue, evidence: list[str], view: View) -> bool:
    """근거로 든 코멘트 중 그 쟁점의 지출에 단 것이 있나. 코멘트 없이 답만 들었으면 따지지 않는다."""
    tx = {c["comment_id"]: c["tx_id"] for c in view.comments}
    mine = {tx[e] for e in evidence if e in tx}
    use = issue["target"].partition(SEP)[0]
    return not mine or any(r["거래ID"] in mine and (use_of(r) == use or r["내용"] in issue["target"]) for r in view.rows)


def good_context(x: dict, said: set[str]) -> bool:
    text = str(x.get("text") or "").strip()
    return (isinstance(x.get("ref"), str) and x["ref"] in said and 0 < len(text) <= CONTEXT_MAX and not FOREIGN.search(text)
            and _is_date(x.get("start")) and (x.get("end") is None or _is_date(x["end"])))


def _is_date(x) -> bool:
    try:
        dt.date.fromisoformat(str(x)[:10])
    except ValueError:
        return False
    return True


def _strength(p: dict) -> bool:
    s, a = p.get("strength") or {}, p["action"]

    def num(key: str, top: float = 10 ** 12) -> bool:
        return isinstance(s.get(key), (int, float)) and not isinstance(s[key], bool) and 0 < s[key] <= top
    if a == "줄이기":
        return num("per_week", 21)
    if a in ("상한 정하기", "저축 늘리기"):
        return num("amount")
    if a == "목표 조정":
        return (num("amount") or s.get("amount") is None) and (_is_date(s.get("deadline")) or s.get("deadline") is None) and bool(s)
    return a != "바꾸기" or 0 < len(str(s.get("to") or "").strip()) <= TO_MAX


def reason_targets(view: View) -> set[str]:
    """코멘트에서 나온 "용도 · 이유"."""
    use = {r["거래ID"]: use_of(r) for r in view.rows}
    names = [(use.get(c["tx_id"]), (view.labels.get(c["comment_id"]) or {}).get("reason")) for c in view.comments]
    return {f"{u}{SEP}{n}" for u, n in names if u and n}


def targets_of(issue: Issue, view: View) -> list[str]:
    """그 쟁점의 제안이 가리킬 수 있는 것: 쟁점의 대상과, 코멘트에서 나온 그 용도의 의도. 답으로만 말한 이유는 거래에서 가를 수 없어 안 된다."""
    use, _, reason = issue["target"].partition(SEP)
    return [issue["target"], *([] if reason else sorted(t for t in reason_targets(view) if t.startswith(use + SEP)))]


def proposal_problems(d: Draft, board: Board) -> list[str]:
    view, bad = board.view, []
    known = {i["issue_id"]: i for i in view.issues}
    cands = {c["candidate_id"]: c for c in board.candidates}
    new_live = {x["candidate_id"]: cands[x["candidate_id"]] for x in d.adopt
                if isinstance(x, dict) and x.get("candidate_id") in cands and x.get("certainty") == "확정"}
    reopened = {x.get("issue_id") for x in d.reopen if isinstance(x, dict) and x.get("issue_id") in known}
    done = {e["issue_id"] for e in board.ledger if e["status"] in ("해결", "종료")}
    live = (board.open_ids() - done - {x.get("issue_id") for x in d.close}) | set(new_live) | reopened
    confirmed = {iid for iid, i in known.items() if i["certainty"] == "확정"} | set(d.confirm) | set(new_live)
    heads = {**known, **new_live}
    keep, shops = protected_text(view), {r["내용"] for r in view.rows}
    real = shops | {use_of(r) for r in view.rows} | reason_targets(view)
    eff_verdicts = {(v["issue_id"], v["reason"]): v["verdict"] for _, v in view.verdicts}
    for v in d.verdicts:
        if isinstance(v, dict) and v.get("issue_id") and v.get("reason") and v.get("verdict") in VERDICTS:
            eff_verdicts[(v["issue_id"], str(v["reason"]).strip())] = v["verdict"]
    for x in d.proposals:
        target, action = str(x.get("target") or ""), x.get("action")
        if x.get("issue_id") not in live:
            bad.append(f"열려 있지 않은 쟁점에 대한 제안 {x.get('issue_id')}")
        elif x["issue_id"] not in confirmed:
            bad.append(f"잠정 쟁점에는 제안하지 않는다 {x['issue_id']}")
        if action not in ACTIONS:
            bad.append(f"제안 행동은 {', '.join(ACTIONS)} 중 하나")
            continue
        if not target or not str(x.get("text") or "").strip():
            bad.append("제안에 대상이나 문장이 없다")
        if not _strength(x):
            bad.append(f"제안 강도가 없거나 틀렸다: {target} {action}")
        if why := proposal_limits.problem(view, x):
            bad.append(why)
        if action == "해지" and target not in shops:
            bad.append(f"해지 대상은 내역에 있는 이름이어야 한다: {target}")
        elif action in (*CUTS, "경비 청구") and target and target not in real and target != heads.get(x.get("issue_id"), {}).get("target"):   # type: ignore[union-attr,call-overload]
            can = targets_of(heads[x["issue_id"]], view) if x.get("issue_id") in heads else []   # type: ignore[arg-type]
            bad.append(f"제안 대상은 쟁점의 대상이거나 실제로 있는 용도·가맹점·이유여야 한다: {target}" + (f" (고를 수 있는 것: {', '.join(can)})" if can else ""))
        if action in CUTS and is_protected(target, keep):
            bad.append(f"지키고 싶은 지출이라 제안하지 않는다: {target}")
        head = heads.get(x.get("issue_id"))
        if head is not None and (target in real or action not in (*CUTS, "경비 청구")):
            allowed = set(targets_of(head, view))
            allowed |= {r["내용"] for r in view.rows if use_of(r) == head["target"]}
            if action in ("저축 늘리기", "목표 조정"):
                allowed |= {"목표"} | ({view.goal["name"], view.goal["name"] + " 목표"} if view.goal else set())
            if target not in allowed:
                bad.append("제안 대상은 연결된 쟁점의 용도·가맹점·이유나 실제로 있는 목표여야 한다")
        if action in CUTS and SEP in target:
            _, _, rname = target.partition(SEP)
            if eff_verdicts.get((x.get("issue_id"), rname.strip())) == "인정":
                bad.append(f"정당한 이유(인정)로 판정된 지출에는 감축 제안을 하지 않는다: {target} {action}")
        if (why := cooling(board, target, action)):
            bad.append(why)
    if len(d.proposals) > MAX_PROPOSALS:
        bad.append(f"제안은 {MAX_PROPOSALS}개까지")
    if len({(x.get("target"), x.get("action")) for x in d.proposals}) != len(d.proposals):
        bad.append("같은 제안이 두 번 있다")
    return bad


def text_problems(d: Draft, board: Board) -> list[str]:
    """질문과 유저에게 보이는 글."""
    bad = []
    if len(d.questions) > MAX_QUESTIONS:
        bad.append(f"질문은 {MAX_QUESTIONS}개까지")
    if any(not str(q.get("text") or "").strip() or not str(q.get("target") or "").strip() or len(q.get("options") or []) > MAX_OPTIONS
           for q in d.questions):
        bad.append(f"질문에는 대상과 문장이 있어야 하고 보기는 {MAX_OPTIONS}개까지")
    if not d.message.strip():
        bad.append("메시지가 없다")
    if len(d.message) > MESSAGE_MAX:
        bad.append(f"메시지는 {MESSAGE_MAX}자까지")
    try:
        rendered, _, selected_claims = claims.render(d.message, board) if d.message.strip() else ("", [], [])
        closed = {"ledger." + str(x.get("issue_id")) for x in d.close}
        if any(f["source_ref"] in closed for f in selected_claims):
            bad.append("이번에 종료하는 쟁점의 이전 상태를 메시지로 인용할 수 없다")
        if len(rendered) > MESSAGE_MAX:
            bad.append(f"금액 근거를 채운 메시지는 {MESSAGE_MAX}자까지")
    except ValueError as e:
        bad.append(str(e))
    accepted = {f["proposal_id"] for f in board.follow_ups}
    if set(d.addressed) - accepted:
        bad.append("짚었다고 한 것이 수락한 제안이 아니다")
    other = "\n".join([*[str(p.get("text") or "") for p in d.proposals],
                       *[" ".join([str(q.get("text") or ""), *(q.get("options") or [])]) for q in d.questions],
                       *[str(x.get("reason") or "") for x in (*d.close, *d.reopen)]])
    if money.contains_amount(other) or "[[money:" in other:
        bad.append("제안·질문·종료 이유에는 금액 문장을 직접 쓰지 않는다. 금액은 계산 카드나 메시지의 근거 ID로 보인다")
    shown = "\n".join([claims.REF.sub("", money.REF.sub("", d.message)), other])
    if FOREIGN.search(shown):
        bad.append("유저에게 보이는 글은 한국어로만 쓴다 (일본어·한자 금지)")
    if (words := [w for w in BLAME if w in shown]):
        bad.append(f"비난하는 말을 쓰지 않는다: {', '.join(words)}")
    if board.kind == "onboarding" and (words := [w for w in TREND if w in shown]):
        bad.append(f"3개월로 추세를 말하지 않는다: {', '.join(words)}")
    if (nums := bad_numbers(shown, allowed_text(board, d.seen) + _own_numbers(d))):
        bad.append(f"작업판과 도구 결과에 없는 숫자: {', '.join(nums)}")
    if board.kind == "onboarding" and d.goal_proposal is not None:
        g = d.goal_proposal
        if not str(g.get("name") or "").strip() or not isinstance(g.get("amount"), int) or isinstance(g["amount"], bool) or g["amount"] <= 0:
            bad.append("목표안에는 이름과 금액(정수)이 있어야 한다")
        if not _is_date(g.get("deadline")) or str(g["deadline"])[:10] <= board.view.today:
            bad.append("목표안의 시점은 오늘보다 뒤의 날짜여야 한다")
    return bad


def trim(d: Draft, board: Board) -> Draft:
    """되돌려도 통과하지 못했을 때: 쟁점·판정이 멀쩡하면 살리고, 문제 있는 제안과 글만 뺀다. 쟁점·판정까지 틀렸으면 safe()."""
    if shape_problems(d, board):
        return safe(d)
    seen = with_own_states(d, board) if board.own_states else board
    if ledger_problems(d, seen):
        return safe(d)
    keep: list[dict] = []
    for p in d.proposals:
        if not proposal_problems(dataclasses.replace(d, proposals=[*keep, p]), seen):
            keep.append(p)
    cut_ = [p for p in d.proposals if p not in keep]
    out = dataclasses.replace(d, proposals=keep)
    gone = [w for p in cut_ for w in re.findall(r"[가-힣A-Za-z0-9]{2,}", str(p.get("target") or ""))]
    out.addressed = [x for x in out.addressed if x in {f["proposal_id"] for f in seen.follow_ups}]
    if text_problems(dataclasses.replace(out, message=SAFE_MESSAGE), seen):           # 질문이나 제안의 글에 문제가 있다
        out = dataclasses.replace(out, questions=[], proposals=[p for p in keep if not text_problems(
            dataclasses.replace(out, message=SAFE_MESSAGE, questions=[], proposals=[p]), seen)])
    if text_problems(out, seen) or any(w in out.message for w in gone):               # 뺀 제안을 글에서 말하고 있으면 글도 바꾼다
        out = dataclasses.replace(out, message=SAFE_MESSAGE)
    if check(out, board) or out.message == SAFE_MESSAGE and not any((out.adopt, out.confirm, out.close, out.reopen, out.verdicts, out.proposals, out.states)):
        return safe(d)                                                                # 남길 판단이 없으면 고정 문구다
    out.meta = {**d.meta, "trimmed": [*(f"{p.get('target')} {p.get('action')}" for p in d.proposals if p not in out.proposals),
                                      *(["질문"] if d.questions and not out.questions else []), *(["메시지"] if out.message == SAFE_MESSAGE else [])]}
    return out


def safe(d: Draft) -> Draft:
    """되돌려도 통과하지 못했을 때: 판단을 모두 버리고 고정 문구만 낸다. 장부는 계산 코드의 상태로 남는다."""
    return Draft(message=SAFE_MESSAGE, meta={**d.meta, "safe": True})


# ---------------------------------------------------------------- 되돌리지 않고 다듬는 것 (질문·확인 문장·이유)
def _clean(text: str) -> bool:
    return not FOREIGN.search(text) and not any(w in text for w in (*BLAME, *TREND))


def _texts(x) -> list[str]:
    return [str(o).strip() for o in x if str(o).strip()] if isinstance(x, list) else []


def clean_questions(items: list[dict], drafts: list[dict]) -> list[dict]:
    """물을 항목마다 질문 하나. 판단 구간이 빠뜨리거나 형식이 틀리면 기본 문장으로 채운다. 항목에 없는 질문은 버린다."""
    by: dict = {}
    for x in drafts if isinstance(drafts, list) else []:
        if isinstance(x, dict):
            by.setdefault(str(x.get("target")), x)
    out = []
    for i in items:
        x = by.get(i["target"], {})
        text = claims.question_text(i["target"])
        options = [o for o in dict.fromkeys(_texts(x.get("options"))) if _clean(o) and not money.contains_amount(o) and "[[money:" not in o][:MAX_OPTIONS]
        out.append({"target": i["target"], "text": text, "options": claims.options(options), "multi": True})
    return out


def clean_statements(drafts: list[dict], view: View) -> list[dict]:
    """위험한 확인 초안은 빼고, 남은 대상도 모델의 주장을 복사하지 않고 확인 템플릿으로 보인다."""
    allowed = json.dumps(_plain([view.facts, view.accounts, view.goal]), ensure_ascii=False, default=str)
    out = []
    for x in drafts if isinstance(drafts, list) else []:
        text = str(x.get("text") or "").strip() if isinstance(x, dict) else ""
        if text and _clean(text) and not money.contains_amount(text) and "[[money:" not in text and not bad_numbers(text, allowed):
            target = claims.question_target(str(x.get("target") or "확인"), view)
            out.append({"target": target, "text": f"{json.dumps(target, ensure_ascii=False)} 지출은 사유를 확인하며 살펴볼게요. 괜찮을까요?"})
    return out


def grouped(groups, view: View, comments: list[Comment], known: dict[str, list[dict]]) -> list[dict]:
    """의도 묶음 → 코멘트마다 이유 이름. 번호는 그 용도의 의도이고, 새 이름은 known 에 더한다. 용도가 다르거나 없는 번호면 버린다."""
    rows = {r["거래ID"]: r for r in view.rows}
    mine = {c["comment_id"]: (use_of(rows[c["tx_id"]]), c["text"]) for c in comments if c["tx_id"] in rows}
    out = []
    for g in groups if isinstance(groups, list) else []:
        if not isinstance(g, dict) or not isinstance(g.get("comment_ids"), list):
            continue
        use = str(g.get("use"))
        have = known.get(use, [])
        ids = [i for i in g["comment_ids"] if isinstance(i, str) and i in mine and mine[i][0] == use]
        name = next((x["name"] for x in have if x["n"] == g["n"]), None) if isinstance(g.get("n"), int) and not isinstance(g["n"], bool) else None
        if name is None and g.get("n") is None:
            name = " ".join(str(g.get("name") or "").split()) or None
        if not ids or name is None or len(name) > LABEL_MAX or FOREIGN.search(name) or name in VAGUE or LABEL_COMMAND.search(name):
            continue
        if all(x["name"] != name for x in have):
            known.setdefault(use, []).append({"n": len(have) + 1, "name": name, "examples": [mine[i][1] for i in ids][:3]})
        out += [{"comment_id": i, "purpose": None, "reason": name} for i in ids]
    return out


def clean_labels(comments: list[Comment], drafts: list[dict]) -> list[ReasonLabel]:
    """코멘트마다 이유 하나. 모호한 말은 코드가 비우고, 너무 길거나 빠진 것도 비운다."""
    got: dict = {}
    for x in drafts if isinstance(drafts, list) else []:
        if isinstance(x, dict):
            got[x.get("comment_id")] = x

    def short(v) -> str | None:
        v = " ".join(str(v or "").split())
        return v if v and len(v) <= LABEL_MAX and not FOREIGN.search(v) and v not in VAGUE and not LABEL_COMMAND.search(v) else None
    out = []
    for c in comments:
        x = {} if c["text"].strip(" .!?~") in VAGUE else got.get(c["comment_id"], {})
        out.append(ReasonLabel(comment_id=c["comment_id"], purpose=short(x.get("purpose")), reason=short(x.get("reason"))))
    return out
