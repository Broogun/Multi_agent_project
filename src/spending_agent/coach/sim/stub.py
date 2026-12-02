"""규칙으로 답하는 가짜 LLM. 싱글·멀티의 흐름·게이트·바통이 이어지는지 볼 때 쓴다 (API 를 부르지 않는다).

[자료]만 읽고 정답을 모른다. 그래서 여기 나온 판단의 질은 싱글·멀티의 성능이 아니다.
코멘트의 이유는 아는 이유 이름이 들어 있으면 그 이름, 없으면 글의 앞부분을 쓴다.
"""
from __future__ import annotations

import json

from ...baseline.llm import ScriptedLLM, Step, ToolCall
from ..brains import eun
from ..engine.candidates import REPEAT

ASK_MIN = 2                  # 같은 이유가 이만큼이면 인정하지 않는다 (규칙일 뿐이다)


def read_task(transcript: list[dict]) -> tuple[str, dict, list[str]]:
    """(일 이름, 자료, 되돌린 이유). 마지막 [일] 글을 읽는다."""
    text = next(t["text"] for t in reversed(transcript) if t["role"] == "user" and t["text"].startswith("[일]"))
    name = text.split("\n", 1)[0].removeprefix("[일] ").strip()
    fixes = [ln[2:] for t in transcript if t["role"] == "user" and "[되돌림]" in t["text"]
             for ln in t["text"].split("[되돌림]", 1)[1].split("[자료]")[0].splitlines() if ln.startswith("- ")]
    return name, json.loads(text.split("\n[자료]\n", 1)[1]), fixes


def role_of(system: str) -> str:
    line = system.split("\n", 1)[0]
    return next(r for r, w in (
        ("single", "싱글"),
        ("analyst", "유저 이해(분석)"),
        ("reader", "유저 이해"),
        ("issue_judge", "역할: 쟁점 판단"),
        ("judge", "역할: 판단"),
        ("strategist", "역할: 전략가"),
        ("coach", "코치"),
    ) if w in line)


def label(d: dict) -> dict:
    groups = []
    for u in d["uses"]:
        names = {x["name"]: x["n"] for x in u["intents"]}
        for c in u["comments"]:
            name = next((n for n in names if n in c["text"] or c["text"] in n), None)
            if name is None:
                names[name := c["text"].split()[0][:12]] = None
            groups.append({"use": u["use"], "n": names[name], "name": None if names[name] else name, "comment_ids": [c["comment_id"]]})
    return {"groups": groups, "contexts": []}


def questions(d: dict) -> dict:
    return {"questions": [{"target": i["target"], "text": f"{eun(i['target'])} 주로 어떤 때 쓰세요?", "options": ["귀찮아서", "약속", "일 때문에"]}
                          for i in d["items"]]}


def statements(d: dict) -> dict:
    f = d["facts"] or {"habits": []}
    said = {a["target"]: ", ".join([*a["choices"], *([a["text"]] if a["text"] else [])]) for a in d["answers"] if a["kind"] == "reason"}
    return {"statements": [{"target": h["use"], "text": f"{h['use']}에 한 달에 {h['monthly']:,}원쯤 쓰고, 이유는 {said.get(h['use'], '아직 몰라요')}."}
                           for h in f["habits"][:6]]}


# ---------------------------------------------------------------- 판단
def judge(d: dict) -> dict:
    """후보를 채택하고, 근거가 있으면 확정하고, 코드가 세어 준 횟수로 이유를 판정한다."""
    adopt = [{"candidate_id": c["candidate_id"], "certainty": "잠정"} for c in d["candidates"] if not c["protected"]]
    confirm = [i["issue_id"] for i in d["cases"] if i["certainty"] == "잠정" and i["can_confirm"] and i["now"] and i["now"]["status"] == "유지"]
    verdicts = [{"issue_id": i["issue_id"], "reason": r["reason"], "verdict": "인정 안 함" if r["count"] > ASK_MIN else "보류", "evidence": r["comment_ids"]}
                for i in d["cases"] for r in i.get("intents", []) if r["comment_ids"]]
    helped = {p["issue_id"] for i in d["cases"] for p in i["promises"] if p["decision"] == "수락"}
    close = [{"issue_id": i["issue_id"], "reason": "제안 없이 줄었다"} for i in d["cases"]
             if i["now"] and i["now"]["status"] == "해결" and i["issue_id"] not in helped]          # 저절로 끝난 것은 성과로 세지 않는다
    return {"adopt": adopt, "confirm": confirm, "close": close, "verdicts": verdicts}


def promised(d: dict) -> list[dict]:
    """지난 제안 모두 (쟁점 안의 것과 밖의 것)."""
    return [*(p for i in d["cases"] for p in i["promises"]), *d["proposals"]]


