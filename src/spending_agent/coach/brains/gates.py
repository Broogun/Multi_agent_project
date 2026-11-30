"""공통 게이트: 판단 구간이 낸 것(Draft)을 검사한다. 싱글·멀티가 같은 게이트를 지난다 (docs/12 §3.1).

B1 에는 장부가 깨지지 않게 하는 검사만 있다. 숫자 검증·보호 지출·쿨다운·부족분 검산·이유 근거는 B4~B5 에서 더한다.
"""
from __future__ import annotations

from ..types import ISSUE_CERTAINTIES, VERDICTS, Board
from . import Draft

MAX_PROPOSALS = 3
MAX_QUESTIONS = 3            # 주간·월간 한 번에
SAFE_MESSAGE = "이번 점검은 확인된 내용만 보여 드려요. 나머지는 다음에 다시 살펴볼게요."


def check(d: Draft, board: Board) -> list[str]:
    """문제 목록. 비어 있으면 통과."""
    view, bad = board.view, []
    known = {i["issue_id"]: i for i in view.issues}
    open_ids = {i["issue_id"] for i in view.open_issues()}
    done = {e["issue_id"] for e in board.ledger if e["status"] in ("해결", "종료")}
    candidates = {c["candidate_id"]: c for c in board.candidates}
    ids, said = view.known_ids(), view.said_ids()
    closing = {x.get("issue_id") for x in d.close}
    # 해결된 쟁점은 다시 늘면 계산 코드가 같은 ID 로 되살린다. 새로 만들지 않는다
    taken = {(i["type"], i["target"]) for i in view.issues
             if (last := view.status_of(i["issue_id"])) is None or last["status"] != "종료"}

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
        if board.kind == "onboarding" and x.get("certainty") == "확정":
            bad.append("온보딩 쟁점은 모두 잠정이다")
        if not c.get("evidence") or not set(c["evidence"]) <= ids:
            bad.append("새 쟁점의 근거가 없거나 모르는 ID 다")
    for iid in d.confirm:
        if iid not in open_ids:
            bad.append(f"확정할 수 없는 쟁점 {iid}")
    for x in d.close:
        # 계산 코드가 해결이라고 한 것도 종료로 바꿀 수 있다: 방학·연말처럼 상황이 끝나 줄어든 것을 성과로 세지 않으려고
        if x.get("issue_id") not in open_ids:
            bad.append(f"종료할 수 없는 쟁점 {x.get('issue_id')}")
        if not str(x.get("reason") or "").strip():
            bad.append("종료 이유가 없다")
    for x in d.verdicts:
        if x.get("issue_id") not in known:
            bad.append(f"모르는 쟁점의 이유 판정 {x.get('issue_id')}")
        if x.get("verdict") not in VERDICTS:
            bad.append(f"이유 판정은 {', '.join(VERDICTS)} 중 하나")
        if not set(x.get("evidence") or []) & said or not set(x["evidence"]) <= ids:
            bad.append("이유 판정에는 코멘트나 답의 ID 가 있어야 한다")
    for x in d.contexts:
        if x.get("ref") not in {c["comment_id"] for c in view.comments} or not str(x.get("text") or "").strip():
            bad.append("맥락은 코멘트에 근거해야 한다")
    confirmed = {iid for iid, i in known.items() if i["certainty"] == "확정"} | set(d.confirm)
    for x in d.proposals:
        if x.get("issue_id") not in open_ids - done - closing:
            bad.append(f"열려 있지 않은 쟁점에 대한 제안 {x.get('issue_id')}")
        elif x["issue_id"] not in confirmed:
            bad.append(f"잠정 쟁점에는 제안하지 않는다 {x['issue_id']}")
    if len(d.proposals) > MAX_PROPOSALS:
        bad.append(f"제안은 {MAX_PROPOSALS}개까지")
    if len(d.questions) > MAX_QUESTIONS:
        bad.append(f"질문은 {MAX_QUESTIONS}개까지")
    if not isinstance(d.message, str) or not d.message.strip():
        bad.append("메시지가 없다")
    return bad


def safe(d: Draft) -> Draft:
    """되돌려도 통과하지 못했을 때: 판단을 모두 버리고 고정 문구만 낸다. 장부는 계산 코드의 상태로 남는다."""
    return Draft(message=SAFE_MESSAGE, meta={**d.meta, "safe": True})
