"""호출 계측 (코덱스 점검 D4): 캐시 읽기·쓰기·일반 입력을 겹치지 않게 나누고, 모르는 값을 0 으로 세지 않는다.

실제 API 는 부르지 않는다. 제공자 응답은 가짜 객체다.
"""
import json
from types import SimpleNamespace

import pytest

from spending_agent.baseline.llm import Step
from spending_agent.coach.brains.loop import Meter, percentile
from spending_agent.coach.gpt import GPT
from spending_agent.coach.sim.llms import Spend


def step(inp, out, read=0, write=None, seconds=1.0, reasoning=0, stop=None, reason=None):
    usage = {"input_tokens": inp, "output_tokens": out, "cache_read": read, "reasoning": reasoning}
    if write is not None:
        usage["cache_write"] = write
    if stop:
        usage["stop"] = stop
        if reason:
            usage["stop_reason"] = reason
    return Step(text="x", usage=usage, seconds=seconds)


# ---------------------------------------------------------------- Meter
def test_input_is_split_without_overlap():
    m = Meter()
    m.add("single", step(1000, 50, read=400, write=100))
    meta = m.meta()
    assert meta["input_tokens"] == 1000 and meta["cached_tokens"] == 400 and meta["cache_write_tokens"] == 100
    assert meta["plain_input_tokens"] == 500                                   # 1000 − 400 − 100
    assert meta["plain_input_tokens"] + meta["cached_tokens"] + meta["cache_write_tokens"] == meta["input_tokens"]


def test_cache_hit_rate_is_total_read_over_total_input_not_the_mean_of_ratios():
    m = Meter()
    m.add("r", step(100, 10, read=100, write=0))                               # 이 호출만 보면 100%
    m.add("r", step(900, 10, read=0, write=0))                                 # 이 호출만 보면 0%
    assert m.meta()["cache_hit_rate"] == 0.1                                   # 100 ÷ 1000. 비율의 평균(0.5)이 아니다


def test_unreported_cache_write_is_unknown_not_zero():
    m = Meter()
    m.add("single", step(1000, 50, read=400))                                  # 제공자가 쓰기를 알려 주지 않았다
    meta = m.meta()
    assert meta["cache_write_tokens"] is None and meta["plain_input_tokens"] is None
    assert meta["cache_hit_rate"] == 0.4                                       # 읽기는 알고 있으므로 그대로 낸다
    m.add("single", step(1000, 50, read=0, write=10))
    assert m.meta()["cache_write_tokens"] is None                              # 한 번이라도 모르면 합계도 모른다


def test_reasoning_tokens_are_part_of_output_and_not_added_again():
    m = Meter()
    m.add("single", step(500, 100, reasoning=60, write=0))
    meta = m.meta()
    assert meta["output_tokens"] == 100 and meta["reasoning_tokens"] == 60


def test_percentiles_use_nearest_rank_and_report_how_many_calls():
    assert percentile([], 50) is None and percentile([5.0], 95) == 5.0
    assert percentile([4, 1, 3, 2], 50) == 2 and percentile([4, 1, 3, 2], 95) == 4
    assert percentile(list(range(1, 101)), 95) == 95
    m = Meter()
    for s in (1.0, 2.0, 3.0, 4.0):
        m.add("r", step(10, 1, write=0, seconds=s))
    assert m.meta()["call_seconds"] == {"n": 4, "p50": 2.0, "p95": 4.0, "max": 4.0}


def test_role_detail_adds_up_and_by_role_stays_a_call_count():
    m = Meter()
    m.add("reader", step(100, 10, read=20, write=0, seconds=1.5))
    m.add("judge", step(300, 30, read=100, write=0, seconds=2.0))
    m.add("judge", step(200, 20, read=50, write=0, seconds=0.5))
    meta = m.meta()
    assert meta["by_role"] == {"reader": 1, "judge": 2}                        # 기존 약속: 호출 수
    assert meta["role_detail"]["judge"] == {"calls": 2, "seconds": 2.5, "input_tokens": 500, "output_tokens": 50, "cache_read": 150}
    assert sum(d["input_tokens"] for d in meta["role_detail"].values()) == meta["input_tokens"]
    assert sum(d["seconds"] for d in meta["role_detail"].values()) == pytest.approx(meta["seconds"], abs=0.1)


