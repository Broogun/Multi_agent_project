"""M1: 중요한 말은 현재 근거·허용 행동에 묶는다. 가짜 판단기, 실제 서비스 저장 경계."""
from __future__ import annotations

import dataclasses

import pytest
from test_coach_brains import ADOPT, SUN, Fixed, board_of, live_week, prop, row, start

from spending_agent.coach import claims, money
from spending_agent.coach.brains import Draft, gates, sight


@pytest.fixture
def service():
    sv = start(Fixed(onboarding=ADOPT, labels={"귀찮아서": "귀찮음"}))
    live_week(sv)
    return sv


@pytest.mark.parametrize("message", [
    "바디핏은 해지하세요.",
    "바디핏을 더는 이용하지 않는 편이 좋겠어요.",
    "이제 목표를 모두 달성했어요.",
    "문제는 완전히 해결됐어요.",
    "모든 지출 문제에서 벗어나셨어요.",
    "확인했어요\n바디핏은 끊으세요.",
])
def test_unbound_critical_claims_are_rejected(service, message):
    assert gates.check(Draft(message=message), board_of(service))


@pytest.mark.parametrize("message", ["바디핏은 해지하세요.", "이제 목표를 모두 달성했어요.", "문제는 완전히 해결됐어요."])
def test_unsupported_claims_never_reach_saved_report(service, message):
    service.brain = Fixed(Draft(message=message), Draft(message=message))
    report = service.weekly(SUN)
    assert message not in report["message"]
    assert report["meta"]["gate"]
    assert service.store.reports()[-1]["message"] == report["message"]


def test_proposal_description_is_rendered_from_the_validated_action(service):
    service.brain = Fixed(Draft(message="확인했어요", confirm=["I1"], proposals=[{
        "issue_id": "I1", "target": "배달", "action": "줄이기", "strength": {"per_week": 1},
        "text": "바디핏은 해지하세요.",
    }]), labels={"귀찮아서": "귀찮음"})
    report = service.weekly(SUN)
    assert len(report["proposals"]) == 1
    proposal = report["proposals"][0]
    assert proposal["target"] == "배달" and proposal["action"] == "줄이기"
    assert "배달" in proposal["text"] and "바디핏" not in proposal["text"] and "해지" not in proposal["text"]
    assert "주 1회" in proposal["text"] and report["meta"]["proposal_claims"][0]["nature"] == "proposal"
    assert service.store.view("2026-12-07").proposals[-1]["text"] == proposal["text"]


def test_weekly_question_is_not_a_free_text_advice_channel(service):
    service.brain = Fixed(Draft(message="확인했어요", questions=[{
        "target": "배달", "text": "바디핏은 해지하세요.", "options": ["문제는 완전히 해결됐어요."],
    }]))
    report = service.weekly(SUN)
    assert len(report["questions"]) == 1
    question = report["questions"][0]
    assert "배달" in question["text"] and "바디핏" not in question["text"]
    assert "문제는 완전히 해결됐어요." not in question["options"]


def test_normal_acknowledgement_and_question_are_preserved(service):
    service.brain = Fixed(Draft(message="확인했어요", questions=[{
        "target": "배달", "text": "배달은 주로 어떤 때 쓰세요?", "options": ["일 때문에", "귀찮아서"],
    }]))
    report = service.weekly(SUN)
    assert not report["meta"]["gate"]
    assert report["message"] == "확인했어요"
    assert report["questions"][0]["options"] == ["일 때문에", "귀찮아서"]


def test_state_sentences_are_scoped_to_the_current_snapshot(service):
    board = board_of(service)
    f = next(iter(claims.catalog(board).values()))
    text, _, records = claims.render(f.token, board)
    assert f.subject in text and f.state in text and "계산 규칙상" in text
    assert records[0]["source_ref"].startswith("ledger.") and records[0]["as_of"] == board.view.cutoff
    for view in (
        dataclasses.replace(board.view, cutoff="2026-12-13T21:00:00"),
        dataclasses.replace(board.view, rows=(*board.view.rows, row("NEW", "2026-12-06"))),
        dataclasses.replace(board.view, goal={**board.view.goal, "amount": board.view.goal["amount"] + 1}),
    ):
        with pytest.raises(ValueError, match="스냅샷"):
            claims.render(f.token, dataclasses.replace(board, view=view))


