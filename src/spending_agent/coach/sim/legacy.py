"""개발용 어댑터: 기존 P1~P5 의 거래와 기록을 coach 입력 모양으로 바꾼다 (새 생성기는 B3).

- load(pid): 기존 통합 내역을 그대로 쓴다.
- load(pid, clean=True): 새 흐름처럼 정리한다 (docs/11 §2.2). 이체에 이름표를 붙이고 카드대금·충전을 뺀다. 소분류는 실제 용도다.
  이름표를 붙이려고 생성기의 실제 용도를 읽는다. 그래서 sim 안에만 둔다 (정답 경계, docs/12 §6).
- events(pid, seed): 같은 사람의 다른 3개월 (측정용). 계좌 잔액은 보지 않는다.

기록 중 거래에 연결된 것만 코멘트로 바꾼다. 거래 없는 기록은 새 흐름에 없다.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from ...demo import generator as gen
from ..types import COMMENT_MAX, Account, Tx

CLEAN_SKIP = ("charge", "card_bill")          # 플랫폼이 이미 합쳤다고 본다


@dataclass
class Legacy:
    start: dt.date                            # 연결하는 날 (D0)
    end: dt.date                              # 운영 마지막 날의 다음 날
    accounts: list[Account]
    history: list[dict]                       # 연결할 때 한 번에 들어오는 거래
    days: dict[str, list[dict]]               # YYYY-MM-DD → 그날 들어온 거래
    comments: list[tuple[str, str, str]]      # (쓴 시각, 거래ID, 글) 시간순


def clean_row(p: dict, e: gen.Event, by_id: dict[str, gen.Event]) -> Tx | None:
    """이벤트 하나를 새 형식의 거래로. 플랫폼이 이체 용도까지 분류해 준다고 본 모습이다."""
    if e.kind in CLEAN_SKIP:
        return None
    orig = by_id[e.ref] if e.kind == "cancel" else e
    method = "카드" if orig.channel in gen.CARD_CHANNELS else "계좌"
    if orig.kind == "purchase":
        m = p["merchants"][orig.merchant]
        # 구독은 실제 용도가 하나로 뭉쳐 있어 앱 소분류(OTT·음악)를 쓴다
        sub = m["app_category"][1] if orig.category == "구독" else orig.category
        kind, main, desc, amount = "지출", m["app_category"][0], m["name"], -e.amount
        if e.kind == "cancel":
            desc, amount = f"{desc}(취소)", e.amount
    elif e.kind == "atm":
        kind, main, sub, desc, amount = "지출", "현금", "현금", "ATM 출금", -e.amount
    elif e.kind == "transfer_in":
        main = "정산" if e.group else e.category
        kind, sub, desc, amount = "수입", "", main, e.amount
    else:
        main = "저축" if e.category == "저축" else e.category
        kind, sub, desc, amount = "이체", "", "적금" if e.category == "저축" else e.category, -e.amount
    return {"거래ID": gen.tx_id(e.id), "날짜": f"{e.at:%Y-%m-%d}", "시간": f"{e.at:%H:%M}", "타입": kind, "대분류": main,
            "소분류": sub, "내용": desc, "금액": amount, "결제수단": method, "메모": ""}


def events(pid: str, seed: int, until: dt.date | None = None) -> tuple[dict, dt.date, dt.date, list[gen.Event]]:
    """난수만 바꾼 같은 사람. (페르소나, 내역 첫날, D0, until 앞까지의 이벤트). until 이 없으면 D0 까지(3개월)."""
    p = {**gen.load_persona(pid), "seed": seed}
    start, d0 = gen.history_start(p), p["d0"]
    end = until or d0
    ev = gen._monthly(p, start, end, {}) + gen._habits(p, start, end) + gen._irregular(p, start, end) + gen._scripted(p, {})
    by_id = {e.id: e for e in ev}
    for e in ev:
        if e.kind == "cancel":
            o = by_id[e.ref]
            e.amount, e.channel, e.category, e.merchant = o.amount, o.channel, o.category, o.merchant
    return p, start, d0, sorted((e for e in ev if start <= e.at.date() < end), key=lambda e: (e.at, e.id))


def load(pid: str, clean: bool = False) -> Legacy:
    p = gen.load_persona(pid)
    w = gen.build_world(p)
    as_of = dt.datetime.combine(w.d0, dt.time()).isoformat()
    kinds = {"bank": "입출금", "card": "카드", "easypay": "간편결제"}
    accounts = [Account(account_id=k, institution=p["accounts"][k]["label"], kind=v, balance=None, as_of=as_of)
                for k, v in kinds.items()]                                  # 기존 내역에는 잔액이 없다
    batches: dict[str, list[dict]] = w.batches
    if clean:
        by_id = {e.id: e for e in w.events}
        rows = {gen.tx_id(e.id): clean_row(p, e, by_id) for e in w.events}
        batches = {k: [r for x in v if (r := rows[x["거래ID"]])] for k, v in w.batches.items()}
    kept = {r["거래ID"] for v in batches.values() for r in v}
    comments = sorted((r["written_at"], r["transaction_id"], r["text"][:COMMENT_MAX])
                      for rs in w.records.values() for r in rs if r["transaction_id"] in kept)
    return Legacy(start=w.d0, end=w.end, accounts=accounts, history=batches["onboarding"],
                  days={k: v for k, v in batches.items() if k != "onboarding"}, comments=comments)
