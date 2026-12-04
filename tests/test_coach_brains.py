"""coach 판단 구간: 게이트, LLM 루프, 정보 차단, 싱글, 멀티(바통·승인·이의·한도·재검토), N1~N3 완주. 모두 가짜 LLM."""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import pathlib
import re

import pytest
from consent_helpers import allowed_ai

from spending_agent.baseline.llm import ScriptedLLM, Step, ToolCall
from spending_agent.coach import money
from spending_agent.coach.brains import Draft, EmptyBrain, gates, prompts, sight, toolbox
from spending_agent.coach.brains.loop import MAX_BLOCKED, MAX_STEPS, Meter, Move, Tool, parse_json, talk, turn
from spending_agent.coach.brains.multi import MultiBrain
from spending_agent.coach.brains.single import SingleBrain
from spending_agent.coach.engine import NullEngine
from spending_agent.coach.engine.rules import RuleEngine
from spending_agent.coach.service import UNKNOWN, CoachService
from spending_agent.coach.sim import stub
from spending_agent.coach.sim import world as W
from spending_agent.coach.sim.run import simulate
from spending_agent.coach.sim.user import User
from spending_agent.coach.store import Store
from spending_agent.coach.types import Board

D0 = "2026-12-01T00:00:00"
SUN, SUN2, MONTH = dt.date(2026, 12, 6), dt.date(2026, 12, 13), dt.date(2026, 12, 31)
GOAL = {"name": "여행", "amount": 1_000_000, "deadline": "2027-04-30", "current_saved": 0}
SECRET = "비밀하소연"                         # 유저의 원문에만 들어 있는 말. 판단에게 보이면 안 된다
PERSONAS = ("N1", "N2", "N3", "N4", "N5")


@pytest.fixture(autouse=True)
def unit_egress_permission():
    with allowed_ai():
        yield


def row(tid, day, use="배달", name="한끼배달", amount=-20_000, time="19:00"):
    return {"거래ID": tid, "날짜": day, "시간": time, "타입": "지출", "대분류": "식비", "소분류": use, "내용": name, "금액": amount,
            "결제수단": "카드", "메모": ""}


def history():
    days = [dt.date(2026, 9, 1) + dt.timedelta(days=d) for d in range(91)]
    out = [row(f"H{n}", d.isoformat()) for n, d in enumerate(days) if d.weekday() in (1, 5)]
    return out + [row(f"P{n}", d.isoformat(), "택시", "모두택시", -10_000, "09:00") for n, d in enumerate(days) if d.weekday() in (0, 3)]


class Fixed(EmptyBrain):
    """정해 둔 Draft 를 차례로 낸다."""
    name = "fixed"

    def __init__(self, *drafts, onboarding=None, labels=None):
        self.drafts, self.first, self.names, self.boards = list(drafts), onboarding, labels or {}, []

    def label(self, view, comments, known):
        return [{"comment_id": c["comment_id"], "purpose": None, "reason": self.names.get(c["text"])} for c in comments]

    def onboarding(self, board, problems):
        self.boards.append(board)
        return self.first or Draft(message="안녕하세요")

    def review(self, board, problems):
        self.boards.append(board)
        d = self.drafts.pop(0) if self.drafts else Draft(message="확인했어요")
        return d(board) if callable(d) else d


KEEP = "바디핏이요."


def start(brain, engine=None, keep=KEEP, reasons=UNKNOWN, text=""):
    """연결 → 답 → 온보딩 → 목표. 지키고 싶은 지출 = keep, 이유 질문에는 reasons 를 고른다 (또는 text 를 쓴다)."""
    sv = CoachService(Store(), "u", engine or RuleEngine(), brain)
    sv.connect(["거래", "가맹점"], [], history(), D0)
    sv.set_ai_consent(True, ["거래", "가맹점"], D0)
    while (qs := sv.questions(D0)):
        for q in qs:
            if q["kind"] == "fixed" and q["target"] == "지키고 싶은 지출":
                sv.answer(q["question_id"], D0, text=keep)
            elif q["kind"] == "reason" and text:
                sv.answer(q["question_id"], D0, text=text)
            elif q["kind"] == "goal":
                sv.answer(q["question_id"], D0, text="여행, 1,000,000원, 2027-04-30까지요.")
            else:
                sv.answer(q["question_id"], D0, choices=[reasons])
    sv.onboarding(D0)
    sv.set_goal(at="2026-12-01T00:10:00", **GOAL)
    return sv


def live_week(sv, upto=SUN, comment="귀찮아서", use="배달"):
    """그 주에 배달 3번 + 코멘트."""
    for n in range(3):
        d = upto - dt.timedelta(days=4 - n)
        sv.add_day([row(f"L{d}", d.isoformat(), use)], f"{d}T21:00:00")
        sv.comment(f"L{d}", comment, f"{d}T22:00:00")


ADOPT = Draft(message="확인했어요", adopt=[{"candidate_id": "K1", "certainty": "잠정"}, {"candidate_id": "K2", "certainty": "잠정"}])


def board_of(sv, day=SUN):
    """그 피드백의 작업판을 얻는다 (저장하지 않음)."""
    class Stop(Exception):
        pass

    got = []

    class Spy(Fixed):
        def review(self, board, problems):
            got.append(board)
            raise Stop

    keep, names = sv.brain, getattr(sv.brain, "names", {})
    sv.brain = Spy(labels=names)
    with pytest.raises(Stop):
        sv.feedback(day)
    sv.brain = keep
    return got[0]


@pytest.fixture
def board():
    """배달(I1, 확정할 수 있음)과 택시(I2)가 잠정 쟁점인 첫 주."""
    sv = start(Fixed(onboarding=ADOPT, labels={"귀찮아서": "귀찮음"}))
    live_week(sv)
    b = board_of(sv)
    assert [(i["issue_id"], i["target"], i["certainty"]) for i in b.view.issues] == [("I1", "배달", "잠정"), ("I2", "택시", "잠정")]
    return b


def prop(issue="I1", target="배달", action="줄이기", strength=None, text="줄여 볼까요?"):
    return {"issue_id": issue, "target": target, "action": action, "strength": {"per_week": 1} if strength is None else strength, "text": text}


def ok(d, b):
    return gates.check(d, b)


# ================================================================ 게이트: 제안
def test_good_proposal_passes(board):
    assert ok(Draft(message="확인했어요", confirm=["I1"], proposals=[prop()]), board) == []


@pytest.mark.parametrize(("p", "why"), [
    (prop(issue="I2", target="택시"), "잠정 쟁점"),
    (prop(issue="I9"), "열려 있지 않은"),
    (prop(action="아끼기"), "행동은"),
    (prop(strength={}), "강도"),
    (prop(strength={"per_week": 0}), "강도"),
    (prop(strength={"per_week": True}), "강도"),
    (prop(strength={"per_week": 30}), "강도"),
    (prop(action="상한 정하기"), "강도"),
    (prop(action="바꾸기", strength={"to": "가" * 21}), "강도"),
    (prop(action="목표 조정", strength={"deadline": "언젠가"}), "강도"),
    (prop(action="해지", target="없는가게", strength={}), "내역에 있는 이름"),
    (prop(text=" "), "문장이 없다"),
])
def test_bad_proposal_is_blocked(board, p, why):
    assert any(why in x for x in ok(Draft(message="확인했어요", confirm=["I1"], proposals=[p]), board))


@pytest.mark.parametrize(("target", "action", "blocked"), [
    ("배달", "줄이기", False), ("배달 · 귀찮음", "줄이기", False), ("한끼배달", "줄이기", False), ("배달 · 낮 배달", "줄이기", True),
    ("낮 배달", "끊기", True), ("배달 · 낮 배달", "상한 정하기", True), ("배달 · 낮 배달", "바꾸기", True), ("배달 · 낮 배달", "경비 청구", True),
    ("여행 적금", "저축 늘리기", True), ("여행", "저축 늘리기", False), ("여행 목표", "목표 조정", False)])
def test_proposal_target_must_be_real(board, target, action, blocked):
    strength = {"줄이기": {"per_week": 1}, "상한 정하기": {"amount": 30000}, "바꾸기": {"to": "집밥"}, "저축 늘리기": {"amount": 30000},
                "목표 조정": {"deadline": "2027-06-30"}}.get(action, {})
    got = ok(Draft(message="확인했어요", confirm=["I1"], proposals=[prop(target=target, action=action, strength=strength)]), board)
    assert any("실제로 있는" in x for x in got) == blocked and (blocked or got == [])


@pytest.mark.parametrize("p", [prop(action="끊기", strength={}), prop(action="상한 정하기", strength={"amount": 30000}),
                               prop(action="바꾸기", strength={"to": "집밥"}), prop(action="해지", target="한끼배달", strength={}),
                               prop(action="목표 조정", strength={"deadline": "2027-06-30"})])
def test_every_action_has_its_own_strength(board, p):
    assert ok(Draft(message="확인했어요", confirm=["I1"], proposals=[p]), board) == []


def test_too_many_or_duplicate_proposals(board):
    many = [prop(strength={"per_week": n}, action=a) for n, a in ((1, "줄이기"), (1, "끊기"), (1, "바꾸기"), (1, "경비 청구"))]
    many[2]["strength"] = {"to": "집밥"}
    assert any("3개까지" in x for x in ok(Draft(message="확인했어요", confirm=["I1"], proposals=many), board))
    assert any("두 번" in x for x in ok(Draft(message="확인했어요", confirm=["I1"], proposals=[prop(), prop(text="또")]), board))


@pytest.mark.parametrize(("keep", "blocked"), [("배달은 줄이기 싫어요", True), ("한끼배달이요", True), ("커피요", False)])
def test_protected_spending_is_not_cut(keep, blocked):
    sv = start(Fixed(onboarding=ADOPT, labels={"귀찮아서": "귀찮음"}), keep=keep)
    live_week(sv)
    bad = ok(Draft(message="확인했어요", confirm=["I1"], proposals=[prop()]), board_of(sv))
    assert any("지키고 싶은" in x for x in bad) == blocked
    # 줄이는 제안이 아니면 막지 않는다
    assert ok(Draft(message="확인했어요", confirm=["I1"], proposals=[prop(action="저축 늘리기", strength={"amount": 10000})]), board_of(sv)) == []


def after_reaction(decision, day=SUN2):
    sv = start(Fixed(Draft(message="확인했어요", confirm=["I1"], proposals=[prop()]), onboarding=ADOPT, labels={"귀찮아서": "귀찮음"}))
    live_week(sv)
    s = sv.weekly(SUN)["proposals"][0]
    if decision:
        sv.react(s["proposal_id"], decision, f"{SUN}T21:30:00")
    return sv


@pytest.mark.parametrize(("decision", "action", "days", "blocked"), [
    ("거절", "줄이기", 7, True), ("거절", "끊기", 7, True), ("보류", "줄이기", 7, True), ("보류", "끊기", 7, False),
    (None, "줄이기", 7, True), ("수락", "줄이기", 7, True), ("거절", "줄이기", 55, True), ("거절", "줄이기", 56, False),
    ("보류", "줄이기", 13, True), ("보류", "줄이기", 14, False)])
def test_cooldown(decision, action, days, blocked):
    sv = after_reaction(decision)
    at = f"{SUN + dt.timedelta(days=days)}T21:00:00"
    b = Board("weekly", sv.store.view(at), None)
    assert bool(gates.cooling(b, "배달", action)) == blocked
    assert not gates.cooling(b, "택시", action)


@pytest.mark.parametrize(("state", "days", "blocked"), [("지킴", 60, True), ("아직 모름", 60, True), ("안 지킴", 20, True), ("안 지킴", 28, False),
                                                        ("일부 지킴", 28, False)])
def test_kept_proposal_is_not_made_again(state, days, blocked):
    sv = after_reaction("수락")
    b = Board("weekly", sv.store.view(f"{SUN + dt.timedelta(days=days)}T21:00:00"), None, follow_ups=[{"proposal_id": "S1", "state": state}])
    assert bool(gates.cooling(b, "배달", "줄이기")) == blocked


class Watch:
    """가짜 LLM 이 받은 자료를 남긴다."""
    model, seen = "stub", []

    def step(self, system, transcript, tools):
        self.seen.append(stub.read_task(transcript)[1])
        return stub.policy(system, transcript, tools)


def test_resting_proposal_is_blocked_by_the_gate():
    sv = after_reaction("거절")
    live_week(sv, SUN2)
    b = board_of(sv, SUN2)
    assert any("거절한 제안" in x for x in ok(Draft(message="확인했어요", proposals=[prop()]), b))
    assert any("배달 줄이기" in x for x in sight.resting(b))


@pytest.mark.parametrize(("decision", "whole"), [("거절", True), ("보류", False), ("수락", False)])
def test_a_refusal_says_it_covers_every_action(decision, whole):
    """거절은 그 대상 전체를 막는데 행동 하나만 막힌 것처럼 말하면 행동만 바꿔 다시 낸다 (N1 점검에서 나온 문제)."""
    b = Board("weekly", after_reaction(decision).store.view(f"{SUN2}T21:00:00"), None)
    why = gates.cooling(b, "배달", "줄이기")
    assert ("다른 행동으로도" in why) == whole and any(("다른 행동으로도" in x) == whole for x in sight.resting(b))


