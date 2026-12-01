"""LLM 을 한 번의 차례 동안 돌린다.

talk   도구 호출 → 결과 → … → JSON 하나. 싱글, 그리고 멀티의 코멘트 읽기·질문·확인 문장.
turn   도구 호출 → 결과 → … → 차례를 끝내는 도구 하나 (handoff_to_*, respond_to_user). 멀티의 세 에이전트.

- 도구 호출은 한 차례에 MAX_STEPS 번까지다 (둘이 같다, 비교 조건).
- talk 는 JSON 이 아니면 한 번만 다시 시킨다. 그래도 아니면 빈 사전이고, 게이트가 막는다.
- turn 은 막힌 이동이면 이유를 알려 주고 다시 고르게 한다 (MAX_BLOCKED 번까지). 그래도 못 고르면 부른 쪽이 정한다.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field

from ...baseline.llm import LLM
from . import gates

MAX_STEPS = 6
OUTPUT_LIMIT = 12_000        # 도구 결과를 LLM 에 넣을 때 자르는 길이 (글자)
ONLY_JSON = "설명 없이 JSON 하나만 다시 답한다."
NO_MORE = "도구는 여기까지 쓴다. 지금까지 본 것으로 JSON 하나만 답한다."
MAX_BLOCKED = 2              # 한 차례에서 이동이 막혀도 다시 고를 수 있는 횟수
MOVES = ("handoff_to_", "respond_to_")
ONLY_MOVE = "차례는 도구로 끝낸다. 낼 것을 인자에 적어 다음 중 하나를 부른다: "
NO_MORE_MOVE = "자료 도구는 여기까지 쓴다. 지금까지 본 것으로 차례를 끝낸다: "


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    run: Callable[[dict], dict]

    def spec(self) -> dict:
        return {"name": self.name, "description": self.description, "parameters": self.parameters}


@dataclass
class Move:
    """차례를 끝내는 도구. take 가 글을 돌려주면 막힌 이유이고 차례가 이어진다."""
    name: str
    description: str
    parameters: dict
    take: Callable[[dict], str | None]

    def spec(self) -> dict:
        return {"name": self.name, "description": self.description, "parameters": self.parameters, "strict": False}    # 빈 칸이 있는 인자라 형식을 강제하지 않는다


@dataclass(frozen=True)
class RunLimits:
    """한 번의 피드백(또는 온보딩)에서 LLM 에 쓸 수 있는 것. None 이면 그 한도는 없다 (기본은 모두 없다).

    호출 **직전에** 보고 멈춘다. 그래서 마지막 호출 하나는 한도를 조금 넘을 수 있다 (시간·토큰).
    한 번의 호출이 낼 수 있는 출력은 GPT 연결부의 max_output_tokens 로 따로 막는다.
    시간은 LLM 호출에 쓴 시간의 합이다. 유저가 답하는 시간이나 도구 계산은 들어가지 않는다.
    """
    max_calls: int | None = None
    max_seconds: float | None = None
    max_tokens: int | None = None                                   # 입력 + 출력


class RunLimitExceeded(RuntimeError):
    """한도를 다 썼다. 서비스가 받아서 확인된 계산 결과만으로 마무리한다 (안전 문구)."""

    def __init__(self, what: str, used: float, cap: float, meta: dict):
        super().__init__(f"{what} 한도 {cap} 를 다 썼다 ({used})")
        self.what, self.used, self.cap, self.meta = what, used, cap, meta

    def info(self) -> dict:
        return {"what": self.what, "used": self.used, "limit": self.cap}


@dataclass
class Meter:
    """호출 수와 토큰 (B8 에서 비교한다). 한 번의 피드백 동안 모은다."""
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    seconds: float = 0.0
    tools: int = 0
    cached_tokens: int = 0                                          # 입력 토큰 중 캐시에서 읽은 것
    reasoning_tokens: int = 0                                       # 출력 토큰 중 생각에 쓴 것 (GPT 만 알려 준다)
    by_role: dict = field(default_factory=dict)
    stops: dict = field(default_factory=dict)                       # 거절·길이 한도로 끝난 호출
    blocked: int = 0                                                # 막힌 이동
    cache_write_tokens: int = 0                                     # 입력 토큰 중 캐시에 쓴 것 (제공자가 알려 줄 때만)
    cache_write_unreported: int = 0                                 # 캐시 쓰기를 알려 주지 않은 호출. 0 으로 센 것이 아니라 모르는 것이다
    call_seconds: list = field(default_factory=list)                # 호출마다 걸린 시간 (p50·p95 를 낸다)
    role_detail: dict = field(default_factory=dict)                 # 역할마다 호출·시간·토큰. by_role 은 호출 수만 있어서 따로 둔다
    stop_reasons: dict = field(default_factory=dict)                # 끝까지 못 쓴 이유 (길이 한도 등). 제공자가 알려 줄 때만
    limits: RunLimits | None = None

    def check(self) -> None:
        """다음 호출을 해도 되는지. 한도를 다 썼으면 RunLimitExceeded."""
        if self.limits is None:
            return
        lim = self.limits
        for what, used, cap in (("calls", self.calls, lim.max_calls), ("seconds", round(self.seconds, 1), lim.max_seconds),
                                ("tokens", self.input_tokens + self.output_tokens, lim.max_tokens)):
            if cap is not None and used >= cap:
                raise RunLimitExceeded(what, used, cap, self.meta())

    def add(self, role: str, step) -> None:
        u = step.usage
        self.calls += 1
        self.input_tokens += u.get("input_tokens", 0)
        self.output_tokens += u.get("output_tokens", 0)
        self.seconds += step.seconds
        self.cached_tokens += u.get("cache_read", 0)
        self.reasoning_tokens += u.get("reasoning", 0)               # 출력 토큰에 이미 들어 있는 것이다. 출력에 다시 더하지 않는다
        if "cache_write" in u:
            self.cache_write_tokens += u["cache_write"]
        else:
            self.cache_write_unreported += 1
        self.call_seconds.append(round(step.seconds, 3))
        if (stop := u.get("stop")):
            self.stops[stop] = self.stops.get(stop, 0) + 1
            if (why := u.get("stop_reason")):
                self.stop_reasons[why] = self.stop_reasons.get(why, 0) + 1
        self.by_role[role] = self.by_role.get(role, 0) + 1
        d = self.role_detail.setdefault(role, {"calls": 0, "seconds": 0.0, "input_tokens": 0, "output_tokens": 0, "cache_read": 0})
        d["calls"] += 1
        d["seconds"] = round(d["seconds"] + step.seconds, 3)
        d["input_tokens"] += u.get("input_tokens", 0)
        d["output_tokens"] += u.get("output_tokens", 0)
        d["cache_read"] += u.get("cache_read", 0)

    def meta(self) -> dict:
        """리포트 meta 에 남는 값. 기존 키는 그대로 두고 뒤에 덧붙였다.

        입력 토큰은 캐시 읽기·쓰기까지 모두 센 값이다. 일반 입력 = 입력 − 읽기 − 쓰기 (겹쳐 세지 않는다).
        캐시 적중률 = 전체 캐시 읽기 ÷ 전체 입력 (호출마다 비율의 평균이 아니다).
        """
        known = self.cache_write_unreported == 0
        wrote = self.cache_write_tokens if known else None            # 일부라도 모르면 합계도 모르는 것이다
        plain = max(0, self.input_tokens - self.cached_tokens - (self.cache_write_tokens if known else 0))
        return {"calls": self.calls, "input_tokens": self.input_tokens, "output_tokens": self.output_tokens,
                "seconds": round(self.seconds, 1), "tool_calls": self.tools, "cached_tokens": self.cached_tokens, "reasoning_tokens": self.reasoning_tokens, "by_role": dict(self.by_role),
                "stops": dict(self.stops), "blocked": self.blocked,
                "cache_write_tokens": wrote, "plain_input_tokens": plain if known else None,
                "cache_hit_rate": round(self.cached_tokens / self.input_tokens, 3) if self.input_tokens else None,
                "call_seconds": {"n": len(self.call_seconds), "p50": percentile(self.call_seconds, 50), "p95": percentile(self.call_seconds, 95),
                                 "max": max(self.call_seconds, default=None)},
                "role_detail": {k: dict(v) for k, v in self.role_detail.items()}, "stop_reasons": dict(self.stop_reasons)}


def percentile(values: list[float], q: float) -> float | None:
    """가장 가까운 순위 방식 (표본이 적으면 p95 는 사실상 최댓값이다. 표본 수 n 을 함께 본다)."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, min(len(ordered) - 1, -(-len(ordered) * q // 100) - 1))]


