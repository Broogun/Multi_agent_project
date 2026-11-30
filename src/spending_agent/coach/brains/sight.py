"""역할마다 보이는 것. 정보 차단은 프롬프트가 아니라 여기서 한다 (docs/12 §3.1).

    유저 이해(reader)   코멘트·답 원문과 그 거래의 시간·가맹점. 금액·이행·반복 횟수·목표 부족분은 못 본다
    판단(judge)         거래·이행·반복 횟수·부족분. 유저의 원문은 못 본다 (이유 이름·횟수·ID 만)
    코치(coach)         원문과 판정 결과. 거래·반복 횟수는 못 보고 판정을 바꾸지 못한다
    싱글(single)        전부

이유 이름과 맥락은 유저 이해가 짧게 다듬은 것이라 판단이 봐도 된다. 온보딩 보기 중 유저가 고른 것도 이름으로 본다.
"""
from __future__ import annotations

import dataclasses

from ..engine.ledger import can_confirm
from ..engine.tone import NAMES, RULES
from ..types import Board, Comment, LedgerEntry, View
from . import gates

SINGLE, READER, JUDGE, COACH = "single", "reader", "judge", "coach"


# ---------------------------------------------------------------- 유저의 말
def comments(view: View, items, amount: bool) -> list[dict]:
    """코멘트 원문과 그 거래."""
    rows, out = {r["거래ID"]: r for r in view.rows}, []
    for c in items:
        r = rows.get(c["tx_id"])
        if r is None:
            continue
        x = {"comment_id": c["comment_id"], "text": c["text"], "date": r["날짜"], "time": r["시간"], "shop": r["내용"],
             "use": r["소분류"] or r["대분류"], "reason": (view.labels.get(c["comment_id"]) or {}).get("reason")}
        out.append({**x, "amount": -r["금액"]} if amount else x)
    return out


def answers(view: View) -> list[dict]:
    """질문과 답 원문."""
    return [{"question_id": q["question_id"], "kind": q["kind"], "target": q["target"], "question": q["text"], "choices": a["choices"],
             "text": a["text"]} for q, a in view.answers]


def answer_names(view: View) -> list[dict]:
    """답 중 고른 보기 이름만 (직접 쓴 글은 뺀다)."""
    return [{"question_id": q["question_id"], "target": q["target"], "choices": a["choices"], "wrote_more": bool(a["text"])}
            for q, a in view.answers if q["kind"] in ("reason", "weekly", "confirm")]


def contexts(view: View, names_only: bool) -> list[dict]:
    """생활 맥락. names_only 면 코멘트·답에서 짧게 다듬은 것과 코드가 만든 것만 (유저가 쓴 글 그대로는 뺀다)."""
    return [{"text": c["text"], "start": c["start"], "end": c["end"], "certainty": c["certainty"], "ref": c["ref"]}
            for c in view.contexts if not names_only or c["source"] in ("comment", "code")]


# ---------------------------------------------------------------- 행동
def facts(view: View, cashflow: bool = True) -> dict | None:
    f = view.facts
    if not f or not f.get("period"):
        return None
    cut = lambda xs, drop: [{k: v for k, v in x.items() if k not in drop} for x in xs]
    out = {"period": f["period"], "fixed": cut(f["fixed"], ("tx", "key", "months")), "habits": cut(f["habits"], ("tx",)),
           "occasional": cut(f["occasional"], ("tx",)), "one_off": cut(f["one_off"], ("tx",))}
    return {**out, "cashflow": f["cashflow"]} if cashflow else out


def patterns(board: Board) -> list[dict]:
    """용도별 금액과 이유별 횟수. 이유마다 코멘트 ID 를 붙인다 (판정의 근거)."""
    last = {c["tx_id"]: c["comment_id"] for c in board.view.comments}
    return [{**p, "reasons": [{"reason": r["reason"], "count": r["count"], "amount": r["amount"],
                               "comment_ids": [last[t] for t in r["tx"] if t in last]} for r in p["reasons"]]}
            for p in board.patterns]


