"""케이스 6: 쟁점별 동적 Judge 서브에이전트 + 4역할(Analyst · Issue Judge×N · Strategist · Coach).

    Analyst (Q&A·코멘트 정규화 & 대상 선별)
      ↓ (LangGraph Send 동적 Fan-out)
    Issue Judge × N (쟁점/후보 1건당 1개, 정보 차단 유지, 병렬)
      ↓ (Fan-in 병합)
    Strategist (확정 쟁점 대안 조합 + T1 compare_plans / T2 open_search_panel 격리 검색 창)
      ↓ (제안이 있는 쟁점만)
    Issue Judge 승인·반려 (구조화 제안만, 문장 제외)
      ↓
    Coach (유일한 유저 창구 1회; 새 근거 이의 시 해당 쟁점 Judge 1개만 조건부 재심)

- 온보딩: Q1 생활·Q3 고민·이유 Q&A 전부를 정규화해 후보별 Judge 가 초기 잠정 쟁점을 추출한다.
- 주간: 변화가 있는 쟁점(신규 후보·잠정·새 코멘트/답·상태 변화·미판정 의도)만 선택적 동적 스폰한다.
  새로 '확정' 채택한 후보는 같은 주에 바로 판정·제안할 수 있다.
- 월간: 주간과 별도 모드로 3종 전면 블라인드 재검토(열린 쟁점 재판정 + 이번 달 종료/해결 오판 재검증 +
  미추적 누적 지출 재스캔)와 다음 달 전략 재계획을 수행한다.
- 검색 격리 (docs/06): SearchPanelEvent 는 State·DB·에이전트에 넣지 않고 Draft.search_panels 로만 직행한다.
"""
from __future__ import annotations

import json
import operator
import threading
import time
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send
from langsmith import tracing_context

from ...baseline.llm import LLM
from ..engine import Engine
from ..engine import candidates as C
from ..engine.flows import use_of
from ..engine.ledger import can_confirm
from ..types import Board
from . import Draft, gates, prompts, sight, toolbox
from .loop import talk
from .search_tools import PlanFetcher, build_search_tools
from .single import Reader, to_draft

MAX_OBJECTIONS = 1
MONTHLY_MISSED_MAX = 3


def _dicts(x) -> list[dict]:
    return [i for i in x if isinstance(i, dict)] if isinstance(x, list) else []


def _prop_key(p: dict) -> str:
    return json.dumps([p.get("issue_id"), p.get("target"), p.get("action"), p.get("strength") or {}],
                      ensure_ascii=False, sort_keys=True, default=str)


def _fresh_words(board: Board) -> list[dict]:
    """지난 피드백 뒤에 유저가 직접 쓴 답 (고정 생활·고민 및 이유·주간 질문)."""
    new = {q["question_id"] for q, a in board.view.answers if board.since is None or a["answered_at"] > board.since}
    return [a for a in sight.answers(board.view)
            if (a["kind"] in ("reason", "weekly") or (a["kind"] == "fixed" and "지키고" not in a["target"]))
            and a["text"] and a["question_id"] in new]


def _protected_solved_ids(board: Board) -> set[str]:
    """수락한 제안 성과로 '해결' 판정된 쟁점 ID — 종료로 덮어쓸 수 없다."""
    v = board.view
    ym = v.today[:7]
    solved_now = {e["issue_id"] for e in board.ledger if e["status"] == "해결"}
    if board.kind == "monthly":
        solved_now |= {i["issue_id"] for i in v.issues
                       if (last := v.status_of(i["issue_id"])) is not None
                       and last["status"] == "해결" and last["feedback_at"].startswith(ym)}
    last_rx = {r["proposal_id"]: r["decision"] for r in v.reactions}
    accepted = {p["issue_id"] for p in v.proposals if last_rx.get(p["proposal_id"]) == "수락"}
    return solved_now & accepted


def _clean_evidence(evidence, reason: str, labels: dict) -> list:
    """다른 이유 이름이 붙은 코멘트 ID 가 섞였으면 걷어낸다 (비게 되면 원본 유지)."""
    if not isinstance(evidence, list):
        return []
    kept = [e for e in evidence if not (isinstance(e, str) and e in labels and (lbl := labels[e].get("reason")) and lbl != reason)]
    return kept or evidence


def _monthly_review_issues(board: Board) -> list[dict]:
    """월간 재검토 2축: 이번 달에 '해결' 또는 '종료'된 쟁점(열린 쟁점 제외)의 블라인드 요약."""
    v = board.view
    ym = v.today[:7]
    open_ids = board.open_ids()
    open_hs_uses = {i["target"] for i in v.open_issues() if i["type"] in (C.HABIT, C.SPIKE)}
    pats = {p["use"]: p for p in sight.patterns(board)}
    follow = {f["proposal_id"]: f for f in board.follow_ups}
    promises = [{**p, **({k: follow[p["proposal_id"]][k] for k in ("state", "calc")} if p["proposal_id"] in follow else {})}
                for p in sight.proposals(v)]
    traj = board.trajectory or {}
    out = []
    for i in v.issues:
        iid = i["issue_id"]
        if iid in open_ids:
            continue
        last = v.status_of(iid)
        if last is None or last["status"] not in ("해결", "종료") or not last["feedback_at"].startswith(ym):
            continue
        use, _, reason = i["target"].partition(C.SEP)
        p = pats.get(use)
        mine_promises = [pr for pr in promises if pr["issue_id"] == iid]
        # 수락한 제안 성과로 해결된 쟁점은 게이트상 종료 불가이므로 월간 종료 재검토를 생략한다
        if last["status"] == "해결" and any(pr.get("decision") == "수락" for pr in mine_promises):
            continue
        # 같은 용도의 HABIT/SPIKE 가 이미 열려 있으면 종료된 쟁점을 다시 열지 않는다
        if last["status"] == "종료" and i["type"] in (C.HABIT, C.SPIKE) and i["target"] in open_hs_uses:
            continue
        item = {
            "issue_id": iid, "type": i["type"], "target": i["target"], "certainty": i["certainty"],
            "last_status": last["status"], "last_on": last["feedback_at"][:10], "close_reason": last.get("close_reason"),
            "promises": mine_promises,
            "trajectory": traj.get(iid),
        }
        if p:
            item["spend"] = {"week": p["week"], "four_weeks": p["four_weeks"], "usual_week": p["base"], "no_reason": p["no_reason"]}
            item["intents"] = [{**x, "repeated": x["count"] >= C.REPEAT_MIN}
                               for x in p["reasons"] if not reason or x["reason"] == reason]
        out.append(item)
    return out


