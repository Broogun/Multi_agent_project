"""금액은 현재 스냅샷의 근거 ID로만 인용하고 문장은 코드가 만든다.

coach 내부 표현이다. 공용 contracts.py와 Draft의 필드는 바꾸지 않는다.
모델의 자유 글·seen·계획한 제안 금액은 실적 근거로 등록하지 않는다.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import unicodedata
from dataclasses import asdict, dataclass

from .types import Board

POLICY = "money-facts-v1"
REF = re.compile(r"\[\[money:(mf_[a-f0-9]{20})\]\]")
MAX_REFS = 3
# 자유 글의 명시적 금액. 통화 기호·원 단위 없는 만/억 표기도 포함한다.
AMOUNT = re.compile(r"(?:(?<![\d,.])[+-]?\d[\d,.]*\s*(?:[십백천만억조]\s*)?(?:원|KRW|WON|USD|EUR|JPY|달러|유로|엔)|"
                    r"(?:[₩$€￥]|KRW|USD|EUR|JPY)\s*\d[\d,.]*|"
                    r"(?<![가-힣])[영공일이삼사오육칠팔구십백천만억조]+\s*원|"
                    r"(?<![\d,.])\d[\d,.]*\s*[만억조]|"
                    r"(?<![가-힣])[영공일이삼사오육칠팔구십백천만억조]+[만억조](?=\s|$|[을은이으에과가도]))", re.IGNORECASE)


@dataclass(frozen=True)
class MoneyFact:
    fact_id: str
    metric: str
    subject: str
    period: tuple[str, str]
    value: int
    unit: str
    source_ref: str
    as_of: str
    nature: str
    label: str

    @property
    def token(self) -> str:
        return f"[[money:{self.fact_id}]]"

    def sentence(self) -> str:
        subject = json.dumps(self.subject, ensure_ascii=False)
        return f"{self.period[0]}~{self.period[1]} 기준, {subject}의 {self.label}은 {self.value:,}원이에요."


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:20]


def catalog(board: Board) -> dict[str, MoneyFact]:
    """금액이 아니라 대상·기간·종류·원본 스냅샷까지 ID에 묶는다."""
    v, out = board.view, {}
    snapshot = _digest([POLICY, v.cutoff, v.rows, v.accounts, v.facts, v.goal, v.answers, v.proposals, v.reactions])

    def add(metric, subject, period, value, source, nature, label):
        if isinstance(value, bool) or not isinstance(value, int) or not isinstance(subject, str) or not subject:
            return
        try:
            start, end = (dt.date.fromisoformat(x).isoformat() for x in period)
        except (TypeError, ValueError):
            return
        if start > end:
            return
        content = [snapshot, metric, subject, start, end, value, "KRW", source, v.cutoff, nature, label]
        fid = "mf_" + _digest(content)
        out[fid] = MoneyFact(fid, metric, subject, (start, end), value, "KRW", source, v.cutoff, nature, label)

    g, facts = v.goal, v.facts or {}
    if g:
        period = (g["created_at"][:10], g["deadline"])
        add("goal_amount", g["name"], period, g["amount"], "goal.amount", "user_confirmed", "설정한 목표 금액")
        add("initial_saved", g["name"], (g["created_at"][:10],) * 2, g["current_saved"],
            "goal.current_saved", "user_confirmed", "목표 생성 때 입력한 기보유 금액")
    period = facts.get("period")
    if period:
        span = (period["from"], period["to"])
        add("monthly_leftover_average", "전체", span, (facts.get("cashflow") or {}).get("monthly_leftover"),
            "facts.cashflow.monthly_leftover", "observed_average", "월평균 남는 돈")
        for group in ("habits", "occasional"):
            for i, item in enumerate(facts.get(group, [])):
                add("monthly_spend_equivalent", item["use"], span, item.get("monthly"),
                    f"facts.{group}.{i}.monthly", "normalized", "월 환산 지출액")
    today = dt.date.fromisoformat(v.today)
    for i, p in enumerate(board.patterns):
        for key, days, label in (("week", 7, "해당 기간 변동 지출액"), ("four_weeks", 28, "해당 기간 변동 지출액")):
            start = today - dt.timedelta(days=days - 1)
            if period:
                start = max(start, dt.date.fromisoformat(period["to"]) + dt.timedelta(days=1))
            add(f"{key}_variable_spend", p["use"], (start.isoformat(), v.today), (p.get(key) or {}).get("amount"),
                f"patterns.{i}.{key}.amount", "observed", label)
    f = board.forecast
    if f and isinstance(f.get("month"), str):
        start = dt.date.fromisoformat(f["month"] + "-01")
        next_month = (start.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
        span = (start.isoformat(), (next_month - dt.timedelta(days=1)).isoformat())
        for key, label in (("expected", "월말 남는 돈 예상"),
                           ("low", "월말 남는 돈 예상 범위 하한"), ("high", "월말 남는 돈 예상 범위 상한"),
                           ("gap", "월 목표 대비 예상 부족액")):
            add(f"forecast_{key}", "전체", span, f.get(key), f"forecast.{key}", "forecast", label)
    return out


def refs(board: Board, subjects: set[str] | None = None) -> list[dict]:
    """코치에게 새 금액/거래를 노출하지 않고 고를 ID와 의미만 준다."""
    return [{"ref": f.token, "metric": f.metric, "subject": f.subject, "period": list(f.period), "nature": f.nature}
            for f in catalog(board).values() if subjects is None or f.subject in subjects or f.subject == "전체"
            or f.metric in ("goal_amount", "initial_saved")]


def contains_amount(text: str) -> bool:
    text = unicodedata.normalize("NFKC", text)
    return bool(AMOUNT.search(text))


def contains_quantity(text: str) -> bool:
    """단위를 생략한 금액도 빠져나가지 않게 자유 문장의 숫자는 계산 카드로 보낸다."""
    return contains_amount(text) or any(c.isnumeric() for c in unicodedata.normalize("NFKC", text))


def selected(text: str, board: Board) -> list[MoneyFact]:
    """ID를 다른 주어·기간의 문장에 끼우지 못하게 메시지 전체를 ID 행만으로 제한한다."""
    found = REF.findall(text)
    if not found:
        if "[[money:" in text.lower() or contains_quantity(text):
            raise ValueError("금액은 현재 근거 ID의 행만으로 인용한다")
        return []
    if (any(REF.fullmatch(line.strip()) is None for line in text.splitlines() if line.strip())
            or len(found) > MAX_REFS or len(set(found)) != len(found)):
        raise ValueError("금액 근거는 설명을 덧붙이지 않고 서로 다른 ID 행 3개까지 고른다")
    current = catalog(board)
    if any(fid not in current for fid in found):
        raise ValueError("현재 대상·기간·스냅샷에 없는 금액 근거 ID다")
    return [current[fid] for fid in found]


def render(text: str, board: Board) -> tuple[str, list[dict]]:
    facts = selected(text, board)
    return ("\n".join(f.sentence() for f in facts), [asdict(f) for f in facts]) if facts else (text, [])
