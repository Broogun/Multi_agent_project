"""멀티: 유저 이해·판단·코치가 작업판(Desk)을 같이 쓰고 바통을 넘기는 스웜 (docs/12 §3.1). 팀장도 고정 순서도 없다.

    유저 이해 → 판단        다듬은 맥락과 고친 이유 이름
    유저 이해 → 코치        코치가 부탁한 다시 읽기인데 고칠 것이 없을 때
    판단 → 유저 이해        이유 이름을 다시 봐 달라 (용도)
    판단 → 코치             판정, 제안 승인·반려
    코치 → 판단             제안 승인 요청, 새 근거가 있는 이의 (피드백마다 1번)
    코치 → 유저 이해        이유 이름이 원문과 다르니 다시 봐 달라 (용도)
    코치 → 유저             메시지와 질문 (끝)

- **다음에 누가 할지는 에이전트가 `handoff_to_*`·`respond_to_user` 도구로 고른다.** 루프는 LangGraph `StateGraph` 이고 노드가 `Command(goto=...)` 로 넘긴다.
- 코드는 막기만 한다: 정보 차단(sight·toolbox), 승인 안 된 제안, 횟수 한도. 막힌 이동은 이유를 알려 주고 다시 고르게 한다.
  코드가 대신 정하는 것은 처음 시작, 되돌림, 한도에 걸린 마무리, 끝내 못 고른 때뿐이고 바통 기록에 by="code" 로, 갈 길이 하나뿐이던 때는 by="only" 로 남는다.
- 판단에게 가는 것은 정해진 칸뿐이다. 바통에 적은 이유 글은 판단과 유저 이해에게 넘기지 않는다 (유저의 말이나 금액이 돌아서 들어가지 않게).
- 월간에는 판단이 지난 판정을 보지 않고 다시 판정하고, 달라졌으면 유저에게 확인 질문을 한다.
- 비교 조건: `blind=False` 정보 차단을 끔 (docs/14 케이스 4), `fixed=True` 순서를 고정함 (케이스 5: 유저 이해 → 판단 → 코치 → 판단 승인 → 코치.
  같은 그래프 위에서 고를 길을 submit 하나로 줄이고 코드가 넘긴다. 다시 읽기·이의·여러 번 주고받기가 없다).
"""
from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command
from langsmith import tracing_context

from ...baseline.llm import LLM
from ..engine import Engine
from ..engine.flows import use_of
from ..types import Board
from . import Draft, gates, prompts, sight, toolbox
from .loop import Move, turn
from .search_tools import PlanFetcher, build_search_tools
from .single import Reader, to_draft

MAX_TURNS = 8                # 한 번의 피드백에서 차례 수 (되돌림은 따로)
MAX_FIX_TURNS = 4            # 게이트가 되돌렸을 때 더 주는 차례
MAX_REREADS = 2
MAX_OBJECTIONS = 1
JUDGE_KEYS = ("adopt", "confirm", "close", "reopen", "verdicts")
COACH_KEYS = ("proposals", "questions", "addressed", "message", "goal_proposal")
REASON_MAX = 200             # 바통에 적는 이유 글 (글자)
SAY, SUBMIT = "respond_to_user", "submit"
CODE, AGENT, ONLY = "code", "agent", "only"      # 누가 다음을 정했나: 코드, 에이전트(길이 둘 이상), 길이 하나뿐

_TEXT, _ROWS = {"type": "string"}, {"type": "array", "items": {"type": "object"}}
_TEXTS = {"type": "array", "items": _TEXT}
_WHY = {"type": "string", "description": "왜 넘기는지 한 줄"}
_USE = {"type": "string", "description": "다시 읽을 용도. rereadable 에 있는 것"}
READER_ARGS = {"contexts": _ROWS, "labels": _ROWS}
JUDGE_ARGS = {"adopt": _ROWS, "confirm": _TEXTS, "close": _ROWS, "reopen": _ROWS, "verdicts": _ROWS,
              "approve": {"type": "array", "items": {"type": "integer"}}, "reject": _ROWS}
