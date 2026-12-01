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


# ---------------------------------------------------------------- 전체 실행 예산 (D4 나머지): 호출 직전에 보고 멈춘다
import datetime as dt

from spending_agent.baseline.llm import ToolCall
from spending_agent.coach.brains.loop import RunLimitExceeded, RunLimits, Tool, talk
from spending_agent.coach.brains.multi import MultiBrain
from spending_agent.coach.brains.single import SingleBrain
from spending_agent.coach.engine.rules import RuleEngine
from spending_agent.coach.sim.run import simulate
from spending_agent.coach.sim.stub import stub_llm


def test_no_limits_never_stops_anything():
    m = Meter()
    for _ in range(50):
        m.add("r", step(1000, 100, write=0, seconds=30))
    m.check()                                                                  # 오류 없이 지나간다


@pytest.mark.parametrize("limits,spent,what", [
    (RunLimits(max_calls=2), {"calls": 2}, "calls"),
    (RunLimits(max_seconds=5.0), {"calls": 1, "seconds": 5.0}, "seconds"),
    (RunLimits(max_tokens=300), {"calls": 1, "inp": 200, "out": 100}, "tokens"),
])
def test_check_raises_exactly_when_the_limit_is_used_up(limits, spent, what):
    m = Meter(limits=limits)
    n = spent.get("calls", 1)
    for _ in range(n):
        m.add("r", step(spent.get("inp", 10) // n, spent.get("out", 1) // n, write=0, seconds=spent.get("seconds", 1.0) / n))
    with pytest.raises(RunLimitExceeded) as e:
        m.check()
    assert e.value.what == what and e.value.info()["limit"] in (limits.max_calls, limits.max_seconds, limits.max_tokens)
    assert e.value.meta["calls"] == m.calls                                    # 그때까지 쓴 것이 함께 간다 (리포트에 남긴다)


def test_one_call_below_the_limit_is_allowed():
    m = Meter(limits=RunLimits(max_calls=3, max_seconds=10.0, max_tokens=1000))
    m.add("r", step(100, 10, write=0, seconds=1.0))
    m.add("r", step(100, 10, write=0, seconds=1.0))
    m.check()                                                                  # 2 < 3 번, 2초 < 10초, 220 < 1000 토큰


class CountingLLM:
    model = "fake"

    def __init__(self, seconds=1.0):
        self.calls, self.seconds = 0, seconds

    def step(self, system, transcript, tools):
        self.calls += 1
        return Step(text="", calls=[ToolCall(f"c{self.calls}", "echo", {})], usage={"input_tokens": 10, "output_tokens": 1, "cache_read": 0},
                    seconds=self.seconds)


ECHO = Tool("echo", "d", {"type": "object", "properties": {}}, lambda a: {"ok": 1})


def test_talk_stops_before_the_call_that_would_exceed_the_limit():
    llm, meter = CountingLLM(), Meter(limits=RunLimits(max_calls=2))
    with pytest.raises(RunLimitExceeded):
        talk(llm, "r", "s", [{"role": "user", "text": "q"}], [ECHO], meter, [])
    assert llm.calls == 2                                                       # 세 번째 호출은 일어나지 않았다


def test_seconds_limit_counts_llm_time_not_the_wall_clock():
    llm, meter = CountingLLM(seconds=3.0), Meter(limits=RunLimits(max_seconds=5.0))
    with pytest.raises(RunLimitExceeded) as e:
        talk(llm, "r", "s", [{"role": "user", "text": "q"}], [ECHO], meter, [])
    assert llm.calls == 2 and e.value.what == "seconds"                         # 3초 + 3초 = 6초 ≥ 5초 (마지막 호출은 한도를 조금 넘을 수 있다)


def test_brains_take_limits_and_can_change_them():
    s = SingleBrain(stub_llm(), RuleEngine(), limits=RunLimits(max_calls=7))
    assert s.reader.limits.max_calls == 7 and s.reader.meter.limits.max_calls == 7
    s.set_limits(RunLimits(max_calls=1))
    assert s.reader.meter.limits.max_calls == 1
    s.set_limits(None)
    assert s.reader.meter.limits is None
    m = MultiBrain(stub_llm(), RuleEngine(), limits=RunLimits(max_seconds=9.0))
    assert m.reader.meter.limits.max_seconds == 9.0
    m.set_limits(RunLimits(max_calls=2))
    assert m.reader.meter.limits.max_calls == 2


def _run(limits, brain="single"):
    cls = SingleBrain if brain == "single" else MultiBrain
    return simulate("N1", lambda w: cls(stub_llm(), RuleEngine(), limits=limits), until=dt.date(2026, 12, 8))


def _run_limited_after_onboarding(limits, brain="single"):
    """온보딩은 한도 없이 정상으로 하고, 그 뒤 피드백부터 한도를 건다 (이미 채택한 쟁점이 장부에 있는 상태)."""
    base = SingleBrain if brain == "single" else MultiBrain

    class Later(base):
        def onboarding(self, board, problems):
            out = super().onboarding(board, problems)
            self.set_limits(limits)
            return out

    return simulate("N1", lambda w: Later(stub_llm(), RuleEngine()), until=dt.date(2026, 12, 8))


def test_a_report_without_limits_is_unchanged_and_not_safe():
    for r in _run(None).reports:
        assert not r["meta"].get("safe") and "limit" not in r["meta"]


@pytest.mark.parametrize("brain", ["single", "multi"])
def test_a_used_up_limit_finishes_safely_and_says_which_limit(brain):
    run = _run_limited_after_onboarding(RunLimits(max_calls=1), brain)
    onboarding, weekly = run.reports[0], run.reports[-1]
    assert not onboarding["meta"].get("safe")                                   # 온보딩은 한도 없이 정상으로 끝났다
    assert weekly["kind"] == "weekly" and weekly["meta"]["safe"] is True
    assert weekly["meta"]["limit"] == {"what": "calls", "used": 1, "limit": 1}
    assert weekly["message"].startswith("이번 점검은 확인된 내용만")                # 고정 문구
    assert weekly["meta"]["calls"] == 1                                         # 한도 안에서만 불렀다
    assert weekly["issues"], "이미 채택한 쟁점은 계산 코드의 상태로 장부에 남는다"
    assert all(x["status"] in ("추가", "유지", "해결", "종료") and x["value"] is not None for x in weekly["issues"])     # 상태·값은 계산 코드가 낸 것


def test_a_limit_from_the_start_also_finishes_onboarding_without_crashing():
    run = _run(RunLimits(max_calls=1))
    assert run.reports and all(r["meta"]["safe"] for r in run.reports)         # 보기·확인 문장을 못 만들어도 기본 문장으로 이어 간다


def test_a_limit_hit_while_reading_comments_still_finishes_the_feedback():
    run = _run(RunLimits(max_calls=0))                                          # 코멘트 읽기(이유 붙이기)의 첫 호출부터 막힌다
    assert all(r["meta"]["safe"] for r in run.reports)
    assert run.reports[-1]["meta"]["limit"]["what"] == "calls"
