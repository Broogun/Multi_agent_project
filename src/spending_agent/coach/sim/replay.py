"""기존 페르소나 거래로 온보딩부터 월간까지 흐름을 끝까지 돌려 본다 (B1 확인용).

    uv run python -m spending_agent.coach.sim.replay P1 [--until 2026-12-14]

계산과 판단이 비어 있어 내용은 없다. 질문 답과 목표는 자리만 채운 값이다 (페르소나의 답·목표가 아니다).
"""
from __future__ import annotations

import argparse
import datetime as dt

from .. import schedule
from ..brains import Brain, EmptyBrain
from ..engine import Engine, NullEngine
from ..service import UNKNOWN, CoachService
from ..store import Store
from ..types import Report
from .legacy import Legacy, load

STUB_GOAL = {"name": "확인용 목표", "amount": 1_000_000, "deadline": "2027-06-30", "current_saved": 0}


def replay(data: Legacy, user_id: str, engine: Engine | None = None, brain: Brain | None = None,
           store: Store | None = None, until: dt.date | None = None) -> tuple[CoachService, list[Report]]:
    sv = CoachService(store or Store(), user_id, engine or NullEngine(), brain or EmptyBrain())
    at = dt.datetime.combine(data.start, dt.time())
    sv.connect(["거래", "가맹점"], data.accounts, data.history, at.isoformat())
    while (qs := sv.questions(at.isoformat())):
        for q in qs:
            at += dt.timedelta(minutes=1)
            sv.answer(q["question_id"], at.isoformat(), choices=[UNKNOWN])
    reports = [sv.onboarding(at.isoformat())]
    sv.set_goal(at=(at + dt.timedelta(minutes=1)).isoformat(), **STUB_GOAL)

    day, last = data.start, min(until or data.end, data.end - schedule.DAY)
    while day <= last:
        cutoff = schedule.cutoff_on(day)
        today = [c for c in data.comments if c[0][:10] == day.isoformat()]
        for written, tx, text in (c for c in today if c[0] <= cutoff):
            sv.comment(tx, text, written)
        sv.add_day(data.days.get(day.isoformat(), []), cutoff)
        if (r := sv.feedback(day)):
            reports.append(r)
        for written, tx, text in (c for c in today if c[0] > cutoff):
            sv.comment(tx, text, written)
        day += schedule.DAY
    return sv, reports


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m spending_agent.coach.sim.replay", description="흐름 확인 (내용은 빈 값)")
    ap.add_argument("persona", help="기존 페르소나 (P1~P5)")
    ap.add_argument("--until", type=dt.date.fromisoformat)
    a = ap.parse_args(argv)
    sv, reports = replay(load(a.persona), f"replay_{a.persona}", until=a.until)
    for r in reports:
        view = sv.store.view(r["feedback_at"])
        print(f"{r['feedback_at'][:16]} {r['kind']:<10} 거래 {len(view.rows):>3} 코멘트 {len(view.comments):>2} "
              f"쟁점 {len(r['issues'])} | {r['message']}")


if __name__ == "__main__":
    main()
