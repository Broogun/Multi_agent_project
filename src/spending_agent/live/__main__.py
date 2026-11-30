"""라이브 데모 실행.

    uv run --with openai python -m spending_agent.live --persona P1 --llm openai        # 실제 모델 (2명 구조)
    uv run python -m spending_agent.live --llm dry                                      # API 없이 화면만 확인
옵션: --plans fake|live|off (요금제 비교 데이터), --port 8765, --model
"""
from __future__ import annotations

import argparse
import os

from ..agent import duo, swarm
from ..baseline.__main__ import DEFAULT_MODEL
from ..search import smartchoice
from .server import serve
from .session import LiveSession


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m spending_agent.live", description="사람이 유저가 되는 라이브 데모")
    ap.add_argument("--persona", default="P1")
    ap.add_argument("--llm", choices=["dry", "openai"], default="openai")
    ap.add_argument("--model", default=os.environ.get("BASELINE_MODEL", DEFAULT_MODEL))
    ap.add_argument("--plans", choices=["fake", "live", "off"], default="fake")
    ap.add_argument("--port", type=int, default=8765)
    a = ap.parse_args(argv)

    def factory() -> LiveSession:
        if a.llm == "dry":
            llm = swarm.dry_run_llm()
        else:
            from ..baseline.llm import OpenAIResponses
            llm = OpenAIResponses(a.model)
        search = {"fake": smartchoice.fake_search, "live": smartchoice.search, "off": None}[a.plans]
        return LiveSession(a.persona, duo.DuoAgent(llm, plan_search=search))

    serve(factory, a.port)


if __name__ == "__main__":
    main()
