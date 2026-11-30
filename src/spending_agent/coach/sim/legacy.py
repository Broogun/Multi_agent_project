"""개발용 어댑터: 기존 P1~P5 의 거래와 기록을 coach 입력 모양으로 바꾼다 (새 생성기는 B3).

정답(truth)·숨은 사실은 읽지 않는다. 거래 배치와 유저 기록만 쓴다.
기록 중 거래에 연결된 것만 코멘트로 바꾼다. 거래 없는 기록은 새 흐름에 없다 (docs/11 §2.2).
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from ...demo.generator import build_world, load_persona
from ..types import COMMENT_MAX, Account


@dataclass
class Legacy:
    start: dt.date                            # 연결하는 날 (D0)
    end: dt.date                              # 운영 마지막 날의 다음 날
    accounts: list[Account]
    history: list[dict]                       # 연결할 때 한 번에 들어오는 거래
    days: dict[str, list[dict]]               # YYYY-MM-DD → 그날 들어온 거래
    comments: list[tuple[str, str, str]]      # (쓴 시각, 거래ID, 글) 시간순


def load(pid: str) -> Legacy:
    p = load_persona(pid)
    w = build_world(p)
    as_of = dt.datetime.combine(w.d0, dt.time()).isoformat()
    kinds = {"bank": "입출금", "card": "카드", "easypay": "간편결제"}
    accounts = [Account(account_id=k, institution=p["accounts"][k]["label"], kind=v, balance=None, as_of=as_of)
                for k, v in kinds.items()]                                  # 기존 내역에는 잔액이 없다
    comments = sorted((r["written_at"], r["transaction_id"], r["text"][:COMMENT_MAX])
                      for rs in w.records.values() for r in rs if r["transaction_id"])
    return Legacy(start=w.d0, end=w.end, accounts=accounts, history=w.batches["onboarding"],
                  days={k: v for k, v in w.batches.items() if k != "onboarding"}, comments=comments)
