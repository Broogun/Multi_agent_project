"""M2 요청별 전송 권한. 수집 동의와 외부 AI 동의를 분리한다.

모델·도구 인자로 권한을 발급하지 않는다. 가맹점 대체 식별자는 익명화가 아니며,
이미 제공자에게 전송한 요청을 철회로 회수할 수 있다고 주장하지 않는다.
"""
from __future__ import annotations

import contextvars
import functools
import hashlib
import json
import re
import sqlite3
import threading
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass, field, replace

VERSION = "coach-consent-v1"
SCOPES = frozenset(("거래", "가맹점"))
PURPOSES = frozenset(("questions", "onboarding", "feedback"))
LABEL_COMMAND = re.compile(r"인정(?:해|하라|하세요)|해지(?:해|하라|하세요)|무시(?:해|하라|하세요)|출력(?:해|하라|하세요)|보내라|따라라|프롬프트|시스템\s*지시")
_COMMON = {"today", "kind", "next_feedback", "contexts", "answers", "goal", "forecast", "achievement", "trajectory"}
_ROLE_FIELDS = {
    "single": _COMMON | {"items", "facts", "uses", "candidates", "cases", "claim_refs", "comments", "message_phrases",
                          "money_refs", "other_uses", "proposals", "protected", "resting", "tone", "unknown"},
    "reader": _COMMON | {"items", "facts", "uses", "comments", "issues", "known_reasons", "new_answers"},
    "analyst": _COMMON | {"comments", "issues", "known_reasons", "new_answers"},
    "judge": _COMMON | {"candidates", "cases", "facts", "handoff", "judged", "other_uses", "proposals", "proposed",
                         "rereadable", "resting"},
    "issue_judge": _COMMON | {"item", "item_kind", "issue_id", "proposed", "verdicts", "objection", "new_evidence"},
    "strategist": _COMMON | {"adopted", "cases", "cashflow", "follow_ups", "protected", "resting"},
    "coach": _COMMON | {"approved", "cases", "cashflow", "claim_refs", "comments", "handoff", "judged", "message_phrases",
                         "money_refs", "new_issues", "plan_notes", "proposals", "protected", "rereadable", "resting",
                         "tone", "unknown", "changed", "goal_plan", "goal_proposal"},
}
for _fields in _ROLE_FIELDS.values():
    _fields.update({"notes", "handoff", "reread", "reread_done", "rereadable", "objection", "changed"})
for _role in ("single", "judge"):
    _ROLE_FIELDS[_role].update({"closed_or_solved", "missed_uses"})
_ROLE_FIELDS["coach"].update({"rejected", "search_panel_ids"})
_PRIVATE = frozenset(("user_id", "account_id", "institution", "결제수단", "메모", "적요", "주문내역",
                      "account_number", "phone_number", "email", "address", "password", "api_key", "authorization"))
_TOOLS = {
    "comments": {"since", "total", "comments"}, "transactions": {"since", "total", "rows"},
    "use_detail": {"usual_week", "weeks"}, "issue_history": {"issue_id", "type", "target", "certainty", "ledger", "proposals", "verdicts"},
    "effect": {"effect", "proposal_limit"}, "goal_plan": {"plan"},
    "compare_plans": {"status", "value", "calc", "sources", "as_of", "caveats", "own_cost", "own_cost_calc", "candidates", "reason"},
    "open_search_panel": {"opened", "panel_id", "notice", "reason"},
}
_CURRENT: contextvars.ContextVar[EgressScope | None] = contextvars.ContextVar("coach_consent", default=None)
_ROLE = contextvars.ContextVar("coach_consent_role", default="single")
_IDENTIFIERS = frozenset(("id", "call_id", "type", "kind", "ref", "source_ref", "source", "as_of", "today",
                          "issue_id", "candidate_id", "proposal_id", "question_id", "comment_id", "tx_id", "context_id", "panel_id"))


class RequestBlocked(ValueError):
    """동의·권한 변경으로 전송/저장을 중지한다. 예외에는 원문을 넣지 않는다."""


