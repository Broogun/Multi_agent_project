"""싱글: LLM 하나가 말 읽기 → 판단 → 제안 → 메시지를 모두 한다 (docs/12 §3.1).

피드백마다 대화를 새로 시작한다. 지난 일은 장부·판정·맥락·제안으로만 이어진다. 게이트가 되돌리면 같은 대화에 이어서 고친다.
"""
from __future__ import annotations

from ...baseline.llm import LLM
from ..engine import Engine
from ..types import Board, Comment, ReasonLabel, View
from . import Draft, gates, prompts, sight, toolbox
from .loop import Meter, talk

LABEL_BATCH = 40
DRAFT_KEYS = ("adopt", "confirm", "close", "verdicts", "proposals", "questions", "contexts", "relabels", "addressed", "states", "kept", "tone_level")


def to_draft(data: dict, **more) -> Draft:
    """LLM 이 낸 JSON → Draft. 빠진 칸은 빈 목록이고, 형식이 틀린 것은 게이트가 막는다."""
    d = Draft(**{k: data[k] for k in DRAFT_KEYS if data.get(k) is not None}, goal_proposal=data.get("goal_proposal"),
              message=data.get("message") or "", **more)
    if isinstance(d.adopt, list):                                  # 온보딩에서는 적지 않아도 잠정이다
        d.adopt = [{"certainty": "잠정", **x} if isinstance(x, dict) else x for x in d.adopt]
    return d


class Reader:
    """유저의 말을 읽는 일: 싱글은 싱글이, 멀티는 유저 이해가 한다. 프롬프트와 자료는 같다."""

    def __init__(self, llm: LLM, role: str):
        self.llm, self.role = llm, role
        self.meter, self._key = Meter(), ""
        self._at, self._contexts = "", []                           # 이번 피드백에서 코멘트를 읽으며 알게 된 맥락

    def start(self, key: str) -> None:
        """호출 수를 피드백마다 새로 센다 (코멘트 읽기부터 되돌림까지가 한 번)."""
        if key != self._key:
            self.meter, self._key = Meter(), key

    def _ask(self, name: str, how: str, data: dict) -> dict:
        talk_ = [{"role": "user", "text": prompts.task(name, how, data)}]
        return talk(self.llm, self.role, prompts.system(self.role), talk_, [], self.meter, [])

    def question_options(self, view: View, items: list[dict]) -> list[dict]:
        self.start("onboarding")
        data = {"items": [{k: v for k, v in i.items() if k != "tx"} for i in items], "answers": sight.answers(view)}
        return self._ask("질문 만들기", prompts.QUESTIONS, data).get("questions") or []

    def confirm_statements(self, view: View) -> list[dict]:
        self.start("onboarding")
        data = {"facts": sight.facts(view, cashflow=False), "answers": sight.answers(view)}
        return self._ask("확인 문장 만들기", prompts.CONFIRM, data).get("statements") or []

    def label(self, view: View, comments: list[Comment], known_reasons: list[str]) -> list[ReasonLabel]:
        self.start(view.cutoff)
        out, names, self._at, self._contexts = [], list(known_reasons), view.cutoff, []
        for n in range(0, len(comments), LABEL_BATCH):
            part = comments[n:n + LABEL_BATCH]
            data = {"today": view.today, "known_reasons": names, "comments": sight.comments(view, part, amount=False),
                    "contexts": sight.contexts(view, names_only=False)}
            got = self._ask("코멘트 읽기", prompts.LABEL, data)
            labels = [x for x in got.get("labels") or [] if isinstance(x, dict)] if isinstance(got.get("labels"), list) else []
            names = sorted({*names, *(str(x["reason"]) for x in labels if x.get("reason"))})     # 다음 묶음에서도 같은 이름을 쓰게
            out += labels
            self._contexts += got["contexts"] if isinstance(got.get("contexts"), list) else []
        return out                                                  # type: ignore[return-value]

    def contexts(self, view: View) -> list[dict]:
        """label 에서 알게 된 맥락 중 쓸 수 있는 것. 코멘트 ID 가 틀린 것은 버린다 (되돌릴 만큼 중요하지 않다)."""
        said = view.said_ids()
        return [x for x in self._contexts if self._at == view.cutoff and isinstance(x, dict) and gates.good_context(x, said)]


class SingleBrain:
    name = "single"

    def __init__(self, llm: LLM, engine: Engine, own_states: bool = False):
        self.llm, self.engine, self.own_states = llm, engine, own_states
        if own_states:
            self.name = "single-own"                                # 상태·이행·말투도 스스로 정하는 조건 (docs/12 §4.2 ①)
        self.reader = Reader(llm, sight.SINGLE)
        self.question_options, self.confirm_statements, self.label = self.reader.question_options, self.reader.confirm_statements, self.reader.label
        self._talk: list[dict] = []
        self._seen: list = []

    def onboarding(self, board: Board, problems: list[str]) -> Draft:
        self.reader.start("onboarding")
        return self._judge(board, problems, "온보딩", prompts.SINGLE_ONBOARD)

    def review(self, board: Board, problems: list[str]) -> Draft:
        self.reader.start(board.view.cutoff)
        return self._judge(board, problems, board.kind, prompts.SINGLE_OWN if board.own_states else prompts.SINGLE_REVIEW)

    def _judge(self, board: Board, problems: list[str], name: str, how: str) -> Draft:
        if problems:
            self._talk.append({"role": "user", "text": prompts.fix(problems)})
        else:
            data = sight.for_single(board)
            self._talk, self._seen = [{"role": "user", "text": prompts.task(name, how, data)}], []
        got = talk(self.llm, sight.SINGLE, prompts.system(sight.SINGLE, board.own_states), self._talk,
                   toolbox.build(sight.SINGLE, board, self.engine), self.reader.meter, self._seen)
        d = to_draft(got, seen=list(self._seen))
        have = {(x.get("ref"), x.get("text")) for x in d.contexts if isinstance(x, dict)} if isinstance(d.contexts, list) else set()
        if isinstance(d.contexts, list):
            d.contexts = [*d.contexts, *(x for x in self.reader.contexts(board.view) if (x.get("ref"), x.get("text")) not in have)]
        d.meta = {"llm": self.llm.model, **self.reader.meter.meta()}
        return d
