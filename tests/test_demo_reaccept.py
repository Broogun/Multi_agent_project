"""같은 제안을 다시 수락해도 이미 지난 거래·기록은 바뀌지 않아야 한다 (261130 P2 전체 기간 실행이 여기서 멈췄다)."""
import datetime as dt

import pytest

from spending_agent.baseline.harness import _same_past, served_world
from spending_agent.demo import responses
from spending_agent.demo.generator import build_world, load_persona


@pytest.mark.parametrize(("pid", "response", "strength", "first", "second"), [
    ("P2", "game", {"amount": 30000}, "2026-12-06", "2026-12-27"),
    ("P2", "travel_fund", {"amount": 50000}, "2026-12-06", "2027-01-10"),
])
def test_accepting_again_keeps_the_past(pid, response, strength, first, second):
    p = load_persona(pid)
    goal = {k: v for k, v in build_world(p).truth["facts"]["goal"].items()
            if k in ("name", "amount", "deadline", "current_saved")}
    scale = responses.SELF_SCALES["중간"]
    once = [{"response": response, "day": first, **strength}]
    old = served_world(p, scale, once, goal=goal)
    new = served_world(p, scale, once + [{"response": response, "day": second, **strength}], goal=goal)
    delivered = {"onboarding"} | {k for k in old.batches if k != "onboarding" and k <= second}
    _same_past(old, new, delivered, dt.date.fromisoformat(second))      # 바뀌면 RuntimeError
