"""말투 단계 (코드 판단자). 단계는 코드가 정하고 판단 구간은 따르기만 한다 (agent/tone.py 의 생각을 새 흐름에 맞춤).

    1 부드럽게 → 2 분명하게 (최근 4주 중 2주 신호) → 3 현실적으로 (3주 이상)

- 신호: 확정된 쟁점이 나빠졌는데 이유가 인정되지 않았거나, 수락한 제안을 안 지킴.
- "코멘트가 있나"가 아니라 "이유가 인정됐나"로 본다. 아무 말이나 달면 신호가 사라지던 문제를 막는다.
  한 쟁점의 이유가 갈리면 인정 안 한 것이 하나라도 있으면 신호다 (손님 한 번으로 귀찮음 세 번이 덮이지 않게).
  이번 주의 판정은 아직 없으므로 나빠진 것은 일단 신호로 세고, 인정되면 다음 주부터 빠진다.
- 내려갈 때는 2주 연속 신호가 없어야 한 단계만.
주는 주간·월간 리포트 하나로 센다 (같은 주에 두 번 나가면 뒤의 것).
"""
from __future__ import annotations

import datetime as dt

from ..types import LedgerEntry, View

WINDOW, LEVEL2, LEVEL3, CALM = 4, 2, 3, 2
NAMES = {1: "부드럽게", 2: "분명하게", 3: "현실적으로"}
RULES = {1: "칭찬할 점을 먼저 말하고 가볍게 제안한다.",
         2: "사실을 숫자 그대로 말하고, 주 횟수나 상한처럼 구체적인 한도를 제안한다.",
         3: "짧게, 이대로 가면 생기는 결과를 계산된 숫자로 말하고, 줄이기와 목표 조정 중 하나를 고르게 한다."}


def _week(at: str) -> str:
    y, w, _ = dt.date.fromisoformat(at[:10]).isocalendar()
    return f"{y}-{w:02d}"


def signals(view: View, ledger: list[LedgerEntry], broken: set[str]) -> dict[str, list[str]]:
    """리포트 시각 → 신호 이유. 지난 리포트는 저장된 장부·판정으로, 이번 것은 ledger 와 broken(안 지킨 제안의 쟁점 ID)으로 본다."""
    certain = {i["issue_id"] for i in view.issues if i["certainty"] == "확정"}
    target = {i["issue_id"]: i["target"] for i in view.issues}
    refused = {(at, v["issue_id"]) for at, v in view.verdicts if v["verdict"] == "인정 안 함"}
    accepted = {(at, v["issue_id"]) for at, v in view.verdicts if v["verdict"] == "인정"} - refused
    out: dict[str, list[str]] = {}
    for e in [*view.ledger, *ledger]:
        why = out.setdefault(e["feedback_at"], [])
        if e["direction"] == "나빠짐" and e["issue_id"] in certain and (e["feedback_at"], e["issue_id"]) not in accepted:
            why.append(f"{target[e['issue_id']]} 나빠짐")
    for at, ids in view.broken:                              # 지난 리포트에서 안 지킨 것 (이번 주에만 세면 연속으로 놓쳐도 단계가 안 오른다)
        out.setdefault(at, []).extend(f"{target.get(i, i)} 제안을 안 지킴" for i in ids)
    now = out.setdefault(view.cutoff, [])
    now.extend(f"{target.get(i, i)} 제안을 안 지킴" for i in sorted(broken) if f"{target.get(i, i)} 제안을 안 지킴" not in now)
    return out


def tone(view: View, ledger: list[LedgerEntry], follow_ups: list[dict]) -> dict:
    broken = {f["issue_id"] for f in follow_ups if f["state"] == "안 지킴"}
    weeks: dict[str, bool] = {}
    by_time = signals(view, ledger, broken)
    for at in sorted(by_time):
        weeks[_week(at)] = bool(by_time[at])                 # 같은 주면 뒤의 것
    marks = list(weeks.values())
    level = 1
    for n in range(1, len(marks) + 1):
        seen = marks[max(0, n - WINDOW):n]
        want = 3 if sum(seen) >= LEVEL3 else 2 if sum(seen) >= LEVEL2 else 1
        calm = n >= CALM and not any(marks[n - CALM:n])
        level = want if want >= level else max(want, level - 1) if calm else level
    return {"level": level, "name": NAMES[level], "rule": RULES[level], "why": by_time.get(view.cutoff, []),
            "recent": marks[-WINDOW:]}
