"""역할마다 보이는 것. 정보 차단은 프롬프트가 아니라 여기서 한다 (docs/12 §3.1).

    유저 이해(reader)   코멘트·답 원문과 그 거래의 시간·가맹점. 금액·이행·반복 횟수·목표 부족분은 못 본다
    판단(judge)         거래·이행·반복 횟수·부족분. 유저의 원문은 못 본다 (이유 이름·횟수·ID 만)
    코치(coach)         원문과 판정 결과. 거래·반복 횟수는 못 보고 판정을 바꾸지 못한다
    싱글(single)        전부

이유 이름과 맥락은 유저 이해가 짧게 다듬은 것이라 판단이 봐도 된다. 온보딩 보기 중 유저가 고른 것도 이름으로 본다.
"""
from __future__ import annotations

import dataclasses

from ..engine.candidates import BIG, DUPLICATE, NEW, PRICE, REPEAT_MIN, SEP
from ..engine.flows import use_of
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


def intents(view: View, examples: int = 3) -> dict[str, list[dict]]:
    """용도마다 지금까지의 의도 [{n, name, examples}]. 예문이 유저의 글이라 유저 이해와 싱글만 본다."""
    use, out = {r["거래ID"]: use_of(r) for r in view.rows}, {}
    for c in view.comments:
        name = (view.labels.get(c["comment_id"]) or {}).get("reason")
        if not name or c["tx_id"] not in use:
            continue
        mine = out.setdefault(use[c["tx_id"]], [])
        x = next((x for x in mine if x["name"] == name), None)
        if x is None:
            mine.append(x := {"n": len(mine) + 1, "name": name, "examples": []})
        if c["text"] not in x["examples"]:
            x["examples"] = [*x["examples"], c["text"]][-examples:]
    return out


def by_use(view: View, items, known: dict[str, list[dict]]) -> list[dict]:
    """새 코멘트를 용도마다, 그 용도의 의도와 함께."""
    out: dict[str, dict] = {}
    for c in comments(view, items, amount=False):
        out.setdefault(c["use"], {"use": c["use"], "intents": [dict(x) for x in known.get(c["use"], [])], "comments": []})["comments"].append(
            {k: c[k] for k in ("comment_id", "text", "date", "time", "shop")})
    return list(out.values())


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
    out = {**_base(board), **_goal(board), "candidates": candidates(board), "resting": resting(board),
           **cases(board, issues(board), answer_names(v) if blind else answers(v), contexts(v, names_only=blind),
                   past=board.kind != "monthly" or not blind, words=None if blind else board.new_comments)}
    return {**out, "facts": facts(v)} if board.kind == "onboarding" else out


def for_coach(board: Board, judged: dict, blind: bool = True) -> dict:
    """코치: 원문과 판정 결과. judged = 이번 차례의 판정 (desk)."""
    v = board.view
    adopted = {x["candidate_id"] for x in judged.get("adopt", []) if x.get("candidate_id")}
    out = {**_base(board), **_goal(board), "new_issues": candidates(board, adopted), "judged": judged, "tone": board.tone, "resting": resting(board),
           "protected": gates.protected_text(v), "unknown": board.unknown,
           **cases(board, _as_judged(issues(board), judged), answers(v), contexts(v, names_only=False), past=False, words=board.new_comments,
                   behavior=not blind, judged=judged.get("verdicts"))}
    if board.kind == "onboarding":
        out["cashflow"] = (v.facts or {}).get("cashflow")
    return out if blind else {**out, "candidates": candidates(board), **({"facts": facts(v)} if board.kind == "onboarding" else {})}


# ---------------------------------------------------------------- 쟁점별 묶음
def _keys(issue: dict, view: View) -> set[str]:
    """그 쟁점을 가리키는 말: 용도와 이름. 정기결제는 그 용도의 결제 이름까지."""
    target = issue["target"].partition(SEP)[0]
    if issue["type"] == BIG:                                          # "날짜 가게"
        return {target.partition(" ")[2] or target}
    if issue["type"] in (DUPLICATE, NEW, PRICE):
        return {target} | {r["내용"] for r in view.rows if use_of(r) == target}
    return {target}


