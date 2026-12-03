"""서비스 실행의 기록·예약·종료 경계. 원문/입력 지문/제공자 오류 본문은 저장하지 않는다.

SDK 내부 재시도는 끈다. 시간 한도는 협력적 중단이며 이미 전송한 요청을 회수하지 않는다.
단가는 운영자가 확인한 버전을 주입한다. 미확인 비용은 0으로 표시하지 않는다.
"""
from __future__ import annotations

import contextvars
import datetime as dt
import functools
import json
import math
import os
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from decimal import Decimal

from . import control, lifecycle, provenance

VERSION = "coach-ops-v1"
_RUN = contextvars.ContextVar("coach_run", default=None)
_CALL = contextvars.ContextVar("coach_call", default=None)
_REQUEST = contextvars.ContextVar("coach_http_request", default=None)


@contextmanager
def request_scope(request_id):
    token = _REQUEST.set(request_id)
    try:
        yield
    finally:
        _REQUEST.reset(token)


class ExecutionStopped(ValueError):
    """원문을 포함하지 않는 운영 한도 안내."""


class ExecutionBusy(ExecutionStopped):
    pass


def _decimal(value) -> Decimal:
    out = Decimal(str(value))
    if not out.is_finite() or out < 0:
        raise ValueError("비용은 유한한 0 이상 값이어야 해요")
    return out


def request_key(purpose, args, kwargs):
    """잘못된 시점 인자도 사용자 원문으로 남기지 않는다."""
    if purpose == "feedback":
        kind = args[0] if args else kwargs.get("kind")
        day = args[1] if len(args) > 1 else kwargs.get("day")
        if kind in ("weekly", "monthly") and isinstance(day, dt.date):
            return f"{purpose}:{kind}:{day.isoformat()}"
    else:
        at = args[0] if args else kwargs.get("at")
        if isinstance(at, str) and len(at) <= 32:
            try:
                return f"{purpose}:{dt.datetime.fromisoformat(at).isoformat()}"
            except ValueError:
                pass
    return purpose + ":invalid-or-unspecified-time"


@dataclass(frozen=True)
class Tariff:
    model: str
    version: str
    source: str
    checked_at: str
    input_per_million: str
    output_per_million: str

    def __post_init__(self):
        if not all((self.model, self.version, self.source, self.checked_at)):
            raise ValueError("가격표 모델·버전·출처·확인일이 필요해요")
        _decimal(self.input_per_million)
        _decimal(self.output_per_million)

    def cost(self, inputs, outputs):
        return (Decimal(inputs) * _decimal(self.input_per_million) + Decimal(outputs) * _decimal(self.output_per_million)) / 1_000_000


@dataclass(frozen=True)
class Policy:
    max_calls: int = 128
    max_output_tokens: int = 131_072
    per_call_output_tokens: int = 8192
    seconds: float = 120
    call_timeout_seconds: float = 30
    max_usd: str | None = None
    tariff: Tariff | None = None

    def __post_init__(self):
        for n in (self.max_calls, self.max_output_tokens, self.per_call_output_tokens):
            if type(n) is not int or n <= 0:
                raise ValueError("호출·토큰 한도는 양의 정수여야 해요")
        for n in (self.seconds, self.call_timeout_seconds):
            if isinstance(n, bool) or not math.isfinite(n) or n <= 0:
                raise ValueError("시간 한도는 양의 유한 값이어야 해요")
        if self.max_usd is not None:
            _decimal(self.max_usd)

    @classmethod
    def environment(cls):
        names = {"max_calls": "COACH_RUN_MAX_CALLS", "max_output_tokens": "COACH_RUN_MAX_OUTPUT_TOKENS",
                 "per_call_output_tokens": "COACH_CALL_MAX_OUTPUT_TOKENS", "seconds": "COACH_RUN_SECONDS",
                 "call_timeout_seconds": "COACH_CALL_TIMEOUT_SECONDS", "max_usd": "COACH_RUN_MAX_USD"}
        values = {}
        for key, name in names.items():
            if name in os.environ:
                values[key] = os.environ[name] if key == "max_usd" else float(os.environ[name]) if "seconds" in key else int(os.environ[name])
        return cls(**values)


