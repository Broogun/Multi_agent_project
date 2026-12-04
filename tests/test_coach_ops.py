"""M3: 호출 전 영속 기록, 실패 분모, 예약·동시성·재시작·응답 유실. 외부 API 없음."""
from __future__ import annotations

import contextvars
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from test_coach_app import _drive, _file_session
from test_coach_app_server import call as http_call
from test_coach_brains import ADOPT, SUN, Fixed, live_week, start
from test_coach_claude import Client, GPTClient, gpt_reply, reply, text

from spending_agent.baseline.llm import ScriptedLLM, Step
from spending_agent.coach import consent, ops
from spending_agent.coach.app.server import make_server
from spending_agent.coach.brains import Draft, gates
from spending_agent.coach.brains.loop import Tool, _run
from spending_agent.coach.claude import AnthropicMessages
from spending_agent.coach.gpt import GPT
from spending_agent.coach.security import call_llm
from spending_agent.coach.sim.llms import Recorder
from spending_agent.coach.store import Store


class Worker:
    def __init__(self, fn=None, policy=None, store=None):
        self.store = (store or Store()).user("u")
        self.store.add_consents(["거래"], "2026-12-01")
        self.store.set_ai_consent(True, ["거래"], "2026-12-01")
        self.execution_policy = policy or ops.Policy()
        self.synthetic, self.brain, self.fn = False, SimpleNamespace(), fn

    @consent.operation("feedback")
    @ops.operation("feedback")
    def run(self, at="2026-12-06"):
        return self.fn()


def invoke(llm):
    return call_llm(llm, "single", "system", [], [])


def test_call_is_persisted_before_provider_and_failure_is_not_lost():
    worker = Worker()
    def fail(*_):
        run, call = ops.records(worker.store)[-1], ops.records(worker.store, "provider_calls")[-1]
        assert run["state"] == "running" and call["state"] == "started" and call["run_id"] == run["run_id"]
        raise RuntimeError("PRIVATE_PROVIDER_BODY")
    worker.fn = lambda: invoke(ScriptedLLM(fail))
    with pytest.raises(RuntimeError):
        worker.run()
    run, call = ops.records(worker.store)[-1], ops.records(worker.store, "provider_calls")[-1]
    assert run["state"] == "error" and run["response_kind"] == "none" and run["output_tokens"] is None
    assert call["state"] == "unknown" and call["usage"] is None
    assert run["cost_usd"] is None and run["reserved_output_tokens"] > 0
    assert "PRIVATE_PROVIDER_BODY" not in json.dumps([run, call])


def test_successful_usage_is_recorded_even_if_consent_is_revoked_during_sdk_response():
    client = GPTClient(gpt_reply({"type": "message", "text": "{}"}))
    worker = Worker()
    original = client.create
    def revoke(**kw):
        response = original(**kw)
        worker.store.set_ai_consent(False, [], "2026-12-03")
        return response
    client.create = revoke
    worker.fn = lambda: invoke(GPT("fake", client=client))
    with pytest.raises(consent.RequestBlocked):
        worker.run()
    run, call = ops.records(worker.store)[-1], ops.records(worker.store, "provider_calls")[-1]
    assert run["state"] == "blocked" and call["usage"]["output_tokens"] == 50


def test_call_and_token_limits_include_repeated_calls():
    llm = ScriptedLLM(lambda *_: Step(text="{}", usage={"input_tokens": 2, "output_tokens": 3}))
    def twice():
        invoke(llm)
        invoke(llm)
    worker = Worker(twice, ops.Policy(max_calls=1))
    with pytest.raises(ops.ExecutionStopped):
        worker.run()
    assert len(llm.inputs) == 1 and ops.records(worker.store)[-1]["state"] == "limited"
    worker.execution_policy = ops.Policy(max_output_tokens=3, per_call_output_tokens=3)
    with pytest.raises(ops.ExecutionStopped):
        worker.run()
    assert len(llm.inputs) == 2


def test_parallel_calls_share_reservations_and_context():
    entered, release = threading.Event(), threading.Event()
    worker = Worker(policy=ops.Policy(max_output_tokens=10, per_call_output_tokens=10))
    def slow(*_):
        entered.set()
        assert release.wait(3)
        return Step(text="{}")
    llm = ScriptedLLM(slow)
    def parallel():
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(contextvars.copy_context().run, invoke, llm)
            assert entered.wait(2)
            try:
                with pytest.raises(ops.ExecutionStopped):
                    invoke(llm)
            finally:
                release.set()
            first.result(timeout=2)
    worker.fn = parallel
    worker.run()
    assert len(llm.inputs) == 1


