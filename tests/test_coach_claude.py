"""Claude 연결부: 대화 바꾸기, 도구 닫기, 생각 블록 되돌려 보내기, 사용량. 가짜 클라이언트로만 본다 (API 를 부르지 않음)."""
from __future__ import annotations

import copy
import datetime as dt
import itertools
import json
from types import SimpleNamespace

import pytest
from consent_helpers import allowed_ai

from spending_agent.baseline.llm import OpenAIResponses, ToolCall
from spending_agent.coach.brains.loop import MAX_STEPS, NO_MORE, ONLY_JSON, Meter, Move, Tool, talk, turn
from spending_agent.coach.claude import AnthropicMessages
from spending_agent.coach.gpt import GPT
from spending_agent.coach.provider import Guard, ProviderStop
from spending_agent.coach.sim import compare, llms, stub

TOOL = {"name": "use_detail", "description": "주별", "parameters": {"type": "object", "properties": {}}}


class Block(SimpleNamespace):
    def to_dict(self):
        return dict(vars(self))


def thinking(sig="s1"):
    return Block(type="thinking", thinking="", signature=sig)


def text(x):
    return Block(type="text", text=x)


def use(n, name="use_detail", **args):
    return Block(type="tool_use", id=f"tu{n}", name=name, input=args)


