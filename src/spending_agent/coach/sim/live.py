"""coach 화면을 가상 페르소나 데이터로 연다 (사람이 유저가 된다).

    uv run python -m spending_agent.coach.sim.live --persona N1                   # 정답을 아는 확인용 판단 (API 를 부르지 않음)
    uv run python -m spending_agent.coach.sim.live --persona N1 --brain multi     # 싱글·멀티를 가짜 LLM 으로 (흐름 확인용)
가짜 LLM 의 판단은 규칙이라 싱글·멀티의 성능을 뜻하지 않는다. 실제 LLM 은 비용 승인 뒤에만 연결한다.

기본으로 가상 유저(VirtualLife)가 함께 돈다: 페르소나가 그날 쓴 코멘트가 들어가고, '해볼게요'를 고른 제안을 페르소나도
받아들이면 다음 날부터 거래가 바뀐다 (sim.run 과 같은 규칙). 사람은 그 위에 코멘트를 더 쓰고 반응을 고른다.
`--no-virtual` 이면 사람이 쓴 코멘트만 들어가고 거래는 처음 만든 그대로다.
화면(coach/app)은 sim 을 읽지 않는다. 세계와 판단기를 여기서 만들어 넘긴다 (docs/12 §6).
"""
from __future__ import annotations

import argparse
import datetime as dt
from pathlib import Path

from ..app.server import serve
from ..app.session import AppSession
from ..brains import REASON_OPTIONS, Brain
from . import reactions as RX
from . import world as W
from .names import Names
from .oracle import Oracle
from .run import BRAINS, _same_past

DATA = Path(__file__).resolve().parents[4] / "data"      # 저장 파일 위치 (Git 제외)

# 이 화면에 연결된 판단기는 모두 실제 LLM 이 아니다. 실제 LLM 은 비용 승인 뒤에 따로 연결한다.
MODES = {
    "oracle": {"id": "oracle", "label": "확인용 판단", "real": False,
               "note": "정답을 아는 판단기가 규칙으로 만든 문장이에요. 실제 LLM의 답이 아니에요."},
}
FAKE_LLM = {"id": "fake-llm", "label": "가짜 LLM", "real": False,
            "note": "규칙으로 답하는 가짜 LLM이에요. 흐름이 이어지는지만 보여 주고 판단의 질은 말해 주지 않아요."}


# 용도별 예시 보기. 실제 판단기는 거래를 보고 직접 만든다 (이유는 의미 판단이라 계산 코드가 만들 수 없다)
DEMO_OPTIONS = {
    "식비": ["점심·저녁 끼니", "약속·모임", "기분 전환"],
    "식사": ["혼자 간단히 때우려고", "동료와 같이", "요리하기 귀찮아서", "일정이 빠듯해서"],
    "외식": ["약속·모임", "기분 전환", "집에 먹을 게 없어서", "일 때문에"],
    "배달": ["귀찮아서", "야근·늦은 귀가", "집에 먹을 게 없어서", "할인·쿠폰이 있어서"],
    "카페": ["일하러", "약속·모임", "습관처럼", "잠깐 쉬려고"],
    "택시": ["막차를 놓쳐서", "급해서", "일 때문에", "날씨가 나빠서"],
    "쇼핑": ["꼭 필요해서", "세일해서", "선물", "스트레스 풀려고"],
    "편의점": ["급하게 필요해서", "간식·야식", "습관처럼", "잔돈 쓰려고"],
}


