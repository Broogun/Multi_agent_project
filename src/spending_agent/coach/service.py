"""실행 흐름 (docs/12 §3.2). 화면과 평가가 같은 것을 부른다.

    connect → questions / answer … → onboarding → set_goal → (add_day · comment) … → weekly / monthly → react

- 숫자와 상태는 계산 코드(Engine), 판단은 판단 구간(Brain), 저장은 Store 가 맡는다. 여기서는 순서만 정한다.
- 코멘트를 받을 때는 판단 구간을 부르지 않는다. 피드백 때 한 번에 읽는다.
- 피드백은 계산과 판단을 먼저 끝내고 마지막에 한 번에 저장한다. 중간에 오류가 나면 아무것도 남지 않는다.
- 같은 시점의 피드백을 다시 부르면 저장된 리포트를 그대로 돌려준다.
- 이미 나간 리포트보다 앞선 시각의 입력은 받지 않는다. 그 리포트가 본 세계가 나중에 바뀌면 안 되기 때문이다.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
from collections.abc import Callable, Iterable

from . import claims, consent, lifecycle, money, ops, proposal_limits, provenance, schedule
from .brains import Brain, Draft, gates
from .engine import Engine
from .engine import questions as qs
from .engine.candidates import REPEAT_MIN
from .store import Store
from .types import (
    ANSWER_MAX,
    DECISIONS,
    Account,
    Answer,
    Board,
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
    View,
    stamp,
)

REQUIRED_CONSENTS = {"거래"}
CONSENTS = {"거래", "가맹점", "적요", "주문내역"}      # 거래 말고는 별도 동의
UNKNOWN = "모르겠어요"                                  # 어느 질문에나 고를 수 있다
MAX_CONFIRM = 7
MAX_REASON = 5                                          # 온보딩 질문 한도 8 = 이유 5 + 목표 2 + 예비 1 (docs/11 §5.2)
KEEP, MAX_KEEP = "지키고 싶은 지출", 6                   # 보기로 보일 용도 수
NOT_KEEP = {"식사", "배달", "생필품", "편의점"}          # 줄일 수 없는 생활비이거나 줄일 후보라서, 지키고 싶은 것으로 묻지 않는다
KEEP_LABEL = {"외식": "외식·약속"}                      # 낱말에 '외식'이 들어 있어 제안 금지 판정에도 걸린다
FIXED = (("생활", "평소 생활을 알려 주세요. (직장·학교, 출퇴근·통학, 근무 시간 등)"),
         (KEEP, "줄이고 싶지 않은 소비가 있나요?"),
         ("고민", "요즘 돈 때문에 가장 신경 쓰이는 것은 무엇인가요?"))
GOAL = (("목표", "무엇을 위해, 얼마를, 언제까지 모으고 싶으세요?"),
        ("목표 조정", "금액이나 시점을 바꿀 여지가 있나요?"))
CONFIRM = ["맞아요", "아니에요"]


class FlowError(RuntimeError):
    """순서가 맞지 않거나 받을 수 없는 입력."""


class CoachService:
    """유저 한 명의 흐름."""

    def __init__(self, store: Store, user_id: str, engine: Engine, brain: Brain, ask_goal: bool = True,
                 ask_worry: bool = True, group_food: bool = False, goal_hint: bool = False, synthetic: bool = False,
                 execution_policy: ops.Policy | None = None):
        self.store, self.engine, self.brain = store.user(user_id), engine, brain
        self.ask_goal = ask_goal                              # 아니면 목표 질문 없이 목표 화면에서 직접 정한다
        self.synthetic = synthetic                            # 가상 평가 실행기만 사용. HTTP·모델 인자로 받지 않는다
        self.execution_policy = execution_policy or ops.Policy.environment()
        ops.recover(self.store)
        self.goal_hint = goal_hint                            # 목표 질문이 없어도 판단기가 낸 목표안을 쓴다 (시연용 예시. 실제 판단기는 근거가 없어 쓰지 않는다)
        self.ask_worry, self.group_food = ask_worry, group_food     # 고민 질문을 빼고, 식사·배달·외식을 '식비' 하나로 묻는다
        self.last_search_panels: list[dict] = []            # UI 직행 검색 창 이벤트 (docs/06: DB 에 저장하지 않는다)

    # ================================================================ 온보딩
    def set_ai_consent(self, enabled: bool, scopes: Iterable[str], at: str) -> dict:
        """외부 AI 동의. 수집 동의와 별도이며 버전은 최신 사건을 기준으로 한다."""
        return self.store.set_ai_consent(enabled, scopes, at)

    def _ai_disabled(self) -> bool:
        scope = consent.current()
        return hasattr(self.brain, "llm") and scope is not None and not scope.enabled

    def connect(self, consents: Iterable[str], accounts: Iterable[Account], rows: Iterable[dict], at: str) -> dict:
        """동의를 저장하고 계좌와 지난 내역을 넣는다 → 사실표."""
        at, scopes, rows = stamp(at), set(consents), list(rows)
        self._need("new")
        if not REQUIRED_CONSENTS <= scopes:
            raise FlowError(f"동의가 필요하다: {', '.join(sorted(REQUIRED_CONSENTS - scopes))}")
        if scopes - CONSENTS:
            raise FlowError(f"모르는 동의 항목: {', '.join(sorted(scopes - CONSENTS))}")
        with self.store.transaction():
            self.store.add_consents(scopes, at)
            for a in accounts:
                self.store.put_account(a)
            self.store.add_rows(rows, at)
            view = self.store.view(at)
            if len(view.rows) != len(rows):
                raise FlowError("연결 시점 뒤의 거래나 겹치는 거래가 있다")
            facts = self.engine.facts(view)
            self.store.add_facts(facts, at)
            self.store.set_phase("connected", at)
        return facts

    @consent.operation("questions")
    @ops.operation("questions")
    def questions(self, at: str) -> list[Question]:
        """지금 답할 온보딩 질문. 고정 → 이유 → 확인 → 목표 순서이고, 다 답했으면 빈 목록."""
        at = stamp(at)
        self._need("connected")
        answered = {a["question_id"] for a in self.store.answers(at)}
        have: dict[str, list[Question]] = {}
        for q in self.store.questions(at):
            have.setdefault("spare" if q["kind"] == "reason" and len(have.get("reason", [])) >= MAX_REASON else q["kind"], []).append(q)
        makers: dict[str, Callable[[], list[dict]]] = {
            "fixed": lambda: self._fixed_questions(at),
            "reason": lambda: self._reason_questions(at),
            "spare": lambda: self._spare_question(at),
            "confirm": lambda: [{**s, "options": CONFIRM} for s in self._confirm_statements(at)],
            "goal": lambda: [{"target": t, "text": x} for t, x in GOAL] if self.ask_goal else [],
        }
        kinds = list(makers)
        for i, kind in enumerate(kinds):
            if kind not in have:
                if any(k in have for k in kinds[i + 1:]):
                    continue                             # 이 단계는 물을 것이 없어서 지나갔다
                drafts = makers[kind]()
                with self.store.transaction():
                    consent.guard_commit()
                    have[kind] = [self._add_question("reason" if kind == "spare" else kind, d, at) for d in drafts]
            if (left := [q for q in have[kind] if q["question_id"] not in answered]):
                return left
        return []

    def _fixed_questions(self, at: str) -> list[dict]:
        """고정 질문. '지키고 싶은 지출'은 거래 내역에서 금액이 큰 용도를 보기로 준다 (계산 코드가 고른다, LLM 없음)."""
        picks = self.engine.pick_questions(self.store.view(at), 99)
        uses = [KEEP_LABEL.get(i["target"], i["target"]) for i in picks if i["target"] not in NOT_KEEP][:MAX_KEEP]
        return [{"target": t, "text": x, **({"options": uses, "multi": True} if t == KEEP and uses else {})}
                for t, x in FIXED if self.ask_worry or t != "고민"]

    def reason_items(self, view: View, limit: int) -> list[dict]:
        """이유를 물을 항목. 식비 묶음을 켰으면 식사·배달·외식이 하나로 나온다."""
        if not self.group_food:
            return self.engine.pick_questions(view, limit)
        return qs.group(self.engine.pick_questions(view, 99))[:limit]

    def _reason_questions(self, at: str) -> list[dict]:
        view = self.store.view(at)
        consent.register(view)
        items = self.reason_items(view, MAX_REASON)[:MAX_REASON]
        return gates.clean_questions(items, [] if self._ai_disabled() else self.brain.question_options(view, items)) if items else []

    def _spare_question(self, at: str) -> list[dict]:
        """예비 질문 1개: 이유 질문 중 '모르겠어요'가 있으면 그다음으로 큰 용도를 하나 더 묻는다."""
        view = self.store.view(at)
        consent.register(view)
        reasons = [(q, a) for q, a in view.answers if q["kind"] == "reason"]
        if len(reasons) < MAX_REASON or not any(a["choices"] == [UNKNOWN] for _, a in reasons):
            return []
        asked = {q["target"] for q, _ in reasons}
        items = [i for i in self.reason_items(view, MAX_REASON + 1) if i["target"] not in asked][:1]
        return gates.clean_questions(items, [] if self._ai_disabled() else self.brain.question_options(view, items)) if items else []

    def _confirm_statements(self, at: str) -> list[dict]:
        """"이렇게 이해했어요" 문장. 숫자가 사실표에 없거나 추세를 말하는 문장은 뺀다."""
        view = self.store.view(at)
        consent.register(view)
        if self._ai_disabled():
            return []
        return gates.clean_statements(self.brain.confirm_statements(view), view)[:MAX_CONFIRM]

    def _add_question(self, kind: str, d: dict, at: str) -> Question:
        if kind in ("reason", "weekly"):
            target = str(d["target"]) if kind == "reason" else claims.question_target(str(d["target"]), self.store.view(at))
            d = {**d, "target": target, "text": claims.question_text(target), "options": claims.options(list(d.get("options") or []))}
        q: Question = {"question_id": self.store.next_id("questions", "Q"), "kind": kind,       # type: ignore[typeddict-item]
                       "target": str(d["target"]), "text": str(d["text"]), "options": list(d.get("options") or []),
                       "multi": bool(d.get("multi", False)), "asked_at": at}
        self.store.add_question(q)
        return q

    def answer(self, question_id: str, at: str, choices: Iterable[str] = (), text: str = "") -> Answer:
        """질문의 답. 이유·생활·주간 답은 생활 맥락(확정)이 된다."""
        if not isinstance(text, str) or len(text) > ANSWER_MAX:
            raise ValueError(f"답변은 {ANSWER_MAX}자까지다")
        at, choices, text = self._fresh(at), list(choices), " ".join(text.split())
        q = self.store.question(question_id)
        if q is None or q["asked_at"] > at:
            raise FlowError(f"묻지 않은 질문이다: {question_id}")
        if not choices and not text:
            raise FlowError("답이 비었다")
        if UNKNOWN in choices and len(choices) > 1:
            raise FlowError(f"'{UNKNOWN}'는 다른 보기와 함께 고를 수 없다")
        if (odd := [c for c in choices if c not in (*q["options"], UNKNOWN)]):
            raise FlowError(f"보기에 없는 답: {', '.join(odd)}")
        if len(choices) > 1 and not q["multi"]:
            raise FlowError("하나만 고르는 질문이다")
        a: Answer = {"question_id": question_id, "choices": choices, "text": text, "answered_at": at}
        with self.store.transaction():
            self.store.add_answer(a)
            said = ", ".join([c for c in choices if c != UNKNOWN] + ([text] if text else []))
            if said and q["kind"] in ("fixed", "reason", "weekly"):
                self._add_context({"text": f"{q['target']}: {said}", "start": at[:10], "end": None, "ref": question_id},
                                  "fixed" if q["kind"] == "fixed" else "answer", "확정", at)
        return a

    @consent.operation("onboarding")
    @ops.operation("onboarding")
    def onboarding(self, at: str) -> Report:
        """보고서(사실 / 잠정 쟁점 / 모르는 것)와 목표안."""
        at = stamp(at)
        if self.store.phase != "new" and (done := next((r for r in self.store.reports() if r["kind"] == "onboarding"), None)):
            lifecycle.require_report(self, done)
            return done
        self._need("connected")
        if self.questions(at):
            raise FlowError("아직 답하지 않은 온보딩 질문이 있다")
        view = self.store.view(at)
        patterns = self.engine.patterns(view)
        board = Board(kind="onboarding", view=view, next_feedback=schedule.next_feedback(_day(at)).isoformat(),
                      patterns=patterns, candidates=self.engine.candidates(view, patterns), unknown=self.engine.unknown(view))
        draft = self._judge(self.brain.onboarding, board)
        return self._save(board, draft, [], phase="onboarded")

    def set_goal(self, name: str, amount: int, deadline: str, current_saved: int, at: str) -> Goal:
        """목표 생성 버튼. 유저가 목표안을 확인·수정한 값이다. 운영 중에 다시 정할 수도 있다."""
        at = self._fresh(at)
        self._need("onboarded", "live")
        dt.date.fromisoformat(deadline)
        if not all(isinstance(x, int) and not isinstance(x, bool) for x in (amount, current_saved)):
            raise FlowError("금액은 정수여야 한다")
        if not 0 <= current_saved < amount or deadline <= at[:10] or not name.strip():
            raise FlowError("목표 이름·금액·시점이 맞지 않는다")
        g: Goal = {"name": name.strip(), "amount": amount, "deadline": deadline, "current_saved": current_saved,
                   "monthly_target": None, "created_at": at}
        g["monthly_target"] = self.engine.monthly_target(g, at[:10])
        with self.store.transaction():
            self.store.add_goal(g)
            self.store.set_phase("live", at)
        return g

    # ================================================================ 매일
    def add_day(self, rows: Iterable[dict], at: str) -> int:
        """새 거래를 넣는다. 같은 거래를 또 받으면 무시한다."""
        self._need("connected", "onboarded", "live")
        at = self._fresh(at)
        with self.store.transaction():
            return self.store.add_rows(rows, at)

    def comment(self, tx_id: str, text: str, at: str) -> Comment:
        """코멘트를 저장만 한다. 판단 구간을 부르지 않는다."""
        self._need("live")
        return self.store.add_comment(tx_id, text, self._fresh(at))

    def amend_transaction(self, event_id: str, tx_id: str, replacement: dict | None, at: str) -> bool:
        """정정/수집 행 무효화용 서버 진입점. 모델 도구로 제공하지 않는다."""
        at = self._fresh(at)
        with self.store.transaction():
            changed = self.store.change_transaction(event_id, tx_id, replacement, at)
            if changed:
                view = self.store.view(at)
                period = (view.facts or {}).get("period")
                if period:
                    anchor = dt.date.fromisoformat(period["to"]) + dt.timedelta(days=1)
                    baseline = dataclasses.replace(view, cutoff=stamp(anchor), rows=tuple(r for r in view.rows if r["날짜"] < anchor.isoformat()))
                    facts = self.engine.facts(baseline)
                    self.store._write("INSERT INTO facts (user_id, at, body) VALUES (?, ?, ?) ON CONFLICT (user_id, at) DO UPDATE SET body = excluded.body",
                                      (self.store.user_id, at, json.dumps(facts, ensure_ascii=False, sort_keys=True)))
            return changed

    def report_status(self, report: Report) -> dict:
        return lifecycle.report_status(self, report)

    def proposal_current(self, proposal_id: str) -> bool:
        report = next((r for r in self.store.reports() if any(p["proposal_id"] == proposal_id for p in r["proposals"])), None)
        return bool(report and lifecycle.proposal_current(self, report))

    def current_forecast(self, at: str) -> dict | None:
        with lifecycle.operation(self) as basis:
            value = self.engine.forecast(self.store.view(stamp(at)))
            basis.check()
            return value

    def react(self, proposal_id: str, decision: str, at: str) -> Reaction:
        at = self._fresh(at)
        p = next((x for x in self.store.view(at).proposals if x["proposal_id"] == proposal_id), None)
        if p is None:
            raise FlowError(f"모르는 제안이다: {proposal_id}")
        if decision not in DECISIONS:
            raise FlowError(f"{', '.join(DECISIONS)} 중 하나여야 한다")
        if decision == "수락":
            view = self.store.view(at)
            mine = [x for x in view.reactions if x["proposal_id"] == proposal_id]
            if mine and mine[-1]["decision"] == "수락":
                return mine[-1]                                            # 이미 수락했다. 다시 눌러 기준일을 새로 잡지 못하게 한다
            if any(x["decision"] == "수락" for x in mine):                 # 수락했다가 바꾼 제안: 수락을 그대로 뒀다면 지켰을지 본다
                kept = dataclasses.replace(view, reactions=tuple(x for x in view.reactions if x["proposal_id"] != proposal_id or x["decision"] == "수락"))
                if any(f["proposal_id"] == proposal_id and f["state"] == "안 지킴" for f in self.engine.follow_ups(kept)):
                    raise FlowError("지키지 못한 제안은 다시 수락할 수 없다")
            if not self.proposal_current(proposal_id) or p["action"] in gates.CUTS and gates.is_protected(p["target"], gates.protected_text(view)):
                raise FlowError("자료·설정이 달라진 제안은 다음 점검에서 다시 확인한 뒤 수락해 주세요")
        r: Reaction = {"proposal_id": proposal_id, "decision": decision, "reacted_at": at}
        self.store.add_reaction(r)
        return r

    # ================================================================ 주간·월간
    def weekly(self, day: dt.date) -> Report:
        return self._feedback("weekly", day)

    def monthly(self, day: dt.date) -> Report:
        return self._feedback("monthly", day)

    def feedback(self, day: dt.date) -> Report | None:
        """그날이 피드백 날이면 주간이나 월간을 돌린다."""
        kind = schedule.kind_on(day)
        return self._feedback(kind, day) if kind else None

    @consent.operation("feedback")
    @ops.operation("feedback")
    def _feedback(self, kind: str, day: dt.date) -> Report:
        self._need("live")
        if schedule.kind_on(day) != kind:
            raise FlowError(f"{day} 은(는) {kind} 날이 아니다")
        at = schedule.cutoff_on(day)
        reports = self.store.reports()
        if (done := next((r for r in reports if r["feedback_at"] == at), None)):
            lifecycle.require_report(self, done)
            return done
        if reports and reports[-1]["feedback_at"] > at:
            raise FlowError("지난 피드백보다 앞선 날이다")

        # 1~2. 그 시점까지로 고정하고, 지난 피드백 뒤에 쓴 코멘트에 이유를 붙인다
        view = self.store.view(at)
        since = reports[-1]["feedback_at"] if reports else ""
        new = [c for c in view.comments if c["written_at"] > since]
        new = list({c["tx_id"]: c for c in new}.values())          # 같은 거래를 고쳐 썼으면 마지막 글만 읽는다 (낡은 글은 판단구간에 보이지 않는다)
        labels = self._label(view, new)
        view = dataclasses.replace(view, labels={**view.labels, **{x["comment_id"]: x for x in labels}})
        # 3~4. 계산: 집계, 장부 상태, 예상. 이번 주 코멘트에서 나온 맥락은 맨 끝에 저장하므로 view 에는 지난주까지만 있다
        patterns = self.engine.patterns(view)
        board = Board(kind=kind, view=view, next_feedback=schedule.next_feedback(day).isoformat(),     # type: ignore[arg-type]
                      patterns=patterns, candidates=self.engine.candidates(view, patterns),
                      ledger=self._checked(self.engine.ledger(view, kind), view), forecast=self.engine.forecast(view),
                      new_comments=new, since=reports[-1]["feedback_at"] if reports else None)
        board.follow_ups = self.engine.follow_ups(view)
        board.tone = self.engine.tone(view, board.ledger, board.follow_ups)
        if getattr(self.brain, "own_states", False):                        # 비교 조건 ①: 값만 주고 상태는 판단 구간이 정한다
            board.own_states, board.readings = True, self.engine.readings(view)
        if kind == "monthly":
            board.achievement = self.engine.achievement(view)
            board.trajectory = self.engine.trajectory(view if board.own_states else
                                                      dataclasses.replace(view, ledger=(*view.ledger, *board.ledger)))
        # 5~7. 판단 → 게이트 → 저장
        return self._save(board, self._judge(self.brain.review, board), labels)

    def _label(self, view: View, new: list[Comment]) -> list[ReasonLabel]:
        """코멘트마다 이유 하나. 판단 구간이 빠뜨리거나 모르는 코멘트를 내면 여기서 맞춘다."""
        if not new:
            return []
        consent.register(view)
        if self._ai_disabled():
            return gates.clean_labels(new, [])
        known = sorted({x["reason"] for x in view.labels.values() if x["reason"]})
        return gates.clean_labels(new, self.brain.label(view, new, known))

    @staticmethod
    def _checked(entries: list[LedgerEntry], view: View) -> list[LedgerEntry]:
        """계산 코드가 열린 쟁점마다 정확히 한 번 상태를 냈는지 본다. 해결된 쟁점은 다시 늘었을 때만 '유지'로 돌아온다."""
        need = {i["issue_id"] for i in view.open_issues()}
        got = [e["issue_id"] for e in entries]
        if len(got) != len(set(got)) or need - set(got):
            raise ValueError("장부: 열린 쟁점마다 상태가 하나씩 있어야 한다")
        for e in entries:
            last = view.status_of(e["issue_id"])
            back = last is not None and last["status"] == "해결" and e["status"] == "유지"
            if e["status"] not in ("유지", "해결") or (e["issue_id"] not in need and not back):
                raise ValueError(f"장부: {e['issue_id']} 의 상태 {e['status']} 를 계산 코드가 정할 수 없다")
        return entries

    # ================================================================ 판단·저장
    def _judge(self, call: Callable[[Board, list[str]], Draft], board: Board) -> Draft:
        """게이트를 통과하지 못하면 이유를 알려 한 번 되돌린다. 그래도 안 되면 문제 있는 것만 빼고, 쟁점·판정까지 틀렸으면 고정 문구로 낸다."""
        consent.register(board.view)
        if self._ai_disabled():
            return Draft(message=gates.SAFE_MESSAGE, meta={"safe": True, "ai_status": "disabled", "gate": []})
        problems: list[str] = []
        tried: list[list[str]] = []
        draft = Draft()
        for _ in range(2):
            draft = call(board, problems)
            problems = gates.check(draft, board)
            if not problems:
                draft.meta = {**draft.meta, "gate": tried}
                return draft
            tried.append(problems)
        out = gates.trim(draft, board)
        out.meta["gate"] = tried
        return out

    def _save(self, board: Board, d: Draft, labels: list[ReasonLabel], phase: str | None = None) -> Report:
        """한 번의 피드백을 통째로 저장한다. 같은 시점의 리포트가 이미 있으면 DB 가 막는다."""
        # 검증 당시 스냅샷에서 값·대상·기간을 한 번에 채운다. 모델은 숫자를 쓰지 않는다.
        message, money_facts, claim_facts = claims.render(d.message, board)
        code = {}
        if board.own_states:                                                # 계산 코드가 정했을 것은 채점하려고 따로 남긴다
            code = {"code": {"ledger": board.ledger, "follow_ups": board.follow_ups, "tone": board.tone}}
            board = board if d.meta.get("safe") else gates.with_own_states(d, board)      # 안전 문구면 계산 코드의 상태로 남는다
        at, view = board.view.cutoff, board.view
        heads = {i["issue_id"]: i for i in view.issues}
        with self.store.transaction():
            consent.guard_commit()
            for proposal in d.proposals:
                if why := proposal_limits.problem(view, proposal):
                    raise ValueError(why)
            fixed = {x["comment_id"]: x for x in gates.clean_labels(
                [c for c in view.comments if c["comment_id"] in {x.get("comment_id") for x in d.relabels}], d.relabels)}
            new = {x["comment_id"] for x in labels}                          # 판단하며 고친 이유는 다음 피드백부터 쓴다
            self.store.add_labels([*(fixed.get(x["comment_id"], x) for x in labels),
                                   *(x for cid, x in fixed.items() if cid not in new)], at)
            entries = [dict(e) for e in board.ledger]
            closing = {x["issue_id"]: "이번 점검에서 종료로 분류했어요. 실제 해결 확인과는 별도예요." for x in d.close}
            for e in entries:
                if e["issue_id"] in closing:
                    e |= {"status": "종료", "direction": None, "close_reason": closing[e["issue_id"]]}
            seen_entries = {e["issue_id"] for e in entries}
            for iid, reason in closing.items():                             # 월간 재검토: 이미 '해결'이던 쟁점을 '종료'로 전환
                if iid not in seen_entries and iid in heads:
                    entries.append({"issue_id": iid, "feedback_at": at, "status": "종료", "direction": None,
                                    "value": None, "base": None, "close_reason": reason})
                    seen_entries.add(iid)
            if d.reopen:                                                    # 월간 재검토: 조기 종료된 쟁점을 다시 연다
                vals = self.engine.readings(view)
                for x in d.reopen:
                    iid = x["issue_id"]
                    if iid in heads and iid not in seen_entries:
                        r = vals.get(iid) or {}
                        entries.append({"issue_id": iid, "feedback_at": at, "status": "유지", "direction": "그대로",
                                        "value": r.get("value"), "base": r.get("base"), "close_reason": None})
                        seen_entries.add(iid)
            for iid in d.confirm:
                if heads[iid]["certainty"] != "확정":
                    heads[iid] = {**heads[iid], "certainty": "확정"}
                    self.store.add_issue(heads[iid], at)
            found = {c["candidate_id"]: c for c in board.candidates}
            adopted_map: dict[str, str] = {}                                # 같은 주에 채택한 후보 ID → 새로 발급한 쟁점 ID
            for x in d.adopt:
                c = found.get(x.get("candidate_id"))                        # 숫자는 계산 코드가 만든 후보에서만 온다
                src = c or x
                head: Issue = {"issue_id": self.store.next_id("issues", "I"), "type": str(src["type"]), "target": str(src["target"]),
                               "found_at": at, "certainty": x["certainty"], "evidence": [str(v) for v in src["evidence"]]}
                heads[head["issue_id"]] = head
                if c is not None:
                    adopted_map[c["candidate_id"]] = head["issue_id"]
                self.store.add_issue(head, at)
                entries.append({"issue_id": head["issue_id"], "feedback_at": at, "status": "추가", "direction": None,
                                "value": c.get("value") if c else None, "base": c.get("base") if c else None, "close_reason": None})
            self.store.add_ledger(entries)                                  # type: ignore[arg-type]
            verdicts = [{**{k: x.get(k) for k in ("reason", "verdict", "evidence")},
                         "issue_id": adopted_map.get(str(x.get("issue_id") or ""), x.get("issue_id"))} for x in d.verdicts]
            self.store.add_verdicts(verdicts, at)                           # type: ignore[arg-type]
            proposals: list[Proposal] = []
            for x in d.proposals:
                iid = adopted_map.get(str(x["issue_id"]), x["issue_id"])
                p: Proposal = {"proposal_id": self.store.next_id("proposals", "S"), "issue_id": iid,
                               "target": str(x.get("target", "")), "action": str(x.get("action", "")),
                               "strength": claims.strength(x), "text": claims.proposal_text(x),
                               "effect": self.engine.effect(view, x), "proposed_at": at}
                self.store.add_proposal(p)
                proposals.append(p)
            asked = [self._add_question("weekly", q, at) for q in d.questions]
            for c in d.contexts:                                            # 이번 주 코멘트에서 나온 맥락은 다음 피드백부터 쓴다
                self._add_context(c, "comment", "추정", at)
            if board.kind == "monthly":                                     # 추가·종료까지 정해진 뒤의 궤적
                board.trajectory = self.engine.trajectory(dataclasses.replace(
                    view, issues=tuple(heads.values()), ledger=(*view.ledger, *entries)))   # type: ignore[arg-type]
            panel_ids = [str(p["panel_id"]) for p in d.search_panels if isinstance(p, dict) and p.get("panel_id")]
            report: Report = {
                "kind": board.kind, "feedback_at": at, "facts": view.facts if board.kind == "onboarding" else None,
                "issues": [{**heads[e["issue_id"]], **{k: e[k] for k in ("status", "direction", "value", "base", "close_reason")}}
                           for e in entries],
                "unknown": list(board.unknown), "goal_proposal": self._goal_proposal(d, board),
                "forecast": board.forecast, "achievement": board.achievement, "trajectory": board.trajectory,
                "follow_ups": board.follow_ups, "addressed": list(d.addressed), "tone": board.tone,
                "verdicts": verdicts, "proposals": proposals, "questions": asked, "message": message,     # type: ignore[typeddict-item]
                "meta": {"brain": self.brain.name, "candidates": [[c["type"], c["target"]] for c in board.candidates],
                         "repeats": [[p["use"], x["reason"]] for p in board.patterns for x in p.get("reasons", []) if x["count"] >= REPEAT_MIN],
                         **({"search_panel_ids": panel_ids} if panel_ids else {}), **code, **d.meta,
                         "money_policy": money.POLICY, "money_facts": money_facts,
                         "claims_policy": claims.POLICY, "claim_facts": claim_facts,
                         "ai_consent_policy": consent.VERSION,
                         "ai_consent_revision": consent.current().revision if consent.current() else None,
                         "input_basis": lifecycle.report_basis(self, at),
                         "release": provenance.manifest(self),
                         "proposal_limits_policy": proposal_limits.VERSION,
                         "proposal_limit_bases": [{"proposal_id": p["proposal_id"], **limit} for p in proposals
                                                  if (limit := proposal_limits.basis(view, p)) is not None],
                         "proposal_claims": [{"proposal_id": p["proposal_id"], "issue_id": p["issue_id"],
                                              "subject": p["target"], "action": p["action"], "strength": p["strength"],
                                              "nature": "proposal", "as_of": at} for p in proposals]},
            }
            self.store.add_report(report)
            ops.complete("safe" if d.meta.get("safe") else "normal", {"kind": board.kind, "at": at})
            self.last_search_panels = list(d.search_panels)                 # UI 이벤트 전용. DB 에는 저장하지 않는다 (docs/06)
            if phase:
                self.store.set_phase(phase, at)
        return report

    def _goal_proposal(self, d: Draft, board: Board) -> dict | None:
        """온보딩 목표안에 필요 월 저축액과 부족분을 계산해 붙인다. 금액과 시점은 유저가 말한 것에서 판단 구간이 고른다."""
        if board.kind != "onboarding" or d.goal_proposal is None or not (self.ask_goal or self.goal_hint):
            return None
        g = {"name": claims.goal_name(str(d.goal_proposal["name"]), board.view), "amount": int(d.goal_proposal["amount"]),
             "deadline": str(d.goal_proposal["deadline"])[:10]}
        return {**g, "plan": self.engine.goal_plan(board.view, g["amount"], g["deadline"])}

    def _add_context(self, c: dict, source: str, certainty: str, at: str) -> None:
        ctx: Context = {"context_id": self.store.next_id("contexts", "X"), "text": str(c["text"]), "start": str(c["start"])[:10],
                        "end": c.get("end"), "source": source, "ref": str(c.get("ref", "")),
                        "certainty": certainty, "created_at": at}           # type: ignore[typeddict-item]
        self.store.add_context(ctx)

    def _fresh(self, at: str) -> str:
        """이미 나간 리포트보다 뒤의 시각인지 본다."""
        at, reports = stamp(at), self.store.reports()
        if reports and at <= reports[-1]["feedback_at"]:
            raise FlowError(f"{at} 은(는) 이미 나간 리포트({reports[-1]['feedback_at']})보다 앞선다")
        return at

    def _need(self, *phases: str) -> None:
        if self.store.phase not in phases:
            raise FlowError(f"지금 단계({self.store.phase})에서는 할 수 없다. 필요한 단계: {', '.join(phases)}")


def _day(at: str) -> dt.date:
    return dt.date.fromisoformat(at[:10])
