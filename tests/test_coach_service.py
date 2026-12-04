"""coach 실행 흐름: 순서, 시점, 장부, 게이트, 정답 경계, 기존 P1 로 끝까지."""
from __future__ import annotations

import ast
import datetime as dt
import pathlib

import pytest

from spending_agent.coach import schedule
from spending_agent.coach.brains import Draft, EmptyBrain
from spending_agent.coach.engine import NullEngine
from spending_agent.coach.service import UNKNOWN, CoachService, FlowError
from spending_agent.coach.sim.legacy import load
from spending_agent.coach.sim.replay import replay
from spending_agent.coach.store import Store

D0 = "2026-12-01T00:00:00"
GOAL = {"name": "여행", "amount": 1_000_000, "deadline": "2027-04-30", "current_saved": 0}
ACC = [{"account_id": "bank", "institution": "은행", "kind": "입출금", "balance": 500_000, "as_of": D0}]
SUN, SUN2, SUN3 = dt.date(2026, 12, 6), dt.date(2026, 12, 13), dt.date(2026, 12, 20)


def row(tid, day, time="12:00", amount=-5000, kind="지출"):
    return {"거래ID": tid, "날짜": day, "시간": time, "타입": kind, "대분류": "식비", "소분류": "", "내용": "가게",
            "금액": amount, "결제수단": "카드", "메모": ""}


HISTORY = [row("H1", "2026-09-10"), row("H2", "2026-10-10"), row("H3", "2026-11-10")]


class Brain(EmptyBrain):
    """피드백마다 정해 둔 Draft 를 내는 가짜. 무엇을 봤는지 남긴다."""
    name = "fake"

    def __init__(self, onboarding=None, reviews=(), labels=None):
        self.first, self.reviews, self.labels = onboarding or Draft(message="안녕하세요"), list(reviews), labels or {}
        self.boards, self.label_calls, self.problems = [], [], []

    def label(self, view, comments, known):
        self.label_calls.append(([c["text"] for c in comments], list(known)))
        return [{"comment_id": c["comment_id"], "purpose": None, "reason": self.labels.get(c["text"])} for c in comments]

    def onboarding(self, board, problems):
        self.boards.append(board)
        self.problems.append(problems)
        return self.first(board) if callable(self.first) else self.first

    def review(self, board, problems):
        self.boards.append(board)
        self.problems.append(problems)
        d = self.reviews.pop(0) if self.reviews else Draft(message="확인했어요")
        return d(board) if callable(d) else d


def onboarded(brain=None, engine=None, store=None, user="u1"):
    sv = CoachService(store or Store(), user, engine or NullEngine(), brain or Brain())
    sv.connect(["거래"], ACC, HISTORY, D0)
    while (qs := sv.questions(D0)):
        for q in qs:
            sv.answer(q["question_id"], D0, choices=[UNKNOWN])
    sv.onboarding(D0)
    return sv


def live(brain=None, engine=None, **kw):
    sv = onboarded(brain, engine, **kw)
    sv.set_goal(at="2026-12-01T00:10:00", **GOAL)
    return sv


def adopt(target="배달", certainty="잠정", evidence=("H1",)):
    return {"type": "습관 지출", "target": target, "certainty": certainty, "evidence": list(evidence)}


# ---------------------------------------------------------------- 끝까지
def test_p1_runs_from_onboarding_to_month_end():
    data = load("P1")
    sv, reports = replay(data, "p1")
    assert [(r["feedback_at"][:10], r["kind"]) for r in reports] == [
        ("2026-12-01", "onboarding"), ("2026-12-06", "weekly"), ("2026-12-13", "weekly"), ("2026-12-20", "weekly"),
        ("2026-12-27", "weekly"), ("2026-12-31", "monthly"), ("2027-01-03", "weekly"), ("2027-01-10", "weekly"),
        ("2027-01-17", "weekly"), ("2027-01-24", "weekly"), ("2027-01-31", "monthly")]
    end = sv.store.view("2027-02-28T00:00:00")
    assert len(end.rows) == len(data.history) + sum(len(v) for v in data.days.values())
    assert len(end.comments) == len(data.comments) > 0
    assert not any(t["메모"] for t in sv.store.view(D0).rows)               # 3개월 내역에는 코멘트가 없다