def _select_targets(board: Board, judge_data: dict, contexts: list[dict], *, force_all: bool = False) -> tuple[list[dict], list[str]]:
    """시점별 동적 Issue Judge 대상 목록과 주간 생략 쟁점 ID 목록."""
    v = board.view
    pats = {p["use"]: p for p in sight.patterns(board)}
    traj = board.trajectory or {}
    targets: list[dict] = []
    skipped: list[str] = []

    def add(item_kind: str, item: dict, **extra) -> None:
        targets.append({"idx": len(targets), "item_kind": item_kind, "item": item, "contexts": contexts, **extra})

    if board.kind == "onboarding":
        ans_by = judge_data.get("answers", [])
        for c in judge_data.get("candidates", []):
            related = [a for a in ans_by if c["target"] in a["target"] or a["target"] in c["target"]]
            add("candidate", c, answers=related)
        return targets, skipped

    # 신규 후보 (주간·월간 공통): 같은 주 즉시 판정할 수 있게 해당 용도의 intents 도 함께 붙인다
    for c in judge_data.get("candidates", []):
        use, _, reason = c["target"].partition(C.SEP)
        p = pats.get(use)
        intents = ([{**x, "repeated": x["count"] >= C.REPEAT_MIN}
                    for x in p["reasons"] if not reason or x["reason"] == reason] if p else [])
        add("candidate", {**c, "intents": intents, **({"spend": {"week": p["week"], "four_weeks": p["four_weeks"],
                                                                 "usual_week": p["base"], "no_reason": p["no_reason"]}} if p else {})})

    if board.kind == "weekly":
        rows = {r["거래ID"]: r for r in v.rows}
        new_uses: set[str] = set()
        for cm in board.new_comments:
            if (r := rows.get(cm["tx_id"])) is not None:
                new_uses.update({use_of(r), r["내용"]})
        new_qids = {q["question_id"] for q, a in v.answers if board.since and a["answered_at"] > board.since}
        for case in judge_data.get("cases", []):
            now = case.get("now") or {}
            changed = (
                force_all
                or case["certainty"] == "잠정"
                or bool(sight._keys(case, v) & new_uses)
                or any(a["question_id"] in new_qids for a in case.get("said", []))
                or case.get("before") == "해결"
                or now.get("status") == "해결"
                or now.get("direction") in ("좋아짐", "나빠짐")
                or any("last" not in x for x in case.get("intents", []))
            )
            if changed:
                add("case", case)
            else:
                skipped.append(case["issue_id"])
        return targets, skipped

    # 월간 전용 3종 전면 블라인드 재검토: ① 열린 쟁점 전부 ② 이번 달 종료·해결 ③ 주간에 놓친 누적 지출
    for case in judge_data.get("cases", []):
        add("open_case", {**case, "trajectory": traj.get(case["issue_id"])})
    for old_item in _monthly_review_issues(board):
        add("closed_or_solved", old_item)
    keep = gates.protected_text(v)
    for m in C.monthly_missed(v, board.patterns, board.candidates)[:MONTHLY_MISSED_MAX]:
        p = pats.get(m["target"])
        intents = ([{**x, "repeated": x["count"] >= C.REPEAT_MIN} for x in p["reasons"]] if p else [])
        shown = {k: x for k, x in m.items() if k != "evidence"}
        shown |= {"can_confirm": can_confirm(m, v), "protected": gates.is_protected(m["target"], keep), "intents": intents}   # type: ignore[arg-type]
        add("missed_use", shown, raw_evidence=list(m["evidence"]))
    return targets, skipped


class DynamicState(TypedDict):
    entry: str
    contexts: list[dict]
    targets: list[dict]
    skipped_issues: list[str]
    judge_results: Annotated[list[dict], operator.add]
    judged: dict
    changed: list[dict]
    goal_proposal: dict | None
    proposals: list[dict]
    plan_notes: str
    approval_results: Annotated[list[dict], operator.add]
    approved_proposals: list[dict]
    rejected_proposals: list[dict]
    coached: dict
    objection: dict | None
    objections: int
    stage_problems: dict[str, list[str]]
    retry_idxs: list[int]
    trace: Annotated[list[dict], operator.add]