def parse_json(text: str) -> dict | None:
    """글 안의 첫 JSON 사전."""
    dec = json.JSONDecoder()
    at = text.find("{")
    while at >= 0:
        try:
            got, _ = dec.raw_decode(text[at:])
        except json.JSONDecodeError:
            at = text.find("{", at + 1)
            continue
        return got if isinstance(got, dict) else None
    return None


def _run(tools: dict[str, Tool], name: str, args) -> dict:
    if name not in tools:
        return {"error": f"없는 도구 {name}"}
    if not isinstance(args, dict):
        return {"error": "인자는 사전이어야 한다"}
    try:
        return tools[name].run(args)
    except (KeyError, TypeError, ValueError) as e:
        return {"error": f"인자가 틀렸다: {type(e).__name__} {e}"}


def talk(llm: LLM, role: str, system: str, transcript: list[dict], tools: list[Tool], meter: Meter, seen: list) -> dict:
    """한 차례. transcript 와 seen(도구 결과)에 이어 적고, 낸 JSON 을 돌려준다 (못 내면 빈 사전)."""
    by, retried = {t.name: t for t in tools}, False
    for n in range(MAX_STEPS + 1):
        last = n >= MAX_STEPS
        if last and tools:
            transcript.append({"role": "user", "text": NO_MORE, "closed": [t.spec() for t in tools]})   # 연결부가 닫힌 목록을 알아야 할 때가 있다
        meter.check()
        step = llm.step(system, transcript, [] if last else [t.spec() for t in tools])
        meter.add(role, step)
        transcript.append({"role": "assistant", "text": step.text, "calls": step.calls, "native": step.native})
        if step.calls:
            for c in step.calls:
                out = {"error": "도구를 더 쓸 수 없다"} if last else _run(by, c.name, c.args)
                meter.tools += 1
                if "error" not in out:
                    seen.append(gates.grounds(out, c.args))
                transcript.append({"role": "tool", "call_id": c.id, "name": c.name,
                                   "output": json.dumps(out, ensure_ascii=False, default=str)[:OUTPUT_LIMIT]})
            continue
        got = parse_json(step.text)
        if got is not None:
            return got
        if retried or last:
            return {}
        retried = True
        transcript.append({"role": "user", "text": ONLY_JSON})
    return {}


