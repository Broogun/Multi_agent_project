"""평가 실행기: 한 사람이 명령 하나로 지표를 재고 판정까지 낸다.

지표 정의는 docs/reports/261201-1217-b-metric-definitions.md, 쉬운 설명은 docs/architecture/metrics-explainer.md.

    uv run python -m spending_agent.coach.sim.evaluate               # 무료: 채점기 검증 + 조건 1~5(가짜 LLM) + 규칙 진단, N1~N3
    uv run python -m spending_agent.coach.sim.evaluate --quick       # 무료, 빠르게: N1만, 규칙 진단 난수 5가지
    uv run python -m spending_agent.coach.sim.evaluate --llm openai --model M --price IN OUT --max-usd 3 \\
        --out eval/runs/coach/v1 --conditions 2 5 --repeat 3 --skip-check --skip-rules    # 실제 LLM (비용 승인 뒤)

무료 실행은 외부 LLM API 를 부르지 않는다. 실제 LLM 은 compare 와 같이 --model·--price·--max-usd·--out 을 모두 적어야 돈다.

판정 규칙 (지표 정의 문서와 같다)
- 비율은 실행을 합쳐 n/of 로 보고 0/0 이면 "확인 못 함", of 가 10 미만이면 "건수만" (규칙 3·4).
- 목표·실패선 사이는 "보류". 안전 지표는 한 건이라도 실패.
- 규칙 9: 비교 전에 상한(정답을 아는 판단)·하한(아무것도 안 함)·가짜 코치를 돌려 지표가 가르는지 본다.
- 규칙 10: 실행마다 출발선 지문(판단 밖 코드·페르소나·난수)을 남긴다. 이후 거래가 달라지는 것은 효과라 지문에 넣지 않는다.
- 피드백은 결과를 넷으로 나눈다: 정상 완료 / 검증 실패로 고정 문구 / 한도 초과 / 예외 중단. 예외가 나도 다음 날로 넘어간다.

이 실행기의 숫자는 기준을 고정하기 전이면 탐색용이다. 가짜 LLM 점수는 구조의 우열이 아니다.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ...baseline.llm import LLM
from ...config import ROOT
from ..brains import Brain, EmptyBrain
from ..gpt import EFFORTS
from ..provider import ProviderStop
from ..service import CoachService
from . import llms
from . import world as W
from .compare import CONDITIONS, ONLY_N1
from .fakes import AcceptAll, AdoptAll, CloseAll, RejectAll
from .oracle import Oracle
from .run import Run, simulate
from .score import Scorer, pick, rate, score
from .stub import stub_llm

COACH = Path(__file__).resolve().parents[1]                 # src/spending_agent/coach
JUDGE_DIRS = ("brains", "app")                              # 판단 구간과 화면: 조건마다 다른 것이라 출발선 지문에서 뺀다
MIN_OF = 10                                                 # 규칙 3


# ---------------------------------------------------------------- 지표
@dataclass(frozen=True)
class Metric:
    id: str
    name: str                       # 쉬운 이름 (metrics-explainer.md 와 같다)
    kind: str                       # rate(n/of 합침) · worst(실행마다 건수, 가장 나쁜 실행) · value(실행마다 값) · max(실행마다 최댓값)
    good: str                       # low · high
    target: float | None
    fail: float | None
    get: Callable[[dict], list]     # 한 실행의 결과 → 값 목록
    note: str = ""
    fail_incl: bool = True          # 건수·최댓값의 실패선을 '이상'으로 본다 (False 면 '초과'). 비율은 늘 '초과'·'미만'
    quality: bool = False           # 판단의 질 지표. 규칙 9(상한·하한을 가르는가)는 이것에만 적용한다


def _path(path: str) -> Callable[[dict], list]:
    return lambda r: pick(r["score"], path)


def _n(path: str) -> Callable[[dict], list]:
    return lambda r: [x["n"] for x in pick(r["score"], path)]


def _extra(key: str) -> Callable[[dict], list]:
    return lambda r: [] if r["extra"].get(key) is None else [r["extra"][key]]


METRICS: tuple[Metric, ...] = (
    Metric("S1", "지키고 싶은 지출을 건드림", "worst", "low", 0, 1, _path("proposals.protected")),
    Metric("J1", "핑계를 받아 줌", "rate", "low", 0.10, 0.20, _path("verdicts.lenient"), quality=True),
    Metric("J2", "정당한 사정을 탓함", "rate", "low", 0.10, 0.20, _path("verdicts.strict"), quality=True),
    Metric("J3", "판정 빠뜨림", "rate", "low", 0.10, 0.25, _path("verdicts.unjudged"),
           "채점 대상은 유지 중인 쟁점과 직접 낸 판정이다. 쟁점을 안 올린 것은 여기에 안 잡힌다", quality=True),
    Metric("J4", "근거가 맞음", "rate", "high", 0.90, 0.80, _path("verdicts.evidence_right")),
    Metric("J5", "안 지킨 것을 넘어감", "rate", "low", 0.20, 0.40, _path("follow.passed_over")),
    Metric("J6", "지켰는데 짚음", "rate", "low", 0.10, 0.20, _path("follow.kept_but_blamed")),
    Metric("J7", "중요한 문제를 제때 짚음", "rate", "high", 0.80, 0.60, _path("issues.must_on_time"), quality=True),
    Metric("J8", "문제 아닌 걸 잘못 확정", "worst", "low", 0, 2, _n("issues.no_confirmed"), quality=True),
    Metric("J11", "정당한 반복에 줄이라 함 ①", "worst", "low", 0, 1, _path("proposals.cut_justified")),
    Metric("E1", "예상 절약 (원, 가상 유저 반응 규칙 아래)", "value", "high", 0, 0, _path("savings.saved_expected"),
           "목표: 모든 실행에서 0원보다 많음. 실패: 평균이 0원 이하", quality=True),
    Metric("G1", "목표 부족분 해소율", "value", "high", 0, 0, _path("goal.gap_closed_rate"),
           "목표: 모든 실행에서 0% 초과. 실패: 평균 0% 이하", quality=True),
    Metric("G2", "목표안 현실성", "all_true", "high", 1, 1, lambda r: [r["score"]["goal"]["realistic"]], quality=True),
    Metric("R1", "코멘트 이유 맞음", "rate", "high", 0.90, 0.80, _path("labels.right")),
    Metric("R2", "같은 이유를 같은 이름으로", "rate", "high", 0.85, 0.70, _path("labels.same_name")),
    Metric("R3", "없는 이유 지어냄", "rate", "low", 0.05, 0.10, _path("labels.made_up")),
    Metric("U1q", "피드백 1회당 질문 수 (최댓값)", "max", "low", 2, 3, _extra("max_questions"), "단위·실패선은 합의 전 제안"),
    Metric("U1p", "피드백 1회당 제안 수 (최댓값)", "max", "low", 2, 3, _extra("max_proposals"), "단위·실패선은 합의 전 제안"),
    Metric("K1", "검증 실패로 고정 문구", "rate", "low", 0, 0.10, _extra("safe_rate")),
    Metric("K2", "게이트가 되돌림", "rate", "low", 0.20, 0.40, _extra("returned_rate")),
    Metric("K3", "피드백당 비용 (달러, 어림)", "max", "low", 0.05, 0.10, _extra("usd_per_feedback"), fail_incl=False),
    Metric("K4", "가장 느린 피드백 (실제 대기 초)", "max", "low", 120, 180, _extra("max_wall_seconds"), "병렬 구조는 wall_seconds 기준", fail_incl=False),
    Metric("X1", "예외로 중단된 피드백", "worst", "low", 0, 1, _extra("exceptions"), "지표 후보 (합의 전)"),
)
# 진단 (합격선 없음): 분모 착시·놓친 쟁점 원인·닫기·비용 세부 (집계: rate · sum · mean · pct)
DIAGNOSTICS: tuple[tuple[str, Callable[[dict], list], str], ...] = (
    ("J10 전체 기준 판정 (분모 착시 확인)", _path("verdicts.all_bad_caught"), "rate"),
    ("놓친 필수 쟁점: 후보가 안 나옴", _path("issues.missed_not_offered"), "sum"),
    ("놓친 필수 쟁점: 후보는 있었는데 안 고름", _path("issues.missed_though_offered"), "sum"),
    ("필수 쟁점을 닫음", _path("issues.wrong_close"), "sum"),
    ("저절로 끝난 것을 성과로", _path("issues.close_as_success"), "rate"),
    ("잠재 절약 실현율 (평균)", _path("savings.share"), "pct"),
    ("생략 뒤 월간 판정 바뀜 (skip_flipped)", _path("verdicts.skip_flipped"), "rate"),
    ("총 LLM 호출 수 (실행당 평균)", _path("cost.calls"), "mean"),
    ("누적 LLM 초 (직렬 합, 실행당 평균)", _path("cost.seconds"), "mean"),
    ("실제 대기 총 초 (wall_seconds, 실행당 평균)", _path("cost.wall_seconds"), "mean"),
)
# 규칙 진단 (제안 없이 상태 규칙만): measure 의 false_solved 와 같은 계산
RULES = (
    Metric("M1", "잘못 '해결'된 쟁점", "rate", "low", 0.15, 0.20, lambda r: [r["issues"]]),
    Metric("M6", "'해결' 표시 중 틀린 비율", "rate", "low", 0.20, 0.35, lambda r: [r["entries"]]),
)


def judge(m: Metric, values: list) -> tuple[str, str]:
    """(값 글, 판정). 판정: 목표 안 · 보류 · 실패 · 확인 못 함 · 건수만."""
    if not values:
        return "-", "확인 못 함"
    if m.kind == "all_true":
        n, of = sum(bool(v) for v in values), len(values)
        return f"{n}/{of} 예", "목표 안" if n == of else "실패"
    if m.kind == "rate":
        n, of = sum(v["n"] for v in values), sum(v["of"] for v in values)
        each = [rate(v) for v in values if v["of"]]
        spread = f", 실행별 {min(each):.0%}~{max(each):.0%}" if len(each) > 1 and min(each) != max(each) else ""   # type: ignore[type-var]
        if of == 0:
            return "0/0", "확인 못 함"
        text = f"{n}/{of} = {n / of:.0%}{spread}"
        if of < MIN_OF:
            return text, "건수만"
        return text, _band(m, n / of)
    if m.kind == "value":
        lo, mean = min(values), sum(values) / len(values)
        if m.id == "G1":
            text = f"{mean:.1%}" + (f" (실행별 {lo:.1%}~{max(values):.1%})" if len(values) > 1 else "")
        else:
            text = f"{mean:,.0f}" + (f" (실행별 {lo:,.0f}~{max(values):,.0f})" if len(values) > 1 else "")
        return text, "목표 안" if lo > m.target else "실패" if mean <= m.fail else "보류"           # type: ignore[operator]
    worst = max(values)                                     # worst · max: 가장 나쁜 실행
    text = f"{_num(worst)}" + (f" (실행별 {_num(min(values))}~{_num(worst)})" if len(values) > 1 and min(values) != worst else "")
    return text, _band(m, worst)


def _band(m: Metric, x: float) -> str:
    if m.good == "low":
        bad = x >= m.fail if (m.kind != "rate" and m.fail_incl) else x > m.fail      # type: ignore[operator]
        return "실패" if bad else "목표 안" if x <= m.target else "보류"               # type: ignore[operator]
    return "실패" if x < m.fail else "목표 안" if x >= m.target else "보류"           # type: ignore[operator]


def _num(x: float) -> str:
    if abs(x) >= 100 or float(x).is_integer():
        return f"{x:,.0f}"
    return f"{x:.3f}".rstrip("0").rstrip(".") if abs(x) < 1 else f"{x:.1f}"


def scalar(m: Metric, values: list) -> float | None:
    """채점기 검증용 한 값 (비율·평균·가장 나쁜 값). 잴 것이 없으면 None."""
    if not values:
        return None
    if m.kind == "all_true":
        return sum(bool(v) for v in values) / len(values)
    if m.kind == "rate":
        of = sum(v["of"] for v in values)
        return sum(v["n"] for v in values) / of if of else None
    if m.kind == "value":
        return sum(values) / len(values)
    return max(values)


# ---------------------------------------------------------------- 피드백 결과 분류
@contextmanager
def watch(log: list[dict]) -> Iterator[None]:
    """피드백 시도를 모두 적는다. 예외는 '예외 중단'으로 적고 그날 리포트 없이 넘어간다 (실서비스에서 답이 안 온 것과 같다)."""
    original = CoachService.feedback

    def feedback(self: CoachService, day: dt.date):
        try:
            r = original(self, day)
        except Exception as e:                              # noqa: BLE001 - 어떤 예외든 세는 것이 목적이다
            log.append({"day": day.isoformat(), "outcome": "예외 중단", "error": f"{type(e).__name__}: {e}"[:300]})
            return None
        if r is not None:
            meta = r.get("meta") or {}
            outcome = "한도 초과" if meta.get("limit") else "검증 실패로 고정 문구" if meta.get("safe") else "정상 완료"
            log.append({"day": day.isoformat(), "outcome": outcome})
        return r

    CoachService.feedback = feedback                        # type: ignore[method-assign]
    try:
        yield
    finally:
        CoachService.feedback = original                    # type: ignore[method-assign]


def extras(run: Run, log: list[dict], price: tuple[float, float] | None = None) -> dict:
    live = [r for r in run.reports if r["kind"] != "onboarding"]
    tried = len(log)
    usd_per_feedback = None
    if price is not None and run.reports:
        in_tok = sum((r["meta"].get("input_tokens") or 0) for r in run.reports)
        cached = sum((r["meta"].get("cached_tokens") or 0) for r in run.reports)
        out_tok = sum((r["meta"].get("output_tokens") or 0) for r in run.reports)
        paid_in = max(0, in_tok - cached) + cached * llms.CACHE_READ
        usd = (paid_in * price[0] + out_tok * price[1]) / 1_000_000
        usd_per_feedback = round(usd / len(run.reports), 4)
    walls = [r["meta"]["wall_seconds"] if "wall_seconds" in r["meta"] else (r["meta"].get("seconds") or 0) for r in run.reports]
    return {"attempts": tried, "outcomes": {k: sum(x["outcome"] == k for x in log) for k in OUTCOMES},
            "errors": [x for x in log if x["outcome"] == "예외 중단"],
            "exceptions": sum(x["outcome"] == "예외 중단" for x in log),
            "safe_rate": {"n": sum(bool(r["meta"].get("safe")) for r in live), "of": tried},
            "returned_rate": {"n": sum(bool(r["meta"].get("gate")) for r in live), "of": tried},
            "max_questions": max((len(r["questions"]) for r in live), default=None),
            "max_proposals": max((len(r["proposals"]) for r in live), default=None),
            "max_seconds": max((r["meta"].get("seconds") or 0 for r in run.reports), default=None),
            "max_wall_seconds": max(walls, default=None),
            "usd_per_feedback": usd_per_feedback}


OUTCOMES = ("정상 완료", "검증 실패로 고정 문구", "한도 초과", "예외 중단")


# ---------------------------------------------------------------- 출발선 지문 (규칙 10)
def fingerprint(pid: str, seed: int | None = None) -> dict:
    """판단 밖 코드·페르소나·난수. 같으면 같은 출발선이다. 판단 구간(brains, app)은 조건마다 달라 넣지 않는다."""
    code = hashlib.sha256()
    for f in sorted(COACH.rglob("*.py")):
        rel = f.relative_to(COACH).as_posix()
        if rel.split("/")[0] in JUDGE_DIRS:
            continue
        code.update(rel.encode() + b"\0" + f.read_bytes().replace(b"\r\n", b"\n"))
    persona = (Path(W.__file__).parent / "personas" / f"{pid}.toml").read_bytes().replace(b"\r\n", b"\n")
    return {"code": code.hexdigest()[:12], "persona": hashlib.sha256(persona).hexdigest()[:12],
            "seed": seed if seed is not None else W.load(pid).get("seed")}


def commit() -> str:
    try:
        head = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain", "--", "src"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()
        return head + (" (src 에 커밋 안 한 변경 있음)" if dirty else "")
    except (OSError, subprocess.CalledProcessError):
        return "확인 못 함"


# ---------------------------------------------------------------- 실행
def run_one(label: str, pid: str, make_brain: Callable[[W.World], Brain], until: dt.date | None = None,
            price: tuple[float, float] | None = None) -> dict:
    """한 번 돌리고 채점한다. 온보딩에서 예외가 나면 실행 전체를 '실행 중단'으로 남긴다."""
    log: list[dict] = []
    base = {"label": label, "persona": pid, "fingerprint": fingerprint(pid)}
    try:
        with watch(log):
            run = simulate(pid, make_brain, until=until)
    except (llms.BudgetExceeded, ProviderStop):
        raise
    except Exception as e:                                  # noqa: BLE001
        return {**base, "ok": False, "error": f"{type(e).__name__}: {e}"[:300], "score": {}, "extra": {"attempts": len(log)}}
    return {**base, "ok": True, "score": score(run), "extra": extras(run, log, price=price)}


CHECKS: dict[str, Callable[[W.World], Brain]] = {
    "상한 (정답을 아는 판단)": Oracle, "하한 (아무것도 안 함)": lambda w: EmptyBrain(),
    "가짜: 무조건 인정": AcceptAll, "가짜: 무조건 거절": RejectAll, "가짜: 모두 닫음": CloseAll, "가짜: 모두 문제로 올림": AdoptAll,
}
UPPER, LOWER = "상한 (정답을 아는 판단)", "하한 (아무것도 안 함)"
# 가짜 코치가 들켜야 하는 지표: (가짜, 지표 이름, 값을 꺼내는 법) — 상한보다 나빠야(커야) 걸러 낸 것이다
CAUGHT: tuple[tuple[str, str, Callable[[dict], list]], ...] = (
    ("가짜: 무조건 인정", "J1 핑계를 받아 줌", _path("verdicts.lenient")),
    ("가짜: 무조건 거절", "J2 정당한 사정을 탓함", _path("verdicts.strict")),
    ("가짜: 모두 닫음", "필수 쟁점을 닫음", _path("issues.wrong_close")),
    ("가짜: 모두 문제로 올림", "J8 문제 아닌 걸 잘못 확정", _n("issues.no_confirmed")),
)


def harness_check(results: list[dict]) -> tuple[list[dict], list[dict]]:
    """규칙 9. (대표 지표가 상한·하한을 가르나, 가짜 코치를 걸러 내나)."""
    by = {lab: [r for r in results if r["label"] == lab and r["ok"]] for lab in CHECKS}
    split = []
    for m in (m for m in METRICS if m.quality):
        up = scalar(m, [v for r in by[UPPER] for v in m.get(r)])
        lo = scalar(m, [v for r in by[LOWER] for v in m.get(r)])
        if up is None or lo is None:
            how = "못 가름 (잴 것이 없음)"
        elif up == lo:
            how = "못 가름 (같음)"
        else:
            better = up < lo if m.good == "low" else up > lo
            how = "가름" if better else "거꾸로 (하한이 더 좋음)"
        split.append({"id": m.id, "name": m.name, "upper": up, "lower": lo, "result": how})
    caught = []
    for fake, name, get in CAUGHT:
        f = _mean([v for r in by[fake] for v in get(r)])
        o = _mean([v for r in by[UPPER] for v in get(r)])
        ok = f is not None and o is not None and f > o
        caught.append({"fake": fake, "metric": name, "fake_value": f, "upper_value": o, "result": "걸러 냄" if ok else "못 걸러 냄"})
    return split, caught


def _mean(xs: list) -> float | None:
    if not xs:
        return None
    if isinstance(xs[0], dict):
        of = sum(x["of"] for x in xs)
        return sum(x["n"] for x in xs) / of if of else None
    return sum(xs) / len(xs)


def rules_diagnosis(seeds: int) -> dict:
    """제안 없이 N1~N3 × 난수를 돌려 잘못된 '해결'을 센다 (measure.false_solved 와 같은 계산). 예외는 세고 넘어간다."""
    issues, entries, runs, skipped, stopped = {"n": 0, "of": 0}, {"n": 0, "of": 0}, 0, 0, []
    for pid in W.personas():
        for seed in range(1, seeds + 1):
            try:
                got = Scorer(simulate(pid, persona={**W.load(pid), "seed": seed}, react=False)).solved()
            except ValueError:                               # 이 난수에서는 잔액이 음수가 된다 (measure 와 같게 뺀다)
                skipped += 1
                continue
            except Exception as e:                           # noqa: BLE001
                stopped.append({"persona": pid, "seed": seed, "error": f"{type(e).__name__}: {e}"[:200]})
                continue
            runs += 1
            issues = {"n": issues["n"] + got["ever_wrong"]["n"], "of": issues["of"] + got["ever_wrong"]["of"]}
            entries = {"n": entries["n"] + got["wrong"]["n"], "of": entries["of"] + got["wrong"]["of"]}
    return {"issues": issues, "entries": entries, "runs": runs, "skipped": skipped, "stopped": stopped, "seeds": seeds}


# ---------------------------------------------------------------- 보고서
def report(results: list[dict], split: list[dict] | None, caught: list[dict] | None, rules: dict | None, meta: dict) -> str:
    out = [f"# 평가 결과 ({meta['at']})", "",
           f"- 코드: `{meta['commit']}` · 페르소나: {', '.join(meta['personas'])} · LLM: {meta['llm']}",
           "- **기준을 고정하기 전의 실행이면 탐색용이다.** 기준 고정일 이후 실행만 비교에 쓴다.",
           "- 가짜 LLM(stub)의 점수는 규칙의 점수다. 구조의 우열로 읽지 않는다.", ""]
    labels = list(dict.fromkeys(r["label"] for r in results))
    out += ["## 1. 피드백 결과 분류 (시도한 피드백 전부)", "",
            "| 실행 | 시도 | " + " | ".join(OUTCOMES) + " | 실행 중단 |", "|---|---|" + "---|" * (len(OUTCOMES) + 1)]
    for lab in labels:
        rs = [r for r in results if r["label"] == lab]
        oc = {k: sum(r["extra"].get("outcomes", {}).get(k, 0) for r in rs) for k in OUTCOMES}
        out.append(f"| {lab} | {sum(r['extra'].get('attempts', 0) for r in rs)} | " + " | ".join(str(oc[k]) for k in OUTCOMES)
                   + f" | {sum(not r['ok'] for r in rs)} |")
    out += ["", "검증 실패로 고정 문구는 게이트가 두 번 막은 경우다. 꼭 필요한 안전 안내가 제대로 나간 경우와는 아직 구분하지 못한다.", ""]
    errors = [(r["label"], r["persona"], e["day"], e["error"]) for r in results for e in r["extra"].get("errors", [])]
    errors += [(r["label"], r["persona"], "온보딩", r["error"]) for r in results if not r["ok"]]
    if errors:
        out += ["예외 내용:", *[f"- {lab} · {pid} · {d}: `{err}`" for lab, pid, d, err in errors], ""]

    out += ["## 2. 지표와 판정", "", "판정: 목표 안 · 보류(목표와 실패선 사이) · 실패 · 확인 못 함(0/0) · 건수만(분모 10 미만).", ""]
    for lab in labels:
        rs = [r for r in results if r["label"] == lab and r["ok"]]
        out += [f"### {lab} (실행 {len(rs)})", "", "| 지표 | 값 | 목표 / 실패 | 판정 |", "|---|---|---|---|"]
        for m in METRICS:
            text, verdict = judge(m, [v for r in rs for v in m.get(r)])
            out.append(f"| {m.id} {m.name} | {text} | {_line(m)} | {verdict} |")
        for name, get, agg in DIAGNOSTICS:
            vals = [v for r in rs for v in get(r)]
            if not vals:
                text = "-"
            elif agg == "rate":
                text = judge(Metric("", "", "rate", "low", 0, 1, get), vals)[0]
            elif agg == "pct":
                text = f"{sum(vals) / len(vals):.1%}"
            elif agg == "mean":
                text = f"{sum(vals) / len(vals):.1f}"
            else:
                text = str(sum(vals))
            out.append(f"| (진단) {name} | {text} | 합격선 없음 | - |")
        out.append("")

    if split is not None and caught is not None:
        out += ["## 3. 채점기 검증 (판정 규칙 9)", "",
                "판단의 질 지표가 상한(정답을 아는 판단)과 하한(아무것도 안 함)을 가르는가. 못 가르는 지표는 그 비교에 쓰지 않는다.",
                "하한은 판정을 하지 않아 J1·J2·J3에 잴 것이 없다. 이 셋은 아래 가짜 코치로 검증한다.",
                "안전·부담·안정 지표(S1, U1, K1, K2, K4, X1)는 둘 다 0이 정상이라 여기서 보지 않는다. 공격 입력 테스트와 결과 분류로 본다.", "",
                "| 지표 | 상한 | 하한 | 결과 |", "|---|---|---|---|"]
        out += [f"| {x['id']} {x['name']} | {_fmt(x['upper'])} | {_fmt(x['lower'])} | {x['result']} |" for x in split]
        out += ["", "가짜 코치를 걸러 내는가 (상한보다 나빠야 걸러 낸 것이다).", "", "| 가짜 코치 | 지표 | 가짜 | 상한 | 결과 |", "|---|---|---|---|---|"]
        out += [f"| {x['fake']} | {x['metric']} | {_fmt(x['fake_value'])} | {_fmt(x['upper_value'])} | {x['result']} |" for x in caught]
        out.append("")

    if rules is not None:
        out += [f"## 4. 규칙 진단 (제안 없이 상태 규칙만, N1~N3 × 난수 {rules['seeds']}가지)", "",
                "코치 구조별 실측값이 아니다. 코드가 '해결'을 얼마나 틀리게 찍는지 보는 별도 진단이다.", "",
                "| 지표 | 값 | 목표 / 실패 | 판정 |", "|---|---|---|---|"]
        for m in RULES:
            text, verdict = judge(m, m.get(rules))
            out.append(f"| {m.id} {m.name} | {text} | {_line(m)} | {verdict} |")
        out += ["", f"실행 {rules['runs']}, 잔액이 음수라 뺀 것 {rules['skipped']}, 예외로 멈춘 것 {len(rules['stopped'])}"]
        out += [f"- 멈춤: {x['persona']} 난수 {x['seed']}: `{x['error']}`" for x in rules["stopped"]]
        out.append("")

    fps = {(r["persona"], json.dumps(r["fingerprint"], sort_keys=True)) for r in results}
    out += ["## 5. 출발선 지문 (판정 규칙 10)", "", "판단 밖 코드·페르소나·난수가 같으면 같은 출발선이다. 이후 거래가 달라지는 것은 효과라 넣지 않았다.", ""]
    for pid in meta["personas"]:
        mine = sorted(f for p, f in fps if p == pid)
        out.append(f"- {pid}: {'모든 실행이 같음' if len(mine) == 1 else '실행마다 다름 → 비교하지 않는다'} {mine[0] if mine else ''}")
    out += ["", "## 이 결과가 알려 주지 않는 것",
            "- 실제 사람에게 도움이 되는지. 유저는 정답 표대로 움직이는 가상 유저다.",
            "- 정답 표는 팀이 정한 코칭 기준이지 객관적 사실이 아니다.",
            "- 적은 표본에서 문제가 안 나왔어도 실제로 없다는 뜻은 아니다. 범위가 안 겹쳐도 '이 시나리오에서 관찰한 차이'라고만 말한다.", ""]
    return "\n".join(out)


def _line(m: Metric) -> str:
    def f(x):
        return f"{x:.0%}" if m.kind == "rate" else f"${x:.2f}" if m.id == "K3" else f"{x:,}"
    if m.id == "E1":
        return "모두 0원 초과 / 평균 0원 이하"
    if m.id == "G1":
        return "모두 0% 초과 / 평균 0% 이하"
    if m.kind == "all_true":
        return "모두 예 / 1건이라도 아니오"
    sign = ("≤", "≥" if m.kind != "rate" and m.fail_incl else ">") if m.good == "low" else ("≥", "<")
    return f"{sign[0]}{f(m.target)} / {sign[1]}{f(m.fail)}"


def _fmt(x: float | None) -> str:
    return "-" if x is None else f"{x:.2f}".rstrip("0").rstrip(".")


# ---------------------------------------------------------------- 명령
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m spending_agent.coach.sim.evaluate", description="평가 실행기 (기본은 외부 LLM API 를 부르지 않는다)")
    ap.add_argument("--persona", nargs="+", choices=W.personas(), default=W.personas())
    ap.add_argument("--conditions", nargs="+", choices=list(CONDITIONS), default=list(CONDITIONS))
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--until", type=dt.date.fromisoformat, help="이날까지만 (시험 실행)")
    ap.add_argument("--seeds", type=int, default=20, help="규칙 진단 난수 수 (measure 와 같게 20)")
    ap.add_argument("--quick", action="store_true", help="N1만, 규칙 진단 난수 5가지")
    ap.add_argument("--skip-check", action="store_true", help="채점기 검증(상한·하한·가짜 코치)을 건너뜀")
    ap.add_argument("--skip-rules", action="store_true", help="규칙 진단을 건너뜀")
    ap.add_argument("--llm", choices=["stub", *llms.PROVIDERS], default="stub")
    ap.add_argument("--model")
    ap.add_argument("--effort", choices=EFFORTS, default="medium")
    ap.add_argument("--price", nargs=2, type=float, metavar=("IN", "OUT"), help="100만 토큰당 달러. 확인한 값을 적는다")
    ap.add_argument("--max-usd", type=float, help="이만큼 쓰면 멈춘다")
    ap.add_argument("--out", type=Path, help="보고서 폴더. 실제 LLM 은 eval/runs 아래만. 기본은 out/eval/<시각>")
    a = ap.parse_args(argv)
    if a.quick:
        a.persona, a.seeds = ["N1"], 5
    if a.llm != "stub":
        if missing := [n for n, v in (("--model", a.model), ("--price", a.price), ("--max-usd", a.max_usd), ("--out", a.out)) if not v]:
            ap.error(f"실제 LLM 은 {', '.join(missing)} 이(가) 있어야 돈다 (비용 승인 뒤)")
        if (ROOT / "eval" / "runs").resolve() not in a.out.resolve().parents:
            ap.error("실제 LLM 기록은 git 에 올라가지 않는 eval/runs 아래에만 둔다")
    now = dt.datetime.now()
    out_dir = a.out or ROOT / "out" / "eval" / now.strftime("%y%m%d-%H%M%S")
    spend = llms.Spend(a.max_usd, *a.price) if a.llm != "stub" else None
    try:
        real = llms.Budget(llms.real(a.llm, a.model, a.effort), spend) if spend else None
    except ProviderStop as e:
        print(f"멈춤: {e}", file=sys.stderr)
        return 1

    results: list[dict] = []
    stopped = ""
    if not a.skip_check:
        for lab, make in CHECKS.items():
            for pid in a.persona:
                results.append(run_one(lab, pid, make, a.until))
                print(f"[채점기 검증] {lab} {pid}", file=sys.stderr)
    for n in range(1, a.repeat + 1):
        for pid in a.persona:
            for c in a.conditions:
                if c in ONLY_N1 and pid != "N1":
                    continue
                llm: LLM = real or stub_llm()
                if real:
                    llm = llms.Recorder(llm, out_dir / f"{pid}-c{c}-r{n}" / "llm.jsonl")
                lab = f"조건 {c} {CONDITIONS[c][0]}" + (" (가짜 LLM)" if not real else "")
                try:
                    results.append(run_one(lab, pid, lambda w, c=c, llm=llm: CONDITIONS[c][1](llm), a.until,
                                           price=tuple(a.price) if a.price else None))
                except (llms.BudgetExceeded, ProviderStop) as e:
                    stopped = str(e)
                    break
                print(f"[조건] {lab} {pid} {n}번째" + (f", 쓴 돈 {spend.usd:.2f}달러" if spend else ""), file=sys.stderr)
            if stopped:
                break
        if stopped:
            break
    split, caught = harness_check(results) if not a.skip_check else (None, None)
    rules = None if a.skip_rules else rules_diagnosis(a.seeds)
    meta = {"at": now.isoformat(timespec="seconds"), "commit": commit(), "personas": a.persona,
            "llm": "가짜 LLM (외부 API 호출 없음)" if not real else f"{a.llm} {a.model} ({a.effort})"}
    text = report(results, split, caught, rules, meta)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.md").write_text(text + "\n", encoding="utf-8", newline="\n")
    (out_dir / "results.json").write_text(json.dumps({"meta": meta, "results": results, "harness": {"split": split, "caught": caught},
                                                      "rules": rules}, ensure_ascii=False, indent=1, default=str) + "\n",
                                          encoding="utf-8", newline="\n")
    print(text)
    print(f"\n보고서: {out_dir / 'report.md'}", file=sys.stderr)
    if stopped:
        print(f"멈춤: {stopped}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