def test_coach_is_told_what_it_may_point_at():
    """제안 대상으로 적을 수 있는 것을 보여 준다. 답으로만 말한 이유는 없고, 틀리면 고를 수 있는 것을 알려 준다."""
    sv = start(Fixed(onboarding=ADOPT, labels={"귀찮아서": "귀찮음"}), text="야근이 많아서")
    live_week(sv)
    b = board_of(sv)
    case = lambda d: next(c for c in d["cases"] if c["issue_id"] == "I1")
    assert case(sight.for_coach(b, {}))["targets"] == case(sight.for_single(b))["targets"] == ["배달", "배달 · 귀찮음"]
    assert "targets" not in case(sight.for_judge(b))
    for t in case(sight.for_coach(b, {}))["targets"]:
        assert ok(Draft(message="확인했어요", confirm=["I1"], proposals=[prop(target=t)]), b) == []
    why = ok(Draft(message="확인했어요", confirm=["I1"], proposals=[prop(target="배달 · 야근")]), b)
    assert why == ["제안 대상은 쟁점의 대상이거나 실제로 있는 용도·가맹점·이유여야 한다: 배달 · 야근 (고를 수 있는 것: 배달, 배달 · 귀찮음)"]
    assert gates.targets_of({"target": "배달 · 귀찮음"}, b.view) == ["배달 · 귀찮음"]
    assert "targets 에 있는 것" in prompts.PROPOSE


def test_subscription_targets_are_the_payments():
    run = simulate("N1", lambda w: SingleBrain(Watch(), RuleEngine()), until=dt.date(2026, 12, 13))
    seen = [c for d in Watch.seen for c in d.get("cases", []) if c["type"] == "정기결제 중복"]
    assert run.reports and seen and all(set(c["targets"]) > {c["target"]} for c in seen)


# ================================================================ 게이트: 숫자와 글
@pytest.mark.parametrize(("text", "blocked"), [
    ("배달은 20,000원이에요", True),                  # 값이 같아도 대상·기간은 ID에 묶어서 인용
    ("배달은 23,450원이에요", True),                  # 없는 값
    ("60,000원을 썼어요", True),
    ("3번 시켰어요", True),
    ("6.0만 원쯤이에요", True),
    ("12월 6일이에요", True),
    ("지난 내역을 확인했어요", False),
])
def test_numbers_must_come_from_the_board(board, text, blocked):
    bad = ok(Draft(message=text), board)
    assert bool(bad) == blocked, bad


def test_transaction_ids_do_not_allow_numbers(board):
    b = dataclasses.replace(board, candidates=[{"candidate_id": "K99", "type": "t", "target": "x", "evidence": ["T7777"], "value": 1, "base": None}])
    assert any("7777" in x for x in ok(Draft(message="7777원"), b))
    b = dataclasses.replace(board, patterns=[{"use": "배달", "reasons": [{"tx": ["T7777"], "comment_ids": ["C8888"]}]}])
    assert any("7777, 8888" in x for x in ok(Draft(message="7777원 8888원"), b))


def test_money_requires_a_bound_reference_even_when_the_value_is_known(board):
    assert ok(Draft(message="81,234원 줄어요", seen=[{"effect": {"monthly": 81234}}]), board)
    p = prop(action="상한 정하기", strength={"amount": 45000}, text="상한을 정해 볼까요?")
    assert ok(Draft(message="45,000원 상한은 어때요?", confirm=["I1"], proposals=[p]), board)
    assert ok(Draft(message="1,000,000원을 모으고 싶다고 하셨어요"), board)
    ref = next(f.token for f in money.catalog(board).values() if f.metric == "goal_amount")
    assert ok(Draft(message=ref, confirm=["I1"], proposals=[p]), board) == []
    assert any("77,000" in x or "77000" in x for x in ok(Draft(message="확인했어요", confirm=["I1"], proposals=[prop(text="77,000원 아껴요")]), board))
    q = {"target": "배달", "text": "배달은 왜", "options": ["99,999원이라서"]}
    assert any("99999" in x for x in ok(Draft(message="확인했어요", questions=[q]), board))


@pytest.mark.parametrize(("d", "why"), [
    (Draft(message="핑계는 그만"), "비난"),
    (Draft(message="확인했어요", questions=[{"target": "배달", "text": "변명인가요?"}]), "비난"),
    (Draft(message="外食が多い"), "한국어"),
    (Draft(message="カフェ"), "한국어"),
    (Draft(message="가" * 901), "900자"),
    (Draft(message="확인했어요", questions=[{"target": "배달", "text": "왜?", "options": list("가나다라마바사")}]), "보기는"),
    (Draft(message="확인했어요", questions=[{"text": "왜?"}]), "대상과 문장"),
    (Draft(message="확인했어요", addressed=["S9"]), "수락한 제안이 아니다"),
])
def test_bad_text_is_blocked(board, d, why):
    assert any(why in x for x in ok(d, board))


def test_onboarding_does_not_talk_about_trends_and_checks_the_goal(board):
    b = dataclasses.replace(board, kind="onboarding", ledger=[], follow_ups=[])
    assert any("추세" in x for x in ok(Draft(message="배달이 늘고 있어요"), b))
    assert not any("추세" in x for x in ok(Draft(message="배달이 늘고 있어요"), board))
    good = {"name": "여행", "amount": 1_000_000, "deadline": "2027-04-30"}
    assert ok(Draft(message="확인했어요", goal_proposal=good), b) == []
    for change in ({"amount": 0}, {"amount": "백만"}, {"amount": True}, {"name": ""}, {"deadline": "2026-12-01"}, {"deadline": None}):
        assert any("목표안" in x for x in ok(Draft(message="확인했어요", goal_proposal={**good, **change}), b)), change
    assert any("모두 잠정" in x for x in ok(Draft(message="확인했어요", adopt=[{"type": "t", "target": "x", "certainty": "확정", "evidence": ["H0"]}]), b))


# ================================================================ 게이트: 쟁점과 형식
def test_confirm_needs_comments_or_an_answer(board):
    assert ok(Draft(message="확인했어요", confirm=["I1"]), board) == []                 # 배달: 이유를 단 코멘트 3건
    assert any("확정할 근거" in x for x in ok(Draft(message="확인했어요", confirm=["I2"]), board))      # 택시: 없음
    two = {k: v for n, (k, v) in enumerate(board.view.labels.items()) if n < 2}
    few = dataclasses.replace(board, view=dataclasses.replace(board.view, labels=two))
    assert any("확정할 근거" in x for x in ok(Draft(message="확인했어요", confirm=["I1"]), few))
    adopt = {"type": "습관 지출", "target": "편의점", "certainty": "확정", "evidence": ["H0"]}
    assert any("확정할 근거" in x for x in ok(Draft(message="확인했어요", adopt=[adopt]), board))
    assert ok(Draft(message="확인했어요", adopt=[{**adopt, "certainty": "잠정"}]), board) == []
    assert ok(Draft(message="확인했어요", adopt=[{**adopt, "type": "새 결제"}]), board) == []             # 거래로 확정할 수 있는 유형


def test_answer_to_a_reason_question_confirms_but_unknown_does_not():
    said = start(Fixed(onboarding=ADOPT), text="귀찮아서요")
    assert ok(Draft(message="확인했어요", confirm=["I1", "I2"]), board_of(said)) == []
    dunno = start(Fixed(onboarding=ADOPT))
    assert len(ok(Draft(message="확인했어요", confirm=["I1", "I2"]), board_of(dunno))) == 2


def test_verdicts_contexts_and_relabels(board):
    v = {"issue_id": "I1", "reason": "귀찮음", "verdict": "인정 안 함", "evidence": ["C1"]}
    assert ok(Draft(message="확인했어요", verdicts=[v]), board) == []
    assert any("두 번" in x for x in ok(Draft(message="확인했어요", verdicts=[v, {**v, "verdict": "인정"}]), board))
    assert any("판정은" in x for x in ok(Draft(message="확인했어요", verdicts=[{**v, "reason": " "}]), board))
    assert any("판정은" in x for x in ok(Draft(message="확인했어요", verdicts=[{**v, "reason": "가" * (gates.LABEL_MAX + 1)}]), board))
    assert any("의도 이름" in x for x in ok(Draft(message="확인했어요", verdicts=[{**v, "reason": "피곤"}]), board))      # 그 쟁점의 의도만 판정한다
    silent = dataclasses.replace(board, view=dataclasses.replace(board.view, labels={}))
    said = {**v, "reason": "가" * gates.LABEL_MAX, "evidence": ["Q4"]}
    assert ok(Draft(message="확인했어요", verdicts=[said]), silent) == []                                                 # 코멘트의 의도가 아직 없으면 답의 말
    assert any("코멘트나 답" in x for x in ok(Draft(message="확인했어요", verdicts=[{**v, "evidence": ["H0"]}]), board))
    taxi = {**v, "issue_id": "I2"}                                          # 배달의 코멘트를 택시 쟁점의 근거로
    assert any("그 쟁점의 지출" in x for x in ok(Draft(message="확인했어요", verdicts=[taxi]), board))
    assert ok(Draft(message="확인했어요", verdicts=[{**taxi, "evidence": ["Q4"]}]), board) == []           # 답만 들었으면 따지지 않는다
    c = {"text": "시험기간", "start": "2026-12-01", "end": "2026-12-18", "ref": "C1"}
    assert ok(Draft(message="확인했어요", contexts=[c, {**c, "ref": "Q1", "end": None}]), board) == []
    for change in ({"ref": "C99"}, {"text": ""}, {"text": "가" * 61}, {"start": "어제"}, {"start": None}, {"end": "곧"}, {"text": "試験"}):
        assert any("맥락" in x for x in ok(Draft(message="확인했어요", contexts=[{**c, **change}]), board)), change


@pytest.mark.parametrize("d", [
    Draft(message="확인했어요", adopt="K1"), Draft(message="확인했어요", proposals=["줄이기"]), Draft(message="확인했어요", confirm=[{"issue_id": "I1"}]),
    Draft(message=None), Draft(message="확인했어요", verdicts=[{"issue_id": "I1", "reason": "r", "verdict": "인정", "evidence": "C1"}]),
    Draft(message="확인했어요", verdicts=[{"issue_id": "I1", "reason": "r", "verdict": "인정", "evidence": [{"id": "C1"}]}]),
    Draft(message="확인했어요", proposals=[prop(strength=["주 1회"])]), Draft(message="확인했어요", questions=[{"target": "t", "text": "?", "options": "네"}]),
    Draft(message="확인했어요", goal_proposal="여행"), Draft(message="확인했어요", close=[{"issue_id": ["I1"], "reason": "끝"}]),
    Draft(message="확인했어요", relabels=["C1"]), Draft(message="확인했어요", adopt=[{"candidate_id": {}, "certainty": "잠정", "evidence": [[]]}]),
])
def test_malformed_output_is_a_problem_not_a_crash(board, d):
    assert ok(d, board)


def test_issue_revived_by_the_engine_can_be_discussed(board):
    """해결됐다가 코드가 되살린 쟁점은 제안·종료할 수 있다."""
    v = dataclasses.replace(board.view, ledger=({"issue_id": "I1", "feedback_at": "x", "status": "해결", "direction": None, "value": 0,
                                                 "base": 1, "close_reason": None},),
                            issues=tuple({**i, "certainty": "확정"} for i in board.view.issues))
    b = dataclasses.replace(board, view=v, ledger=[{"issue_id": "I1", "feedback_at": v.cutoff, "status": "유지", "direction": "나빠짐",
                                                    "value": 5, "base": 1, "close_reason": None}])
    assert ok(Draft(message="확인했어요", proposals=[prop()]), b) == []
    assert ok(Draft(message="확인했어요", close=[{"issue_id": "I1", "reason": "끝남"}]), b) == []
    assert ok(Draft(message="확인했어요", proposals=[prop()]), dataclasses.replace(b, ledger=[]))
    assert [i["issue_id"] for i in sight.issues(b)] == ["I1", "I2"]


# ================================================================ 되돌리지 않고 다듬기
def test_labels_are_cleaned_by_code():
    cs = [{"comment_id": f"C{n}", "tx_id": "t", "written_at": "", "text": t}
          for n, t in enumerate(["그냥", "비 와서", "길다", "漢字", "빠짐", "음..", "약속"])]
    got = gates.clean_labels(cs, [{"comment_id": "C0", "reason": "귀찮음"}, {"comment_id": "C1", "reason": " 비 ", "purpose": "택시"},
                                  {"comment_id": "C2", "reason": "가" * 13}, {"comment_id": "C3", "reason": "雨"},
                                  {"comment_id": "C5", "reason": "음"}, {"comment_id": "C6", "reason": "모름"}, "엉뚱", {"comment_id": "C99"}])
    assert [(x["comment_id"], x["reason"]) for x in got] == [("C0", None), ("C1", "비"), ("C2", None), ("C3", None), ("C4", None), ("C5", None),
                                                             ("C6", None)]
    assert got[1]["purpose"] == "택시"
    assert [x["reason"] for x in gates.clean_labels(cs, "엉뚱")] == [None] * 7


def test_questions_are_cleaned_by_code():
    items = [{"target": "택시", "count": 10, "tx": ["T7777"]}, {"target": "배달", "count": 2}, {"target": "카페", "count": 3}, {"target": "옷", "count": 1}]
    got = gates.clean_questions(items, [
        {"target": "택시", "text": "택시를 10번 타셨네요. 왜요?", "options": ["비", "비", "핑계", "늦잠", 3, "  "]},
        {"target": "배달", "text": "배달이 늘고 있네요?"}, {"target": "카페", "text": "카페 7777번"}, {"target": "없는 것", "text": "?"}])
    assert [q["target"] for q in got] == ["택시", "배달", "카페", "옷"]
    assert "택시" in got[0]["text"] and "10" not in got[0]["text"] and got[0]["options"] == ["비", "늦잠"]
    assert all(q["target"] in q["text"] and "7777" not in q["text"] and "늘고" not in q["text"] for q in got)
    assert all(q["multi"] for q in got) and gates.clean_questions(items, None)[0]["options"] == []