class DynamicBrain:
    """케이스 6: 쟁점별 동적 Issue Judge×N + 4역할(Analyst · Issue Judge · Strategist · Coach)."""

    name = "dynamic"

    def __init__(
        self,
        llm: LLM,
        engine: Engine,
        *,
        blind: bool = True,
        plan_fetcher: PlanFetcher | None = None,
        searcher: Any = None,
        max_concurrency: int | None = None,
    ):
        self.llm, self.engine, self.blind = llm, engine, blind
        self.plan_fetcher, self.searcher = plan_fetcher, searcher
        self.max_concurrency = (1 if getattr(llm, "model", "") == "stub" else 4) if max_concurrency is None else max_concurrency
        self.reader = Reader(llm, sight.READER)
        self.question_options = self.reader.question_options
        self.confirm_statements = self.reader.confirm_statements
        self.label = self.reader.label
        self._board: Board | None = None
        self._seen: list = []
        self._seen_lock = threading.Lock()
        self._panels: list[dict] = []               # UI 직행 SearchPanelEvent (State·DB 비유입, docs/06)
        self._state: dict | None = None
        self._t0: float = 0.0
        self.graph = self._build()

    def onboarding(self, board: Board, problems: list[str]) -> Draft:
        self.reader.start("onboarding")
        return self._run(board, problems)

    def review(self, board: Board, problems: list[str]) -> Draft:
        self.reader.start(board.view.cutoff)
        return self._run(board, problems)

    # ================================================================ 그래프 조립
    def _build(self):
        g = StateGraph(DynamicState)
        g.add_node("analyst", self._analyst)
        g.add_node("issue_judge", self._issue_judge)
        g.add_node("merge_judges", self._merge_judges)
        g.add_node("strategist", self._strategist)
        g.add_node("approve_judge", self._approve_judge)
        g.add_node("merge_approvals", self._merge_approvals)
        g.add_node("coach", self._coach)
        g.add_node("rejudge_one", self._rejudge_one)

        g.add_conditional_edges(START, lambda s: s["entry"], ["analyst", "strategist", "coach"])
        g.add_conditional_edges("analyst", self._fanout_judges, ["issue_judge", "merge_judges"])
        g.add_edge("issue_judge", "merge_judges")
        g.add_edge("merge_judges", "strategist")
        g.add_conditional_edges("strategist", self._fanout_approvals, ["approve_judge", "coach"])
        g.add_edge("approve_judge", "merge_approvals")
        g.add_edge("merge_approvals", "coach")
        g.add_conditional_edges("coach", self._after_coach, ["rejudge_one", END])
        g.add_edge("rejudge_one", "coach")
        return g.compile()

    def _run(self, board: Board, problems: list[str]) -> Draft:
        retry = bool(problems and self._state is not None and self._board is not None and self._board.view.cutoff == board.view.cutoff)
        self._board = board
        if retry and self._state is not None:
            init = self._reopen_state(self._state, board, problems)
        else:
            self._seen, self._panels, self._t0 = [], [], time.monotonic()
            init: DynamicState = {
                "entry": "analyst",
                "contexts": self.reader.contexts(board.view),
                "targets": [],
                "skipped_issues": [],
                "judge_results": [],
                "judged": {"adopt": [], "confirm": [], "close": [], "reopen": [], "verdicts": []},
                "changed": [],
                "goal_proposal": None,
                "proposals": [],
                "plan_notes": "",
                "approval_results": [],
                "approved_proposals": [],
                "rejected_proposals": [],
                "coached": {},
                "objection": None,
                "objections": 0,
                "stage_problems": {},
                "retry_idxs": [],
                "trace": [],
            }
        with tracing_context(enabled=False):
            out = self.graph.invoke(init, {"recursion_limit": 40, "max_concurrency": self.max_concurrency})
        self._state = out
        return self._to_draft(out, board)

    @staticmethod
    def _failed_target_idxs(prev: dict, p_judge: list[str]) -> list[int]:
        """게이트 오류 문구에서 문제가 난 쟁점/후보 idx 만 추린다 (특정 불가 시 빈 목록 → 전체 재실행)."""
        if not p_judge:
            return []
        joined = "\n".join(p_judge)
        hit = []
        for res in prev.get("judge_results") or []:
            item, got = res.get("item") or {}, res.get("got") or {}
            tokens = [str(item.get(k) or "") for k in ("issue_id", "candidate_id", "target") if item.get(k)]
            tokens += [str(v.get("reason") or "") for v in _dicts(got.get("verdicts")) if v.get("reason")]
            if any(tok and tok in joined for tok in tokens):
                hit.append(res["idx"])
        return sorted(set(hit))

    def _reopen_state(self, prev: dict, board: Board, problems: list[str]) -> DynamicState:
        """게이트 되돌림: 문제 난 단계(그리고 가능하면 문제 난 쟁점 Judge 만)부터 다시 돌린다."""
        d = self._to_draft(prev, board)
        bad_ledger = set() if gates.shape_problems(d) else set(gates.ledger_problems(d, board))
        bad_prop = set() if gates.shape_problems(d) else set(gates.proposal_problems(d, board))
        p_judge = [p for p in problems if p in bad_ledger]
        p_strat = [p for p in problems if p in bad_prop and p not in bad_ledger]
        p_coach = [p for p in problems if p not in bad_ledger and p not in bad_prop]
        entry = "analyst" if p_judge else "strategist" if p_strat else "coach"
        retry_idxs = self._failed_target_idxs(prev, p_judge) if entry == "analyst" else []
        kept_results = ([r for r in prev["judge_results"] if r["idx"] not in retry_idxs]
                        if entry == "analyst" and retry_idxs else ([] if entry == "analyst" else prev["judge_results"]))
        return {
            **prev,
            "entry": entry,
            "judge_results": kept_results,
            "approval_results": [] if entry in ("analyst", "strategist") else prev["approval_results"],
            "stage_problems": {"judge": p_judge, "strategist": p_strat, "coach": p_coach},
            "retry_idxs": retry_idxs,
            "trace": [*prev["trace"], {"who": "gate", "next": entry, "why": "; ".join(problems)[:200], "by": "code"}],
        }

    def _ask(self, role: str, name: str, how: str, data: dict, tools: list) -> dict:
        local_seen: list = []
        talk_ = [{"role": "user", "text": prompts.task(name, how, data)}]
        got = talk(self.llm, role, prompts.system(role), talk_, tools, self.reader.meter, local_seen)
        if local_seen:
            with self._seen_lock:
                self._seen.extend(local_seen)
        return got

    # ================================================================ 1. Analyst
    def _analyst(self, state: DynamicState) -> dict:
        board = self._board
        assert board is not None
        if state["retry_idxs"] and state["targets"]:
            return {"trace": [{"who": "analyst", "next": f"issue_judge×{len(state['retry_idxs'])}",
                               "why": f"재판단 {len(state['retry_idxs'])}건", "by": "code"}]}
        contexts = list(state["contexts"])
        fresh = _fresh_words(board)
        trace = []
        if fresh:
            data = {**sight.for_reader(board, [], self.blind), "new_answers": fresh}
            got = self._ask("analyst", "답 읽기", prompts.ANALYST_READ, data, [])
            said = board.view.said_ids()
            new = [c for c in _dicts(got.get("contexts")) if gates.good_context(c, said)]
            again = {c["ref"] for c in new}
            contexts = [*(c for c in contexts if c.get("ref") not in again), *new]
        judge_data = sight.for_judge(board, self.blind)
        norm_ctx = [*judge_data["contexts"], *({k: c.get(k) for k in ("text", "start", "end", "ref")} for c in contexts)]
        force_all = bool(state["stage_problems"].get("judge"))
        targets, skipped = _select_targets(board, judge_data, norm_ctx, force_all=force_all)
        nxt = f"issue_judge×{len(targets)}" if targets else "strategist"
        why = f"판단 {len(targets)}건 (생략 {len(skipped)}건)" + (f", 답 {len(fresh)}건" if fresh else "")
        trace.append({"who": "analyst", "next": nxt, "why": why, "by": "code"})
        return {"contexts": contexts, "targets": targets, "skipped_issues": skipped, "trace": trace}

    def _fanout_judges(self, state: DynamicState):
        run = [t for t in state["targets"] if not state["retry_idxs"] or t["idx"] in state["retry_idxs"]]
        if not run:
            return "merge_judges"
        return [Send("issue_judge", {"target": t, "problems": state["stage_problems"].get("judge") or []})
                for t in run]

    def _judge_tools(self, board: Board) -> list:
        """Issue Judge 에 꼭 필요한 조회 도구만 준다 (effect·goal_plan 은 Strategist 전용)."""
        allow = {"transactions"} if board.kind == "onboarding" else {"transactions", "use_detail", "issue_history"}
        return [t for t in toolbox.build(sight.JUDGE, board, self.engine, self.blind) if t.name in allow]

    # ================================================================ 2. 동적 Issue Judge × N
    def _issue_judge(self, payload: dict) -> dict:
        board = self._board
        assert board is not None
        t = payload["target"]
        v = board.view
        data: dict[str, Any] = {
            "kind": board.kind, "today": v.today, "next_feedback": board.next_feedback,
            "item_kind": t["item_kind"], "item": t["item"], "contexts": t["contexts"],
        }
        if t.get("answers"):
            data["answers"] = t["answers"]
        if board.kind == "onboarding":
            how = prompts.ISSUE_JUDGE_ONBOARD
        elif board.kind == "monthly":
            how = prompts.ISSUE_JUDGE_MONTHLY
            if board.achievement:
                data["achievement"] = board.achievement
        else:
            how = prompts.ISSUE_JUDGE_WEEKLY
        if payload.get("problems"):
            how = f"{how}\n{prompts.fix(payload['problems'])}"
        got = self._ask("issue_judge", f"{board.kind}:{t['item_kind']}", how, data, self._judge_tools(board))
        res = {"idx": t["idx"], "item_kind": t["item_kind"], "item": t["item"],
               "raw_evidence": t.get("raw_evidence"), "got": got}
        return {"judge_results": [res]}

    def _merge_judges(self, state: DynamicState) -> dict:
        board = self._board
        assert board is not None
        labels = board.view.labels
        protected_solved = _protected_solved_ids(board)
        adopt: list[dict] = []
        confirm: list[str] = []
        close: list[dict] = []
        reopen: list[dict] = []
        verdicts: list[dict] = []
        seen_adopt: set[tuple] = set()
        seen_verdict: set[tuple[str, str]] = set()
        for res in sorted(state["judge_results"], key=lambda r: r["idx"]):
            kind, item, got = res["item_kind"], res["item"], res.get("got") or {}
            if kind in ("candidate", "missed_use"):
                if got.get("adopt") is True:
                    cert = "잠정" if board.kind == "onboarding" else (
                        got.get("certainty") if got.get("certainty") in ("잠정", "확정") else "잠정")
                    if cert == "확정" and not item.get("can_confirm"):
                        cert = "잠정"
                    if kind == "candidate":
                        key = ("cand", item["candidate_id"])
                        if key not in seen_adopt:
                            seen_adopt.add(key)
                            adopt.append({"candidate_id": item["candidate_id"], "certainty": cert})
                            if board.kind != "onboarding" and cert == "확정":
                                self._take_verdicts(got, item["candidate_id"], verdicts, seen_verdict, labels)
                    elif res.get("raw_evidence"):
                        key = ("missed", item["type"], item["target"])
                        if key not in seen_adopt:
                            seen_adopt.add(key)
                            adopt.append({"type": item["type"], "target": item["target"],
                                          "evidence": list(res["raw_evidence"]), "certainty": cert})
            elif kind in ("case", "open_case"):
                iid = item["issue_id"]
                if got.get("confirm") is True and item.get("certainty") == "잠정" and item.get("can_confirm") and iid not in confirm:
                    confirm.append(iid)
                if iid not in protected_solved and isinstance(got.get("close"), dict) and str(got["close"].get("reason") or "").strip():
                    close.append({"issue_id": iid, "reason": str(got["close"]["reason"]).strip()})
                self._take_verdicts(got, iid, verdicts, seen_verdict, labels)
            elif kind == "closed_or_solved":
                iid = item["issue_id"]
                if item.get("last_status") == "해결" and iid not in protected_solved and isinstance(got.get("close"), dict) and str(got["close"].get("reason") or "").strip():
                    close.append({"issue_id": iid, "reason": str(got["close"]["reason"]).strip()})
                elif item.get("last_status") == "종료" and isinstance(got.get("reopen"), dict) and str(got["reopen"].get("reason") or "").strip():
                    reopen.append({"issue_id": iid, "reason": str(got["reopen"]["reason"]).strip()})
                    self._take_verdicts(got, iid, verdicts, seen_verdict, labels)
        # 같은 용도의 HABIT/SPIKE 중복(열림·채택·재오픈 동시 공존) 및 동일 용도 REPEAT 중복 채택 차단
        heads = {i["issue_id"]: i for i in board.view.issues}
        closing_ids = {x["issue_id"] for x in close}
        cands_by = {c["candidate_id"]: c for c in board.candidates}
        active_uses = {i["target"] for i in board.view.open_issues() if i["type"] in (C.HABIT, C.SPIKE) and i["issue_id"] not in closing_ids}
        dropped_ids: set[str] = set()
        # 1) 같은 용도에 HABIT·SPIKE 가 동시에 채택되거나 이미 열려 있으면 하나만 남긴다 (SPIKE 우선)
        adopt_ordered = sorted(
            enumerate(adopt),
            key=lambda p: (0 if (cands_by.get(p[1].get("candidate_id"), p[1]).get("type") == C.SPIKE) else 1, p[0]),
        )
        kept_adopt_idx: set[int] = set()
        for idx, x in adopt_ordered:
            src = cands_by.get(x.get("candidate_id"), x)
            if src.get("type") in (C.HABIT, C.SPIKE):
                use = str(src.get("target") or "")
                if use in active_uses:
                    if x.get("candidate_id"):
                        dropped_ids.add(x["candidate_id"])
                    continue
                active_uses.add(use)
            kept_adopt_idx.add(idx)
        adopt = [x for idx, x in enumerate(adopt) if idx in kept_adopt_idx]
        # 2) 같은 용도의 HABIT/SPIKE 가 이미 열렸거나 이번에 채택됐으면 다른 쪽 reopen 을 생략한다
        clean_reopen: list[dict] = []
        for x in reopen:
            h = heads.get(x["issue_id"])
            if h and h["type"] in (C.HABIT, C.SPIKE):
                if h["target"] in active_uses:
                    dropped_ids.add(x["issue_id"])
                    continue
                active_uses.add(h["target"])
            clean_reopen.append(x)
        reopen = clean_reopen
        # 3) 같은 용도의 HABIT/SPIKE 가 활성이면 동일 용도의 REPEAT 를 중복 채택하지 않는다
        clean_adopt: list[dict] = []
        for x in adopt:
            src = cands_by.get(x.get("candidate_id"), x)
            if src.get("type") == C.REPEAT and str(src.get("target") or "").partition(C.SEP)[0] in active_uses:
                if x.get("candidate_id"):
                    dropped_ids.add(x["candidate_id"])
                continue
            clean_adopt.append(x)
        adopt = clean_adopt
        if dropped_ids:
            verdicts = [v for v in verdicts if v.get("issue_id") not in dropped_ids]
        # 주간 선택 스폰에서 생략한 '변화 없는 확정 쟁점'은 추가 LLM 호출 없이 지난 판정을 그대로 유지한다
        if board.kind == "weekly" and state["skipped_issues"]:
            self._carry_skipped_verdicts(board, state["skipped_issues"], verdicts, seen_verdict)
        judged = {"adopt": adopt, "confirm": confirm, "close": close, "reopen": reopen, "verdicts": verdicts}
        changed = self._changed(board, verdicts)
        ran = len(state["retry_idxs"]) if state["retry_idxs"] else len(state["targets"])
        trace = ([{"who": f"issue_judge×{ran}", "next": "strategist",
                   "why": f"채택 {len(adopt)}·확정 {len(confirm)}·종료 {len(close)}·판정 {len(verdicts)}", "by": "code"}]
                 if ran else [])
        return {"judged": judged, "changed": changed, "approved_proposals": [], "rejected_proposals": [],
                "stage_problems": {**state["stage_problems"], "judge": []}, "retry_idxs": [], "trace": trace}

    @staticmethod
    def _carry_skipped_verdicts(board: Board, skipped: list[str], out: list[dict], seen: set[tuple[str, str]]) -> None:
        v = board.view
        old = {(x["issue_id"], x["reason"]): x["verdict"] for x in sight.verdicts(v)}
        pats = {p["use"]: p for p in sight.patterns(board)}
        heads = {i["issue_id"]: i for i in v.issues}
        for iid in skipped:
            head = heads.get(iid)
            if head is None:
                continue
            use, _, only_reason = head["target"].partition(C.SEP)
            p = pats.get(use)
            if not p:
                continue
            for r in p["reasons"]:
                if only_reason and r["reason"] != only_reason:
                    continue
                if not r.get("comment_ids") or (iid, r["reason"]) in seen:
                    continue
                if (prev := old.get((iid, r["reason"]))) is not None:
                    seen.add((iid, r["reason"]))
                    out.append({"issue_id": iid, "reason": r["reason"], "verdict": prev, "evidence": list(r["comment_ids"])})

    @staticmethod
    def _take_verdicts(got: dict, iid: str, out: list[dict], seen: set[tuple[str, str]], labels: dict | None = None) -> None:
        for v in _dicts(got.get("verdicts")):
            reason = str(v.get("reason") or "").strip()
            if not reason or (iid, reason) in seen:
                continue
            seen.add((iid, reason))
            ev = _clean_evidence(v.get("evidence") or [], reason, labels or {})
            out.append({"issue_id": iid, "reason": reason, "verdict": v.get("verdict"), "evidence": ev})

    @staticmethod
    def _changed(board: Board, verdicts: list[dict]) -> list[dict]:
        if board.kind != "monthly":
            return []
        old = {(v["issue_id"], v["reason"]): v["verdict"] for v in sight.verdicts(board.view)}
        heads = {i["issue_id"]: i["target"] for i in board.view.issues}
        return [{"issue_id": v["issue_id"], "target": heads.get(v["issue_id"]), "reason": v.get("reason"),
                 "was": old[k], "now": v.get("verdict")}
                for v in verdicts
                if (k := (v.get("issue_id"), v.get("reason"))) in old and old[k] != v.get("verdict") and heads.get(v["issue_id"])]

    # ================================================================ 3. Strategist (+ search/ 도구)
    def _strategist(self, state: DynamicState) -> dict:
        board = self._board
        assert board is not None
        v = board.view
        judged = state["judged"]
        base_tools = [t for t in toolbox.build(sight.JUDGE, board, self.engine, self.blind) if t.name in ("effect", "goal_plan")]
        search_tools = build_search_tools(self._panels, plan_fetcher=self.plan_fetcher, searcher=self.searcher)

        if board.kind == "onboarding":
            data = {
                "kind": "onboarding", "today": v.today, "next_feedback": board.next_feedback,
                "answers": [a for a in sight.answers(v) if a["kind"] == "goal"],
                "cashflow": (v.facts or {}).get("cashflow"),
                "adopted": judged["adopt"],
            }
            how = prompts.STRATEGIST_ONBOARD
            if (bad := state["stage_problems"].get("strategist")):
                how = f"{how}\n{prompts.fix(bad)}"
            got = self._ask("strategist", "목표안", how, data, base_tools)
            return {
                "goal_proposal": got.get("goal_proposal") if isinstance(got.get("goal_proposal"), dict) else None,
                "proposals": [], "approved_proposals": [], "plan_notes": str(got.get("plan_notes") or ""),
                "stage_problems": {**state["stage_problems"], "strategist": []},
                "trace": [{"who": "strategist", "next": "coach", "why": "온보딩 목표안", "by": "code"}],
            }

        confirmed_cases = self._confirmed_for_strategist(board, judged)
        if not confirmed_cases:
            return {"proposals": [], "approved_proposals": [], "rejected_proposals": [], "plan_notes": "",
                    "stage_problems": {**state["stage_problems"], "strategist": []},
                    "trace": [{"who": "strategist", "next": "coach", "why": "확정 쟁점 없음 (생략)", "by": "code"}]}

        data = {
            "kind": board.kind, "today": v.today, "next_feedback": board.next_feedback,
            **sight._goal(board),
            "cases": confirmed_cases,
            "resting": sight.resting(board),
            "protected": gates.protected_text(v),
            "follow_ups": board.follow_ups,
            "contexts": [*sight.contexts(v, names_only=self.blind), *state["contexts"]],
        }
        how = prompts.STRATEGIST_MONTHLY if board.kind == "monthly" else prompts.STRATEGIST_REVIEW
        if (bad := state["stage_problems"].get("strategist")):
            how = f"{how}\n{prompts.fix(bad)}"
        got = self._ask("strategist", f"{board.kind}:전략", how, data, [*base_tools, *search_tools])
        props = _dicts(got.get("proposals"))
        nxt = "approve_judge" if props else "coach"
        return {
            "proposals": props,
            "approved_proposals": [],
            "rejected_proposals": [],
            "plan_notes": str(got.get("plan_notes") or ""),
            "stage_problems": {**state["stage_problems"], "strategist": []},
            "trace": [{"who": "strategist", "next": nxt, "why": f"제안 {len(props)}건, 검색창 {len(self._panels)}건", "by": "code"}],
        }

    @staticmethod
    def _confirmed_for_strategist(board: Board, judged: dict) -> list[dict]:
        """전략가가 제안할 수 있는 확정 열린 쟁점 (기존 확정 + 이번 확정 + 같은 주 확정 채택 + 월간 재오픈)."""
        v = board.view
        closing = {x["issue_id"] for x in judged.get("close", [])}
        done = {e["issue_id"] for e in board.ledger if e["status"] in ("해결", "종료")}
        confirm = set(judged.get("confirm", []))
        reopened = {x["issue_id"] for x in judged.get("reopen", [])}
        verdicts_by: dict[str, list[dict]] = {}
        for x in judged.get("verdicts", []):
            verdicts_by.setdefault(x["issue_id"], []).append({"reason": x["reason"], "verdict": x["verdict"]})

        out = []
        for i in sight.issues(board):
            iid = i["issue_id"]
            if iid in closing or iid in done:
                continue
            if i["certainty"] != "확정" and iid not in confirm:
                continue
            targets = sorted(sight._keys(i, v)) if i["type"] in (C.DUPLICATE, C.NEW, C.PRICE) else gates.targets_of(i, v)  # type: ignore[arg-type]
            out.append({**i, "certainty": "확정", "targets": targets, "verdicts": verdicts_by.get(iid, [])})

        cands = {c["candidate_id"]: c for c in sight.candidates(board)}
        for x in judged.get("adopt", []):
            cid = x.get("candidate_id")
            if cid in cands and x.get("certainty") == "확정":
                c = cands[cid]
                head = {"issue_id": cid, "type": c["type"], "target": c["target"], "certainty": "확정"}
                targets = sorted(sight._keys(head, v)) if c["type"] in (C.DUPLICATE, C.NEW, C.PRICE) else gates.targets_of(head, v)  # type: ignore[arg-type]
                out.append({**c, "issue_id": cid, "certainty": "확정", "newly_adopted": True, "targets": targets,
                            "verdicts": verdicts_by.get(cid, [])})

        heads = {i["issue_id"]: i for i in v.issues}
        for iid in reopened:
            if iid in heads and heads[iid]["certainty"] == "확정":
                h = heads[iid]
                targets = sorted(sight._keys(h, v)) if h["type"] in (C.DUPLICATE, C.NEW, C.PRICE) else gates.targets_of(h, v)
                out.append({**h, "reopened": True, "targets": targets, "verdicts": verdicts_by.get(iid, [])})
        return out

    # ================================================================ 3.5 제안 있는 쟁점만 Judge 승인·반려
    def _fanout_approvals(self, state: DynamicState):
        board = self._board
        assert board is not None
        if board.kind == "onboarding" or not state["proposals"]:
            return "coach"
        by_issue: dict[str, list[tuple[int, dict]]] = {}
        for idx, p in enumerate(state["proposals"], 1):
            by_issue.setdefault(str(p.get("issue_id") or ""), []).append((idx, p))
        return [Send("approve_judge", {"issue_id": iid, "items": items, "judged": state["judged"], "contexts": state["contexts"]})
                for iid, items in by_issue.items()]

    def _approve_judge(self, payload: dict) -> dict:
        board = self._board
        assert board is not None
        iid = payload["issue_id"]
        structured = [{"n": n, **self._structured(board, p)} for n, p in payload["items"]]
        verdicts = [x for x in payload["judged"].get("verdicts", []) if x.get("issue_id") == iid]
        data = {
            "kind": board.kind, "today": board.view.today, "issue_id": iid,
            "verdicts": verdicts, "proposed": structured, "contexts": payload["contexts"],
        }
        got = self._ask("issue_judge", f"제안승인:{iid}", prompts.ISSUE_JUDGE_APPROVE, data, [])
        ok = {n for n in got.get("approve", []) if isinstance(n, int)} if isinstance(got.get("approve"), list) else set()
        no = {x["n"]: str(x.get("reason") or "이유 없음") for x in _dicts(got.get("reject")) if isinstance(x.get("n"), int)}
        approved = [p for n, p in payload["items"] if n in ok and n not in no]
        rejected = [{**p, "reject_reason": no.get(n, "미승인")} for n, p in payload["items"] if n in no or n not in ok]
        return {"approval_results": [{"issue_id": iid, "approved": approved, "rejected": rejected}]}

    def _merge_approvals(self, state: DynamicState) -> dict:
        approved_keys = {_prop_key(p) for r in state["approval_results"] for p in r["approved"]}
        rejected_map = {_prop_key(p): p.get("reject_reason", "반려") for r in state["approval_results"] for p in r["rejected"]}
        approved = [p for p in state["proposals"] if _prop_key(p) in approved_keys]
        rejected = [{**p, "reject_reason": rejected_map.get(_prop_key(p), "미승인")}
                    for p in state["proposals"] if _prop_key(p) not in approved_keys]
        trace = [{"who": f"approve×{len(state['approval_results'])}", "next": "coach",
                  "why": f"승인 {len(approved)}·반려 {len(rejected)}", "by": "code"}]
        return {"approved_proposals": approved, "rejected_proposals": rejected, "trace": trace}

    def _structured(self, board: Board, p: dict) -> dict:
        """판단에게 가는 제안: 정해진 칸만 (설득 문장 text 는 차단)."""
        s = p.get("strength") if isinstance(p.get("strength"), dict) else {}
        out = {
            "issue_id": p.get("issue_id"), "target": p.get("target"), "action": p.get("action"),
            "strength": {k: s[k][:gates.TO_MAX] if isinstance(s[k], str) else s[k]
                         for k in ("per_week", "amount", "deadline", "to") if k in s},
            "effect": self.engine.effect(board.view, {**p, "strength": s}),
        }
        return out if self.blind else {**out, "text": p.get("text")}

    # ================================================================ 4. Coach (유일한 유저 창구)
    def _coach(self, state: DynamicState) -> dict:
        board = self._board
        assert board is not None
        judged = state["judged"]
        data = sight.for_coach(board, judged, self.blind)
        data["contexts"] = [*data["contexts"], *state["contexts"]]
        data["approved"] = state["approved_proposals"]
        if state["rejected_proposals"]:
            data["rejected"] = [{"target": p.get("target"), "action": p.get("action"), "reason": p.get("reject_reason")}
                                for p in state["rejected_proposals"]]
        if state["changed"]:
            data["changed"] = state["changed"]
        if state["goal_proposal"]:
            gp = state["goal_proposal"]
            data["goal_proposal"] = gp
            if isinstance(gp.get("amount"), int) and gp.get("deadline") and (
                plan := self.engine.goal_plan(board.view, gp["amount"], str(gp["deadline"])[:10])
            ):
                data["goal_plan"] = plan
                with self._seen_lock:
                    self._seen.append(plan)
        if state["plan_notes"]:
            data["plan_notes"] = state["plan_notes"]
        # docs/06: 검색 창 결과 본문은 넘기지 않고 열린 panel_id 목록만 알린다
        if self._panels:
            data["search_panel_ids"] = [p["panel_id"] for p in self._panels]
        how = prompts.COACH_DYNAMIC_ONBOARD if board.kind == "onboarding" else prompts.COACH_DYNAMIC
        if (bad := state["stage_problems"].get("coach")):
            how = f"{how}\n{prompts.fix(bad)}"
        kit = toolbox.build(sight.COACH, board, self.engine, self.blind)
        got = self._ask("coach", f"{board.kind}:코치", how, data, kit)

        objection = None
        objections = state["objections"]
        if board.kind != "onboarding" and objections < MAX_OBJECTIONS and isinstance(got.get("objection"), dict):
            objection = self._build_objection(board, judged, got["objection"])
            if objection is not None:
                objections += 1

        coached = {"questions": _dicts(got.get("questions")),
                   "addressed": [str(x) for x in got.get("addressed") or [] if isinstance(x, str)],
                   "message": str(got.get("message") or "")}
        nxt = "rejudge_one" if objection else "user"
        return {
            "coached": coached,
            "objection": objection,
            "objections": objections,
            "stage_problems": {**state["stage_problems"], "coach": []},
            "trace": [{"who": "coach", "next": nxt, "why": f"이의 {objection['issue_id']}" if objection else "마무리", "by": "agent" if objection else "code"}],
        }

    def _build_objection(self, board: Board, judged: dict, x: dict) -> dict | None:
        iid = str(x.get("issue_id") or "")
        if not iid:
            return None
        ids = {str(e) for e in x.get("evidence") or []} & board.view.said_ids() if isinstance(x.get("evidence"), list) else set()
        used = {str(e) for v in judged.get("verdicts", []) if v.get("issue_id") == iid for e in v.get("evidence") or []}
        if not ids - used:
            return None
        mine = {c["comment_id"]: (board.view.labels.get(c["comment_id"]) or {}).get("reason") for c in board.view.comments}
        out: dict[str, Any] = {"issue_id": iid, "new_evidence": [{"id": i, "reason": mine.get(i)} for i in sorted(ids - used)]}
        if not self.blind:
            out["text"] = x.get("reason")
        return out

    def _after_coach(self, state: DynamicState) -> str:
        return "rejudge_one" if state.get("objection") else END

    def _rejudge_one(self, state: DynamicState) -> dict:
        """이의가 제기된 쟁점 **하나**만 Issue Judge 로 재심한다."""
        board = self._board
        assert board is not None
        obj = state["objection"]
        assert obj is not None
        iid = obj["issue_id"]
        target = next((t for t in state["targets"] if t["item"].get("issue_id") == iid), None)
        if target is None:
            judge_data = sight.for_judge(board, self.blind)
            case = next((c for c in judge_data["cases"] if c["issue_id"] == iid), None)
            if case is None:
                return {"objection": None}
            target = {"idx": 0, "item_kind": "open_case" if board.kind == "monthly" else "case", "item": case,
                      "contexts": [*judge_data["contexts"], *state["contexts"]]}
        data = {
            "kind": board.kind, "today": board.view.today, "next_feedback": board.next_feedback,
            "item_kind": target["item_kind"], "item": target["item"], "contexts": target["contexts"],
            "objection": obj,
        }
        how = prompts.ISSUE_JUDGE_MONTHLY if board.kind == "monthly" else prompts.ISSUE_JUDGE_WEEKLY
        got = self._ask("issue_judge", f"재심:{iid}", how, data, self._judge_tools(board))

        judged = {k: list(v) for k, v in state["judged"].items()}
        judged["verdicts"] = [v for v in judged["verdicts"] if v.get("issue_id") != iid]
        seen_v: set[tuple[str, str]] = {(v["issue_id"], v["reason"]) for v in judged["verdicts"]}
        self._take_verdicts(got, iid, judged["verdicts"], seen_v, board.view.labels)
        judged["close"] = [c for c in judged["close"] if c.get("issue_id") != iid]
        if iid not in _protected_solved_ids(board) and isinstance(got.get("close"), dict) and str(got["close"].get("reason") or "").strip():
            judged["close"].append({"issue_id": iid, "reason": str(got["close"]["reason"]).strip()})
        approved = [p for p in state["approved_proposals"] if p.get("issue_id") != iid] if any(
            c.get("issue_id") == iid for c in judged["close"]) else state["approved_proposals"]
        return {
            "judged": judged,
            "approved_proposals": approved,
            "changed": self._changed(board, judged["verdicts"]),
            "objection": None,
            "trace": [{"who": "issue_judge", "next": "coach", "why": f"재심 완료: {iid}", "by": "code"}],
        }

    # ================================================================ 마무리
    def _to_draft(self, state: dict, board: Board) -> Draft:
        judged = state["judged"]
        coached = state["coached"]
        questions = list(coached.get("questions") or [])
        asked = " ".join(f"{q.get('target')} {q.get('text')}" for q in _dicts(questions))
        for c in state["changed"]:
            if str(c["target"]) not in asked and len(questions) < gates.MAX_QUESTIONS:
                questions.append({"target": c["target"], "text": f"{c['target']}에 '{c['reason']}'이라고 하셨던 것, 요즘도 같은 이유인가요?",
                                  "options": ["네, 같아요", "다른 이유예요"], "multi": False})
        data = {
            **judged,
            "proposals": [] if board.kind == "onboarding" else list(state["approved_proposals"]),
            "questions": [] if board.kind == "onboarding" else questions,
            "addressed": [] if board.kind == "onboarding" else list(coached.get("addressed") or []),
            "goal_proposal": state["goal_proposal"] if board.kind == "onboarding" else None,
            "message": coached.get("message") or "",
            "contexts": list(state["contexts"]),
            "relabels": [],
        }
        d = to_draft(data, seen=list(self._seen))
        d.search_panels = list(self._panels)                    # UI 이벤트 직행 전용 (docs/06)
        dropped = [f"{p.get('target')} {p.get('action')}" for p in state["rejected_proposals"]]
        batons = [{"turn": n + 1, **b} for n, b in enumerate(state["trace"])]
        d.meta = {
            "llm": self.llm.model, "batons": batons, "turns": len(batons), "forced": False,
            "dropped": dropped, "objections": state["objections"], "rereads": 0, "blind": self.blind,
            "handoffs": len(batons), "chosen": sum(b.get("by") == "agent" for b in batons),
            "rejected": len(state["rejected_proposals"]), "fixed": False,
            "spawned_judges": len(state["targets"]), "skipped_issues": list(state["skipped_issues"]),
            "wall_seconds": round(max(0.0, time.monotonic() - self._t0), 1) if self._t0 else 0.0,
            **self.reader.meter.meta(),
        }
        return d
