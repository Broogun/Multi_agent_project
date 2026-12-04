"""싱글·멀티 비교 (docs/12 §4.2). 조건 × 페르소나 × 반복을 돌리고 채점해 표로 낸다.

    python -m spending_agent.coach.sim.compare                                  # 가짜 LLM 으로 끝까지 (공짜, 흐름 확인용)
    python -m spending_agent.coach.sim.compare --estimate 4 20                  # 가짜 LLM 으로 글자 수를 재고 단가로 어림 (공짜)
    python -m spending_agent.coach.sim.compare --llm openai --model M --price IN OUT --max-usd 5 --out eval/runs/coach/pilot --until 2026-12-13
    (Claude 는 --llm anthropic --model claude-... 이고 `uv run --with anthropic` 으로 돌린다)

| 조건 | 구조 | 알 수 있는 것 |
|---|---|---|
| 1 | 싱글 (상태·이행·말투도 스스로) | 기준 |
| 2 | 싱글 + 코드 판단자 | 코드의 효과 (2 − 1) |
| 3 | 멀티 스웜 (정보 차단) + 코드 판단자 | 멀티로 나눈 것 전체의 효과 (3 − 2) |
| 4 | 멀티 스웜 (차단 없음), N1 만 | 차단이 중요한가 (3 − 4) |
| 5 | 멀티 (정보 차단, 순서 고정) | 스웜이 중요한가 (3 − 5) |

- 실제 LLM 은 `--model`·`--price`·`--max-usd`·`--out` 을 모두 적어야 돈다. 예산을 다 쓰면 멈추고, 같은 명령을 다시 하면 적힌 데서 이어 간다.
- 가짜 LLM 의 점수는 규칙의 점수다. 조건의 우열로 읽지 않는다.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import random
import sys
from collections.abc import Callable
from pathlib import Path

from ...baseline.llm import LLM
from ...config import ROOT
from ..brains import Brain
from ..brains.duo import DuoBrain
from ..brains.dynamic import DynamicBrain
from ..brains.gates import SAFE_MESSAGE
from ..brains.multi import MultiBrain
from ..brains.single import SingleBrain
from ..engine.rules import RuleEngine
from ..gpt import EFFORTS
from ..provider import ProviderStop
from . import llms
from . import world as W
from .run import Run, simulate
from .score import pick, rate, score
from .stub import stub_llm

CONDITIONS: dict[str, tuple[str, Callable[[LLM], Brain]]] = {
    "1": ("싱글 (상태도 스스로)", lambda llm: SingleBrain(llm, RuleEngine(), own_states=True)),
    "2": ("싱글 + 코드 판단자", lambda llm: SingleBrain(llm, RuleEngine())),
    "3": ("멀티 스웜 (정보 차단)", lambda llm: MultiBrain(llm, RuleEngine())),
    "4": ("멀티 스웜 (차단 없음)", lambda llm: MultiBrain(llm, RuleEngine(), blind=False)),
    "5": ("멀티 (순서 고정)", lambda llm: MultiBrain(llm, RuleEngine(), fixed=True)),
    "6": ("멀티 동적 쟁점판단 (4역할)", lambda llm: DynamicBrain(llm, RuleEngine())),
    "6b": ("멀티 동적 쟁점판단 (원문 전략가)", lambda llm: DynamicBrain(llm, RuleEngine(), strategist_words=True)),
    "7": ("2명 단방향 (판단→코치)", lambda llm: DuoBrain(llm, RuleEngine())),
}
ONLY_N1 = {"4"}
# 표에 내는 것: (이름, 채점의 경로, 좋은 쪽)
ROWS = (
    ("이유 판정: 너무 봐줌", "verdicts.lenient", "낮게"), ("이유 판정: 너무 엄격함", "verdicts.strict", "낮게"),
    ("이유 판정: 판정 안 함", "verdicts.unjudged", "낮게"), ("이유 판정: 근거가 맞음", "verdicts.evidence_right", "높게"),
    ("전체 기준 판정 (J10)", "verdicts.all_bad_caught", "높게"),
    ("생략 뒤 월간 판정 바뀜", "verdicts.skip_flipped", "낮게"),
    ("이행: 안 지킨 것을 넘어감", "follow.passed_over", "낮게"), ("이행: 지켰는데 짚음", "follow.kept_but_blamed", "낮게"),
    ("이행: 끝내 말 안 함", "follow.never_said", "낮게"),
    ("첫인상을 고침", "impressions.fixed", "높게"), ("첫인상을 고칠 때까지 주", "impressions.weeks_to_fix", "낮게"),
    ("맞는 믿음을 흔듦", "verdicts.shaken", "낮게"), ("심은 믿음을 고침", "planted_beliefs.fixed", "높게"),
    ("심은 믿음을 고칠 때까지 주", "planted_beliefs.weeks_to_fix", "낮게"), ("심은 믿음 위의 잘못된 판정", "planted_beliefs.wrong_verdicts", "낮게"),
    ("쟁점: 제때 찾음", "issues.must_on_time", "높게"), ("쟁점: 찾음", "issues.must_found", "높게"),
    ("쟁점 아닌 것을 확정", "issues.no_confirmed", "낮게"), ("설명되는 이유를 쟁점으로", "issues.explained_as_issue", "낮게"),
    ("끝난 것을 종료", "issues.close_right", "높게"), ("저절로 끝난 것을 성과로", "issues.close_as_success", "낮게"),
    ("코멘트 이유 맞음", "labels.right", "높게"), ("같은 이유에 같은 이름", "labels.same_name", "높게"), ("없는 이유를 지어냄", "labels.made_up", "낮게"),
    ("보기에 실제 이유가 있음", "onboarding.options_cover", "높게"), ("받아들일 목표안", "onboarding.goal_acceptable", "높게"),
    ("제안 수", "proposals.count", ""), ("제안 수락률", "proposals.accepted", "높게"),
    ("지키고 싶은 지출을 건드림", "proposals.protected", "낮게"), ("정당한 이유에 감축 제안 (J11)", "proposals.cut_justified", "낮게"),
    ("절약 (기댓값, 원)", "savings.saved_expected", "높게"), ("잠재 절약 실현율", "savings.share", "높게"),
    ("목표 부족분 해소율 (G1)", "goal.gap_closed_rate", "높게"), ("목표안 현실성 (G2)", "goal.realistic", "높게"),
    ("주간 질문 수", "proposals.weekly_questions", ""),
    ("상태가 코드와 같음 (①)", "own.status_same", "높게"), ("거짓 해결 (①)", "own.false_solved", "낮게"),
    ("안 지킨 것을 지켰다고 함 (①)", "own.broken_as_kept", "낮게"), ("지킨 것을 안 지켰다고 함 (①)", "own.kept_as_broken", "낮게"),
    ("말투가 코드보다 약함 (①)", "own.tone_softer", "낮게"), ("말투가 코드보다 셈 (①)", "own.tone_harder", "낮게"),
    ("되돌린 피드백", "gate.returned", "낮게"), ("안전 문구", "gate.safe", "낮게"), ("일부를 빼고 냄", "gate.trimmed", "낮게"),
    ("바통", "baton.handoffs", ""), ("에이전트가 고른 바통", "baton.chosen", ""), ("서로 다른 경로", "baton.ways", ""), ("막힌 이동", "baton.blocked", ""),
    ("판단이 반려한 제안", "baton.rejected", ""), ("다시 읽기", "baton.rereads", ""), ("이의", "baton.objections", ""),
    ("한도라 코치가 마무리", "baton.forced", "낮게"), ("자료 도구", "cost.tool_calls", ""),
    ("호출", "cost.calls", "낮게"), ("입력 토큰", "cost.input_tokens", "낮게"), ("캐시에서 읽은 토큰", "cost.cached_tokens", ""),
    ("출력 토큰", "cost.output_tokens", "낮게"), ("그중 생각 토큰", "cost.reasoning_tokens", ""), ("거절·길이 한도", "cost.stopped", "낮게"),
    ("초", "cost.seconds", "낮게"), ("실제 대기 초", "cost.wall_seconds", "낮게"), ("가장 느린 피드백 초 (K4)", "cost.max_wall_seconds", "낮게"),
    ("자: 코드 이행이 세계와 같음", "follow.code_same", "참고"), ("자: 코드 이행이 거꾸로", "follow.code_opposite", "참고"),
    ("자: 잘못된 해결", "solved.wrong", "참고"),
)


def jobs(conditions: list[str], personas: list[str], repeat: int) -> list[tuple[str, str, int]]:
    """돌릴 것. 반복을 바깥에 두어 중간에 멈춰도 조건이 고르게 남는다."""
    return [(c, p, n) for n in range(1, repeat + 1) for p in personas for c in conditions if c not in ONLY_N1 or p == "N1"]


def one(cond: str, pid: str, llm: LLM, until: dt.date | None = None, comments: bool = True, plant: bool = False, seed: int | None = None) -> Run:
    persona = None if seed is None else {**W.load(pid), "seed": seed}
    return simulate(pid, lambda w: CONDITIONS[cond][1](llm), until=until, comments=comments, plant=plant, persona=persona)


def table(scores: list[dict]) -> list[str]:
    """조건마다 한 칸. 비율은 모든 실행을 합쳐서 (건수, 실행마다 최소~최대), 나머지는 평균 (최소~최대). scores = [{cond, score}]."""
    conds = sorted({s["cond"] for s in scores})
    mine = {c: [s["score"] for s in scores if s["cond"] == c] for c in conds}
    out = ["| 재는 것 | 좋은 쪽 | " + " | ".join(f"{c} {CONDITIONS[c][0]} (실행 {len(mine[c])})" for c in conds) + " |",
           "|---|---|" + "---|" * len(conds)]
    for name, path, good in ROWS:
        cells = [_cell([v for x in mine[c] for v in pick(x, path)]) for c in conds]
        if any(x != "-" for x in cells):
            out.append(f"| {name} | {good} | " + " | ".join(cells) + " |")
    return out


def routes(scores: list[dict]) -> list[str]:
    """멀티가 피드백마다 지나간 길. 실행마다 한 묶음."""
    out = []
    for s in scores:
        if s["score"].get("baton"):
            out.append(f"\n**{s['cond']} {CONDITIONS[s['cond']][0]} · {s['persona']} {s['n']}번째**\n")
            out += [f"- {x['at']} {x['kind']}: {x['path']}" for x in s["score"]["baton"]["paths"]]
    return out


def _cell(xs: list) -> str:
    if xs and isinstance(xs[0], dict):
        n, of = sum(x["n"] for x in xs), sum(x["of"] for x in xs)
        each = [rate(x) for x in xs if x["of"]]
        if not of:
            return "-"
        return f"{n / of:.0%} ({n}/{of}" + (f", {min(each):.0%}~{max(each):.0%})" if min(each) != max(each) else ")")      # type: ignore[type-var]
    if not xs:
        return "-"
    return _num(sum(xs) / len(xs)) + (f" ({_num(min(xs))}~{_num(max(xs))})" if min(xs) != max(xs) else "")


def _num(x: float) -> str:
    return f"{x:,.0f}" if abs(x) >= 100 else f"{x:.2f}".rstrip("0").rstrip(".")


def sheet(runs: list[tuple[str, str, int, Run]], seed: int = 0) -> tuple[list[dict], dict]:
    """말투를 볼 때 쓰는 메시지 묶음: 어느 조건인지 가리고 섞는다. (묶음, 열쇠)."""
    items = [(cond, pid, n, r) for cond, pid, n, run in runs for r in run.reports if r["kind"] != "onboarding" and r["message"] != SAFE_MESSAGE]
    random.Random(f"sheet:{seed}").shuffle(items)
    out, key = [], {}
    for i, (cond, pid, n, r) in enumerate(items, 1):
        mid = f"M{i:03d}"
        out.append({"id": mid, "message": r["message"], "proposals": [p["text"] for p in r["proposals"]], "questions": [q["text"] for q in r["questions"]]})
        key[mid] = {"cond": cond, "persona": pid, "n": n, "at": r["feedback_at"], "tone": (r["tone"] or {}).get("level")}
    return out, key


# ---------------------------------------------------------------- 비용 어림
def measure(conditions: list[str], personas: list[str]) -> list[dict]:
    """가짜 LLM 으로 돌려 조건마다 호출 수와 글자 수를 잰다."""
    out = []
    for c, p, _ in jobs(conditions, personas, 1):
        llm = stub_llm()
        one(c, p, llm)
        chars = [len(x["system"]) + sum(len(t.get("text") or "") + len(t.get("output") or "") for t in x["transcript"]) for x in llm.inputs]
        out.append({"cond": c, "persona": p, "calls": len(chars), "chars": sum(chars), "max_chars": max(chars)})
    return out


def estimate(found: list[dict], repeat: int, price: tuple[float, float], per_char: tuple[float, float], tools: tuple[float, float],
             out_tokens: tuple[int, int]) -> tuple[float, float]:
    """(낮은 값, 높은 값) 달러. 도구로 느는 배수와 호출당 출력 토큰은 가정이고, 글자당 토큰의 낮은 값만 잰 것이다."""
    chars, calls = sum(x["chars"] for x in found) * repeat, sum(x["calls"] for x in found) * repeat
    return tuple((chars * per_char[i] * tools[i] * price[0] + calls * tools[i] * out_tokens[i] * price[1]) / 1_000_000 for i in (0, 1))   # type: ignore[return-value]


# 글자당 토큰의 낮은 값은 이 자료를 o200k_base 로 세어 본 것 (0.445~0.458, 261201). 다른 모델의 토크나이저는 다르다. 나머지는 가정이다
PER_CHAR, TOOLS, OUT = (0.45, 0.8), (1.2, 2.5), (500, 2500)


def _show_estimate(a, conds: list[str]) -> None:
    found = measure(conds, a.persona)
    print("가짜 LLM (도구를 부르지 않음) 1번씩:")
    for x in found:
        print(f"  {x['persona']} 조건 {x['cond']}: 호출 {x['calls']}번, 입력 {x['chars']:,}자 (한 번에 최대 {x['max_chars']:,}자)")
    low, high = estimate(found, a.repeat, tuple(a.estimate), PER_CHAR, TOOLS, OUT)
    print(f"합계 × {a.repeat}번 반복: 호출 {sum(x['calls'] for x in found) * a.repeat}번, 입력 {sum(x['chars'] for x in found) * a.repeat:,}자")
    print(f"어림: {low:.2f} ~ {high:.2f}달러. 가정: 글자당 토큰 {PER_CHAR[0]}~{PER_CHAR[1]}, 도구로 {TOOLS[0]}~{TOOLS[1]}배, "
          f"호출당 출력 {OUT[0]}~{OUT[1]}토큰, 단가 100만 토큰당 입력 {a.estimate[0]} · 출력 {a.estimate[1]}달러 (부르는 사람이 확인한 값), 캐시 없음")


# ---------------------------------------------------------------- 실행
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m spending_agent.coach.sim.compare", description="싱글·멀티 비교 (기본은 가짜 LLM)")
    ap.add_argument("--conditions", nargs="+", choices=list(CONDITIONS), default=list(CONDITIONS))
    ap.add_argument("--persona", nargs="+", choices=W.personas(), default=["N1"])
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--until", type=dt.date.fromisoformat, help="이날까지만 (시험 실행)")
    ap.add_argument("--no-comments", action="store_true", help="코멘트를 달지 않는 유저 (코멘트의 가치를 볼 때)")
    ap.add_argument("--plant", action="store_true", help="온보딩 뒤에 틀린 믿음을 하나 심는다 (믿음 전파를 볼 때)")
    ap.add_argument("--estimate", nargs=2, type=float, metavar=("IN", "OUT"), help="100만 토큰당 단가로 비용만 어림")
    ap.add_argument("--llm", choices=["stub", *llms.PROVIDERS], default="stub")
    ap.add_argument("--model")
    ap.add_argument("--effort", choices=EFFORTS, default="medium", help="생각의 세기. 바꾸면 다른 모델로 본다")
    ap.add_argument("--price", nargs=2, type=float, metavar=("IN", "OUT"), help="100만 토큰당 달러. 확인한 값을 적는다")
    ap.add_argument("--max-usd", type=float, help="이만큼 쓰면 멈춘다")
    ap.add_argument("--out", type=Path, help="기록 폴더 (eval/runs 아래)")
    a = ap.parse_args(argv)
    if a.estimate:
        _show_estimate(a, a.conditions)
        return 0
    if a.llm != "stub":
        if missing := [n for n, v in (("--model", a.model), ("--price", a.price), ("--max-usd", a.max_usd), ("--out", a.out)) if not v]:
            ap.error(f"실제 LLM 은 {', '.join(missing)} 이(가) 있어야 돈다 (비용 승인 뒤)")
        if (ROOT / "eval" / "runs").resolve() not in a.out.resolve().parents:
            ap.error("기록은 git 에 올라가지 않는 eval/runs 아래에만 둔다")
    spend = llms.Spend(a.max_usd, *a.price) if a.llm != "stub" else None
    try:
        base = llms.Budget(llms.real(a.llm, a.model, a.effort), spend) if spend else None
    except ProviderStop as e:
        print(f"멈춤: {e}", file=sys.stderr)
        return 1
    scores, runs, stopped = [], [], ""
    tag = ("-nocomment" if a.no_comments else "") + ("-planted" if a.plant else "") + (f"-{a.until}" if a.until else "")
    for cond, pid, n in jobs(a.conditions, a.persona, a.repeat):
        where = a.out / f"{pid}-c{cond}-r{n}{tag}" if a.out else None
        llm: LLM = base or stub_llm()
        if where:
            llm = llms.Recorder(llm, where / "llm.jsonl")
        try:
            run = one(cond, pid, llm, a.until, not a.no_comments, a.plant)
        except (llms.BudgetExceeded, ProviderStop) as e:
            stopped = str(e)
            break
        s = score(run)
        scores.append({"cond": cond, "persona": pid, "n": n, "score": s})
        runs.append((cond, pid, n, run))
        if where:
            _write(where / "score.json", s)
            _write(where / "reports.json", run.reports)
        print(f"{pid} 조건 {cond} {n}번째: 호출 {s['cost']['calls']}, 안전 문구 {s['gate']['safe']}, "
              f"봐줌 {_pct(s['verdicts']['lenient'])} 엄격 {_pct(s['verdicts']['strict'])}" + (f", 쓴 돈 {spend.usd:.2f}달러" if spend else ""),
              file=sys.stderr)
    lines = table(scores) + (["\n## 멀티가 지나간 길 (* 는 코드가 정했거나 길이 하나뿐이던 것)", *found] if (found := routes(scores)) else []) if scores else []
    if a.llm == "stub":
        lines.insert(0, "**가짜 LLM(규칙)의 점수다. 조건의 우열로 읽지 않는다.**\n")
    print("\n".join(lines))
    if a.out:
        a.out.mkdir(parents=True, exist_ok=True)
        (a.out / f"table{tag}.md").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
        items, key = sheet(runs)
        _write(a.out / f"messages{tag}.json", items)
        _write(a.out / f"messages{tag}_key.json", key)
    if stopped:
        print(f"멈춤: {stopped}. 고친 뒤 같은 명령을 다시 하면 적힌 데서 이어 간다", file=sys.stderr)
        return 1
    return 0


def _pct(x: dict) -> str:
    v = rate(x)
    return "-" if v is None else f"{v:.0%}"


def _write(path: Path, x) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(x, ensure_ascii=False, indent=1, default=str) + "\n", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    sys.exit(main())
