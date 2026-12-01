"""LLM 을 한 번의 차례 동안 돌린다: 도구 호출 → 결과 → … → JSON 하나. 싱글과 멀티가 같은 루프를 쓴다 (비교 조건).

- 도구 호출은 한 차례에 MAX_STEPS 번까지다. 마지막 번에는 도구를 빼고 답을 받는다.
- JSON 이 아니면 한 번만 다시 시킨다. 그래도 아니면 빈 사전이고, 게이트가 막는다.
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


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    run: Callable[[dict], dict]

    def spec(self) -> dict:
        return {"name": self.name, "description": self.description, "parameters": self.parameters}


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

    def add(self, role: str, step) -> None:
        self.calls += 1
        self.input_tokens += step.usage.get("input_tokens", 0)
        self.output_tokens += step.usage.get("output_tokens", 0)
        self.seconds += step.seconds
        self.cached_tokens += step.usage.get("cache_read", 0)
        self.reasoning_tokens += step.usage.get("reasoning", 0)
        if (stop := step.usage.get("stop")):
            self.stops[stop] = self.stops.get(stop, 0) + 1
        self.by_role[role] = self.by_role.get(role, 0) + 1

    def meta(self) -> dict:
        return {"calls": self.calls, "input_tokens": self.input_tokens, "output_tokens": self.output_tokens,
                "seconds": round(self.seconds, 1), "tool_calls": self.tools, "cached_tokens": self.cached_tokens, "reasoning_tokens": self.reasoning_tokens, "by_role": dict(self.by_role),
                "stops": dict(self.stops)}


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