def own(d: dict) -> dict:
    """상태도 스스로 정하는 조건: 이번 주 값만 보고 정한다 (코드와 다를 수 있다)."""
    states = []
    for i in d["cases"]:
        v, b = (i["now"] or {}).get("value"), (i["now"] or {}).get("base")
        low, high = bool(b) and v is not None and v <= 0.75 * b, bool(b) and v is not None and v >= 1.25 * b
        if i["before"] == "해결":
            states += [{"issue_id": i["issue_id"], "status": "유지", "direction": "나빠짐"}] if high else []
        elif low and i["before"] == "유지":
            states.append({"issue_id": i["issue_id"], "status": "해결", "direction": None})
        else:
            states.append({"issue_id": i["issue_id"], "status": "유지", "direction": "좋아짐" if low else "나빠짐" if high else "그대로"})
    return {"states": states, "kept": [{"proposal_id": p["proposal_id"], "state": "지킴"} for p in promised(d) if p["decision"] == "수락"], "tone_level": 1}


def with_own(d: dict, got: dict) -> dict:
    """자기가 정한 상태로 바꾼 자료 (나머지 규칙은 조건마다 같다)."""
    state, kept = {x["issue_id"]: x for x in got["states"]}, {x["proposal_id"]: x["state"] for x in got["kept"]}
    mark = lambda ps: [{**p, "state": kept[p["proposal_id"]]} if p["proposal_id"] in kept else p for p in ps]
    return {**d, "cases": [{**i, "now": {**i["now"], **state[i["issue_id"]]}, "promises": mark(i["promises"])} for i in d["cases"] if i["issue_id"] in state],
            "proposals": mark(d["proposals"]), "tone": {"name": ""},
            "resting": [*d["resting"], *(p["target"] for p in promised(d) if kept.get(p["proposal_id"]) in ("지킴", "아직 모름"))]}


def propose(d: dict, confirmed: set[str]) -> list[dict]:
    rest, out = " ".join(d["resting"]), []
    for i in d["cases"]:
        if i["issue_id"] not in confirmed or i["protected"] or not i["now"] or i["now"]["status"] != "유지" or i["target"] in rest:
            continue
        if i["type"] in ("습관 지출", "지출 급증", REPEAT):
            out.append({"issue_id": i["issue_id"], "target": i["target"], "action": "줄이기", "strength": {"per_week": 1},
                        "text": f"{i['target']}을(를) 주 1번만 줄여 볼까요?"})
        elif i["type"] == "새 결제":
            out.append({"issue_id": i["issue_id"], "target": i["target"], "action": "해지", "strength": {}, "text": f"{i['target']}을(를) 계속 쓰시나요?"})
    return out[:3]


def speak(d: dict) -> dict:
    tone = (d.get("tone") or {}).get("name", "")
    broken = [p for p in promised(d) if p.get("state") in ("안 지킴", "일부 지킴")]
    words = [f"이번 점검이에요. ({tone})"] + [f"{f['target']} 제안은 {f['state']}이에요." for f in broken]
    f = d.get("forecast")
    if f:
        words.append(f"이번 달은 {f['expected']:,}원쯤 남을 것 같아요.")
    asks = [{"target": i["target"], "text": f"{i['target']}은(는) 요즘 어떤 때 쓰세요?", "options": ["일 때문에", "귀찮아서"], "multi": True}
            for i in d["cases"] if i["certainty"] == "잠정" and not i["can_confirm"]][:2]
    return {"questions": asks, "addressed": [f["proposal_id"] for f in broken], "message": " ".join(words)}


def goal(d: dict) -> dict | None:
    """유저가 말한 목표에서 금액과 날짜를 읽는다 ("이름, 1,000,000원, 2027-04-30까지요")."""
    said = next((a["text"] for a in d["answers"] if a["kind"] == "goal" and a["target"] == "목표"), "")
    parts = said.split(", ")
    if len(parts) < 3:
        return None
    return {"name": parts[0], "amount": int("".join(x for x in parts[1] if x.isdigit())), "deadline": parts[-1][:10]}


def move(to: str, args: dict) -> Step:
    """차례를 끝내는 도구 하나 (멀티)."""
    say = to == "user"
    return Step(calls=[ToolCall("m", "respond_to_user" if say else f"handoff_to_{to}", args if say else {"reason": "정해진 순서", **args})])


