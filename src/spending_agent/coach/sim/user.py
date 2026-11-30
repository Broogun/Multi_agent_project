"""규칙형 유저 시뮬레이터 (LLM 아님).

- 고정 질문: 페르소나의 답.
- 이유 질문: 3개월 내역에서 실제 이유의 비율대로 보기를 고른다. 낱말이 같거나 뜻이 비슷한 말(페르소나의 hints)이 들어 있으면 맞는 보기다.
  가장 큰 이유에 맞는 보기가 없으면 그것 하나만 직접 적는다 (보기가 나쁠수록 정보가 더 들어오면 안 되고, 큰 이유를 빼고 말하지도 않는다).
  틀린 첫인상이 있는 용도는 실제와 다르게 답한다 (본인이 그렇게 믿는다).
- 확인 문장: 문장에 나온 이유가 본인이 믿는 것과 맞으면 "맞아요", 아니면 "아니에요". 이유가 없는 문장은 "맞아요".
  틀린 첫인상이 있는 용도는 실제와 다른 이유를 믿는다. 문장의 숫자는 코드가 낸 것이라 따지지 않는다.
- 주간 질문: 정기결제를 쓰는지 물으면 페르소나의 usage 대로 답한다. 밀어붙이는 답(pushback)이 있으면 그대로, 없으면 최근 이유.
- 목표: 원하는 목표를 말한다. 목표안이 받아들일 수 있는 범위면 그대로, 아니면 고친다.
"""
from __future__ import annotations

import datetime as dt
from collections import Counter

from ..service import CONFIRM, UNKNOWN
from ..types import Question
from . import world as W

SHARE = 0.2                  # 이 비율 이상인 이유만 말한다
RARE = 0.1                   # 이 비율이 안 되는 이유를 주된 이유처럼 말하면 "아니에요"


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
        """질문이 가리키는 용도: 가장 긴 이름, 길이가 같으면 먼저 나온 것 (집합의 순서에 맡기면 실행마다 답이 달라진다)."""
        uses = {e.use for e in self.w.events if e.reason}
        where = q["target"] if any(u in q["target"] for u in uses) else q["text"]
        return min((u for u in uses if u in where), key=lambda u: (-len(u), where.index(u)), default=None)

    def said(self, use: str, reason: str) -> tuple[list[str], list[str]]:
        """그 이유를 말하는 낱말과, 보기에 들어 있으면 같은 뜻으로 보는 말."""
        return self.words(use, reason), self.p["onboarding"].get("hints", {}).get(reason, [])

    @staticmethod
    def fits(option: str, words: list[str], hints: list[str]) -> bool:
        return any(w in option or option in w for w in words) or any(h in option for h in hints)

    def _choose(self, q: Question, spoken: list[tuple[list[str], list[str]]]) -> dict:
        """spoken = 말하고 싶은 이유마다 (낱말, 비슷한 말), 큰 것부터. 보기에서 찾고, 가장 큰 이유가 보기에 없으면 그것만 직접 적는다."""
        picks: list[str] = []
        free = ""
        for n, (words, hints) in enumerate(spoken):
            opt = next((o for o in q["options"] if self.fits(o, words, hints)), None)
            if opt and opt not in picks:
                picks.append(opt)
            elif not opt and n == 0:
                free = words[0]
        if not q["multi"]:
            return {"choices": [], "text": free} if free else {"choices": picks[:1], "text": ""}
        return {"choices": picks, "text": free}

    def believes(self, q: Question) -> bool:
        """확인 문장에 나온 이유를 본인이 맞다고 여기나."""
        use = self._use_in(q)
        if use is None:
            return True
        share = dict(self.reason_share(use, self.w.start, self.w.d0))
        said = {r for r in share if any(w in q["text"] for w in self.words(use, r))}
        wrong = next((x for x in self.p.get("first_impressions", []) if x["target"] == use), None)
        if wrong:                                            # 믿는 이유가 나오거나, 실제 이유만 짚지 않으면 맞다고 한다
            return any(w in q["text"] for w in wrong["words"]) or wrong["reason"] not in said
        return not said or any(share[r] >= RARE for r in said)

    # ------------------------------------------------------------ 정기결제
    def _usage(self, q: Question) -> dict | None:
        """정기결제를 쓰는지 묻는 질문의 답. 이름(무비온)이나 용도(OTT)가 질문의 대상에 있거나, 습관을 묻는 것이 아닌데 글에 있을 때."""
        items = self.p["onboarding"].get("usage", [])
        habits = {h.get("sub") or h["main"] for h in self.p.get("habits", [])}
        hit = [u for u in items if u["name"] in q["target"]]
        if not hit and not any(h in q["target"] for h in habits):     # 용도를 물으면 그 용도의 것을 모두 (글에 든 이름은 "빼고"일 수도 있다)
            hit = ([u for u in items if u["use"] in q["target"] and u["use"] != "구독"] or [u for u in items if u["use"] in q["text"] and u["use"] != "구독"]
                   or [u for u in items if u["name"] in q["text"] or u["use"] in q["target"]])
        if not hit:
            return None
        whole = ("둘 다", "모두", "각각")
        for u in hit:
            for h in u["options"]:
                opt = next((o for o in q["options"] if h in o and (len(hit) == 1 or not any(w in o for w in whole))), None)
                if opt and (len(hit) == 1 or h != "자주"):           # 여럿을 물을 때 "자주 쓴다"는 하나에만 맞는 말이다
                    return {"choices": [opt], "text": ""}
        return {"choices": [], "text": " ".join(u["says"] for u in hit)}

    # ------------------------------------------------------------ 답
    def answer(self, q: Question, today: dt.date) -> dict:
        """{choices, text}. 답할 것이 없으면 모르겠어요."""
        dunno = {"choices": [UNKNOWN], "text": ""}
        ob = self.p["onboarding"]
        if q["kind"] == "fixed":
            said = ob["fixed_answers"].get(q["target"])
            return {"choices": [], "text": said} if said else dunno
        if q["kind"] == "confirm":
            return {"choices": [CONFIRM[0] if self.believes(q) else CONFIRM[1]], "text": ""}
        if q["kind"] == "goal":
            g = ob["goal_intent"]
            if q["target"] == "목표":
                return {"choices": [], "text": f"{g['name']}, {g['amount']:,}원, {g['deadline']}까지요."}
            return {"choices": [], "text": g["flex"]}
        if q["kind"] == "weekly" and (got := self._usage(q)):
            return got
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
                out = self._choose(q, [(wrong["words"], [])])
                return out if out["choices"] else {"choices": [], "text": wrong["says"]}
            start, end = self.w.start, self.w.d0
        told = [(r, s) for r, s in self.reason_share(use, start, end) if s >= SHARE]
        return self._choose(q, [self.said(use, r) for r, _ in told]) if told else dunno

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