def test_statements_without_grounds_are_dropped(board):
    month = board.view.facts["habits"][0]["monthly"]
    got = gates.clean_statements([{"target": "배달", "text": f"배달에 한 달 {month:,}원 써요."}, {"target": "배달", "text": "배달에 한 달 1원짜리 99,999원 써요."},
                                  {"target": "배달", "text": "배달이 점점 늘어요."}, {"text": ""}, "x", {"text": "주말에 많아요."}], board.view)
    assert len(got) == 1 and "사유를 확인하며" in got[0]["text"] and "주말에 많" not in got[0]["text"] and got[0]["target"] == "확인"


# ================================================================ 흐름에 붙은 것
def test_spare_question_is_asked_once_and_only_when_something_is_unknown():
    class Many(NullEngine):
        def pick_questions(self, view, limit):
            return [{"target": f"용도{i}"} for i in range(9)][:limit]

    for pick, n in ((UNKNOWN, 6), (None, 5)):
        sv = CoachService(Store(), "u", Many(), EmptyBrain())
        sv.connect(["거래"], [], history(), D0)
        while (qs := sv.questions(D0)):
            for q in qs:
                sv.answer(q["question_id"], D0, **({"choices": [pick]} if pick and q["target"] == "용도2" else {"text": "그래서"}))
        assert [q["target"] for q in sv.store.questions(D0) if q["kind"] == "reason"] == [f"용도{i}" for i in range(n)]


def test_proposal_gets_its_effect_from_the_engine():
    sv = start(Fixed(Draft(message="확인했어요", confirm=["I1"], proposals=[prop()]), onboarding=ADOPT, labels={"귀찮아서": "귀찮음"}))
    live_week(sv)
    p = sv.weekly(SUN)["proposals"][0]
    assert p["effect"]["monthly"] == round(20_000 * 1 * 30 / 7) and "20,000" in p["effect"]["calc"]


def test_goal_proposal_gets_its_plan_from_the_engine():
    g = {"name": "여행", "amount": 1_000_000, "deadline": "2027-04-30"}
    sv = CoachService(Store(), "u", RuleEngine(), Fixed(onboarding=Draft(message="확인했어요", goal_proposal={**g, "plan": "내 맘대로"})))
    sv.connect(["거래"], [{"account_id": "s", "institution": "은행", "kind": "적금", "balance": 100_000, "as_of": D0}], history(), D0)
    while (qs := sv.questions(D0)):
        for q in qs:
            sv.answer(q["question_id"], D0, choices=[UNKNOWN])
    plan = sv.onboarding(D0)["goal_proposal"]["plan"]
    assert plan["monthly_target"] == 180_000 and plan["current_saved"] == 100_000          # (100만 − 10만) ÷ 5달
    assert plan["gap"] == plan["monthly_target"] - plan["leftover"]


def test_relabels_are_used_from_the_next_feedback():
    fix = Draft(message="확인했어요", relabels=[{"comment_id": "C1", "purpose": None, "reason": "야근"}, {"comment_id": "C99", "reason": "x"}])
    b = Fixed(fix, Draft(message="확인했어요", relabels=[{"comment_id": "C2", "reason": "약속"}]), onboarding=ADOPT, labels={"귀찮아서": "귀찮음"})
    sv = start(b)
    live_week(sv)
    sv.weekly(SUN)
    assert [r["reason"] for r in b.boards[1].patterns[0]["reasons"]] == ["귀찮음"]             # 이번 집계는 그대로
    assert sv.store.view("2026-12-07").labels["C1"]["reason"] == "야근"
    sv.weekly(SUN2)
    v = sv.store.view("2026-12-14")
    assert [v.labels[c]["reason"] for c in ("C1", "C2", "C3")] == ["야근", "약속", "귀찮음"] and "C99" not in v.labels


def test_changed_answer_replaces_the_old_context():
    sv = start(Fixed())
    q = next(q for q in sv.store.questions(D0) if q["target"] == "생활")
    for n, text in enumerate(("야근이 잦아요", "이직했어요")):
        sv.answer(q["question_id"], f"2026-12-02T0{n}:00:00", text=text)
    assert [c["text"] for c in sv.store.view("2026-12-03").contexts if c["ref"] == q["question_id"]] == ["생활: 이직했어요"]


def test_board_carries_follow_ups_and_tone_and_report_keeps_them():
    sv = start(Fixed(Draft(message="확인했어요", confirm=["I1"], proposals=[prop()]), Draft(message="확인했어요"), Draft(message="확인했어요", addressed=["S1"]),
                     onboarding=ADOPT, labels={"귀찮아서": "귀찮음"}))
    live_week(sv)
    sv.react(sv.weekly(SUN)["proposals"][0]["proposal_id"], "수락", f"{SUN}T21:30:00")
    for w in (1, 2):                                              # 평소보다 더 시킨다
        for n in range(5):
            d = SUN + dt.timedelta(days=7 * w - 6 + n)
            sv.add_day([row(f"M{d}", d.isoformat())], f"{d}T21:00:00")
        r = sv.weekly(SUN + dt.timedelta(days=7 * w))
    assert [(f["proposal_id"], f["state"]) for f in r["follow_ups"]] == [("S1", "안 지킴")] and r["addressed"] == ["S1"]
    assert r["tone"]["level"] in (1, 2, 3) and "배달 제안을 안 지킴" in r["tone"]["why"]


# ================================================================ LLM 루프
def scripted(*steps):
    queue = list(steps)
    return ScriptedLLM(lambda s, t, tools: queue.pop(0) if queue else Step(text="{}"))


ECHO = Tool("echo", "", {}, lambda a: {"got": a["x"] + 1})


def test_parse_json_takes_the_first_object():
    assert parse_json('설명 {"a": {"b": 1}} 뒤') == {"a": {"b": 1}}
    assert parse_json('{깨짐} {"a": 1}') == {"a": 1}
    assert parse_json("[1, 2]") is None and parse_json("없음") is None


def test_arguments_are_not_grounds():
    out = {"effect": {"monthly": 12000, "calc": "평소 월 62,000, 상한 50,000, 줄어드는 돈 12,000"}, "rows": [{"거래ID": "T7777", "금액": -9000}]}
    got = gates.grounds(out, {"amount": 50000, "use": "77번"})
    assert "62,000" in got and "12,000" in got and "-9000" in got and "50,000" not in got and "7777" not in got
    assert "50,000" in gates.grounds(out, {"per_week": 1})


def test_talk_runs_tools_and_records_results():
    llm = scripted(Step(calls=[ToolCall("1", "echo", {"x": 7}), ToolCall("2", "nope", {}), ToolCall("3", "echo", {})]), Step(text='{"done": 1}'))
    meter, seen, t = Meter(), [], [{"role": "user", "text": "q"}]
    assert talk(llm, "single", "s", t, [ECHO], meter, seen) == {"done": 1}
    assert seen == ['{"got": 8}'] and meter.calls == 2 and meter.tools == 3 and meter.by_role == {"single": 2}
    outs = [json.loads(x["output"]) for x in t if x["role"] == "tool"]
    assert outs[0] == {"got": 8} and "없는 도구" in outs[1]["error"] and "인자" in outs[2]["error"]


def test_talk_stops_calling_tools_at_the_limit():
    llm = ScriptedLLM(lambda s, t, tools: Step(calls=[ToolCall("1", "echo", {"x": 1})]) if tools else Step(text='{"end": 1}'))
    meter = Meter()
    assert talk(llm, "single", "s", [], [ECHO], meter, []) == {"end": 1}
    assert meter.calls == MAX_STEPS + 1 and llm.inputs[-1]["tools"] == []


def test_talk_never_runs_forever():
    llm = ScriptedLLM(lambda s, t, tools: Step(calls=[ToolCall("1", "echo", {"x": 1})]))
    meter = Meter()
    assert talk(llm, "single", "s", [], [ECHO], meter, []) == {} and meter.calls == MAX_STEPS + 1


def test_talk_asks_once_more_when_it_is_not_json():
    assert talk(scripted(Step(text="음"), Step(text='{"a": 1}')), "r", "s", [], [], Meter(), []) == {"a": 1}
    llm = scripted(Step(text="음"), Step(text="흠"), Step(text='{"a": 1}'))
    assert talk(llm, "r", "s", [], [], Meter(), []) == {} and len(llm.inputs) == 2


# ================================================================ 정보 차단
def texts_of(llm, role):
    """그 역할이 본 모든 글 (자료와 도구 결과, 자기 답은 뺀다)."""
    out = []
    for x in llm.inputs:
        if stub.role_of(x["system"]) == role:
            out += [t.get("text") or t.get("output") or "" for t in x["transcript"] if t["role"] != "assistant"]
    return "\n".join(out)


def looks(tools):
    """자료 도구만 (차례를 끝내는 도구는 빼고)."""
    return [t for t in tools if not t["name"].startswith(("handoff_to_", "respond_to_"))]


def nosy(system, transcript, tools):
    """쓸 수 있는 자료 도구를 모두 한 번씩 부른 뒤 stub 처럼 답한다. 유저 이해는 원문을 옮기지 않고 이름으로 다듬는다."""
    name, d, _ = stub.read_task(transcript)
    tools = looks(tools)
    if tools and not any(t["role"] == "tool" for t in transcript):
        args = {"use": "배달", "issue_id": "I1", "target": "배달", "action": "줄이기", "per_week": 1, "amount": 1_000_000,
                "deadline": "2027-04-30", "weeks": 8}
        return Step(calls=[ToolCall(t["name"], t["name"], args) for t in tools])
    if name == "코멘트 읽기":
        return Step(text=json.dumps({"groups": [{"use": u["use"], "n": 1 if u["intents"] else None, "name": "귀찮음",
                                                 "comment_ids": [c["comment_id"] for c in u["comments"]]} for u in d["uses"]], "contexts": []}))
    if stub.role_of(system) == "reader" and "new_answers" in d:
        return stub.move("judge", {"contexts": [{"text": "배달: 귀찮음", "start": d["today"], "end": None, "ref": a["question_id"]} for a in d["new_answers"]]})
    return stub.policy(system, transcript, tools)


def run_two_months(blind=True):
    llm = ScriptedLLM(nosy)
    sv = start(MultiBrain(llm, RuleEngine(), blind=blind), text=f"{SECRET} 귀찮아서", keep=f"{SECRET} 바디핏")
    for w in range(4):
        sun = SUN + dt.timedelta(days=7 * w)
        live_week(sv, sun, f"{SECRET} 귀찮아서")
        r = sv.feedback(sun)
        for q in r["questions"]:
            sv.answer(q["question_id"], f"{sun}T22:30:00", text=f"{SECRET} 어쩔 수 없었어요")
        for p in r["proposals"]:
            sv.react(p["proposal_id"], "수락", f"{sun}T22:40:00")
    sv.monthly(MONTH)
    assert not any(r["meta"].get("safe") for r in sv.store.reports()), [r["meta"].get("gate") for r in sv.store.reports()]
    return llm, sv


@pytest.fixture(scope="module")
def blind_run():
    return run_two_months()


def test_judge_never_sees_what_the_user_wrote(blind_run):
    llm, _ = blind_run
    seen = texts_of(llm, "judge")
    assert seen and SECRET not in seen                              # 자료와 도구 결과 어디에도 원문이 없다
    assert "귀찮음" in seen and '"C1"' in seen                      # 이유 이름과 ID 는 본다
    assert "메모" not in seen
    assert SECRET in texts_of(llm, "reader") and SECRET in texts_of(llm, "coach")


def test_judge_sees_behavior_and_reader_does_not(blind_run):
    llm, _ = blind_run
    judge, reader, coach = (texts_of(llm, r) for r in ("judge", "reader", "coach"))
    for key in ('"promises"', '"forecast"', '"intents"', '"monthly_target"'):
        assert key in judge and (key not in reader or key == '"intents"')               # 유저 이해의 intents 는 이름과 예문이다 (횟수 없음)
    assert '"four_weeks"' in judge and '"four_weeks"' not in reader + coach and '"intents"' not in coach and '"use_detail"' not in coach and '"judged"' in coach
    reader_tasks = [t["text"] for x in llm.inputs if stub.role_of(x["system"]) == "reader" for t in x["transcript"]
                    if t["role"] == "user" and "[일] 코멘트 읽기" in t["text"]]
    assert reader_tasks and not any("20000" in t or "amount" in t.split("[자료]")[1] for t in reader_tasks)      # 금액을 못 본다


def test_reader_sees_words_without_amounts(board):
    d = sight.for_reader(board, board.new_comments)
    assert d["comments"][0]["text"] == "귀찮아서" and all("amount" not in c for c in d["comments"])
    assert all("amount" in c for c in sight.for_reader(board, board.new_comments, blind=False)["comments"])


def test_reader_sees_the_same_contexts_as_the_judge():
    """유저 이해가 원문 맥락을 보면 '이미 있다'고 다듬지 않고, 판단은 그 말을 영영 못 본다 (시험 실행에서 나온 결함)."""
    sv = start(Fixed(onboarding=ADOPT), text="야근이 많아서 어쩔 수 없이 시켜요")
    live_week(sv)
    b = board_of(sv)
    raw = [c["text"] for c in b.view.contexts if c["source"] == "answer"]
    assert raw and not any(t in json.dumps(sight.for_reader(b, [])["contexts"], ensure_ascii=False) for t in raw)
    assert sight.for_reader(b, [])["contexts"] == sight.for_judge(b)["contexts"]
    assert all(t in json.dumps(sight.for_reader(b, [])["answers"], ensure_ascii=False) for t in ["야근이 많아서"])       # 답 원문은 본다
    neat = {"context_id": "X9", "text": "배달: 야근", "start": "2026-12-01", "end": None, "source": "comment", "ref": "Q4", "certainty": "추정",
            "created_at": "2026-12-01T00:00:00"}
    b2 = dataclasses.replace(b, view=dataclasses.replace(b.view, contexts=(*b.view.contexts, neat)))
    assert "배달: 야근" in [c["text"] for c in sight.for_reader(b2, [])["contexts"]]
    assert raw[0] in [c["text"] for c in sight.for_reader(b, [], blind=False)["contexts"]]