def cases(board: Board, shown: list[dict], said: list[dict], ctx: list[dict], *, past: bool, words: list[Comment] | None,
          behavior: bool = True, judged=None, kept: bool = True) -> dict:
    """쟁점마다 한 장(cases): 지출 · 의도 · 유저가 한 말 · 사정 · 지난 제안. 어느 쟁점에도 안 들어간 것은 따로 남긴다.

    past 지난 판정을 보이나, words 새 코멘트 원문(없으면 안 보임), behavior 거래와 의도의 횟수를 보이나, judged 이번 판정(코치), kept 이행을 보이나."""
    v = board.view
    follow = {f["proposal_id"]: f for f in board.follow_ups}
    promises = [{**p, **({k: follow[p["proposal_id"]][k] for k in ("state", "calc")} if kept and p["proposal_id"] in follow else {})} for p in proposals(v)]
    old = {(x["issue_id"], x["reason"]): x for x in verdicts(v)} if past else {}
    new = comments(v, words, amount=True) if words is not None else []
    used: dict[str, set] = {"said": set(), "ctx": set(), "promise": set(), "use": set(), "word": set()}
    out = []
    for i in shown:
        keys, use, reason = _keys(i, v), i["target"].partition(SEP)[0], i["target"].partition(SEP)[2]
        case = dict(i)
        mine = [a for a in said if any(k in a["target"] or a["target"] in k for k in keys)]
        about = [c for c in ctx if any(k in c["text"] for k in keys)]
        done = [p for p in promises if p["issue_id"] == i["issue_id"]]
        case |= {"said": mine, "contexts": about, "promises": done}
        used["said"] |= {a["question_id"] for a in mine}
        used["ctx"] |= {(c["ref"], c["text"]) for c in about}
        used["promise"] |= {p["proposal_id"] for p in done}
        if behavior and (p := next((p for p in patterns(board) if p["use"] == use), None)):
            used["use"].add(use)
            case["spend"] = {"week": p["week"], "four_weeks": p["four_weeks"], "usual_week": p["base"], "no_reason": p["no_reason"]}
            case["intents"] = [{**x, "repeated": x["count"] >= REPEAT_MIN, **({"last": {k: old[i["issue_id"], x["reason"]][k] for k in ("verdict", "on")}}
                                                                             if (i["issue_id"], x["reason"]) in old else {})}
                               for x in p["reasons"] if not reason or x["reason"] == reason]
        if isinstance(judged, list):
            case["verdicts"] = [{"reason": x.get("reason"), "verdict": x.get("verdict")} for x in judged if isinstance(x, dict) and x.get("issue_id") == i["issue_id"]]
        if words is not None:                                        # 제안하는 쪽(코치·싱글)에게만: 무엇을 대상으로 적을 수 있나
            case["targets"] = sorted(keys) if i["type"] in (DUPLICATE, NEW, PRICE) else gates.targets_of(i, v)
            case["comments"] = [c for c in new if c["use"] in keys or c["shop"] in keys]
            used["word"] |= {c["comment_id"] for c in case["comments"]}
        out.append(case)
    rest = {"cases": out, "answers": [a for a in said if a["question_id"] not in used["said"]],
            "contexts": [c for c in ctx if (c["ref"], c["text"]) not in used["ctx"]],
            "proposals": [p for p in promises if p["proposal_id"] not in used["promise"]]}
    if behavior:
        rest["other_uses"] = [p for p in patterns(board) if p["use"] not in used["use"]]
    if words is not None:
        rest["comments"] = [c for c in new if c["comment_id"] not in used["word"]]
    return rest


def _as_judged(shown: list[dict], judged: dict) -> list[dict]:
    """이번 차례에 판단이 확정한 것은 확정으로, 종료한 것은 빼고. 저장은 피드백 끝이라 보드에는 아직 없다."""
    confirm = judged.get("confirm") if isinstance(judged.get("confirm"), list) else []
    closing = {x.get("issue_id") for x in judged.get("close") or [] if isinstance(x, dict)} if isinstance(judged.get("close"), list) else set()
    return [{**i, "certainty": "확정" if i["can_confirm"] and i["issue_id"] in confirm else i["certainty"]} for i in shown
            if i["issue_id"] not in closing]


def for_single(board: Board) -> dict:
    v = board.view
    out = {**_base(board), **_goal(board), "candidates": candidates(board), "resting": resting(board), "protected": gates.protected_text(v),
           "tone": board.tone, "unknown": board.unknown,
           **cases(board, issues(board), answers(v), contexts(v, names_only=False), past=True, words=board.new_comments)}
    if board.kind == "onboarding":
        out["facts"] = facts(v)
    return {**out, **_own(board)} if board.own_states else out


def _own(board: Board) -> dict:
    """상태를 스스로 정하는 조건: 코드가 정한 상태·이행·말투를 가리고 값만 준다. 해결했던 쟁점도 보인다 (되살릴 수 있게)."""
    v, hidden = board.view, dataclasses.replace(board, ledger=[], follow_ups=[])
    shown = dataclasses.replace(hidden, ledger=[LedgerEntry(issue_id=i, feedback_at=v.cutoff, status="유지", direction=None, close_reason=None,
                                                           value=r["value"], base=r["base"]) for i, r in board.readings.items()])
    mine = [{**i, "now": {k: i["now"][k] for k in ("value", "base")} if i["now"] else None} for i in issues(shown)]
    return {**cases(hidden, mine, answers(v), contexts(v, names_only=False), past=True, words=board.new_comments, kept=False),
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