COACH_ARGS = {"proposals": _ROWS, "questions": _ROWS, "addressed": _TEXTS, "message": _TEXT}
ONBOARD_ARGS = {sight.JUDGE: {"adopt": _ROWS}, sight.COACH: {"goal_proposal": {"type": "object"}, "message": _TEXT}}


def handoff(to: str) -> str:
    return f"handoff_to_{to}"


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
    entry: str = sight.JUDGE                              # 누가 시작하나
    asked_by: str | None = None                           # 다시 읽기를 부탁한 쪽
    handed: dict = field(default_factory=dict)            # 방금 받은 바통 (누가, 왜)
    send: bool = False                                    # 코치가 "모두 승인되면 이대로 보내라" 하고 맡겼다
    moved: bool = False                                   # 코치의 마지막 차례 뒤에 판정이 바뀌었다
    reviewed: bool = False                                # 순서 고정: 제안을 이미 판단에게 보냈다
    dropped: list[str] = field(default_factory=list)
    seen: dict[str, list] = field(default_factory=dict)   # 역할별 도구 결과 (숫자 검증의 근거)
    panels: list[dict] = field(default_factory=list)      # UI 직행 검색 창 이벤트 (docs/06)

    def waiting(self) -> list[dict]:
        """승인도 반려도 안 된 제안."""
        return [p for p in _dicts(self.coached.get("proposals")) if _key(p) not in self.approved and _key(p) not in self.rejected]

    def refused(self) -> list[dict]:
        return [p for p in _dicts(self.coached.get("proposals")) if _key(p) in self.rejected]

    def settled(self) -> bool:
        """코치가 맡긴 글을 그대로 보내도 되는가: 모두 승인됐고 그 뒤로 판정이 안 바뀌었다."""
        return self.send and not self.moved and not self.waiting() and not self.refused()

    def baton(self, who: str, to: str | None, why: str, by: str, reason: str = "") -> None:
        self.batons.append({"turn": self.turns, "who": who, "next": to or "user", "why": why, "by": by, **({"reason": reason} if reason else {})})


class State(TypedDict):
    """그래프의 상태. 세 노드가 작업판 하나를 같이 쓴다."""
    desk: Desk


# 한 차례의 결과: (다음, 무엇을 했나, 누가 골랐나, 넘기며 적은 글)
Went = tuple[str | None, str, str, str]


