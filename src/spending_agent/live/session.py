"""라이브 데모 세션: 사람이 유저가 되어 2명 구조 에이전트와 실제로 대화한다 (평가 하네스의 한 단계씩 버전).

하네스(baseline/harness.run)와 같은 세계·도구·검증을 쓰되, 시뮬레이터 대신 화면의 사람이 답한다.
- 질문(ask_user): 에이전트 스레드가 멈추고 화면에 질문이 뜬다. 사람이 답하면 이어서 돈다 (기다리다 시간이 지나면 '잘 모르겠어요').
- 제안 반응·목표 만들기: 피드백이 끝나면 화면에서 고른다. 수락한 제안이 데모 세계의 반응 규칙에 있으면 이후 거래가 그만큼 바뀐다.
- 기록: 사람이 쓴 문장을 유저 이해(understand)로 넘긴다.
- 시간: '다음 피드백까지' 를 누르면 그날까지 거래가 들어오고 다음 주간·월말 피드백이 돈다.
가상 페르소나의 거래·고정 답변을 쓴다 (실제 개인 데이터 아님).
"""
from __future__ import annotations

import datetime as dt
import threading
import traceback

from ..baseline.harness import (
    DAY,
    MAX_QUESTIONS,
    MAX_QUESTIONS_ONBOARDING,
    FeedbackCtx,
    UnderstandCtx,
    _normalize,
    served_world,
    user_numbers,
    verify_feedback,
)
from ..baseline.simulator import Simulator
from ..baseline.tools import ToolBox, View
from ..demo import responses
from ..demo.generator import FEEDBACK_HOUR, build_world, load_persona

UNKNOWN = "잘 모르겠어요."
ASK_TIMEOUT = 900          # 질문을 기다리는 최대 시간 (초)
KIND = {"onboarding": "가입", "weekly": "주간 점검", "monthly": "월말 돌아보기"}


def _clean_fixed(new: dict, base: dict) -> dict:
    """가입 화면 입력 → 고정 답변. 아는 칸만, 형식을 맞춰 받는다 (모아 둔 돈은 0 이상 정수, 지킬 지출은 글 목록)."""
    out = dict(base)
    for k in ("income", "housing", "concern"):
        if isinstance(new.get(k), str) and new[k].strip():
            out[k] = new[k].strip()[:120]
    try:
        if new.get("saved") is not None:
            out["saved"] = max(0, int(str(new["saved"]).replace(",", "")))
    except ValueError:
        pass
    if isinstance(new.get("protected"), list):
        out["protected"] = [str(x).strip()[:40] for x in new["protected"] if str(x).strip()][:5]
    return out


