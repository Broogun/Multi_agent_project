"""coach 화면을 가상 페르소나 데이터로 연다 (사람이 유저가 된다).

    uv run python -m spending_agent.coach.sim.live --persona N1                   # 정답을 아는 확인용 판단 (API 를 부르지 않음)
    uv run python -m spending_agent.coach.sim.live --persona N1 --brain multi     # 싱글·멀티를 가짜 LLM 으로 (흐름 확인용)
가짜 LLM 의 판단은 규칙이라 싱글·멀티의 성능을 뜻하지 않는다. 실제 LLM 은 비용 승인 뒤에만 연결한다.
화면(coach/app)은 sim 을 읽지 않는다. 세계와 판단기를 여기서 만들어 넘긴다 (docs/12 §6).
"""
from __future__ import annotations

import argparse

from ..app.server import serve
from ..app.session import AppSession
from . import world as W
from .run import BRAINS


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m spending_agent.coach.sim.live", description="coach 화면 (사람이 유저가 된다)")
    ap.add_argument("--persona", choices=W.personas(), default="N1")
    ap.add_argument("--brain", choices=list(BRAINS), default="oracle")
    ap.add_argument("--port", type=int, default=8766)
    a = ap.parse_args(argv)

    def factory() -> AppSession:
        world = W.build(W.load(a.persona))
        return AppSession(world, BRAINS[a.brain](world))

    serve(factory, a.port)


if __name__ == "__main__":
    main()
