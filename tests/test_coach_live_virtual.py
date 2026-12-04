"""시연 화면의 가상 유저 (sim/live.py VirtualLife): 페르소나의 코멘트가 들어가고, 수락한 제안대로 다음 날부터 거래가 바뀐다.

이것이 없으면 해지를 수락해도 결제가 계속 들어와 '안 지킴'이 되고, 코멘트로만 드러나는 쟁점이 나오지 않는다.
"""
from spending_agent.coach.app.session import AppSession
from spending_agent.coach.sim import world as W
from spending_agent.coach.sim.live import VirtualLife
from spending_agent.coach.sim.oracle import Oracle
from spending_agent.coach.sim.user import User


def _session(virtual=True, path=None):
    p = W.load("N1")
    w = W.build(p)
    brain = Oracle(w)
    return AppSession(w, brain, db_path=path, virtual=VirtualLife(p, brain) if virtual else None)


def _start(s):
    u = User(s.world)
    if s.phase == "new":
        assert s.connect(["거래", "가맹점", "적요"]), s.error
    while (qs := s.snapshot().get("questions")):
        for q in qs:
            a = u.answer(q, s.d0)
            assert s.answer(q["question_id"], a.get("choices", []), a.get("text", "")), s.error
    if s.phase == "connected":
        assert s.onboarding(), s.error
        assert s.set_goal("일본 여행", 2_100_000, "2027-04-30", 800_000), s.error


def _go(s, until: str, accept=True):
    """until 날짜까지 넘기며, 리포트가 오면 보이는 제안을 모두 '해볼게요'로 고른다."""
    while s.day.isoformat() < until:
        assert s.advance(), s.error
        snap = s.snapshot()
        if accept and snap["reports"] and snap["reports"][0]["feedback_at"][:10] == s.day.isoformat():
            for p in snap["reports"][0]["proposals"]:
                assert s.react(p["proposal_id"], "수락"), s.error


def _follow(s, target):
    return next(f["state"] for f in s.snapshot()["reports"][0]["follow_ups"] if f["target"] == target)


def test_accepted_cancellation_stops_the_charge_only_with_the_virtual_user():
    on, off = _session(), _session(virtual=False)
    for s in (on, off):
        _start(s)
        _go(s, "2026-12-13")
    assert _follow(on, "소리랑") == "지킴"
    assert _follow(off, "소리랑") == "안 지킴"                     # 거래가 그대로면 해지를 수락해도 결제가 들어온다


def test_virtual_comments_reach_the_coach_and_reveal_the_real_reason():
    s = _session()
    _start(s)
    _go(s, "2026-12-20")
    assert any(r["comment"] for r in s.snapshot()["rows"])           # 기록 화면에 페르소나가 쓴 글이 보인다
    targets = [p["target"] for r in s.snapshot()["reports"] for p in r["proposals"]]
    assert "배달 · 귀찮음" in targets                                 # 가입 때 '야근'이라 했지만 코멘트로 드러난 이유
    off = _session(virtual=False)
    _start(off)
    _go(off, "2026-12-20")
    assert "배달 · 귀찮음" not in [p["target"] for r in off.snapshot()["reports"] for p in r["proposals"]]


def test_every_report_is_current_on_the_day_it_arrives():
    """가상 유저의 밤 코멘트가 방금 나온 리포트를 '이전 자료'로 만들지 않는다 (밤 코멘트는 다음 날로 넘어갈 때 넣는다)."""
    s = _session()
    _start(s)
    seen = 0
    while s.day.isoformat() < "2027-01-31":
        assert s.advance(), s.error
        snap = s.snapshot()
        r = snap["reports"][0] if snap["reports"] else None
        if r and r["feedback_at"][:10] == s.day.isoformat():
            seen += 1
            assert not r.get("stale"), (r["feedback_at"], r.get("stale_notice"))
            assert all(p.get("available", True) for p in r["proposals"])
            for p in r["proposals"]:
                assert s.react(p["proposal_id"], "수락"), s.error
    assert seen == 10                                                 # 주간 8번 + 월간 2번
    assert any(c for c in s.comments.values())


def test_changing_the_answer_on_the_same_day_undoes_the_change_of_life():
    s = _session()
    _start(s)
    _go(s, "2026-12-06", accept=False)
    base = s.virtual.world
    p = s.snapshot()["reports"][0]["proposals"][0]
    assert s.react(p["proposal_id"], "수락"), s.error
    assert s.virtual.accepted and s.world is not base
    assert s.react(p["proposal_id"], "보류"), s.error
    assert not s.virtual.accepted
    assert s.world.days == base.days


def test_resumed_virtual_session_matches_one_that_never_stopped(tmp_path):
    whole = _session()
    _start(whole)
    _go(whole, "2026-12-20")
    path = tmp_path / "coach.db"
    first = _session(path=path)
    _start(first)
    _go(first, "2026-12-08")                                          # 12/6 제안을 수락한 뒤 서버 종료
    assert first.virtual.accepted
    first.service.store.close()
    again = _session(path=path)
    assert again.virtual.accepted == first.virtual.accepted
    _go(again, "2026-12-20")
    assert _stable(again.snapshot()) == _stable(whole.snapshot())


def _stable(value):
    """서로 독립한 가입마다 달라지는 값(동의 사건 ID 등)과 오류 문구는 빼고 비교한다."""
    if isinstance(value, dict):
        return {k: _stable(v) for k, v in value.items() if k not in ("revision", "ai_consent_revision", "error")}
    if isinstance(value, (list, tuple)):
        return [_stable(v) for v in value]
    return value
