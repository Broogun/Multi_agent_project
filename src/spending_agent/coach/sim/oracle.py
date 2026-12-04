"""정답을 아는 확인용 판단 (LLM 아님). 데이터와 흐름이 이야기대로 되는지 볼 때만 쓴다. 비교 대상이 아니다.

- 코멘트의 이유를 정답대로 붙인다 (모호한 코멘트는 비운다).
- 정답에서 must·may 인 후보를 채택하고 no 는 채택하지 않는다.
- 확정: 정기결제·새 결제·큰 지출은 다음 주, 습관·이유는 이유를 단 코멘트가 3건 모이면.
- 정답의 close 시점이 지나면 종료한다.
- 확정된 쟁점에 반응 규칙이 받아들일 제안을 한 번씩 한다. 용도의 쟁점 안에서 되풀이되는 의도(정답의 이유 반복)는 인정하지 않고 그 의도에 제안한다.
"""
from __future__ import annotations

import datetime as dt

from ..brains import Draft, EmptyBrain
from ..brains.sight import patterns
from ..engine.candidates import BIG, DUPLICATE, HABIT, NEW, PRICE, REPEAT, REPEAT_MIN, SEP, SPIKE
from ..types import Board, Comment, Issue, ReasonLabel, View
from . import world as W

CONFIRM_COMMENTS = 3
SURE = (DUPLICATE, PRICE, NEW, BIG)
STRENGTH = {"줄이기": {"per_week": 1}, "상한 정하기": {"amount": 30000}, "저축 늘리기": {"amount": 50000}}


class Oracle(EmptyBrain):
    name = "oracle"

    def __init__(self, world: W.World):
        self.w, self.p = world, world.persona
        self.proposed: set[str] = set()

    def _truth(self, kind: str, target: str) -> dict | None:
        return next((i for i in self.p["issues"] if i["type"] == kind and i["target"] == target), None)

    def label(self, view: View, comments: list[Comment], known_reasons: list[str]) -> list[ReasonLabel]:
        notes = self.w.truth["comments"]
        return [ReasonLabel(comment_id=c["comment_id"], purpose=None, reason=notes.get(c["tx_id"], {}).get("reason")) for c in comments]

    def _adopt(self, board: Board) -> list[dict]:
        out = []
        for c in board.candidates:
            t = self._truth(c["type"], c["target"])
            if t and t["adopt"] == "may" and c["type"] == HABIT and not any(
                    x["use"] == c["target"] and x["verdict"] == "설명 안 됨" for x in self.w.truth["tx"].values()):
                continue                                      # 모두 설명되는 습관은 올리지 않는다 (나중의 급증을 따로 볼 수 있게)
            if t and t["adopt"] != "no":
                out.append({"candidate_id": c["candidate_id"], "certainty": "잠정"})
        return out

    def onboarding(self, board: Board, problems: list[str]) -> Draft:
        g = self.p["onboarding"]["goal_intent"]
        last = g.get("max_deadline", g["deadline"])
        return Draft(adopt=self._adopt(board), goal_proposal={"name": g["name"], "amount": g["amount"], "deadline": last.isoformat()},
                     message="내역을 확인했어요.")

    def review(self, board: Board, problems: list[str]) -> Draft:
        v, today = board.view, dt.date.fromisoformat(board.view.today)
        solved = {e["issue_id"] for e in board.ledger if e["status"] == "해결"}
        close = []
        for i in v.open_issues():                            # 해결로 계산된 것도 상황이 끝난 것이면 종료로 바꾼다
            t = self._truth(i["type"], i["target"])
            if t and "close" in t and today >= t["close"]["after"]:
                close.append({"issue_id": i["issue_id"], "reason": t["close"]["reason"]})
        closing = {x["issue_id"] for x in close}
        live = [i for i in v.open_issues() if i["issue_id"] not in solved]
        confirm = [i["issue_id"] for i in live if i["certainty"] == "잠정" and i["issue_id"] not in closing and self._sure(i, v)]
        sure = [i for i in live if (i["certainty"] == "확정" or i["issue_id"] in confirm) and i["issue_id"] not in closing]
        found = self._intents(board, {i["issue_id"] for i in live if i["issue_id"] not in closing})
        return Draft(adopt=self._adopt(board), confirm=confirm, close=close, verdicts=found, proposals=self._proposals(sure, found), message="이번 점검이에요.")

    def _intents(self, board: Board, live: set[str]) -> list[dict]:
        """용도의 쟁점 안에서 되풀이되는, 짚어야 할 의도 (정답의 이유 반복)를 인정하지 않는다."""
        out = []
        for i in board.view.issues:
            if i["issue_id"] not in live or i["type"] not in (HABIT, SPIKE):
                continue
            for p in (p for p in patterns(board) if p["use"] == i["target"]):
                out += [{"issue_id": i["issue_id"], "reason": x["reason"], "verdict": "인정 안 함", "evidence": x["comment_ids"]} for x in p["reasons"]
                        if x["count"] >= REPEAT_MIN and x["comment_ids"] and (self._truth(REPEAT, f"{p['use']}{SEP}{x['reason']}") or {}).get("adopt") in ("must", "may")
                        and self._bad(p["use"], x["reason"])]
        return out

    def _bad(self, use: str, reason: str) -> bool:
        return any(t["use"] == use and t["reason"] == reason and t["verdict"] == "설명 안 됨" for t in self.w.truth["tx"].values())

    def _sure(self, i: Issue, v: View) -> bool:
        if i["type"] in SURE or i["type"] == REPEAT:         # 이유 반복은 후보가 될 때 이미 3번이다
            return True
        tx = {r["거래ID"] for r in v.rows if (r["소분류"] or r["대분류"]) == i["target"]}
        said = {c["tx_id"] for c in v.comments if (v.labels.get(c["comment_id"]) or {}).get("reason")}
        return i["type"] in (HABIT, SPIKE) and len(tx & said) >= CONFIRM_COMMENTS

    def _proposals(self, issues: list[Issue], found: list[dict]) -> list[dict]:
        """쟁점마다 반응 규칙이 받아들이는 제안 하나 (한 번씩). 되풀이되는 의도가 있으면 그것에."""
        out = []
        for i in issues:
            names = [f"{i['target']}{SEP}{x['reason']}" for x in found if x["issue_id"] == i["issue_id"]] or [i["target"]]
            if i["type"] == DUPLICATE:                        # 중복은 실제로 해지할 가맹점 이름으로
                names = [m["desc"] for m in self.p["monthly"] if m.get("sub") == i["target"]]
            for name in names:
                r = next((x for x in self.p["responses"] if any(w in name for w in x["words"]) and x.get("accept")), None)
                if r is None or r["id"] in self.proposed or len(out) >= 3 or "목표" in r["words"]:
                    continue
                if i["type"] == HABIT and SEP not in name and any(
                        x["type"] == REPEAT and x["target"].startswith(i["target"]) and x["adopt"] == "must" for x in self.p["issues"]):
                    continue                                  # 이유가 갈리는 용도는 이유가 확인된 쟁점에서 제안한다
                a = r["accept"][0]["action"]
                self.proposed.add(r["id"])
                out.append({"issue_id": i["issue_id"], "target": name, "action": a, "strength": STRENGTH.get(a, {}), "text": f"{name} {a}"})
        return out