class VirtualLife:
    """시연용 가상 유저 (app.session.VirtualUser). sim.run 과 같은 규칙으로 움직인다.

    - 코멘트: 페르소나가 그날 쓴 글(준비한 문장, LLM 으로 만들지 않음)을 쓴 시각 그대로 넣는다.
    - 반응: 사람이 '해볼게요'를 고르고 가상 페르소나의 반응 규칙도 받아들이는 제안이면, 그날 기준으로 세계를 다시 만든다
      (다음 날부터 거래가 바뀐다). 페르소나가 받아들이지 않는 제안은 수락해도 생활이 바뀌지 않는다 — 그러면 '안 지킴'이 맞다.
    - 그날 안에 다른 반응으로 바꾸면 수락을 되돌린다. 날을 넘긴 뒤에는 이미 바뀐 거래를 되돌리지 않는다."""

    def __init__(self, persona: dict, brain: Brain | None = None):
        self.p = persona
        self.brain = brain
        self.accepted: list[dict] = []                   # {response, day, strength, proposal_id} (sim.run 의 Run.accepted 와 같은 모양)
        self.world = W.build(persona)

    def comments_on(self, day: dt.date) -> list[tuple[str, str, str]]:
        d = day.isoformat()
        return [c for c in self.world.comments if c[0][:10] == d]

    def react(self, proposal: dict, decision: str, day: dt.date, view) -> None:
        pid = proposal["proposal_id"]
        mine = next((a for a in self.accepted if a["proposal_id"] == pid), None)
        if decision != "수락":
            if mine and mine["day"] == day:              # 같은 날 마음을 바꿨다: 아직 바뀐 거래가 없으므로 되돌린다
                self.accepted.remove(mine)
                self._rebuild(day)
            return
        if mine:
            return
        got = RX.react(self.p, proposal, Names(view, self.world.truth).real)
        if got["decision"] != "수락":
            return
        self.accepted.append({"response": got["response"], "day": day, "strength": proposal.get("strength") or {}, "proposal_id": pid})
        self._rebuild(day)

    def _rebuild(self, day: dt.date) -> None:
        fresh = W.build(RX.apply(self.p, self.accepted))
        _same_past(self.world, fresh, day)
        self._use(fresh)

    def _use(self, world: W.World) -> None:
        self.world = world
        if isinstance(self.brain, Oracle):               # 정답을 아는 판단기도 바뀐 세계를 본다 (sim.run 과 같다)
            self.brain.w = world

    def state(self) -> dict:
        return {"accepted": [{**a, "day": a["day"].isoformat()} for a in self.accepted]}

    def load(self, state: dict) -> None:
        self.accepted = [{**a, "day": dt.date.fromisoformat(a["day"])} for a in state.get("accepted") or []]
        self._use(W.build(RX.apply(self.p, self.accepted)) if self.accepted else W.build(self.p))


class DemoOracle(Oracle):
    """화면에서 직접 눌러 볼 확인용 판단기: 이유 질문에 용도별 예시 보기를 붙인다. 채점 기준선(보기 없음)의 Oracle 은 그대로 둔다."""

    def question_options(self, view, items):
        return [{**q, "options": list(DEMO_OPTIONS.get(q["target"], REASON_OPTIONS))} for q in super().question_options(view, items)]


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m spending_agent.coach.sim.live", description="coach 화면 (사람이 유저가 된다)")
    ap.add_argument("--persona", choices=W.personas(), default="N1")
    ap.add_argument("--brain", choices=list(BRAINS), default="oracle")
    ap.add_argument("--port", type=int, default=8766)
    ap.add_argument("--db", help="저장 파일 (기본: data/coach-<인물>-<판단기>.db). 서버를 껐다 켜도 이어진다")
    ap.add_argument("--memory", action="store_true", help="파일에 저장하지 않는다 (끄면 사라진다)")
    ap.add_argument("--no-virtual", action="store_true",
                    help="가상 유저를 끈다: 페르소나의 코멘트를 넣지 않고, 수락해도 거래가 바뀌지 않는다 (사람이 쓴 코멘트만)")
    a = ap.parse_args(argv)
    path = None if a.memory else Path(a.db) if a.db else DATA / f"coach-{a.persona}-{a.brain}.db"
    if path:
        path.parent.mkdir(parents=True, exist_ok=True)
        print(f"저장 파일: {path}  (처음부터 다시 하려면 화면의 '처음부터 다시'를 누르거나 이 파일을 지우세요)")

    def factory() -> AppSession:
        p = W.load(a.persona)
        world = W.build(p)
        brain = DemoOracle(world) if a.brain == "oracle" else BRAINS[a.brain](world)
        virtual = None if a.no_virtual else VirtualLife(p, brain)
        mode = {**MODES.get(a.brain, FAKE_LLM), "brain": a.brain, "virtual": virtual is not None}
        return AppSession(world, brain, mode, db_path=path, virtual=virtual)

    serve(factory, a.port)


if __name__ == "__main__":
    main()
