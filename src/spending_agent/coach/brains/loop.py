"""LLM 을 한 번의 차례 동안 돌린다.

talk   도구 호출 → 결과 → … → JSON 하나. 싱글, 그리고 멀티의 코멘트 읽기·질문·확인 문장.
turn   도구 호출 → 결과 → … → 차례를 끝내는 도구 하나 (handoff_to_*, respond_to_user). 멀티의 세 에이전트.

- 도구 호출은 한 차례에 MAX_STEPS 번까지다 (둘이 같다, 비교 조건).
- talk 는 JSON 이 아니면 한 번만 다시 시킨다. 그래도 아니면 빈 사전이고, 게이트가 막는다.
- turn 은 막힌 이동이면 이유를 알려 주고 다시 고르게 한다 (MAX_BLOCKED 번까지). 그래도 못 고르면 부른 쪽이 정한다.
"""
from __future__ import annotations

import json
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

from ...baseline.llm import LLM
from .. import arguments, ops
from ..security import POLICY_VERSION, call_llm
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
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def add(self, role: str, step) -> None:
        with self._lock:
            self.calls += 1
            self.input_tokens += step.usage.get("input_tokens", 0)
            self.output_tokens += step.usage.get("output_tokens", 0)
            self.seconds += step.seconds
            self.cached_tokens += step.usage.get("cache_read", 0)
            self.reasoning_tokens += step.usage.get("reasoning", 0)
            if (stop := step.usage.get("stop")):
                self.stops[stop] = self.stops.get(stop, 0) + 1
            self.by_role[role] = self.by_role.get(role, 0) + 1

    def add_tool(self, n: int = 1) -> None:
        with self._lock:
            self.tools += n

    def add_blocked(self, n: int = 1) -> None:
        with self._lock:
            self.blocked += n

    def meta(self) -> dict:
        with self._lock:
            return {"calls": self.calls, "input_tokens": self.input_tokens, "output_tokens": self.output_tokens,
                    "seconds": round(self.seconds, 1), "tool_calls": self.tools, "cached_tokens": self.cached_tokens, "reasoning_tokens": self.reasoning_tokens, "by_role": dict(self.by_role),
                    "stops": dict(self.stops), "blocked": self.blocked, "security_policy": POLICY_VERSION}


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
    ops.guard_commit()
    if name not in tools:
        return {"error": f"없는 도구 {name}"}
    if not isinstance(args, dict):
        return {"error": "인자는 사전이어야 한다"}
    if not arguments.valid(args, tools[name].parameters):
        return {"error": "도구 인자의 형식·범위가 맞지 않는다"}
    try:
        return tools[name].run(args)
    except (KeyError, TypeError, ValueError, OverflowError):
        return {"error": "도구 인자의 형식·범위가 맞지 않는다"}


def talk(llm: LLM, role: str, system: str, transcript: list[dict], tools: list[Tool], meter: Meter, seen: list) -> dict:
    """한 차례. transcript 와 seen(도구 결과)에 이어 적고, 낸 JSON 을 돌려준다 (못 내면 빈 사전)."""
    by, retried = {t.name: t for t in tools}, False
    for n in range(MAX_STEPS + 1):
        last = n >= MAX_STEPS
        if last and tools:
            transcript.append({"role": "user", "text": NO_MORE, "closed": [t.spec() for t in tools]})   # 연결부가 닫힌 목록을 알아야 할 때가 있다
        step = call_llm(llm, role, system, transcript, [] if last else [t.spec() for t in tools])
        meter.add(role, step)
        transcript.append({"role": "assistant", "text": step.text, "calls": step.calls, "native": step.native})
        if step.calls:
            for c in step.calls:
                out = {"error": "도구를 더 쓸 수 없다"} if last else _run(by, c.name, c.args)
                meter.add_tool()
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
        step = call_llm(llm, role, system, transcript, specs)
        meter.add(role, step)
        transcript.append({"role": "assistant", "text": step.text, "calls": step.calls, "native": step.native})
        for c in step.calls:
            if c.name in ends or c.name.startswith(MOVES):
                args = c.args if isinstance(c.args, dict) else {}
                ops.guard_commit()
                why = "이동 인자의 형식·범위가 맞지 않는다" if not arguments.bounded(args) else ends[c.name].take(args) if c.name in ends else f"지금은 갈 수 없다. 고를 수 있는 것: {names}"
                if why is None:
                    return c.name, args
                blocked, out = blocked + 1, {"error": why}
                meter.add_blocked()
            else:
                out = {"error": "자료 도구를 더 쓸 수 없다"} if last else _run(by, c.name, c.args)
                meter.add_tool()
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
