"""운영자 전용 전송 중단 파일. 클라이언트/모델은 위치·허용 상태를 정하지 않는다."""
from __future__ import annotations

import json
import os
import re
import uuid
from pathlib import Path

from .consent import RequestBlocked

VERSION = "coach-control-v1"


def state():
    environment = os.getenv("COACH_LLM_ENABLED", "1").strip().lower() in ("1", "true", "on")
    path = os.getenv("COACH_LLM_CONTROL_FILE")
    if not path:
        return {"enabled": environment, "revision": "environment"}
    try:
        with Path(path).open("rb") as stream:
            raw = stream.read(1025)
        body = json.loads(raw) if len(raw) <= 1024 else None
        if (not isinstance(body, dict) or set(body) != {"enabled", "revision"} or type(body["enabled"]) is not bool
                or not isinstance(body["revision"], str) or not re.fullmatch(r"[a-f0-9]{32}", body["revision"])):
            raise ValueError
    except (OSError, ValueError):
        return {"enabled": False, "revision": "unavailable"}
    return {"enabled": environment and body["enabled"], "revision": body["revision"]}


def require(expected=None):
    current = state()
    if not current["enabled"] or expected is not None and current != expected:
        raise RequestBlocked("AI 분석이 운영 설정에서 중지되었거나 변경되어 이번 결과를 보류했어요.")
    return current


def write(path, enabled):
    """운영자가 지정한 제어 파일만 원자 교체한다. 경로·파일 내용은 감사 로그에 복사하지 않는다."""
    if type(enabled) is not bool:
        raise ValueError("운영 허용 상태는 참/거짓이어야 해요")
    target = Path(path)
    if target.exists():
        try:
            with target.open("rb") as stream:
                raw = stream.read(1025)
            previous = json.loads(raw) if len(raw) <= 1024 else None
            valid = (isinstance(previous, dict) and set(previous) == {"enabled", "revision"} and type(previous["enabled"]) is bool
                     and isinstance(previous["revision"], str) and re.fullmatch(r"[a-f0-9]{32}", previous["revision"]))
        except (OSError, ValueError):
            valid = False
        if not valid:
            raise ValueError("기존 파일이 AI 제어 형식이 아니어서 덮어쓰지 않았어요")
    target.parent.mkdir(parents=True, exist_ok=True)
    body = {"enabled": enabled, "revision": uuid.uuid4().hex}
    temporary = target.with_name(target.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(body, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return body
