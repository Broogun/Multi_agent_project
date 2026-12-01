"""coach 화면 세션: 사람이 한 단계씩 누르는 순서가 서비스 규칙대로 돌고, 받을 수 없는 입력은 오류 문구로 돌려준다."""
import pytest

from spending_agent.coach.app.session import AppSession
from spending_agent.coach.sim import world as W
from spending_agent.coach.sim.oracle import Oracle
from spending_agent.coach.sim.user import User


def AppSessionN1(brain=Oracle):
    w = W.build(W.load("N1"))
    return AppSession(w, brain(w))


def live_session(brain=Oracle):
    s = AppSessionN1(brain)
    u = User(s.world)
    assert s.connect(["거래", "가맹점", "적요"]), s.error
    while (qs := s.snapshot().get("questions")):
        for q in qs:
            a = u.answer(q, s.d0)
            assert s.answer(q["question_id"], a.get("choices", []), a.get("text", "")), s.error
    assert s.snapshot()["ready_for_report"] and s.onboarding(), s.error
    gp = s.snapshot()["onboarding"]["goal_proposal"]
    assert s.set_goal(gp["name"], gp["amount"], gp["deadline"], 800000), s.error
    return s


@pytest.fixture(scope="module")
def live():
    return live_session()


def test_cannot_connect_without_required_consent():
    s = AppSessionN1()
    assert not s.connect(["가맹점"]) and "동의" in s.error
    assert s.snapshot()["phase"] == "new"


def test_cannot_advance_or_comment_before_goal():
    s = AppSessionN1()
    assert not s.advance() and s.error
    assert not s.comment("T1", "그냥") and s.error


def test_onboarding_report_and_goal(live):
    snap = live.snapshot()
    assert snap["phase"] == "live" and snap["goal"]["monthly_target"] > 0
    assert snap["onboarding"]["facts"]["cashflow"]["monthly_leftover"] > 0


def test_advance_brings_rows_and_first_weekly_report(live):
    while live.snapshot()["next_kind"] != "weekly":
        assert live.advance(), live.error
    assert live.advance(), live.error
    snap = live.snapshot()
    assert snap["reports"][0]["kind"] == "weekly" and snap["reports"][0]["tone"]["level"] == 1
    assert snap["rows"], "최근 거래가 보여야 한다"


def test_comment_is_saved_trimmed_and_limited(live):
    tx = next(r for r in live.snapshot()["rows"] if r["타입"] == "지출")
    assert not live.comment(tx["거래ID"], "x" * 101) and "100" in live.error
    assert not live.comment("T-없음", "그냥")
    assert live.comment(tx["거래ID"], "  늦잠   자서 택시  ")
    assert next(r for r in live.snapshot()["rows"] if r["거래ID"] == tx["거래ID"])["comment"] == "늦잠 자서 택시"


def test_react_only_to_real_proposal(live):
    assert not live.react("P-없음", "수락")
    assert not live.react("P-없음", "아무거나")


def test_home_summary_comes_from_the_report_not_the_screen(live):
    h = live.snapshot()["home"]
    last = live.reports[-1]
    assert h["forecast"] == last["forecast"] and h["as_of"] == last["feedback_at"][:10]
    assert h["pending"] == len([p for p in last["proposals"] if p["proposal_id"] not in live.reactions])


def test_accepted_proposal_becomes_a_plan_with_its_follow_up_state():
    s = AppSessionN1()
    u = User(s.world)
    s.connect(["거래", "가맹점", "적요"])
    while (qs := s.snapshot().get("questions")):
        for q in qs:
            a = u.answer(q, s.d0)
            s.answer(q["question_id"], a.get("choices", []), a.get("text", ""))
    s.onboarding()
    gp = s.snapshot()["onboarding"]["goal_proposal"]
    s.set_goal(gp["name"], gp["amount"], gp["deadline"], 800000)
    while not s.reports:
        assert s.advance(), s.error
    pid = s.reports[-1]["proposals"][0]["proposal_id"]
    assert s.react(pid, "수락")
    plans = s.snapshot()["home"]["plans"]
    assert [p["proposal_id"] for p in plans] == [pid] and plans[0]["state"] in ("지킴", "일부 지킴", "안 지킴", "아직 모름")


def test_goal_can_be_reset_while_live_without_rewinding_the_day():
    s = AppSessionN1()
    u = User(s.world)
    s.connect(["거래", "가맹점", "적요"])
    while (qs := s.snapshot().get("questions")):
        for q in qs:
            a = u.answer(q, s.d0)
            s.answer(q["question_id"], a.get("choices", []), a.get("text", ""))
    s.onboarding()
    gp = s.snapshot()["onboarding"]["goal_proposal"]
    s.set_goal(gp["name"], gp["amount"], gp["deadline"], 800000)
    for _ in range(3):
        s.advance()
    day = s.day
    assert s.set_goal("새 목표", 1500000, "2027-06-30", 500000), s.error
    assert s.day == day and s.snapshot()["goal"]["name"] == "새 목표"


