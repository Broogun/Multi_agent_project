"""새 생성기: 이유 → 거래 → 코멘트 (docs/11 §8).

- 습관마다 이유(방아쇠)가 여러 개이고, 이유가 일어나면 거래가 생긴다. 코멘트는 그 이유의 준비된 문장에서 고른다 (LLM 없음).
- 3개월 내역에도 이유가 있지만 코멘트는 없다. 이유는 정답(truth)에만 남는다.
- 난수는 (페르소나, seed, 날짜, 이유)마다 따로다. 반응 규칙으로 한 습관이 바뀌어도 다른 거래와 지난 거래는 그대로다.
- 날씨는 모든 페르소나가 같은 하루 단위 달력을 쓴다. "비와서" 코멘트는 비 온 날에만 나온다.
- 입출금은 단순하다: 이체에 이름표가 있고 카드대금·충전·현금·할부·반품은 없다 (플랫폼이 합치고 분류했다고 가정).
가맹점·기관 이름과 금액, 날씨, 공휴일은 데모 값이다 (실제와 다를 수 있음. 공휴일은 공식 달력으로 확인하지 않았다).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import random
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .. import schedule
from ..engine.flows import month_end
from ..types import COMMENT_MAX, Account, Tx

PERSONA_DIR = Path(__file__).parent / "personas"
DAY = dt.timedelta(days=1)
WEATHER_SEED, RAIN_PROB = 2026, 0.22
VERDICTS = ("설명됨", "설명 안 됨", "모호")          # 이 이유가 그 지출을 설명하나 (정답)
NO_COMMENT = {"대중교통"}                              # 출퇴근 교통은 코멘트 대상이 아니다
VAGUE = ("그냥", "ㅇㅇ", "음", "모름")
SYNC_HOUR = schedule.FEEDBACK_HOUR                     # 하루 한 번 새 거래가 들어오는 시각


@dataclass(frozen=True)
class Event:
    """실제로 일어난 일 1건."""
    id: str
    at: dt.datetime
    type: str                 # 지출 | 수입 | 이체
    main: str
    sub: str
    desc: str
    amount: int               # 크기 (+). 환급은 −지출이라 sign 으로 구분한다
    sign: int                 # 지출·나가는 이체 −1, 수입·환급 +1
    source: str               # 규칙 id
    reason: str | None = None
    verdict: str | None = None
    fixed: bool = False

    @property
    def use(self) -> str:
        return self.sub or self.main

    @property
    def arrived(self) -> dt.datetime:
        return max(self.at, dt.datetime.combine(self.at.date(), dt.time(SYNC_HOUR)))


@dataclass
class World:
    persona: dict
    start: dt.date
    d0: dt.date
    end: dt.date                              # 운영 마지막 날의 다음 날
    events: list[Event]
    history: list[Tx]                         # 연결할 때 한 번에 들어오는 거래
    days: dict[str, list[Tx]]                 # YYYY-MM-DD → 그날 거래
    comments: list[tuple[str, str, str]]      # (쓴 시각, 거래ID, 글) 시간순
    accounts: list[Account]
    truth: dict = field(repr=False, default_factory=dict)


# ---------------------------------------------------------------- 읽기
def personas() -> list[str]:
    return sorted(f.stem for f in PERSONA_DIR.glob("N*.toml"))


def load(pid: str) -> dict:
    with open(PERSONA_DIR / f"{pid}.toml", "rb") as f:
        return tomllib.load(f)


def tx_id(pid: str, event_id: str) -> str:
    return "T" + hashlib.sha1(f"{pid}:{event_id}".encode()).hexdigest()[:10].upper()


# ---------------------------------------------------------------- 달력
def rainy(day: dt.date) -> bool:
    return random.Random(f"weather:{WEATHER_SEED}:{day}").random() < RAIN_PROB


def workday(p: dict, day: dt.date) -> bool:
    return day.weekday() < 5 and day not in p.get("holidays", [])


def in_period(p: dict, pid: str, day: dt.date) -> bool:
    return any(x["from"] <= day <= x["until"] for x in p.get("periods", []) if x["id"] == pid)


def _days(start: dt.date, end: dt.date):
    while start < end:
        yield start
        start += DAY


def _months(start: dt.date, end: dt.date):
    m = start.replace(day=1)
    while m < end:
        yield m
        m = month_end(m) + DAY


# ---------------------------------------------------------------- 이벤트
def _rng(p: dict, key: str) -> random.Random:
    return random.Random(f"{p['id']}:{p['seed']}:{key}")


def _amount(rng: random.Random, spec: list[int], step: int = 100) -> int:
    return rng.randint(spec[0] // step, spec[1] // step) * step


def _time(rng: random.Random, day: dt.date, hours: list[int]) -> dt.datetime:
    m = rng.randint(hours[0] * 60, hours[1] * 60 - 1)
    return dt.datetime.combine(day, dt.time(m // 60, m % 60))


def allowed(p: dict, when: dict, day: dt.date) -> bool:
    """이유가 일어날 수 있는 날인가."""
    if "from" in when and day < when["from"] or "until" in when and day > when["until"]:
        return False
    if "rain" in when and rainy(day) != when["rain"]:
        return False
    if when.get("workday") and not workday(p, day):
        return False
    return "period" not in when or in_period(p, when["period"], day)


def factor(p: dict, rule: dict, day: dt.date) -> float:
    """빈도 배율: 기간(period 또는 from~until)마다 곱한다. 반응 규칙도 이것으로 빈도를 바꾼다."""
    out = 1.0
    for b in rule.get("boosts", []):
        hit = in_period(p, b["period"], day) if "period" in b else b["from"] <= day <= b["until"]
        out *= b["factor"] if hit else 1.0
    return out


def _price(rule: dict, day: dt.date, amount: int, step: int) -> int:
    for c in rule.get("prices", []):
        if c["from"] <= day <= c["until"]:
            amount = max(step, round(amount * c["factor"] / step) * step)
    return amount


def expected_per_week(p: dict, h: dict, r: dict, start: dt.date, end: dt.date) -> float:
    """이 이유의 주당 기대 횟수 (start ~ end 앞까지)."""
    days = list(_days(start, end))
    total = sum(min(1.0, r["prob"][d.weekday()] * factor(p, r, d)) for d in days if allowed(p, r.get("when", {}), d))
    return total * 7 / len(days)


def _monthly(p: dict, start: dt.date, end: dt.date) -> list[Event]:
    out = []
    for r in p.get("monthly", []):
        for m in _months(start, end):
            ym = f"{m:%Y-%m}"
            day = m.replace(day=min(r["day"], month_end(m).day))
            while r.get("weekend") == "prev" and not workday(p, day):
                day -= DAY
            if not start <= day < end or "from" in r and day < r["from"] or "until" in r and day > r["until"] \
                    or ym in r.get("skip", []):
                continue
            at = _time(_rng(p, f"{ym}:{r['id']}"), day, r.get("hours", [9, 18]))
            amount = r.get("amount_by_month", {}).get(ym, r.get("amount"))
            out.append(Event(f"{r['id']}-{ym}", at, r["type"], r["main"], r.get("sub", ""), r["desc"], amount,
                             1 if r["type"] == "수입" else -1, r["id"], fixed=True))
    return out


def _habits(p: dict, start: dt.date, end: dt.date) -> list[Event]:
    """이유마다 하루 최대 1건. 같은 습관이라도 이유가 다르면 같은 날 따로 생길 수 있다."""
    out = []
    for h in p.get("habits", []):
        for r in h["reasons"]:
            for day in _days(start, end):
                if not allowed(p, r.get("when", {}), day):
                    continue
                rng = _rng(p, f"{day}:{h['id']}:{r['id']}")
                if rng.random() >= min(1.0, r["prob"][day.weekday()] * factor(p, r, day)):
                    continue
                at, step = _time(rng, day, r.get("hours", h.get("hours"))), h.get("step", 100)
                amount = _price(r, day, _amount(rng, r.get("amount", h.get("amount")), step), step)
                shop = rng.choice(r.get("shops", h["shops"]))
                out.append(Event(f"{h['id']}:{r['id']}-{day:%Y%m%d}", at, "지출", h["main"], h["sub"], shop, amount, -1, h["id"],
                                 r["id"], r["verdict"]))
    return out


def _irregular(p: dict, start: dt.date, end: dt.date) -> list[Event]:
    """달마다 n번, 날짜는 랜덤. 이유는 무게대로 고른다."""
    out = []
    for h in p.get("irregular", []):
        for k, m in enumerate(_months(start, end)):
            rng = _rng(p, f"{m:%Y-%m}:{h['id']}")
            for i, d in enumerate(sorted(rng.sample(range(month_end(m).day), rng.randint(*h["per_month"])))):
                day = m + d * DAY
                r = rng.choices(h["reasons"], [x.get("weight", 1) for x in h["reasons"]])[0]
                at, amount, shop = _time(rng, day, h["hours"]), _amount(rng, h["amount"], h.get("step", 100)), rng.choice(h["shops"])
                if h.get("serial"):                          # 받는 사람이 매번 다른 것 (축의금)
                    shop = h["shops"][k % len(h["shops"])]
                if start <= day < end:
                    out.append(Event(f"{h['id']}-{day:%Y%m%d}-{i}", at, h.get("type", "지출"), h["main"], h.get("sub", ""), shop, amount,
                                     -1, h["id"], r["id"], r["verdict"]))
    return out


def _once(p: dict, start: dt.date, end: dt.date) -> list[Event]:
    return [Event(e["id"], e["at"], e.get("type", "지출"), e["main"], e.get("sub", ""), e["desc"], e["amount"], -1, e["id"],
                  e.get("reason"), e.get("verdict")) for e in p.get("events", []) if start <= e["at"].date() < end]


def _refunds(p: dict, events: list[Event], end: dt.date) -> list[Event]:
    """경비 환급 (반응 규칙으로만 생김): from 이후 그 이유의 결제를 모아 다음 달 day 에 돌려받는다. 같은 용도의 지출에서 빠진다."""
    out = []
    for r in p.get("refunds", []):
        by: dict[dt.date, list[Event]] = {}
        for e in events:
            if e.source == r["habit"] and e.reason == r["reason"] and e.at.date() >= r["from"]:
                by.setdefault(e.at.date().replace(day=1), []).append(e)
        for m, xs in sorted(by.items()):
            day = (month_end(m) + DAY).replace(day=r["day"])
            if day < end:
                out.append(Event(f"refund:{r['habit']}:{r['reason']}-{m:%Y%m}", dt.datetime.combine(day, dt.time(10)), "지출", xs[0].main,
                                 xs[0].sub, r["desc"], sum(e.amount for e in xs), 1, "refund"))
    return out


# ---------------------------------------------------------------- 코멘트
def _reason_of(p: dict, e: Event) -> dict | None:
    for h in [*p.get("habits", []), *p.get("irregular", [])]:
        if h["id"] == e.source:
            return next((r for r in h["reasons"] if r["id"] == e.reason), None)
    return next((x for x in p.get("events", []) if x["id"] == e.id), None)


def _comment(p: dict, e: Event) -> tuple[str, str, str] | None:
    """(쓴 시각, 글, 종류). 안 쓰면 None. 종류: keyword | line | vague."""
    c, r = p["comment"], _reason_of(p, e)
    if e.fixed or e.use in NO_COMMENT or e.reason is None or r is None:
        return None
    rng = _rng(p, f"comment:{e.id}")
    if rng.random() >= r.get("write_rate", c["write_rate"]):
        return None
    roll = rng.random()
    vague = r.get("vague", c["vague"])
    if roll < vague:
        kind, text = "vague", rng.choice(VAGUE)
    elif roll < vague + c["line"] and r.get("lines"):
        kind, text = "line", rng.choice(r["lines"])
    else:
        kind, text = "keyword", rng.choice(r["words"])
    if rng.random() < c["same_day"]:                     # 들어온 날 밤
        last = dt.datetime.combine(e.arrived.date(), dt.time(23, 59))
        at = e.arrived + dt.timedelta(minutes=rng.randint(1, max(1, int((last - e.arrived).total_seconds() // 60))))
    else:                                                # 다음 날
        at = _time(rng, e.arrived.date() + DAY, [7, 22])
    return at.isoformat(), text[:COMMENT_MAX], kind


# ---------------------------------------------------------------- 세계
def _row(p: dict, e: Event) -> Tx:
    method = p["accounts"]["card"] if e.type == "지출" and e.sign < 0 else p["accounts"]["bank"]["institution"]
    return {"거래ID": tx_id(p["id"], e.id), "날짜": f"{e.at:%Y-%m-%d}", "시간": f"{e.at:%H:%M}", "타입": e.type, "대분류": e.main,
            "소분류": e.sub, "내용": e.desc, "금액": e.sign * e.amount, "결제수단": method, "메모": ""}


def _balances(p: dict, events: list[Event], d0: dt.date) -> tuple[list[Account], dict]:
    """입출금·적금 잔액. 결제는 바로 빠진다고 본다 (카드대금은 플랫폼이 합침). 음수가 되면 금액이 비현실적이다."""
    bank, saving = p["accounts"]["bank"]["opening"], p["accounts"].get("saving", {}).get("opening", 0)
    lowest, at_d0 = bank, (bank, saving)
    for e in events:
        bank += e.sign * e.amount
        if e.type == "이체" and e.main == "저축":
            saving += e.amount
        if bank < 0:
            raise ValueError(f"{p['id']} {e.id}: 잔액이 음수가 됨 ({bank:,})")
        lowest = min(lowest, bank)
        if e.at.date() < d0:
            at_d0 = (bank, saving)
    as_of = dt.datetime.combine(d0, dt.time()).isoformat()
    acc = [Account(account_id="bank", institution=p["accounts"]["bank"]["institution"], kind="입출금", balance=at_d0[0], as_of=as_of)]
    if "saving" in p["accounts"]:
        acc.append(Account(account_id="saving", institution=p["accounts"]["saving"]["institution"], kind="적금", balance=at_d0[1],
                           as_of=as_of))
    return acc, {"bank_lowest": lowest, "bank_d0": at_d0[0], "saved_d0": at_d0[1]}


def build(p: dict) -> World:
    d0, start = p["d0"], p["start"]
    end = d0 + dt.timedelta(days=p["live_days"])
    events = _monthly(p, start, end) + _habits(p, start, end) + _irregular(p, start, end) + _once(p, start, end)
    events += _refunds(p, events, end)
    if len({e.id for e in events}) != len(events):
        raise ValueError(f"{p['id']}: 이벤트 id 중복")
    events.sort(key=lambda e: (e.at, e.id))
    accounts, balance = _balances(p, events, d0)

    history, days = [], {d.isoformat(): [] for d in _days(d0, end)}
    txs, comments, notes = {}, [], {}
    for e in events:
        row = _row(p, e)
        (history if e.at.date() < d0 else days[e.at.date().isoformat()]).append(row)
        txs[row["거래ID"]] = {"event": e.id, "use": e.use, "reason": e.reason, "verdict": e.verdict, "fixed": e.fixed}
        if e.at.date() >= d0 and (c := _comment(p, e)) and c[0][:10] < end.isoformat():
            comments.append((c[0], row["거래ID"], c[1]))
            notes[row["거래ID"]] = {"kind": c[2], "text": c[1], "reason": None if c[2] == "vague" else e.reason,
                                   "verdict": "모호" if c[2] == "vague" else e.verdict,
                                   "bare": c[1] in p["comment"].get("bare", {}).get(e.reason, [])}      # 산 물건뿐이라 이유를 알 수 없는 글
    truth = {"note": "가상 세계의 정답. 에이전트 입력에 넣지 않는다", "persona": p["id"], "balance": balance, "tx": txs, "comments": notes,
             "goal_intent": p["onboarding"]["goal_intent"], "first_impressions": p.get("first_impressions", []),
             "issues": p.get("issues", []), "rain": [d.isoformat() for d in _days(start, end) if rainy(d)]}
    return World(p, start, d0, end, events, history, days, sorted(comments), accounts, truth)
