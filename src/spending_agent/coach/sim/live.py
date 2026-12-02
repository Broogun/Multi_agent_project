"""coach 화면을 가상 페르소나 데이터로 연다 (사람이 유저가 된다).

    uv run python -m spending_agent.coach.sim.live --persona N1                   # 정답을 아는 확인용 판단 (API 를 부르지 않음)
    uv run python -m spending_agent.coach.sim.live --persona N1 --brain multi     # 싱글·멀티를 가짜 LLM 으로 (흐름 확인용)
가짜 LLM 의 판단은 규칙이라 싱글·멀티의 성능을 뜻하지 않는다. 실제 LLM 은 비용 승인 뒤에만 연결한다.
화면(coach/app)은 sim 을 읽지 않는다. 세계와 판단기를 여기서 만들어 넘긴다 (docs/12 §6).
"""
from __future__ import annotations

import argparse
from pathlib import Path

from ..app.server import serve
from ..app.session import AppSession
from ..brains import REASON_OPTIONS
from . import world as W
from .oracle import Oracle
from .run import BRAINS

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
    a = ap.parse_args(argv)
    path = None if a.memory else Path(a.db) if a.db else DATA / f"coach-{a.persona}-{a.brain}.db"
    if path:
        path.parent.mkdir(parents=True, exist_ok=True)
        print(f"저장 파일: {path}  (처음부터 다시 하려면 화면의 '처음부터 다시'를 누르거나 이 파일을 지우세요)")

    def factory() -> AppSession:
        world = W.build(W.load(a.persona))
        brain = DemoOracle(world) if a.brain == "oracle" else BRAINS[a.brain](world)
        return AppSession(world, brain, {**MODES.get(a.brain, FAKE_LLM), "brain": a.brain}, db_path=path)

    serve(factory, a.port)


if __name__ == "__main__":
    main()