def test_stops_and_their_reasons_are_counted():
    m = Meter()
    m.add("single", step(10, 5, stop="incomplete", reason="max_output_tokens", write=0))
    m.add("single", step(10, 5, stop="incomplete", write=0))                   # 이유를 알려 주지 않은 중단
    meta = m.meta()
    assert meta["stops"] == {"incomplete": 2} and meta["stop_reasons"] == {"max_output_tokens": 1}


def test_meta_is_json_serializable_and_keeps_the_old_keys():
    m = Meter()
    m.add("single", step(10, 5, write=0))
    meta = m.meta()
    json.dumps(meta)
    for old in ("calls", "input_tokens", "output_tokens", "seconds", "tool_calls", "cached_tokens", "reasoning_tokens", "by_role", "stops", "blocked"):
        assert old in meta


def test_empty_meter_reports_no_rates_instead_of_dividing_by_zero():
    meta = Meter().meta()
    assert meta["cache_hit_rate"] is None and meta["call_seconds"]["p50"] is None


# ---------------------------------------------------------------- 비용 집계와 같은 분류
def test_spend_uses_the_same_split_and_does_not_double_count_reasoning():
    s = Spend(max_usd=1, price_in=2.0, price_out=8.0)
    s.add(step(1000, 50, read=400, write=100, reasoning=30).usage)
    plain = 1000 - 400 - 100
    expected = ((plain + 100 * 1.25 + 400 * 0.1) * 2.0 + 50 * 8.0) / 1_000_000      # 생각 30 은 출력 50 에 이미 들어 있다
    assert s.usd == pytest.approx(expected)


# ---------------------------------------------------------------- GPT 연결부
class FakeClient:
    def __init__(self, **resp):
        self.calls = []
        self.resp = resp
        self.responses = SimpleNamespace(create=self._create)

    def _create(self, **kw):
        self.calls.append(kw)
        details = SimpleNamespace(cached_tokens=40, **self.resp.get("input_extra", {}))
        return SimpleNamespace(status=self.resp.get("status", "completed"), output=[], output_text="안녕",
                               incomplete_details=self.resp.get("incomplete"),
                               usage=SimpleNamespace(input_tokens=100, output_tokens=20, input_tokens_details=details,
                                                     output_tokens_details=SimpleNamespace(reasoning_tokens=5)))


def test_gpt_passes_cache_write_only_when_the_provider_reports_it():
    got = GPT("m", client=FakeClient(input_extra={"cache_write_tokens": 25})).step("s", [], [])
    assert got.usage["cache_write"] == 25 and got.usage["cache_read"] == 40
    silent = GPT("m", client=FakeClient()).step("s", [], [])
    assert "cache_write" not in silent.usage                                   # 모르면 키를 두지 않는다 (0 이 아니다)


def test_gpt_sends_store_and_output_limit_only_when_asked():
    plain = FakeClient()
    GPT("m", client=plain).step("s", [], [])
    assert "store" not in plain.calls[0] and "max_output_tokens" not in plain.calls[0]       # 지금까지와 같다
    asked = FakeClient()
    GPT("m", client=asked, store=False, max_output_tokens=2000).step("s", [], [])
    assert asked.calls[0]["store"] is False and asked.calls[0]["max_output_tokens"] == 2000


def test_gpt_reports_why_an_unfinished_answer_stopped():
    c = FakeClient(status="incomplete", incomplete=SimpleNamespace(reason="max_output_tokens"))
    got = GPT("m", client=c, max_output_tokens=10).step("s", [], [])
    assert got.usage["stop"] == "incomplete" and got.usage["stop_reason"] == "max_output_tokens" and got.text == "" and got.calls == []
    m = Meter()
    m.add("single", got)
    assert m.meta()["stop_reasons"] == {"max_output_tokens": 1}
    nameless = GPT("m", client=FakeClient(status="incomplete")).step("s", [], [])
    assert "stop_reason" not in nameless.usage                                  # 이유를 모르면 지어내지 않는다


def test_gpt_rejects_a_non_positive_output_limit_and_keeps_its_model_name():
    with pytest.raises(ValueError):
        GPT("m", max_output_tokens=0, client=FakeClient())
    assert GPT("m", effort="low", store=False, max_output_tokens=10, client=FakeClient()).model == "m@low"   # 기록 지문이 바뀌지 않는다
