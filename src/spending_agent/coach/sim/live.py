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

# 이 화면에 연결된 판단기는 모두 실제 LLM 이 아니다. 실제 LLM 은 비용 승인 뒤에 따로 연결한다.
MODES = {
    "oracle": {"id": "oracle", "label": "확인용 판단", "real": False,
               "note": "정답을 아는 판단기가 규칙으로 만든 문장이에요. 실제 LLM의 답이 아니에요."},
}
FAKE_LLM = {"id": "fake-llm", "label": "가짜 LLM", "real": False,
            "note": "규칙으로 답하는 가짜 LLM이에요. 흐름이 이어지는지만 보여 주고 판단의 질은 말해 주지 않아요."}


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m spending_agent.coach.sim.live", description="coach 화면 (사람이 유저가 된다)")
    ap.add_argument("--persona", choices=W.personas(), default="N1")
    ap.add_argument("--brain", choices=list(BRAINS), default="oracle")
    ap.add_argument("--port", type=int, default=8766)
    ap.add_argument("--max-calls", type=int, help="운영 중 피드백 한 번에 부를 수 있는 LLM 호출 수 (싱글·멀티 판단기만)")
    ap.add_argument("--max-seconds", type=float, help="피드백 한 번에 LLM 호출에 쓸 수 있는 시간(초)")
    ap.add_argument("--max-tokens", type=int, help="피드백 한 번에 쓸 수 있는 토큰 (입력 + 출력)")
    a = ap.parse_args(argv)
    limits = None
    if any(v is not None for v in (a.max_calls, a.max_seconds, a.max_tokens)):
        try:
            from ..brains.loop import RunLimits  # 한도 기능이 있는 코드에서만 쓴다 (옵션을 안 쓰면 불러오지 않는다)
        except ImportError:
            ap.error("이 코드에는 실행 한도(RunLimits)가 없다")
        limits = RunLimits(a.max_calls, a.max_seconds, a.max_tokens)
        if not hasattr(BRAINS[a.brain](W.build(W.load(a.persona))), "set_limits"):
            ap.error("--max-* 는 싱글·멀티 판단기(--brain single, multi 등)에서만 쓸 수 있다")

    def factory() -> AppSession:
        world = W.build(W.load(a.persona))
        brain = BRAINS[a.brain](world)
        if limits:
            # 온보딩은 한도 없이 정상으로 하고 그 뒤 피드백부터 한도를 건다 (한도를 다 쓴 모습을 보려는 시연용)
            first = brain.onboarding

            def onboarding(board, problems):
                out = first(board, problems)
                brain.set_limits(limits)
                return out
            brain.onboarding = onboarding
        return AppSession(world, brain, {**MODES.get(a.brain, FAKE_LLM), "brain": a.brain})

    serve(factory, a.port)


if __name__ == "__main__":
    main()