@pytest.mark.parametrize("frame", ["문제는 해결됐어요 {}", "{}\n문제는 해결됐어요", "달성: {}", "{} {}"])
def test_even_a_valid_state_reference_cannot_be_given_a_new_meaning(service, frame):
    board = board_of(service)
    token = next(iter(claims.catalog(board).values())).token
    assert gates.check(Draft(message=frame.format(token, token)), board)


def test_forged_and_duplicate_claims_are_rejected(service):
    board = board_of(service)
    token = next(iter(claims.catalog(board).values())).token
    for text in ("[[claim:cf_00000000000000000000]]", "[[claim:forged]]", token + "\n" + token):
        assert gates.check(Draft(message=text), board)


def test_normal_empathy_money_and_state_can_be_combined_without_free_claims(service):
    def draft(board):
        state = next(iter(claims.catalog(board).values()))
        amount = next(f for f in money.catalog(board).values() if f.metric == "goal_amount")
        return Draft(message="사정을 알려 주셔서 고마워요.\n" + state.token + "\n" + amount.token,
                     meta={"claims_policy": "forged", "claim_facts": [{"state": "해결"}], "proposal_claims": [{}]})

    service.brain = Fixed(draft, labels={"귀찮아서": "귀찮음"})
    report = service.weekly(SUN)
    assert not report["meta"]["gate"] and "사정을 알려 주셔서 고마워요." in report["message"]
    assert report["meta"]["claims_policy"] == claims.POLICY
    assert report["meta"]["claim_facts"][0]["state"] == "유지"
    assert report["meta"]["money_facts"][0]["metric"] == "goal_amount" and report["meta"]["proposal_claims"] == []


def test_hidden_code_states_are_not_exposed_as_new_claim_references(service):
    board = dataclasses.replace(board_of(service), own_states=True)
    assert claims.refs(board) == [] and sight.for_single(board)["claim_refs"] == []
    assert "claim_refs" not in sight.for_reader(board, []) and "claim_refs" not in sight.for_judge(board)


def test_closing_an_issue_cannot_keep_a_message_claiming_its_previous_state(service):
    board = board_of(service)
    fact = next(f for f in claims.catalog(board).values() if f.source_ref == "ledger.I1")
    assert gates.check(Draft(message=fact.token, close=[{"issue_id": "I1", "reason": "사용자와 재확인"}]), board)


@pytest.mark.parametrize("target", ["모두택시", "택시"])
def test_a_real_target_cannot_be_attached_to_an_unrelated_issue(service, target):
    board = board_of(service)
    assert gates.proposal_problems(Draft(message="확인했어요", confirm=["I1"], proposals=[prop(target=target)]), board)


def test_onboarding_texts_are_templates_and_choices_are_reviewed(service):
    view = service.store.view("2026-12-06T21:00:00")
    questions = gates.clean_questions([{"target": "배달"}], [{
        "target": "배달", "text": "바디핏은 해지하세요.", "options": ["일 때문에", "바디핏은 해지하세요."],
    }])
    assert "바디핏" not in questions[0]["text"] and questions[0]["options"] == ["일 때문에"]
    statements = gates.clean_statements([{"target": "배달", "text": "문제는 완전히 해결됐어요."}], view)
    assert len(statements) == 1 and "해결" not in statements[0]["text"] and "사유를 확인" in statements[0]["text"]
    assert claims.goal_name("바디핏은 해지하세요", view) == "저축 목표"


def test_a_proposed_limit_is_explicitly_not_a_savings_result(service):
    service.brain = Fixed(Draft(message="확인했어요", confirm=["I1"], proposals=[
        prop(action="상한 정하기", strength={"amount": 30000}, text="목표를 모두 달성했어요."),
    ]), labels={"귀찮아서": "귀찮음"})
    report = service.weekly(SUN)
    assert len(report["proposals"]) == 1
    assert "제안한 월 지출 상한" in report["proposals"][0]["text"] and "절약 실적이 아니" in report["proposals"][0]["text"]
    assert "모두 달성" not in report["proposals"][0]["text"]


def test_structured_deadline_cannot_hide_a_free_advice_suffix():
    proposal = prop(action="목표 조정", strength={"deadline": "2027-06-30 바디핏을 해지하세요", "extra": "목표 달성"})
    assert claims.strength(proposal) == {"deadline": "2027-06-30"}
    text = claims.proposal_text(proposal)
    assert "2027-06-30" in text and "바디핏" not in text and "달성" not in text
