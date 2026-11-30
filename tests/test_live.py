"""라이브 데모 세션: API 없이(dry) 한 바퀴 — 가입 피드백 → 반응·목표 → 기록 → 다음 주 피드백."""
import time

from spending_agent.agent import duo, swarm
from spending_agent.live.session import LiveSession


def _wait(s, states, timeout=30):
    t0 = time.time()
    while s.snapshot()["state"] not in states:
        assert time.time() - t0 < timeout, s.snapshot()
        time.sleep(0.05)
    return s.snapshot()


def test_live_session_round_trip_with_dry_agent():
    s = LiveSession("P1", duo.DuoAgent(swarm.dry_run_llm()))
    assert s.next_feedback()
    snap = _wait(s, {"review", "asking", "error"})
    assert snap["state"] == "review" and snap["history"][0]["type"] == "start"
    assert s.react([], {"name": "여행", "amount": 2100000, "deadline": "2027-04-30", "current_saved": 800000})
    snap = _wait(s, {"idle", "error"})
    assert snap["goal"]["amount"] == 2100000 and snap["step"] == 1
    assert s.record("오늘 배달 2만원")
    _wait(s, {"idle", "error"})
    n_before = len(s.visible)
    assert s.next_feedback()
    snap = _wait(s, {"review", "error"})
    assert snap["state"] == "review" and len(s.visible) > n_before      # 다음 피드백 날까지 거래가 들어옴
    assert not s.next_feedback()                                       # 반응 전에는 다음으로 못 감


def test_live_ask_waits_for_human_answer():
    import threading
    s = LiveSession("P1", duo.DuoAgent(swarm.dry_run_llm()))
    got = {}
    threading.Thread(target=lambda: got.update(s._ask("무비온", "계속 보세요?")), daemon=True).start()
    snap = _wait(s, {"asking"})
    assert snap["pending"]["question"] == "계속 보세요?"
    assert s.answer("거의 안 봐요")
    t0 = time.time()
    while not got and time.time() - t0 < 5:
        time.sleep(0.05)
    assert got["answer"] == "거의 안 봐요"
