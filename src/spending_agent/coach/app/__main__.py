"""coach 화면 실행.

    uv run python -m spending_agent.coach.app --persona N1                   # 정답을 아는 확인용 판단 (API 를 부르지 않음)
    uv run python -m spending_agent.coach.app --persona N1 --brain multi     # 싱글·멀티를 가짜 LLM 으로 (흐름 확인용)
가짜 LLM 의 판단은 규칙이라 싱글·멀티의 성능을 뜻하지 않는다. 실제 LLM 은 비용 승인 뒤에만 연결한다.
"""
from __future__ import annotations

import argparse

from ..sim import world as W
from ..sim.run import BRAINS
from .server import serve
from .session import AppSession


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m spending_agent.coach.app", description="coach 화면 (사람이 유저가 된다)")
    ap.add_argument("--persona", choices=W.personas(), default="N1")
    ap.add_argument("--brain", choices=list(BRAINS), default="oracle")
    ap.add_argument("--port", type=int, default=8766)
    a = ap.parse_args(argv)
    serve(lambda: AppSession(a.persona, BRAINS[a.brain]), a.port)


if __name__ == "__main__":
    main()