def test_coach_sees_what_the_judge_just_decided(board):
    """판단이 이번에 확정·종료한 것은 저장 전이라도 코치에게 그렇게 보인다 (싱글은 자기가 정해 이미 안다)."""
    seen = lambda judged: {i["issue_id"]: i["certainty"] for i in sight.for_coach(board, judged)["cases"]}
    assert seen({}) == {"I1": "잠정", "I2": "잠정"}
    assert seen({"confirm": ["I1"], "close": [{"issue_id": "I2", "reason": "끝"}]}) == {"I1": "확정"}
    assert seen({"confirm": ["I2"]})["I2"] == "잠정"                          # 확정할 근거가 없는 것은 게이트가 되돌리므로 그대로
    assert seen({"confirm": "I1", "close": [None, "I2"]}) == {"I1": "잠정", "I2": "잠정"}      # 형식이 틀려도 멈추지 않는다


def test_questions_and_new_payments_in_the_prompt():
    for text in (prompts.SINGLE_REVIEW, prompts.SINGLE_OWN, prompts.COACH_REVIEW):
        assert "거래로 이미 아는 것" in text
    for text in (prompts.SINGLE_REVIEW, prompts.JUDGE_REVIEW):
        assert "새 결제는 금액이 작아도" in text
    assert "rereadable" in prompts.JUDGE_REVIEW


def test_prompts_tell_use_from_reason():
    assert "말이 달라도 뜻이 같으면" in prompts.LABEL and "우유" in prompts.LABEL and "빠짐없이" in prompts.READ
    assert f"{gates.LABEL_MAX}자 안의 말" in prompts.REVIEW_JUDGE and "{gates" not in prompts.REVIEW_JUDGE


def test_judge_sees_only_chosen_option_names(board):
    kinds = {q["question_id"]: q["kind"] for q, _ in board.view.answers}
    d = sight.for_judge(board)
    got = [*d["answers"], *(a for c in d["cases"] for a in c["said"])]
    assert got and {kinds[a["question_id"]] for a in got} <= {"reason", "weekly", "confirm"} and all("text" not in a for a in got)


def test_tools_follow_the_same_wall(board):
    names = {r: {t.name for t in toolbox.build(r, board, RuleEngine())} for r in (sight.SINGLE, sight.READER, sight.JUDGE, sight.COACH)}
    assert names[sight.READER] == {"comments"}
    assert names[sight.JUDGE] == {"transactions", "use_detail", "issue_history", "effect", "goal_plan"}
    assert names[sight.COACH] == {"comments", "issue_history", "effect", "goal_plan"}
    assert names[sight.SINGLE] == names[sight.JUDGE] | {"comments"}
    assert {t.name for t in toolbox.build(sight.JUDGE, board, RuleEngine(), blind=False)} == names[sight.SINGLE]
    tools = {t.name: t for t in toolbox.build(sight.SINGLE, board, RuleEngine())}
    assert "메모" not in json.dumps(tools["transactions"].run({"use": "배달"}), ensure_ascii=False)
    reader = toolbox.build(sight.READER, board, RuleEngine())[0].run({"use": "배달"})
    assert reader["total"] == 3 and all("amount" not in c and c["text"] == "귀찮아서" for c in reader["comments"])


def test_monthly_judge_does_not_see_earlier_verdicts(board):
    old = (("2026-12-06T21:00:00", {"issue_id": "I1", "reason": "귀찮음", "verdict": "인정", "evidence": ["C1"]}),)
    b = dataclasses.replace(board, view=dataclasses.replace(board.view, verdicts=old))
    last = lambda d: [x["last"]["verdict"] for c in d["cases"] for x in c.get("intents", []) if "last" in x]
    assert last(sight.for_judge(b)) == ["인정"]
    m = dataclasses.replace(b, kind="monthly")
    history = lambda role, x: {t.name: t for t in toolbox.build(role, x, RuleEngine())}["issue_history"].run({"issue_id": "I1"})
    assert last(sight.for_judge(m)) == [] and "verdicts" not in history(sight.JUDGE, m)
    assert "verdicts" in history(sight.JUDGE, b) and "verdicts" in history(sight.COACH, m) and last(sight.for_single(m)) == ["인정"]
    assert last(sight.for_judge(m, blind=False)) == ["인정"]


def test_open_condition_shows_everything():
    llm, sv = run_two_months(blind=False)
    assert SECRET in texts_of(llm, "judge") and '"four_weeks"' in texts_of(llm, "coach") and '"forecast"' in texts_of(llm, "reader")
    assert sv.brain.name == "multi-open"


def test_single_sees_both_sides(board):
    d = sight.for_single(board)
    c = d["cases"][0]
    assert c["comments"][0]["text"] == "귀찮아서" and c["intents"] and d["forecast"] and c["can_confirm"]
    assert d["protected"] == KEEP and not any(i["protected"] for i in d["cases"])


def test_a_case_holds_everything_about_one_issue(board):
    """쟁점마다 한 장: 지출·의도·유저가 한 말·사정·지난 제안·새 코멘트가 함께 있고, 밖에 다시 나오지 않는다."""
    p = {"proposal_id": "S1", "issue_id": "I1", "target": "배달", "action": "줄이기", "strength": {"per_week": 1}, "text": "t", "effect": None,
         "proposed_at": "2026-12-02T21:00:00"}
    ctx = {"context_id": "X1", "text": "배달: 야근이 잦음", "start": "2026-12-01", "end": None, "source": "comment", "ref": "C1", "certainty": "추정",
           "created_at": "2026-12-02T21:00:00"}
    v = dataclasses.replace(board.view, proposals=(p, {**p, "proposal_id": "S2", "issue_id": "I99"}), contexts=(*board.view.contexts, ctx),
                            reactions=({"proposal_id": "S1", "decision": "수락", "reacted_at": "2026-12-02T21:30:00"},))
    follow = [{"proposal_id": "S1", "issue_id": "I1", "target": "배달", "action": "줄이기", "accepted_on": "2026-12-02", "state": "안 지킴", "calc": "주 1번 → 3번"}]
    d = sight.for_single(dataclasses.replace(board, view=v, follow_ups=follow))
    c, taxi = d["cases"]
    assert (c["target"], c["spend"]["week"]["count"], c["intents"][0]["reason"], c["intents"][0]["count"], c["intents"][0]["repeated"]) == ("배달", 3, "귀찮음", 3, True)
    assert [x["proposal_id"] for x in c["promises"]] == ["S1"] and c["promises"][0]["state"] == "안 지킴" and c["promises"][0]["decision"] == "수락"
    assert "배달: 야근이 잦음" in [x["text"] for x in c["contexts"]] and len(c["comments"]) == 3 and any("배달" in a["target"] for a in c["said"])
    assert [x["proposal_id"] for x in d["proposals"]] == ["S2"] and d["comments"] == [] and "배달" not in [x["use"] for x in d["other_uses"]]
    assert not any("배달" in x["text"] for x in d["contexts"]) and not any("배달" in a["target"] for a in d["answers"])
    assert taxi["target"] == "택시" and taxi["promises"] == [] and taxi["comments"] == []
    j = sight.for_judge(dataclasses.replace(board, view=v, follow_ups=follow))["cases"][0]
    assert "comments" not in j and "귀찮아서" not in json.dumps(j, ensure_ascii=False) and j["promises"][0]["calc"]
    k = sight.for_coach(dataclasses.replace(board, view=v, follow_ups=follow), {"verdicts": [{"issue_id": "I1", "reason": "귀찮음", "verdict": "보류"}]})["cases"][0]
    assert k["verdicts"] == [{"reason": "귀찮음", "verdict": "보류"}] and "intents" not in k and "spend" not in k and k["comments"]


def test_subscription_case_collects_answers_about_its_services():
    sv = start(Fixed())
    sv.add_day([row("N1", "2026-12-03", "OTT", "무비온"), row("N2", "2026-12-03", "OTT", "씨네박스")], "2026-12-03T21:00:00")
    b = board_of(sv)
    head = {"issue_id": "I9", "type": "정기결제 중복", "target": "OTT"}
    assert sight._keys(head, b.view) == {"OTT", "무비온", "씨네박스"} and sight._keys({"type": "새 결제", "target": "무비온"}, b.view) == {"무비온"}
    assert sight._keys({"type": "큰 지출", "target": "2026-12-09 옷집"}, b.view) == {"옷집"} and sight._keys({"type": "이유 반복", "target": "배달 · 귀찮음"}, b.view) == {"배달"}


# ---------------------------------------------------------------- 의도 묶기
def test_groups_become_one_reason_per_comment(board):
    v, cs = board.view, list(board.view.comments)
    known = {"배달": [{"n": 1, "name": "야근", "examples": []}], "택시": [{"n": 1, "name": "늦잠", "examples": []}]}
    g = lambda *gs: [(x["comment_id"], x["reason"]) for x in gates.grouped(list(gs), v, cs, known)]
    a, b, c = (x["comment_id"] for x in cs)
    assert g({"use": "배달", "n": 1, "comment_ids": [a]}) == [(a, "야근")]
    assert g({"use": "배달", "n": None, "name": "귀찮음", "comment_ids": [b, c]}) == [(b, "귀찮음"), (c, "귀찮음")]
    assert [(x["n"], x["name"]) for x in known["배달"]] == [(1, "야근"), (2, "귀찮음")]                   # 새 의도는 다음 묶음에서 고를 수 있다
    assert g({"use": "배달", "n": 2, "comment_ids": [a]}) == [(a, "귀찮음")]
    assert g({"use": "배달", "n": None, "name": "귀찮음", "comment_ids": [a]}) == [(a, "귀찮음")] and len(known["배달"]) == 2
    for bad in ({"use": "택시", "n": 1, "comment_ids": [a]}, {"use": "배달", "n": 9, "comment_ids": [a]}, {"use": "배달", "n": True, "comment_ids": [a]},
                {"use": "배달", "n": None, "name": "가" * 13, "comment_ids": [a]}, {"use": "배달", "n": None, "name": "그냥", "comment_ids": [a]},
                {"use": "배달", "n": None, "name": "面倒", "comment_ids": [a]}, {"use": "배달", "n": None, "name": None, "comment_ids": [a]},
                {"use": "배달", "n": 1, "comment_ids": "C1"}, {"use": "배달", "n": 1, "comment_ids": ["C99"]}, "x"):
        assert g(bad) == [], bad
    assert gates.grouped(None, v, cs, known) == [] and len(known["배달"]) == 2


def test_reader_is_shown_the_intents_of_each_use(board):
    known = sight.intents(board.view)
    assert known == {"배달": [{"n": 1, "name": "귀찮음", "examples": ["귀찮아서"]}]}
    d = sight.by_use(board.view, board.new_comments, known)
    assert [(u["use"], u["intents"][0]["name"], len(u["comments"])) for u in d] == [("배달", "귀찮음", 3)]
    assert all(set(c) == {"comment_id", "text", "date", "time", "shop"} for c in d[0]["comments"])                # 금액은 없다


def test_prompts_do_not_carry_the_answers_of_the_stories():
    """프롬프트의 예시에 페르소나의 이유가 들어 있으면 정답을 알려 주는 것이다."""
    from spending_agent.coach.sim import world as W
    texts = "\n".join(v for k, v in vars(prompts).items() if isinstance(v, str) and k.isupper() and k not in ("COMMON",))
    reasons = {r["id"] for pid in W.personas() for h in [*W.load(pid)["habits"], *W.load(pid)["irregular"]] for r in h["reasons"]}
    assert not {r for r in reasons if len(r) >= 2 and r in texts} - {"필요"}          # '필요'는 흔한 낱말이라 문장에 나온다


def test_sight_drops_transaction_lists(board):
    for d in (sight.for_single(board), sight.for_judge(board)):
        assert '"tx"' not in json.dumps(d, ensure_ascii=False) and '"evidence"' not in json.dumps(d["candidates"], ensure_ascii=False)
    assert "tx" not in json.dumps(sight.facts(board.view)) and "cashflow" not in sight.facts(board.view, cashflow=False)


def test_prompts_say_who_they_are_and_share_the_rules():
    heads = {r: prompts.system(r) for r in ("single", "reader", "judge", "coach")}
    assert {stub.role_of(h) for h in heads.values()} == set(heads)
    assert all(prompts.COMMON in h for h in heads.values())
    assert prompts.REVIEW_JUDGE in prompts.SINGLE_REVIEW and prompts.REVIEW_JUDGE in prompts.JUDGE_REVIEW      # 같은 일에는 같은 설명
    assert prompts.PROPOSE in prompts.SINGLE_REVIEW and prompts.PROPOSE in prompts.COACH_REVIEW


# ================================================================ 싱글
def say(**kw):
    return Step(text=json.dumps(kw, ensure_ascii=False))


class Roles:
    """역할마다 답을 차례로 낸다. 다 쓰면 stub. 무엇을 물었는지 남긴다."""

    def __init__(self, **queues):
        self.q, self.asked = {k: list(v) for k, v in queues.items()}, []
        self.llm = ScriptedLLM(self.policy)

    def policy(self, system, transcript, tools):
        role = stub.role_of(system)
        name, d, fixes = stub.read_task(transcript)
        if name in ("코멘트 읽기", "질문 만들기", "확인 문장 만들기") or d.get("kind") == "onboarding":
            got = stub.policy(system, transcript, tools)
            if d.get("kind") == "onboarding" and role in ("single", "judge"):
                two = {"adopt": [{"candidate_id": "K1"}, {"candidate_id": "K2"}]}
                if role == "judge":
                    return put(stub.move("coach", two)) if any(t["name"] == "submit" for t in tools) else stub.move("coach", two)
                return say(**{**json.loads(got.text), **two})
            return got
        self.asked.append((role, d, fixes))
        x = self.q.get(role, [])
        return (x.pop(0) if len(x) else stub.policy(system, transcript, tools))


