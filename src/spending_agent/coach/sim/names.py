"""판단 구간이 지은 이유 이름을 실제 이유로 옮긴다. 채점과 반응 규칙이 함께 쓴다 (정답을 보므로 sim 밖에서 부르지 않는다)."""
from __future__ import annotations

from collections import Counter, defaultdict

from ..engine.candidates import REPEAT, SEP
from ..types import View


class Names:
    """판단 구간이 지은 이유 이름 → 실제 이유."""

    def __init__(self, view: View, truth: dict):
        votes: dict[tuple[str, str], Counter] = defaultdict(Counter)
        for c in view.comments:
            t, x = truth["tx"].get(c["tx_id"]), view.labels.get(c["comment_id"])
            if t and x and x["reason"]:
                votes[t["use"], x["reason"]][t["reason"]] += 1
        self._real = {k: min(v.items(), key=lambda kv: (-kv[1], str(kv[0])))[0] for k, v in votes.items()}

    def real(self, use: str, name: str) -> str | None:
        return self._real.get((use, name))

    def key(self, kind: str, target: str) -> tuple[str, str]:
        """쟁점을 정답과 견줄 이름으로."""
        use, sep, name = target.partition(SEP)
        if kind == REPEAT and sep:
            return kind, f"{use}{SEP}{self.real(use, name) or '?' + name}"
        return kind, target
