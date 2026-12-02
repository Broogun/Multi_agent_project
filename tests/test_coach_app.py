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


def test_a_reaction_can_be_changed_and_the_last_one_counts(live):
    """잘못 고른 제안은 다시 고를 수 있어야 한다. 화면과 홈의 진행 중인 절약은 마지막 선택을 따른다."""
    assert live.set_goal("여행", 2_000_000, "2027-12-31", 0)
    for _ in range(14):
        assert live.advance()
        if live.reports and live.reports[-1].get("proposals"):
            break
    pid = live.reports[-1]["proposals"][0]["proposal_id"]
    assert live.react(pid, "보류") and live.react(pid, "수락")
    snap = live.snapshot()
    assert next(r for r in snap["reports"] if pid in r["reactions"])["reactions"][pid] == "수락"
    assert [p["proposal_id"] for p in snap["home"]["plans"]] == [pid]
    assert live.react(pid, "거절") and live.snapshot()["home"]["plans"] == []


def test_screen_state_shows_how_comments_were_read_and_what_to_keep():
    """코멘트가 다음 점검에서 어떻게 읽혔는지, 시작일·설정·링크가 화면 상태에 있다."""
    live = AppSessionN1()                                    # 운영 시작 전부터 보아야 해서 새 세션
    assert live.connect(["거래", "가맹점"]), live.error
    while (qs := live.snapshot().get("questions")):
        for q in qs:
            assert live.answer(q["question_id"], ["모르겠어요"], ""), live.error
    assert live.onboarding(), live.error
    gp = live.snapshot()["onboarding"]["goal_proposal"]
    assert live.set_goal(gp["name"], gp["amount"], gp["deadline"], 800000), live.error
    snap = live.snapshot()
    assert snap["today"] < snap["start"]
    assert set(snap["settings"]) == {"protect", "institutions", "memo_consent"} and snap["settings"]["institutions"]
    assert all(x["url"].startswith("https://") for x in snap["links"]["links"])
    assert live.advance()
    tx = next(r for r in live.snapshot()["rows"] if r["타입"] == "지출" and r["날짜"] == live.day.isoformat())
    assert live.comment(tx["거래ID"], "야근해서 귀찮았어")
    for _ in range(14):
        assert live.advance()
        if live.reports:
            break
    read = live.snapshot()["reports"][0]["understood"]
    assert [x["text"] for x in read] == ["야근해서 귀찮았어"] and read[0]["내용"] == tx["내용"]


def test_goal_change_proposals_are_not_shown(live, monkeypatch):
    """화면에서 목표를 바꿀 수 없으므로 목표 조정 제안은 목록과 남은 개수에서 뺀다."""
    fake = {"kind": "weekly", "feedback_at": "2026-12-06T20:00:00", "message": "",
            "proposals": [{"proposal_id": "X1", "action": "목표 조정", "target": "여행"},
                          {"proposal_id": "X2", "action": "해지", "target": "무비온"}]}
    monkeypatch.setattr(live, "reports", [*live.reports, fake])      # 모듈이 함께 쓰는 세션이라 되돌린다
    assert [p["proposal_id"] for p in live.snapshot()["reports"][0]["proposals"]] == ["X2"]
    assert live.snapshot()["home"]["pending"] == 1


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
