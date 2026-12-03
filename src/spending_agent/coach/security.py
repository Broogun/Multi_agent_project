"""coach LLM 전송 경계. 패턴 가리기는 익명화나 완전한 개인정보 탐지가 아니다.

원본 장부는 바꾸지 않는다. 제공자에게 보낼 복사본만 가리고, 서명된 native
블록은 고치지 않고 개인정보 패턴이 보이면 전송을 거절한다.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
import unicodedata
from dataclasses import replace

from ..baseline.llm import LLM, Step, ToolCall
from . import consent, ops
from .consent import RequestBlocked

POLICY_VERSION = "coach-egress-v2"
LOGGER = logging.getLogger(__name__)
_PATTERNS = (
    ("주민번호", re.compile(r"(?<!\d)\d{6}\s*[-–—]\s*[1-8]\d{6}(?!\d)")),
    ("전화번호", re.compile(r"(?<!\d)(?:0|\+?82[ .-]?)1[016789][ .-]?\d{3,4}[ .-]?\d{4}(?!\d)")),
    ("계좌번호", re.compile(r"(?<!\d)\d{2,6}[-–—]\d{2,6}[-–—]\d{3,8}(?!\d)")),
    # 앞 경계와 길이 제한으로 긴 한 덩어리 입력에서 반복 탐색이 커지지 않게 한다.
    ("이메일", re.compile(r"(?<![\w.+-])[\w.+-]{1,64}@[\w.-]{1,253}\.[A-Za-z]{2,63}(?![A-Za-z])")),
)


def redact_text(text: str) -> str:
    # 전각 숫자를 접어 검사한다. 일치가 없으면 기존 글자와 제공자 블록을 보존한다.
    folded = unicodedata.normalize("NFKC", text)
    clean = folded
    for label, pattern in _PATTERNS:
        clean = pattern.sub(f"[가림:{label}]", clean)
    return clean if clean != folded else text


def _clean(value):
    if isinstance(value, str):
        # 도구 결과·native.arguments 에 든 JSON의 유니코드 이스케이프도 검사한다.
        if value.lstrip().startswith(("{", "[")):
            try:
                decoded = json.loads(value)
            except (ValueError, RecursionError):
                pass
            else:
                clean = _clean(decoded)
                if clean != decoded:
                    return json.dumps(clean, ensure_ascii=False)
        return redact_text(value)
    if isinstance(value, dict):
        return {_clean(k): _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    raise RequestBlocked("검사할 수 없는 LLM 입력 형식이에요.")


def _native(value):
    """SDK 객체도 실제 전송 형식으로 검사하되 서명·추론 블록은 재작성하지 않는다."""
    if hasattr(value, "model_dump"):
        return _native(value.model_dump(mode="json", exclude_none=True))
    if hasattr(value, "to_dict"):
        return _native(value.to_dict())
    if isinstance(value, dict):
        return {k: _native(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_native(v) for v in value]
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    raise RequestBlocked("검사할 수 없는 제공자 대화 블록이에요.")


def prepare_request(system: str, transcript: list[dict], tools: list[dict]) -> tuple[str, list[dict], list[dict]]:
    """질문·도구 결과·되돌림을 매 호출마다 검사한다. 입력 객체를 수정하지 않는다."""
    if os.getenv("COACH_LLM_ENABLED", "1").strip().lower() not in ("1", "true", "on"):
        raise RequestBlocked("AI 호출이 운영 설정에서 중지되어 있어요.")
    scope = consent.require()
    out = []
    for item in transcript:
        row = {}
        for key, value in item.items():
            if key == "native" and value is not None:
                plain = _native(value)
                if _clean(scope.data(plain)) != plain:
                    raise RequestBlocked("제공자 대화 블록에 개인정보 패턴이 있어 전송을 중단했어요.")
                row[key] = plain
            elif key == "calls":
                if not all(isinstance(c, ToolCall) for c in value):
                    raise RequestBlocked("검사할 수 없는 도구 호출 형식이에요.")
                row[key] = [replace(c, id=redact_text(c.id), name=redact_text(c.name), args=_clean(scope.data(c.args))) for c in value]
            elif key == "text" and isinstance(value, str) and item.get("role") == "user":
                row[key] = _clean(scope.message(value, consent.current_role()))
            elif key == "output" and isinstance(value, str) and item.get("role") == "tool":
                row[key] = _clean(scope.tool_output(str(item.get("name", "")), value))
            elif key == "text" and isinstance(value, str) and item.get("role") == "assistant":
                row[key] = _clean(scope.data(value))
            else:
                row[key] = _clean(value)
        out.append(row)
    return redact_text(system), out, _clean(tools)


def call_llm(llm: LLM, role: str, system: str, transcript: list[dict], tools: list[dict]) -> Step:
    """원문 없는 시도 기록. 로깅 저장·접근·보관 설정은 운영자가 별도로 정한다."""
    started, status = time.monotonic(), "error"
    try:
        with consent.role(role):
            prepared = prepare_request(system, transcript, tools)
            with ops.call(role, llm.model, prepared):
                step = llm.step(*prepared)
                ops.observe_usage(step.usage)
            scope = consent.current()
            scope.check(required=True)
            try:
                decoded = json.loads(step.text)
            except (ValueError, TypeError):
                text = scope.restore(step.text)
            else:
                restored = scope.restore(decoded)
                text = json.dumps(restored, ensure_ascii=False) if restored != decoded else step.text
            step = replace(step, text=text, calls=[replace(c, args=scope.restore(c.args)) for c in step.calls])
        status = "completed"
        return step
    except RequestBlocked:
        status = "blocked"
        raise
    finally:
        # 모델의 답·오류 본문·도구 인자·입력 지문은 남기지 않는다.
        LOGGER.info("coach_llm_attempt %s", json.dumps({
            "policy": POLICY_VERSION, "role": role, "status": status,
            "purpose": consent.current().purpose if consent.current() else None,
            "consent_revision": consent.current().revision if consent.current() else None,
            "elapsed_ms": round((time.monotonic() - started) * 1000),
        }, ensure_ascii=False))
