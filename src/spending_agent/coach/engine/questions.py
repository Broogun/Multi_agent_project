"""온보딩에서 이유를 물을 것을 고른다 (docs/11 §5.2). 금액이 크고 이유에 따라 조언이 갈리는 것부터.

이유가 뻔하거나 물어도 조언이 달라지지 않는 용도는 묻지 않는다. 문장과 보기는 판단 구간이 만든다.
"""
from __future__ import annotations

from ..types import View

# 출퇴근·치료·의무 지출: 왜 썼는지에 따라 조언이 갈리지 않는다 (초기값)
NO_ASK = {"대중교통", "교통", "병원", "약국", "의료", "보험", "휴대폰", "통신", "주거", "관리비", "공과금", "세금", "저축"}


GROUPS = {"식비": ("식사", "외식")}              # 한 번에 묻는 용도 묶음 (service 가 켰을 때만 묶는다). 아래 쟁점·후보는 용도 그대로 다룬다


def covers(target: str, use: str) -> bool:
    """질문 대상이 이 용도를 물은 것으로 치나. 묶음이면 안의 용도 모두."""
    return target == use or use in GROUPS.get(target, ())


def group(items: list[dict]) -> list[dict]:
    """묶음에 드는 용도를 한 항목으로 합친다 (금액 큰 순 유지). 합친 항목에는 uses 가 붙는다."""
    out: list[dict] = []
    for name, members in GROUPS.items():
        parts = [x for x in items if x["target"] in members]
        if len(parts) >= 2:
            out.append({"target": name, "kind": "habits", "amount": sum(x["amount"] for x in parts),
                        "monthly": sum(x["monthly"] or 0 for x in parts), "count": sum(x["count"] for x in parts),
                        "splits": [], "focus": None, "tx": [t for x in parts for t in x["tx"]],
                        "uses": [x["target"] for x in sorted(parts, key=lambda x: -x["amount"])]})
            items = [x for x in items if x["target"] not in members]
    return sorted([*items, *out], key=lambda x: (-x["amount"], x["target"]))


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
    out = [f"{x['target']}: 왜 쓰는지 아직 모름" for x in pick(view, 99) if not any(covers(t, x["target"]) for t in told) and x["kind"] != "one_off"][:5]
    out += [f"{x['date']} {x['label']} {x['amount']:,}원: 한 번뿐인 지출인지 모름" for x in facts.get("one_off", [])
            if not any(covers(t, x["use"]) for t in told) and x["use"] not in NO_ASK][:3]
    if facts.get("period"):
        out.append("늘고 있는지 줄고 있는지: 3개월 내역으로는 말하지 않음")
    return out