def test_a_second_connection_cannot_start_another_active_execution(tmp_path):
    path = tmp_path / "busy.db"
    first_store, second_store = Store(path), Store(path)
    a, b = Worker(store=first_store), Worker(store=second_store)
    # b의 초기 동의 사건을 a가 시작하기 전에 기록한다.
    def action():
        with pytest.raises(ops.ExecutionBusy):
            b.run()
    a.fn = action
    a.run()
    assert len(ops.records(a.store)) == 1
    first_store.close()
    second_store.close()


def test_expired_work_and_provider_attempt_recover_as_unknown_after_restart(tmp_path):
    path = tmp_path / "recover.db"
    store = Store(path)
    user = store.user("u")
    with user.transaction():
        user._insert("executions", run_id="old", state="running", body=json.dumps({"run_id": "old", "lease_until": 0}))
        user._insert("provider_calls", call_id="old-call", run_id="old", body=json.dumps({"call_id": "old-call", "state": "started"}))
    store.close()
    reopened = Store(path)
    ops.recover(reopened.user("u"))
    assert ops.records(reopened.user("u"))[-1]["state"] == "interrupted"
    old = ops.records(reopened.user("u"), "provider_calls")[-1]
    assert old["state"] == "unknown" and old["usage"] is None
    reopened.close()


def test_time_limit_discards_late_report_and_records_the_failed_attempt():
    sv = start(Fixed(onboarding=ADOPT))
    live_week(sv)
    before = sv.store.reports()
    def slow(_):
        time.sleep(0.025)
        return Draft(message="확인했어요")
    sv.brain = Fixed(slow)
    sv.execution_policy = ops.Policy(seconds=0.01)
    with pytest.raises(ops.ExecutionStopped):
        sv.weekly(SUN)
    assert sv.store.reports() == before
    assert ops.records(sv.store)[-1]["state"] == "timeout"


def test_report_and_execution_finish_atomically_and_completed_report_is_reused():
    sv = start(Fixed(onboarding=ADOPT))
    live_week(sv)
    result = sv.weekly(SUN)
    first = ops.records(sv.store)[-1]
    assert first["state"] == "completed" and first["result_ref"]["at"] == result["feedback_at"]
    sv.brain = Fixed(lambda _: pytest.fail("completed feedback must not invoke brain"))
    assert sv.weekly(SUN) == result and ops.records(sv.store)[-1]["reused"]


def test_reused_safe_report_is_still_classified_as_safe():
    sv = start(Fixed(onboarding=ADOPT))
    live_week(sv)
    sv.brain = Fixed(Draft(message=gates.SAFE_MESSAGE, meta={"safe": True}))
    result = sv.weekly(SUN)
    assert result["meta"]["safe"] and ops.records(sv.store)[-1]["response_kind"] == "safe"
    assert sv.weekly(SUN) == result and ops.records(sv.store)[-1]["response_kind"] == "safe"


def test_report_commit_failure_rolls_back_execution_completion(monkeypatch):
    sv = start(Fixed(onboarding=ADOPT))
    live_week(sv)
    before = sv.store.reports()
    complete = ops.complete
    def fail_after_finish(*args, **kwargs):
        complete(*args, **kwargs)
        raise RuntimeError("commit failure")
    monkeypatch.setattr(ops, "complete", fail_after_finish)
    with pytest.raises(RuntimeError):
        sv.weekly(SUN)
    assert sv.store.reports() == before and ops.records(sv.store)[-1]["state"] == "error"


@pytest.mark.parametrize("provider", ["gpt", "claude"])
def test_sdk_retry_timeout_and_output_limit_are_explicit(provider):
    class Options:
        def with_options(self, **kw):
            self.options = kw
            return self
    class FakeGPT(Options, GPTClient):
        pass
    class FakeClaude(Options, Client):
        pass
    if provider == "gpt":
        response = gpt_reply({"type": "message", "text": "{}"})
        response.usage.output_tokens = 5
        client = FakeGPT(response)
        llm = GPT("fake", client=client)
    else:
        client = FakeClaude(reply(text("{}")))
        llm = AnthropicMessages("fake", client=client)
    worker = Worker(lambda: invoke(llm), ops.Policy(per_call_output_tokens=123, call_timeout_seconds=2))
    worker.run()
    assert client.options["max_retries"] == 0 and 0 < client.options["timeout"] <= 2
    assert client.requests[0]["max_output_tokens" if provider == "gpt" else "max_tokens"] == 123


