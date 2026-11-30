"""싱글 에이전트 v2 에서 원본과 다른 동작: 한국어만, 같은 질문·제안 반복 막기. 가짜 LLM 만 쓴다."""
import json

from spending_agent.baseline.harness import FeedbackCtx
from spending_agent.baseline.llm import ScriptedLLM, Step, ToolCall
from spending_agent.baseline.single_v2 import SingleAgentV2, same_target, settlement_candidates


class Box:
    """질문만 받는 도구 상자. 실제로 유저에게 간 질문을 남긴다."""

    max_questions = 3

    def __init__(self):
        self.asked = []

    def specs(self):
        return [{"name": "ask_user"}]

    def call(self, name, args):
        self.asked.append(args)
        return {"ok": True, "user_answer": "새 답"}

    def dump(self, out):
        return json.dumps(out, ensure_ascii=False)


def _answer(message="내역을 확인했어요.", suggestions=(), issues=None):
    if issues is None:                     # 제안한 대상은 쟁점에도 있어야 다시 쓰라고 하지 않는다
        issues = [{"type": "습관 지출 증가", "target": s["target"]} for s in suggestions]
    out = {"issues": issues, "suggestions": list(suggestions), "message": message}
    return Step(text=json.dumps(out, ensure_ascii=False))


def _ask(target, question="계속 쓰세요?"):
    return Step(calls=[ToolCall("q1", "ask_user", {"target": target, "question": question})])


def _run(steps, memory=None, today="2026-12-13"):
    steps = iter(steps)
    llm = ScriptedLLM(lambda *_: next(steps))
    agent = SingleAgentV2(llm)
    agent.memory.update(memory or {})
    box = Box()
    out = agent.feedback(FeedbackCtx(today, "weekly", None, box, lambda o: {"ok": True}))
    return out, box, llm


QA = {"qa": [{"date": "2026-12-01", "target": "소리랑 뮤직과 멜로디플러스", "question": "?", "answer": "해지를 안 했네요"}]}


def test_answered_question_is_not_asked_again():
    out, box, llm = _run([_ask("소리랑 뮤직"), _answer()], dict(QA))
    assert box.asked == [] and out["_meta"]["blocked_questions"] == 1
    assert "해지를 안 했네요" in llm.inputs[-1]["transcript"][-1]["output"]
    assert out["_meta"]["blocked_log"] == [{
        "target": "소리랑 뮤직", "question": "계속 쓰세요?", "why": "같은 질문",
        "asked_target": "소리랑 뮤직과 멜로디플러스", "asked_on": "2026-12-01", "answer": "해지를 안 했네요"}]


def test_new_target_and_old_answer_are_asked():
    assert len(_run([_ask("웹툰패스 4,900원"), _answer()], dict(QA))[1].asked) == 1
    assert len(_run([_ask("소리랑 뮤직"), _answer()], dict(QA), today="2027-01-10")[1].asked) == 1


def test_unknown_answer_can_be_asked_once_more():
    unknown = {"date": "2026-12-01", "target": "33,000원 입금", "question": "?", "answer": "잘 모르겠어요."}
    assert len(_run([_ask("33,000원 입금"), _answer()], {"qa": [unknown]})[1].asked) == 1
    assert _run([_ask("33,000원 입금"), _answer()], {"qa": [unknown, unknown]})[1].asked == []


def test_japanese_question_is_rejected_before_reaching_user():
    out, box, _ = _run([_ask("일본 여행", "現在の貯蓄は使えますか？"), _ask("일본 여행"), _answer()])
    assert [q["question"] for q in box.asked] == ["계속 쓰세요?"] and out["_meta"]["foreign_questions"] == 1
    assert out["_meta"]["blocked_log"][0]["why"] == "한국어 아님"


def test_japanese_message_is_rewritten():
    out, _, llm = _run([_answer("解約してください"), _answer("해지를 확인해 주세요.")])
    assert out["message"] == "해지를 확인해 주세요." and out["_meta"]["retries"] == 1
    assert "한국어" in llm.inputs[-1]["transcript"][-1]["text"]


