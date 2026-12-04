"""케이스 7: 2명 단방향 멀티(판단 → 코치).

    Judge (블라인드: 거래·이유 이름·횟수·Q&A 답, 일일 코멘트 원문 차단)
      ↓ (단방향, 핸드오프·승인 왕복 없음)
    Coach (원문 + 판정 결과 + 격리 검색 도구 → 제안·질문·메시지·목표안)
      ↓
    공통 게이트 (gates.py: 숫자·보호 지출·쿨다운·인정 이유 감축 차단)

- 3명 스웜(multi.py)에서 별도 Reader 턴·자율 바통·Judge 제안 승인 왕복을 제거하고,
  핵심 견제인 '블라인드 판단 ↔ 대화 창구 분리'만 단방향 2호출로 남긴 최소 멀티 구조다.
- 코멘트 의도 묶기(label)·온보딩 보기/확인 문장은 다른 케이스와 동일한 공용 Reader 가 맡는다.
"""
from __future__ import annotations

from typing import Any

from ...baseline.llm import LLM
from ..engine import Engine
from ..types import Board
from . import Draft, gates, prompts, sight, toolbox
from .loop import talk
from .search_tools import PlanFetcher, build_search_tools
from .single import Reader, to_draft

JUDGE_KEYS = ("adopt", "confirm", "close", "reopen", "verdicts")
COACH_KEYS = ("proposals", "questions", "addressed", "message", "goal_proposal")


def _dicts(x) -> list[dict]:
    return [i for i in x if isinstance(i, dict)] if isinstance(x, list) else []


