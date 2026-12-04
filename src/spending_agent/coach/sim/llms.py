"""평가에서 LLM 을 감싸는 것: 예산 한도와 기록. 실제 LLM 은 여기서만 만든다 (비용 승인 뒤, docs/12 §4.2).

    Recorder(Budget(실제 LLM, 한도), 기록 파일)

- Budget: 부르기 **전에** 한도를 보고 멈춘다. 한도는 여러 실행이 함께 쓴다. 단가는 저장소에 적지 않고 부르는 쪽이 준다.
  이미 쓴 것을 보고 멈추므로 마지막 호출 하나만큼은 넘을 수 있다.
- Recorder: 호출마다 입력의 지문과 답을 한 줄씩 적는다. 같은 파일로 다시 돌리면 적힌 만큼은 API 를 부르지 않고 이어 간다.
  중간에 끊겨도 낸 돈을 잃지 않고, 채점만 다시 할 때도 공짜다. 프롬프트나 코드가 바뀌어 입력이 달라지면 멈춘다.
기록에는 페르소나의 거래와 코멘트가 들어간다 (가상 데이터). `eval/runs/` 는 git 에 올리지 않는다.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...baseline.llm import LLM, Step, ToolCall
from .. import consent, ops
from ..claude import AnthropicMessages
from ..gpt import GPT
from ..provider import Guard, ProviderStop


class BudgetExceeded(RuntimeError):
    """예산을 다 썼다. 기록은 남아 있어 한도를 올리면 이어 갈 수 있다."""


class RecordMismatch(RuntimeError):
    """기록과 입력이 다르다."""


CACHE_WRITE, CACHE_READ = 1.25, 0.1      # 입력 단가의 배수. 읽기는 모델마다 달라 큰 쪽으로 잡는다 (실제보다 많이 쓴 것으로 센다)


@dataclass
class Spend:
    """함께 쓰는 예산. 단가는 100만 토큰당 달러."""
    max_usd: float
    price_in: float
    price_out: float
    input_tokens: int = 0                    # 캐시에서 읽고 쓴 것까지 모두
    output_tokens: int = 0
    cache_read: int = 0
    cache_write: int = 0
    calls: int = 0

    @property
    def usd(self) -> float:
        plain = self.input_tokens - self.cache_read - self.cache_write
        paid = plain + self.cache_write * CACHE_WRITE + self.cache_read * CACHE_READ
        return (paid * self.price_in + self.output_tokens * self.price_out) / 1_000_000

    def add(self, usage: dict) -> None:
        self.calls += 1
        for k in ("input_tokens", "output_tokens", "cache_read", "cache_write"):
            setattr(self, k, getattr(self, k) + usage.get(k, 0))


class Budget:
    def __init__(self, llm: LLM, spend: Spend):
        self.llm, self.spend, self.model = llm, spend, llm.model
        self._lock = threading.Lock()

    def step(self, system: str, transcript: list[dict], tools: list[dict]) -> Step:
        with self._lock:
            if self.spend.usd >= self.spend.max_usd:
                raise BudgetExceeded(f"예산 {self.spend.max_usd:.2f}달러를 다 썼다 ({self.spend.usd:.2f}달러, {self.spend.calls}번)")
        out = self.llm.step(system, transcript, tools)
        ops.observe_usage(out.usage)
        with self._lock:
            self.spend.add(out.usage)
        return out


# ---------------------------------------------------------------- 기록
def fingerprint(model: str, system: str, transcript: list[dict], tools: list[dict]) -> str:
    """입력의 지문. 제공자의 원래 출력(native)은 뺀다 (글과 도구 호출에 이미 있다)."""
    said = [{k: [[c.name, c.args] for c in v] if k == "calls" else v for k, v in t.items() if k not in ("native", "call_id")} for t in transcript]
    body = json.dumps([model, system, said, tools], ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(body.encode()).hexdigest()[:24]


def _plain(x: Any) -> Any:
    """제공자의 출력 객체를 JSON 으로 (다시 보낼 때는 사전으로도 받는다)."""
    if hasattr(x, "model_dump"):
        return x.model_dump(mode="json", exclude_none=True)
    if isinstance(x, (list, tuple)):
        return [_plain(i) for i in x]
    return x


class Recorder:
    def __init__(self, llm: LLM, path: Path):
        self.llm, self.path, self.model = llm, Path(path), llm.model
        self.replayed = self.called = 0
        self._log = self._read()
        self._used: set[int] = set()
        self._cleaned = False
        self._lock = threading.Lock()

    def _read(self) -> list[dict]:
        if not self.path.exists():
            return []
        out = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:                     # 적다가 끊긴 마지막 줄
                break
        return out

    def step(self, system: str, transcript: list[dict], tools: list[dict]) -> Step:
        key = fingerprint(self.model, system, transcript, tools)
        consent.require()
        with self._lock:
            if self.replayed < len(self._log):
                hit = next((i for i, x in enumerate(self._log) if i not in self._used and x["key"] == key), None)
                if hit is None:
                    raise RecordMismatch(f"{self.path} {self.replayed + 1}번째: 기록할 때와 입력이 다르다 (프롬프트·코드·데이터가 바뀜). 다른 폴더로 돌린다")
                self._used.add(hit)
                ops.replayed()
                self.replayed += 1
                x = self._log[hit]
                return Step(text=x["text"], calls=[ToolCall(**c) for c in x["calls"]], usage=x["usage"], seconds=x["seconds"], native=x["native"])
        out = self.llm.step(system, transcript, tools)
        line = {"key": key, "text": out.text, "calls": [{"id": c.id, "name": c.name, "args": c.args} for c in out.calls],
                "usage": out.usage, "seconds": round(out.seconds, 2), "native": _plain(out.native)}
        with consent.result_commit(), self._lock:
            self.called += 1
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if not self._cleaned:                              # 끊긴 줄이 남아 있으면 한 번만 지우고 잇는다
                self._cleaned = True
                self.path.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in self._log), encoding="utf-8", newline="\n")
            with self.path.open("a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
        return out


PROVIDERS = ("openai", "anthropic")
KEYS = {"openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY"}


def _openai_errors() -> tuple[type[Exception], ...]:
    import openai  # 선택 설치
    return (openai.APIError,)


def real(provider: str, model: str, effort: str = "medium") -> LLM:
    """실제 LLM. B8 은 GPT 로 잰다 (팀 결정, docs/00). Claude 는 고를 수 있게만 했다."""
    from ... import config  # noqa: F401  (.env 로딩)
    if provider in KEYS and not (os.environ.get(KEYS[provider]) or "").strip():
        raise ProviderStop(f"{KEYS[provider]} 가 비어 있다 (.env 에 넣고 저장했는지 본다)")
    if provider == "openai":
        return Guard(GPT(model, effort), _openai_errors())
    if provider == "anthropic":
        return AnthropicMessages(model, effort=effort)
    raise ValueError(f"연결부가 없는 제공자: {provider}")