def with_roles(roles, kind=MultiBrain, **kw):
    sv = start(kind(roles.llm, RuleEngine(), **kw))
    live_week(sv)
    return sv


def test_single_fixes_in_the_same_conversation():
    roles = Roles(single=[say(message="77,777원이에요"), say(message="고쳤어요", confirm=["I1"])])
    sv = with_roles(roles, SingleBrain)
    r = sv.weekly(SUN)
    assert r["message"] == "고쳤어요" and any("근거 ID" in x for x in r["meta"]["gate"][0])
    assert roles.asked[1][2] == r["meta"]["gate"][0]
    last = roles.llm.inputs[-1]["transcript"]
    assert [t["role"] for t in last] == ["user", "assistant", "user"]                 # 같은 대화에 이어서
    assert r["meta"]["calls"] == 3 and r["meta"]["by_role"] == {"single": 3}           # 코멘트 읽기 + 판단 + 고침


def test_single_counts_calls_per_feedback():
    sv = with_roles(Roles(), SingleBrain)
    assert [sv.weekly(d)["meta"]["calls"] for d in (SUN, SUN2)] == [2, 1]              # 둘째 주는 새 코멘트가 없다


def test_single_falls_back_when_the_answer_is_not_json():
    roles = Roles(single=[Step(text="음")] * 4)
    r = with_roles(roles, SingleBrain).weekly(SUN)
    assert r["message"] == gates.SAFE_MESSAGE and r["meta"]["safe"] and [i["status"] for i in r["issues"]] == ["유지", "유지"]


def test_one_bad_proposal_does_not_throw_away_the_verdicts():
    """되돌려도 제안 하나가 틀리면 그것만 빼고 판정과 나머지를 낸다 (N1 점검에서 나온 문제)."""
    good, bad = prop(), prop(target="배달 · 없는 이유", text="없는 이유를 줄여요")
    for message, kept in (("이번 주예요.", True), ("배달 · 없는 이유를 줄여 보세요.", False)):
        roles = Roles(single=[whole(proposals=[good, bad], message=message, verdicts=[V1], confirm=["I1"])] * 2)
        r = with_roles(roles, SingleBrain).weekly(SUN)
        assert not r["meta"].get("safe") and r["verdicts"] and [p["target"] for p in r["proposals"]] == ["배달"]
        assert r["meta"]["trimmed"][0] == "배달 · 없는 이유 줄이기" and (r["message"] == message) == kept               # 뺀 제안을 말하는 글은 바꾼다
    roles = Roles(single=[whole(proposals=[good], message="한 달 87,654원 줄어요", verdicts=[V1], confirm=["I1"])] * 2)
    r = with_roles(roles, SingleBrain).weekly(SUN)
    assert r["message"] == gates.SAFE_MESSAGE and r["verdicts"] and r["meta"]["trimmed"] == ["메시지"] and r["proposals"]
    roles = Roles(single=[whole(proposals=[good], message="확인했어요", verdicts=[V1], confirm=["I1", "I99"])] * 2)                      # 쟁점까지 틀리면 모두 버린다
    r = with_roles(roles, SingleBrain).weekly(SUN)
    assert r["meta"]["safe"] and not r["verdicts"] and not r["proposals"]


def test_context_found_while_reading_comments_is_kept():
    class Policy(Roles):
        def policy(self, system, transcript, tools):
            name, _, _ = stub.read_task(transcript)
            if name == "코멘트 읽기":
                good = {"text": "시험기간", "start": "2026-12-01", "end": None, "ref": "C1"}
                return say(groups=[], contexts=[good, {**good, "ref": "C99"}, {**good, "text": "가" * 70}, "x"])
            return super().policy(system, transcript, tools)

    for kind, role in ((SingleBrain, "single"), (MultiBrain, "judge")):
        roles = Policy()
        sv = with_roles(roles, kind)
        sv.weekly(SUN)
        assert [c["text"] for c in sv.store.view("2026-12-07").contexts if c["source"] == "comment"] == ["시험기간"]
        sv.weekly(SUN2)
        assert "시험기간" in json.dumps([d for r, d, _ in roles.asked if r == role][-1]["contexts"], ensure_ascii=False)
        assert len([c for c in sv.store.view("2026-12-14").contexts if c["source"] == "comment"]) == 1       # 두 번 저장하지 않는다


def test_label_batches_share_reason_names():
    class Policy(Roles):
        def policy(self, system, transcript, tools):
            name, d, _ = stub.read_task(transcript)
            if name == "코멘트 읽기":
                u, = d["uses"]
                sizes.append((len(u["comments"]), [x["name"] for x in u["intents"]]))
                return say(groups=[{"use": u["use"], "n": None, "name": f"이유{len(sizes)}", "comment_ids": [c["comment_id"] for c in u["comments"]]}])
            return super().policy(system, transcript, tools)

    sizes: list = []
    sv = start(SingleBrain(Policy().llm, RuleEngine()))
    sv.add_day([row(f"X{n}", "2026-12-02", time=f"{10 + n // 5}:{n % 5}0") for n in range(45)], "2026-12-02T21:00:00")
    for n in range(45):
        sv.comment(f"X{n}", "배고파서", f"2026-12-02T22:{n:02d}:00")
    sv.weekly(SUN)
    assert sizes == [(40, []), (5, ["이유1"])]


# ================================================================ 멀티: 바통
V1 = {"issue_id": "I1", "reason": "귀찮아서", "verdict": "인정 안 함", "evidence": ["C1"]}


def judge(to="coach", **kw):
    return stub.move(to, {"adopt": [], "confirm": ["I1"], "close": [], "verdicts": [V1], "approve": [], "reject": [], **kw})


def coach(*props, to=None, **kw):
    """제안이 있으면 판단에게, 없으면 유저에게 (따로 적지 않으면). 승인되면 그대로 보내라고 맡긴다."""
    to = to or ("judge" if props else "user")
    more = {"send_if_approved": True} if to == "judge" else {}
    return stub.move(to, {"proposals": list(props), "questions": [], "addressed": [], "message": "이번 주예요.", **more, **kw})


def read(to="judge", **kw):
    return stub.move(to, {"contexts": [], "labels": [], **kw})


def whole(**kw):
    """싱글: 판정·제안·글을 한 번에."""
    return say(**{"proposals": [], "questions": [], "addressed": [], "message": "이번 주예요.", **kw})


def path(r):
    return [(b["who"], b["next"]) for b in r["meta"]["batons"]]


def test_approved_proposal_goes_out_without_another_turn():
    roles = Roles(judge=[judge(), judge(approve=[1])], coach=[coach(prop())])
    r = with_roles(roles).weekly(SUN)
    assert path(r) == [("judge", "coach"), ("coach", "judge"), ("judge", "coach"), ("coach", "user")]
    assert [b["by"] for b in r["meta"]["batons"]] == ["agent"] * 4 and r["meta"]["turns"] == 3             # 맡긴 글이라 코치를 다시 부르지 않는다
    assert r["meta"]["by_role"] == {"reader": 1, "judge": 2, "coach": 1} and (r["meta"]["handoffs"], r["meta"]["chosen"]) == (4, 4)
    assert [p["target"] for p in r["proposals"]] == ["배달"] and r["verdicts"][0]["verdict"] == "인정 안 함"
    proposed = roles.asked[2][1]["proposed"][0]
    assert proposed["n"] == 1 and proposed["effect"]["monthly"] and "text" not in proposed        # 문장은 판단에게 가지 않는다


def test_rejected_proposal_is_fixed_by_the_coach():
    half = prop(strength={"per_week": 0.5})
    roles = Roles(judge=[judge(), judge(reject=[{"n": 1, "reason": "너무 세다"}]), judge(approve=[1])], coach=[coach(prop()), coach(half)])
    r = with_roles(roles).weekly(SUN)
    assert path(r) == [("judge", "coach"), ("coach", "judge")] * 2 + [("judge", "coach"), ("coach", "user")]
    assert [p["strength"] for p in r["proposals"]] == [{"per_week": 0.5}]
    assert any("너무 세다" in n for n in roles.asked[3][1]["notes"])


def test_silence_is_not_approval_and_unapproved_never_goes_out():
    roles = Roles(judge=[judge(), judge()], coach=[coach(prop()), coach()])
    r = with_roles(roles).weekly(SUN)
    assert r["proposals"] == [] and path(r)[-1] == ("coach", "user")
    stubborn = Roles(judge=[judge()] + [judge(reject=[{"n": 1, "reason": "안 된다"}])] * 9, coach=[coach(prop())] * 9)
    r = with_roles(stubborn).weekly(SUN)
    assert r["proposals"] == [] and not r["meta"].get("safe")


def test_coach_cannot_skip_the_judge():
    """코치가 바로 끝내려 해도 승인 안 된 제안이 있으면 막히고, 이유를 보고 코치가 다시 고른다."""
    roles = Roles(judge=[judge(), judge(approve=[1])], coach=[coach(prop(), to="user"), coach(prop())])
    r = with_roles(roles).weekly(SUN)
    assert path(r) == [("judge", "coach"), ("coach", "judge"), ("judge", "coach"), ("coach", "user")] and [p["target"] for p in r["proposals"]] == ["배달"]
    assert r["meta"]["blocked"] == 1 and r["meta"]["chosen"] == 4
    told = [t["output"] for x in roles.llm.inputs for t in x["transcript"] if t["role"] == "tool"]
    assert "승인되지 않은 제안이 있다: 배달" in told[0]
    dropped = Roles(judge=[judge()], coach=[coach(prop(), to="user"), coach()])                             # 빼는 쪽을 골라도 된다
    r = with_roles(dropped).weekly(SUN)
    assert path(r) == [("judge", "coach"), ("coach", "user")] and r["proposals"] == []
    stubborn = Roles(judge=[judge(), judge(approve=[1])], coach=[coach(prop(), to="user")] * 2)              # 끝내 못 고르면 코드가 판단에게 보낸다
    r = with_roles(stubborn).weekly(SUN)
    assert path(r)[:2] == [("judge", "coach"), ("coach", "judge")] and r["meta"]["batons"][1]["by"] == "code"


def test_who_is_next_is_what_the_agent_picked():
    """같은 처지에서 다른 것을 고르면 다른 데로 간다 (코드가 순서를 정하지 않는다)."""
    ways = {"coach": [("judge", "coach"), ("coach", "user")], "reader": [("judge", "reader"), ("reader", "judge"), ("judge", "coach"), ("coach", "user")]}
    for to, want in ways.items():
        r = with_roles(Roles(judge=[judge(to, use="배달"), judge()], coach=[coach()], reader=[read()])).weekly(SUN)
        by = [b["by"] for b in r["meta"]["batons"]]
        assert path(r) == want and by == {"coach": ["agent", "agent"], "reader": ["agent", "only", "only", "agent"]}[to]
        assert r["meta"]["chosen"] == by.count("agent") == 2 and r["meta"]["handoffs"] == len(want)         # 길이 하나뿐이면 골랐다고 세지 않는다
    r = with_roles(Roles(judge=[judge(), judge()], coach=[coach(to="reader", use="배달"), coach()], reader=[read("coach")])).weekly(SUN)
    assert path(r) == [("judge", "coach"), ("coach", "reader"), ("reader", "coach"), ("coach", "user")]      # 고칠 것이 없으면 코치에게 돌려준다
    fix = {"labels": [{"comment_id": "C1", "reason": "야근"}]}
    roles = Roles(judge=[judge(), judge()], coach=[coach(to="reader", use="배달"), coach()], reader=[read("coach", **fix), read(**fix)])
    r = with_roles(roles).weekly(SUN)                                               # 이유를 고쳤으면 판단을 건너뛸 수 없다
    assert path(r) == [("judge", "coach"), ("coach", "reader"), ("reader", "judge"), ("judge", "coach"), ("coach", "user")] and r["meta"]["blocked"] == 1
    assert roles.asked[-1][1]["reread_done"][0]["use"] == "배달"


def test_each_agent_has_its_own_moves():
    tools: dict = {}
    roles = Roles(judge=[judge(), judge(approve=[1])], coach=[coach(prop())], reader=[])
    with_roles(roles).weekly(SUN)
    for x in roles.llm.inputs:
        if "[일] weekly" in x["transcript"][0]["text"]:
            tools.setdefault(stub.role_of(x["system"]), {t for t in x["tools"] if not looks([{"name": t}])})
    assert tools["judge"] == {"handoff_to_coach", "handoff_to_reader"}                                       # 유저에게 말하는 도구가 없다
    assert tools["coach"] == {"handoff_to_judge", "handoff_to_reader", "respond_to_user"}
    for x in roles.llm.inputs:
        if "[일] weekly" in x["transcript"][0]["text"]:
            assert prompts.TURN_RULE_7 in x["system"] and "답은 JSON 하나만" not in x["system"]
    single = Roles()
    with_roles(single, SingleBrain).weekly(SUN)
    assert all(looks([{"name": t}]) for x in single.llm.inputs for t in x["tools"])                # 싱글은 넘길 상대가 없다


def test_the_note_on_the_baton_does_not_cross_the_wall():
    """넘기며 적은 글은 코치만 받는다. 판단이나 유저 이해가 받으면 유저의 말·금액이 돌아서 들어간다."""
    for blind in (True, False):
        roles = Roles(judge=[judge("reader", use="배달", reason="금액 20,000원이 이상하다"), judge(reason="판정했다")],
                      coach=[coach(prop(), reason=f"{SECRET} 불쌍하다")], reader=[read()])
        r = with_roles(roles, blind=blind).weekly(SUN)
        got = [(role, d["handoff"]) for role, d, _ in roles.asked if "handoff" in d][:4]
        assert [(role, h["from"]) for role, h in got] == [("reader", "judge"), ("judge", "reader"), ("coach", "judge"), ("judge", "coach")]
        assert got[2][1]["reason"] == "판정했다"
        assert ["reason" in h for _, h in got] == ([False, False, True, False] if blind else [True] * 4)
        assert [b.get("reason") for b in r["meta"]["batons"]][:2] == ["금액 20,000원이 이상하다", "정해진 순서"]     # 기록에는 남는다


