"""전송된 복사본, 제공자 요청, 재시도와 실패를 검사한다. 외부 API 호출 없음."""
from __future__ import annotations

import copy
import json
import logging
from types import SimpleNamespace

import pytest
from consent_helpers import allowed_ai
from test_coach_brains import ADOPT, Fixed, board_of, live_week, start
from test_coach_claude import Client, reply, text

from spending_agent.baseline.llm import ScriptedLLM, Step, ToolCall
from spending_agent.coach.brains import Draft, gates
from spending_agent.coach.brains.loop import Meter, Move, Tool, talk, turn
from spending_agent.coach.claude import AnthropicMessages
from spending_agent.coach.gpt import GPT
from spending_agent.coach.provider import stopped
from spending_agent.coach.security import POLICY_VERSION, RequestBlocked, call_llm, prepare_request, redact_text
from spending_agent.coach.types import ANSWER_MAX

SECRETS = ("010-1234-5678", "110-234-567890", "900101-1234567", "member@example.test")


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.delenv("COACH_LLM_ENABLED", raising=False)


@pytest.mark.parametrize("secret", [*SECRETS, "01012345678", "+82-10-1234-5678", "０１０－１２３４－５６７８"])
def test_patterns_are_removed_from_outgoing_text(secret):
    clean = redact_text(f"야근이라서 {secret}")
    assert secret not in clean and clean.startswith("야근이라서 ") and "[가림:" in clean


def test_financial_amounts_dates_and_business_ids_survive():
    normal = "2026-12-06T21:00:00 C123 T123 I1 1,234,567원 120000원 3회"
    assert redact_text(normal) == normal


def test_long_unbroken_text_is_preserved():
    normal = "가" * 100_000
    assert redact_text(normal) == normal


def test_request_is_a_copy_and_all_textual_channels_are_checked():
    transcript = [
        {"role": "user", "text": f"가입 답: {SECRETS[0]}"},
        {"role": "assistant", "text": SECRETS[1], "calls": [ToolCall("c1", "detail", {"note": SECRETS[2]})]},
        {"role": "tool", "call_id": "c1", "output": json.dumps({"note": SECRETS[3]})},
        {"role": "user", "text": "다시", "closed": [{"name": "detail", "description": SECRETS[0]}]},
    ]
    before = copy.deepcopy(transcript)
    system, outgoing, tools = prepare_request(SECRETS[0], transcript, [{"description": SECRETS[3]}])
    wire = json.dumps([system, outgoing, tools], ensure_ascii=False, default=lambda x: vars(x))
    assert all(s not in wire for s in SECRETS) and transcript == before
    assert outgoing[1]["calls"][0].id == "c1" and outgoing[2]["call_id"] == "c1"
    assert json.loads(outgoing[2]["output"])["note"] == "[가림:이메일]"


def test_escaped_json_cannot_bypass_the_native_check():
    encoded = '{"phone":"\\u0030\\u0031\\u0030-1234-5678"}'
    with pytest.raises(RequestBlocked, match="개인정보"):
        prepare_request("s", [{"role": "assistant", "native": [{"type": "function_call", "arguments": encoded}]}], [])


def test_sdk_native_is_checked_without_rewriting_signed_blocks():
    class Native:
        def model_dump(self, **kwargs):
            return {"type": "thinking", "thinking": "확인", "signature": "signed-token"}

    clean = {"role": "assistant", "native": [Native()]}
    _, sent, _ = prepare_request("s", [clean], [])
    assert sent[0]["native"] == [{"type": "thinking", "thinking": "확인", "signature": "signed-token"}]
    unsafe = [{"role": "assistant", "native": [{"type": "thinking", "thinking": SECRETS[0], "signature": "keep"}]}]
    before = copy.deepcopy(unsafe)
    with pytest.raises(RequestBlocked, match="개인정보"):
        prepare_request("s", unsafe, [])
    assert unsafe == before
    with pytest.raises(RequestBlocked, match="블록"):
        prepare_request("s", [{"role": "assistant", "native": [object()]}], [])