def issues(board: Board) -> list[dict]:
    """열린 쟁점과 이번에 되살아난 쟁점: 지난 상태와 이번에 계산한 값."""
    v, keep = board.view, gates.protected_text(board.view)
    now = {e["issue_id"]: e for e in board.ledger}
    open_ids = board.open_ids()
    out = []
    for i in v.issues:
        if i["issue_id"] not in open_ids:
            continue
        before, e = v.status_of(i["issue_id"]), now.get(i["issue_id"])
        out.append({"issue_id": i["issue_id"], "type": i["type"], "target": i["target"], "certainty": i["certainty"],
                    "can_confirm": can_confirm(i, v), "found_on": i["found_at"][:10], "protected": gates.is_protected(i["target"], keep),
                    "before": before["status"] if before else None,
                    "now": {k: e[k] for k in ("status", "direction", "value", "base")} if e else None})
    return out


def candidates(board: Board, only: set[str] | None = None) -> list[dict]:
    v, keep = board.view, gates.protected_text(board.view)
    drop = ("evidence",)
    return [{**{k: x for k, x in c.items() if k not in drop}, "can_confirm": can_confirm(c, v),                # type: ignore[arg-type]
             "protected": gates.is_protected(c["target"], keep)}
            for c in board.candidates if only is None or c["candidate_id"] in only]


def verdicts(view: View) -> list[dict]:
    """지난 판정 (쟁점·이유마다 마지막 것)."""
    last = {(v["issue_id"], v["reason"]): {"issue_id": v["issue_id"], "reason": v["reason"], "verdict": v["verdict"], "on": at[:10]}
            for at, v in view.verdicts}
    return list(last.values())


def proposals(view: View) -> list[dict]:
    got = {r["proposal_id"]: r for r in view.reactions}
    return [{**{k: p[k] for k in ("proposal_id", "issue_id", "target", "action", "strength")}, "on": p["proposed_at"][:10],       # type: ignore[literal-required]
             "decision": got[p["proposal_id"]]["decision"] if p["proposal_id"] in got else None} for p in view.proposals]


def resting(board: Board) -> list[str]:
    """쿨다운이라 아직 다시 하지 않는 제안."""
    out = [gates.cooling(board, p["target"], p["action"]) for p in board.view.proposals]
    return list(dict.fromkeys(x for x in out if x))


# ---------------------------------------------------------------- 역할
def _base(board: Board) -> dict:
    v = board.view
    return {"kind": board.kind, "today": v.today, "next_feedback": board.next_feedback}


def for_reader(board: Board, fresh_comments: list[Comment], blind: bool = True) -> dict:
    """유저 이해: 새로 한 말을 이유 이름과 맥락으로 다듬는다."""
    v = board.view
    out = {**_base(board), "comments": comments(v, fresh_comments, amount=not blind), "answers": answers(v),
           "contexts": contexts(v, names_only=blind), "known_reasons": known_reasons(v),         # 판단이 보는 것과 같게: 안 다듬은 답을 알 수 있다
           "issues": [{"issue_id": i["issue_id"], "target": i["target"]} for i in v.open_issues()]}
    return out if blind else {**out, **_behavior(board), **_goal(board)}


def for_judge(board: Board, blind: bool = True) -> dict:
    """판단: 말은 이유 이름·횟수·ID 로만, 행동은 전부. 월간에는 지난 판정을 보지 않고 다시 판정한다."""
    v = board.view
    out = {**_base(board), **_behavior(board), **_goal(board), "answers": answer_names(v), "contexts": contexts(v, names_only=True),
           "proposals": proposals(v), "resting": resting(board)}
    if board.kind != "monthly":
        out["verdicts"] = verdicts(v)
    if not blind:
        out |= {"comments": comments(v, board.new_comments, amount=True), "answers": answers(v), "contexts": contexts(v, names_only=False),
                "verdicts": verdicts(v)}
    return out