def test_mode_is_always_reported_and_never_claims_to_be_real_by_default():
    from spending_agent.coach.app.session import UNSPECIFIED_MODE
    s = AppSessionN1()
    assert s.snapshot()["mode"] == UNSPECIFIED_MODE and s.snapshot()["mode"]["real"] is False
    w = W.build(W.load("N1"))
    given = AppSession(w, Oracle(w), {"id": "oracle", "label": "확인용 판단", "real": False, "note": "n"})
    assert given.snapshot()["mode"]["label"] == "확인용 판단"


def test_every_brain_the_screen_can_start_is_marked_as_not_a_real_llm():
    from spending_agent.coach.sim.live import FAKE_LLM, MODES
    from spending_agent.coach.sim.run import BRAINS
    assert FAKE_LLM["real"] is False and all(m["real"] is False for m in MODES.values())
    assert set(MODES) <= set(BRAINS)                                    # 모드 표에 없는 판단기는 가짜 LLM 으로 표시된다


def test_goal_form_default_saved_money_comes_from_the_plan_the_service_made(live):
    """화면이 목표안의 모은 돈을 plan 안에서 읽는지 (예전에는 없는 칸을 읽어 항상 0 으로 떴다)."""
    gp = live.snapshot()["onboarding"]["goal_proposal"]
    assert "current_saved" not in gp and gp["plan"]["current_saved"] > 0
    html = (__import__("pathlib").Path(__file__).resolve().parents[1] / "src/spending_agent/coach/app/static/index.html").read_text(encoding="utf-8")
    assert "gp.plan.current_saved" in html


class _FeedbackFailsOnce(Oracle):
    """첫 주간 판단에서 한 번 예외를 낸다 (도구 인자 무한대 같은 일시적 실패)."""

    def __init__(self, world):
        super().__init__(world)
        self.failed = False

    def review(self, board, problems):
        if not self.failed:
            self.failed = True
            raise OverflowError("int too large to convert to float")
        return super().review(board, problems)


def test_failed_feedback_is_retried_before_the_day_moves_on():
    s = live_session(_FeedbackFailsOnce)
    while s.snapshot()["next_kind"] != "weekly":
        assert s.advance(), s.error
    assert not s.advance()                                  # 피드백 날: 만들다 실패
    day = s.day
    snap = s.snapshot()
    assert snap["pending_feedback"] == day.isoformat() and snap["reports"] == []
    assert "다시 넘기면" in s.error and "Overflow" not in s.error          # 내부 내용은 화면에 넣지 않는다
    assert snap["can_advance"]
    assert s.advance(), s.error                             # 다시 누르면 같은 날 피드백부터
    snap = s.snapshot()
    assert s.day == day and snap["pending_feedback"] is None
    assert [r["kind"] for r in snap["reports"]] == ["weekly"] and snap["reports"][0]["feedback_at"][:10] == day.isoformat()
    assert s.advance(), s.error                             # 그다음에야 다음 날로
    assert s.day == day + W.DAY


def test_screen_keeps_its_state_when_the_server_sends_only_an_error():
    """오류만 담긴 응답(400·500)이 화면 상태 전체를 덮어쓰지 않는다 (목표 금액을 비우면 400)."""
    from spending_agent.coach.app.server import STATIC
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert "S = j.state || j" not in html
    assert "if (j && j.state) S = j.state;" in html and "Object.assign(S || {}, { error:" in html


def test_question_topic_particle_follows_the_last_syllable():
    from spending_agent.coach.brains import _topic
    assert _topic("배달") == "은" and _topic("택시") == "는" and _topic("OTT") == "은(는)"


def test_screen_knows_the_start_day_and_shows_a_week_of_records(live):
    snap = live.snapshot()
    assert snap["start"] == live.d0.isoformat()
    import datetime as dt
    today = dt.date.fromisoformat(snap["today"])
    days = {dt.date.fromisoformat(r["날짜"]) for r in snap["rows"]}
    assert days and all(today - dt.timedelta(days=6) <= d <= today for d in days)


def test_screen_wording_for_question_numbers_plans_and_badges():
    """질문 번호는 서버의 질문 순서, 홈의 절약 카드는 이행 상태를 함께, 배지는 뜻이 보이는 말로."""
    from spending_agent.coach.app.server import STATIC
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert r"/^Q(\d+)$/" in html
    assert "진행 중인 절약" not in html and "수락한 절약" in html
    assert "확인 중" in html and "흐름 ${E(i.direction)}" in html and "기준과 같아요" in html
    assert "내일부터 시작해요" in html
    assert "}이 도착했" not in html and "iga(KIND[l.kind])" in html          # '월말 돌아보기이'가 되지 않게