class LiveSession:
    def __init__(self, pid: str, agent, self_scale: float = responses.SELF_SCALES["중간"]):
        self.pid, self.agent, self.scale = pid, agent, self_scale
        self.p = load_persona(pid)
        self.sim = Simulator(self.p, build_world(self.p).truth["user_sim"])   # 제안 → 세계 반응 규칙 id 찾기에만 쓴다
        self.w = served_world(self.p, self_scale, [], goal=None)
        self.kinds = {pt["date"]: pt["kind"] for pt in self.w.feedback}
        self.dates = sorted(self.kinds)
        self.visible = list(self.w.batches["onboarding"])
        self.day = self.w.d0                       # 다음 피드백 날짜 (아직 안 돈 것)
        self.step = 0
        self.accepted: list[dict] = []
        self.goal = None
        self.fixed = dict(self.p.get("onboarding", {}).get("fixed_answers", {}))   # 가입 화면에서 고칠 수 있다
        self.told: list[str] = []
        self.history: list[dict] = []              # 화면에 쌓이는 것 (피드백·질문·기록)
        self.state = "idle"                        # idle | running | asking | review | done | error
        self.pending: dict | None = None           # 지금 화면에 뜬 질문
        self.review: dict | None = None            # 반응을 기다리는 피드백
        self.error: str | None = None
        self._answer = threading.Event()
        self._answer_text = ""
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ 화면이 읽는 상태
    def snapshot(self) -> dict:
        with self._lock:
            nxt = self.dates[self.step] if self.step < len(self.dates) else None
            return {"state": self.state, "persona": self.pid, "profile": self.p.get("profile", {}),
                    "fixed_answers": self.fixed,
                    "accounts": [{"kind": k, "label": v.get("label"), "type": v.get("kind")}
                                 for k, v in (self.p.get("accounts") or {}).items() if isinstance(v, dict)],
                    "visible_count": len(self.visible),
                    "today": self.day.isoformat(),
                    "found": self._found(),
                    "recent": [{k: r[k] for k in ("거래ID", "날짜", "시간", "타입", "대분류", "내용", "금액", "결제수단")}
                               for r in self.visible if r["타입"] == "지출"][-12:][::-1],
                    "month_spend": self._month_spend(),
                    "months": sorted({r["날짜"][:7] for r in self.visible}),
                    "next": {"date": nxt, "kind": KIND.get(self.kinds.get(nxt, ""), "")} if nxt else None,
                    "step": self.step, "total": len(self.dates), "goal": self.goal,
                    "pending": self.pending, "review": self.review, "history": self.history, "error": self.error,
                    "agent": getattr(self.agent, "name", ""), "model": getattr(self.agent, "model", "")}

    def _found(self) -> dict:
        """가입 화면 '찾았어요' 요약: 불러온 거래 수, 반복결제·카드대금 정리 건수 (규칙 코드, 처음 한 번만 계산)."""
        if not hasattr(self, "_found_cache"):
            from ..baseline.tools import card_bills, recurring_payments
            v = View(self.w.persona, self.w, list(self.w.batches["onboarding"]), self.w.d0 - DAY, self.w.d0)
            rec = recurring_payments(v).get("value") or {}
            bills = card_bills(v).get("value") or {}
            rows = self.w.batches["onboarding"]
            self._found_cache = {"transactions": len(rows), "recurring": len(rec.get("recurring", [])),
                                 "card_bills": len(bills.get("bills", [])),
                                 "from": min(r["날짜"] for r in rows), "to": max(r["날짜"] for r in rows)}
        return self._found_cache

    def _month_spend(self) -> dict:
        """이번 달(지금 날짜 기준) 들어온 지출 합계와 건수 (환불은 뺌, 카드대금·충전은 이체라 빠진다)."""
        m = self.day.isoformat()[:7]
        rows = [r for r in self.visible if r["타입"] == "지출" and r["날짜"][:7] == m]
        return {"month": m, "total": -sum(int(r["금액"]) for r in rows), "count": len(rows)}

    # ------------------------------------------------------------------ 사람의 행동
    def next_feedback(self, fixed: dict | None = None) -> bool:
        """fixed: 가입 화면의 기본 정보 (첫 피드백 전에만 받는다)."""
        with self._lock:
            if self.state not in ("idle",) or self.step >= len(self.dates):
                return False
            if fixed and self.step == 0:
                self.fixed = _clean_fixed(fixed, self.fixed)
            self.state = "running"
        threading.Thread(target=self._run_feedback, daemon=True).start()
        return True

    def answer(self, text: str) -> bool:
        with self._lock:
            if self.state != "asking":
                return False
            self._answer_text = (text or "").strip() or UNKNOWN
            self.state = "running"
        self._answer.set()
        return True

    def react(self, decisions: list[dict], goal: dict | None) -> bool:
        """decisions: [{index, decision(수락|보류|거절)}], goal: 가입 때 만든 목표 (목표안을 고친 값)."""
        with self._lock:
            if self.state != "review":
                return False
            rv = self.review
            self.state = "running"
        threading.Thread(target=self._after_review, args=(rv, decisions, goal), daemon=True).start()
        return True

    def record(self, text: str) -> bool:
        text = (text or "").strip()
        with self._lock:
            if self.state != "idle" or not text:
                return False
            self.state = "running"
        threading.Thread(target=self._run_record, args=(text,), daemon=True).start()
        return True

    # ------------------------------------------------------------------ 에이전트 쪽 (스레드)
    def _ask(self, target: str, question: str) -> dict:
        with self._lock:
            self.pending = {"target": target, "question": question}
            self.history.append({"type": "question", "question": question, "target": target})
            self.state = "asking"
            self._answer.clear()
        got = self._answer.wait(ASK_TIMEOUT)
        with self._lock:
            ans = self._answer_text if got else UNKNOWN
            self.history.append({"type": "answer", "text": ans})
            self.pending = None
            self.state = "running"
        return {"answer": ans, "fact": None, "score": 0}

    def _deliver_until(self, day: dt.date) -> None:
        """다음 피드백 날까지 하루씩 거래를 들인다 (그날 피드백 시각 전까지 들어온 것)."""
        d = self.day
        while d <= day:
            if d.isoformat() in self.w.batches:
                self.visible += self.w.batches[d.isoformat()]
            d += DAY

    def _run_feedback(self) -> None:
        try:
            today = self.dates[self.step]
            kind = self.kinds[today]
            day = dt.date.fromisoformat(today)
            if kind != "onboarding":
                self._deliver_until(day)
            through = day - DAY if kind == "onboarding" else day
            box = ToolBox(View(self.w.persona, self.w, list(self.visible), through, day), ask=self._ask,
                          max_questions=MAX_QUESTIONS_ONBOARDING if kind == "onboarding" else MAX_QUESTIONS)
            fixed = dict(self.fixed) if kind == "onboarding" else None
            if fixed:
                self.told.append(str(fixed))
            nxt = self.dates[self.step + 1] if self.step + 1 < len(self.dates) else None

            def check(out: dict):
                return verify_feedback(out, box.results() + [user_numbers(self.told + [today, nxt or ""]
                                                                          + [str(q) for q in box.questions])])

            ctx = FeedbackCtx(today, kind, nxt, box, check, fixed)
            with self._lock:
                self.history.append({"type": "start", "date": today, "kind": KIND[kind]})
            raw = self.agent.feedback(ctx) or {}
            meta = raw.pop("_meta", {}) if isinstance(raw, dict) else {}
            out, notes = _normalize(raw)
            self.told += [q["answer"] for q in box.questions]
            v = check(out)
            code = [{"name": t["name"], "calc": list(((t.get("output") or {}).get("calc") or {}).values())[:4]}
                    for t in box.log if t["name"] in ("cashflow_report", "compare_plans", "check_goal",
                                                      "check_gap_coverage", "주간 지출 목표", "남은 돈 저축",
                                                      "settlement_hint")]
            counts: dict[str, int] = {}
            for t in box.log:
                counts[t["name"]] = counts.get(t["name"], 0) + 1
            fb = {"type": "feedback", "date": today, "kind": KIND[kind], "message": out.get("message", ""),
                  "goal": out.get("goal"), "report": out.get("report"), "goal_proposal": out.get("goal_proposal"),
                  "issues": out.get("issues", []), "suggestions": out.get("suggestions", []),
                  "behind": {"llm_calls": meta.get("llm_calls"), "input_tokens": meta.get("input_tokens"),
                             "tools": counts, "code": code, "numbers_ok": v.get("ok"), "notes": notes}}
            with self._lock:
                self.history.append(fb)
                self.review = {"date": today, "kind": kind, "suggestions": fb["suggestions"],
                               "goal_proposal": fb["goal_proposal"], "qa": list(box.questions)}
                self.state = "review"
        except Exception as e:  # noqa: BLE001  화면에 보여 주고 멈춘다 (스레드 밖으로 내보내면 조용히 죽는다)
            with self._lock:
                self.error = f"{e.__class__.__name__}: {e}"
                self.history.append({"type": "error", "text": self.error, "trace": traceback.format_exc()[-1500:]})
                self.state = "error"

    def _after_review(self, rv: dict, decisions: list[dict], goal: dict | None) -> None:
        try:
            day = dt.date.fromisoformat(rv["date"])
            pick = {d.get("index"): d.get("decision") for d in decisions if d.get("decision") in ("수락", "보류", "거절")}
            reactions = []
            for i, s in enumerate(rv["suggestions"]):
                decision = pick.get(i, "보류")
                rule = self.sim.react(s, day)          # 세계에서 이 제안이 무엇을 바꾸는지 (반응 규칙 id)
                reactions.append({"suggestion": s, "decision": decision, "response": rule.get("response"),
                                  **{k: rule[k] for k in responses.STRENGTHS if k in rule}})
            new = [{"response": r["response"], "day": rv["date"], **{k: r[k] for k in responses.STRENGTHS if k in r}}
                   for r in reactions if r["decision"] == "수락" and r.get("response")]
            made = None
            if rv["kind"] == "onboarding":
                g = goal or rv.get("goal_proposal") or {}
                if g.get("amount") and g.get("deadline"):
                    made = {"name": g.get("name") or "목표", "amount": int(g["amount"]), "deadline": str(g["deadline"]),
                            "current_saved": int(g.get("current_saved") or self.fixed.get("saved", 0))}
                    self.goal = made
            if new or made:
                self.accepted += new
                self.w = served_world(self.p, self.scale, self.accepted, goal=self.goal)
            event = {"kind": "replies", "feedback_date": rv["date"],
                     "qa": [{"target": q["target"], "question": q["question"], "answer": q["answer"]} for q in rv["qa"]],
                     "reactions": [{"target": r["suggestion"].get("target"), "action": r["suggestion"].get("action"),
                                    "decision": r["decision"]} for r in reactions]}
            if rv["kind"] == "onboarding":
                event["fixed_answers"] = dict(self.fixed)
            if made:
                event |= {"goal": made, "goal_edits": [], "goal_source": "agent" if goal is None else "user"}
            if event["qa"] or event["reactions"] or made:
                at = f"{rv['date']}T{FEEDBACK_HOUR:02d}:00:00"
                self.agent.understand(UnderstandCtx(at[:10], event))
            with self._lock:
                self.history.append({"type": "reactions", "date": rv["date"],
                                     "items": [{"target": r["suggestion"].get("target"), "decision": r["decision"],
                                                "applied": bool(r["decision"] == "수락" and r.get("response"))}
                                               for r in reactions], "goal": made})
                self.review = None
                self.day = day if rv["kind"] == "onboarding" else day + DAY    # 가입일 거래는 가입 뒤에 들어온다
                self.step += 1
                self.state = "idle" if self.step < len(self.dates) else "done"
        except Exception as e:  # noqa: BLE001  화면에 보여 주고 멈춘다
            with self._lock:
                self.error = f"{e.__class__.__name__}: {e}"
                self.history.append({"type": "error", "text": self.error, "trace": traceback.format_exc()[-1500:]})
                self.state = "error"

    def _run_record(self, text: str) -> None:
        try:
            now = dt.datetime.combine(self.day, dt.time(12)).isoformat()
            rid = f"L{len(self.history)}"
            self.told.append(text)
            out = self.agent.understand(UnderstandCtx(now[:10], {"kind": "record", "record": {
                "record_id": rid, "written_at": now, "text": text, "transaction_id": None}, "transaction": None})) or {}
            learned = [f'{u.get("field")}: {u.get("value")}' for u in (out.get("profile_updates") or []) if isinstance(u, dict)]
            with self._lock:
                self.history.append({"type": "record", "text": text, "learned": learned[:3]})
                self.state = "idle"
        except Exception as e:  # noqa: BLE001  화면에 보여 주고 멈춘다
            with self._lock:
                self.error = f"{e.__class__.__name__}: {e}"
                self.history.append({"type": "error", "text": self.error})
                self.state = "error"