def for_coach(board: Board, judged: dict, blind: bool = True) -> dict:
    """코치: 원문과 판정 결과. judged = 이번 차례의 판정 (desk)."""
    v = board.view
    adopted = {x["candidate_id"] for x in judged.get("adopt", []) if x.get("candidate_id")}
    out = {**_base(board), **_goal(board), "issues": _as_judged(issues(board), judged), "new_issues": candidates(board, adopted),
           "judged": judged, "comments": comments(v, board.new_comments, amount=True), "answers": answers(v),
           "contexts": contexts(v, names_only=False), "follow_ups": board.follow_ups, "tone": board.tone,
           "proposals": proposals(v), "resting": resting(board), "protected": gates.protected_text(v), "unknown": board.unknown}
    if board.kind == "onboarding":
        out["cashflow"] = (v.facts or {}).get("cashflow")
    return out if blind else {**out, **_behavior(board), "verdicts": verdicts(v)}


def _as_judged(shown: list[dict], judged: dict) -> list[dict]:
    """이번 차례에 판단이 확정한 것은 확정으로, 종료한 것은 빼고. 저장은 피드백 끝이라 보드에는 아직 없다."""
    confirm = judged.get("confirm") if isinstance(judged.get("confirm"), list) else []
    closing = {x.get("issue_id") for x in judged.get("close") or [] if isinstance(x, dict)} if isinstance(judged.get("close"), list) else set()
    return [{**i, "certainty": "확정" if i["can_confirm"] and i["issue_id"] in confirm else i["certainty"]} for i in shown
            if i["issue_id"] not in closing]


def for_single(board: Board) -> dict:
    v = board.view
    out = {**_base(board), **_behavior(board), **_goal(board), "comments": comments(v, board.new_comments, amount=True),
           "answers": answers(v), "contexts": contexts(v, names_only=False), "known_reasons": known_reasons(v), "verdicts": verdicts(v),
           "proposals": proposals(v), "resting": resting(board), "protected": gates.protected_text(v), "tone": board.tone,
           "unknown": board.unknown}
    return {**out, **_own(board)} if board.own_states else out


def _own(board: Board) -> dict:
    """상태를 스스로 정하는 조건: 코드가 정한 상태·이행·말투를 가리고 값만 준다. 해결했던 쟁점도 보인다 (되살릴 수 있게)."""
    v, hidden = board.view, dataclasses.replace(board, ledger=[], follow_ups=[])
    shown = dataclasses.replace(hidden, ledger=[LedgerEntry(issue_id=i, feedback_at=v.cutoff, status="유지", direction=None, close_reason=None,
                                                           value=r["value"], base=r["base"]) for i, r in board.readings.items()])
    return {"issues": [{**i, "now": {k: i["now"][k] for k in ("value", "base")} if i["now"] else None} for i in issues(shown)],
            "follow_ups": [{k: f[k] for k in ("proposal_id", "issue_id", "target", "action", "accepted_on")} for f in board.follow_ups],
            "tone": {"levels": {n: f"{NAMES[n]}: {RULES[n]}" for n in NAMES}}, "resting": resting(hidden)}


def _behavior(board: Board) -> dict:
    out = {"issues": issues(board), "candidates": candidates(board), "patterns": patterns(board), "follow_ups": board.follow_ups}
    return {**out, "facts": facts(board.view)} if board.kind == "onboarding" else out


def _goal(board: Board) -> dict:
    g = board.view.goal
    return {"goal": {k: g[k] for k in ("name", "amount", "deadline", "current_saved", "monthly_target")} if g else None,   # type: ignore[literal-required]
            "forecast": board.forecast, "achievement": board.achievement, "trajectory": board.trajectory}


def known_reasons(view: View) -> list[str]:
    return sorted({x["reason"] for x in view.labels.values() if x["reason"]})