class DuoBrain:
    """케이스 7: 2명 단방향 (블라인드 Judge → Coach)."""

    name = "duo"

    def __init__(
        self,
        llm: LLM,
        engine: Engine,
        *,
        blind: bool = True,
        plan_fetcher: PlanFetcher | None = None,
        searcher: Any = None,
    ):
        self.llm, self.engine, self.blind = llm, engine, blind
        self.plan_fetcher, self.searcher = plan_fetcher, searcher
        self.reader = Reader(llm, sight.READER)
        self.question_options = self.reader.question_options
        self.confirm_statements = self.reader.confirm_statements
        self.label = self.reader.label
        self._cutoff: str = ""
        self._judged: dict = {}
        self._coached: dict = {}
        self._contexts: list[dict] = []
        self._seen: list = []
        self._panels: list[dict] = []
        self._batons: list[dict] = []

    def onboarding(self, board: Board, problems: list[str]) -> Draft:
        self.reader.start("onboarding")
        return self._run(board, problems)

    def review(self, board: Board, problems: list[str]) -> Draft:
        self.reader.start(board.view.cutoff)
        return self._run(board, problems)

    def _run(self, board: Board, problems: list[str]) -> Draft:
        retry = bool(problems and self._cutoff == board.view.cutoff)
        p_judge: list[str] = []
        p_coach: list[str] = []
        if retry:
            prev = self._draft(board)
            bad = set() if gates.shape_problems(prev) else set(gates.ledger_problems(prev, board))
            p_judge = [p for p in problems if p in bad]
            p_coach = [p for p in problems if p not in bad]
            entry = sight.JUDGE if p_judge else sight.COACH
            self._batons.append({"turn": len(self._batons) + 1, "who": "gate", "next": entry,
                                 "why": "; ".join(problems)[:200], "by": "code"})
        else:
            self._cutoff = board.view.cutoff
            self._judged, self._coached = {}, {}
            self._contexts = self.reader.contexts(board.view)
            self._seen, self._panels, self._batons = [], [], []
            entry = sight.JUDGE

        if entry == sight.JUDGE:
            self._judged = self._judge(board, p_judge)
            self._batons.append({"turn": len(self._batons) + 1, "who": sight.JUDGE, "next": sight.COACH,
                                 "why": "판정", "by": "code"})
        self._coached = self._coach(board, self._judged, p_coach)
        self._batons.append({"turn": len(self._batons) + 1, "who": sight.COACH, "next": "user",
                             "why": "마무리", "by": "code"})
        return self._draft(board)

    def _judge(self, board: Board, problems: list[str]) -> dict:
        data = sight.for_judge(board, self.blind, include_answers=True)
        data["contexts"] = [*data["contexts"], *({k: c.get(k) for k in ("text", "start", "end", "ref")} for c in self._contexts)]
        how = prompts.DUO_JUDGE_ONBOARD if board.kind == "onboarding" else prompts.DUO_JUDGE_REVIEW
        if problems:
            how = f"{how}\n{prompts.fix(problems)}"
        talk_ = [{"role": "user", "text": prompts.task(board.kind, how, data)}]
        kit = toolbox.build(sight.JUDGE, board, self.engine, self.blind)
        got = talk(self.llm, sight.JUDGE, prompts.system(sight.JUDGE), talk_, kit, self.reader.meter, [])
        judged = {k: got.get(k) for k in JUDGE_KEYS if got.get(k) is not None}
        if isinstance(judged.get("adopt"), list):
            judged["adopt"] = sight.hydrate_missed_adopts(judged["adopt"], board)
        return judged

    def _coach(self, board: Board, judged: dict, problems: list[str]) -> dict:
        data = sight.for_coach(board, {k: judged.get(k, []) for k in JUDGE_KEYS}, self.blind)
        data["contexts"] = [*data["contexts"], *self._contexts]
        if (moved := self._changed(board, judged)):
            data["changed"] = moved
        if self._panels:
            data["search_panel_ids"] = [p["panel_id"] for p in self._panels]
        how = prompts.DUO_COACH_ONBOARD if board.kind == "onboarding" else prompts.DUO_COACH_REVIEW
        if problems:
            how = f"{how}\n{prompts.fix(problems)}"
        talk_ = [{"role": "user", "text": prompts.task(board.kind, how, data)}]
        kit = toolbox.build(sight.COACH, board, self.engine, self.blind)
        if board.kind != "onboarding":
            kit = [*kit, *build_search_tools(self._panels, plan_fetcher=self.plan_fetcher, searcher=self.searcher)]
        got = talk(self.llm, sight.COACH, prompts.system(sight.COACH), talk_, kit, self.reader.meter, self._seen)
        return {k: got.get(k) for k in COACH_KEYS if got.get(k) is not None}

    @staticmethod
    def _changed(board: Board, judged: dict) -> list[dict]:
        if board.kind != "monthly":
            return []
        old = {(v["issue_id"], v["reason"]): v["verdict"] for v in sight.verdicts(board.view)}
        heads = {i["issue_id"]: i["target"] for i in board.view.issues}
        return [{"issue_id": v["issue_id"], "target": heads.get(v["issue_id"]), "reason": v.get("reason"),
                 "was": old[k], "now": v.get("verdict")}
                for v in _dicts(judged.get("verdicts"))
                if (k := (v.get("issue_id"), v.get("reason"))) in old and old[k] != v.get("verdict") and heads.get(v["issue_id"])]

    def _draft(self, board: Board) -> Draft:
        questions = self._coached.get("questions") or []
        if isinstance(questions, list) and board.kind != "onboarding":
            asked = " ".join(f"{q.get('target')} {q.get('text')}" for q in _dicts(questions))
            for c in self._changed(board, self._judged):
                if str(c["target"]) not in asked and len(questions) < gates.MAX_QUESTIONS:
                    questions = [*questions, {"target": c["target"], "text": f"{c['target']}에 '{c['reason']}'이라고 하셨던 것, 요즘도 같은 이유인가요?",
                                              "options": ["네, 같아요", "다른 이유예요"], "multi": False}]
        data = {**{k: self._judged.get(k) for k in JUDGE_KEYS}, **{k: self._coached.get(k) for k in COACH_KEYS},
                "questions": questions, "contexts": list(self._contexts), "relabels": []}
        if board.kind == "onboarding":
            data |= {"proposals": None, "questions": None}
        d = to_draft(data, seen=list(self._seen))
        d.search_panels = list(self._panels)
        d.meta = {
            "llm": self.llm.model, "batons": list(self._batons), "turns": len(self._batons), "forced": False,
            "dropped": [], "objections": 0, "rereads": 0, "blind": self.blind,
            "handoffs": len(self._batons), "chosen": 0, "rejected": 0, "fixed": True,
            "wall_seconds": round(self.reader.meter.seconds, 1),
            **self.reader.meter.meta(),
        }
        return d
