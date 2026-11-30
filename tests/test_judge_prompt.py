"""LLM 심판이 도구 결과를 끝까지 보는지 (baseline.score.judge_cases). 가짜 LLM 만 쓴다."""
from spending_agent.baseline.llm import ScriptedLLM, Step
from spending_agent.baseline.score import JUDGE_LIMIT, judge_cases

TRUTH = {"facts": {}, "rubric": {"cases": [{"id": "C", "check_at": "2026-12-01"}]}}


def _judge(size):
    tools = [{"name": "list_transactions", "args": {}, "output": {"rows": "가" * size}},
             {"name": "calculate", "args": {}, "output": {"result": "마지막-계산-결과"}}]
    run = {"feedbacks": [{"date": "2026-12-01", "output": {}, "questions": [], "tools": tools}]}
    llm = ScriptedLLM(lambda *_: Step(text='{"verdict": "PASS"}'))
    case = judge_cases(run, TRUTH, llm)[0]
    return case, llm.inputs[0]["transcript"][0]["text"]


def test_judge_sees_last_tool_result_of_a_long_feedback():
    case, prompt = _judge(50_000)
    assert "마지막-계산-결과" in prompt and "truncated" not in case


def test_judge_marks_truncated_case():
    case, prompt = _judge(JUDGE_LIMIT)
    assert case["truncated"] is True and "마지막-계산-결과" not in prompt
