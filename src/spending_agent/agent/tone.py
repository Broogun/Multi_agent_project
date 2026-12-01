"""말투 단계: 충동소비 신호가 쌓이면 말투를 단계적으로 단단하게 한다. 단계는 코드가 정하고 LLM은 따르기만 한다.

1 부드럽게 (기본) → 2 분명하게 (최근 4주 중 2주 신호) → 3 현실적으로 (3주 이상, 또는 목표 진행이 늦어짐).
2주 연속 신호가 없으면 한 단계 내려간다. 메모로 설명된 지출(한 번뿐인 일·계획된 지출)만 신호에서 뺀다.
기준값은 실험용 초기값이다.
"""
from __future__ import annotations

import datetime as dt

from .weekly_review import WEEK, _matches, _spend, excused

WINDOW, LEVEL2, LEVEL3, CALM_WEEKS = 4, 2, 3, 2
NAMES = {1: "부드럽게", 2: "분명하게", 3: "현실적으로"}
RULES = {
    1: "칭찬할 점을 먼저 말하고 가볍게 제안한다.",
    2: "사실을 숫자로 그대로 말하고(도구 결과만), 주 상한처럼 구체적인 한도를 제안한다.",
    3: "짧고 딱딱하게, 이대로 가면 생기는 결과를 도구 결과 숫자로 말하고, 상한과 목표 조정 중 하나를 고르게 한다.",
}
NO_BLAME = "어느 단계든 비난하지 않는다 ('또', '왜' 금지). 사실과 결과만 말한다."


def _memo_spend(rows: list[dict], today: str, pred=lambda r: True) -> int:
    """이번 주 지출 중 메모로 설명된 금액 (한 번뿐인 일·계획된 지출만, 반복 제한 적용). '그냥'·'스트레스'는 빼지 않는다."""
    w0 = (dt.date.fromisoformat(today) - dt.timedelta(days=WEEK)).isoformat()
    return sum(_spend(r) for r in rows if w0 <= r["날짜"] < today and pred(r) and excused(rows, r))


def week_signal(rows: list[dict], today: str, budget: dict | None, review: dict | None) -> list[str]:
    """이번 주 충동소비 신호의 이유 목록 (빈 목록이면 신호 없음)."""
    reasons = []
    if budget and budget.get("남거나 넘은 돈", 0) < 0:
        over = -budget["남거나 넘은 돈"]
        if over > _memo_spend(rows, today):
            reasons.append(f"주간 지출 목표 {over:,}원 초과")
    for g in (review or {}).get("목표 쟁점 흐름", []):
        if g["흐름"] != "늘어남":
            continue
        target = g["쟁점"].split("|", 1)[-1]
        if g["차이"] > _memo_spend(rows, today, lambda r, t=target: _matches(r, t)):
            reasons.append(f"목표 쟁점 '{target}' 평소보다 {g['차이']:,}원 늘어남")
    return reasons


def update_tone(state: dict, today: str, reasons: list[str], goal_late: bool) -> dict:
    """주 1회 기록하고 단계를 계산한다. 같은 날 다시 불려도 한 번만 센다."""
    weeks = [w for w in state.get("weeks", []) if w["date"] != today]
    weeks = (weeks + [{"date": today, "signal": bool(reasons), "reasons": reasons}])[-WINDOW:]
    count = sum(w["signal"] for w in weeks)
    prev = state.get("level", 1)
    target = 3 if count >= LEVEL3 or (goal_late and count >= 1) else 2 if count >= LEVEL2 else 1
    calm = len(weeks) >= CALM_WEEKS and not any(w["signal"] for w in weeks[-CALM_WEEKS:])
    if target >= prev:
        level = target
    else:
        level = max(target, prev - 1) if calm else prev       # 내려갈 때는 2주 연속 조용해야 한 단계만
    why = [f"최근 {len(weeks)}주 중 {count}주 충동소비 신호"]
    if goal_late and count >= 1:
        why.append("목표 진행이 계획보다 늦음")
    if level < prev:
        why.append(f"{CALM_WEEKS}주 연속 신호 없음 → 한 단계 내림")
    elif level == prev and target < prev:
        why.append(f"아직 {CALM_WEEKS}주 연속 조용하지 않아 단계 유지")
    if reasons:
        why.append("이번 주: " + ", ".join(reasons))
    state.update(weeks=weeks, level=level)
    return {"단계": level, "이름": NAMES[level], "말투": RULES[level], "공통": NO_BLAME, "이유": why}
