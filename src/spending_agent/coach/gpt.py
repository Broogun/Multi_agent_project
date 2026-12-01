"""GPT 연결부: 기존 `OpenAIResponses` 에 생각의 세기(reasoning.effort)와 캐시·생각 토큰 기록을 더한다.

`baseline/llm.py` 는 고치지 않는다. `uv run --with openai ...` 로 쓰고 키는 .env 의 OPENAI_API_KEY.
길이 한도 등으로 답이 끊기면(incomplete) 빈 글로 내고 센다. 루프가 다시 묻고, 그래도 안 되면 게이트가 막는다.
"""
from __future__ import annotations

import json
import time
from typing import Any

from ..baseline.llm import OpenAIResponses, Step, ToolCall

EFFORTS = ("none", "low", "medium", "high", "xhigh", "max")
# 입력 토큰 상세에서 캐시 쓰기를 알려 줄 때 쓸 만한 이름들. 확인한 것은 cached_tokens(읽기) 뿐이다.
# 어느 이름도 없으면 쓰기는 "모른다"고 기록한다 (0 으로 세면 비용을 낮게 어림하게 된다).
CACHE_WRITE_FIELDS = ("cache_write_tokens", "cache_creation_tokens", "cache_creation_input_tokens", "cache_write")


def reported_int(obj: Any, names: tuple[str, ...]) -> int | None:
    """객체에 이 이름들 중 정수로 보고된 값이 있으면 그것을, 없으면 None."""
    for n in names:
        v = getattr(obj, n, None)
        if isinstance(v, int) and not isinstance(v, bool):
            return v
    return None


class GPT(OpenAIResponses):
    def __init__(self, model: str, effort: str = "medium", client: Any = None, *, store: bool | None = None,
                 max_output_tokens: int | None = None):
        """store: 제공자에 응답을 보관할지. None 이면 보내지 않아 제공자 기본값을 따른다 (지금까지와 같다).
        False 로 하면 이전 차례의 생각(reasoning) 항목을 다시 보낼 때 오류가 날 수 있어, 실제 API 로 확인하기 전에는 켜지 않는다.
        max_output_tokens: 한 번의 호출이 낼 수 있는 출력 한도 (생각 토큰 포함). None 이면 보내지 않는다.
        한도에 닿아 끊기면 incomplete 로 오고 아래에서 빈 글로 낸다."""
        if effort not in EFFORTS:
            raise ValueError(f"effort 는 {', '.join(EFFORTS)} 중 하나")
        if max_output_tokens is not None and max_output_tokens <= 0:
            raise ValueError("max_output_tokens 는 양수여야 한다")
        super().__init__(model, client)
        self.name, self.effort = model, effort
        self.store, self.max_output_tokens = store, max_output_tokens
        self.model = f"{model}@{effort}"             # 기록과 리포트에 남는 이름. 세기가 바뀌면 다른 모델로 본다

    def step(self, system: str, transcript: list[dict], tools: list[dict]) -> Step:
        t0 = time.time()
        specs = [{"type": "function", **t} for t in tools]
        extra: dict[str, Any] = {}
        if self.store is not None:
            extra["store"] = self.store
        if self.max_output_tokens is not None:
            extra["max_output_tokens"] = self.max_output_tokens
        r = self.client.responses.create(model=self.name, instructions=system, input=self.to_input(transcript), reasoning={"effort": self.effort},
                                         **({"tools": specs} if specs else {}), **extra)
        u = r.usage
        usage = {"input_tokens": u.input_tokens, "output_tokens": u.output_tokens, "cache_read": u.input_tokens_details.cached_tokens or 0,
                 "reasoning": u.output_tokens_details.reasoning_tokens or 0}
        if (write := reported_int(u.input_tokens_details, CACHE_WRITE_FIELDS)) is not None:
            usage["cache_write"] = write                              # 제공자가 알려 줄 때만 넣는다. 없으면 키 자체를 두지 않는다 (모름)
        if r.status != "completed":
            why = getattr(getattr(r, "incomplete_details", None), "reason", None)
            return Step(usage={**usage, "stop": r.status, **({"stop_reason": why} if why else {})}, seconds=time.time() - t0, native=[])
        calls = [ToolCall(o.call_id, o.name, json.loads(o.arguments or "{}")) for o in r.output if o.type == "function_call"]
        return Step(text=r.output_text or "", calls=calls, native=r.output, usage=usage, seconds=time.time() - t0)
