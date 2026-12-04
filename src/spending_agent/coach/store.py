"""저장 (SQLite, 표준 라이브러리).

- 유저마다 나눈다. `Store.user(user_id)` 로만 읽고 쓰므로 다른 유저의 데이터가 섞이지 않는다 (docs/05 §3).
- 시간 여행: `view(cutoff)` 는 그 시점까지 들어온 것만 보여 준다. 거래는 들어온 시각(arrived_at), 코멘트는 쓴 시각으로 본다.
- 코멘트·장부·판정·리포트는 덧붙이기만 한다. 고치거나 지우면 DB 가 막는다 (유저 탈퇴로 지우는 것만 된다).
- 한 번의 피드백은 `transaction()` 안에서 통째로 저장하거나 통째로 취소한다.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

from .consent import SCOPES
from .types import (
    COMMENT_MAX,
    TX_COLUMNS,
    Account,
    Answer,
    Comment,
    Context,
    Goal,
    Issue,
    LedgerEntry,
    Proposal,
    Question,
    Reaction,
    ReasonLabel,
    Report,
    Tx,
    Verdict,
    View,
    check_tx,
    stamp,
    tx_at,
)

PHASES = ("new", "connected", "onboarded", "live")

# 표 이름 → (열, 기본키). 모든 표에 user_id 가 있다
_TABLES: dict[str, tuple[str, str]] = {
    "data_versions": ("generation TEXT NOT NULL, source INTEGER NOT NULL, advice INTEGER NOT NULL, actions INTEGER NOT NULL", "user_id"),
    "users": ("phase TEXT NOT NULL, created_at TEXT NOT NULL", "user_id"),
    "consents": ("scope TEXT NOT NULL, given_at TEXT NOT NULL", "user_id, scope"),
    "ai_consents": ("event_id TEXT NOT NULL, at TEXT NOT NULL, body TEXT NOT NULL", "user_id, event_id"),
    "executions": ("run_id TEXT NOT NULL, state TEXT NOT NULL, body TEXT NOT NULL", "user_id, run_id"),
    "provider_calls": ("call_id TEXT NOT NULL, run_id TEXT NOT NULL, body TEXT NOT NULL", "user_id, call_id"),
    "request_receipts": ("request_id TEXT NOT NULL, action TEXT NOT NULL, body TEXT NOT NULL", "user_id, request_id"),
    "accounts": ("account_id TEXT NOT NULL, at TEXT NOT NULL, body TEXT NOT NULL", "user_id, account_id, at"),
    "transactions": ("tx_id TEXT NOT NULL, arrived_at TEXT NOT NULL, tx_at TEXT NOT NULL, body TEXT NOT NULL",
                     "user_id, tx_id"),
    "transaction_changes": ("event_id TEXT NOT NULL, tx_id TEXT NOT NULL, at TEXT NOT NULL, body TEXT NOT NULL", "user_id, event_id"),
    "comments": ("comment_id TEXT NOT NULL, tx_id TEXT NOT NULL, written_at TEXT NOT NULL, text TEXT NOT NULL",
                 "user_id, comment_id"),
    "labels": ("comment_id TEXT NOT NULL, at TEXT NOT NULL, body TEXT NOT NULL", "user_id, comment_id, at"),
    "contexts": ("context_id TEXT NOT NULL, at TEXT NOT NULL, body TEXT NOT NULL", "user_id, context_id"),
    "questions": ("question_id TEXT NOT NULL, at TEXT NOT NULL, body TEXT NOT NULL", "user_id, question_id"),
    "answers": ("question_id TEXT NOT NULL, at TEXT NOT NULL, body TEXT NOT NULL", "user_id, question_id, at"),
    "goals": ("at TEXT NOT NULL, body TEXT NOT NULL", "user_id, at"),
    "facts": ("at TEXT NOT NULL, body TEXT NOT NULL", "user_id, at"),
    "issues": ("issue_id TEXT NOT NULL, at TEXT NOT NULL, body TEXT NOT NULL", "user_id, issue_id, at"),
    "ledger": ("issue_id TEXT NOT NULL, at TEXT NOT NULL, body TEXT NOT NULL", "user_id, issue_id, at"),
    "verdicts": ("at TEXT NOT NULL, n INTEGER NOT NULL, body TEXT NOT NULL", "user_id, at, n"),
    "proposals": ("proposal_id TEXT NOT NULL, at TEXT NOT NULL, body TEXT NOT NULL", "user_id, proposal_id"),
    "reactions": ("proposal_id TEXT NOT NULL, at TEXT NOT NULL, body TEXT NOT NULL", "user_id, proposal_id, at"),
    "reports": ("at TEXT NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL", "user_id, at"),
    "app_state": ("body TEXT NOT NULL", "user_id"),          # 화면이 이어 가려고 남기는 값 (덮어쓴다). 장부가 아니다
}
APPEND_ONLY = ("ai_consents", "transactions", "transaction_changes", "comments", "labels", "questions", "answers", "issues", "ledger", "verdicts",
               "proposals", "reactions", "reports")


def _schema() -> str:
    out = ["CREATE TABLE IF NOT EXISTS erasing (user_id TEXT PRIMARY KEY);"]
    for name, (cols, key) in _TABLES.items():
        out.append(f"CREATE TABLE IF NOT EXISTS {name} (user_id TEXT NOT NULL, {cols}, PRIMARY KEY ({key}));")
    for name in APPEND_ONLY:
        out.append(f"CREATE TRIGGER IF NOT EXISTS {name}_no_update BEFORE UPDATE ON {name} "
                   f"BEGIN SELECT RAISE(ABORT, '{name} 은(는) 고칠 수 없다'); END;")
        out.append(f"CREATE TRIGGER IF NOT EXISTS {name}_no_delete BEFORE DELETE ON {name} "
                   f"WHEN NOT EXISTS (SELECT 1 FROM erasing WHERE user_id = OLD.user_id) "
                   f"BEGIN SELECT RAISE(ABORT, '{name} 은(는) 지울 수 없다'); END;")
    out.append("CREATE UNIQUE INDEX IF NOT EXISTS one_active_execution ON executions(user_id) WHERE state = 'running';")
    for table in ("consents", "ai_consents", "accounts", "transactions", "transaction_changes", "comments", "answers", "goals", "facts", "reactions"):
        for action in ("INSERT", "UPDATE", "DELETE"):
            user = "OLD.user_id" if action == "DELETE" else "NEW.user_id"
            entry = "OLD" if action == "DELETE" else "NEW"
            affects_action = "0" if table in ("reactions", "comments") else "1"
            if table == "answers":
                affects_action = (f"CASE WHEN EXISTS (SELECT 1 FROM questions WHERE user_id = {user} AND question_id = {entry}.question_id "
                                  "AND (json_extract(body, '$.kind') = 'goal' OR json_extract(body, '$.target') = '지키고 싶은 지출')) THEN 1 ELSE 0 END")
            out.append(f"CREATE TRIGGER IF NOT EXISTS {table}_input_{action.lower()} AFTER {action} ON {table} "
                       f"BEGIN UPDATE data_versions SET source = source + 1, advice = advice + {0 if table == 'reactions' else 1}, actions = actions + {affects_action} WHERE user_id = {user}; END;")
    return "\n".join(out)


def _dump(x) -> str:
    return json.dumps(x, ensure_ascii=False, sort_keys=True)


def _code_follow_ups(report: Report) -> list[dict]:
    """저장된 리포트의 이행 판정. 판단 구간이 스스로 정한 조건에서는 계산 코드의 것을 쓴다."""
    return (report["meta"].get("code") or {}).get("follow_ups", report["follow_ups"])


class Store:
    """path 를 주지 않으면 메모리에만 둔다 (테스트용). 실제 파일은 data/ 아래에 둔다 (git 제외)."""

    def __init__(self, path: str | Path = ":memory:"):
        self.db = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)      # 트랜잭션은 transaction() 으로 직접 다룬다
        self.db.row_factory = sqlite3.Row
        self.db.executescript(_schema())
        self._depth = 0
        self._lock = threading.RLock()

    def user(self, user_id: str) -> UserStore:
        if not isinstance(user_id, str) or not user_id.strip():
            raise ValueError("user_id 가 비었다")
        return UserStore(self, user_id)

    def close(self) -> None:
        with self._lock:
            self.db.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """안에서 오류가 나면 통째로 취소한다. 겹쳐 써도 바깥 것 하나로 묶인다."""
        with self._lock, self._transaction():
            yield

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        if self._depth:
            yield
            return
        self.db.execute("BEGIN IMMEDIATE")
        self._depth = 1
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        else:
            self.db.execute("COMMIT")
        finally:
            self._depth = 0


class UserStore:
    """유저 한 명의 저장소. 모든 질의에 user_id 가 붙는다."""

    def __init__(self, store: Store, user_id: str):
        self._s, self.user_id = store, user_id
        with store.transaction():
            store.db.execute("INSERT OR IGNORE INTO data_versions (user_id, generation, source, advice, actions) VALUES (?, ?, 0, 0, 0)", (user_id, uuid.uuid4().hex))
            self._generation = self.source_version()["generation"]

    def source_version(self) -> dict | None:
        rows = self._all("SELECT generation, source, advice, actions FROM data_versions WHERE user_id = ?")
        return dict(rows[0]) if rows else None

    def assert_generation(self) -> None:
        from .lifecycle import DataChanged
        current = self.source_version()
        if current is None or current["generation"] != self._generation:
            raise DataChanged("삭제되거나 다시 연결된 저장소에는 이전 작업을 저장할 수 없어요.")

    def _write(self, sql, args):
        with self._s.transaction():
            self.assert_generation()
            return self._s.db.execute(sql, args)

    # ------------------------------------------------------------ 안쪽
    def _all(self, sql: str, *args) -> list[sqlite3.Row]:
        with self._s._lock:
            if hasattr(self, "_generation") and "FROM data_versions" not in sql:
                row = self._s.db.execute("SELECT generation FROM data_versions WHERE user_id = ?", (self.user_id,)).fetchone()
                if row and row["generation"] != self._generation:
                    from .lifecycle import DataChanged
                    raise DataChanged("다시 연결한 데이터는 이전 작업에서 읽을 수 없어요.")
            return self._s.db.execute(sql, (self.user_id, *args)).fetchall()

    def _insert(self, table: str, **cols) -> None:
        names = ", ".join(["user_id", *cols])
        marks = ", ".join("?" * (len(cols) + 1))
        self._write(f"INSERT INTO {table} ({names}) VALUES ({marks})", (self.user_id, *cols.values()))

    def _bodies(self, table: str, cutoff: str, order: str = "at, rowid") -> list[dict]:
        rows = self._all(f"SELECT body FROM {table} WHERE user_id = ? AND at <= ? ORDER BY {order}", cutoff)
        return [json.loads(r["body"]) for r in rows]

    def _count(self, table: str) -> int:
        return self._all(f"SELECT COUNT(*) AS n FROM {table} WHERE user_id = ?")[0]["n"]

    def next_id(self, table: str, prefix: str) -> str:
        """유저 안에서 1부터 센다. 머리(issues)는 확정으로 바뀔 때 줄이 늘므로 서로 다른 ID 수로 센다."""
        key = {"issues": "issue_id"}.get(table)
        n = (self._all(f"SELECT COUNT(DISTINCT {key}) AS n FROM {table} WHERE user_id = ?")[0]["n"] if key
             else self._count(table))
        return f"{prefix}{n + 1}"

    @contextmanager
    def transaction(self):
        with self._s.transaction():
            self.assert_generation()
            yield

    # ------------------------------------------------------------ 진행 단계
    @property
    def phase(self) -> str:
        r = self._all("SELECT phase FROM users WHERE user_id = ?")
        return r[0]["phase"] if r else "new"

    def set_phase(self, phase: str, at: str) -> None:
        if phase not in PHASES:
            raise ValueError(f"모르는 단계 {phase}")
        self._write("INSERT INTO users (user_id, phase, created_at) VALUES (?, ?, ?) "
                           "ON CONFLICT (user_id) DO UPDATE SET phase = excluded.phase",
                           (self.user_id, phase, stamp(at)))

    # ------------------------------------------------------------ 동의·계좌·거래
    def add_consents(self, scopes: Iterable[str], at: str) -> None:
        for scope in scopes:
            self._write("INSERT OR IGNORE INTO consents (user_id, scope, given_at) VALUES (?, ?, ?)",
                               (self.user_id, scope, stamp(at)))

    def consents(self) -> set[str]:
        return {r["scope"] for r in self._all("SELECT scope FROM consents WHERE user_id = ?")}

    def ai_consent(self) -> dict:
        """외부 AI 동의의 최신 사건. 과거 시점 보기로 철회를 되돌리지 않는다."""
        with self._s._lock:
            rows = self._all("SELECT body FROM ai_consents WHERE user_id = ? ORDER BY rowid DESC LIMIT 1")
            return json.loads(rows[0]["body"]) if rows else {"enabled": False, "scopes": [], "revision": None, "at": None}

    def set_ai_consent(self, enabled: bool, scopes: Iterable[str], at: str) -> dict:
        scopes = set(scopes)
        if not isinstance(enabled, bool) or scopes - SCOPES:
            raise ValueError("외부 AI 동의 범위가 잘못됐어요")
        with self.transaction():
            if enabled and ("거래" not in scopes or not scopes <= self.consents()):
                raise ValueError("수집에 동의한 거래 범위 안에서 AI 분석을 허용해 주세요")
            event = {"enabled": enabled, "scopes": sorted(scopes) if enabled else [],
                     "revision": uuid.uuid4().hex, "at": stamp(at)}
            self._insert("ai_consents", event_id=event["revision"], at=event["at"], body=_dump(event))
            return event

    def put_account(self, a: Account) -> None:
        """계좌와 그 시점의 잔액. 시점마다 쌓아서 나중 잔액이 앞 시점 보기에 새지 않게 한다."""
        self._write("INSERT OR REPLACE INTO accounts (user_id, account_id, at, body) VALUES (?, ?, ?, ?)",
                           (self.user_id, a["account_id"], stamp(a["as_of"]), _dump(a)))

    def add_rows(self, rows: Iterable[dict], arrived_at: str) -> int:
        """새로 들어온 거래를 넣고 넣은 수를 돌려준다. 같은 거래를 또 받으면 무시하고, 내용이 다르면 막는다.
        아직 일어나지 않은 거래는 들어올 수 없으므로 들어온 시각은 거래 시각보다 앞설 수 없다."""
        arrived, n = stamp(arrived_at), 0
        for raw in rows:
            row = check_tx({**raw, "메모": ""})           # 메모는 코멘트로만 채운다
            old = self._all("SELECT body FROM transactions WHERE user_id = ? AND tx_id = ?", row["거래ID"])
            if old:
                if json.loads(old[0]["body"]) != row:
                    raise ValueError(f"{row['거래ID']}: 이미 들어온 거래와 내용이 다르다")
                continue
            at = tx_at(row)
            self._insert("transactions", tx_id=row["거래ID"], arrived_at=max(arrived, at), tx_at=at, body=_dump(row))
            n += 1
        return n

    def change_transaction(self, event_id: str, tx_id: str, replacement: dict | None, at: str) -> bool:
        """정정/잘못 수집한 행 무효화. 원본은 남기고 관측 시점 이후의 보기만 바꾼다. 환불은 별도 양수 지출이다."""
        if not isinstance(event_id, str) or not event_id.strip() or len(event_id) > 100:
            raise ValueError("정정 사건 식별자가 필요해요")
        at = stamp(at)
        row = check_tx({**replacement, "메모": ""}) if replacement is not None else None
        if row is not None and (row["거래ID"] != tx_id or tx_at(row) > at):
            raise ValueError("같은 거래 식별자의 이미 발생한 거래만 정정할 수 있어요")
        body = {"event_id": event_id, "tx_id": tx_id, "at": at, "replacement": row}
        with self.transaction():
            old = self._all("SELECT body FROM transaction_changes WHERE user_id = ? AND event_id = ?", event_id)
            if old:
                if json.loads(old[0]["body"]) != body:
                    raise ValueError("이미 사용한 정정 사건의 내용이 달라요")
                return False
            base = self._all("SELECT arrived_at FROM transactions WHERE user_id = ? AND tx_id = ?", tx_id)
            last = self._all("SELECT at FROM transaction_changes WHERE user_id = ? AND tx_id = ? ORDER BY at DESC, rowid DESC LIMIT 1", tx_id)
            if not base or at < base[0]["arrived_at"] or last and at < last[0]["at"]:
                raise ValueError("수집 시점과 마지막 정정보다 앞서 정정할 수 없어요")
            self._insert("transaction_changes", event_id=event_id, tx_id=tx_id, at=at, body=_dump(body))
            return True

    # ------------------------------------------------------------ 코멘트
    def add_comment(self, tx_id: str, text: str, at: str) -> Comment:
        """거래 하나에 한 줄. 다시 쓰면 새 줄로 쌓이고 마지막 것이 보인다."""
        at, text = stamp(at), " ".join(text.split())
        if not text:
            raise ValueError("코멘트가 비었다")
        if len(text) > COMMENT_MAX:
            raise ValueError(f"코멘트는 {COMMENT_MAX}자까지다")
        tx = self._all("SELECT arrived_at FROM transactions WHERE user_id = ? AND tx_id = ?", tx_id)
        if not tx or tx[0]["arrived_at"] > at:
            raise ValueError(f"{tx_id}: 아직 들어오지 않은 거래다")
        changes = self._all("SELECT body FROM transaction_changes WHERE user_id = ? AND tx_id = ? AND at <= ? ORDER BY at DESC, rowid DESC LIMIT 1", tx_id, at)
        if changes and json.loads(changes[0]["body"])["replacement"] is None:
            raise ValueError("무효화된 거래에는 코멘트를 추가할 수 없어요")
        c: Comment = {"comment_id": self.next_id("comments", "C"), "tx_id": tx_id, "written_at": at, "text": text}
        self._insert("comments", comment_id=c["comment_id"], tx_id=tx_id, written_at=at, text=text)
        return c

    def comments(self, cutoff: str, after: str | None = None) -> list[Comment]:
        """cutoff 까지 쓴 코멘트 (after 뒤에 쓴 것만 볼 수도 있다)."""
        rows = self._all("SELECT comment_id, tx_id, written_at, text FROM comments WHERE user_id = ? AND written_at <= ? "
                         "AND written_at > ? ORDER BY written_at, rowid", cutoff, after or "")
        return [Comment(**dict(r)) for r in rows]

    def add_labels(self, labels: Iterable[ReasonLabel], at: str) -> None:
        for x in labels:
            self._insert("labels", comment_id=x["comment_id"], at=stamp(at), body=_dump(x))

    # ------------------------------------------------------------ 맥락·질문·목표·사실표
    def add_context(self, c: Context) -> None:
        self._insert("contexts", context_id=c["context_id"], at=c["created_at"], body=_dump(c))

    def add_question(self, q: Question) -> None:
        self._insert("questions", question_id=q["question_id"], at=q["asked_at"], body=_dump(q))

    def question(self, question_id: str) -> Question | None:
        r = self._all("SELECT body FROM questions WHERE user_id = ? AND question_id = ?", question_id)
        return json.loads(r[0]["body"]) if r else None

    def questions(self, cutoff: str = "9999") -> list[Question]:
        return self._bodies("questions", cutoff)

    def add_answer(self, a: Answer) -> None:
        self._insert("answers", question_id=a["question_id"], at=a["answered_at"], body=_dump(a))

    def answers(self, cutoff: str = "9999") -> list[Answer]:
        return self._bodies("answers", cutoff)

    def add_goal(self, g: Goal) -> None:
        self._insert("goals", at=g["created_at"], body=_dump(g))

    def add_facts(self, facts: dict, at: str) -> None:
        self._insert("facts", at=stamp(at), body=_dump(facts))

    # ------------------------------------------------------------ 쟁점·판정·제안·리포트
    def add_issue(self, i: Issue, at: str) -> None:
        """쟁점 머리. 잠정 → 확정이 되면 같은 ID 로 한 줄 더 쌓는다."""
        self._insert("issues", issue_id=i["issue_id"], at=stamp(at), body=_dump(i))

    def add_ledger(self, entries: Iterable[LedgerEntry]) -> None:
        for e in entries:
            self._insert("ledger", issue_id=e["issue_id"], at=e["feedback_at"], body=_dump(e))

    def add_verdicts(self, verdicts: Iterable[Verdict], at: str) -> None:
        for n, v in enumerate(verdicts):
            self._insert("verdicts", at=stamp(at), n=n, body=_dump(v))

    def add_proposal(self, p: Proposal) -> None:
        self._insert("proposals", proposal_id=p["proposal_id"], at=p["proposed_at"], body=_dump(p))

    def add_reaction(self, r: Reaction) -> None:
        self._insert("reactions", proposal_id=r["proposal_id"], at=r["reacted_at"], body=_dump(r))

    def add_report(self, r: Report) -> None:
        self._insert("reports", at=r["feedback_at"], kind=r["kind"], body=_dump(r))

    def reports(self, cutoff: str = "9999") -> list[Report]:
        return self._bodies("reports", cutoff)

    def verdicts(self, cutoff: str = "9999") -> list[Verdict]:
        return self._bodies("verdicts", cutoff, order="at, n")

    # ------------------------------------------------------------ 시점 보기·탈퇴
    def view(self, cutoff: str) -> View:
        cutoff = stamp(cutoff)
        changes = {x["tx_id"]: x for x in self._bodies("transaction_changes", cutoff)}
        all_comments = self.comments(cutoff)
        comments = [c for c in all_comments if c["tx_id"] not in changes or
                    changes[c["tx_id"]]["replacement"] is not None and c["written_at"] > changes[c["tx_id"]]["at"]]
        memo = {c["tx_id"]: c["text"] for c in comments}
        rows = self._all("SELECT body FROM transactions WHERE user_id = ? AND arrived_at <= ? ORDER BY tx_at, rowid", cutoff)
        txs: list[Tx] = []
        for r in rows:
            t = json.loads(r["body"])
            if change := changes.get(t["거래ID"]):
                t = change["replacement"]
                if t is None:
                    continue
            txs.append({k: memo.get(t["거래ID"], "") if k == "메모" else t[k] for k in TX_COLUMNS})     # type: ignore[misc]
        txs.sort(key=lambda t: (t["날짜"], t["시간"]))
        active_comments = {c["comment_id"] for c in comments}
        retired_comments = {c["comment_id"] for c in all_comments} - active_comments
        labels = {x["comment_id"]: x for x in self._bodies("labels", cutoff) if x["comment_id"] in active_comments}
        qs = {q["question_id"]: q for q in self.questions(cutoff)}
        last = {a["question_id"]: a for a in self.answers(cutoff)}  # 다시 답하면 마지막 것
        issues: dict[str, Issue] = {i["issue_id"]: i for i in self._bodies("issues", cutoff)}
        goals, facts = self._bodies("goals", cutoff), self._bodies("facts", cutoff)
        accounts: dict[str, Account] = {a["account_id"]: a for a in self._bodies("accounts", cutoff)}   # 마지막 잔액
        return View(
            cutoff=cutoff, rows=tuple(txs), accounts=tuple(accounts.values()), comments=tuple(comments), labels=labels,
            contexts=tuple({(c["source"], c["ref"]) if c["source"] in ("fixed", "answer") else c["context_id"]: c
                            for c in self._bodies("contexts", cutoff) if c["source"] != "comment" or c["ref"] not in retired_comments}.values()),
            answers=tuple((qs[k], a) for k, a in last.items() if k in qs),
            goal=goals[-1] if goals else None, facts=facts[-1] if facts else None, issues=tuple(issues.values()),
            ledger=tuple(self._bodies("ledger", cutoff)), proposals=tuple(self._bodies("proposals", cutoff)),
            reactions=tuple(self._bodies("reactions", cutoff)),
            verdicts=tuple((r["at"], json.loads(r["body"])) for r in self._all(
                "SELECT at, body FROM verdicts WHERE user_id = ? AND at <= ? ORDER BY at, n", cutoff)),
            broken=tuple((r["feedback_at"], tuple(sorted({f["issue_id"] for f in _code_follow_ups(r) if f["state"] == "안 지킴"})))
                         for r in self._bodies("reports", cutoff)))

    def save_app_state(self, body: dict) -> None:
        """화면 세션의 시계·날짜 같은 이어 가기용 값. 한 줄을 덮어쓴다."""
        self._write("INSERT INTO app_state (user_id, body) VALUES (?, ?) "
                           "ON CONFLICT (user_id) DO UPDATE SET body = excluded.body", (self.user_id, _dump(body)))

    def app_state(self) -> dict | None:
        r = self._all("SELECT body FROM app_state WHERE user_id = ?")
        return json.loads(r[0]["body"]) if r else None

    def latest_at(self) -> str:
        """이 유저의 기록 중 가장 늦은 시각. 시계를 이어 갈 때 이보다 앞서지 않게 한다."""
        parts = " UNION ALL ".join(f"SELECT MAX({col}) AS t FROM {t} WHERE user_id = :u" for t, col in (
            ("transactions", "arrived_at"), ("transaction_changes", "at"), ("comments", "written_at"), ("answers", "at"), ("goals", "at"),
            ("reactions", "at"), ("reports", "at"), ("questions", "at"), ("labels", "at")))
        r = self._s.db.execute(f"SELECT MAX(t) AS t FROM ({parts})", {"u": self.user_id}).fetchone()
        return r["t"] or ""

    def close(self) -> None:
        self._s.close()

    def erase(self) -> None:
        """탈퇴: 이 유저의 것을 모두 지운다."""
        with self._s.transaction():
            self.assert_generation()
            self._s.db.execute("INSERT OR IGNORE INTO erasing (user_id) VALUES (?)", (self.user_id,))
            for name in _TABLES:
                self._s.db.execute(f"DELETE FROM {name} WHERE user_id = ?", (self.user_id,))
            self._s.db.execute("DELETE FROM erasing WHERE user_id = ?", (self.user_id,))

