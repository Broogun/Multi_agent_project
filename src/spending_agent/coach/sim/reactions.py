"""반응 규칙: 제안을 받아들이는지, 받아들이면 실제로 얼마나 지키는지 (docs/12 §4.1 B3).

    [[responses]]  id, words(제안 대상 낱말. 구독·저축·목표처럼 습관이 아닌 규칙과 가게 이름을 찾을 때)
      use = "용도", reason = "실제 이유" | [...]                      effect 로 알 수 없는 습관 규칙만 적는다 (빠뜨리면 check 가 막는다)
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

어느 규칙인지는 이름의 낱말이 아니라 **용도와 실제 이유**로 고른다. "배달 · 피곤해서"가 택시의 피곤 규칙에 걸리거나,
"배달 · 야근으로 늦어서"를 줄이라고 해도 귀찮음 배달이 줄던 것을 막는다. 실제 이유는 sim 안에서만 쓴다.
거래가 바뀌는 것은 수락한 다음 날부터다. 지난 거래는 바뀌지 않는다.
"""
from __future__ import annotations

import copy
import datetime as dt
from collections.abc import Callable

from ..engine.candidates import SEP
from . import world as W

ACTIONS = ("해지", "줄이기", "끊기", "바꾸기", "상한 정하기", "저축 늘리기", "목표 조정", "경비 청구")
FOREVER = dt.date(2099, 12, 31)


Real = Callable[[str, str], str | None]          # (용도, 에이전트가 지은 이유 이름) → 실제 이유. 모르면 None


def _effects(r: dict) -> list[dict]:
    effs = r.get("effect", [])
    return effs if isinstance(effs, list) else [effs]


def scope(p: dict, r: dict) -> tuple[str, tuple[str, ...]] | None:
    """규칙이 다루는 (용도, 실제 이유들). 이유가 비면 그 용도 전체. 습관이 아닌 규칙(구독·저축·목표)은 None."""
    if "use" in r:
        why = r.get("reason", [])
        return r["use"], tuple([why] if isinstance(why, str) else why)
    touched = _touched(p, r)
    if not touched:
        return None
    use = touched[0][0]
    whys = [why for u, why in touched if u == use]
    return use, () if None in whys else tuple(dict.fromkeys(whys))      # type: ignore[arg-type]


def _touched(p: dict, r: dict) -> list[tuple[str, str | None]]:
    """effect 가 바꾸는 (용도, 이유). 이유가 None 이면 그 습관 전체."""
    habits = {h["id"]: h for h in p.get("habits", [])}
    found = [(habits.get(e.get("habit") or e.get("refund")), e.get("reason")) for e in _effects(r)]
    return [(h.get("sub") or h["main"], why) for h, why in found if h is not None]


def _uses(p: dict) -> dict[str, set[str]]:
    """페르소나에 있는 용도 → 그 용도의 실제 이유들."""
    out: dict[str, set[str]] = {}
    for x in p.get("habits", []) + p.get("irregular", []):
        out.setdefault(x.get("sub") or x["main"], set()).update(y["id"] for y in x.get("reasons", []))
    for x in p.get("events", []) + p.get("monthly", []):
        out.setdefault(x.get("sub") or x["main"], set()).update([x["reason"]] if "reason" in x else [])
    return out


def _variable(p: dict) -> tuple[set[str], set[str]]:
    """변동지출의 (용도들, 이유들). 이런 것을 다루는 규칙은 용도를 알 수 있어야 한다."""
    xs = p.get("habits", []) + p.get("irregular", [])
    uses = {x.get("sub") or x["main"] for x in xs + p.get("events", [])}
    return uses, {y["id"] for x in xs for y in x.get("reasons", [])} | {x["reason"] for x in p.get("events", []) if "reason" in x}


def _by_words(rules: list[dict], target: str) -> dict | None:
    """긴 낱말이 먼저, 같으면 지키고 싶은 지출이 먼저."""
    found = [((len(w), bool(r.get("protected"))), n, r) for n, r in enumerate(rules) for w in r["words"] if w in target]
    return max(found, key=lambda x: (x[0], -x[1]))[2] if found else None


