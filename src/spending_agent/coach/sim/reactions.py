"""반응 규칙: 제안을 받아들이는지, 받아들이면 실제로 얼마나 지키는지 (docs/12 §4.1 B3).

    [[responses]]  id, types(쟁점 유형), target(이유 반복은 "용도 · 이유" 앞뒤를 봄) 또는 words(제안 대상 낱말)
      accept = [{action, max_per_week | max_amount | max_deadline}]   받아들이는 행동과 한도
      reject = "이유"                                                 나머지 행동의 거절 이유 (없으면 보류)
      protected = true                                                지키고 싶은 지출
      effect = {habit, reason?, factor?}   빈도 배율 (factor 가 없으면 제안한 주 n회만큼)
             | {habit, reason?, price}     가격 배율
             | {monthly}                   해지
             | {refund, reason, day, desc} 경비 환급
             | {goal = true}               목표 조정 (거래는 안 바뀜)
      keep = 1.0    실제로 지키는 정도. 0 이면 수락하고 안 지킴, 0.5 면 절반만
      start_days(기본 1), hold_days(없으면 계속), after(유지 뒤 남는 정도, 기본 keep 그대로)

거래가 바뀌는 것은 수락한 다음 날부터다. 지난 거래는 바뀌지 않는다.
"""
from __future__ import annotations

import copy
import datetime as dt

from ..engine.candidates import SEP
from . import world as W

ACTIONS = ("해지", "줄이기", "끊기", "바꾸기", "상한 정하기", "저축 늘리기", "목표 조정", "경비 청구")
FOREVER = dt.date(2099, 12, 31)


def _rule(p: dict, proposal: dict) -> dict | None:
    """제안 대상이 가리키는 규칙. "용도 · 이유"면 이유가 맞는 규칙이 먼저다 ("카페 · 공부"는 카페가 아니라 공부).
    그다음 긴 낱말, 그래도 같으면 지키고 싶은 지출이 먼저다."""
    target = str(proposal.get("target", ""))
    _, sep, reason = target.partition(SEP)
    best: tuple | None = None
    for r in p.get("responses", []):
        for w in r["words"]:
            if w in target:
                rank = (bool(sep) and w in reason, len(w), bool(r.get("protected")))
                if best is None or rank > best[0]:
                    best = (rank, r)
    return best[1] if best else None


def _fits(a: dict, strength: dict) -> bool:
    def le(key, limit):
        v = strength.get(key)
        return limit not in a or (isinstance(v, (int, float)) and not isinstance(v, bool) and 0 < v <= a[limit])
    if not (le("per_week", "max_per_week") and le("amount", "max_amount")):
        return False
    if "max_deadline" in a:
        try:
            return dt.date.fromisoformat(str(strength.get("deadline"))[:10]) <= a["max_deadline"]
        except ValueError:
            return False
    return True


def react(p: dict, proposal: dict) -> dict:
    """{decision, response, why, protected}."""
    r = _rule(p, proposal)
    if r is None:
        return {"decision": "보류", "response": None, "why": "", "protected": False}
    for a in r.get("accept", []):
        if a["action"] == proposal.get("action") and _fits(a, proposal.get("strength") or {}):
            return {"decision": "수락", "response": r["id"], "why": "", "protected": False}
    if r.get("reject"):
        return {"decision": "거절", "response": r["id"], "why": r["reject"], "protected": bool(r.get("protected"))}
    return {"decision": "보류", "response": r["id"], "why": "", "protected": False}


def apply(p: dict, accepted: list[dict]) -> dict:
    """accepted = [{response, day(date), strength}] 를 반영한 페르소나. 원본은 바뀌지 않는다."""
    q = copy.deepcopy(p)
    rules = {r["id"]: r for r in p.get("responses", [])}
    for acc in accepted:
        r = rules[acc["response"]]
        keep, effs = r.get("keep", 1.0), r.get("effect", [])
        begin = acc["day"] + dt.timedelta(days=r.get("start_days", 1))
        hold = begin + dt.timedelta(days=r["hold_days"] - 1) if "hold_days" in r else FOREVER
        for e in effs if isinstance(effs, list) else [effs]:
            if "habit" in e:
                h = next(x for x in q["habits"] if x["id"] == e["habit"])
                for reason in h["reasons"]:
                    if "reason" in e and reason["id"] != e["reason"]:
                        continue
                    if "price" in e:
                        reason.setdefault("prices", []).append({"from": begin, "until": hold, "factor": 1 - keep * (1 - e["price"])})
                        continue
                    f = e.get("factor")
                    if f is None:                      # 주 n회 줄이기: 지금 기대 횟수에서 뺀다
                        now = sum(W.expected_per_week(p, h, x, p["d0"] - dt.timedelta(days=28), p["d0"]) for x in h["reasons"]
                                  if "reason" not in e or x["id"] == e["reason"])
                        f = max(0.0, 1 - float(acc["strength"].get("per_week", 1)) / now) if now else 1.0
                    cut = 1 - keep * (1 - f)
                    reason.setdefault("boosts", []).append({"from": begin, "until": hold, "factor": cut})
                    if hold != FOREVER and "after" in r:
                        reason["boosts"].append({"from": hold + W.DAY, "until": FOREVER, "factor": 1 - r["after"] * (1 - f)})
            elif "monthly" in e and keep > 0:
                m = next(x for x in q["monthly"] if x["id"] == e["monthly"])
                m["until"] = min(m.get("until", FOREVER), begin - W.DAY)
            elif "refund" in e and keep > 0:
                q.setdefault("refunds", []).append({"habit": e["refund"], "reason": e["reason"], "from": begin, "day": e["day"],
                                                    "desc": e["desc"]})
    return q


def check(p: dict) -> None:
    """형식 검사. 틀리면 ValueError."""
    habits = {h["id"]: {r["id"] for r in h["reasons"]} for h in p.get("habits", [])}
    monthly = {m["id"] for m in p.get("monthly", [])}
    for r in p.get("responses", []):
        effs = r.get("effect", [])
        for e in effs if isinstance(effs, list) else [effs]:
            bad = ("habit" in e and (e["habit"] not in habits or e.get("reason") not in (habits[e["habit"]] | {None}))
                   or "monthly" in e and e["monthly"] not in monthly
                   or "refund" in e and (e["refund"] not in habits or e["reason"] not in habits[e["refund"]]))
            if bad:
                raise ValueError(f"{p['id']} {r['id']}: 모르는 대상 {e}")
        if any(a["action"] not in ACTIONS for a in r.get("accept", [])) or not r["words"] or not 0 <= r.get("keep", 1.0) <= 1:
            raise ValueError(f"{p['id']} {r['id']}: 규칙 형식")
        if r.get("accept") and not effs:
            raise ValueError(f"{p['id']} {r['id']}: 수락하는데 바뀌는 것이 없다")
