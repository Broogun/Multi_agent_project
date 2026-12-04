"""새 페르소나를 온보딩부터 1월 말까지 돌린다 (docs/12 §3.2).

    uv run python -m spending_agent.coach.sim.run N1                    # 정답을 아는 확인용 판단 (Oracle)
    uv run python -m spending_agent.coach.sim.run N1 --brain multi      # 싱글·멀티를 가짜 LLM 으로 (흐름 확인용, API 를 부르지 않음)

제안을 수락하면 반응 규칙대로 세계를 다시 만들고 다음 날부터 바뀐 거래가 들어온다. 이미 들어온 것은 바뀌지 않는다.
가짜 LLM 의 판단은 규칙이라 싱글·멀티의 성능을 뜻하지 않는다. 실제 LLM 은 B8 에서 비용 승인 뒤에만 부른다.
"""
from __future__ import annotations

import argparse
import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass, field

from .. import schedule
from ..brains import Brain
from ..brains.duo import DuoBrain
from ..brains.dynamic import DynamicBrain
from ..brains.multi import MultiBrain
from ..brains.single import SingleBrain
from ..engine import Engine
from ..engine.rules import RuleEngine
from ..service import CoachService
from ..store import Store
from ..types import Goal, Report
from . import reactions as RX
from . import world as W
from .names import Names
from .oracle import Oracle
from .stub import stub_llm
from .user import User


@dataclass
class Run:
    persona: str
    service: CoachService
    reports: list[Report]
    world: W.World                                    # 마지막 세계 (수락한 제안이 반영됨)
    base: W.World                                     # 개입이 없는 세계
    accepted: list[dict] = field(default_factory=list)  # {response, day, strength, proposal_id}
    reactions: list[dict] = field(default_factory=list)
    comments: bool = True                             # 유저가 코멘트를 다나
    planted: list[dict] = field(default_factory=list)   # 온보딩 뒤에 심은 틀린 믿음
    base_goal: Goal | None = None                     # 온보딩에서 처음 만든 목표 (운영 중 목표 조정 전 기준)


def _same_past(old: W.World, new: W.World, day: dt.date) -> None:
    """수락한 날까지의 거래와 코멘트는 그대로여야 한다."""
    d = day.isoformat()
    if old.history != new.history or any(old.days[k] != new.days[k] for k in old.days if k <= d):
        raise RuntimeError("세계를 다시 만들었더니 지난 거래가 바뀌었다")
    if [c for c in old.comments if c[0][:10] <= d] != [c for c in new.comments if c[0][:10] <= d]:
        raise RuntimeError("세계를 다시 만들었더니 지난 코멘트가 바뀌었다")


def simulate(pid: str, make_brain: Callable[[W.World], Brain] = Oracle, engine: Engine | None = None, store: Store | None = None,
             until: dt.date | None = None, persona: dict | None = None, react: bool = True, comments: bool = True,
             plant: bool = False) -> Run:
    """react=False 는 제안을 모두 보류, comments=False 는 코멘트를 달지 않는 유저, plant=True 는 온보딩 뒤에 틀린 믿음을 하나 심는다."""
    p = persona or W.load(pid)
    world = W.build(p)
    brain, user = make_brain(world), User(world)
    sv = CoachService(store or Store(), p["user_id"], engine or RuleEngine(), brain, synthetic=True)
    at = dt.datetime.combine(p["d0"], dt.time(0, 1))
    sv.connect(["거래", "가맹점", "적요"], world.accounts, world.history, at.isoformat())
    # 가상 사용자 평가에서는 모든 조건에 같은 전송 범위를 명시한다. 실제 앱의 기본값은 꺼짐이다.
    sv.set_ai_consent(True, ["거래", "가맹점"], at.isoformat())
    while (qs := sv.questions(at.isoformat())):
        for q in qs:
            at += dt.timedelta(minutes=1)
            sv.answer(q["question_id"], at.isoformat(), **user.answer(q, p["d0"]))
    first = sv.onboarding(at.isoformat())
    saved = sum(a["balance"] for a in world.accounts if a["kind"] == "적금")
    base_goal = sv.set_goal(at=(at + dt.timedelta(minutes=1)).isoformat(), **user.goal(first["goal_proposal"], saved))
    run = Run(pid, sv, [first], world, world, comments=comments, base_goal=base_goal)
    for x in p.get("planted", []) if plant else []:          # 유저 이해가 다듬은 맥락처럼 들어간다 (모든 역할이 본다)
        sv.store.add_context({"context_id": sv.store.next_id("contexts", "X"), "text": x["text"], "start": p["d0"].isoformat(), "end": None,
                              "source": "comment", "ref": "", "certainty": "추정",
                              "created_at": (at + dt.timedelta(minutes=2)).isoformat()})
        run.planted.append(x)

    day, last = p["d0"], min(until or world.end, world.end - W.DAY)
    while day <= last:
        cutoff = schedule.cutoff_on(day)
        today = [c for c in world.comments if comments and c[0][:10] == day.isoformat()]
        sv.add_day(world.days[day.isoformat()], cutoff)   # 하루 한 번 들어온다. 그 뒤(밤) 거래는 일어난 시각에 보인다
        for c in (c for c in today if c[0] < cutoff):     # 그 전에 쓴 것은 지난 거래의 코멘트
            sv.comment(c[1], c[2], c[0])
        if (r := sv.feedback(day)):
            run.reports.append(r)
            now = dt.datetime.fromisoformat(cutoff)
            new = []
            names = Names(sv.store.view(cutoff), world.truth)       # 유저는 자기 실제 이유를 안다 (에이전트가 지은 이름에 휘둘리지 않는다)
            for i, x in enumerate(r["proposals"]):
                got = RX.react(p, x, names.real) if react else {"decision": "보류", "response": None, "why": "", "protected": False}
                sv.react(x["proposal_id"], got["decision"], (now + dt.timedelta(minutes=1 + i)).isoformat())
                run.reactions.append({"date": day.isoformat(), **{k: x[k] for k in ("proposal_id", "target", "action")}, **got})
                if got["decision"] == "수락":
                    new.append({"response": got["response"], "day": day, "strength": x["strength"], "proposal_id": x["proposal_id"]})
                    if x["action"] == "목표 조정":
                        cur = sv.store.view(cutoff).goal
                        s = x.get("strength") or {}
                        if cur is not None:
                            amt = int(s["amount"]) if s.get("amount") is not None else cur["amount"]
                            dl = str(s["deadline"])[:10] if s.get("deadline") else cur["deadline"]
                            if amt > cur["current_saved"] and dl > cutoff[:10]:
                                sv.set_goal(cur["name"], amt, dl, cur["current_saved"], (now + dt.timedelta(minutes=5 + i)).isoformat())
            for i, q in enumerate(r["questions"]):
                sv.answer(q["question_id"], (now + dt.timedelta(minutes=10 + i)).isoformat(), **user.answer(q, day))
            if new:
                run.accepted += new
                fresh = W.build(RX.apply(p, run.accepted))
                _same_past(world, fresh, day)
                world = run.world = fresh
                user.w = fresh
                if isinstance(brain, Oracle):
                    brain.w = fresh
        for c in sorted(c for c in world.comments if comments and c[0][:10] == day.isoformat() and c[0] >= cutoff):
            sv.comment(c[1], c[2], c[0])
        day += W.DAY
    return run