def test_repeated_suggestion_is_removed_even_if_model_insists():
    past = {"suggestions": [{"date": "2026-12-01", "target": "배달", "action": "줄이기", "decision": "수락"}]}
    again = _answer(suggestions=[{"target": "배달", "action": "줄이기"}, {"target": "무비온", "action": "해지"}])
    out, _, _ = _run([again, again, again], past)
    assert [x["target"] for x in out["suggestions"]] == ["무비온"] and out["_meta"]["blocked_suggestions"] == 1


def test_cooldown_expires_and_rejection_blocks_every_action():
    held = {"suggestions": [{"date": "2026-12-01", "target": "배달", "action": "줄이기", "decision": "보류"}]}
    later = _run([_answer(suggestions=[{"target": "배달", "action": "줄이기"}])], held, "2026-12-20")[0]
    assert len(later["suggestions"]) == 1
    refused = {"suggestions": [{"date": "2026-12-01", "target": "씨네박스", "action": "해지", "decision": "거절"}]}
    other = _answer(suggestions=[{"target": "씨네박스", "action": "바꾸기"}])
    assert _run([other, other, other], refused)[0]["suggestions"] == []


def test_same_target_ignores_generic_words_and_ids():
    assert same_target("웹툰패스 2026-12-05 결제 TB8D00984B3", "2026-12-05 웹툰패스 4,900원 결제")
    assert not same_target("매월 26일 200,000원 출금", "매월 27일 650,000원 출금")


def test_follow_up_is_allowed_once_after_accepting_a_suggestion():
    accepted = {"date": "2026-12-01", "target": "소리랑 뮤직", "action": "해지", "decision": "수락"}
    out, box, _ = _run([_ask("소리랑 뮤직", "해지하셨나요?"), _answer()], {**QA, "suggestions": [accepted]})
    assert len(box.asked) == 1 and out["_meta"]["blocked_questions"] == 0
    followed = QA["qa"] + [{"date": "2026-12-06", "target": "소리랑 뮤직", "question": "?", "answer": "아직이요"}]
    assert _run([_ask("소리랑 뮤직"), _answer()], {"qa": followed, "suggestions": [accepted]})[1].asked == []


def _row(day, kind, category, amount, name="x"):
    return {"날짜": day, "타입": kind, "대분류": category, "금액": amount, "내용": name}


def test_settlement_candidate_links_inflows_to_the_payment():
    rows = [_row("2026-09-15", "지출", "통신", -80000, "가족통신"), _row("2026-09-10", "지출", "식비", -60000, "식당")]
    rows += [_row(f"2026-09-{d}", "수입", "미분류", 20000) for d in (16, 17, 18)]
    found = settlement_candidates(rows)
    assert [(c["paid_for"], c["share"], c["people"], c["received_count"]) for c in found] == [("가족통신", 20000, 4, 3)]


def test_no_settlement_candidate_without_matching_inflows():
    rows = [_row("2026-09-15", "지출", "통신", -80000), _row("2026-09-01", "수입", "미분류", 20000),
            _row("2026-09-16", "수입", "급여", 20000), _row("2026-10-20", "수입", "미분류", 20000)]
    assert settlement_candidates(rows) == []


def test_missing_issues_are_asked_for_once():
    delivery = [{"target": "배달", "action": "줄이기"}]
    goal = {"goal": {"name": "여행"}}
    complete = _answer(suggestions=delivery, issues=[{"type": "습관 지출 증가", "target": "배달"},
                                                     {"type": "목표 진척", "target": "여행"}])
    out, _, llm = _run([_answer(suggestions=delivery, issues=[]), complete], goal)
    asked = llm.inputs[-1]["transcript"][-1]["text"]
    assert "배달, 목표 진척" in asked and out["_meta"]["missing_issues"] == 1 and len(out["issues"]) == 2


def test_calculate_many_runs_each_expression_through_calculate():
    from spending_agent.baseline.tools import ToolBox

    box = ToolBox(None)
    llm = ScriptedLLM(lambda *_: _answer())
    out = SingleAgentV2(llm)._call_tool(box, "calculate_many", {"expressions": ["1+2", "10*3"]}, {})
    assert [r["value"]["result"] for r in out["results"]] == [3, 30]
    assert [t["name"] for t in box.log] == ["calculate", "calculate"] and len(box.results()) == 2