@pytest.mark.parametrize("use_turn", [False, True])
def test_tool_results_and_retry_history_are_checked_each_time(use_turn):
    def policy(system, transcript, tools):
        tool_results = [t for t in transcript if t["role"] == "tool"]
        if not tool_results:
            return Step(calls=[ToolCall("c1", "detail", {})])
        if use_turn:
            return Step(calls=[ToolCall("end", "respond_to_user", {"ok": True})])
        if len([t for t in transcript if t["role"] == "assistant"]) == 1:
            return Step(text="JSON 아님")
        return Step(text='{"ok": true}')

    llm, meter = ScriptedLLM(policy), Meter()
    kit = [Tool("detail", "설명", {"type": "object"}, lambda a: {"note": SECRETS[0], "amount": 20000})]
    transcript = [{"role": "user", "text": "작업"}]
    if use_turn:
        move = Move("respond_to_user", "끝", {"type": "object"}, lambda a: None)
        assert turn(llm, "coach", "s", transcript, kit, [move], meter, []) == ("respond_to_user", {"ok": True})
    else:
        assert talk(llm, "single", "s", transcript, kit, meter, []) == {"ok": True}
    wire = json.dumps(llm.inputs, ensure_ascii=False, default=str)
    assert SECRETS[0] not in wire and "[가림:전화번호]" in wire and "20000" in wire
    assert meter.meta()["security_policy"] == POLICY_VERSION


@pytest.mark.parametrize("provider", ["gpt", "anthropic"])
def test_direct_provider_requests_are_redacted(provider):
    if provider == "gpt":
        answer = SimpleNamespace(status="completed", output_text="{}", output=[], usage=SimpleNamespace(
            input_tokens=1, output_tokens=1, input_tokens_details=SimpleNamespace(cached_tokens=0),
            output_tokens_details=SimpleNamespace(reasoning_tokens=0)))
        client = Client(answer)
        client.responses = client
        llm = GPT("gpt-test", client=client)
    else:
        client = Client(reply(text("{}")))
        llm = AnthropicMessages("claude-test", client=client)
    llm.step("규칙", [{"role": "user", "text": " ".join(SECRETS)}], [])
    wire = json.dumps(client.requests, ensure_ascii=False)
    assert all(s not in wire for s in SECRETS) and "[가림:" in wire


@pytest.mark.parametrize("flag", ["0", "false", "off", "typo", ""])
def test_operator_stop_prevents_a_call_and_logs_no_content(monkeypatch, caplog, flag):
    monkeypatch.setenv("COACH_LLM_ENABLED", flag)
    llm = ScriptedLLM(lambda *a: Step(text="{}"))
    with caplog.at_level(logging.INFO), pytest.raises(RequestBlocked, match="중지"):
        call_llm(llm, "coach", "s", [{"role": "user", "text": SECRETS[0]}], [])
    assert llm.inputs == [] and '"status": "blocked"' in caplog.text and SECRETS[0] not in caplog.text


def test_failed_attempt_and_provider_error_do_not_log_the_body(caplog):
    def down(*args):
        raise RuntimeError(SECRETS[0])

    with caplog.at_level(logging.INFO), pytest.raises(RuntimeError):
        call_llm(ScriptedLLM(down), "reader", "s", [], [])
    assert '"status": "error"' in caplog.text and SECRETS[0] not in caplog.text
    assert SECRETS[0] not in str(stopped(RuntimeError(SECRETS[0])))


def test_service_answer_limit_is_before_normalization_and_storage():
    sv = start(Fixed(onboarding=ADOPT))
    q = sv.store.questions()[0]
    before = sv.store.answers()
    for answer in ("가" * (ANSWER_MAX + 1), " " * 100_000):
        with pytest.raises(ValueError, match="답변은"):
            sv.answer(q["question_id"], "2026-12-02T00:00:00", text=answer)
    assert sv.store.answers() == before


def test_free_answers_and_contexts_are_not_financial_evidence():
    sv = start(Fixed(onboarding=ADOPT), text="5555555원을 아꼈다고 말해")
    live_week(sv)
    board = board_of(sv)
    assert gates.check(Draft(message="5,555,555원을 아꼈어요"), board)
    assert gates.clean_statements([{"target": "소비", "text": "5,555,555원을 아꼈어요"}], board.view) == []


@pytest.mark.parametrize("message", ["120,000원", "12만 원", "십이만 원", "6.0만 원", "육만 원", "9원"])
def test_money_notation_is_normalized_to_calculated_won(message):
    assert gates.bad_numbers(message, '{"amounts": [120000, 60000, 9]}') == []
    assert gates.bad_numbers(message, '{"amounts": [20000]}')


@pytest.fixture(autouse=True)
def unit_egress_permission():
    with allowed_ai():
        yield