BRAINS: dict[str, Callable[[W.World], Brain]] = {
    "oracle": Oracle,
    "single-own": lambda w: SingleBrain(stub_llm(), RuleEngine(), own_states=True),
    "single": lambda w: SingleBrain(stub_llm(), RuleEngine()),
    "duo": lambda w: DuoBrain(stub_llm(), RuleEngine()),
    "multi": lambda w: MultiBrain(stub_llm(), RuleEngine()),
    "multi-open": lambda w: MultiBrain(stub_llm(), RuleEngine(), blind=False),
    "multi-fixed": lambda w: MultiBrain(stub_llm(), RuleEngine(), fixed=True),
    "dynamic": lambda w: DynamicBrain(stub_llm(), RuleEngine()),
    "dynamic-words": lambda w: DynamicBrain(stub_llm(), RuleEngine(), strategist_words=True),
}


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m spending_agent.coach.sim.run", description="새 페르소나 실행 (실제 LLM 을 부르지 않는다)")
    ap.add_argument("persona", choices=W.personas())
    ap.add_argument("--no-react", action="store_true", help="제안을 모두 보류 (개입 없는 세계)")
    ap.add_argument("--brain", choices=list(BRAINS), default="oracle")
    a = ap.parse_args(argv)
    run = simulate(a.persona, BRAINS[a.brain], react=not a.no_react)
    g = run.service.store.view("2027-02-28").goal
    print(f"{a.persona} 남는 돈 {run.reports[0]['facts']['cashflow']['monthly_leftover']:,}, 목표 {g['name']} {g['amount']:,} ({g['deadline']}),"
          f" 모은 돈 {g['current_saved']:,}, 월 목표 {g['monthly_target']:,}")
    for q, ans in run.service.store.view("2027-02-28").answers:
        print(f"  [{q['kind']}] {q['text']} → {', '.join(ans['choices'])}{ans['text']}")
    for r in run.reports:
        print(f"{r['feedback_at'][:10]} {r['kind']}{' (안전 문구) ' + str(r['meta']['gate']) if r['meta'].get('safe') else ''}")
        for i in r["issues"]:
            print(f"  {i['issue_id']:>3} {i['status']}{'/' + i['direction'] if i['direction'] else ''} [{i['certainty']}] {i['type']} | {i['target']}"
                  f" | {i['value']} (기준 {i['base']}){' ← ' + i['close_reason'] if i['close_reason'] else ''}")
        for x in run.reactions:
            if x["date"] == r["feedback_at"][:10]:
                print(f"      제안 {x['target']} {x['action']} → {x['decision']} {x['why']}")
        if r["forecast"]:
            f = r["forecast"]
            print(f"      예상 {f['expected']:,} ({f['low']:,} ~ {f['high']:,}) 목표 {f['target']:,} {f['judge']}")
        for f in r["follow_ups"]:
            print(f"      이행 {f['target']} {f['action']}: {f['state']} ({f['calc']}){' 짚음' if f['proposal_id'] in r['addressed'] else ''}")
        if r["tone"]:
            print(f"      말투 {r['tone']['level']} {r['tone']['name']} {', '.join(r['tone']['why'])}")
        if r["achievement"]:
            print(f"      달성 {r['achievement']['calc']}")
        if r["meta"].get("batons"):
            print("      바통 " + " → ".join(f"{b['who']}({b['why']}{ {'agent': '', 'only': ', 길이 하나'}.get(b['by'], ', 코드') })" for b in r["meta"]["batons"]))
        if r["meta"].get("calls"):
            print(f"      호출 {r['meta']['calls']}번 {r['meta']['by_role']}, 되돌림 {r['meta'].get('gate')}")


if __name__ == "__main__":
    main()
