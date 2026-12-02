"""LLM 제공자가 더 받지 않을 때의 멈춤. OpenAI·Claude 연결부가 같이 쓴다."""
from __future__ import annotations

from ..baseline.llm import LLM, Step

WHY = {401: "키가 틀렸거나 지워졌다", 402: "결제 문제", 403: "이 키로는 할 수 없다", 404: "모델 이름이 틀렸거나 쓸 수 없는 모델이다",
       413: "요청이 너무 크다", 429: "사용 한도에 걸렸다"}
NO_MONEY = ("credit balance", "insufficient_quota", "exceeded your current quota")


class ProviderStop(RuntimeError):
    """제공자가 더 받지 않는다 (키·잔액·한도·연결). 다시 해도 같을 수 있어 멈춘다. 기록이 있으면 고친 뒤 이어 간다."""


def stopped(e: Exception) -> ProviderStop:
    """제공자의 오류 → 까닭을 적은 멈춤."""
    code, said = getattr(e, "status_code", None), f"{getattr(e, 'code', None) or ''} {getattr(e, 'message', e)}".strip()
    if any(w in said for w in NO_MONEY):
        why = "계정 잔액이 부족하다"
    else:
        why = "연결 실패" if code is None else WHY.get(code, "요청을 거절했다")
    # 제공자가 돌려준 본문에는 요청 원문·식별자가 포함될 수 있다.
    return ProviderStop(f"{why} ({code or type(e).__name__})")


class Guard:
    """제공자의 오류만 멈춤으로 바꾼다. 우리 코드의 버그는 그대로 드러난다."""

    def __init__(self, llm: LLM, errors: tuple[type[Exception], ...]):
        self.llm, self.errors, self.model = llm, errors, llm.model

    def step(self, system: str, transcript: list[dict], tools: list[dict]) -> Step:
        try:
            return self.llm.step(system, transcript, tools)
        except self.errors as e:
            raise stopped(e) from None
