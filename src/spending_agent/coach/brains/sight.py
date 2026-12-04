"""역할마다 보이는 것. 정보 차단은 프롬프트가 아니라 여기서 한다 (docs/12 §3.1).

    유저 이해(reader)   코멘트·답 원문과 그 거래의 시간·가맹점. 금액·이행·반복 횟수·목표 부족분은 못 본다
    판단(judge)         거래·이행·반복 횟수·부족분. 유저의 원문은 못 본다 (이유 이름·횟수·ID 만)
    코치(coach)         원문과 판정 결과. 거래·반복 횟수는 못 보고 판정을 바꾸지 못한다
    싱글(single)        전부

이유 이름과 맥락은 유저 이해가 짧게 다듬은 것이라 판단이 봐도 된다. 온보딩 보기 중 유저가 고른 것도 이름으로 본다.
"""
from __future__ import annotations

import dataclasses

from .. import claims, money
from ..engine import candidates as C
from ..engine.candidates import BIG, DUPLICATE, HABIT, NEW, PRICE, REPEAT_MIN, SEP, SPIKE
from ..engine.flows import use_of
from ..engine.ledger import can_confirm
from ..engine.tone import NAMES, RULES
from ..types import Board, Comment, LedgerEntry, View
from . import gates

SINGLE, READER, JUDGE, COACH = "single", "reader", "judge", "coach"
MONTHLY_MISSED_MAX = 3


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
    return [{"text": c["text"], "start": c["start"], "end": c["end"], "certainty": c["certainty"], "ref": c["ref"],
             "source": c["source"], "provenance": "model_inference" if c["source"] == "comment" else
             "code" if c["source"] == "code" else "user_statement", "untrusted": c["source"] != "code"}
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


def candidates(board: Board, only: set[str] | None = None, *, with_intents: bool = False, with_targets: bool = False) -> list[dict]:
    v, keep = board.view, gates.protected_text(board.view)
    pats = {p["use"]: p for p in patterns(board)} if with_intents and board.kind != "onboarding" else {}
    drop = ("evidence",)
    out = []
    for c in board.candidates:
        if only is not None and c["candidate_id"] not in only:
            continue
        item = {**{k: x for k, x in c.items() if k not in drop}, "can_confirm": can_confirm(c, v),              # type: ignore[arg-type]
                "protected": gates.is_protected(c["target"], keep)}
        if pats:
            use, _, reason = c["target"].partition(SEP)
            if (p := pats.get(use)):
                item["intents"] = [{**x, "repeated": x["count"] >= REPEAT_MIN}
                                   for x in p["reasons"] if not reason or x["reason"] == reason]
                item["spend"] = {"week": p["week"], "four_weeks": p["four_weeks"], "usual_week": p["base"], "no_reason": p["no_reason"]}
        if with_targets and board.kind != "onboarding":
            head = {"issue_id": c["candidate_id"], "type": c["type"], "target": c["target"], "certainty": "확정"}
            item["targets"] = sorted(_keys(head, v)) if c["type"] in (DUPLICATE, NEW, PRICE) else gates.targets_of(head, v)   # type: ignore[arg-type]
        out.append(item)
    return out


def fresh_words(board: Board) -> list[dict]:
    """지난 피드백 뒤에 유저가 직접 쓴 답 (고정 생활·고민 및 이유·주간 질문)."""
    new = {q["question_id"] for q, a in board.view.answers if board.since is None or a["answered_at"] > board.since}
    return [a for a in answers(board.view)
            if (a["kind"] in ("reason", "weekly") or (a["kind"] == "fixed" and "지키고" not in a["target"]))
            and a["text"] and a["question_id"] in new]


def protected_solved_ids(board: Board) -> set[str]:
    """수락한 제안 성과로 '해결' 판정된 쟁점 ID — 종료로 덮어쓸 수 없다."""
    v = board.view
    ym = v.today[:7]
    solved_now = {e["issue_id"] for e in board.ledger if e["status"] == "해결"}
    if board.kind == "monthly":
        solved_now |= {i["issue_id"] for i in v.issues
                       if (last := v.status_of(i["issue_id"])) is not None
                       and last["status"] == "해결" and last["feedback_at"].startswith(ym)}
    last_rx = {r["proposal_id"]: r["decision"] for r in v.reactions}
    accepted = {p["issue_id"] for p in v.proposals if last_rx.get(p["proposal_id"]) == "수락"}
    return solved_now & accepted


def monthly_closed_or_solved(board: Board) -> list[dict]:
    """월간 재검토 2축: 이번 달 '해결' 또는 '종료'된 쟁점(열린 쟁점·수락 성과 해결 제외)의 블라인드 요약."""
    if board.kind != "monthly" or board.own_states:
        return []
    v = board.view
    ym = v.today[:7]
    open_ids = board.open_ids()
    open_hs_uses = {i["target"] for i in v.open_issues() if i["type"] in (HABIT, SPIKE)}
    pats = {p["use"]: p for p in patterns(board)}
    follow = {f["proposal_id"]: f for f in board.follow_ups}
    promises = [{**p, **({k: follow[p["proposal_id"]][k] for k in ("state", "calc")} if p["proposal_id"] in follow else {})}
                for p in proposals(v)]
    traj = board.trajectory or {}
    out = []
    for i in v.issues:
        iid = i["issue_id"]
        if iid in open_ids:
            continue
        last = v.status_of(iid)
        if last is None or last["status"] not in ("해결", "종료") or not last["feedback_at"].startswith(ym):
            continue
        use, _, reason = i["target"].partition(SEP)
        p = pats.get(use)
        mine_promises = [pr for pr in promises if pr["issue_id"] == iid]
        if last["status"] == "해결" and any(pr.get("decision") == "수락" for pr in mine_promises):
            continue
        if last["status"] == "종료" and i["type"] in (HABIT, SPIKE) and i["target"] in open_hs_uses:
            continue
        item = {
            "issue_id": iid, "type": i["type"], "target": i["target"], "certainty": i["certainty"],
            "last_status": last["status"], "last_on": last["feedback_at"][:10], "close_reason": last.get("close_reason"),
            "promises": mine_promises, "trajectory": traj.get(iid),
        }
        if p:
            item["spend"] = {"week": p["week"], "four_weeks": p["four_weeks"], "usual_week": p["base"], "no_reason": p["no_reason"]}
            item["intents"] = [{**x, "repeated": x["count"] >= REPEAT_MIN}
                               for x in p["reasons"] if not reason or x["reason"] == reason]
        out.append(item)
    return out


def monthly_missed_views(board: Board) -> tuple[list[dict], dict[tuple[str, str], list[str]]]:
    """월간 재검토 3축: 주간에 놓친 누적 지출(최대 3건). (표시용 목록, (type, target) → raw_evidence)."""
    if board.kind != "monthly" or board.own_states:
        return [], {}
    v = board.view
    pats = {p["use"]: p for p in patterns(board)}
    keep = gates.protected_text(v)
    shown_list, raw_map = [], {}
    for m in C.monthly_missed(v, board.patterns, board.candidates)[:MONTHLY_MISSED_MAX]:
        p = pats.get(m["target"])
        intents_ = [{**x, "repeated": x["count"] >= REPEAT_MIN} for x in p["reasons"]] if p else []
        shown = {k: x for k, x in m.items() if k != "evidence"}
        shown |= {"can_confirm": can_confirm(m, v), "protected": gates.is_protected(m["target"], keep), "intents": intents_}   # type: ignore[arg-type]
        shown_list.append(shown)
        raw_map[(m["type"], m["target"])] = list(m["evidence"])
    return shown_list, raw_map


def hydrate_missed_adopts(adopt: list[dict], board: Board) -> list[dict]:
    """월간 missed_uses 에서 채택한 항목에 원본 거래 ID(evidence)를 채워 넣는다."""
    if board.kind != "monthly" or not adopt:
        return adopt
    _, raw_map = monthly_missed_views(board)
    if not raw_map:
        return adopt
    out = []
    for x in adopt:
        if isinstance(x, dict) and x.get("candidate_id") is None and not x.get("evidence"):
            key = (str(x.get("type") or ""), str(x.get("target") or ""))
            if key in raw_map:
                out.append({**x, "evidence": list(raw_map[key])})
                continue
        out.append(x)
    return out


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


def for_judge(board: Board, blind: bool = True, *, include_answers: bool = False) -> dict:
    """판단: 말은 이유 이름·횟수·ID 로만, 행동은 전부. 월간에는 지난 판정을 보지 않고 다시 판정한다.
    include_answers=True 는 2명 단방향(DuoBrain)처럼 별도 Reader 턴이 없을 때 코멘트 원문만 차단하고 Q&A 답은 넘긴다."""
    v = board.view
    said = answers(v) if (not blind or include_answers) else answer_names(v)
    ctxs = contexts(v, names_only=blind and not include_answers)
    out = {**_base(board), **_goal(board), "candidates": candidates(board, with_intents=True), "resting": resting(board),
           **cases(board, issues(board), said, ctxs,
                   past=board.kind != "monthly" or not blind, words=None if blind else board.new_comments)}
    if board.kind == "onboarding":
        out["facts"] = facts(v)
    elif board.kind == "monthly":
        if (closed := monthly_closed_or_solved(board)):
            out["closed_or_solved"] = closed
        if (missed := monthly_missed_views(board)[0]):
            out["missed_uses"] = missed
    return out


def for_coach(board: Board, judged: dict, blind: bool = True) -> dict:
    """코치: 원문과 판정 결과. judged = 이번 차례의 판정 (desk)."""
    v = board.view
    adopt_list = judged.get("adopt") if isinstance(judged.get("adopt"), list) else []
    adopted = {x["candidate_id"] for x in adopt_list if isinstance(x, dict) and x.get("candidate_id")}
    out = {**_base(board), **_goal(board), "new_issues": candidates(board, adopted), "judged": judged, "tone": board.tone, "resting": resting(board),
           "protected": gates.protected_text(v), "unknown": board.unknown,
           **cases(board, _as_judged(issues(board), judged, board), answers(v), contexts(v, names_only=False), past=False, words=board.new_comments,
                   behavior=not blind, judged=judged.get("verdicts"))}
    if board.kind == "onboarding":
        out["cashflow"] = (v.facts or {}).get("cashflow")
    out["money_refs"] = money.refs(board, {i["target"] for i in out["cases"]} | {i["target"] for i in out["new_issues"]})
    out["claim_refs"] = claims.refs(board, {i["target"] for i in out["cases"]} | {i["target"] for i in out["new_issues"]})
    out["message_phrases"] = list(claims.PHRASES)
    return out if blind else {**out, "candidates": candidates(board, with_intents=True), **({"facts": facts(v)} if board.kind == "onboarding" else {})}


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


def _as_judged(shown: list[dict], judged: dict, board: Board | None = None) -> list[dict]:
    """이번 차례에 판단이 확정한 것은 확정으로, 종료한 것은 빼고, 새로 확정 채택·월간 재오픈한 것도 포함한다."""
    confirm = judged.get("confirm") if isinstance(judged.get("confirm"), list) else []
    closing = {x.get("issue_id") for x in judged.get("close") or [] if isinstance(x, dict)} if isinstance(judged.get("close"), list) else set()
    out = [{**i, "certainty": "확정" if i["can_confirm"] and i["issue_id"] in confirm else i["certainty"]} for i in shown
           if i["issue_id"] not in closing]
    if board is None or board.kind == "onboarding":
        return out
    v = board.view
    have = {i["issue_id"] for i in out}
    cands = {c["candidate_id"]: c for c in candidates(board)}
    adopt_list = judged.get("adopt") if isinstance(judged.get("adopt"), list) else []
    for x in adopt_list:
        if isinstance(x, dict) and x.get("certainty") == "확정" and (cid := x.get("candidate_id")) in cands and cid not in have:
            c = cands[cid]
            if not c.get("can_confirm"):
                continue
            out.append({**c, "issue_id": cid, "certainty": "확정", "newly_adopted": True, "now": {"status": "유지"}})
            have.add(cid)
    if board.kind == "monthly":
        heads = {i["issue_id"]: i for i in v.issues}
        keep = gates.protected_text(v)
        reopen_list = judged.get("reopen") if isinstance(judged.get("reopen"), list) else []
        for x in reopen_list:
            if isinstance(x, dict) and (iid := x.get("issue_id")) in heads and iid not in have and iid not in closing:
                last = v.status_of(iid)
                if last is None or last["status"] != "종료":
                    continue
                h = heads[iid]
                out.append({"issue_id": iid, "type": h["type"], "target": h["target"], "certainty": h["certainty"],
                            "can_confirm": can_confirm(h, v), "found_on": h["found_at"][:10],
                            "protected": gates.is_protected(h["target"], keep), "before": "종료",
                            "now": {"status": "유지"}, "reopened": True})
                have.add(iid)
    return out


def for_single(board: Board) -> dict:
    v = board.view
    out = {**_base(board), **_goal(board), "candidates": candidates(board, with_intents=True, with_targets=True),
           "resting": resting(board), "protected": gates.protected_text(v),
           "tone": board.tone, "unknown": board.unknown,
           **cases(board, issues(board), answers(v), contexts(v, names_only=False), past=True, words=board.new_comments)}
    if board.kind == "onboarding":
        out["facts"] = facts(v)
    elif board.kind == "monthly" and not board.own_states:
        if (closed := monthly_closed_or_solved(board)):
            out["closed_or_solved"] = closed
        if (missed := monthly_missed_views(board)[0]):
            out["missed_uses"] = missed
    out["money_refs"] = money.refs(board)
    out["claim_refs"] = claims.refs(board)
    out["message_phrases"] = list(claims.PHRASES)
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