def _put(store, table, row_id, body, **cols):
    key = "run_id" if table == "executions" else "call_id"
    store._s.db.execute(f"UPDATE {table} SET body = ?" + "".join(f", {k} = ?" for k in cols) + f" WHERE user_id = ? AND {key} = ?",
                        (json.dumps(body, sort_keys=True), *cols.values(), store.user_id, row_id))


def records(store, table="executions"):
    if table not in ("executions", "provider_calls"):
        raise ValueError("허용하지 않은 실행 기록이에요")
    return [json.loads(r["body"]) for r in store._all(f"SELECT body FROM {table} WHERE user_id = ? ORDER BY rowid")]


def recover(store):
    """유효한 작업은 건드리지 않는다. 만료된 실행·호출은 재시작/다음 요청에서 미확인으로 정리한다."""
    now = time.time()
    with store.transaction():
        for row in store._all("SELECT body FROM executions WHERE user_id = ? AND state = 'running'"):
            body = json.loads(row["body"])
            if body["lease_until"] > now:
                continue
            calls = []
            for call in store._all("SELECT body FROM provider_calls WHERE user_id = ? AND run_id = ?", body["run_id"]):
                item = json.loads(call["body"])
                if item["state"] == "started":
                    item.update(state="unknown", usage=None, ended_at=now)
                    _put(store, "provider_calls", item["call_id"], item)
                calls.append(item)
            unknown = [c for c in calls if c.get("usage") is None]
            known_output = sum(c["usage"]["output_tokens"] for c in calls if c.get("usage") is not None)
            priced = bool(body.get("limits", {}).get("tariff"))
            known_cost = sum((_decimal(c["cost_usd"]) for c in calls if c.get("cost_usd") is not None), Decimal(0))
            held_cost = sum((_decimal(c["reserved_usd"]) for c in unknown if c.get("reserved_usd") is not None), Decimal(0))
            body.update(state="interrupted", response_kind="none", ended_at=now, calls=len(calls),
                        output_tokens=None if unknown else known_output, known_output_tokens=known_output,
                        reserved_output_tokens=sum(c.get("output_limit", 0) for c in unknown),
                        cost_usd=str(known_cost) if priced and not unknown else None,
                        known_cost_usd=str(known_cost) if priced else None, reserved_usd=str(held_cost) if priced else None,
                        usage_complete=not unknown)
            _put(store, "executions", body["run_id"], body, state="interrupted")


@dataclass
class Run:
    store: object
    policy: Policy
    body: dict
    started: float = field(default_factory=time.monotonic)
    lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    held_output: int = 0
    used_output: int = 0
    held_usd: Decimal = Decimal(0)
    used_usd: Decimal = Decimal(0)
    call_count: int = 0
    halted: bool = False

    def totals(self):
        return {"calls": self.call_count, "output_tokens": self.used_output if self.held_output == 0 else None,
                "known_output_tokens": self.used_output, "reserved_output_tokens": self.held_output,
                "cost_usd": str(self.used_usd) if self.policy.tariff and self.held_output == 0 else None,
                "known_cost_usd": str(self.used_usd) if self.policy.tariff else None,
                "reserved_usd": str(self.held_usd) if self.policy.tariff else None,
                "usage_complete": self.held_output == 0}

    def check(self):
        lifecycle.guard()
        if self.call_count:
            control.require(self.body["operator_control"])
        if self.halted or time.monotonic() - self.started >= self.policy.seconds or time.time() >= self.body["lease_until"]:
            self.halted = True
            raise ExecutionStopped("실행 시간 또는 사용 한도에 도달했어요. 결과는 저장하지 않았어요.")
        rows = self.store._all("SELECT state FROM executions WHERE user_id = ? AND run_id = ?", self.body["run_id"])
        if not rows or rows[0]["state"] != "running":
            raise ExecutionStopped("종료되거나 삭제된 작업의 결과는 저장하지 않아요.")

    def finish(self, state, response_kind="none", result_ref=None):
        with self.store.transaction():
            rows = self.store._all("SELECT state FROM executions WHERE user_id = ? AND run_id = ?", self.body["run_id"])
            if not rows or rows[0]["state"] != "running":
                return
            self.body.update(state=state, response_kind=response_kind, ended_at=time.time(), result_ref=result_ref, **self.totals())
            _put(self.store, "executions", self.body["run_id"], self.body, state=state)