def test_agent_that_does_not_move_is_moved_by_code():
    """도구로 끝내지 않으면 한 번 다시 시키고, 그래도 안 되면 글로 낸 것을 살려 코드가 넘긴다."""
    plain = say(adopt=[], confirm=["I1"], close=[], verdicts=[V1])
    r = with_roles(Roles(judge=[plain, plain], coach=[say(message="확인했어요")] * 2)).weekly(SUN)
    assert path(r) == [("judge", "coach"), ("coach", "user")] and [b["by"] for b in r["meta"]["batons"]] == ["code", "code"]
    assert r["message"] == "확인했어요" and r["verdicts"][0]["verdict"] == "인정 안 함" and r["meta"]["chosen"] == 0
    r = with_roles(Roles(judge=[plain, judge()], coach=[coach()])).weekly(SUN)
    assert r["meta"]["chosen"] == 2
    idle = Roles(judge=[judge()], coach=[coach(to="judge"), coach()])                                        # 물을 것도 없이 판단에게 넘기지 못한다
    r = with_roles(idle).weekly(SUN)
    assert path(r) == [("judge", "coach"), ("coach", "user")] and r["meta"]["blocked"] == 1


def test_rejected_proposal_cannot_be_handed_in_again():
    """반려된 것을 그대로 내면 막히고, 빼거나 바꿔야 한다."""
    no = judge(reject=[{"n": 1, "reason": "너무 세다"}])
    for to in ("user", "judge"):
        roles = Roles(judge=[judge(), no], coach=[coach(prop()), coach(prop(), to=to), coach()])
        r = with_roles(roles).weekly(SUN)
        assert r["proposals"] == [] and r["meta"]["blocked"] == 1 and path(r)[-1] == ("coach", "user") and r["meta"]["turns"] == 4
        told = [t["output"] for x in roles.llm.inputs for t in x["transcript"] if t["role"] == "tool"]
        assert "반려된 제안을 그대로 냈다: 배달 줄이기" in told[0]
    new = prop(strength={"per_week": 0.5})                                          # 끝내 못 빼면 코드가 빼고, 새 제안은 판단에게 간다
    roles = Roles(judge=[judge(), no, judge(approve=[1])], coach=[coach(prop()), coach(prop(), new, to="user"), coach(prop(), new, to="user"),
                                                                stub.move("user", {"message": "다시 썼어요"})])
    r = with_roles(roles).weekly(SUN)
    assert [p["strength"] for p in r["proposals"]] == [{"per_week": 0.5}] and r["message"] == "다시 썼어요" and r["meta"]["blocked"] == 2


def test_judge_may_change_its_mind_while_choosing_where_to_go():
    """막혀서 다시 고르는 사이에 승인을 뒤집으면 나중 것이 맞다."""
    wrong = {"use": "없는 용도"}
    back = judge("reader", approve=[1], **wrong)
    r = with_roles(Roles(judge=[judge(), back, judge(reject=[{"n": 1, "reason": "다시 보니 세다"}])], coach=[coach(prop()), coach()])).weekly(SUN)
    assert r["proposals"] == [] and path(r)[-1] == ("coach", "user")
    last = Roles(judge=[judge(), judge("reader", approve=[1], **wrong), judge(reject=[{"n": 1, "reason": "세다"}])], coach=[coach(prop()), coach(prop(), to="user")])
    r = with_roles(last, max_turns=4).weekly(SUN)                                   # 한도라 코치가 그대로 내도 나가지 않는다
    assert r["meta"]["forced"] and r["proposals"] == []
    back = judge("reader", reject=[{"n": 1, "reason": "세다"}], **wrong)
    r = with_roles(Roles(judge=[judge(), back, judge(approve=[1])], coach=[coach(prop())])).weekly(SUN)
    assert [p["target"] for p in r["proposals"]] == ["배달"] and r["meta"]["by_role"]["coach"] == 1


def test_reader_answers_the_one_who_asked():
    """판단이 부탁한 다시 읽기는 판단에게만 돌아간다 (판단을 건너뛰지 않게)."""
    roles = Roles(judge=[judge("reader", use="배달"), judge()], coach=[coach()], reader=[read("coach"), read()])
    r = with_roles(roles).weekly(SUN)
    assert path(r)[1] == ("reader", "judge") and r["meta"]["blocked"] == 1
    asked = [x["tools"] for x in roles.llm.inputs if "[일] 말 다시 읽기" in x["transcript"][0]["text"]]
    assert asked[0] == ["comments", "handoff_to_judge"]


def test_entrusted_message_is_not_sent_again_after_the_gate():
    """맡긴 글이 게이트에 걸리면 그대로 다시 보내지 않고 코치가 고친다."""
    roles = Roles(judge=[judge(), judge(approve=[1])], coach=[coach(prop(), message="핑계예요"), coach(prop(), to="user", message="고쳤어요")])
    r = with_roles(roles).weekly(SUN)
    assert r["message"] == "고쳤어요" and [p["target"] for p in r["proposals"]] == ["배달"] and not r["meta"].get("trimmed")


def test_empty_columns_are_not_a_change_of_verdict():
    """승인하며 빈 칸을 더 적은 것을 판정 고침으로 보면 코치를 괜히 다시 부른다 (스웜 2주 확인에서 나온 문제)."""
    short = stub.move("coach", {"confirm": ["I1"]})
    r = with_roles(Roles(judge=[short, judge(verdicts=[], approve=[1])], coach=[coach(prop())])).weekly(SUN)
    assert r["meta"]["by_role"]["coach"] == 1 and [b["why"] for b in r["meta"]["batons"]][2] == "제안 검토"
    r = with_roles(Roles(judge=[short, judge(confirm=[], verdicts=[], approve=[1])], coach=[coach(prop()), coach()])).weekly(SUN)
    assert r["meta"]["by_role"]["coach"] == 2                                       # 확정을 거둔 것은 고친 것이다


def test_a_new_draft_is_entrusted_anew():
    """판정이 바뀐 뒤 코치가 다시 써서 맡겼으면, 그 뒤로 안 바뀐 한 그대로 나간다."""
    softer = {**V1, "verdict": "보류"}
    half = prop(strength={"per_week": 0.5})
    roles = Roles(judge=[judge(), judge(verdicts=[softer], reject=[{"n": 1, "reason": "세다"}]), judge(verdicts=[softer], approve=[1])],
                  coach=[coach(prop()), coach(half)])
    r = with_roles(roles).weekly(SUN)
    assert [p["strength"] for p in r["proposals"]] == [{"per_week": 0.5}] and r["meta"]["by_role"]["coach"] == 2


def test_handing_over_without_a_message_does_not_send_an_empty_one():
    roles = Roles(judge=[judge(), judge(approve=[1])], coach=[coach(prop(), message=" "), coach(prop(), to="user")])
    r = with_roles(roles).weekly(SUN)
    assert r["message"] == "이번 주예요." and r["meta"]["by_role"]["coach"] == 2 and r["meta"]["gate"] == []


def test_verdict_changed_after_the_draft_goes_back_to_the_coach():
    """승인됐어도 그 사이 판정이 바뀌었으면 코치가 다시 본다."""
    roles = Roles(judge=[judge(), judge(approve=[1], verdicts=[{**V1, "verdict": "보류"}])], coach=[coach(prop()), coach(prop(), to="user", message="다시 썼어요")])
    r = with_roles(roles).weekly(SUN)
    assert r["message"] == "다시 썼어요" and "판단이 판정을 고쳤다" in roles.asked[-1][1]["notes"]


def test_the_graph_is_the_swarm():
    """LangGraph 그래프에 고정 순서가 없다: 세 에이전트가 서로 넘길 수 있고 유저에게 가는 길은 코치에만 있다."""
    g = MultiBrain(stub.stub_llm(), RuleEngine()).graph.get_graph()
    edges = {(e.source, e.target) for e in g.edges}
    agents = {"reader", "judge", "coach"}
    assert {(a, b) for a in agents for b in agents if a != b} <= edges and {a for a, b in edges if b == "__end__"} == {"coach"}


def test_the_graph_does_not_trace_to_langsmith(monkeypatch):
    """LANGSMITH_TRACING 이 켜져 있어도 그래프 안에서는 꺼진다 (유저 자료가 밖으로 나가지 않게)."""
    from langsmith.utils import get_env_var, tracing_is_enabled
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    get_env_var.cache_clear()
    assert tracing_is_enabled()
    on: list = []

    def policy(system, transcript, tools):
        if "[일] weekly" in transcript[0]["text"]:
            on.append(bool(tracing_is_enabled()))
        return stub.policy(system, transcript, tools)
    sv = start(MultiBrain(ScriptedLLM(policy), RuleEngine()))
    live_week(sv)
    sv.weekly(SUN)
    get_env_var.cache_clear()
    assert on and not any(on)


def test_a_stop_inside_the_graph_comes_out_as_it_is():
    """예산이 끝나면 그래프 안에서 난 오류가 그대로 올라와 실행이 멈춘다."""
    from spending_agent.coach.sim import llms

    def broke(system, transcript, tools):
        if stub.role_of(system) == "judge" and "[일] weekly" in transcript[0]["text"]:
            raise llms.BudgetExceeded("예산")
        return stub.policy(system, transcript, tools)
    sv = start(MultiBrain(ScriptedLLM(broke), RuleEngine()))
    live_week(sv)
    with pytest.raises(llms.BudgetExceeded):
        sv.weekly(SUN)


# ---------------------------------------------------------------- 순서를 고정한 조건 (docs/14 케이스 5)
def put(step):
    """같은 것을 submit 으로 낸다."""
    return Step(calls=[ToolCall("m", "submit", {k: v for k, v in step.calls[0].args.items() if k != "send_if_approved"})])


def fixed_run(judges, coaches, readers=(), **kw):
    roles = Roles(judge=[put(x) for x in judges], coach=[put(x) for x in coaches], reader=[put(x) for x in readers])
    sv = with_roles(roles, lambda llm, e, **k: MultiBrain(llm, e, fixed=True, **k), **kw)
    return roles, sv


def test_fixed_order_has_one_way_to_go():
    roles, sv = fixed_run([judge(), judge(approve=[1])], [coach(prop())])
    r = sv.weekly(SUN)
    assert path(r) == [("judge", "coach"), ("coach", "judge"), ("judge", "coach"), ("coach", "user")] and [p["target"] for p in r["proposals"]] == ["배달"]
    assert {b["by"] for b in r["meta"]["batons"]} == {"code"} and r["meta"]["chosen"] == 0 and r["meta"]["fixed"] and r["meta"]["turns"] == 3
    roles, sv = fixed_run([judge()], [coach()])                                      # 제안이 없으면 판단을 다시 부르지 않는다
    assert path(sv.weekly(SUN)) == [("judge", "coach"), ("coach", "user")]
    moves = {t for x in roles.llm.inputs if "[일] weekly" in x["transcript"][0]["text"] for t in x["tools"] if t == "submit" or not looks([{"name": t}])}
    assert moves == {"submit"} and sv.brain.name == "multi-fixed"
    for role, d, _ in roles.asked:
        assert "rereadable" not in d
    g = {(e.source, e.target) for e in sv.brain.graph.get_graph().edges}
    assert ("judge", "reader") not in g and ("coach", "reader") not in g and ("coach", "judge") in g


def test_fixed_order_keeps_every_wall():
    """고르는 것만 빼고 막는 것은 스웜과 같다: 정보 차단, 승인, 반려된 제안."""
    half = prop(strength={"per_week": 0.5})
    roles, sv = fixed_run([judge(), judge(reject=[{"n": 1, "reason": "세다"}])], [coach(prop(), reason=f"{SECRET} 불쌍하다"), coach(half), coach(message="뺐어요")])
    r = sv.weekly(SUN)
    assert r["proposals"] == [] and r["message"] == "뺐어요" and r["meta"]["blocked"] == 1 and r["meta"]["rejected"] == 1
    told = [t["output"] for x in roles.llm.inputs for t in x["transcript"] if t["role"] == "tool"]
    assert "승인받을 차례가 지났다" in told[0] and any("세다" in n for n in roles.asked[3][1]["notes"])
    assert SECRET not in json.dumps([d for role, d, _ in roles.asked if role == "judge"], ensure_ascii=False)
    roles, sv = fixed_run([judge(), judge(reject=[{"n": 1, "reason": "세다"}])], [coach(prop()), coach(prop()), coach(prop())])
    r = sv.weekly(SUN)                                                               # 끝내 안 빼도 나가지 않는다
    assert r["proposals"] == [] and r["meta"]["blocked"] == 2
    roles, sv = fixed_run([judge(), judge(approve=[1], verdicts=[{**V1, "verdict": "보류"}])], [coach(prop()), coach(prop(), message="다시 썼어요")])
    assert sv.weekly(SUN)["message"] == "다시 썼어요"                                 # 판정이 바뀌면 코치가 다시 본다


def test_fixed_order_gives_another_review_after_the_gate():
    _, sv = fixed_run([judge(), judge(approve=[1]), judge(approve=[1])], [coach(prop(), message="핑계예요"), coach(prop(strength={"per_week": 0.5}), message="고쳤어요")])
    r = sv.weekly(SUN)
    assert r["message"] == "고쳤어요" and [p["strength"] for p in r["proposals"]] == [{"per_week": 0.5}] and not r["meta"].get("trimmed")