def _issue_judge(name: str, d: dict) -> dict:
    """케이스 6 쟁점별 Judge 가짜 규칙."""
    if name.startswith("제안승인:"):
        return {"approve": [p["n"] for p in d.get("proposed", [])], "reject": []}
    kind, item = d.get("item_kind"), d.get("item") or {}
    if kind == "candidate":
        if item.get("protected"):
            return {"adopt": False}
        cert = "잠정" if d["kind"] == "onboarding" else ("확정" if item.get("can_confirm") else "잠정")
        vs = ([{"reason": r["reason"], "verdict": "인정 안 함" if r["count"] > ASK_MIN else "보류", "evidence": r["comment_ids"]}
               for r in item.get("intents", []) if r.get("comment_ids")] if cert == "확정" and d["kind"] != "onboarding" else [])
        return {"adopt": True, "certainty": cert, "verdicts": vs}
    if kind == "missed_use":
        return {"adopt": False}
    if kind == "closed_or_solved":
        helped = any(p.get("decision") == "수락" for p in item.get("promises", []))
        if item.get("last_status") == "해결" and not helped:
            return {"close": {"reason": "제안 없이 줄었다"}}
        return {}
    now = item.get("now") or {}
    helped = any(p.get("decision") == "수락" for p in item.get("promises", []))
    confirm = item.get("certainty") == "잠정" and bool(item.get("can_confirm")) and now.get("status") == "유지"
    close = {"reason": "제안 없이 줄었다"} if now.get("status") == "해결" and not helped else None
    vs = [{"reason": r["reason"], "verdict": "인정 안 함" if r["count"] > ASK_MIN else "보류", "evidence": r["comment_ids"]}
          for r in item.get("intents", []) if r.get("comment_ids")]
    return {"confirm": confirm, "close": close, "verdicts": vs}


def _strategist(d: dict) -> dict:
    """케이스 6 Strategist 가짜 규칙."""
    if d["kind"] == "onboarding":
        return {"goal_proposal": goal(d), "plan_notes": "목표안"}
    rest, out = " ".join(d["resting"]), []
    for i in d["cases"]:
        if i.get("protected") or i["target"] in rest:
            continue
        if not (i.get("newly_adopted") or i.get("reopened") or (i.get("now") and i["now"]["status"] == "유지")):
            continue
        if i["type"] in ("습관 지출", "지출 급증", REPEAT):
            out.append({"issue_id": i["issue_id"], "target": i["target"], "action": "줄이기", "strength": {"per_week": 1},
                        "text": f"{i['target']}을(를) 주 1번만 줄여 볼까요?"})
        elif i["type"] == "새 결제":
            out.append({"issue_id": i["issue_id"], "target": i["target"], "action": "해지", "strength": {},
                        "text": f"{i['target']}을(를) 계속 쓰시나요?"})
    return {"proposals": out[:3], "plan_notes": "전략 조합"}


def policy(system: str, transcript: list[dict], tools: list[dict]) -> Step:
    role, (name, d, _) = role_of(system), read_task(transcript)
    to = None                                                        # 멀티가 고르는 다음 차례
    has_move = any(t["name"] in ("respond_to_user", "submit") or t["name"].startswith("handoff_to_") for t in tools)
    simple = {"코멘트 읽기": label, "질문 만들기": questions, "확인 문장 만들기": statements}.get(name)
    if simple:
        out = simple(d)
    elif role == "analyst":
        out = {"contexts": [{"text": f"{a['target']}: {a['text']}"[:40], "start": d["today"], "end": None, "ref": a["question_id"]}
                            for a in d["new_answers"]]}
    elif role == "issue_judge":
        out = _issue_judge(name, d)
    elif role == "strategist":
        out = _strategist(d)
    elif role == "reader":
        out = {"contexts": [{"text": f"{a['target']}: {a['text']}"[:40], "start": d["today"], "end": None, "ref": a["question_id"]}
                            for a in d["new_answers"]], "labels": []}
        to = "judge"
    elif role == "judge":
        out = ({**judge(d), "approve": [p["n"] for p in d.get("proposed", [])], "reject": []} if has_move
               else ({"adopt": judge(d)["adopt"]} if d["kind"] == "onboarding" else judge(d)))
        to = "coach" if has_move else None
    elif role == "coach" and not has_move and "approved" in d:         # 케이스 6 코치 (Strategist 가 제안을 이미 만듦)
        out = {"message": "3개월 내역을 확인했어요."} if d["kind"] == "onboarding" else {**speak(d), "objection": None}
    elif d["kind"] == "onboarding":
        out = {"goal_proposal": goal(d), "message": "3개월 내역을 확인했어요.", **(judge(d) if role == "single" else {})}
        out |= {"confirm": [], "verdicts": []} if role == "single" else {}
        to = "user" if has_move else None
    else:
        extra = {}
        if "levels" in (d.get("tone") or {}):
            extra = own(d)
            d = with_own(d, extra)
        mine = {**judge(d), **extra} if role == "single" else {}
        sure = {i["issue_id"] for i in d["cases"] if i["certainty"] == "확정"} | set((mine or d["judged"]).get("confirm") or [])
        out = {**mine, **speak(d), "proposals": propose(d, sure)}
        to = ("judge" if out["proposals"] and not d.get("approved") else "user") if has_move else None
        if to == "judge" and role == "coach":
            out["send_if_approved"] = True
    if any(t["name"] == "submit" for t in tools):                    # 순서를 고정한 조건
        return Step(calls=[ToolCall("m", "submit", {"reason": "정해진 순서", **{k: v for k, v in out.items() if k != "send_if_approved"}})])
    return move(to, out) if to and role != "single" else Step(text=json.dumps(out, ensure_ascii=False))


def stub_llm() -> ScriptedLLM:
    return ScriptedLLM(policy, model="stub")