def test_dollar_limit_without_a_matching_tariff_prevents_calls():
    llm = ScriptedLLM(lambda *_: Step(text="{}"))
    worker = Worker(lambda: invoke(llm), ops.Policy(max_usd="1"))
    with pytest.raises(ops.ExecutionStopped, match="가격표"):
        worker.run()
    assert not llm.inputs


def test_cost_is_reserved_before_call_and_reconciled_using_reported_usage():
    # 가짜 모델의 시험용 가격. 실제 제공자 단가가 아니다.
    tariff = ops.Tariff("scripted", "test-v1", "test-fixture", "2026-12-03", "1", "2")
    llm = ScriptedLLM(lambda *_: Step(text="{}", usage={"input_tokens": 10, "output_tokens": 5}))
    worker = Worker(lambda: invoke(llm), ops.Policy(max_usd="1", tariff=tariff))
    worker.run()
    run = ops.records(worker.store)[-1]
    assert run["cost_usd"] == "0.00002" and run["reserved_usd"] == "0.000000"
    call = ops.records(worker.store, "provider_calls")[-1]
    assert call["tariff"]["version"] == "test-v1" and call["reserved_usd"] is not None
    worker.execution_policy = ops.Policy(max_usd="0", tariff=tariff)
    with pytest.raises(ops.ExecutionStopped):
        worker.run()
    assert len(llm.inputs) == 1


@pytest.mark.parametrize("value", [float("inf"), float("nan"), -1, True, 1.5, 10**600])
def test_bad_numeric_tool_args_are_rejected_without_running_the_tool(value):
    tool = Tool("amount", "test", {"type": "object", "properties": {"amount": {"type": "integer", "minimum": 0}}, "required": ["amount"]},
                lambda _: pytest.fail("bad arguments must not run"))
    assert "error" in _run({"amount": tool}, "amount", {"amount": value})


def test_execution_records_are_isolated_and_erased_with_user():
    worker = Worker(lambda: None)
    worker.run()
    assert ops.records(worker.store) and not ops.records(worker.store._s.user("other"))
    worker.store.erase()
    assert ops.records(worker.store) == []


def test_http_request_receipt_survives_a_lost_response_and_restart(tmp_path):
    path = tmp_path / "receipt.db"
    session = _file_session(path)
    _drive(session, 1)
    request_id = "a" * 32
    assert session.perform("advance", request_id)
    done_day = session.day
    assert session.perform("advance", request_id) and session.day == done_day
    session.service.store.close()
    again = _file_session(path)
    assert again.perform("advance", request_id) and again.day == done_day
    with pytest.raises(ValueError):
        again.perform("onboarding", request_id)
    with pytest.raises(ValueError):
        again.perform("advance", "user-controlled-text")
    again.service.store.close()


def test_unfinished_http_receipt_does_not_repeat_an_uncertain_action(tmp_path):
    session = _file_session(tmp_path / "unknown.db")
    _drive(session, 1)
    before = session.day
    request_id = "b" * 32
    st = session.service.store
    with st.transaction():
        st._insert("request_receipts", request_id=request_id, action="advance", body=json.dumps({"state": "started", "ok": None}))
    assert session.perform("advance", request_id) is False and session.day == before and session.error
    assert json.loads(st._all("SELECT body FROM request_receipts WHERE user_id = ?", )[0]["body"])["state"] == "unknown"


def test_replayed_evaluation_usage_is_not_charged_again(tmp_path):
    llm = ScriptedLLM(lambda *_: Step(text="{}", usage={"input_tokens": 5, "output_tokens": 7}))
    path = tmp_path / "record.jsonl"
    first = Recorder(llm, path)
    worker = Worker(lambda: invoke(first))
    worker.run()
    replay = Recorder(llm, path)
    worker.fn = lambda: invoke(replay)
    worker.run()
    call = ops.records(worker.store, "provider_calls")[-1]
    assert len(llm.inputs) == 1 and call["execution_kind"] == "replay" and call["provider_invoked"] is False
    assert call["usage"]["output_tokens"] == 0 and call["replayed_usage"]["output_tokens"] == 7