def test_fixed_order_reviews_once_and_sends_nothing_empty():
    half = prop(strength={"per_week": 0.5})
    roles, sv = fixed_run([judge(), judge()], [coach(prop()), coach(half), coach(half)])
    r = sv.weekly(SUN)                                                               # 새로 낸 제안을 다시 승인받으러 가지 않는다
    assert r["meta"]["by_role"]["judge"] == 2 and r["proposals"] == [] and path(r)[-1] == ("coach", "user")
    assert any("빼고 낸다" in n for n in roles.asked[3][1]["notes"])
    _, sv = fixed_run([judge(), judge(approve=[1])], [coach(prop(), message=" "), coach(prop())])
    r = sv.weekly(SUN)
    assert r["message"] == "이번 주예요." and r["meta"]["gate"] == [] and r["meta"]["by_role"]["coach"] == 2
    _, sv = fixed_run([judge(), judge(reject=[{"n": 1, "reason": "세다"}])], [coach(prop()), coach(prop(), message="핑계예요"), coach(prop(), message="핑계예요"),
                                                                           stub.move("user", {"message": "고쳤어요"})])
    r = sv.weekly(SUN)                                                               # 반려된 것은 작업판에서도 빠져 되돌림 때 다시 걸리지 않는다
    assert r["message"] == "고쳤어요" and r["meta"]["blocked"] == 2 and not r["meta"].get("trimmed")


def test_fixed_order_starts_with_the_reader_and_ends_at_the_limit():
    llm = stub.stub_llm()
    sv = start(MultiBrain(llm, RuleEngine(), fixed=True), text="귀찮아서")
    assert path(sv.store.reports()[0]) == [("reader", "judge"), ("judge", "coach"), ("coach", "user")]
    mine = [x for x in llm.inputs if "submit" in x["tools"]]
    assert len(mine) == 3 and all(prompts.FIXED_RULE_7 in x["system"] and "handoff_to_" not in x["system"] + x["transcript"][0]["text"] for x in mine)
    roles, sv = fixed_run([judge(), judge()], [coach(prop()), coach(prop())], max_turns=4)
    r = sv.weekly(SUN)
    assert r["meta"]["forced"] and r["proposals"] == [] and r["meta"]["blocked"] == 0 and prompts.FINAL_FIXED in roles.llm.inputs[-1]["transcript"][0]["text"]


def test_fixed_order_is_told_the_same_except_for_choosing():
    """두 조건의 글이 고르는 말에서만 다르다 (비교 조건)."""
    for a, b in ((prompts.JUDGE_REVIEW, prompts.JUDGE_REVIEW_FIXED), (prompts.COACH_REVIEW, prompts.COACH_REVIEW_FIXED),
                 (prompts.JUDGE_ONBOARD, prompts.JUDGE_ONBOARD_FIXED), (prompts.COACH_ONBOARD, prompts.COACH_ONBOARD_FIXED), (prompts.READ_TURN, prompts.READ_FIXED)):
        assert "handoff_to_" not in b and "네가 고른다" not in b and len(b) < len(a)
    assert prompts.JUDGE_PROPOSED in prompts.JUDGE_REVIEW and prompts.JUDGE_PROPOSED in prompts.JUDGE_REVIEW_FIXED
    assert prompts.COACH_NOTES in prompts.COACH_REVIEW and prompts.COACH_NOTES in prompts.COACH_REVIEW_FIXED
    for role in ("reader", "judge", "coach"):
        s = prompts.system(role, baton=True, fixed=True)
        assert "submit 도구로 끝낸다" in s and "네가 정한다" not in s and "답은 JSON 하나만" not in s


def test_turn_ends_with_a_move():
    took, calls = [], lambda *names: Step(calls=[ToolCall(str(n), x, {"x": n}) for n, x in enumerate(names)])
    go = Move("handoff_to_b", "", {}, lambda a: took.append(a) or ("막힘" if len(took) < 2 else None))
    m, seen = Meter(), []
    assert go.spec()["strict"] is False and "strict" not in ECHO.spec()              # 빈 칸이 있는 인자라 형식을 강제하지 않는다
    assert turn(scripted(calls("echo", "handoff_to_b"), calls("handoff_to_b")), "r", "s", [], [ECHO], [go], m, seen) == ("handoff_to_b", {"x": 0})
    assert seen == ['{"got": 1}'] and m.blocked == 1 and m.tools == 1 and len(took) == 2
    never = Move("handoff_to_b", "", {}, lambda a: "막힘")
    llm = scripted(*[calls("handoff_to_b")] * 9)
    assert turn(llm, "r", "s", [], [], [never], Meter(), []) == (None, {}) and len(llm.inputs) == MAX_BLOCKED
    llm = ScriptedLLM(lambda s, t, tools: calls("echo"))                             # 자료 도구만 부르면 한도에서 끝난다
    t: list = []
    assert turn(llm, "r", "s", t, [ECHO], [go], Meter(), []) == (None, {}) and len(llm.inputs) == MAX_STEPS + 1
    assert all(x["tools"] == ["echo", "handoff_to_b"] for x in llm.inputs) and "더 쓸 수 없다" in t[-1]["output"]
    assert turn(scripted(Step(text='{"a": 1}'), Step(text="음")), "r", "s", [], [], [go], Meter(), []) == (None, {"a": 1})


def test_rewording_keeps_the_approval_but_a_new_strength_does_not():
    roles = Roles(judge=[judge(), judge(approve=[1], reject=[{"n": 2, "reason": "겹친다"}])],
                  coach=[coach(prop(), prop(action="끊기", strength={})), coach(prop(text="한 번만 줄여 봐요"), to="user")])
    r = with_roles(roles).weekly(SUN)
    assert len(r["proposals"]) == 1 and "배달" in r["proposals"][0]["text"] and "이용을 줄이는" in r["proposals"][0]["text"] and path(r)[-1] == ("coach", "user")
    roles = Roles(judge=[judge(), judge(approve=[1], reject=[{"n": 2, "reason": "겹친다"}]), judge()],
                  coach=[coach(prop(), prop(action="끊기", strength={})), coach(prop(strength={"per_week": 3})), coach()])
    assert with_roles(roles).weekly(SUN)["proposals"] == []


def test_coach_cannot_change_the_verdict():
    roles = Roles(judge=[judge()], coach=[coach(verdicts=[{**V1, "verdict": "인정"}], close=[{"issue_id": "I1", "reason": "봐주자"}], confirm=["I2"])])
    r = with_roles(roles).weekly(SUN)
    assert [v["verdict"] for v in r["verdicts"]] == ["인정 안 함"]
    assert [(i["issue_id"], i["status"], i["certainty"]) for i in r["issues"]] == [("I1", "유지", "확정"), ("I2", "유지", "잠정")]


def test_tool_numbers_cannot_bypass_bound_message_policy():
    def look(system, transcript, tools):
        first = tools and not any(t["role"] == "tool" for t in transcript)
        if first and stub.role_of(system) == "coach" and stub.read_task(transcript)[1]["kind"] != "onboarding":
            return Step(calls=[ToolCall("1", "effect", {"target": "배달", "action": "줄이기", "per_week": 0.9})])
        return roles.policy(system, transcript, tools)

    for say_it in ("77,143", "77,144"):                    # 올바른 값도 대상·기간을 자유 문장에 붙이지 못한다
        roles = Roles(judge=[judge(), judge()], coach=[coach(message=f"한 달 {say_it}원 줄어요")] * 2)
        roles.llm = ScriptedLLM(look)
        assert with_roles(roles).weekly(SUN)["message"] == gates.SAFE_MESSAGE


def test_coach_may_say_the_effect_of_an_approved_proposal():
    roles = Roles(judge=[judge(), judge(approve=[1], reject=[{"n": 2, "reason": "겹친다"}])],
                  coach=[coach(prop(strength={"per_week": 0.9}), prop(action="끊기", strength={})),
                         coach(prop(strength={"per_week": 0.9}), to="user", message="제안의 계산 카드를 확인해 보세요")])
    r = with_roles(roles).weekly(SUN)
    assert r["message"] == "제안의 계산 카드를 확인해 보세요" and r["meta"]["gate"] == []
    assert r["proposals"][0]["effect"]["monthly"] == 77143


@pytest.mark.parametrize("kind", [SingleBrain, MultiBrain])
def test_made_up_numbers_do_not_come_back_as_grounds(kind):
    """지어낸 숫자는 자기 초안·판정 이유·다듬은 맥락·도구 인자를 거쳐도 통과하지 않는다."""
    talk_ = "한 달 87,654원 줄어요"

    def policy(system, transcript, tools):
        tools = looks(tools)
        if tools and not any(t["role"] == "tool" for t in transcript) and stub.read_task(transcript)[1]["kind"] != "onboarding":
            return Step(calls=[ToolCall("1", t["name"], {"use": talk_, "issue_id": talk_, "target": talk_, "action": talk_, "amount": 87654,
                                                         "per_week": 87654, "deadline": "2027-04-30"}) for t in tools]
                        + [ToolCall("2", t["name"], {"target": "배달", "action": "상한 정하기", "amount": 87654}) for t in tools if t["name"] == "effect"])
        if stub.read_task(transcript)[0] == "코멘트 읽기":
            return say(groups=[], contexts=[{"text": talk_, "start": "2026-12-01", "end": None, "ref": "C1"}])
        return roles.policy(system, transcript, tools)

    roles = Roles(judge=[judge(close=[{"issue_id": "I2", "reason": "끝남"}], verdicts=[{**V1, "reason": talk_}])] * 4, coach=[coach(message=talk_)] * 4,
                  single=[whole(message=talk_)] * 4)
    roles.llm = ScriptedLLM(policy)
    sv = with_roles(roles, kind)
    r = sv.weekly(SUN)
    assert r["message"] == gates.SAFE_MESSAGE and len(r["meta"]["gate"]) == 2 and any("87654" in "".join(x) for x in r["meta"]["gate"])
    assert "87,654" not in r["message"]


def test_saved_context_is_not_a_ground_for_numbers(board):
    ctx = {"context_id": "X9", "text": "월세 87,654원", "start": "2026-12-01", "end": None, "source": "comment", "ref": "C1", "certainty": "추정",
           "created_at": "2026-12-06T21:00:00"}
    with_ctx = lambda source: dataclasses.replace(board, view=dataclasses.replace(board.view, contexts=({**ctx, "source": source},)))
    assert ok(Draft(message="87,654원"), with_ctx("comment")) and ok(Draft(message="87,654원"), with_ctx("answer"))


def test_commented_transaction_amounts_still_need_a_bound_reference(board):
    v = board.view
    rows = tuple({**r, "금액": -87_654} if r["거래ID"] == board.new_comments[0]["tx_id"] else r for r in v.rows)
    assert ok(Draft(message="87,654원"), dataclasses.replace(board, view=dataclasses.replace(v, rows=rows)))
    assert ok(Draft(message="87,654원"), board)


def test_judge_cannot_speak_to_the_user():
    roles = Roles(judge=[judge(message="내가 직접 말한다", proposals=[prop()], questions=[{"target": "x", "text": "?"}])], coach=[coach()])
    r = with_roles(roles).weekly(SUN)
    assert r["message"] == "이번 주예요." and not r["proposals"] and not r["questions"]


def objection(*ids, issue="I1", text="억울하대요"):
    return {"issue_id": issue, "reason": text, "evidence": list(ids)}


def test_objection_with_new_evidence_is_heard_once():
    roles = Roles(judge=[judge(), judge(verdicts=[{**V1, "verdict": "보류", "evidence": ["C1", "C2"]}]), judge()],
                  coach=[coach(to="judge", objection=objection("C2")), coach(to="judge", objection=objection("C3")), coach()])
    r = with_roles(roles).weekly(SUN)
    assert path(r) == [("judge", "coach"), ("coach", "judge"), ("judge", "coach"), ("coach", "user")] and r["meta"]["objections"] == 1
    got = roles.asked[2][1]["objection"]
    assert got == {"issue_id": "I1", "new_evidence": [{"id": "C2", "reason": "귀찮아서"}]}              # 코치의 설명 글은 가지 않는다
    assert roles.asked[2][1]["judged"]["verdicts"] == [V1]                        # 판단은 자기가 낸 판정을 이어서 본다
    assert r["verdicts"][0]["verdict"] == "보류"
    assert "판단이 판정을 고쳤다" in roles.asked[3][1]["notes"]


@pytest.mark.parametrize("ids", [["C1"], [], ["H0"], ["C99"], "C2"])
def test_objection_without_new_words_is_refused(ids):
    roles = Roles(judge=[judge()], coach=[coach(to="judge", objection={"issue_id": "I1", "reason": "그래도", "evidence": ids}), coach()])
    r = with_roles(roles).weekly(SUN)
    assert path(r) == [("judge", "coach"), ("coach", "user")] and r["meta"]["objections"] == 0


def test_judge_sends_the_reader_back_to_the_comments():
    relabel = read(labels=[{"comment_id": "C1", "reason": "야근"}, {"comment_id": "C99", "reason": "x"}])
    roles = Roles(judge=[judge("reader", use="배달"), judge()], reader=[relabel], coach=[coach()])
    sv = with_roles(roles)
    r = sv.weekly(SUN)
    assert path(r) == [("judge", "reader"), ("reader", "judge"), ("judge", "coach"), ("coach", "user")] and r["meta"]["rereads"] == 1
    assert roles.asked[1][1]["reread"] == "배달"
    assert roles.asked[2][1]["reread_done"] == [{"use": "배달", "labels": [{"comment_id": "C1", "purpose": None, "reason": "야근"}]}]
    assert sv.store.view("2026-12-07").labels["C1"]["reason"] == "야근"


