"""기존 페르소나 거래로 온보딩부터 월간까지 흐름을 끝까지 돌려 본다 (B1 확인용).

    uv run python -m spending_agent.coach.sim.replay P1 [--until 2026-12-14] [--raw]

계산은 규칙 엔진, 판단은 '후보를 모두 채택하는' 확인용 구현이다 (실제 판단은 brains/).
기본은 새 형식으로 정리한 거래이고, --raw 는 기존 통합 내역 그대로다. 질문 답과 목표는 자리만 채운 값이다.
"""
from __future__ import annotations

import argparse
import datetime as dt

from .. import schedule
from ..brains import Brain, Draft, EmptyBrain
from ..engine import Engine, NullEngine
from ..engine.rules import RuleEngine
from ..service import UNKNOWN, CoachService
from ..store import Store
from ..types import Board, Report
from .legacy import Legacy, load

STUB_GOAL = {"name": "확인용 목표", "amount": 1_000_000, "deadline": "2027-06-30", "current_saved": 0}


class AdoptAll(EmptyBrain):
    """확인용: 계산 코드가 낸 후보를 모두 잠정 쟁점으로 채택한다. 판단이 아니다."""
    name = "adopt-all"

    def _draft(self, board: Board) -> Draft:
        return Draft(adopt=[{"candidate_id": c["candidate_id"], "certainty": "잠정"} for c in board.candidates], message="확인했어요")

    def onboarding(self, board: Board, problems: list[str]) -> Draft:
        return self._draft(board)

    def review(self, board: Board, problems: list[str]) -> Draft:
        return self._draft(board)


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
    ap.add_argument("--raw", action="store_true", help="기존 통합 내역 그대로")
    a = ap.parse_args(argv)
    sv, reports = replay(load(a.persona, clean=not a.raw), f"replay_{a.persona}", RuleEngine(), AdoptAll(), until=a.until)
    f = reports[0]["facts"]
    print(f"[사실표] {f['cashflow']['calc']}")
    print("  고정: " + ", ".join(f"{x['label']} {x['amount']:,}{'' if x['active'] else ' (끊김)'}" for x in f["fixed"]))
    for name, key in (("습관", "habits"), ("가끔", "occasional")):
        print(f"  {name}: " + ", ".join(f"{x['use']} 월 {x['monthly']:,} (주 {x['per_week']})" for x in f[key]))
    print("  큰 지출: " + ", ".join(f"{x['date']} {x['label']} {x['amount']:,}" for x in f["one_off"]))
    for r in reports:
        view = sv.store.view(r["feedback_at"])
        print()
        print(f"{r['feedback_at'][:10]} {r['kind']} (거래 {len(view.rows)}, 코멘트 {len(view.comments)})")
        for i in r["issues"]:
            print(f"  {i['issue_id']:>3} {i['status']}{'/' + i['direction'] if i['direction'] else ''} {i['type']} | {i['target']}"
                  f" | {i['value']} (기준 {i['base']})")
        if r["forecast"]:
            print(f"  예상: {r['forecast']['calc']} → {r['forecast']['judge']}")
        if r["achievement"]:
            print(f"  달성: {r['achievement']['calc']}")


if __name__ == "__main__":
    main()