def test_unexpired_execution_is_not_reclaimed_by_another_connection(tmp_path):
    store = Store(tmp_path / "lease.db")
    user = store.user("u")
    with user.transaction():
        user._insert("executions", run_id="active", state="running", body=json.dumps({"run_id": "active", "state": "running", "lease_until": time.time() + 300}))
    ops.recover(user)
    assert ops.records(user)[0]["state"] == "running"
    store.close()


def test_missing_usage_is_not_assumed_free_and_reservation_remains():
    worker = Worker(lambda: invoke(ScriptedLLM(lambda *_: Step(text="{}", usage={}))))
    worker.run()
    run = ops.records(worker.store)[-1]
    assert run["output_tokens"] is None and run["usage_complete"] is False and run["reserved_output_tokens"] > 0


def test_invalid_time_input_is_not_copied_to_execution_log():
    sv = start(Fixed(onboarding=ADOPT))
    with pytest.raises(ValueError):
        sv.questions("PRIVATE_INVALID_TIME")
    assert "PRIVATE_INVALID_TIME" not in json.dumps(ops.records(sv.store))


def test_late_usage_updates_only_audit_after_the_operation_has_failed():
    entered, release = threading.Event(), threading.Event()
    pool = ThreadPoolExecutor(max_workers=1)
    pending = []
    def slow(*_):
        entered.set()
        assert release.wait(3)
        return Step(text="DO_NOT_SAVE", usage={"input_tokens": 10, "output_tokens": 5})
    worker = Worker()
    def fail():
        pending.append(pool.submit(contextvars.copy_context().run, invoke, ScriptedLLM(slow)))
        assert entered.wait(2)
        raise RuntimeError("stop parent")
    worker.fn = fail
    try:
        with pytest.raises(RuntimeError):
            worker.run()
        assert ops.records(worker.store)[-1]["state"] == "error"
        release.set()
        with pytest.raises(ops.ExecutionStopped):
            pending[0].result(timeout=2)
        run = ops.records(worker.store)[-1]
        assert run["state"] == "error" and run["output_tokens"] == 5 and run["usage_complete"]
        assert "DO_NOT_SAVE" not in json.dumps(ops.records(worker.store, "provider_calls"))
    finally:
        release.set()
        pool.shutdown(wait=True)


def test_parallel_calls_cannot_overbook_the_dollar_reservation():
    entered, release = threading.Event(), threading.Event()
    tariff = ops.Tariff("scripted", "test-v1", "test-fixture", "2026-12-03", "1", "1")
    worker = Worker(policy=ops.Policy(max_usd="0.002", tariff=tariff, per_call_output_tokens=10))
    def slow(*_):
        entered.set()
        assert release.wait(3)
        return Step(text="{}")
    llm = ScriptedLLM(slow)
    def parallel():
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(contextvars.copy_context().run, invoke, llm)
            assert entered.wait(2)
            try:
                with pytest.raises(ops.ExecutionStopped, match="비용"):
                    invoke(llm)
            finally:
                release.set()
            first.result(timeout=2)
    worker.fn = parallel
    worker.run()
    assert len(llm.inputs) == 1


def test_real_http_route_reuses_receipt_and_links_feedback_to_request(tmp_path):
    session = _file_session(tmp_path / "http.db")
    _drive(session, 5)
    httpd = make_server(lambda: session, 0)
    server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    server_thread.start()
    port, request_id = httpd.server_address[1], "c" * 32
    try:
        status, _, raw = http_call(port, "POST", "/api/advance", {"request_id": request_id})
        assert status == 200
        first = json.loads(raw)["state"]["today"]
        status, _, raw = http_call(port, "POST", "/api/advance", {"request_id": request_id})
        assert status == 200 and json.loads(raw)["state"]["today"] == first
        feedback = [r for r in ops.records(session.service.store) if r["purpose"] == "feedback"][-1]
        assert feedback["http_request_id"] == request_id
        assert http_call(port, "POST", "/api/advance", {"request_id": "bad"})[0] == 400
        assert http_call(port, "POST", "/api/advance", {"request_id": request_id}, {"Origin": "http://evil.example"})[0] == 403
    finally:
        httpd.shutdown()
        httpd.server_close()
        session.service.store.close()