def turn(llm: LLM, role: str, system: str, transcript: list[dict], tools: list[Tool], moves: list[Move], meter: Meter,
         seen: list) -> tuple[str | None, dict]:
    """차례를 끝내는 도구를 부를 때까지. (고른 이동, 인자). 못 고르면 (None, 글로 낸 JSON)."""
    by, ends = {t.name: t for t in tools}, {m.name: m for m in moves}
    specs, names = [t.spec() for t in tools] + [m.spec() for m in moves], ", ".join(ends)
    said: dict = {}
    nudged, blocked = False, 0
    for n in range(MAX_STEPS + 1):
        last = n >= MAX_STEPS
        if last:
            transcript.append({"role": "user", "text": NO_MORE_MOVE + names})
        meter.check()
        step = llm.step(system, transcript, specs)
        meter.add(role, step)
        transcript.append({"role": "assistant", "text": step.text, "calls": step.calls, "native": step.native})
        for c in step.calls:
            if c.name in ends or c.name.startswith(MOVES):
                args = c.args if isinstance(c.args, dict) else {}
                why = ends[c.name].take(args) if c.name in ends else f"지금은 갈 수 없다. 고를 수 있는 것: {names}"
                if why is None:
                    return c.name, args
                blocked, out = blocked + 1, {"error": why}
                meter.blocked += 1
            else:
                out = {"error": "자료 도구를 더 쓸 수 없다"} if last else _run(by, c.name, c.args)
                meter.tools += 1
                if "error" not in out:
                    seen.append(gates.grounds(out, c.args))
            transcript.append({"role": "tool", "call_id": c.id, "name": c.name,
                               "output": json.dumps(out, ensure_ascii=False, default=str)[:OUTPUT_LIMIT]})
        if blocked >= MAX_BLOCKED:
            break
        if not step.calls:
            said = parse_json(step.text) or said
            if nudged:
                break
            nudged = True
            transcript.append({"role": "user", "text": ONLY_MOVE + names})
    return None, said