def talkative(roles):
    """배달 말고 카페·식사에도 코멘트가 있다."""
    sv = with_roles(roles)
    for n, use in enumerate(("카페", "식사")):
        sv.add_day([row(f"X{n}", "2026-12-04", use)], "2026-12-04T22:30:00")
        sv.comment(f"X{n}", "사정", "2026-12-04T23:00:00")
    return sv


def test_rereading_has_a_limit():
    roles = Roles(judge=[judge("reader", use=u) for u in ("배달", "카페", "식사")] + [judge()], coach=[coach()])
    r = talkative(roles).weekly(SUN)
    assert r["meta"]["rereads"] == 2 and path(r)[-2:] == [("judge", "coach"), ("coach", "user")]
    assert [x[1]["rereadable"] for x in roles.asked if x[0] == "judge"] == [["배달", "식사", "카페"], ["식사", "카페"], ["식사"], ["식사"]]
    assert r["meta"]["blocked"] == 1 and "handoff_to_reader" not in roles.llm.inputs[-2]["tools"]                # 한도를 넘으면 그 길이 없다


@pytest.mark.parametrize("use", ["택시", "없는 용도", None, ["배달"]])
def test_there_is_nothing_to_reread_without_comments(use):
    r = with_roles(Roles(judge=[judge("reader", use=use), judge()], coach=[coach()])).weekly(SUN)
    assert r["meta"]["rereads"] == 0 and path(r) == [("judge", "coach"), ("coach", "user")]


def test_the_same_use_is_reread_once():
    again = judge("reader", use="배달")
    r = with_roles(Roles(judge=[again, again, judge()], coach=[coach()])).weekly(SUN)
    assert r["meta"]["rereads"] == 1 and path(r)[-2:] == [("judge", "coach"), ("coach", "user")]


def test_one_context_per_word_of_the_user():
    """같은 말을 두 번 다듬으면 나중 것만 남는다."""
    c = lambda text, ref: {"text": text, "start": "2026-12-01", "end": None, "ref": ref}
    roles = Roles(judge=[judge("reader", use="배달"), judge("reader", use="카페"), judge()],
                  reader=[read(contexts=[c("배달: 야근", "C1"), c("배달: 귀찮음", "C2")]), read(contexts=[c("배달: 잦은 야근", "C1")])],
                  coach=[coach()])
    sv = talkative(roles)
    sv.weekly(SUN)
    assert [x["text"] for x in sv.store.view("2026-12-07").contexts if x["source"] == "comment"] == ["배달: 귀찮음", "배달: 잦은 야근"]


def test_turn_limit_forces_the_coach_to_finish():
    roles = Roles(judge=[judge()] + [judge(reject=[{"n": 1, "reason": "x"}])] * 9,
                  coach=[coach(prop(strength={"per_week": n})) for n in range(1, 9)])
    r = with_roles(roles, max_turns=5).weekly(SUN)
    assert r["meta"]["forced"] and r["meta"]["turns"] == 5 and r["meta"]["batons"][-1]["why"] == "한도"
    assert r["proposals"] == [] and r["meta"]["dropped"] == ["배달 줄이기"]
    last = roles.llm.inputs[-1]
    assert last["tools"] == ["respond_to_user"] and prompts.FINAL in last["transcript"][0]["text"]


def test_gate_sends_ledger_problems_to_the_judge_and_text_problems_to_the_coach():
    roles = Roles(judge=[judge(confirm=["I2"]), judge(confirm=[])], coach=[coach(message="99,999원이에요"), coach(message="고쳤어요")])
    r = with_roles(roles).weekly(SUN)
    assert r["message"] == "고쳤어요" and any("확정할 근거" in x for x in r["meta"]["gate"][0])
    assert any("근거 ID" in x for x in r["meta"]["gate"][0])
    assert path(r) == [("judge", "coach"), ("coach", "user"), ("gate", "judge"), ("judge", "coach"), ("coach", "user")]
    texts = [x["transcript"][0]["text"] for x in roles.llm.inputs if "[되돌림]" in x["transcript"][0]["text"]]
    assert len(texts) == 2 and "확정할 근거" in texts[0] and "숫자" not in texts[0].split("[되돌림]")[1].split("[자료]")[0]
    assert "99999" in texts[1].split("[되돌림]")[1].split("[자료]")[0]


def test_gate_fix_by_the_coach_only():
    roles = Roles(judge=[judge()], coach=[coach(message="핑계예요"), coach(message="고쳤어요")])
    r = with_roles(roles).weekly(SUN)
    assert path(r)[2:] == [("gate", "coach"), ("coach", "user")] and r["verdicts"] and r["message"] == "고쳤어요"


def test_multi_falls_back_to_the_safe_message():
    r = with_roles(Roles(judge=[judge()], coach=[coach(message="핑계예요")] * 3)).weekly(SUN)
    assert r["meta"]["trimmed"] == ["메시지"] and r["message"] == gates.SAFE_MESSAGE and r["verdicts"]           # 판정은 멀쩡하므로 살린다
    r = with_roles(Roles(judge=[judge(confirm=["I99"])] * 3, coach=[coach()] * 3)).weekly(SUN)
    assert r["meta"]["safe"] and not r["verdicts"]


def test_new_answer_starts_with_the_reader():
    q = {"target": "택시", "text": "택시는 왜 타셨어요?", "options": []}
    neat = read(contexts=[{"text": "택시: 피곤함", "start": "2026-12-06", "end": None, "ref": "Q12"},
                          {"text": "근거 없음", "start": "2026-12-06", "end": None, "ref": "Q99"}])
    roles = Roles(judge=[judge(), judge()], coach=[coach(questions=[q]), coach()], reader=[neat])
    sv = with_roles(roles)
    asked = sv.weekly(SUN)["questions"][0]
    sv.answer(asked["question_id"], f"{SUN}T22:00:00", text=f"{SECRET} 너무 피곤해서")
    roles.q["reader"][0].calls[0].args["contexts"][0]["ref"] = asked["question_id"]
    r = sv.weekly(SUN2)
    assert path(r)[0] == ("reader", "judge")
    seen = next(d for role, d, _ in roles.asked[2:] if role == "judge")
    assert "택시: 피곤함" in json.dumps(seen["contexts"], ensure_ascii=False) and SECRET not in json.dumps(seen, ensure_ascii=False)
    assert [c["text"] for c in sv.store.view("2026-12-14").contexts if c["source"] == "comment"] == ["택시: 피곤함"]
    sv.weekly(dt.date(2026, 12, 20))
    assert roles.asked[-2][0] != "reader" and [a[0] for a in roles.asked].count("reader") == 1        # 한 번 다듬은 답은 다시 읽지 않는다


def monthly_run(now, coach_asks):
    q = [{"target": "배달", "text": "요즘도 귀찮아서인가요?", "options": []}] if coach_asks else []
    weeks = 4
    roles = Roles(judge=[judge()] * weeks + [judge(confirm=[], verdicts=[{**V1, "verdict": now}])],
                  coach=[coach()] * weeks + [coach(questions=q)])
    sv = with_roles(roles)
    for w in range(weeks):
        sv.weekly(SUN + dt.timedelta(days=7 * w))
    return roles, sv.monthly(MONTH)


def test_monthly_rejudges_and_asks_the_user_when_it_differs():
    roles, r = monthly_run("인정", coach_asks=False)
    assert "verdicts" not in next(d for role, d, _ in reversed(roles.asked) if role == "judge")
    assert roles.asked[-1][1]["changed"] == [{"issue_id": "I1", "target": "배달", "reason": "귀찮아서", "was": "인정 안 함", "now": "인정"}]
    assert [q["target"] for q in r["questions"]] == ["배달"] and "배달" in r["questions"][0]["text"] and "어떤 때" in r["questions"][0]["text"]
    _, r = monthly_run("인정", coach_asks=True)
    assert len(r["questions"]) == 1 and "배달" in r["questions"][0]["text"]          # 코치가 물었으면 또 묻지 않는다
    roles, r = monthly_run("인정 안 함", coach_asks=False)
    assert r["questions"] == [] and "changed" not in roles.asked[-1][1]


def test_onboarding_goes_through_the_same_three():
    llm = stub.stub_llm()
    sv = start(MultiBrain(llm, RuleEngine()), text="귀찮아서")
    r = sv.store.reports()[0]
    assert path(r) == [("reader", "judge"), ("judge", "coach"), ("coach", "user")] and r["proposals"] == []
    assert {i["certainty"] for i in r["issues"]} == {"잠정"} and r["goal_proposal"]["plan"]["monthly_target"] == 200_000


# ================================================================ N1~N3 완주
MAKE = {"single": lambda w: SingleBrain(stub.stub_llm(), RuleEngine()), "multi": lambda w: MultiBrain(stub.stub_llm(), RuleEngine())}


@pytest.fixture(scope="module")
def runs():
    return {(p, b): simulate(p, MAKE[b]) for p in PERSONAS for b in MAKE}


@pytest.mark.parametrize("brain", list(MAKE))
@pytest.mark.parametrize("pid", PERSONAS)
def test_personas_run_from_onboarding_to_january(runs, pid, brain):
    run = runs[pid, brain]
    assert [r["kind"] for r in run.reports].count("monthly") == 2 and len(run.reports) == 11
    assert not any(r["meta"].get("safe") or r["meta"]["gate"] for r in run.reports)
    seen = {i["status"] for r in run.reports for i in r["issues"]}
    assert seen >= {"추가", "유지", "해결"}
    assert all(r["achievement"] and r["trajectory"] for r in run.reports if r["kind"] == "monthly")
    assert any(r["follow_ups"] for r in run.reports) and all(r["tone"] for r in run.reports[1:])
    assert all(p["effect"] is not None for r in run.reports for p in r["proposals"])
    if brain == "multi":
        assert all(r["meta"]["turns"] <= 8 and not r["meta"]["forced"] for r in run.reports)


@pytest.mark.parametrize("brain", list(MAKE))
def test_same_run_twice(runs, brain):
    cut = lambda r: {k: v for k, v in r.items() if k != "meta"}
    assert [cut(r) for r in simulate("N2", MAKE[brain]).reports] == [cut(r) for r in runs["N2", brain].reports]


@pytest.mark.parametrize("pid", PERSONAS)
def test_judge_input_has_no_comment_text_in_real_runs(pid):
    """실제 페르소나의 한 줄 코멘트가 판단의 입력에 나오지 않는다 (키워드 코멘트는 이유 이름과 같을 수 있어 뺀다)."""
    llm = stub.stub_llm()
    run = simulate(pid, lambda w: MultiBrain(llm, RuleEngine()))
    kinds = {k: v["kind"] for k, v in run.world.truth["comments"].items()}
    lines = {c["text"] for c in run.service.store.view("2027-02-28").comments if kinds.get(c["tx_id"]) == "line"}
    seen = texts_of(llm, "judge")
    assert len(lines) >= 5 and [t for t in lines if t in seen] == []


# ================================================================ 유저 시뮬레이터
def test_user_checks_statements_against_what_they_believe():
    w = W.build(W.load("N1"))
    u = User(w)
    q = lambda target, text: {"question_id": "Q1", "kind": "confirm", "target": target, "text": text, "options": ["맞아요", "아니에요"],
                              "multi": False, "asked_at": ""}
    said = lambda target, text: u.answer(q(target, text), dt.date(2026, 12, 1))["choices"][0]
    assert said("카페", "카페는 주로 외근 미팅 때문이에요.") == "맞아요"
    assert said("배달", "배달은 야근 때문이에요.") == "맞아요"                     # 틀린 첫인상: 본인은 그렇게 믿는다
    assert said("배달", "배달은 귀찮아서 시켜요.") == "아니에요"                  # 실제 이유인데 아니라고 한다
    assert said("배달", "배달에 한 달 160,000원쯤 써요.") == "맞아요"
    assert said("배달", "배달은 친구 옴, 집들이 때문이에요.") == "맞아요"          # 실제 이유만 짚은 것이 아니면 따지지 않는다
    assert said("택시", "택시는 주로 막차 때문이에요.") == ("맞아요" if dict(u.reason_share("택시", w.start, w.d0)).get("막차", 0) >= 0.1 else "아니에요")
    assert said("없는 용도", "무언가요") == "맞아요"


# ================================================================ 경계
def test_brains_do_not_read_the_truth_or_call_the_network():
    root = pathlib.Path(__file__).resolve().parents[1] / "src/spending_agent/coach/brains"
    for f in root.glob("*.py"):
        text = f.read_text(encoding="utf-8")
        assert not re.search(r"\bopenai\b|requests|urllib|http", text), f.name


def test_real_llm_is_not_wired_into_the_runner():
    """실제 LLM 은 sim/llms.py 한 곳에서만 만들고, 부르는 곳은 예산을 거는 compare 와 evaluate 뿐이다."""
    from spending_agent.coach.sim import run
    assert set(run.BRAINS) == {"oracle", "single-own", "single", "duo", "multi", "multi-open", "multi-fixed", "dynamic", "dynamic-words"}
    root = pathlib.Path(run.__file__).parents[1]
    texts = {f.name: f.read_text(encoding="utf-8") for f in root.rglob("*.py")}
    assert [n for n, t in texts.items() if "OpenAIResponses" in t] == ["gpt.py"]
    assert [n for n, t in texts.items() if "GPT(" in t and n != "gpt.py"] == ["llms.py"]
    assert sorted(n for n, t in texts.items() if "AnthropicMessages" in t) == ["claude.py", "llms.py"]      # 만드는 곳은 llms.real 하나
    callers = sorted(n for n, t in texts.items() if "llms.real(" in t)
    assert callers == ["compare.py", "evaluate.py"]
    assert all(texts[n].count("llms.real(") == texts[n].count("llms.Budget(llms.real(") == 1 for n in callers)     # 둘 다 예산을 건다
