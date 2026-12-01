"""계산 규칙의 측정: docs/11 과 리포트(261130-1749)의 수치를 다시 잰다.

    uv run python -m spending_agent.coach.sim.measure [--seeds 40]

기존 P1~P5 를 새 형식으로 정리한 거래(legacy.clean_row)에 실제 엔진 코드를 돌린다. 임시 스크립트로 쟀던 값과 다른 점:
- 용도는 생성기의 습관 ID 가 아니라 거래의 소분류로 나눈다.
- 예상은 고정 항목을 미리 알지 않고 코드가 찾은 것을 쓴다 (known=True 로 예전 조건도 잰다).
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import statistics as st
from collections import defaultdict

from ...demo import generator as gen
from .. import schedule
from ..engine import candidates as cand
from ..engine import facts as F
from ..engine import forecast as FC
from ..engine import ledger as L
from ..engine import questions as Q
from ..engine.flows import DAY, is_purchase, month_flow, spend_of, use_of
from ..store import Store
from ..types import Tx, View
from . import world as W
from .legacy import clean_row, events, load

PIDS = ("P1", "P2", "P3", "P4", "P5")


def view_of(rows: list[Tx], cutoff: str) -> View:
    """저장소를 거치지 않고 거래만 있는 보기 (측정용)."""
    v = Store().user("m").view(cutoff)
    return dataclasses.replace(v, rows=tuple(rows))


def history(pid: str, seed: int) -> tuple[dict, dt.date, list[gen.Event], list[Tx]]:
    p, _, d0, ev = events(pid, seed)
    by_id = {e.id: e for e in ev}
    return p, d0, ev, [r for e in ev if (r := clean_row(p, e, by_id))]


def onboarding(seeds: int) -> dict:
    """3개월로 알 수 있는 것: 반복결제 정밀도·놓침, 습관 금액 오차, 질문이 덮는 변동지출."""
    tp = fp = fn = 0
    level: dict[str, list[float]] = defaultdict(list)
    cover: dict[int, list[float]] = defaultdict(list)
    weekend = []
    for pid in PIDS:
        for seed in range(1, seeds + 1):
            p, d0, ev, rows = history(pid, seed)
            view = view_of(rows, dt.datetime.combine(d0, dt.time()).isoformat())
            facts = F.build(view)
            # 반복결제 (지출): 정답은 매달 나가게 만든 규칙
            truth = {r["id"] for r in p.get("monthly", []) if r["kind"] == "purchase"}
            rule_of = {gen.tx_id(e.id): e.id.rsplit("-", 1)[0] for e in ev}
            months: dict[str, set] = defaultdict(set)
            for e in ev:
                if e.kind == "purchase" and e.id.rsplit("-", 1)[0] in truth:
                    months[e.id.rsplit("-", 1)[0]].add(f"{e.at:%Y-%m}")
            need = {k for k, m in months.items() if len(m) >= 2}
            got = {rule_of[i["tx"][0]] for i in facts["fixed"] if i["kind"] == "spend" and i["label"] not in
                   {r["내용"] for r in rows if r["타입"] == "이체"}}
            tp, fp, fn = tp + len(got & truth), fp + len(got - truth), fn + len(need - got)
            # 습관 금액: 기댓값(확률 × 평균 금액)과 비교. 기간 중 바뀌는 습관은 뺀다
            for h in p["habits"]:
                same = [x for x in p["habits"] if x["category"] == h["category"]]
                others = [r for r in p.get("irregular", [])] + [r for r in p.get("events", []) if r["at"].date() < d0]
                if len(same) > 1 or any(r.get("category") == h["category"] for r in others):
                    continue
                if h.get("boosts") or "from" in h or h["category"] in Q.NO_ASK:
                    continue
                days = (d0 - gen.history_start(p)).days
                ds = [gen.history_start(p) + DAY * i for i in range(days)]
                expect = sum(h["prob"][d.weekday()] for d in ds) * sum(h["amount"]) / 2
                item = next((x for k in ("habits", "occasional") for x in facts[k] if x["use"] == h["category"]), None)
                per_week = sum(h["prob"])
                level["주 1회 이상" if per_week >= 1 else "주 1회 미만"].append(
                    abs((item["amount"] if item else 0) - expect) / expect)
            total = Q.variable_total(facts)
            v2 = dataclasses.replace(view, facts=facts)
            for k in (3, 4, 5, 6):
                cover[k].append(sum(x["amount"] for x in Q.pick(v2, k)) / total)
            if pid == "P1":
                f = next(x for k in ("habits", "occasional") for x in facts[k] if x["use"] == "배달")
                weekend.append(f["focus"]["share"] if f["focus"] else 0)
    q90 = lambda v: sorted(v)[int(len(v) * 0.9)]
    return {"fixed": {"precision": tp / (tp + fp), "missed": fn, "needed": tp + fn},
            "level": {k: {"median": st.median(v), "p90": q90(v), "n": len(v)} for k, v in level.items()},
            "cover": {k: st.mean(v) for k, v in cover.items()},
            "p1_weekend_found": sum(x > 0 for x in weekend) / len(weekend)}


NOISE_ITEMS = (("P1", "배달"), ("P1", "카페"), ("P1", "편의점"), ("P3", "택시"), ("P3", "배달"), ("P4", "배달"),
               ("P4", "편의점"), ("P5", "배달"), ("P5", "편의점"))


def noise() -> dict:
    """개입이 없는 세계에서 한 주 금액이 우연히 얼마나 흔들리나 (9개 용도 × 8주)."""
    low = high = two = weeks = pairs = 0
    for pid, use in NOISE_ITEMS:
        w = gen.build_world(gen.load_persona(pid))
        by_id = {e.id: e for e in w.events}
        rows = [r for e in w.events if (r := clean_row(w.persona, e, by_id)) and use_of(r) == use]
        base = sum(spend_of(r) for r in rows if r["날짜"] < w.d0.isoformat()) / 91 * 7
        vals = []
        for i in range(8):
            a = w.d0 - DAY + 7 * i * DAY
            vals.append(sum(spend_of(r) for r in rows if a.isoformat() <= r["날짜"] <= (a + 6 * DAY).isoformat()))
        down = [v <= 0.75 * base for v in vals]
        weeks, low, high = weeks + 8, low + sum(down), high + sum(v >= 1.5 * base for v in vals)
        pairs, two = pairs + 7, two + sum(down[i] and down[i + 1] for i in range(7))
    return {"one_week_down": low / weeks, "one_week_up": high / weeks, "two_weeks_down": two / pairs}


def forecasts(known: bool = False, new: int = 0) -> dict:
    """주간 시점마다 이번 달 남는 돈을 맞혀 본다. known=True 면 고정 항목을 미리 아는 예전 조건.
    new 를 주면 새 페르소나(N1~)를 난수 new 가지로 잰다 (개입 없는 세계)."""
    err: dict[int, list[int]] = defaultdict(list)
    hit = n = 0
    worlds: list = list(PIDS)
    if new:
        worlds = []
        for pid in W.personas():
            for seed in range(1, new + 1):
                try:
                    worlds.append(W.build({**W.load(pid), "seed": seed}))
                except ValueError:                           # 이 난수에서는 잔액이 음수
                    continue
    for pid in worlds:
        data = pid if isinstance(pid, W.World) else load(pid, clean=True)
        rows = [*data.history, *[r for v in data.days.values() for r in v]]
        truth_fixed = None
        if known:
            p = gen.load_persona(pid)
            rules = {r["id"] for r in p.get("monthly", [])}
            w = gen.build_world(p)
            truth_fixed = {gen.tx_id(e.id): e.id.rsplit("-", 1)[0] for e in w.events if e.id.rsplit("-", 1)[0] in rules}
        for month in ("2026-12", "2027-01"):
            actual = month_flow(rows, month)["leftover"]
            first = dt.date.fromisoformat(f"{month}-01")
            day = first
            while day.isoformat()[:7] == month:
                if schedule.kind_on(day) == "weekly":                # 말일은 다 지나서 맞히는 것이 아니라 뺀다
                    arrived = {r["거래ID"] for k, v in data.days.items() if k <= day.isoformat() for r in v}
                    seen = [*data.history, *[r for r in rows if r["거래ID"] in arrived]]
                    view = view_of(seen, f"{day}T21:00:00")
                    f = _known_forecast(view, truth_fixed) if truth_fixed is not None else FC.forecast(view)
                    err[(day.day + 6) // 7].append(abs(f["expected"] - actual))
                    hit, n = hit + (f["low"] <= actual <= f["high"]), n + 1
                day += DAY
    every = [x for v in err.values() for x in v]
    return {"mean": st.mean(every), "median": st.median(every), "by_week": {k: st.mean(v) for k, v in sorted(err.items()) if k <= 4},
            "in_range": hit / n, "n": n}


def _known_forecast(view: View, rule_of: dict[str, str]) -> dict:
    """고정 항목을 아는 조건: 엔진의 고정 찾기를 정답으로 바꿔 끼운다."""
    def items(rows):
        by: dict[str, list[Tx]] = defaultdict(list)
        for r in rows:
            if r["거래ID"] in rule_of and r["금액"]:
                by[rule_of[r["거래ID"]]].append(r)
        out = []
        for k, xs in by.items():
            xs.sort(key=lambda r: r["날짜"])
            kind = "income" if xs[-1]["타입"] == "수입" else "saving" if xs[-1]["대분류"] == "저축" else "spend"
            out.append({"label": k, "kind": kind, "amount": abs(xs[-1]["금액"]), "day": int(xs[-1]["날짜"][8:]),
                        "last_date": xs[-1]["날짜"], "tx": [r["거래ID"] for r in xs]})
        return out
    old = FC.fixed_items
    FC.fixed_items = items
    try:
        return FC.forecast(view)
    finally:
        FC.fixed_items = old


def resolution(seeds: int, factor: float = 1.0) -> dict:
    """8주 동안 매주 볼 때 한 번이라도 '해결'이 되는 비율. factor=1 이면 실제 변화가 없는데 걸린 것(거짓), 0.5 면 절반으로 줄인 것."""
    n, now, old, when = 0, 0, 0, []
    for pid in PIDS:
        p0 = gen.load_persona(pid)
        for h in p0["habits"]:
            if h.get("boosts") or "from" in h or h["category"] in Q.NO_ASK or sum(h["prob"]) < 1:
                continue
            for seed in range(1, seeds + 1):
                p = {**p0, "seed": seed}
                d0 = p["d0"]
                hh = {**h, "boosts": [{"from": d0, "until": dt.date(2027, 3, 1), "factor": factor}]} if factor < 1 else h
                ev = gen._habits({**p, "habits": [hh]}, gen.history_start(p), d0 + 63 * DAY)
                ev = [e for e in ev if e.kind == "purchase"]
                base = sum(e.amount for e in ev if e.at.date() < d0) / 13
                if not base:
                    continue
                vals = [sum(e.amount for e in ev if d0 - DAY + 7 * i * DAY <= e.at.date() <= d0 - DAY + (7 * i + 6) * DAY)
                        for i in range(8)]
                n += 1
                hit = next((i for i in range(8) if L.solved(vals[i::-1], base)), None)
                old += any(vals[i] <= 0.75 * base and vals[i - 1] <= 0.75 * base for i in range(1, 8))
                now += hit is not None
                when += [] if hit is None else [hit + 1]
    return {"now": now / n, "two_weeks_rule": old / n, "median_week": st.median(when) if when else None, "n": n}


def false_solved(seeds: int) -> dict:
    """새 페르소나 N1~N3 를 제안 없이(모두 보류) 8주 돌릴 때 쟁점마다 한 번이라도 잘못 '해결'이 된 비율 (docs/11 §11 점검 3)."""
    from .run import simulate
    from .score import Scorer, ratio
    issues = {"n": 0, "of": 0}
    entries = {"n": 0, "of": 0}
    runs = skipped = 0
    for pid in W.personas():
        for seed in range(1, seeds + 1):
            try:
                got = Scorer(simulate(pid, persona={**W.load(pid), "seed": seed}, react=False)).solved()
            except ValueError:                               # 이 난수에서는 잔액이 음수가 된다 (정합성 검사)
                skipped += 1
                continue
            runs += 1
            issues = ratio(issues["n"] + got["ever_wrong"]["n"], issues["of"] + got["ever_wrong"]["of"])
            entries = ratio(entries["n"] + got["wrong"]["n"], entries["of"] + got["wrong"]["of"])
    return {"issues": issues, "entries": entries, "runs": runs, "skipped": skipped}


def spikes() -> dict:
    """개입이 없는 세계에서 '지출 급증' 후보가 얼마나 나오나: 한 주 1.5배 규칙과 2주 연속 규칙."""
    one = two = n = 0
    for pid in PIDS:
        data = load(pid, clean=True)
        rows = [*data.history, *[r for v in data.days.values() for r in v]]
        fixed = F.fixed_tx(F.fixed_items(rows))
        d0 = data.start.isoformat()
        uses = sorted({use_of(r) for r in rows if is_purchase(r)} - cand.NO_ISSUE)
        for use in uses:
            mine = [r for r in rows if use_of(r) == use and r["거래ID"] not in fixed and spend_of(r)]
            past = [r for r in mine if r["날짜"] < d0]
            base = sum(spend_of(r) for r in past) / 91 * 7
            if sum(is_purchase(r) for r in past) < 13:
                continue
            flags = []
            for i in range(8):
                a = data.start - DAY + 7 * i * DAY
                v = sum(spend_of(r) for r in mine if a.isoformat() <= r["날짜"] <= (a + 6 * DAY).isoformat())
                flags.append(v >= cand.SPIKE_RATIO * base and v - base >= cand.SPIKE_MIN)
            n, one, two = n + 8, one + sum(flags), two + sum(flags[i] and flags[i + 1] for i in range(7))
    return {"weeks": n, "one_week": one, "two_weeks": two}


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m spending_agent.coach.sim.measure", description="계산 규칙 측정")
    ap.add_argument("--seeds", type=int, default=40)
    a = ap.parse_args(argv)
    o = onboarding(a.seeds)
    print(f"[온보딩 3개월, 난수 {a.seeds}가지 × 5명]")
    print(f"  반복결제: 정밀도 {o['fixed']['precision']:.0%}, 놓침 {o['fixed']['missed']}/{o['fixed']['needed']}")
    for k, v in sorted(o["level"].items()):
        print(f"  {k} 습관 금액 오차: 중앙값 {v['median']:.0%}, 90번째 {v['p90']:.0%} (n={v['n']})")
    print("  이유 질문이 덮는 변동지출: " + ", ".join(f"{k}개 {v:.0%}" for k, v in o["cover"].items()))
    print(f"  P1 배달 금~일 집중을 찾은 비율: {o['p1_weekend_found']:.0%}")
    n = noise()
    print(f"[우연한 변동, 개입 없음] 한 주 25% 감소 {n['one_week_down']:.0%}, 한 주 1.5배 {n['one_week_up']:.0%}, "
          f"2주 연속 25% 감소 {n['two_weeks_down']:.0%}")
    for factor, name in ((1.0, "변화 없음(거짓 해결)"), (0.5, "절반으로 줄임(찾아야 함)")):
        r = resolution(a.seeds, factor)
        print(f"[해결 판정, 8주 동안 매주] {name}: 지금 규칙 {r['now']:.0%} (중앙 {r['median_week']}주차), "
              f"처음 안(2주 연속 25%) {r['two_weeks_rule']:.0%} (n={r['n']})")
    w = false_solved(min(a.seeds, 20))
    print(f"[잘못된 해결, N1~N3 × 난수 {min(a.seeds, 20)}가지, 제안 없음] 쟁점 {w['issues']['n']}/{w['issues']['of']}, "
          f"해결로 찍힌 것 중 {w['entries']['n']}/{w['entries']['of']} (실행 {w['runs']}, 잔액이 음수라 뺀 것 {w['skipped']})")
    s = spikes()
    print(f"[급증 후보, 개입 없음] 한 주 규칙 {s['one_week']}건, 2주 연속 규칙 {s['two_weeks']}건 (용도·주 {s['weeks']}개 중)")
    for known in (True, False):
        f = forecasts(known)
        print(f"[이번 달 예상, 고정 항목 {'미리 앎' if known else '코드가 찾음'}] 평균 오차 {f['mean']:,.0f}, 중앙 {f['median']:,.0f}, 주차별 "
              + ", ".join(f"{k}주 {v:,.0f}" for k, v in f["by_week"].items()) + f", 범위에 든 비율 {f['in_range']:.0%} (n={f['n']})")
    f = forecasts(new=5)
    print(f"[이번 달 예상, 새 페르소나 N1~N3 × 난수 5가지] 평균 오차 {f['mean']:,.0f}, 범위에 든 비율 {f['in_range']:.0%} (n={f['n']})")


if __name__ == "__main__":
    main()