class MultiBrain:
    name = "multi"

    def __init__(self, llm: LLM, engine: Engine, blind: bool = True, max_turns: int = MAX_TURNS, fixed: bool = False, *,
                 plan_fetcher: PlanFetcher | None = None, searcher: Any = None):
        self.llm, self.engine, self.blind, self.max_turns, self.fixed = llm, engine, blind, max_turns, fixed
        self.plan_fetcher, self.searcher = plan_fetcher, searcher
        if not blind or fixed:
            self.name = "multi-fixed" if fixed else "multi-open"    # 비교 조건 (docs/14 케이스 4·5)
        self.reader = Reader(llm, sight.READER)
        self.question_options, self.confirm_statements, self.label = self.reader.question_options, self.reader.confirm_statements, self.reader.label
        self._desk: Desk | None = None
        self.graph = self._build()

    def onboarding(self, board: Board, problems: list[str]) -> Draft:
        self.reader.start("onboarding")
        return self._run(board, problems)

    def review(self, board: Board, problems: list[str]) -> Draft:
        self.reader.start(board.view.cutoff)
        return self._run(board, problems)

    # ================================================================ 그래프
    def _build(self):
        back = () if self.fixed else (sight.READER,)                # 순서를 고정하면 유저 이해로 돌아가는 길이 없다
        g = StateGraph(State)
        g.add_node(sight.READER, self._node(sight.READER, self._read), destinations=(sight.JUDGE,) if self.fixed else (sight.JUDGE, sight.COACH))
        g.add_node(sight.JUDGE, self._node(sight.JUDGE, self._judge), destinations=(*back, sight.COACH))
        g.add_node(sight.COACH, self._node(sight.COACH, self._coach), destinations=(sight.JUDGE, *back, END))
        g.add_conditional_edges(START, lambda s: s["desk"].entry, [sight.READER, sight.JUDGE, sight.COACH])
        return g.compile()

    def _node(self, who: str, play: Callable[[Desk], Went]) -> Callable[[State], Command]:
        """한 에이전트의 차례. 고른 곳으로 넘기고, 한도에 걸리면 코치가 마무리하게 한다."""
        def node(state: State) -> Command:
            desk = state["desk"]
            if who == sight.COACH and desk.settled():               # 맡긴 대로 보낸다 (LLM 을 다시 부르지 않는다)
                desk.baton(who, None, "모두 승인되어 맡긴 대로 보냄", CODE if self.fixed else AGENT)
                return Command(goto=END, update={"desk": desk})
            desk.turns += 1
            to, why, by, reason = play(desk)
            by = CODE if self.fixed else by
            if desk.forced:
                to, why, by = None, "한도", CODE
            elif to is not None and desk.turns + 1 >= desk.limit and not (to == sight.COACH and desk.settled()):
                desk.forced = True
                if to != sight.COACH:
                    to, why, by = sight.COACH, f"{why} (한도라 코치가 마무리)", CODE
            desk.baton(who, to, why, by, reason)
            open_ = not self.blind or to == sight.COACH             # 이유 글은 코치에게만 간다 (정보 차단)
            desk.handed = {"from": who, **({"reason": reason} if reason and open_ else {})}
            return Command(goto=to or END, update={"desk": desk})
        return node

    def _run(self, board: Board, problems: list[str]) -> Draft:
        desk = self._desk
        if problems and desk is not None and desk.board.view.cutoff == board.view.cutoff:
            desk.entry = self._reopen(desk, problems)
        else:
            desk = self._desk = Desk(board, limit=self.max_turns)
            desk.contexts = self.reader.contexts(board.view)
            desk.entry = sight.READER if self._fresh_words(board) else sight.JUDGE
        with tracing_context(enabled=False):                        # 환경 변수로 켜져 있어도 유저 자료를 LangSmith 로 보내지 않는다
            self.graph.invoke({"desk": desk}, {"recursion_limit": 2 * desk.limit + 10})       # 한도는 desk.limit 이 먼저 건다
        return self._draft(desk)

    _fresh_words = staticmethod(sight.fresh_words)

    def _reopen(self, desk: Desk, problems: list[str]) -> str:
        """게이트가 되돌렸다. 쟁점·판정 문제는 판단에게, 제안·글 문제는 코치에게."""
        d = self._draft(desk)
        bad = set() if gates.shape_problems(d) else set(gates.ledger_problems(d, desk.board))
        desk.problems = {sight.JUDGE: [p for p in problems if p in bad], sight.COACH: [p for p in problems if p not in bad]}
        desk.limit = desk.turns + MAX_FIX_TURNS
        desk.forced = desk.send = desk.reviewed = False
        desk.handed = {"from": "gate"}
        to = sight.JUDGE if desk.problems[sight.JUDGE] else sight.COACH
        desk.baton("gate", to, "; ".join(problems)[:200], CODE)
        return to

    def _turn(self, desk: Desk, role: str, name: str, how: str, data: dict, moves: list[Move], tools: bool = True) -> tuple[str | None, dict]:
        """한 차례를 돌린다. 자료 도구로 보고, 이동 도구로 끝낸다. (누구에게, 인자)."""
        if desk.handed:
            data["handoff"], desk.handed = desk.handed, {}
        talk_ = [{"role": "user", "text": prompts.task(name, how, data)}]
        kit = toolbox.build(role, desk.board, self.engine, self.blind) if tools else []
        if tools and role == sight.COACH and desk.board.kind != "onboarding":
            kit = [*kit, *build_search_tools(desk.panels, plan_fetcher=self.plan_fetcher, searcher=self.searcher)]
        return turn(self.llm, role, prompts.system(role, baton=True, fixed=self.fixed), talk_, kit, moves, self.reader.meter, desk.seen.setdefault(role, []))

    @staticmethod
    def _move(to: str, what: str, args: dict, take: Callable[[dict], str | None], more: dict | None = None, need: tuple[str, ...] = ()) -> Move:
        say = to == SAY
        props = {**args, **(more or {}), **({} if say else {"reason": _WHY})}
        return Move(to if say else handoff(to), what, {"type": "object", "properties": props, "required": [*need, *([] if say else ["reason"])]}, take)

    def _submit(self, args: dict, take: Callable[[dict], str | None], need: tuple[str, ...] = ("reason",)) -> list[Move]:
        """순서를 고정한 조건에서 고를 수 있는 하나."""
        return [Move(SUBMIT, "낸다. 다음 차례는 정해져 있다.", {"type": "object", "properties": {**args, "reason": _WHY}, "required": [*need]}, take)]

    @staticmethod
    def _by(move: str | None, moves: list[Move]) -> str:
        """길이 하나뿐이면 골랐다고 세지 않는다."""
        return CODE if move is None else AGENT if len(moves) > 1 else ONLY

    def _text(self, name: str) -> str:
        return getattr(prompts, f"{name}_FIXED" if self.fixed else name)

    @staticmethod
    def _why(got: dict) -> str:
        return str(got.get("reason") or "")[:REASON_MAX]

    def _reread_move(self, desk: Desk, who: str, put: Callable[[dict], None], args: dict) -> list[Move]:
        """유저 이해에게 다시 읽어 달라고 넘기는 길. 읽을 것이 없거나 한도를 넘으면 없다."""
        uses = self._rereadable(desk)
        if not uses or desk.rereads >= MAX_REREADS:
            return []

        def take(a: dict) -> str | None:
            put(a)
            if a.get("use") not in uses:
                return f"다시 읽을 수 없는 용도다. 고를 수 있는 것: {', '.join(uses)}"
            desk.rereads += 1
            desk.reread, desk.asked_by = str(a["use"]), who
            return None
        return [self._move(sight.READER, "유저 이해에게: 이유 이름이 맞는지 원문을 다시 읽어 달라고 넘긴다.", args, take, {"use": _USE}, ("use",))]

    # ================================================================ 유저 이해
    def _read(self, desk: Desk) -> Went:
        data = {**sight.for_reader(desk.board, [], self.blind), "new_answers": self._fresh_words(desk.board)}
        if desk.reread:
            data["reread"] = desk.reread
            data["intents"] = sight.intents(desk.board.view).get(desk.reread, [])
        mine = {c["comment_id"]: c for c in desk.board.view.comments}

        def fixes(a: dict) -> list[dict]:
            return gates.clean_labels([mine[x["comment_id"]] for x in _dicts(a.get("labels")) if x.get("comment_id") in mine], _dicts(a.get("labels")))

        moves = [self._move(sight.JUDGE, "판단에게: 다듬은 맥락과 고친 이유로 판단해 달라고 넘긴다.", READER_ARGS, lambda a: None)]
        if self.fixed:
            moves = self._submit(READER_ARGS, lambda a: None)
        elif desk.asked_by == sight.COACH:
            moves.append(self._move(sight.COACH, "코치에게: 다시 읽어 봤지만 고칠 이유가 없을 때 돌려준다.", READER_ARGS,
                                    lambda a: "이유 이름을 고쳤으면 판단이 다시 봐야 한다" if fixes(a) else None))
        move, got = self._turn(desk, sight.READER, "말 다시 읽기" if desk.reread else "답 읽기", prompts.READ_FIXED if self.fixed else prompts.READ_TURN,
                               data, moves)
        said = desk.board.view.said_ids()
        new, fixed = [c for c in _dicts(got.get("contexts")) if gates.good_context(c, said)], fixes(got)
        again = {c["ref"] for c in new}                             # 같은 말을 다시 다듬었으면 나중 것만
        desk.contexts = [*(c for c in desk.contexts if c.get("ref") not in again), *new]
        desk.relabels = [*(x for x in desk.relabels if x["comment_id"] not in {f["comment_id"] for f in fixed}), *fixed]
        if desk.reread:
            desk.reread_done.append({"use": desk.reread, "labels": fixed})
            desk.reread = None
        desk.asked_by = None
        back = sight.COACH if move == handoff(sight.COACH) else sight.JUDGE
        return back, f"맥락 {len(desk.contexts)}, 고친 이유 {len(fixed)}", self._by(move, moves), self._why(got)

    # ================================================================ 판단
    def _judge(self, desk: Desk) -> Went:
        first, waiting = not desk.judged, desk.waiting()
        data = sight.for_judge(desk.board, self.blind)
        # 이번에 유저 이해가 다듬은 것. 아직 저장 전이라 보드에는 없다
        data["contexts"] = [*data["contexts"], *({k: c.get(k) for k in ("text", "start", "end", "ref")} for c in desk.contexts)]
        if not self.fixed:
            data["rereadable"] = self._rereadable(desk)
        if not first:
            data["judged"] = {k: desk.judged.get(k, []) for k in JUDGE_KEYS}
        if waiting:
            data["proposed"] = [{"n": n + 1, **self._structured(p)} for n, p in enumerate(waiting)]
        if desk.reread_done:
            data["reread_done"] = desk.reread_done
        if desk.objection:
            data["objection"] = desk.objection
        how = self._text("JUDGE_ONBOARD" if desk.board.kind == "onboarding" else "JUDGE_REVIEW")
        if (bad := desk.problems.pop(sight.JUDGE, None)):
            how = f"{how}\n{prompts.fix(bad, prompts.ALL_ARGS)}"
        before = self._dump(desk.judged)

        def put(a: dict) -> None:
            """낸 것을 작업판에 올린다."""
            desk.judged = {**desk.judged, **{k: a[k] for k in JUDGE_KEYS if a.get(k) is not None}}
            if isinstance(desk.judged.get("adopt"), list):
                desk.judged["adopt"] = sight.hydrate_missed_adopts(desk.judged["adopt"], desk.board)
            ok = {n for n in a["approve"] if isinstance(n, int)} if isinstance(a.get("approve"), list) else set()
            no = {x["n"]: str(x.get("reason") or "이유 없음") for x in _dicts(a.get("reject")) if isinstance(x.get("n"), int)}
            for n, p in enumerate(waiting, 1):
                if n in no:
                    desk.approved.discard(_key(p))
                    desk.rejected[_key(p)] = no[n]
                elif n in ok:                                       # 말이 없으면 승인이 아니다
                    desk.rejected.pop(_key(p), None)
                    desk.approved.add(_key(p))

        args = ONBOARD_ARGS[sight.JUDGE] if desk.board.kind == "onboarding" else JUDGE_ARGS
        to_coach = self._move(sight.COACH, "코치에게: 판정을 냈으니 제안과 메시지를 맡긴다. 코치의 제안이 있으면 승인·반려도 함께 적는다.", args, lambda a: put(a))
        moves = self._submit(args, lambda a: put(a)) if self.fixed else [to_coach, *self._reread_move(desk, sight.JUDGE, put, args)]
        move, got = self._turn(desk, sight.JUDGE, desk.board.kind, how, data, moves)
        if move is None:
            put(got)
        desk.objection = None
        changed = not first and before != self._dump(desk.judged)
        desk.moved = desk.moved or changed
        by, reason = self._by(move, moves), self._why(got)
        if move == handoff(sight.READER):
            return sight.READER, f"다시 읽기: {desk.reread}", by, reason
        for p in desk.refused():
            desk.notes.append(f"제안 반려: {p.get('target')} {p.get('action')} — {desk.rejected[_key(p)]}")
        if desk.waiting():
            desk.notes.append("승인도 반려도 안 된 제안이 있다. " + ("빼고 낸다" if self.fixed else "빼거나 다시 승인을 받는다"))
        if changed:
            desk.notes.append("판단이 판정을 고쳤다")
        return sight.COACH, "판정" if first else "판정 고침" if changed else "제안 검토", by, reason

    @staticmethod
    def _dump(judged: dict) -> str:
        """판정의 내용. 안 적은 칸과 빈 칸은 같다."""
        return json.dumps({k: judged.get(k) or [] for k in JUDGE_KEYS}, ensure_ascii=False, sort_keys=True, default=str)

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
    def _coach(self, desk: Desk) -> Went:
        onboard = desk.board.kind == "onboarding"
        desk.send = desk.moved = False
        data = sight.for_coach(desk.board, {k: desk.judged.get(k, []) for k in JUDGE_KEYS}, self.blind)
        data["contexts"] = [*data["contexts"], *desk.contexts]
        if not desk.forced and not self.fixed:
            data["rereadable"] = self._rereadable(desk)
        if desk.reread_done:
            data["reread_done"] = desk.reread_done
        if desk.notes:
            data["notes"], desk.notes = desk.notes, []
        if (moved := self._changed(desk)):
            data["changed"] = moved
        if desk.coached:
            data["draft"] = {k: desk.coached.get(k) for k in COACH_KEYS if desk.coached.get(k)}
            data["approved"] = [self._structured(p) for p in _dicts(desk.coached.get("proposals")) if _key(p) in desk.approved]
            desk.seen.setdefault(sight.COACH, []).extend(p["effect"] for p in data["approved"])
        if desk.panels:
            data["search_panel_ids"] = [p["panel_id"] for p in desk.panels]
        how = self._text("COACH_ONBOARD" if onboard else "COACH_REVIEW")
        if (bad := desk.problems.pop(sight.COACH, None)):
            how = f"{how}\n{prompts.fix(bad, prompts.ALL_ARGS)}"
        if desk.forced:
            how = f"{how}\n{self._text('FINAL')}"

        def put(a: dict) -> None:
            desk.coached = {**desk.coached, **{k: a[k] for k in COACH_KEYS if a.get(k) is not None}}

        def stale() -> str | None:
            again = [f"{p.get('target')} {p.get('action')}" for p in desk.refused()]
            return f"반려된 제안을 그대로 냈다: {', '.join(again)}. proposals 에서 빼거나 바꿔서 전체를 다시 적는다" if again else None

        def reply(a: dict) -> str | None:
            put(a)
            if desk.forced:                                         # 승인 안 된 것은 _draft 가 뺀다
                return None
            if (why := stale()):
                return why
            if desk.waiting() and not onboard:
                return (f"승인되지 않은 제안이 있다: {', '.join(str(p.get('target')) for p in desk.waiting())}. 판단에게 넘겨 승인받거나 proposals 에서 뺀다"
                        " (적은 것은 남아 있으니 바꿀 칸만 다시 적는다)")
            return None

        def to_judge(a: dict) -> str | None:
            put(a)
            if (why := stale()):
                return why
            no = self._object(desk, a.get("objection")) if a.get("objection") else ""
            if not desk.waiting() and desk.objection is None:
                return no or "판단에게 물을 것이 없다. 승인받을 제안이나 새 근거가 있는 이의가 있어야 한다"
            if no:
                desk.notes.append(no)
            desk.send = a.get("send_if_approved") is True and bool(str(desk.coached.get("message") or "").strip())      # 글이 있어야 맡길 수 있다
            return None

        def submit(a: dict) -> str | None:
            """순서 고정: 처음 낸 제안은 판단에게 가고, 그 뒤에는 승인된 것만 낸다."""
            put(a)
            if desk.forced:
                return None
            if (why := stale()):
                return why
            if desk.reviewed and desk.waiting() and not onboard:
                return f"승인받을 차례가 지났다. 승인되지 않은 제안은 빼고 낸다: {', '.join(str(p.get('target')) for p in desk.waiting())}"
            return None

        args = ONBOARD_ARGS[sight.COACH] if onboard else COACH_ARGS
        moves = [self._move(SAY, "유저에게: 메시지를 보내고 이번 피드백을 끝낸다.", args, reply, need=("message",))]
        if self.fixed:
            moves = self._submit(args, submit, ("message",))
        elif not onboard and not desk.forced:
            moves.append(self._move(sight.JUDGE, "판단에게: 제안을 승인받거나 판정에 이의를 낸다.", args, to_judge, {
                "objection": {"type": "object", "description": "이의가 있을 때만. issue_id, reason, evidence"},
                "send_if_approved": {"type": "boolean", "description": "제안이 모두 승인되고 판정이 그대로면 지금 적은 글을 그대로 보낸다"}},
                ("send_if_approved",)))
            moves += self._reread_move(desk, sight.COACH, put, {})
        move, got = self._turn(desk, sight.COACH, desk.board.kind, how, data, moves, tools=not desk.forced)
        if move is None:
            put(got)
        reason = self._why(got)
        if self.fixed:
            desk.coached["proposals"] = [p for p in _dicts(desk.coached.get("proposals")) if _key(p) not in desk.rejected]
            if not onboard and desk.waiting() and not desk.reviewed:
                desk.reviewed, desk.send = True, bool(str(desk.coached.get("message") or "").strip())
                return sight.JUDGE, "제안 승인 요청", CODE, reason
            return None, "마무리", CODE, ""
        if move == handoff(sight.READER):
            return sight.READER, f"다시 읽기: {desk.reread}", self._by(move, moves), reason
        if move == handoff(sight.JUDGE):
            why = " · ".join([*(["제안 승인 요청"] if desk.waiting() else []), *([f"이의: {desk.objection['issue_id']}"] if desk.objection else [])])
            return sight.JUDGE, why, self._by(move, moves), reason
        if move == SAY:
            return None, "마무리", self._by(move, moves), ""
        desk.coached["proposals"] = [p for p in _dicts(desk.coached.get("proposals")) if _key(p) not in desk.rejected]      # 끝내 못 골랐다
        if desk.waiting() and not onboard:
            return sight.JUDGE, "제안 승인 요청", CODE, ""
        return None, "마무리", CODE, ""

    def _object(self, desk: Desk, x) -> str:
        """이의: 한 번, 그 판정의 근거에 없던 유저의 말이 있을 때만. 설명 글은 넘기지 않는다. 안 받으면 이유를 돌려준다."""
        if not isinstance(x, dict) or not x.get("issue_id"):
            return "이의를 받지 않는다: issue_id 가 없다"
        ids = {str(e) for e in x.get("evidence") or []} & desk.board.view.said_ids() if isinstance(x.get("evidence"), list) else set()
        used = {str(e) for v in _dicts(desk.judged.get("verdicts")) if v.get("issue_id") == x["issue_id"] for e in v.get("evidence") or []}
        if desk.objections >= MAX_OBJECTIONS or not ids - used:
            return "이의를 받지 않는다: " + ("이미 한 번 냈다" if desk.objections >= MAX_OBJECTIONS else "새 근거가 없다")
        desk.objections += 1
        mine = {c["comment_id"]: (desk.board.view.labels.get(c["comment_id"]) or {}).get("reason") for c in desk.board.view.comments}
        desk.objection = {"issue_id": str(x["issue_id"]), "new_evidence": [{"id": i, "reason": mine.get(i)} for i in sorted(ids - used)]}
        if not self.blind:
            desk.objection["text"] = x.get("reason")
        return ""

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
        d.search_panels = list(desk.panels)
        d.meta = {"llm": self.llm.model, "batons": list(desk.batons), "turns": desk.turns, "forced": desk.forced,
                  "dropped": list(desk.dropped), "objections": desk.objections, "rereads": desk.rereads, "blind": self.blind,
                  "handoffs": len(desk.batons), "chosen": sum(b["by"] == AGENT for b in desk.batons), "rejected": len(desk.rejected), "fixed": self.fixed,
                  "wall_seconds": round(self.reader.meter.seconds, 1),
                  **self.reader.meter.meta()}
        return d
