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
    gp = s.snapshot()["onboarding"]["goal_proposal"]                      # 목표 질문은 없지만 시연(확인용 판단기)에서는 예시 목표안이 채워진다
    assert gp and gp["name"] and gp["amount"] > 0
    assert s.set_goal("여행", 2_000_000, "2027-12-31", 800000), s.error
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
    s.set_goal("여행", 2_000_000, "2027-12-31", 800000)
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
    s.set_goal("여행", 2_000_000, "2027-12-31", 800000)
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


def test_goal_form_default_saved_money_comes_from_the_service(live):
    """목표 화면의 '모은 돈' 기본값은 서비스가 계산한 적금 잔액이다 (화면이 0 으로 두지 않는다)."""
    s = AppSessionN1()
    u = User(s.world)
    s.connect(["거래", "가맹점", "적요"])
    while (qs := s.snapshot().get("questions")):
        for q in qs:
            a = u.answer(q, s.d0)
            s.answer(q["question_id"], a.get("choices", []), a.get("text", ""))
    s.onboarding()
    assert s.snapshot()["saved_hint"] > 0
    html = (__import__("pathlib").Path(__file__).resolve().parents[1] / "src/spending_agent/coach/app/static/index.html").read_text(encoding="utf-8")
    assert "S.saved_hint" in html


def test_a_reaction_can_be_changed_and_the_last_one_counts(live):
    """잘못 고른 제안은 다시 고를 수 있어야 한다. 화면과 홈의 진행 중인 절약은 마지막 선택을 따른다."""
    live = live_session()                  # 다른 검사가 바꾼 거래/목표의 오래된 제안은 M4에서 새 수락을 막는다.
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
    assert live.set_goal("여행", 2_000_000, "2027-12-31", 800000), live.error
    snap = live.snapshot()
    assert snap["today"] < snap["start"]
    assert set(snap["settings"]) == {"protect", "institutions", "memo_consent", "ai_consent"} and snap["settings"]["institutions"]
    assert snap["settings"]["ai_consent"]["enabled"] is False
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
    assert "if (j && j.state) {" in html and "Object.assign(S || {}, { error:" in html
    assert "beforeAI !== aiEpoch" in html                 # 오래 걸린 응답이 최신 철회 상태를 덮지 않는다


def test_answered_questions_can_be_seen_again_and_fixed():
    """뒤로 가기: 이미 답한 질문이 마지막 답과 함께 오고, 다시 답하면 마지막 답이 바뀐다 (질문 수·진행은 그대로)."""
    s = AppSessionN1()
    assert s.connect(["거래", "가맹점", "적요"]), s.error
    for _ in range(3):
        q = s.snapshot()["questions"][0]
        assert s.answer(q["question_id"], q["options"][:1], "" if q["options"] else "처음")
    snap = s.snapshot()
    assert len(snap["asked"]) == 3 and snap["asked"][0]["kind"] == "fixed"          # 물은 순서대로
    first = snap["asked"][0]
    assert first["answer"] == {"choices": [], "text": "처음"}
    assert s.answer(first["question_id"], [], "고쳤어요"), s.error
    after = s.snapshot()
    assert after["asked"][0]["answer"]["text"] == "고쳤어요" and len(after["questions"]) == len(snap["questions"])
    assert after["progress"] == snap["progress"]


# ---------------------------------------------------------------- 저장 파일: 껐다 켜도 이어진다
def _file_session(path, pid="N1"):
    w = W.build(W.load(pid))
    return AppSession(w, Oracle(w), db_path=path)


def _drive(s, days=0):
    """가입부터 목표까지 하고 하루를 days 번 넘긴다. 사람이 하는 순서 그대로."""
    u = User(s.world)
    if s.phase == "new":
        assert s.connect(["거래", "가맹점", "적요"]), s.error
    while (qs := s.snapshot().get("questions")):
        for q in qs:
            a = u.answer(q, s.d0)
            assert s.answer(q["question_id"], a.get("choices", []), a.get("text", "")), s.error
    if s.phase == "connected":
        assert s.onboarding(), s.error
        assert s.set_goal("여행", 2_000_000, "2027-12-31", 800_000), s.error
    for _ in range(days):
        assert s.advance(), s.error


def _same(a: dict, b: dict) -> None:
    def stable(value):
        if isinstance(value, dict):
            return {k: stable(v) for k, v in value.items() if k not in ("revision", "ai_consent_revision", "error")}
        if isinstance(value, (list, tuple)):
            return [stable(v) for v in value]
        return value
    assert stable(a) == stable(b)                          # 서로 독립한 가입의 임의 동의 사건 ID는 다르다


