"""가상 데이터·로컬 판단만 사용하는 M4 계산/화면 측정. 실제 API·개인 자료를 사용하지 않는다."""
from __future__ import annotations

import argparse
import json
import math
import platform
import sqlite3
import statistics
import time
from functools import partial

from spending_agent.coach import lifecycle
from spending_agent.coach.app.session import AppSession
from spending_agent.coach.sim import world as W
from spending_agent.coach.sim.oracle import Oracle
from spending_agent.coach.sim.user import User


def ready(session, days):
    user = User(session.world)
    assert session.connect(["거래", "가맹점"]), session.error
    while questions := session.snapshot().get("questions"):
        for question in questions:
            answer = user.answer(question, session.d0)
            assert session.answer(question["question_id"], answer.get("choices", []), answer.get("text", "")), session.error
    assert session.onboarding(), session.error
    assert session.set_goal("여행", 2_000_000, "2027-12-31", 800_000), session.error
    for _ in range(days):
        assert session.advance(), session.error


def measure(samples=30, days=21):
    result = {"context": {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version, "storage": "memory",
                          "brain": "oracle", "actual_api_calls": 0, "samples": samples, "days": days,
                          "code": lifecycle.code_version()}, "personas": {}}
    for pid in ("N1", "N2", "N3"):
        world = W.build(W.load(pid))
        session = AppSession(world, Oracle(world))
        try:
            ready(session, days)
            view = session.service.store.view(session.clock.isoformat())
            tasks = {"view": partial(session.service.store.view, session.clock.isoformat()),
                     "forecast": partial(session.service.engine.forecast, view),
                     "patterns": partial(session.service.engine.patterns, view), "snapshot": session.snapshot}
            data = {"rows": len(view.rows)}
            for name, fn in tasks.items():
                durations = []
                for _ in range(samples):
                    started = time.perf_counter()
                    fn()
                    durations.append((time.perf_counter() - started) * 1000)
                durations.sort()
                data[name] = {"p50_ms": round(statistics.median(durations), 3),
                              "p95_ms": round(durations[math.ceil(samples * 0.95) - 1], 3)}
            result["personas"][pid] = data
        finally:
            session.service.store.close()
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, choices=range(1, 1001), default=30, metavar="1..1000")
    parser.add_argument("--days", type=int, choices=range(1, 62), default=21, metavar="1..61")
    args = parser.parse_args()
    print(json.dumps(measure(args.samples, args.days), ensure_ascii=False, indent=2))