def reply(*blocks, stop="end_turn", **usage):
    u = {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": None, "cache_creation_input_tokens": None, **usage}
    return SimpleNamespace(content=list(blocks), stop_reason=stop, usage=SimpleNamespace(**u))


class Client:
    """정해 둔 답을 차례로 내고 요청을 남긴다."""

    def __init__(self, *replies):
        self.replies, self.requests = list(replies), []
        self.messages = self

    def create(self, **kw):
        self.requests.append(copy.deepcopy(kw))
        return self.replies.pop(0)


def llm(*replies, **kw):
    return AnthropicMessages("claude-x", client=Client(*replies), **kw)


# ---------------------------------------------------------------- 대화 바꾸기
def test_conversation_becomes_messages():
    native = [{"type": "thinking", "thinking": "", "signature": "s"}, {"type": "tool_use", "id": "a", "name": "t", "input": {}}]
    got = AnthropicMessages.to_messages([
        {"role": "user", "text": "일"}, {"role": "assistant", "text": "", "calls": [ToolCall("a", "t", {})], "native": native},
        {"role": "tool", "call_id": "a", "name": "t", "output": "1"}, {"role": "tool", "call_id": "b", "name": "t", "output": "2"},
        {"role": "user", "text": NO_MORE, "closed": [TOOL]}])
    assert [m["role"] for m in got] == ["user", "assistant", "user"]
    assert got[1]["content"] == native                                     # 생각 블록까지 받은 그대로
    assert [b["type"] for b in got[2]["content"]] == ["tool_result", "tool_result", "text"]       # 결과를 한 메시지에 모으고 글은 뒤에
    assert got[2]["content"][0] == {"type": "tool_result", "tool_use_id": "a", "content": "1"} and "closed" not in json.dumps(got)


def test_conversation_without_native_blocks():
    got = AnthropicMessages.to_messages([{"role": "user", "text": "일"}, {"role": "assistant", "text": "말", "calls": [ToolCall("a", "t", {"x": 1})]}])
    assert got[1]["content"] == [{"type": "text", "text": "말"}, {"type": "tool_use", "id": "a", "name": "t", "input": {"x": 1}}]


def test_empty_answer_is_not_sent_back():
    got = AnthropicMessages.to_messages([{"role": "user", "text": "일"}, {"role": "assistant", "text": "", "calls": [], "native": []},
                                         {"role": "user", "text": ONLY_JSON}])
    assert got == [{"role": "user", "content": [{"type": "text", "text": "일"}, {"type": "text", "text": ONLY_JSON}]}]


def test_turning_the_conversation_does_not_change_it():
    native = [{"type": "text", "text": "a"}]
    t = [{"role": "user", "text": "일"}, {"role": "assistant", "text": "a", "calls": [], "native": native}, {"role": "assistant", "text": "b", "calls": [], "native": [{"type": "text", "text": "b"}]}]
    before = copy.deepcopy(t)
    AnthropicMessages.to_messages(t)
    AnthropicMessages.to_messages(t)
    assert t == before


# ---------------------------------------------------------------- 요청
def test_request_without_tools():
    r = llm().request("규칙", [{"role": "user", "text": "일"}], [])
    assert r == {"model": "claude-x", "max_tokens": 16_000, "output_config": {"effort": "medium"}, "system": "규칙",
                 "messages": [{"role": "user", "content": [{"type": "text", "text": "일"}]}]}       # 온도 같은 것은 보내지 않는다


def test_request_with_tools_is_cached():
    r = llm().request("규칙", [{"role": "user", "text": "일"}], [TOOL])
    assert r["tools"] == [{"name": "use_detail", "description": "주별", "input_schema": TOOL["parameters"]}] and "tool_choice" not in r
    assert r["cache_control"] == {"type": "ephemeral"} == r["system"][0]["cache_control"] and r["system"][0]["text"] == "규칙"


def test_closed_tools_stay_listed():
    open_ = llm().request("규칙", [{"role": "user", "text": "일"}], [TOOL])
    shut = llm().request("규칙", [{"role": "user", "text": "일"}, {"role": "user", "text": NO_MORE, "closed": [TOOL]}], [])
    assert shut["tools"] == open_["tools"] and shut["system"] == open_["system"] and shut["tool_choice"] == {"type": "none"}
    again = llm().request("규칙", [{"role": "user", "text": "일"}, {"role": "user", "text": NO_MORE, "closed": [TOOL]}, {"role": "user", "text": "되돌림"}], [TOOL])
    assert again["tools"] == open_["tools"] and "tool_choice" not in again                 # 되돌린 뒤에는 다시 쓴다


def test_effort_is_part_of_the_name():
    a = llm(effort="low")
    assert a.model == "claude-x@low" and a.request("s", [], [])["output_config"] == {"effort": "low"} and a.request("s", [], [])["model"] == "claude-x"
    with pytest.raises(ValueError, match="effort"):
        llm(effort="아주 세게")


# ---------------------------------------------------------------- 답
def test_answer_text_and_calls():
    s = llm(reply(thinking(), text("생각은 빼고 "), text("글"), use(1, week=4), use(2))).step("s", [{"role": "user", "text": "일"}], [TOOL])
    assert s.text == "생각은 빼고 글" and s.calls == [ToolCall("tu1", "use_detail", {"week": 4}), ToolCall("tu2", "use_detail", {})]
    assert [b["type"] for b in s.native] == ["thinking", "text", "text", "tool_use", "tool_use"] and s.native[0]["signature"] == "s1"
    json.dumps(s.native)


def test_usage_counts_cached_tokens():
    s = llm(reply(text("{}"), input_tokens=100, output_tokens=7, cache_read_input_tokens=900, cache_creation_input_tokens=50)).step("s", [], [])
    assert s.usage == {"input_tokens": 1050, "output_tokens": 7, "cache_read": 900, "cache_write": 50}
    assert llm(reply(text("{}"))).step("s", [], []).usage == {"input_tokens": 10, "output_tokens": 5, "cache_read": 0, "cache_write": 0}


@pytest.mark.parametrize("stop", ["refusal", "max_tokens"])
def test_cut_or_refused_answer_is_thrown_away_and_counted(stop):
    client = Client(reply(thinking(), text('{"a": 1'), use(1), stop=stop), reply(text('{"a": 2}')))
    meter, t = Meter(), [{"role": "user", "text": "일"}]
    got = talk(AnthropicMessages("claude-x", client=client), "judge", "규칙", t, [Tool("use_detail", "d", {"type": "object"}, lambda a: {})], meter, [])
    assert got == {"a": 2} and meter.stops == {stop: 1} and meter.output_tokens == 10       # 버린 답의 값도 센다
    assert len(client.requests) == 2 and [m["role"] for m in client.requests[1]["messages"]] == ["user"]      # 짝 없는 도구 호출을 되돌려 보내지 않는다


def _prefix(a: dict, b: dict) -> bool:
    """a 의 메시지가 b 의 앞부분인가 (블록 단위)."""
    flat = lambda r: [(m["role"], json.dumps(x, sort_keys=True, ensure_ascii=False)) for m in r["messages"] for x in m["content"]]
    x, y = flat(a), flat(b)
    return y[:len(x)] == x


def test_history_is_append_only_until_the_last_turn():
    """도구를 한도까지 쓰고 닫고 되돌려도 system·도구 목록·앞 메시지가 그대로다 (바뀌면 생각 블록이 무효가 된다)."""
    client = Client(*[reply(thinking(f"s{n}"), use(n, use="배달"), use(100 + n), stop="tool_use") for n in range(MAX_STEPS)],
                    reply(thinking("last"), text("JSON 아님")), reply(thinking("z"), text('{"ok": 1}')))
    tool = Tool("use_detail", "주별", {"type": "object"}, lambda a: {"v": 1})
    c, t, meter = AnthropicMessages("claude-x", client=client), [{"role": "user", "text": "일"}], Meter()
    assert talk(c, "single", "규칙", t, [tool], meter, []) == {}              # 닫힌 뒤에도 JSON 이 아니면 끝
    t.append({"role": "user", "text": "[되돌림]"})
    assert talk(c, "single", "규칙", t, [tool], meter, []) == {"ok": 1}
    rs = client.requests
    assert len(rs) == MAX_STEPS + 2
    assert all(r["tools"] == rs[0]["tools"] and r["system"] == rs[0]["system"] for r in rs)
    assert all(_prefix(a, b) for a, b in itertools.pairwise(rs))
    assert [r.get("tool_choice") for r in rs] == [None] * MAX_STEPS + [{"type": "none"}, None]
    for r in rs:                                                              # 도구 호출마다 바로 다음 메시지에 결과가 있다
        for m, n in itertools.pairwise(r["messages"]):
            ids = {b["id"] for b in m["content"] if b["type"] == "tool_use"}
            assert ids <= {b.get("tool_use_id") for b in n["content"]}
    assert rs[-1]["messages"][-2]["content"][0]["signature"] == "last"


def test_openai_connector_ignores_the_closed_mark():
    t = [{"role": "user", "text": NO_MORE, "closed": [TOOL]}]
    assert OpenAIResponses.to_input(t) == [{"role": "user", "content": NO_MORE}]


# ---------------------------------------------------------------- 기록·예산·실행
def test_recorded_answers_go_back_the_same(tmp_path):
    made = lambda: AnthropicMessages("claude-x", client=Client(reply(thinking(), use(1, a=1), stop="tool_use"), reply(text("{}"))))
    t = [{"role": "user", "text": "일"}]
    first = llms.Recorder(made(), tmp_path / "x").step("s", t, [TOOL])
    back = llms.Recorder(made(), tmp_path / "x").step("s", t, [TOOL])
    assert (back.native, back.calls, back.usage, back.text) == (first.native, first.calls, first.usage, first.text)
    with pytest.raises(llms.RecordMismatch):                                  # 세기가 다르면 다른 모델이다
        llms.Recorder(AnthropicMessages("claude-x", client=Client(), effort="low"), tmp_path / "x").step("s", t, [TOOL])


def test_cache_changes_the_price():
    s = llms.Spend(max_usd=1, price_in=4, price_out=20)
    s.add({"input_tokens": 1_000_000, "output_tokens": 0, "cache_read": 500_000, "cache_write": 100_000})
    assert s.usd == pytest.approx((400_000 + 100_000 * 1.25 + 500_000 * 0.1) * 4 / 1e6)
    s.add({"input_tokens": 0, "output_tokens": 10_000})
    assert s.usd == pytest.approx((400_000 + 125_000 + 50_000) * 4 / 1e6 + 0.2) and s.calls == 2


def test_real_makes_the_chosen_provider(monkeypatch):
    made = []
    monkeypatch.setattr(llms, "AnthropicMessages", lambda m, effort: made.append(("anthropic", m, effort)))
    monkeypatch.setattr(llms, "GPT", lambda m, e: made.append(("openai", m, e)) or SimpleNamespace(model=m))
    monkeypatch.setattr(llms, "_openai_errors", lambda: (Boom,))
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    llms.real("anthropic", "claude-x", "low")
    gpt = llms.real("openai", "gpt-x", "low")
    monkeypatch.setenv("OPENAI_API_KEY", " ")
    with pytest.raises(ProviderStop, match="OPENAI_API_KEY 가 비어"):
        llms.real("openai", "gpt-x")
    argv = ["--llm", "openai", "--model", "m", "--price", "1", "2", "--max-usd", "1", "--out", str(compare.ROOT / "eval/runs/x")]
    assert compare.main(argv) == 1 and not (compare.ROOT / "eval/runs/x").exists()
    assert isinstance(gpt, Guard) and gpt.model == "gpt-x" and gpt.errors == (Boom,)
    assert made == [("anthropic", "claude-x", "low"), ("openai", "gpt-x", "low")]
    with pytest.raises(ValueError, match="연결부가 없는"):
        llms.real("other", "m")


def test_cli_needs_approval_flags_for_claude_too(monkeypatch, capsys):
    monkeypatch.setattr(llms, "real", lambda *a: pytest.fail("실제 LLM 을 만들었다"))
    with pytest.raises(SystemExit):
        compare.main(["--llm", "anthropic", "--model", "claude-x"])
    assert "--max-usd" in capsys.readouterr().err


class Puppet(Client):
    """Claude 처럼 답하는 가짜: 가짜 LLM 의 답을 생각 블록과 함께 낸다. 도구가 열려 있으면 처음에 한 번 쓴다."""

    def __init__(self):
        super().__init__()
        self.n = 0

    def create(self, **kw):
        self.requests.append(copy.deepcopy(kw))
        self.n += 1
        asked = any(b["type"] == "tool_result" for m in kw["messages"] for b in m["content"])
        system = kw["system"] if isinstance(kw["system"], str) else kw["system"][0]["text"]
        if kw.get("tools") and not asked and not kw.get("tool_choice"):
            return reply(thinking(f"s{self.n}"), use(self.n, "goal_plan", amount=1_000_000, deadline="2027-06-30"), stop="tool_use", cache_creation_input_tokens=90)
        t = [{"role": "user", "text": b["text"]} for m in kw["messages"] for b in m["content"] if m["role"] == "user" and b["type"] == "text"]
        got = stub.policy(system, t, kw.get("tools") or [])           # 멀티는 차례를 도구로 끝낸다
        said = [use(self.n, got.calls[0].name, **got.calls[0].args)] if got.calls else [text(got.text)]
        return reply(thinking(f"s{self.n}"), *said, stop="tool_use" if got.calls else "end_turn", cache_read_input_tokens=90)


@pytest.mark.parametrize("cond", list(compare.CONDITIONS))
def test_every_condition_runs_on_the_claude_shape(cond):
    client = Puppet()
    run = compare.one(cond, "N1", AnthropicMessages("claude-x", client=client), until=dt.date(2026, 12, 13))
    s = compare.score(run)
    assert s["gate"]["safe"] == 0 and s["cost"]["tool_calls"] > 0 and s["cost"]["cached_tokens"] > 0 and s["cost"]["stopped"] == 0
    assert s["cost"]["calls"] == client.n and run.reports[-1]["meta"]["llm"] == "claude-x@medium"
    for r in client.requests:
        roles = [m["role"] for m in r["messages"]]
        assert roles[0] == "user" and all(a != b for a, b in itertools.pairwise(roles)) and all(m["content"] for m in r["messages"])
        assert "temperature" not in r and r["output_config"] == {"effort": "medium"}


# ---------------------------------------------------------------- 오류와 실제 SDK (가짜 서버)
class Boom(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.message = message
        if code:
            self.status_code = code


@pytest.mark.parametrize("code,message,why", [
    (400, "Your credit balance is too low to access the Anthropic API.", "잔액"), (400, "messages: bad", "요청을 거절"), (401, "invalid x-api-key", "키가"),
    (404, "model: nope", "모델 이름"), (429, "rate", "한도"), (None, "no route", "연결 실패")])
def test_provider_errors_stop_with_a_reason(code, message, why):
    class Down:
        def create(self, **kw):
            raise Boom(code, message)
    broken = AnthropicMessages("claude-x", client=SimpleNamespace(messages=Down()), errors=(Boom,))
    with pytest.raises(ProviderStop, match=why):
        broken.step("s", [{"role": "user", "text": "일"}], [])


def test_gpt_errors_stop_too():
    class Down:
        model = "gpt-x"

        def __init__(self, e):
            self.e = e

        def step(self, *a):
            raise self.e
    quota = Boom(429, "Error code: 429 - You exceeded your current quota")
    quota.code = "insufficient_quota"
    for e, why in ((quota, "잔액"), (Boom(429, "slow down"), "한도"), (Boom(401, "bad key"), "키가")):
        with pytest.raises(ProviderStop, match=why):
            Guard(Down(e), (Boom,)).step("s", [], [])
    with pytest.raises(KeyError):
        Guard(Down(KeyError("버그")), (Boom,)).step("s", [], [])


def test_our_own_bugs_are_not_hidden():
    class Bug:
        def create(self, **kw):
            raise KeyError("버그")
    with pytest.raises(KeyError):
        AnthropicMessages("claude-x", client=SimpleNamespace(messages=Bug()), errors=(Boom,)).step("s", [], [])


def test_run_stops_at_a_provider_error_and_resumes(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(compare, "ROOT", tmp_path)
    made = []

    def real(provider, model, effort):
        class Dry(Puppet):
            def create(self, **kw):
                if not made and self.n >= 4:
                    raise Boom(400, "Your credit balance is too low")
                return super().create(**kw)
        return AnthropicMessages(model, client=Dry(), errors=(Boom,))
    monkeypatch.setattr(llms, "real", real)
    argv = ["--llm", "anthropic", "--model", "claude-x", "--price", "4", "20", "--max-usd", "9", "--out", str(tmp_path / "eval/runs/x"), "--conditions", "2",
            "--until", "2026-12-13"]
    assert compare.main(argv) == 1
    err = capsys.readouterr().err
    assert "잔액" in err and "이어 간다" in err
    log = tmp_path / "eval/runs/x/N1-c2-r1-2026-12-13/llm.jsonl"
    assert len(log.read_text(encoding="utf-8").splitlines()) == 4
    made.append(1)
    assert compare.main(argv) == 0 and (log.parent / "score.json").exists()


def sdk(handler):
    anthropic, httpx = pytest.importorskip("anthropic"), pytest.importorskip("httpx2")
    client = anthropic.Anthropic(api_key="test", max_retries=0, http_client=anthropic.DefaultHttpxClient(transport=httpx.MockTransport(handler)))
    return AnthropicMessages("claude-x", client=client, errors=(anthropic.APIError,)), httpx


def test_real_sdk_sends_and_reads_the_shape():
    """실제 SDK 에 가짜 서버를 물린다 (anthropic 이 있을 때만)."""
    got, n = [], [0]
    answers = [{"content": [{"type": "thinking", "thinking": "", "signature": "sig"}, {"type": "text", "text": "볼게요"},
                            {"type": "tool_use", "id": "toolu_1", "name": "use_detail", "input": {"use": "배달"}}], "stop_reason": "tool_use"},
               {"content": [{"type": "text", "text": '{"ok": true}'}], "stop_reason": "end_turn"}]

    def handler(request):
        got.append(json.loads(request.content))
        a = answers[n[0]]
        n[0] += 1
        return httpx.Response(200, json={"id": f"msg_{n[0]}", "type": "message", "role": "assistant", "model": "claude-x", "stop_sequence": None,
                                         "usage": {"input_tokens": 3, "output_tokens": 4, "cache_read_input_tokens": 5, "cache_creation_input_tokens": 6}, **a})
    c, httpx = sdk(handler)
    meter, t = Meter(), [{"role": "user", "text": "일"}]
    assert talk(c, "judge", "규칙", t, [Tool("use_detail", "d", {"type": "object"}, lambda a: {"seen": a})], meter, []) == {"ok": True}
    back = got[1]["messages"]
    assert back[1]["content"] == answers[0]["content"]                        # 생각 블록과 서명까지 받은 그대로 돌려보낸다
    assert back[2]["content"][0]["tool_use_id"] == "toolu_1" and json.loads(back[2]["content"][0]["content"]) == {"seen": {"use": "배달"}}
    assert got[0]["tools"][0]["input_schema"] == {"type": "object"} and got[0]["output_config"] == {"effort": "medium"}
    assert (meter.input_tokens, meter.output_tokens, meter.cached_tokens) == (28, 8, 10)


def test_real_sdk_errors_become_stops():
    c, httpx = sdk(lambda request: httpx.Response(400, json={"type": "error", "error": {
        "type": "invalid_request_error", "message": "Your credit balance is too low to access the Anthropic API."}}))
    with pytest.raises(ProviderStop, match="잔액"):
        c.step("s", [{"role": "user", "text": "일"}], [])


# ---------------------------------------------------------------- GPT (생각의 세기)
def gpt_reply(*items, status="completed", cached=0, reasoning=0):
    out = [SimpleNamespace(**i) for i in items]
    usage = SimpleNamespace(input_tokens=100, output_tokens=50, input_tokens_details=SimpleNamespace(cached_tokens=cached),
                            output_tokens_details=SimpleNamespace(reasoning_tokens=reasoning))
    return SimpleNamespace(output=out, status=status, usage=usage, output_text="".join(getattr(i, "text", "") for i in out if i.type == "message"))


class GPTClient:
    def __init__(self, *replies):
        self.replies, self.requests, self.responses = list(replies), [], self

    def create(self, **kw):
        self.requests.append(copy.deepcopy(kw))
        return self.replies.pop(0)


def test_gpt_sends_effort_and_counts_thinking():
    c = GPTClient(gpt_reply({"type": "reasoning", "id": "r"}, {"type": "function_call", "call_id": "c1", "name": "t", "arguments": '{"a": 1}'}, cached=30, reasoning=40),
                  gpt_reply({"type": "message", "text": "{}"}))
    g = GPT("gpt-x", "high", client=c)
    s = g.step("규칙", [{"role": "user", "text": "일"}], [TOOL])
    assert g.model == "gpt-x@high" and c.requests[0]["model"] == "gpt-x" and c.requests[0]["reasoning"] == {"effort": "high"}
    assert c.requests[0]["tools"][0]["type"] == "function" and c.requests[0]["instructions"] == "규칙"
    assert s.calls == [ToolCall("c1", "t", {"a": 1})] and s.usage == {"input_tokens": 100, "output_tokens": 50, "cache_read": 30, "reasoning": 40}
    assert [i.type for i in s.native] == ["reasoning", "function_call"]
    assert "tools" not in c.requests[0] or g.step("규칙", [{"role": "user", "text": "일"}], []).text == "{}" and "tools" not in c.requests[1]
    with pytest.raises(ValueError, match="effort"):
        GPT("gpt-x", "아주 세게", client=c)


def test_gpt_cut_answer_is_thrown_away_and_counted():
    c = GPTClient(gpt_reply({"type": "message", "text": '{"a": 1'}, status="incomplete"), gpt_reply({"type": "message", "text": '{"a": 2}'}, reasoning=7))
    meter, t = Meter(), [{"role": "user", "text": "일"}]
    assert talk(GPT("gpt-x", client=c), "judge", "규칙", t, [], meter, []) == {"a": 2}
    assert meter.stops == {"incomplete": 1} and meter.reasoning_tokens == 7 and meter.meta()["reasoning_tokens"] == 7
    assert all(i.get("content") for i in c.requests[1]["input"])              # 끊긴 답은 되돌려 보내지 않는다


def test_real_openai_sdk_reads_the_shape():
    """실제 SDK 에 가짜 서버를 물린다 (openai 가 있을 때만)."""
    openai, httpx = pytest.importorskip("openai"), pytest.importorskip("httpx")
    got = []

    def handler(request):
        got.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": "resp_1", "object": "response", "created_at": 1, "model": "gpt-x", "status": "completed", "parallel_tool_calls": True, "tool_choice": "auto",
            "tools": [], "error": None, "incomplete_details": None, "instructions": None, "metadata": {},
            "output": [{"type": "reasoning", "id": "rs_1", "summary": []},
                       {"type": "message", "id": "m_1", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": "{}", "annotations": []}]}],
            "usage": {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110, "input_tokens_details": {"cached_tokens": 60},
                      "output_tokens_details": {"reasoning_tokens": 8}}})
    client = openai.OpenAI(api_key="test", max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    s = GPT("gpt-x", "high", client=client).step("규칙", [{"role": "user", "text": "일"}], [])
    assert s.text == "{}" and s.usage == {"input_tokens": 100, "output_tokens": 10, "cache_read": 60, "reasoning": 8} and got[0]["reasoning"] == {"effort": "high"}



def test_handoff_tool_goes_out_without_strict_and_comes_back():
    """이동 도구는 빈 칸이 있는 인자라 형식 강제(strict)를 끄고 보낸다. 켜지면 안이 비어 온다."""
    openai, httpx = pytest.importorskip("openai"), pytest.importorskip("httpx")
    got = []

    def handler(request):
        got.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": "resp_1", "object": "response", "created_at": 1, "model": "gpt-x", "status": "completed", "parallel_tool_calls": True, "tool_choice": "auto",
            "tools": [], "error": None, "incomplete_details": None, "instructions": None, "metadata": {},
            "output": [{"type": "reasoning", "id": "rs_1", "summary": []},
                       {"type": "function_call", "id": "f_1", "call_id": "c_1", "name": "handoff_to_coach", "status": "completed",
                        "arguments": json.dumps({"reason": "판정했다", "confirm": ["I1"], "verdicts": [{"issue_id": "I1"}]}, ensure_ascii=False)}],
            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2, "input_tokens_details": {"cached_tokens": 0},
                      "output_tokens_details": {"reasoning_tokens": 0}}})
    client = openai.OpenAI(api_key="test", max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    go = Move("handoff_to_coach", "d", {"type": "object", "properties": {"reason": {"type": "string"}}, "required": ["reason"]}, lambda a: None)
    look = Tool("use_detail", "d", {"type": "object"}, lambda a: {})
    assert turn(GPT("gpt-x", "high", client=client), "judge", "규칙", [{"role": "user", "text": "일"}], [look], [go], Meter(), []) == (
        "handoff_to_coach", {"reason": "판정했다", "confirm": ["I1"], "verdicts": [{"issue_id": "I1"}]})
    assert [(t["type"], t["name"], t.get("strict")) for t in got[0]["tools"]] == [("function", "use_detail", None), ("function", "handoff_to_coach", False)]


@pytest.fixture(autouse=True)
def unit_egress_permission():
    with allowed_ai():
        yield