def test_same_input_same_result():
    data = load("P4")
    a, b = replay(data, "x", until=SUN3), replay(data, "x", until=SUN3)
    assert a[1] == b[1]
    assert a[0].store.view("2026-12-31T00:00:00") == b[0].store.view("2026-12-31T00:00:00")


def test_replay_resumes_from_a_file(tmp_path):
    """프로그램을 껐다 켜도 이어진다."""
    path = tmp_path / "c.db"
    live(store=Store(path))
    again = CoachService(Store(path), "u1", NullEngine(), Brain())
    again.add_day([row("T1", "2026-12-02")], "2026-12-02T21:00:00")
    assert again.weekly(SUN)["kind"] == "weekly"


# ---------------------------------------------------------------- 온보딩 순서
def test_questions_come_in_order_and_unknown_is_always_allowed():
    class Engine(NullEngine):
        def pick_questions(self, view, limit):
            return [{"target": f"용도{i}"} for i in range(9)]

    class B(Brain):
        def confirm_statements(self, view):
            return [{"target": "수입", "text": "월급은 매달 들어와요."}, {"target": "수입", "text": "월급이 3,000,000원이에요."}]   # 근거 없는 숫자는 뺀다

    sv = CoachService(Store(), "u1", Engine(), B())
    sv.connect(["거래"], ACC, HISTORY, D0)
    seen = []
    while (qs := sv.questions(D0)):
        seen.append((qs[0]["kind"], len(qs)))
        assert sv.questions(D0) == qs                                     # 답하기 전에는 같은 질문
        for q in qs:
            sv.answer(q["question_id"], D0, choices=[UNKNOWN])
    # 이유 질문은 5개까지. 모른다고 한 것이 있으면 예비 질문 하나를 더 묻는다
    assert seen == [("fixed", 3), ("reason", 5), ("reason", 1), ("confirm", 1), ("goal", 2)]
    assert [q["target"] for q in sv.store.questions(D0) if q["kind"] == "reason"] == [f"용도{i}" for i in range(6)]


def test_keep_question_options_come_from_the_data():
    class Engine(NullEngine):
        def pick_questions(self, view, limit):
            return [{"target": f"용도{i}"} for i in range(9)][:limit]

    sv = CoachService(Store(), "u1", Engine(), Brain())
    sv.connect(["거래"], ACC, HISTORY, D0)
    fixed = {q["target"]: q for q in sv.questions(D0)}
    assert fixed["지키고 싶은 지출"]["options"] == [f"용도{i}" for i in range(6)] and fixed["지키고 싶은 지출"]["multi"]
    assert fixed["생활"]["options"] == []                                 # 나머지는 글로 답한다
    sv.answer(fixed["지키고 싶은 지출"]["question_id"], D0, choices=["용도1", "용도2"])
    from spending_agent.coach.brains import gates
    assert gates.is_protected("용도1 줄이기", gates.protected_text(sv.store.view(D0)))      # 고른 보기도 제안 금지에 반영된다


def test_keep_options_leave_out_necessities_and_unknown_is_exclusive():
    class Engine(NullEngine):
        def pick_questions(self, view, limit):
            return [{"target": t} for t in ("식사", "배달", "외식", "카페", "편의점", "택시")]

    sv = CoachService(Store(), "u1", Engine(), Brain())
    sv.connect(["거래"], ACC, HISTORY, D0)
    keep = next(q for q in sv.questions(D0) if q["target"] == "지키고 싶은 지출")
    assert keep["options"] == ["외식·약속", "카페", "택시"]
    with pytest.raises(FlowError, match="함께 고를 수 없다"):
        sv.answer(keep["question_id"], D0, choices=["카페", UNKNOWN])