def test_resumed_session_matches_one_that_never_stopped(tmp_path):
    """서버를 껐다 켜도 화면이 이어지고, 이어서 진행한 결과가 한 번에 진행한 결과와 같다."""
    whole = AppSessionN1()
    _drive(whole, 21)
    path = tmp_path / "coach.db"
    first = _file_session(path)
    _drive(first, 9)
    snap = first.snapshot()
    first.service.store.close()                                         # 서버 종료
    again = _file_session(path)
    _same(again.snapshot(), snap)                                       # 켜자마자 꺼 두기 전과 같다
    assert again.service.store.phase == "live" and again.reports and again.report0
    for _ in range(12):
        assert again.advance(), again.error
    _same(again.snapshot(), whole.snapshot())


def test_resume_keeps_comments_reactions_and_pending_questions(tmp_path):
    path = tmp_path / "coach.db"
    s = _file_session(path)
    assert s.connect(["거래", "가맹점"]), s.error
    q = s.snapshot()["questions"][0]
    assert s.answer(q["question_id"], [], "직장인")
    snap = s.snapshot()
    s.service.store.close()
    _same(_file_session(path).snapshot(), snap)                         # 질문 중간에도 이어진다 (답한 것은 답한 대로)
    s = _file_session(tmp_path / "b.db")
    _drive(s, 14)
    tx = next(r for r in s.snapshot()["rows"] if r["타입"] == "지출")
    assert s.comment(tx["거래ID"], "야근해서")
    prop = next((p for r in s.reports for p in r.get("proposals") or []), None)
    if prop:
        assert s.react(prop["proposal_id"], "보류")        # 추가 거래 뒤 과거 제안은 새 수락 대신 보류/거절 가능.
    snap = s.snapshot()
    s.service.store.close()
    back = _file_session(tmp_path / "b.db")
    _same(back.snapshot(), snap)
    assert back.comments[tx["거래ID"]] == "야근해서"


def test_erase_removes_saved_data_and_a_restart_begins_fresh(tmp_path):
    path = tmp_path / "coach.db"
    s = _file_session(path)
    _drive(s, 3)
    s.erase()
    fresh = _file_session(path)
    assert fresh.phase == "new" and not fresh.reports and not fresh.sent and fresh.day is None


def test_each_persona_has_its_own_saved_data_in_one_file(tmp_path):
    path = tmp_path / "coach.db"
    one = _file_session(path, "N1")
    assert one.connect(["거래"]), one.error
    one.service.store.close()
    other = _file_session(path, "N2")
    assert other.phase == "new"                                         # 다른 인물의 데이터가 섞이지 않는다


def test_editing_a_saved_comment_shows_the_last_text_once_in_the_next_check():
    """기록에서 저장한 글을 고치면 화면에는 새 글이 보이고, 점검이 '이해한 것'에는 마지막 글 하나만 나온다."""
    s = AppSessionN1()
    _drive(s, 1)
    tx = next(r for r in s.snapshot()["rows"] if r["타입"] == "지출")
    assert s.comment(tx["거래ID"], "처음 쓴 글")
    assert s.comment(tx["거래ID"], "고쳐 쓴 글")
    assert next(r for r in s.snapshot()["rows"] if r["거래ID"] == tx["거래ID"])["comment"] == "고쳐 쓴 글"
    for _ in range(14):
        assert s.advance(), s.error
        if s.reports:
            break
    got = [x["text"] for x in s.snapshot()["reports"][-1]["understood"]]
    assert got == ["고쳐 쓴 글"]


def test_question_topic_particle_follows_the_last_syllable():
    from spending_agent.coach.brains import _topic
    assert _topic("배달") == "은" and _topic("택시") == "는" and _topic("OTT") == "은(는)"


def test_screen_start_and_records_keep_the_month_instead_of_truncating_to_seven_days():
    import datetime as dt
    s = AppSessionN1()
    _drive(s, 14)
    snap = s.snapshot()
    assert snap["start"] == s.d0.isoformat()
    today = dt.date.fromisoformat(snap["today"])
    days = {dt.date.fromisoformat(r["날짜"]) for r in snap["rows"]}
    assert days and all(today.replace(day=1) <= day <= today for day in days)
    assert any(day < today - dt.timedelta(days=6) for day in days)


def test_screen_keeps_the_previous_week_at_the_start_of_a_month():
    import datetime as dt
    s = AppSessionN1()
    _drive(s, 32)
    today = s.day
    days = {dt.date.fromisoformat(r["날짜"]) for r in s.snapshot()["rows"]}
    assert today.day == 1 and days
    assert all(today - dt.timedelta(days=6) <= day <= today for day in days)
    assert any(day < today.replace(day=1) for day in days)


def test_screen_wording_for_server_progress_plans_and_badges():
    """PR #61의 뜻을 현재 화면 구조에 맞춘다. 질문 번호는 최신 서버 진행률을 쓴다."""
    from spending_agent.coach.app.server import STATIC
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert "S.progress" in html and "pg.done" in html
    assert "진행 중인 절약" not in html and "수락한 절약" in html and "stateText(" in html
    assert "계산 코드가 기준과 비교해 정한 흐름" in html and "기준과 같아요" in html
    assert "내일부터 시작해요" in html and "subject(KIND" in html
