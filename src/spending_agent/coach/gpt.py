"""GPT 연결부: 기존 `OpenAIResponses` 에 생각의 세기(reasoning.effort)와 캐시·생각 토큰 기록을 더한다.

`baseline/llm.py` 는 고치지 않는다. `uv run --with openai ...` 로 쓰고 키는 .env 의 OPENAI_API_KEY.
길이 한도 등으로 답이 끊기면(incomplete) 빈 글로 내고 센다. 루프가 다시 묻고, 그래도 안 되면 게이트가 막는다.
"""
from __future__ import annotations

import json
import time
from typing import Any

from ..baseline.llm import OpenAIResponses, Step, ToolCall
from . import consent, ops
from .security import prepare_request

EFFORTS = ("none", "low", "medium", "high", "xhigh", "max")


class GPT(OpenAIResponses):
    def __init__(self, model: str, effort: str = "medium", client: Any = None):
        if effort not in EFFORTS:
            raise ValueError(f"effort 는 {', '.join(EFFORTS)} 중 하나")
        super().__init__(model, client)
        self.name, self.effort = model, effort
        self.model = f"{model}@{effort}"             # 기록과 리포트에 남는 이름. 세기가 바뀌면 다른 모델로 본다

    def step(self, system: str, transcript: list[dict], tools: list[dict]) -> Step:
        system, transcript, tools = prepare_request(system, transcript, tools)
        t0 = time.time()
        specs = [{"type": "function", **t} for t in tools]
        client = ops.provider_client(self.client)
        ops.provider_started()
        r = client.responses.create(model=self.name, instructions=system, input=self.to_input(transcript), reasoning={"effort": self.effort},
                                         max_output_tokens=ops.output_limit(),
                                         **({"tools": specs} if specs else {}))
        u = r.usage
        usage = {"input_tokens": u.input_tokens, "output_tokens": u.output_tokens, "cache_read": u.input_tokens_details.cached_tokens or 0,
                 "reasoning": u.output_tokens_details.reasoning_tokens or 0}
        ops.observe_usage(usage)
        consent.require()
        ops.guard_commit()
        if r.status != "completed":
            return Step(usage={**usage, "stop": r.status}, seconds=time.time() - t0, native=[])
        calls = [ToolCall(o.call_id, o.name, json.loads(o.arguments or "{}")) for o in r.output if o.type == "function_call"]
        return Step(text=r.output_text or "", calls=calls, native=r.output, usage=usage, seconds=time.time() - t0)