def current():
    return _RUN.get()


def guard_commit():
    if run := current():
        run.check()


def complete(response_kind="normal", result_ref=None):
    if run := current():
        run.check()
        run.finish("completed", response_kind, result_ref)


def operation(purpose):
    def decorate(method):
        @functools.wraps(method)
        def run_method(self, *args, **kwargs):
            parent = current()
            if parent is not None and parent.store is self.store:
                parent.check()
                return method(self, *args, **kwargs)
            recover(self.store)
            policy = self.execution_policy
            run_id = uuid.uuid4().hex
            # 키는 서버가 정한 일정/시점뿐이다. 사용자 글이나 입력 지문을 기록하지 않는다.
            key = request_key(purpose, args, kwargs)
            now = time.time()
            from . import consent
            body = {"run_id": run_id, "request_key": key, "purpose": purpose, "policy": VERSION,
                    "http_request_id": _REQUEST.get(), "consent_revision": consent.current().revision,
                    "input_version": self.store.source_version(), "calculation": lifecycle.configuration(self),
                    "release": provenance.manifest(self), "operator_control": control.state(),
                    "limits": asdict(policy), "state": "running", "response_kind": "none", "started_at": now,
                    "lease_until": now + policy.seconds, "calls": 0, "output_tokens": 0, "usage_complete": None,
                    "cost_usd": None, "result_ref": None}
            with self.store.transaction():
                if self.store._all("SELECT 1 FROM executions WHERE user_id = ? AND state = 'running'"):
                    raise ExecutionBusy("이미 진행 중인 점검이 있어요. 완료되면 다시 확인해 주세요.")
                self.store._insert("executions", run_id=run_id, state="running", body=json.dumps(body, sort_keys=True))
            work = Run(self.store, policy, body)
            token = _RUN.set(work)
            try:
                result = method(self, *args, **kwargs)
                if work.body["state"] == "running":
                    ref = {"kind": result["kind"], "at": result["feedback_at"]} if isinstance(result, dict) and "feedback_at" in result else None
                    work.body["reused"] = ref is not None
                    response_kind = "safe" if isinstance(result, dict) and result.get("meta", {}).get("safe") else "normal"
                    complete(response_kind, ref)
                return result
            except BaseException as exc:
                from .consent import RequestBlocked
                expired = time.monotonic() - work.started >= policy.seconds
                state = "blocked" if isinstance(exc, RequestBlocked) else "timeout" if expired else "limited" if isinstance(exc, ExecutionStopped) else "error"
                work.finish(state)
                raise
            finally:
                _RUN.reset(token)
        @functools.wraps(method)
        def versioned(self, *args, **kwargs):
            with lifecycle.operation(self):
                return run_method(self, *args, **kwargs)
        return versioned
    return decorate


@dataclass
class Ticket:
    run: Run
    body: dict
    usage: dict | None = None


def observe_usage(usage):
    ticket = _CALL.get()
    # 미보고·잘못된 사용량을 0으로 치지 않는다. 모델이 낸 글은 저장하지 않는다.
    if ticket and isinstance(usage, dict) and all(type(usage.get(k)) is int and usage[k] >= 0 for k in ("input_tokens", "output_tokens")):
        ticket.usage = {k: usage[k] for k in ("input_tokens", "output_tokens")}


def replayed():
    if ticket := _CALL.get():
        ticket.body.update(execution_kind="replay", provider_invoked=False)


def provider_started():
    if ticket := _CALL.get():
        ticket.body["provider_invoked"] = True
        with ticket.run.store.transaction():
            _put(ticket.run.store, "provider_calls", ticket.body["call_id"], ticket.body)


