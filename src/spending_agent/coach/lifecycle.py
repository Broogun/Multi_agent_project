"""M4 입력 수명주기. 원본 기록과 현재 권한/입력 기준을 구분한다. 영속 답변 캐시는 쓰지 않는다."""
from __future__ import annotations

import contextvars
import functools
import hashlib
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .consent import RequestBlocked

VERSION = "coach-lifecycle-v1"
_CURRENT = contextvars.ContextVar("coach_input_basis", default=None)


class DataChanged(RequestBlocked):
    """원문 없는 변경·삭제 안내."""


@functools.lru_cache(maxsize=1)
def code_version():
    """배포/프로세스 시작 시 코드 기준. 사용자 자료·환경변수는 해시하지 않는다."""
    root = Path(__file__).parent
    paths = list(root.rglob("*.py"))
    source = "\n".join(p.relative_to(root).as_posix() + "\n" + p.read_text(encoding="utf-8") for p in sorted(paths))
    return hashlib.sha256(source.encode()).hexdigest()[:20]


def configuration(service):
    engine, brain = getattr(service, "engine", None), service.brain
    return {"policy": VERSION, "code": code_version(),
            "engine": f"{type(engine).__module__}.{type(engine).__qualname__}",
            "brain": f"{type(brain).__module__}.{type(brain).__qualname__}",
            "model": getattr(getattr(brain, "llm", None), "model", None),
            **{key: getattr(brain, key, None) for key in ("blind", "own_states", "strategist_words")}}


@dataclass
class Basis:
    service: object
    version: dict
    config: dict

    def check(self):
        if self.service.store.source_version() != self.version or configuration(self.service) != self.config:
            raise DataChanged("입력·설정이 변경되거나 삭제되어 이번 결과를 보류했어요. 최신 상태로 다시 요청해 주세요.")

    def report(self, at):
        return {"advice_revision": self.version["advice"], "action_revision": self.version["actions"], "as_of": at, "configuration": self.config}


@contextmanager
def operation(service):
    parent = _CURRENT.get()
    if parent is not None and parent.service is service:
        parent.check()
        yield parent
        return
    service.store.assert_generation()
    basis = Basis(service, service.store.source_version(), configuration(service))
    token = _CURRENT.set(basis)
    try:
        yield basis
    finally:
        _CURRENT.reset(token)


def guard():
    if basis := _CURRENT.get():
        basis.check()


def report_basis(service, at):
    basis = _CURRENT.get()
    return (basis if basis and basis.service is service else Basis(service, service.store.source_version(), configuration(service))).report(at)


def report_status(service, report):
    stamp = report.get("meta", {}).get("input_basis")
    current = service.store.source_version()
    valid = bool(isinstance(stamp, dict) and current and type(stamp.get("advice_revision")) is int
                 and stamp["advice_revision"] == current["advice"] and stamp.get("configuration") == configuration(service))
    return {"current": valid, "as_of": report["feedback_at"],
            "notice": "" if valid else "이전 자료로 만든 기록이에요. 자료·설정이 바뀌어 제안은 다음 점검에서 다시 확인해 주세요."}


def require_report(service, report):
    if not report_status(service, report)["current"]:
        raise DataChanged("이 보고서는 이전 입력 기준이에요. 과거 기록으로만 보고 다음 점검에서 다시 확인해 주세요.")


def proposal_current(service, report):
    stamp, current = report.get("meta", {}).get("input_basis"), service.store.source_version()
    return bool(isinstance(stamp, dict) and current and type(stamp.get("action_revision")) is int
                and stamp["action_revision"] == current["actions"] and stamp.get("configuration") == configuration(service))
