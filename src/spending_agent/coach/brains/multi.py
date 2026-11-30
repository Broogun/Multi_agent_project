"""멀티: 유저 이해·판단·코치가 작업판(Desk)을 같이 쓰고 바통을 넘긴다 (docs/12 §3.1).

    판단 → 유저 이해   이유 이름을 다시 봐 달라 (용도만 적는다)
    판단 → 코치        판정, 제안 반려와 이유
    코치 → 판단        제안 승인 요청, 새 근거가 있는 이의 (피드백마다 1번)
    코치 → 유저        메시지와 질문 (끝)

- 누구에게 넘길지는 에이전트가 next 로 정한다. 코드는 정보 차단, 승인, 횟수 한도, 마지막 마무리만 지킨다.
- 판단에게 가는 것은 정해진 칸뿐이다. 코치의 제안 문장이나 이의의 설명 글은 넘어가지 않는다 (유저의 말이 돌아서 들어가지 않게).
- 승인되지 않은 제안은 나가지 않는다.
- 월간에는 판단이 지난 판정을 보지 않고 다시 판정하고, 달라졌으면 유저에게 확인 질문을 한다.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

from ...baseline.llm import LLM
from ..engine import Engine
from ..engine.flows import use_of
from ..types import Board
from . import Draft, gates, prompts, sight, toolbox
from .loop import talk
from .single import Reader, to_draft

MAX_TURNS = 8                # 한 번의 피드백에서 차례 수 (되돌림은 따로)
MAX_FIX_TURNS = 4            # 게이트가 되돌렸을 때 더 주는 차례
MAX_REREADS = 2
MAX_OBJECTIONS = 1
JUDGE_KEYS = ("adopt", "confirm", "close", "verdicts")
COACH_KEYS = ("proposals", "questions", "addressed", "message", "goal_proposal")


def _key(p: dict) -> str:
    """제안이 같은가: 대상·행동·강도. 문장을 고쳐도 승인은 그대로다."""
    return json.dumps([p.get("issue_id"), p.get("target"), p.get("action"), p.get("strength") or {}], ensure_ascii=False, sort_keys=True,
                      default=str)


def _dicts(x) -> list[dict]:
    return [i for i in x if isinstance(i, dict)] if isinstance(x, list) else []


@dataclass
class Desk:
    """작업판: 이번 피드백에서 세 에이전트가 낸 것."""
    board: Board
    judged: dict = field(default_factory=dict)            # 판단이 낸 것 (JUDGE_KEYS)
    coached: dict = field(default_factory=dict)           # 코치가 낸 것 (COACH_KEYS)
    contexts: list[dict] = field(default_factory=list)
    relabels: list[dict] = field(default_factory=list)
    approved: set[str] = field(default_factory=set)       # 승인된 제안 (_key)
    rejected: dict[str, str] = field(default_factory=dict)   # 반려된 제안 → 이유
    objection: dict | None = None                         # 판단이 아직 안 본 이의
    objections: int = 0
    rereads: int = 0
    reread: str | None = None                             # 다시 읽어 달라는 용도
    reread_done: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)        # 다음 코치 차례에 알릴 것
    problems: dict[str, list[str]] = field(default_factory=dict)   # 게이트가 되돌린 이유 (역할별)
    batons: list[dict] = field(default_factory=list)
    turns: int = 0
    limit: int = MAX_TURNS
    forced: bool = False
    dropped: list[str] = field(default_factory=list)
    seen: dict[str, list] = field(default_factory=dict)   # 역할별 도구 결과 (숫자 검증의 근거)

    def waiting(self) -> list[dict]:
        """승인도 반려도 안 된 제안."""
        return [p for p in _dicts(self.coached.get("proposals")) if _key(p) not in self.approved and _key(p) not in self.rejected]

    def refused(self) -> list[dict]:
        return [p for p in _dicts(self.coached.get("proposals")) if _key(p) in self.rejected]


class MultiBrain:
    name = "multi"

    def __init__(self, llm: LLM, engine: Engine, blind: bool = True, max_turns: int = MAX_TURNS):
        self.llm, self.engine, self.blind, self.max_turns = llm, engine, blind, max_turns
        if not blind:
            self.name = "multi-open"                                # 정보 차단을 끈 조건 (docs/12 §4.2 ④)
        self.reader = Reader(llm, sight.READER)
        self.question_options, self.confirm_statements, self.label = self.reader.question_options, self.reader.confirm_statements, self.reader.label
        self._desk: Desk | None = None

    def onboarding(self, board: Board, problems: list[str]) -> Draft:
        self.reader.start("onboarding")
        return self._run(board, problems)

    def review(self, board: Board, problems: list[str]) -> Draft:
        self.reader.start(board.view.cutoff)
        return self._run(board, problems)

    # ================================================================ 진행
    def _run(self, board: Board, problems: list[str]) -> Draft:
        desk = self._desk
        if problems and desk is not None and desk.board.view.cutoff == board.view.cutoff:
            who = self._reopen(desk, problems)
        else:
            desk = self._desk = Desk(board, limit=self.max_turns)
            desk.contexts = self.reader.contexts(board.view)
            who = sight.READER if self._fresh_words(board) else sight.JUDGE
        while who:
            desk.turns += 1
            if desk.turns >= desk.limit:                            # 한도: 코치가 지금 판정으로 마무리한다
                desk.forced = True
                self._coach(desk)
                desk.batons.append({"turn": desk.turns, "who": sight.COACH, "next": "user", "why": "한도"})
                break
            nxt, why = {sight.READER: self._read, sight.JUDGE: self._judge, sight.COACH: self._coach}[who](desk)
            desk.batons.append({"turn": desk.turns, "who": who, "next": nxt or "user", "why": why})
            who = nxt
        return self._draft(desk)

    @staticmethod
    def _fresh_words(board: Board) -> list[dict]:
        """지난 피드백 뒤에 유저가 직접 쓴 답 (이유·주간 질문)."""
        new = {q["question_id"] for q, a in board.view.answers if board.since is None or a["answered_at"] > board.since}
        return [a for a in sight.answers(board.view) if a["kind"] in ("reason", "weekly") and a["text"] and a["question_id"] in new]

    def _reopen(self, desk: Desk, problems: list[str]) -> str:
        """게이트가 되돌렸다. 쟁점·판정 문제는 판단에게, 제안·글 문제는 코치에게."""
        d = self._draft(desk)
        bad = set() if gates.shape_problems(d) else set(gates.ledger_problems(d, desk.board))
        desk.problems = {sight.JUDGE: [p for p in problems if p in bad], sight.COACH: [p for p in problems if p not in bad]}
        desk.limit = desk.turns + MAX_FIX_TURNS
        desk.forced = False
        desk.batons.append({"turn": desk.turns, "who": "gate", "next": sight.JUDGE if desk.problems[sight.JUDGE] else sight.COACH,
                            "why": "; ".join(problems)[:200]})
        return sight.JUDGE if desk.problems[sight.JUDGE] else sight.COACH

    def _ask(self, desk: Desk, role: str, name: str, how: str, data: dict, tools: bool = True) -> dict:
        seen = desk.seen.setdefault(role, [])
        talk_ = [{"role": "user", "text": prompts.task(name, how, data)}]
        kit = toolbox.build(role, desk.board, self.engine, self.blind) if tools else []
        return talk(self.llm, role, prompts.system(role), talk_, kit, self.reader.meter, seen)

    # ================================================================ 유저 이해
    def _read(self, desk: Desk) -> tuple[str, str]:
        data = {**sight.for_reader(desk.board, [], self.blind), "new_answers": self._fresh_words(desk.board)}
        if desk.reread:
            data["reread"] = desk.reread
            data["intents"] = sight.intents(desk.board.view).get(desk.reread, [])
        got = self._ask(desk, sight.READER, "말 다시 읽기" if desk.reread else "답 읽기", prompts.READ, data)
        said, v = desk.board.view.said_ids(), desk.board.view
        new = [c for c in _dicts(got.get("contexts")) if gates.good_context(c, said)]
        again = {c["ref"] for c in new}                             # 같은 말을 다시 다듬었으면 나중 것만
        desk.contexts = [*(c for c in desk.contexts if c.get("ref") not in again), *new]
        mine = {c["comment_id"]: c for c in v.comments}
        fixed = gates.clean_labels([mine[x["comment_id"]] for x in _dicts(got.get("labels")) if x.get("comment_id") in mine],
                                   _dicts(got.get("labels")))
        desk.relabels = [*(x for x in desk.relabels if x["comment_id"] not in {f["comment_id"] for f in fixed}), *fixed]
        if desk.reread:
            desk.reread_done.append({"use": desk.reread, "labels": fixed})
            desk.reread = None
        return sight.JUDGE, f"맥락 {len(desk.contexts)}, 고친 이유 {len(fixed)}"

    # ================================================================ 판단
    def _judge(self, desk: Desk) -> tuple[str | None, str]:
        first, waiting = not desk.judged, desk.waiting()
        data = sight.for_judge(desk.board, self.blind)
        # 이번에 유저 이해가 다듬은 것. 아직 저장 전이라 보드에는 없다
        data["contexts"] = [*data["contexts"], *({k: c.get(k) for k in ("text", "start", "end", "ref")} for c in desk.contexts)]
        data["rereadable"] = self._rereadable(desk)
        if not first:
            data["judged"] = {k: desk.judged.get(k, []) for k in JUDGE_KEYS}
        if waiting:
            data["proposed"] = [{"n": n + 1, **self._structured(p)} for n, p in enumerate(waiting)]
        if desk.reread_done:
            data["reread_done"] = desk.reread_done
        if desk.objection:
            data["objection"] = desk.objection
        how = prompts.JUDGE_ONBOARD if desk.board.kind == "onboarding" else prompts.JUDGE_REVIEW
        if (bad := desk.problems.pop(sight.JUDGE, None)):
            how = f"{how}\n{prompts.fix(bad)}"
        got = self._ask(desk, sight.JUDGE, desk.board.kind, how, data)
        before = json.dumps(desk.judged, ensure_ascii=False, sort_keys=True, default=str)
        desk.judged = {**desk.judged, **{k: got[k] for k in JUDGE_KEYS if got.get(k) is not None}}
        desk.objection = None
        changed = before != json.dumps(desk.judged, ensure_ascii=False, sort_keys=True, default=str)

        ok = {n for n in got.get("approve") or [] if isinstance(n, int)} if isinstance(got.get("approve"), list) else set()
        no = {x["n"]: str(x.get("reason") or "이유 없음") for x in _dicts(got.get("reject")) if isinstance(x.get("n"), int)}
        for n, p in enumerate(waiting, 1):
            if n in no:
                desk.rejected[_key(p)] = no[n]
            elif n in ok:                                           # 말이 없으면 승인이 아니다
                desk.approved.add(_key(p))
        use = (got.get("reread") or {}).get("use") if isinstance(got.get("reread"), dict) else None
        if got.get("next") == sight.READER and use in self._rereadable(desk) and desk.rereads < MAX_REREADS:
            desk.rereads += 1
            desk.reread = str(use)
            return sight.READER, f"다시 읽기: {use}"
        if desk.coached and waiting and not desk.waiting() and not desk.refused() and not (changed and not first) and not desk.problems:
            return None, "제안 승인, 마무리"
        for p in desk.refused():
            desk.notes.append(f"제안 반려: {p.get('target')} {p.get('action')} — {desk.rejected[_key(p)]}")
        if desk.waiting():
            desk.notes.append("승인도 반려도 안 된 제안이 있다. 빼거나 다시 낸다")
        if changed and not first:
            desk.notes.append("판단이 판정을 고쳤다")
        return sight.COACH, "판정" if first else "판정 고침" if changed else "제안 검토"

    @staticmethod
    def _rereadable(desk: Desk) -> list[str]:
        """다시 읽어 달라고 할 수 있는 용도: 유저가 코멘트를 달았고 이번에 아직 다시 읽지 않은 것."""
        use, done = {r["거래ID"]: use_of(r) for r in desk.board.view.rows}, {x["use"] for x in desk.reread_done}
        return sorted({use[c["tx_id"]] for c in desk.board.view.comments if c["tx_id"] in use} - done)

    def _structured(self, p: dict) -> dict:
        """판단에게 가는 제안: 정해진 칸만. 차단을 끈 조건에서는 문장도 간다."""
        s = p.get("strength") if isinstance(p.get("strength"), dict) else {}
        out = {"issue_id": p.get("issue_id"), "target": p.get("target"), "action": p.get("action"),
               "strength": {k: s[k][:gates.TO_MAX] if isinstance(s[k], str) else s[k] for k in ("per_week", "amount", "deadline", "to") if k in s},
               "effect": self.engine.effect(self._desk.board.view, {**p, "strength": s})}       # type: ignore[union-attr]
        return out if self.blind else {**out, "text": p.get("text")}

    # ================================================================ 코치
    def _coach(self, desk: Desk) -> tuple[str | None, str]:
        data = sight.for_coach(desk.board, {k: desk.judged.get(k, []) for k in JUDGE_KEYS}, self.blind)
        data["contexts"] = [*data["contexts"], *desk.contexts]
        if desk.notes:
            data["notes"], desk.notes = desk.notes, []
        if (moved := self._changed(desk)):
            data["changed"] = moved
        if desk.coached:
            data["draft"] = {k: desk.coached.get(k) for k in COACH_KEYS if desk.coached.get(k)}
            data["approved"] = [self._structured(p) for p in _dicts(desk.coached.get("proposals")) if _key(p) in desk.approved]
            desk.seen.setdefault(sight.COACH, []).extend(p["effect"] for p in data["approved"])
        how = prompts.COACH_ONBOARD if desk.board.kind == "onboarding" else prompts.COACH_REVIEW
        if (bad := desk.problems.pop(sight.COACH, None)):
            how = f"{how}\n{prompts.fix(bad)}"
        if desk.forced:
            how = f"{how}\n{prompts.FINAL}"
        got = self._ask(desk, sight.COACH, desk.board.kind, how, data, tools=not desk.forced)
        desk.coached = {**desk.coached, **{k: got[k] for k in COACH_KEYS if got.get(k) is not None}}
        if desk.forced:
            return None, "마무리"
        if (why := self._object(desk, got.get("objection"))):
            return sight.JUDGE, why
        for p in desk.refused():                                    # 반려된 것을 그대로 다시 냈다
            desk.notes.append(f"반려된 제안을 그대로 냈다: {p.get('target')} {p.get('action')}")
        if desk.refused():
            desk.coached["proposals"] = [p for p in _dicts(desk.coached.get("proposals")) if _key(p) not in desk.rejected]
            return sight.COACH, "반려된 제안을 뺌"
        if desk.waiting() and desk.board.kind != "onboarding":
            return sight.JUDGE, "제안 승인 요청"
        return None, "마무리"

    def _object(self, desk: Desk, x) -> str | None:
        """이의: 한 번, 그 판정의 근거에 없던 유저의 말이 있을 때만. 설명 글은 넘기지 않는다."""
        if not isinstance(x, dict) or not x.get("issue_id"):
            return None
        ids = {str(e) for e in x.get("evidence") or []} & desk.board.view.said_ids() if isinstance(x.get("evidence"), list) else set()
        used = {str(e) for v in _dicts(desk.judged.get("verdicts")) if v.get("issue_id") == x["issue_id"] for e in v.get("evidence") or []}
        if desk.objections >= MAX_OBJECTIONS or not ids - used:
            desk.notes.append("이의를 받지 않는다: " + ("이미 한 번 냈다" if desk.objections >= MAX_OBJECTIONS else "새 근거가 없다"))
            return None
        desk.objections += 1
        mine = {c["comment_id"]: (desk.board.view.labels.get(c["comment_id"]) or {}).get("reason") for c in desk.board.view.comments}
        desk.objection = {"issue_id": str(x["issue_id"]), "new_evidence": [{"id": i, "reason": mine.get(i)} for i in sorted(ids - used)]}
        if not self.blind:
            desk.objection["text"] = x.get("reason")
        return f"이의: {x['issue_id']}"

    # ================================================================ 마무리
    @staticmethod
    def _changed(desk: Desk) -> list[dict]:
        """월간 재검토에서 지난 판정과 달라진 것."""
        if desk.board.kind != "monthly":
            return []
        old = {(v["issue_id"], v["reason"]): v["verdict"] for v in sight.verdicts(desk.board.view)}
        heads = {i["issue_id"]: i["target"] for i in desk.board.view.issues}
        return [{"issue_id": v["issue_id"], "target": heads.get(v["issue_id"]), "reason": v.get("reason"), "was": old[k], "now": v.get("verdict")}
                for v in _dicts(desk.judged.get("verdicts"))
                if (k := (v.get("issue_id"), v.get("reason"))) in old and old[k] != v.get("verdict") and heads.get(v["issue_id"])]

    def _draft(self, desk: Desk) -> Draft:
        props = desk.coached.get("proposals")
        if isinstance(props, list) and desk.board.kind != "onboarding":
            keep = [p for p in props if not isinstance(p, dict) or _key(p) in desk.approved]
            desk.dropped = [f"{p.get('target')} {p.get('action')}" for p in _dicts(props) if _key(p) not in desk.approved]
            props = keep
        questions = desk.coached.get("questions") or []
        if isinstance(questions, list):
            asked = " ".join(f"{q.get('target')} {q.get('text')}" for q in _dicts(questions))
            for c in self._changed(desk):                           # 코치가 빠뜨리면 코드가 묻는다
                if str(c["target"]) not in asked and len(questions) < gates.MAX_QUESTIONS:
                    questions = [*questions, {"target": c["target"], "text": f"{c['target']}에 '{c['reason']}'이라고 하셨던 것, 요즘도 같은 이유인가요?",
                                              "options": ["네, 같아요", "다른 이유예요"], "multi": False}]
        data = {**{k: desk.judged.get(k) for k in JUDGE_KEYS}, **{k: desk.coached.get(k) for k in COACH_KEYS},
                "proposals": props, "questions": questions, "contexts": list(desk.contexts), "relabels": list(desk.relabels)}
        if desk.board.kind == "onboarding":
            data |= {"proposals": None, "questions": None}
        d = to_draft(data, seen=list(desk.seen.get(sight.COACH, [])))   # 유저에게 말하는 것은 코치라 코치가 본 숫자만
        d.meta = {"llm": self.llm.model, "batons": list(desk.batons), "turns": desk.turns, "forced": desk.forced,
                  "dropped": list(desk.dropped), "objections": desk.objections, "rereads": desk.rereads, "blind": self.blind,
                  **self.reader.meter.meta()}
        return d
