"""Claude(Anthropic Messages API) 연결부. `baseline.llm` 의 LLM 약속을 지켜 OpenAI 연결부와 갈아 끼운다.

`uv run --with anthropic ...` 로 쓴다 (기본 의존성에 넣지 않음). 키는 .env 의 ANTHROPIC_API_KEY.

- 생각 블록은 받은 그대로 돌려보낸다 (native). 대화는 덧붙이기만 한다: system·도구 목록·앞 메시지가 바뀌면 생각 블록이 무효가 된다.
  그래서 루프가 마지막 차례에 도구를 닫을 때도 목록은 그대로 보내고 tool_choice 로만 막는다 (transcript 의 closed).
- 도구 결과는 한 user 메시지에 모아 보낸다.
- 도구가 있는 대화는 프롬프트 캐시를 켠다 (같은 앞부분을 여러 번 보낸다). 도구가 없으면 한 번으로 끝나 켜지 않는다.
- 거절(refusal)이나 길이 한도(max_tokens)로 끝나면 답을 버리고 빈 글로 낸다. 루프가 다시 묻고, 그래도 안 되면 게이트가 막는다.
  다른 모델로 넘기는 fallbacks 는 쓰지 않는다: 비교 중에 모델이 바뀌면 점수를 읽을 수 없다.
"""
from __future__ import annotations

import time
from typing import Any

from ..baseline.llm import Step, ToolCall

MAX_TOKENS = 16_000          # 생각과 답을 합친 한도 (스트리밍 없이 받는 크기)
EFFORTS = ("low", "medium", "high", "xhigh", "max")
CACHE = {"type": "ephemeral"}
WHY = {401: "키가 틀렸거나 지워졌다", 402: "결제 문제", 403: "이 키로는 할 수 없다", 404: "모델 이름이 틀렸거나 쓸 수 없는 모델이다",
       413: "요청이 너무 크다", 429: "사용 한도에 걸렸다"}


class ProviderStop(RuntimeError):
    """제공자가 더 받지 않는다 (키·잔액·한도·연결). 다시 해도 같을 수 있어 멈춘다. 기록이 있으면 고친 뒤 이어 간다."""


class AnthropicMessages:
    def __init__(self, model: str, client: Any = None, effort: str = "medium", max_tokens: int = MAX_TOKENS,
                 errors: tuple[type[Exception], ...] = ()):
        if effort not in EFFORTS:
            raise ValueError(f"effort 는 {', '.join(EFFORTS)} 중 하나")
        if client is None:
            import anthropic  # 선택 설치

            from .. import config  # noqa: F401  (.env 로딩)
            client, errors = anthropic.Anthropic(max_retries=4), (anthropic.APIError,)       # 잠깐의 오류(429·5xx·연결)는 SDK 가 다시 해 본다
        self.errors = errors
        self.name, self.effort, self.max_tokens, self.client = model, effort, max_tokens, client
        self.model = f"{model}@{effort}"             # 기록과 리포트에 남는 이름. 세기가 바뀌면 다른 모델로 본다

    @staticmethod
    def to_messages(transcript: list[dict]) -> list[dict]:
        out: list[dict] = []

        def add(role: str, blocks: list) -> None:
            if not blocks:                                           # 빈 답은 보내지 않는다 (빈 메시지는 거절된다)
                return
            if out and out[-1]["role"] == role:
                out[-1]["content"] += blocks
            else:
                out.append({"role": role, "content": blocks})
        for t in transcript:
            if t["role"] == "user":
                add("user", [{"type": "text", "text": t["text"]}])
            elif t["role"] == "tool":
                add("user", [{"type": "tool_result", "tool_use_id": t["call_id"], "content": t["output"]}])
            elif t.get("native") is not None:
                add("assistant", list(t["native"]))
            else:
                add("assistant", [*([{"type": "text", "text": t["text"]}] if t.get("text") else []),
                                  *({"type": "tool_use", "id": c.id, "name": c.name, "input": c.args} for c in t.get("calls", []))])
        return out

    def request(self, system: str, transcript: list[dict], tools: list[dict]) -> dict:
        """보낼 요청 (토큰을 세어 볼 때도 쓴다)."""
        closed = next((t["closed"] for t in reversed(transcript) if t.get("closed")), [])
        specs = [{"name": t["name"], "description": t["description"], "input_schema": t["parameters"]} for t in tools or closed]
        req: dict = {"model": self.name, "max_tokens": self.max_tokens, "output_config": {"effort": self.effort}, "system": system,
                     "messages": self.to_messages(transcript)}
        if specs:
            req |= {"tools": specs, "cache_control": CACHE, "system": [{"type": "text", "text": system, "cache_control": CACHE}]}
            if not tools:
                req["tool_choice"] = {"type": "none"}
        return req

    def step(self, system: str, transcript: list[dict], tools: list[dict]) -> Step:
        t0 = time.time()
        try:
            r = self.client.messages.create(**self.request(system, transcript, tools))
        except self.errors as e:
            code = getattr(e, "status_code", None)
            said = str(getattr(e, "message", e))
            why = "계정 잔액이 부족하다" if "credit balance" in said else WHY.get(code, "연결 실패" if code is None else "요청을 거절했다")      # type: ignore[arg-type]
            raise ProviderStop(f"{why} ({code or type(e).__name__}): {said[:300]}") from e
        u = r.usage
        read, write = getattr(u, "cache_read_input_tokens", 0) or 0, getattr(u, "cache_creation_input_tokens", 0) or 0
        usage = {"input_tokens": u.input_tokens + read + write, "output_tokens": u.output_tokens, "cache_read": read, "cache_write": write}
        if r.stop_reason in ("refusal", "max_tokens"):
            return Step(usage={**usage, "stop": r.stop_reason}, seconds=time.time() - t0, native=[])
        blocks = [b.to_dict() for b in r.content]
        return Step(text="".join(b.text for b in r.content if b.type == "text"),
                    calls=[ToolCall(b.id, b.name, b.input) for b in r.content if b.type == "tool_use"],
                    native=blocks, usage=usage, seconds=time.time() - t0)