def test_food_uses_are_asked_once_as_a_group_and_every_member_counts_as_asked():
    from spending_agent.coach.engine import questions as Q

    def item(t, amount):
        return {"target": t, "kind": "habits", "amount": amount, "monthly": amount // 3, "count": 10, "splits": [], "focus": None, "tx": [t]}

    class Engine(NullEngine):
        def pick_questions(self, view, limit):
            return [item("배달", 400), item("식사", 300), item("쇼핑", 250), item("외식", 200)][:limit]

    sv = CoachService(Store(), "u1", Engine(), Brain(), group_food=True, ask_worry=False)
    sv.connect(["거래"], ACC, HISTORY, D0)
    for q in sv.questions(D0):
        sv.answer(q["question_id"], D0, choices=[UNKNOWN])
    qs = sv.questions(D0)
    assert [q["target"] for q in qs] == ["식비", "배달", "쇼핑"]          # 식사·외식은 한 번에 묻고 배달은 따로 묻는다
    assert not any(q["target"] == "고민" for q in sv.store.questions(D0))
    big = next(x for x in Q.group(Engine().pick_questions(None, 99)) if x["target"] == "식비")
    assert big["uses"] == ["식사", "외식"] and big["amount"] == 500
    assert all(Q.covers("식비", u) for u in ("식사", "외식")) and not Q.covers("식비", "배달") and not Q.covers("식비", "쇼핑")


def test_goal_questions_can_be_left_out():
    sv = CoachService(Store(), "u1", NullEngine(), Brain(), ask_goal=False)
    sv.connect(["거래"], ACC, HISTORY, D0)
    while (qs := sv.questions(D0)):
        for q in qs:
            assert q["kind"] != "goal"
            sv.answer(q["question_id"], D0, choices=[UNKNOWN])


def test_answers_become_context_but_unknown_does_not():
    sv = CoachService(Store(), "u1", NullEngine(), Brain())
    sv.connect(["거래"], ACC, HISTORY, D0)
    a, b, c = sv.questions(D0)
    sv.answer(a["question_id"], D0, text="야근이 잦아요")
    sv.answer(b["question_id"], D0, choices=[UNKNOWN])
    ctx = sv.store.view(D0).contexts
    assert [(x["text"], x["certainty"], x["ref"]) for x in ctx] == [("생활: 야근이 잦아요", "확정", a["question_id"])]
    with pytest.raises(FlowError, match="보기에 없는"):
        sv.answer(c["question_id"], D0, choices=["아무거나"])
    with pytest.raises(FlowError, match="비었다"):
        sv.answer(c["question_id"], D0)
    with pytest.raises(FlowError, match="묻지 않은"):
        sv.answer("Q99", D0, text="?")


def test_phases_are_enforced():
    sv = CoachService(Store(), "u1", NullEngine(), Brain())
    for call in (lambda: sv.questions(D0), lambda: sv.onboarding(D0), lambda: sv.set_goal(at=D0, **GOAL),
                 lambda: sv.weekly(SUN), lambda: sv.comment("H1", "x", D0)):
        with pytest.raises(FlowError, match="단계"):
            call()
    sv.connect(["거래"], ACC, HISTORY, D0)
    with pytest.raises(FlowError, match="답하지 않은"):
        sv.onboarding(D0)
    with pytest.raises(FlowError, match="단계"):
        sv.connect(["거래"], ACC, HISTORY, D0)


@pytest.mark.parametrize(("consents", "why"), [([], "동의가 필요"), (["가맹점"], "동의가 필요"), (["거래", "위치"], "모르는 동의")])
def test_consent_is_required(consents, why):
    sv = CoachService(Store(), "u1", NullEngine(), Brain())
    with pytest.raises(FlowError, match=why):
        sv.connect(consents, ACC, HISTORY, D0)
    assert sv.store.phase == "new" and not sv.store.view(D0).rows


def test_rows_after_connection_are_not_history():
    sv = CoachService(Store(), "u1", NullEngine(), Brain())
    with pytest.raises(FlowError, match="연결 시점 뒤"):
        sv.connect(["거래"], ACC, [*HISTORY, row("F1", "2026-12-05")], D0)
    assert sv.store.phase == "new" and not sv.store.view("2026-12-31").rows


@pytest.mark.parametrize("bad", [{"amount": 0}, {"current_saved": 2_000_000}, {"deadline": "2026-11-01"}, {"name": " "},
                                 {"amount": 1.5}])
def test_bad_goals_are_rejected(bad):
    sv = onboarded()
    with pytest.raises(FlowError):
        sv.set_goal(at="2026-12-01T00:10:00", **{**GOAL, **bad})
    assert sv.store.phase == "onboarded"


# ---------------------------------------------------------------- 피드백 날짜와 시점
def test_month_end_replaces_weekly_on_the_same_day():
    assert schedule.kind_on(dt.date(2027, 1, 31)) == "monthly"             # 일요일이자 말일
    assert schedule.kind_on(SUN) == "weekly" and schedule.kind_on(dt.date(2026, 12, 7)) is None
    assert schedule.next_feedback(dt.date(2026, 12, 27)) == dt.date(2026, 12, 31)
    sv = live()
    with pytest.raises(FlowError, match="날이 아니다"):
        sv.weekly(dt.date(2026, 12, 7))
    with pytest.raises(FlowError, match="날이 아니다"):
        sv.monthly(SUN)
    assert sv.feedback(dt.date(2026, 12, 7)) is None


def test_comment_after_cutoff_waits_for_next_feedback():
    b = Brain()
    sv = live(b)
    sv.add_day([row("T1", "2026-12-02"), row("T2", "2026-12-03")], "2026-12-03T21:00:00")
    sv.comment("T1", "점심 약속", "2026-12-06T20:59:59")
    sv.weekly(SUN)
    sv.comment("T2", "야식", "2026-12-06T21:30:00")
    sv.weekly(SUN2)
    assert [t for t, _ in b.label_calls] == [["점심 약속"], ["야식"]]        # 코멘트마다가 아니라 피드백마다 한 번
    assert [len(x.view.comments) for x in b.boards] == [0, 1, 2]


def test_comments_do_not_call_the_brain():
    b = Brain()
    sv = live(b)
    sv.add_day([row("T1", "2026-12-02")], "2026-12-02T21:00:00")
    sv.comment("T1", "점심", "2026-12-02T22:00:00")
    assert not b.label_calls and len(b.boards) == 1                        # 온보딩 한 번뿐


def test_feedback_is_idempotent_and_never_goes_back():
    b = Brain()
    sv = live(b)
    first = sv.weekly(SUN2)
    assert sv.weekly(SUN2) == first and len(b.boards) == 2
    with pytest.raises(FlowError, match="앞선 날"):
        sv.weekly(SUN)


@pytest.mark.parametrize("call", [
    lambda sv: sv.comment("T1", "늦은 코멘트", "2026-12-05T10:00:00"),
    lambda sv: sv.add_day([row("T9", "2026-12-05")], "2026-12-06T21:00:00"),
    lambda sv: sv.answer("Q1", "2026-12-05T10:00:00", text="고침"),
    lambda sv: sv.react("S1", "수락", "2026-12-05T10:00:00"),
    lambda sv: sv.set_goal(at="2026-12-05T10:00:00", **GOAL),
])
def test_the_past_of_a_sent_report_cannot_change(call):
    sv = live()
    sv.add_day([row("T1", "2026-12-02")], "2026-12-02T21:00:00")
    sv.weekly(SUN)
    before = sv.store.view("2026-12-06T21:00:00")
    with pytest.raises(FlowError, match="이미 나간 리포트"):
        call(sv)
    assert sv.store.view("2026-12-06T21:00:00") == before


def test_context_from_this_weeks_comments_is_used_from_next_week():
    def ctx(board):
        return Draft(message="확인했어요", contexts=[{"text": "시험기간", "start": "2026-12-01", "end": "2026-12-18",
                                             "ref": board.view.comments[0]["comment_id"]}])

    class Engine(NullEngine):
        def __init__(self):
            self.seen = []

        def patterns(self, view):
            self.seen.append([c["text"] for c in view.contexts])
            return []

    e = Engine()
    sv = live(Brain(reviews=[ctx]), e)
    sv.add_day([row("T1", "2026-12-02")], "2026-12-02T21:00:00")
    sv.comment("T1", "시험공부", "2026-12-02T22:00:00")
    sv.weekly(SUN)
    sv.weekly(SUN2)
    assert e.seen == [[], [], ["시험기간"]]                                 # 온보딩, 그 주, 다음 주
    saved = sv.store.view("2026-12-13T21:00:00").contexts[0]
    assert saved["certainty"] == "추정" and saved["end"] == "2026-12-18"


def test_weekly_question_answer_reaches_the_next_week():
    b = Brain(reviews=[Draft(message="확인했어요", questions=[{"target": "택시", "text": "왜 타셨나요?", "options": ["비", "늦음"]}])])
    sv = live(b)
    q = sv.weekly(SUN)["questions"][0]
    sv.answer(q["question_id"], "2026-12-06T21:05:00", choices=["비"])
    sv.weekly(SUN2)
    assert [c["text"] for c in b.boards[-1].view.contexts] == ["택시: 비"]


# ---------------------------------------------------------------- 이유
def test_missing_or_unknown_labels_are_fixed_up():
    class B(Brain):
        def label(self, view, comments, known):
            return [{"comment_id": "C99", "purpose": "x", "reason": "y"}]

    sv = live(B())
    sv.add_day([row("T1", "2026-12-02")], "2026-12-02T21:00:00")
    sv.comment("T1", "점심", "2026-12-02T22:00:00")
    sv.weekly(SUN)
    assert sv.store.view("2026-12-06T21:00:00").labels == {"C1": {"comment_id": "C1", "purpose": None, "reason": None}}


def test_known_reasons_are_passed_on():
    b = Brain(labels={"늦음": "지각"})
    sv = live(b)
    sv.add_day([row("T1", "2026-12-02"), row("T2", "2026-12-08")], "2026-12-02T21:00:00")
    sv.comment("T1", "늦음", "2026-12-02T22:00:00")
    sv.weekly(SUN)
    sv.comment("T2", "또 늦음", "2026-12-08T22:00:00")
    sv.weekly(SUN2)
    assert b.label_calls[1] == (["또 늦음"], ["지각"])


# ---------------------------------------------------------------- 장부
def test_issue_keeps_its_id_through_add_keep_close():
    b = Brain(onboarding=Draft(message="확인했어요", adopt=[adopt()]), reviews=[
        Draft(message="확인했어요"), Draft(message="확인했어요", close=[{"issue_id": "I1", "reason": "유저가 유지하기로 함"}]),
        Draft(message="확인했어요")])
    sv = live(b)
    reps = [sv.weekly(SUN), sv.weekly(SUN2), sv.weekly(SUN3)]
    track = [(e["issue_id"], e["status"]) for e in sv.store.view("2026-12-31").ledger]
    assert track == [("I1", "추가"), ("I1", "유지"), ("I1", "종료")]
    assert "실제 해결 확인과는 별도" in reps[1]["issues"][0]["close_reason"] and not reps[2]["issues"]


def test_resolved_issue_can_come_back_under_the_same_id():
    class Engine(NullEngine):
        def __init__(self):
            self.plan = {"2026-12-06": "해결", "2026-12-13": "유지"}

        def ledger(self, view, kind):
            s = self.plan[view.today]
            return [{"issue_id": "I1", "feedback_at": view.cutoff, "status": s, "direction": "나빠짐" if s == "유지" else None,
                     "value": 3, "base": 2, "close_reason": None}]

    sv = live(Brain(onboarding=Draft(message="확인했어요", adopt=[adopt()])), Engine())
    sv.weekly(SUN)
    assert not sv.store.view("2026-12-07").open_issues()
    sv.weekly(SUN2)
    assert [i["issue_id"] for i in sv.store.view("2026-12-14").open_issues()] == ["I1"]


@pytest.mark.parametrize("entries", [[], [("I1", "추가")], [("I1", "종료")], [("I1", "유지"), ("I1", "유지")],
                                     [("I1", "유지"), ("I9", "유지")]])
def test_engine_cannot_break_the_ledger(entries):
    class Engine(NullEngine):
        def ledger(self, view, kind):
            return [{"issue_id": i, "feedback_at": view.cutoff, "status": s, "direction": None, "value": None, "base": None,
                     "close_reason": None} for i, s in entries]

    sv = live(Brain(onboarding=Draft(message="확인했어요", adopt=[adopt()])), Engine())
    with pytest.raises(ValueError, match="장부"):
        sv.weekly(SUN)
    assert len(sv.store.reports()) == 1                                    # 온보딩 리포트만


def test_numbers_of_a_new_issue_come_from_the_engine():
    class Engine(NullEngine):
        def candidates(self, view, patterns):
            return [{"candidate_id": "K1", "type": "습관 지출", "target": "택시", "evidence": ["H2"], "value": 47200, "base": 20000}]

    b = Brain(onboarding=Draft(message="확인했어요", adopt=[{"candidate_id": "K1", "certainty": "잠정", "value": 999},
                                                   {**adopt(), "value": 999, "base": 1}]))
    issues = live(b, Engine()).store.reports()[0]["issues"]
    assert [(i["target"], i["value"], i["base"]) for i in issues] == [("택시", 47200, 20000), ("배달", None, None)]


def test_crash_in_the_middle_saves_nothing():
    class B(Brain):
        def review(self, board, problems):
            raise RuntimeError("LLM 오류")

    sv = live(B(labels={"점심": "약속"}))
    sv.add_day([row("T1", "2026-12-02")], "2026-12-02T21:00:00")
    sv.comment("T1", "점심", "2026-12-02T22:00:00")
    with pytest.raises(RuntimeError):
        sv.weekly(SUN)
    v = sv.store.view("2026-12-31")
    assert len(sv.store.reports()) == 1 and not v.labels
    sv.brain = Brain()
    assert sv.weekly(SUN)["kind"] == "weekly"                              # 다시 부르면 된다


# ---------------------------------------------------------------- 게이트
def test_gate_returns_once_then_falls_back_to_safe_message():
    bad = Draft(message="확인했어요", proposals=[{"issue_id": "I1", "target": "배달", "action": "줄이기", "strength": {"per_week": 1}, "text": "줄여요"}])
    b = Brain(onboarding=Draft(message="확인했어요", adopt=[adopt()]), reviews=[bad, bad])
    r = live(b).weekly(SUN)
    assert b.problems[-1] == ["잠정 쟁점에는 제안하지 않는다 I1"]            # 되돌린 이유를 알려 준다
    assert r["message"] == "확인했어요" and not r["proposals"] and r["meta"]["trimmed"] == ["배달 줄이기"] and len(r["meta"]["gate"]) == 2
    assert [i["status"] for i in r["issues"]] == ["유지"]                   # 장부는 계산 코드의 상태로 남는다


def test_gate_lets_a_fixed_draft_through():
    bad = Draft(message="")
    r = live(Brain(reviews=[bad, Draft(message="고쳤어요")])).weekly(SUN)
    assert r["message"] == "고쳤어요" and r["meta"]["gate"] == [["메시지가 없다"]]


def test_proposal_on_confirmed_issue_is_saved_and_reactable():
    p = {"issue_id": "I1", "target": "배달", "action": "줄이기", "strength": {"per_week": 1}, "text": "주 1회 줄여 볼까요?"}
    b = Brain(onboarding=Draft(message="확인했어요", adopt=[{**adopt(), "type": "새 결제"}]), reviews=[Draft(message="확인했어요", confirm=["I1"], proposals=[p])])
    sv = live(b)
    saved = sv.weekly(SUN)["proposals"][0]
    sv.react(saved["proposal_id"], "수락", "2026-12-06T21:10:00")
    assert sv.store.view("2026-12-07").reactions[0]["decision"] == "수락"
    with pytest.raises(FlowError, match="모르는 제안"):
        sv.react("S9", "수락", "2026-12-06T21:10:00")
    with pytest.raises(FlowError, match="중 하나"):
        sv.react(saved["proposal_id"], "글쎄", "2026-12-06T21:10:00")


def test_reaccepting_does_not_reset_the_start_date_and_a_broken_one_cannot_be_reaccepted(monkeypatch):
    p = {"issue_id": "I1", "target": "배달", "action": "줄이기", "strength": {"per_week": 1}, "text": "주 1회 줄여 볼까요?"}
    b = Brain(onboarding=Draft(message="확인했어요", adopt=[{**adopt(), "type": "새 결제"}]), reviews=[Draft(message="확인했어요", confirm=["I1"], proposals=[p])])
    sv = live(b)
    pid = sv.weekly(SUN)["proposals"][0]["proposal_id"]
    first = sv.react(pid, "수락", "2026-12-06T21:10:00")
    assert sv.react(pid, "수락", "2026-12-07T09:00:00") == first                     # 기준일이 새로 잡히지 않는다
    assert [x["decision"] for x in sv.store.view("2026-12-08").reactions] == ["수락"]
    sv.react(pid, "보류", "2026-12-08T09:00:00")
    monkeypatch.setattr(sv.engine, "follow_ups", lambda v: [{"proposal_id": pid, "state": "안 지킴"}])
    with pytest.raises(FlowError, match="다시 수락할 수 없다"):
        sv.react(pid, "수락", "2026-12-09T09:00:00")
    assert sv.react(pid, "거절", "2026-12-09T09:00:00")["decision"] == "거절"        # 수락이 아닌 반응은 고를 수 있다


@pytest.mark.parametrize(("draft", "why"), [
    (Draft(message="확인했어요", adopt=[adopt(certainty="확정")]), "모두 잠정"),
    (Draft(message="확인했어요", adopt=[adopt(evidence=())]), "근거"),
    (Draft(message="확인했어요", adopt=[adopt(evidence=("없는거래",))]), "근거"),
    (Draft(message="확인했어요", adopt=[adopt(), adopt()]), "이미 있는"),
    (Draft(message="확인했어요", adopt=[{"candidate_id": "K9", "certainty": "잠정"}]), "모르는 쟁점 후보"),
    (Draft(message="확인했어요", confirm=["I9"]), "확정할 수 없는"),
    (Draft(message="확인했어요", close=[{"issue_id": "I9", "reason": "끝"}]), "종료할 수 없는"),
    (Draft(message="확인했어요", verdicts=[{"issue_id": "I9", "reason": "비", "verdict": "글쎄", "evidence": ["H1"]}]), "이유 판정"),
    (Draft(message="확인했어요", contexts=[{"text": "시험", "start": "2026-12-01", "ref": "C9"}]), "코멘트에 근거"),
    (Draft(message="확인했어요", questions=[{"target": "t", "text": "?"}] * 4), "질문은"),
    (Draft(message=" "), "메시지"),
])
def test_gate_blocks(draft, why):
    r = live(Brain(onboarding=draft)).store.reports()[0]
    assert (r["meta"].get("safe") or r["meta"].get("trimmed")) and any(why in x for x in r["meta"]["gate"][0])


def test_verdict_needs_what_the_user_said():
    def verdict(evidence):
        return lambda board: Draft(message="확인했어요", verdicts=[{"issue_id": "I1", "reason": "비", "verdict": "인정", "evidence": evidence}])

    sv = live(Brain(onboarding=Draft(message="확인했어요", adopt=[{**adopt(), "target": "식비"}]),
                    reviews=[verdict(["H1"]), verdict(["H1"]), verdict(["C1", "T1"])]))
    sv.add_day([row("T1", "2026-12-02")], "2026-12-02T21:00:00")
    sv.comment("T1", "비와서", "2026-12-06T21:30:00")
    assert sv.weekly(SUN)["meta"].get("safe")                              # 거래 ID 만으로는 이유를 말할 수 없다
    assert sv.weekly(SUN2)["verdicts"][0]["evidence"] == ["C1", "T1"]


# ---------------------------------------------------------------- 정답 경계
def test_only_sim_may_touch_the_old_generator_or_truth():
    """coach 안에서 sim 말고는 기존 생성기·정답을 읽지 않는다 (docs/12 §6). LLM 연결부(baseline.llm)만 같이 쓴다."""
    root = pathlib.Path(__file__).resolve().parents[1] / "src/spending_agent/coach"
    files = [f for f in root.rglob("*.py") if "sim" not in f.relative_to(root).parts]
    assert len(files) >= 6
    for f in files:
        tree = ast.parse(f.read_text(encoding="utf-8"))
        for n in ast.walk(tree):
            names = []
            if isinstance(n, ast.Import):
                names = [a.name for a in n.names]
            elif isinstance(n, ast.ImportFrom):
                names = [n.module] if n.module else [a.name for a in n.names]      # 함수 이름이 아니라 모듈만 본다
            names = [x for x in names if x != "baseline.llm"]
            assert not any(x in name.split(".") for name in names for x in ("demo", "baseline", "sim", "generator")), f.name
            if isinstance(n, ast.Constant) and isinstance(n.value, str):
                assert n.value not in ("truth", "hidden_facts", "goal_intent", "user_sim"), f.name


def test_judge_may_close_what_the_engine_calls_solved():
    """방학·연말처럼 상황이 끝나 줄어든 것을 성과로 세지 않으려고 해결을 종료로 바꿀 수 있다."""
    class Engine(NullEngine):
        def ledger(self, view, kind):
            return [{"issue_id": "I1", "feedback_at": view.cutoff, "status": "해결", "direction": None, "value": 0, "base": 10,
                     "close_reason": None}]

    b = Brain(onboarding=Draft(message="확인했어요", adopt=[adopt()]),
              reviews=[Draft(message="확인했어요", close=[{"issue_id": "I1", "reason": "방학이라 줄었다"}])])
    r = live(b, Engine()).weekly(SUN)
    assert not r["meta"].get("safe")
    assert len(r["issues"]) == 1 and r["issues"][0]["status"] == "종료" and "실제 해결 확인과는 별도" in r["issues"][0]["close_reason"]


def test_goal_proposal_is_dropped_without_goal_questions_unless_hinted():
    from spending_agent.coach.brains import Draft as D

    class B(Brain):
        def onboarding(self, board, problems):
            return D(message="확인했어요", goal_proposal={"name": "여행", "amount": 2_000_000, "deadline": "2027-06-30"})

    def goal(**kw):
        sv = CoachService(Store(), "u1", NullEngine(), B(), **kw)
        sv.connect(["거래"], ACC, HISTORY, D0)
        while (qs := sv.questions(D0)):
            for q in qs:
                sv.answer(q["question_id"], D0, choices=[UNKNOWN])
        return sv.onboarding(D0)["goal_proposal"]

    assert goal(ask_goal=False) is None                    # 묻지 않은 목표는 지어내지 않는다
    assert goal(ask_goal=False, goal_hint=True)["name"] == "저축 목표"    # 사용자 근거 없는 이름을 모델이 붙이지 않는다


def test_a_comment_rewritten_before_the_check_is_read_once_with_the_last_text():
    """저장한 글을 고쳐 쓰면 낡은 글은 판단 구간에 가지 않고, 메모도 마지막 글이다."""
    b = Brain(labels={"고쳐 쓴 글": "귀찮아서"})
    sv = live(b)
    sv.add_day([row("N1", "2026-12-02")], "2026-12-02T10:00:00")
    sv.comment("N1", "처음 쓴 글", "2026-12-02T13:00:00")
    sv.comment("N1", "고쳐 쓴 글", "2026-12-02T14:00:00")
    r = sv.weekly(SUN)
    assert [c[0] for c in b.label_calls] == [["고쳐 쓴 글"]]               # 판단 구간은 마지막 글만 읽는다
    assert [c["text"] for c in b.boards[-1].new_comments] == ["고쳐 쓴 글"]
    assert next(x for x in sv.store.view("2026-12-08").rows if x["거래ID"] == "N1")["메모"] == "고쳐 쓴 글" and r["kind"] == "weekly"