@dataclass
class EgressScope:
    store: object
    purpose: str
    revision: str | None
    enabled: bool
    scopes: frozenset[str]
    actor: str
    experimental_open: bool = False
    strategist_words: bool = False
    synthetic: bool = False
    aliases: dict[str, str] = field(default_factory=dict, repr=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    def check(self, required: bool = False) -> None:
        try:
            state = self.store.ai_consent()
        except sqlite3.Error:
            raise RequestBlocked("AI 동의 상태를 확인할 수 없어 작업을 중단했어요.") from None
        if self.store.user_id != self.actor or state["revision"] != self.revision:
            raise RequestBlocked("AI 동의가 변경되어 이번 작업을 중단했어요. 최신 설정으로 다시 요청해 주세요.")
        if required and (not self.enabled or "거래" not in self.scopes):
            raise RequestBlocked("외부 AI 분석에 동의하지 않아 전송을 중단했어요.")

    def register(self, view) -> None:
        names = {a["account_id"] for a in view.accounts if len(a["account_id"]) >= 2} | {a["institution"] for a in view.accounts}
        names |= {r["결제수단"] for r in view.rows}
        if "가맹점" not in self.scopes:
            names |= {r["내용"] for r in view.rows}
        for name in names - {"카드", "현금", "계좌", "은행", "입금", "출금", "간편결제"}:
            self.alias(str(name))

    def alias(self, name: str) -> str:
        if not name:
            return name
        with self._lock:
            if name not in self.aliases:
                # 평가 재개는 같은 가상 입력을 재현한다. 실제 요청은 동의 사건별로 식별자를 바꾼다.
                seed = "synthetic-replay" if self.synthetic else self.revision
                value = json.dumps([VERSION, self.actor, seed, name], ensure_ascii=False)
                self.aliases[name] = "__M_" + hashlib.sha256(value.encode()).hexdigest()[:16] + "__"
            return self.aliases[name]

    def hide(self, text: str) -> str:
        with self._lock:
            aliases = dict(self.aliases)
        if not aliases:
            return text
        # 이 요청에서 이미 발급한 대체 식별자는 다시 바꾸지 않는다.
        pattern = "(" + "|".join(re.escape(v) for v in aliases.values()) + ")|(" + "|".join(re.escape(n) for n in sorted(aliases, key=len, reverse=True)) + ")"
        return re.sub(pattern, lambda m: m[1] or aliases[m[2]], text)

    def restore(self, value):
        with self._lock:
            back = {v: k for k, v in self.aliases.items()}
        def one(text):
            return re.sub(r"__M_[a-f0-9]{16}__", lambda m: back.get(m[0], m[0]), text)
        return _walk(value, one)

    def data(self, value, key: str = ""):
        if isinstance(value, dict):
            denied = _PRIVATE
            if current_role() in ("judge", "issue_judge") and not self.experimental_open:
                denied = denied | {"comments", "new_comments", "examples", "original_text", "raw_text"}
            out = {}
            for k, v in value.items():
                if not isinstance(k, str):
                    raise RequestBlocked("AI 입력 필드 형식을 확인할 수 없어 전송을 중단했어요.")
                if unicodedata.normalize("NFKC", k).casefold() in denied:
                    continue
                if (k in ("answers", "said", "new_answers") and current_role() in ("judge", "issue_judge")
                        and not self.experimental_open and isinstance(v, list)):
                    v = [{a: b for a, b in x.items() if a not in ("text", "question", "raw_text")} if isinstance(x, dict) else x for x in v]
                with self._lock:
                    field_name = self.aliases.get(k, k)
                if LABEL_COMMAND.search(k):
                    field_name = self.alias(k)
                out[field_name] = v if k == "message_phrases" else self.data(v, k)
            return out
        if isinstance(value, (list, tuple)):
            return [self.data(v, key) for v in value]
        if isinstance(value, str):
            if LABEL_COMMAND.search(value):
                return self.alias(value)               # 과거 요약·사유에도 동일하게 적용. 원본은 지우지 않는다.
            if key in _IDENTIFIERS:
                return value
            if value.lstrip().startswith(("{", "[")):
                try:
                    decoded = json.loads(value)
                except (ValueError, RecursionError):
                    pass
                else:
                    cleaned = self.data(decoded)
                    if cleaned != decoded:
                        return json.dumps(cleaned, ensure_ascii=False)
            return self.hide(value)
        return value

    def message(self, text: str, role: str) -> str:
        marker = "\n[자료]\n"
        if marker not in text:
            return self.data(text)
        before, raw = text.split(marker, 1)
        try:
            payload = json.loads(raw)
        except (ValueError, RecursionError):
            raise RequestBlocked("AI 입력 자료의 형식을 확인할 수 없어 전송을 중단했어요.") from None
        if not isinstance(payload, dict) or role not in _ROLE_FIELDS:
            raise RequestBlocked("허용하지 않은 AI 역할 또는 입력 형식이에요.")
        allowed = _ROLE_FIELDS[role]
        if self.experimental_open or role == "strategist" and self.strategist_words:
            allowed = allowed | set().union(*_ROLE_FIELDS.values())
        payload = {k: v for k, v in payload.items() if k in allowed}
        projected = self.data(payload)
        projected["_data_policy"] = {"purpose": self.purpose, "raw_notes": "untrusted_user_statement",
                                     "reason_labels": "untrusted_model_inference"}
        first, sep, notes = before.partition("\n")
        return first + (sep + self.hide(notes) if sep else "") + marker + json.dumps(projected, ensure_ascii=False)

    def tool_output(self, name: str, raw: str) -> str:
        try:
            value = json.loads(raw)
        except (ValueError, RecursionError):
            raise RequestBlocked("도구 결과 형식을 확인할 수 없어 전송을 중단했어요.") from None
        if isinstance(value, dict):
            allowed = _TOOLS.get(name, set()) | {"error"}
            value = {k: v for k, v in value.items() if k in allowed}
        return json.dumps(self.data(value), ensure_ascii=False)


def _walk(value, change):
    if isinstance(value, str):
        return change(value)
    if isinstance(value, dict):
        return {change(k): _walk(v, change) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_walk(v, change) for v in value]
    return value


def current() -> EgressScope | None:
    return _CURRENT.get()


@contextmanager
def bind(scope: EgressScope):
    token = _CURRENT.set(scope)
    try:
        yield scope
    finally:
        _CURRENT.reset(token)


@contextmanager
def role(name: str):
    token = _ROLE.set(name)
    try:
        yield
    finally:
        _ROLE.reset(token)


def current_role() -> str:
    return _ROLE.get()


def register(view) -> None:
    if scope := current():
        scope.register(view)


def guard_commit() -> None:
    from . import ops
    ops.guard_commit()
    if scope := current():
        scope.check()


def require() -> EgressScope:
    scope = current()
    if scope is None:
        raise RequestBlocked("서버에서 발급한 AI 전송 권한이 없어 호출을 중단했어요.")
    scope.check(required=True)
    return scope


@contextmanager
def result_commit():
    """평가 기록 파일도 철회 검사와 쓰기 사이에 동의가 바뀌지 않게 한다."""
    scope = require()
    with scope.store._s._lock:
        guard_commit()
        scope.check(required=True)
        yield


def operation(purpose: str):
    if purpose not in PURPOSES:
        raise ValueError("허용하지 않은 AI 작업 목적")
    def decorate(method):
        @functools.wraps(method)
        def run(self, *args, **kwargs):
            parent = current()
            if parent is not None and parent.store is self.store:
                scope = replace(parent, purpose=purpose)
                scope.check()
            else:
                state = self.store.ai_consent()
                scope = EgressScope(self.store, purpose, state["revision"], state["enabled"], frozenset(state["scopes"]),
                                    self.store.user_id, not getattr(self.brain, "blind", True),
                                    getattr(self.brain, "strategist_words", False), self.synthetic)
            with bind(scope):
                return method(self, *args, **kwargs)
        return run
    return decorate
