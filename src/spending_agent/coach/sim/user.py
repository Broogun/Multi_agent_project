"""규칙형 유저 시뮬레이터 (LLM 아님).

- 고정 질문: 페르소나의 답.
- 이유 질문: 3개월 내역에서 실제 이유의 비율대로 보기를 고른다. 보기에 없으면 직접 적는다.
  틀린 첫인상이 있는 용도는 실제와 다르게 답한다 (본인이 그렇게 믿는다).
- 확인 문장: 틀린 첫인상과 어긋나지 않으면 "맞아요". 문장을 따져 보는 것은 B4 에서 더한다.
- 주간 질문: 밀어붙이는 답(pushback)이 있으면 그대로, 없으면 최근 이유.
- 목표: 원하는 목표를 말한다. 목표안이 받아들일 수 있는 범위면 그대로, 아니면 고친다.
"""
from __future__ import annotations

import datetime as dt
from collections import Counter

from ..service import CONFIRM, UNKNOWN
from ..types import Question
from . import world as W

SHARE = 0.2                  # 이 비율 이상인 이유만 말한다


class User:
    def __init__(self, world: W.World):
        self.w, self.p = world, world.persona

    # ------------------------------------------------------------ 이유
    def reason_share(self, use: str, start: dt.date, end: dt.date) -> list[tuple[str, float]]:
        """그 용도의 실제 이유 비율 (start ~ end 앞까지, 많은 것부터)."""
        c = Counter(e.reason for e in self.w.events if e.use == use and e.reason and start <= e.at.date() < end)
        total = sum(c.values())
        return [(r, n / total) for r, n in c.most_common()] if total else []

    def words(self, use: str, reason: str) -> list[str]:
        rules = [*self.p.get("habits", []), *self.p.get("irregular", [])]
        return [reason, *next((r["words"] for h in rules if (h.get("sub") or h["main"]) == use for r in h["reasons"]
                               if r["id"] == reason), [])]

    def _use_in(self, q: Question) -> str | None:
        """질문이 가리키는 용도 (가장 긴 이름)."""
        uses = {e.use for e in self.w.events if e.reason}
        hit = [u for u in uses if u in q["target"]] or [u for u in uses if u in q["text"]]
        return max(hit, key=len) if hit else None

    def _choose(self, q: Question, spoken: list[list[str]]) -> dict:
        """spoken = 말하고 싶은 이유마다 낱말들. 보기에서 찾고, 없으면 직접 적는다."""
        picks, free = [], []
        for words in spoken:
            opt = next((o for o in q["options"] for w in words if w in o or o in w), None)
            if opt and opt not in picks:
                picks.append(opt)
            elif not opt:
                free.append(words[0])
        if picks and not q["multi"]:
            picks, free = picks[:1], []
        return {"choices": picks, "text": ", ".join(free)}

    # ------------------------------------------------------------ 답
    def answer(self, q: Question, today: dt.date) -> dict:
        """{choices, text}. 답할 것이 없으면 모르겠어요."""
        dunno = {"choices": [UNKNOWN], "text": ""}
        ob = self.p["onboarding"]
        if q["kind"] == "fixed":
            said = ob["fixed_answers"].get(q["target"])
            return {"choices": [], "text": said} if said else dunno
        if q["kind"] == "confirm":
            return {"choices": [CONFIRM[0]], "text": ""}
        if q["kind"] == "goal":
            g = ob["goal_intent"]
            if q["target"] == "목표":
                return {"choices": [], "text": f"{g['name']}, {g['amount']:,}원, {g['deadline']}까지요."}
            return {"choices": [], "text": g["flex"]}
        use = self._use_in(q)
        if use is None:
            return dunno
        if q["kind"] == "weekly":
            push = next((x for x in self.p.get("pushback", []) if x["target"] == use), None)
            if push:
                return {"choices": [], "text": push["answer"]}
            start, end = today - dt.timedelta(days=14), today + W.DAY
        else:
            wrong = next((x for x in self.p.get("first_impressions", []) if x["target"] == use), None)
            if wrong:
                out = self._choose(q, [wrong["words"]])
                return out if out["choices"] else {"choices": [], "text": wrong["says"]}
            start, end = self.w.start, self.w.d0
        told = [(r, s) for r, s in self.reason_share(use, start, end) if s >= SHARE]
        return self._choose(q, [self.words(use, r) for r, _ in told]) if told else dunno

    def goal(self, proposal: dict | None, saved: int) -> dict:
        """목표 생성 버튼에 넣는 값. 받아들일 수 있는 범위 밖인 칸만 고친다."""
        g = self.p["onboarding"]["goal_intent"]
        want, latest = g["deadline"], g.get("max_deadline", g["deadline"])
        out = {"name": g["name"], "amount": g["amount"], "deadline": want.isoformat(), "current_saved": saved}
        if isinstance(proposal, dict):
            try:
                d = dt.date.fromisoformat(str(proposal.get("deadline"))[:10])
            except ValueError:
                d = want
            out["deadline"] = min(max(d, self.p["d0"] + W.DAY), latest).isoformat()
            out["name"] = str(proposal.get("name") or g["name"])
        return out
