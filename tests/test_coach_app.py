"""coach 화면 세션: 사람이 한 단계씩 누르는 순서가 서비스 규칙대로 돌고, 받을 수 없는 입력은 오류 문구로 돌려준다."""
import pytest

from spending_agent.coach.app.session import AppSession
from spending_agent.coach.sim import world as W
from spending_agent.coach.sim.oracle import Oracle
from spending_agent.coach.sim.user import User


def AppSessionN1():
    w = W.build(W.load("N1"))
    return AppSession(w, Oracle(w))


@pytest.fixture(scope="module")
def live():
    s = AppSessionN1()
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


def test_report_exposes_the_limit_and_run_info_from_the_service_meta():
    s = AppSessionN1()
    meta = {"safe": True, "limit": {"what": "calls", "used": 1, "limit": 1}, "calls": 1, "seconds": 0.3, "input_tokens": 100,
            "output_tokens": 10, "cached_tokens": 40, "cache_hit_rate": 0.4, "stops": {"incomplete": 1}, "stop_reasons": {"max_output_tokens": 1},
            "internal_prompt": "화면에 나가면 안 되는 값"}
    out = s._report({"kind": "weekly", "feedback_at": "2026-12-06T21:00:00", "proposals": [], "meta": meta})
    assert out["limit"] == {"what": "calls", "used": 1, "limit": 1} and out["safe"] is True
    assert out["run"]["cache_hit_rate"] == 0.4 and out["run"]["stop_reasons"] == {"max_output_tokens": 1}
    assert "internal_prompt" not in out["run"]                                        # 정해 둔 값만 내보낸다
    quiet = s._report({"kind": "weekly", "feedback_at": "2026-12-06T21:00:00", "proposals": [], "meta": {}})
    assert quiet["limit"] is None and quiet["safe"] is False


def test_page_explains_a_used_up_limit_and_unfinished_answers():
    html = (__import__("pathlib").Path(__file__).resolve().parents[1] / "src/spending_agent/coach/app/static/index.html").read_text(encoding="utf-8")
    assert "limitText" in html and "stopText" in html and "실행 정보" in html
