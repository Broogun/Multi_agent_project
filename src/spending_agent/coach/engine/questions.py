"""온보딩에서 이유를 물을 것을 고른다 (docs/11 §5.2). 금액이 크고 이유에 따라 조언이 갈리는 것부터.

이유가 뻔하거나 물어도 조언이 달라지지 않는 용도는 묻지 않는다. 문장과 보기는 판단 구간이 만든다.
"""
from __future__ import annotations

from ..types import View

# 출퇴근·치료·의무 지출: 왜 썼는지에 따라 조언이 갈리지 않는다 (초기값)
NO_ASK = {"대중교통", "교통", "병원", "약국", "의료", "보험", "휴대폰", "통신", "주거", "관리비", "공과금", "세금", "저축"}


def variable_total(facts: dict) -> int:
    """물을 수 있는 변동지출 합 (고정·출퇴근 교통 제외, 한 번뿐인 큰 지출 포함)."""
    items = [x for k in ("habits", "occasional", "one_off") for x in facts[k]]
    return sum(x["amount"] for x in items if x["use"] not in NO_ASK)


def pick(view: View, limit: int) -> list[dict]:
    facts = view.facts or {}
    if not facts.get("period"):
        return []
    by: dict[str, dict] = {}
    for kind in ("habits", "occasional"):
        for x in facts[kind]:
            by[x["use"]] = {"target": x["use"], "kind": kind, "amount": x["amount"], "monthly": x["monthly"],
                            "count": x["count"], "splits": x["splits"], "focus": x["focus"], "tx": x["tx"]}
    for x in facts["one_off"]:
        e = by.setdefault(x["use"], {"target": x["use"], "kind": "one_off", "amount": 0, "monthly": None, "count": 0,
                                     "splits": [], "focus": None, "tx": []})
        e["amount"] += x["amount"]
        e["count"] += 1
        e["tx"] = [*e["tx"], x["tx"]]
    items = [x for x in by.values() if x["target"] not in NO_ASK and x["amount"] > 0]
    return sorted(items, key=lambda x: (-x["amount"], x["target"]))[:limit]


def unknown(view: View) -> list[str]:
    """아직 모르는 것: 이유를 듣지 못한 용도와 한 번뿐인 큰 지출. 추세는 3개월로 말할 수 없다 (docs/11 §5)."""
    told = {q["target"] for q, a in view.answers if q["kind"] == "reason" and (a["text"] or any(c != "모르겠어요" for c in a["choices"]))}
    facts = view.facts or {}
    out = [f"{x['target']}: 왜 쓰는지 아직 모름" for x in pick(view, 99) if x["target"] not in told and x["kind"] != "one_off"][:5]
    out += [f"{x['date']} {x['label']} {x['amount']:,}원: 한 번뿐인 지출인지 모름" for x in facts.get("one_off", [])
            if x["use"] not in told and x["use"] not in NO_ASK][:3]
    if facts.get("period"):
        out.append("늘고 있는지 줄고 있는지: 3개월 내역으로는 말하지 않음")
    return out