def _rule(p: dict, proposal: dict, real: Real | None = None) -> dict | None:
    """제안 대상이 가리키는 규칙. 용도가 같은 규칙 중에서 실제 이유가 맞는 것 ("카페 · 과제"는 카페 습관이 아니라 공부)."""
    target = str(proposal.get("target", ""))
    use, sep, name = target.partition(SEP)
    rules = p.get("responses", [])
    scopes = [(r, s) for r in rules if (s := scope(p, r)) is not None]
    same = [(r, s[1]) for r, s in scopes if s[0] == use]
    if not same:
        if use not in _uses(p):                             # 용도가 아니라 가게·구독·목표 이름이다
            return _by_words(rules, target)
        return _by_words([r for r in rules if scope(p, r) is None], use)
    if not sep:                                             # 용도 전체: 그 행동을 받는 규칙, 없으면 지키고 싶은 것이 아닌 규칙
        fit = [r for r, _ in same if any(a["action"] == proposal.get("action") for a in r.get("accept", []))]
        return (fit or [r for r, _ in same if not r.get("protected")] or [r for r, _ in same])[0]
    why = real(use, name) if real else None
    if why is None and any(name in reasons for _, reasons in same):
        why = name                                          # 실제 이유의 이름을 그대로 썼다
    if why is not None:
        return next((r for r, reasons in same if why in reasons), None) or next((r for r, reasons in same if not reasons), None)
    return _by_words([r for r, _ in same], name)            # 코멘트가 없어 실제 이유를 모르면 같은 용도 안에서 낱말로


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


def react(p: dict, proposal: dict, real: Real | None = None) -> dict:
    """{decision, response, why, protected}. real 은 에이전트가 지은 이유 이름을 실제 이유로 옮긴다 (names.Names.real)."""
    r = _rule(p, proposal, real)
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
    uses, (variable, whys), taken = _uses(p), _variable(p), {}
    for r in p.get("responses", []):
        effs = r.get("effect", [])
        if "use" in r and (r["use"] not in uses or set(scope(p, r)[1]) - uses[r["use"]]):      # type: ignore[index]
            raise ValueError(f"{p['id']} {r['id']}: 모르는 용도나 이유 {r['use']} {r.get('reason')}")
        for e in _effects(r):
            bad = ("habit" in e and (e["habit"] not in habits or e.get("reason") not in (habits[e["habit"]] | {None}))
                   or "monthly" in e and e["monthly"] not in monthly
                   or "refund" in e and (e["refund"] not in habits or e["reason"] not in habits[e["refund"]]))
            if bad:
                raise ValueError(f"{p['id']} {r['id']}: 모르는 대상 {e}")
        if any(a["action"] not in ACTIONS for a in r.get("accept", [])) or not r["words"] or not 0 <= r.get("keep", 1.0) <= 1:
            raise ValueError(f"{p['id']} {r['id']}: 규칙 형식")
        if r.get("accept") and not effs:
            raise ValueError(f"{p['id']} {r['id']}: 수락하는데 바뀌는 것이 없다")
        # 규칙을 고를 수 없거나 다른 규칙에 가려지는 것. 그냥 두면 오류 없이 점수만 틀린다
        if "use" not in r and len({u for u, _ in _touched(p, r)}) > 1:
            raise ValueError(f"{p['id']} {r['id']}: effect 의 용도가 여럿이다. 어느 용도의 제안인지 use 를 적는다")
        s = scope(p, r)
        if s is None:
            named = any(u in w for w in r["words"] for u in variable) or any(w in y for w in r["words"] for y in whys)
            if named and not any("monthly" in e for e in _effects(r)):              # 해지 규칙은 이름으로 찾는다
                raise ValueError(f"{p['id']} {r['id']}: 변동지출의 규칙인데 용도를 알 수 없다. use 와 reason 을 적는다")
            continue
        for why in s[1] or ("(용도 전체)",):
            if (other := taken.setdefault((s[0], why), r["id"])) != r["id"]:
                raise ValueError(f"{p['id']} {r['id']}: {s[0]} · {why} 을(를) {other} 도 다룬다")
