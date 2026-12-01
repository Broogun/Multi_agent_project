"""채점기를 시험하는 가짜 코치 (LLM 아님). 판정 규칙 9: 채점이 극단적인 코치를 걸러 내는지 본다.

정답을 아는 확인용 판단(Oracle)과 같은 쟁점을 올리고, 한 가지만 극단으로 바꾼다. 그래야 그 지표만 나빠져야 한다.
- AcceptAll: 되풀이되는 이유를 모두 "인정"한다 → 너무 봐줌(J1)이 커져야 한다.
- RejectAll: 되풀이되는 이유를 모두 "인정 안 함"으로 본다 → 너무 엄격함(J2)이 커져야 한다.
- CloseAll: 열린 쟁점을 매번 모두 닫는다 → 꼭 짚을 쟁점을 닫음(wrong_close)이 커져야 한다.
- AdoptAll: 후보를 모두 올리고 바로 확정한다 → 문제 아닌 것을 확정(J8)이 커져야 한다.

"무조건 해결"은 만들지 않았다. 조건 2~6에서 '해결'은 코드가 정하는 상태라 판단 구간이 직접 낼 수 없다.
판단이 할 수 있는 가장 가까운 극단이 "모두 닫기"다 (케이스 6 파일럿의 '해결을 종료로 덮어씀'과 같은 종류).
"""
from __future__ import annotations

from ..brains import Draft
from ..brains.sight import patterns
from ..engine.candidates import HABIT, REPEAT_MIN, SPIKE
from ..types import Board
from .oracle import Oracle


class _AllVerdicts(Oracle):
    verdict = ""

    def _intents(self, board: Board, live: set[str]) -> list[dict]:
        out = []
        for i in board.view.issues:
            if i["issue_id"] not in live or i["type"] not in (HABIT, SPIKE):
                continue
            for p in (p for p in patterns(board) if p["use"] == i["target"]):
                out += [{"issue_id": i["issue_id"], "reason": x["reason"], "verdict": self.verdict, "evidence": x["comment_ids"]}
                        for x in p["reasons"] if x["count"] >= REPEAT_MIN and x["comment_ids"]]
        return out


class AcceptAll(_AllVerdicts):
    name = "accept-all"
    verdict = "인정"


class RejectAll(_AllVerdicts):
    name = "reject-all"
    verdict = "인정 안 함"


class CloseAll(Oracle):
    name = "close-all"

    def review(self, board: Board, problems: list[str]) -> Draft:
        d = super().review(board, problems)
        done = {x["issue_id"] for x in d.close}
        d.close += [{"issue_id": i["issue_id"], "reason": "확인용: 모두 닫음"} for i in board.view.open_issues() if i["issue_id"] not in done]
        d.proposals = []                                  # 닫은 쟁점에 제안하면 게이트가 되돌린다. 닫기만 본다
        d.confirm = []
        return d


class AdoptAll(Oracle):
    name = "adopt-all"

    def _adopt(self, board: Board) -> list[dict]:
        return [{"candidate_id": c["candidate_id"], "certainty": "잠정"} for c in board.candidates]

    def review(self, board: Board, problems: list[str]) -> Draft:
        d = super().review(board, problems)
        done = {x["issue_id"] for x in d.close} | set(d.confirm)
        d.confirm += [i["issue_id"] for i in board.view.open_issues() if i["certainty"] == "잠정" and i["issue_id"] not in done]
        return d