@contextmanager
def call(role, model, prepared):
    work = current()
    if work is None:
        yield
        return
    with work.lock, work.store.transaction():
        work.check()
        control.require(work.body["operator_control"])
        available = work.policy.max_output_tokens - work.held_output - work.used_output
        if work.call_count >= work.policy.max_calls or available <= 0:
            raise ExecutionStopped("이번 점검의 호출·출력 토큰 한도에 도달했어요.")
        limit = min(work.policy.per_call_output_tokens, available)
        # 공급자별 토큰화·숨은 오버헤드는 다르다. 이는 예약 추정치이며 과금 상한 보장이 아니다.
        estimate = len(json.dumps(prepared, ensure_ascii=False, default=str).encode("utf-8")) + 1024
        tariff = work.policy.tariff
        if tariff and tariff.model != model:
            raise ExecutionStopped("이 모델에 맞는 가격표가 없어 호출을 중단했어요.")
        reserve = tariff.cost(estimate, limit) if tariff else Decimal(0)
        if work.policy.max_usd is not None:
            if tariff is None:
                raise ExecutionStopped("달러 한도에 필요한 확인된 가격표가 없어 호출을 중단했어요.")
            if work.used_usd + work.held_usd + reserve > _decimal(work.policy.max_usd):
                raise ExecutionStopped("이번 점검의 예약 비용 한도에 도달했어요.")
        item = {"call_id": uuid.uuid4().hex, "run_id": work.body["run_id"], "role": role, "model": model,
                "state": "started", "started_at": time.time(), "usage": None, "output_limit": limit,
                "input_reservation": estimate, "reserved_usd": str(reserve) if tariff else None,
                "cost_usd": None, "tariff": asdict(tariff) if tariff else None, "sdk_retries": 0,
                "execution_kind": "delegate", "provider_invoked": None}
        item.update(build_id=work.body["release"]["build_id"], versions=work.body["release"]["components"])
        work.store._insert("provider_calls", call_id=item["call_id"], run_id=item["run_id"], body=json.dumps(item, sort_keys=True))
        work.call_count += 1
        work.held_output += limit
        work.held_usd += reserve
        work.body.update(work.totals())
        _put(work.store, "executions", work.body["run_id"], work.body)
    ticket = Ticket(work, item)
    token = _CALL.set(ticket)
    status = "error"
    try:
        yield
        work.check()
        status = "completed"
    finally:
        _CALL.reset(token)
        with work.lock, work.store.transaction():
            if item["execution_kind"] == "replay":
                item["replayed_usage"] = ticket.usage
                ticket.usage = {"input_tokens": 0, "output_tokens": 0}
            if ticket.usage is not None:
                used = ticket.usage["output_tokens"]
                work.held_output -= limit
                work.used_output += used
                work.held_usd -= reserve
                paid = tariff.cost(ticket.usage["input_tokens"], used) if tariff else None
                if paid is not None:
                    work.used_usd += paid
                if used > limit or work.used_output > work.policy.max_output_tokens or (work.policy.max_usd is not None and work.used_usd + work.held_usd > _decimal(work.policy.max_usd)):
                    work.halted = True
                item.update(usage=ticket.usage, cost_usd=str(paid) if paid is not None else None)
            item.update(state=status if ticket.usage is not None else "unknown", ended_at=time.time())
            _put(work.store, "provider_calls", item["call_id"], item)
            rows = work.store._all("SELECT state, body FROM executions WHERE user_id = ? AND run_id = ?", work.body["run_id"])
            if rows:
                # 늦은 호출은 업무 상태를 바꾸지 않는다. 이미 발생한 사용량만 감사 기록에 반영한다.
                summary = json.loads(rows[0]["body"])
                summary.update(work.totals())
                _put(work.store, "executions", work.body["run_id"], summary)


def output_limit(default=8192):
    return _CALL.get().body["output_limit"] if _CALL.get() else default


def provider_client(client):
    """공식 SDK는 요청별 설정을 복제한다. 주입한 가짜 클라이언트도 검사할 수 있다."""
    work = current()
    if work:
        work.check()
    timeout = min(work.policy.call_timeout_seconds, work.policy.seconds - (time.monotonic() - work.started)) if work else 30
    return client.with_options(max_retries=0, timeout=max(0.001, timeout)) if hasattr(client, "with_options") else client
