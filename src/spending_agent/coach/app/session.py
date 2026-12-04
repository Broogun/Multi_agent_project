"""화면의 한 세션: 사람이 N1 같은 가상 페르소나의 유저가 되어 CoachService 를 한 단계씩 진행한다.

- 시간은 서비스의 규칙(시점 보기)대로 앞으로만 간다. 화면이 누르는 순서: 연결 → 질문 → 보고서 → 목표 → (하루 넘기기 · 코멘트) → 주간·월간 → 제안 반응.
- 거래와 계좌는 가상 데이터다 (실제 개인 데이터 아님). 코멘트는 사람이 쓴 것만 쓰고 준비된 문장은 쓰지 않는다.
- 이 층은 숫자를 만들지 않는다. 서비스가 낸 리포트·계산 결과를 그대로 내보낸다.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from ...search.link_sites import links_for
from .. import control, lifecycle, ops, schedule
from ..brains import Brain
from ..engine.effects import saved_now
from ..engine.rules import RuleEngine
from ..service import GOAL, MAX_REASON, CoachService, FlowError
from ..store import Store
from ..types import COMMENT_MAX

DAY = dt.timedelta(days=1)
TX_KEYS = ("거래ID", "날짜", "시간", "타입", "대분류", "소분류", "내용", "금액", "결제수단")
CONSENTS = (("거래", True, "거래 내역 (입출금·카드)"), ("가맹점", False, "가맹점 이름"),
            ("적요", False, "입금·출금 적요"), ("주문내역", False, "주문 내역"))
REPORT_KEYS = ("kind", "feedback_at", "facts", "issues", "unknown", "goal_proposal", "forecast", "achievement",
               "trajectory", "follow_ups", "addressed", "tone", "verdicts", "proposals", "questions", "message")
RECENT_DAYS = 7                                           # 이번 달 전부를 유지하고, 달 초에도 적어도 최근 한 주를 보여 준다
HIDDEN_ACTIONS = ("목표 조정",)                             # 화면에서 목표를 바꿀 수 없으므로 이 제안은 보이지 않는다


def _shown(r: dict) -> list[dict]:
    return [p for p in r.get("proposals") or [] if p.get("action") not in HIDDEN_ACTIONS]


def _tx(r: dict) -> dict:
    return {k: r.get(k) for k in TX_KEYS}


# 화면에 보이는 판단 방식. real=False 면 실제 LLM 이 쓴 글이 아니다. 섞어 보이면 시연의 신뢰가 깨진다.
UNSPECIFIED_MODE = {"id": "unspecified", "label": "판단 방식 미지정", "real": False,
                    "note": "어떤 판단기로 만든 문장인지 알려지지 않았어요. 실제 LLM의 답이라고 보면 안 돼요."}


class VirtualUser(Protocol):
    """시연에서 화면 밖의 가상 페르소나가 하는 일 (없어도 된다). 만드는 쪽은 sim/live.py 다.

    - world: 지금의 세계 (수락한 제안이 반영되면 바뀐다)
    - comments_on(day): 그날 쓰는 코멘트 [(쓴 시각, 거래ID, 글)]
    - react(proposal, decision, day, view): 사람이 고른 반응을 받아, 가상 페르소나가 생활을 바꾸면 세계를 다시 만든다
    - state() / load(state): 이어 가기용 값"""

    world: object

    def comments_on(self, day: dt.date) -> list[tuple[str, str, str]]: ...
    def react(self, proposal: dict, decision: str, day: dt.date, view: object) -> None: ...
    def state(self) -> dict: ...
    def load(self, state: dict) -> None: ...


class AppSession:
    """world 는 화면이 보여 줄 거래를 주는 쪽이다 (코멘트·정답은 쓰지 않는다):
    persona{user_id}, d0, end, accounts, history, days. 가상 데이터를 어디서 만드는지는 이 층이 모른다 (sim/live.py).

    virtual 을 주면 시연용 가상 유저가 그날의 코멘트를 쓰고, 수락한 제안대로 다음 날부터 거래가 바뀐다 (sim.run 과 같은 순서).
    주지 않으면 사람이 쓴 코멘트만 들어가고 거래는 처음 만든 그대로다."""

    def __init__(self, world, brain: Brain, mode: dict | None = None, db_path: str | Path | None = None,
                 virtual: VirtualUser | None = None):
        self.virtual = virtual
        self.world = virtual.world if virtual else world
        self.mode = {**UNSPECIFIED_MODE, **(mode or {})}
        self.pid = str(world.persona.get("id") or world.persona["user_id"])
        self.d0 = world.d0
        self.service = CoachService(Store(db_path or ":memory:"), world.persona["user_id"], RuleEngine(), brain,
                                    ask_goal=False, ask_worry=False, group_food=True, goal_hint=not self.mode.get("real"))
        self.clock = dt.datetime.combine(self.d0, dt.time(0, 1))
        self.day: dt.date | None = None                  # 지금 화면의 날짜 (목표를 만들기 전에는 None)
        self.pending: dt.date | None = None              # 만들지 못한 피드백의 날짜. 이것부터 다시 만들기 전에는 날짜를 넘기지 않는다
        self.report0: dict | None = None                 # 온보딩 보고서
        self.reports: list[dict] = []                    # 주간·월간
        self.sent: dict[str, dict] = {}                  # 거래ID → 거래 (지금까지 들어온 것)
        self.comments: dict[str, str] = {}
        self.reactions: dict[str, str] = {}
        self.error = ""
        self.lock = threading.RLock()
        self._restore()

    def _tick(self, minutes: int = 1) -> str:
        self.clock += dt.timedelta(minutes=minutes)
        return self.clock.isoformat()

    @property
    def phase(self) -> str:
        return self.service.store.phase

    def _run(self, fn: Callable[[], object]) -> bool:
        """서비스가 받지 않는 입력은 오류 문구로 돌려준다 (화면이 그대로 보여 준다). 받은 것은 바로 저장해 둔다."""
        with self.lock:
            self.error = ""
            try:
                fn()
                self._save()
                return True
            except (FlowError, ValueError) as e:
                self.error = str(e)
                self._save()                                 # 일부만 처리됐을 수 있다 (피드백 실패로 밀린 날 등)
                return False

    # ------------------------------------------------------------------ 저장과 이어 가기
    def _save(self) -> None:
        """화면이 따로 들고 있는 값(시계·날짜·밀린 피드백)을 남긴다. 거래·답·리포트는 서비스가 이미 저장했다."""
        proposed = getattr(self.service.brain, "proposed", None)          # 확인용 판단기가 메모리에 들고 있는 '이미 제안한 규칙' (실제 판단기에는 없다)
        self.service.store.save_app_state({"persona": self.pid, "clock": self.clock.isoformat(),
                                           "day": self.day.isoformat() if self.day else None,
                                           "pending": self.pending.isoformat() if self.pending else None,
                                           **({"proposed": sorted(proposed)} if isinstance(proposed, set) else {}),
                                           **({"virtual": self.virtual.state()} if self.virtual else {})})

    def _restore(self) -> None:
        """저장된 파일이 있으면 이어 간다. 리포트·코멘트·반응·들어온 거래는 저장소에서 다시 만든다."""
        st = self.service.store
        saved = st.app_state()
        if saved is None:
            return
        if saved["persona"] != self.pid:
            raise ValueError(f"저장된 데이터는 다른 인물({saved['persona']})의 것이다. 같은 인물로 켜거나 저장 파일을 지워 주세요")
        late = st.latest_at()
        self.clock = max(dt.datetime.fromisoformat(saved["clock"]), dt.datetime.fromisoformat(late) + dt.timedelta(minutes=1)) if late             else dt.datetime.fromisoformat(saved["clock"])
        self.day = dt.date.fromisoformat(saved["day"]) if saved["day"] else None
        self.pending = dt.date.fromisoformat(saved["pending"]) if saved["pending"] else None
        if isinstance(getattr(self.service.brain, "proposed", None), set):
            self.service.brain.proposed |= set(saved.get("proposed") or [])
        if self.virtual:                                  # 수락한 제안이 반영된 세계부터 되살린다 (들어온 거래를 그 세계에서 다시 찾는다)
            self.virtual.load(saved.get("virtual") or {})
            self.world = self.virtual.world
        reports = st.reports()
        self.report0 = next((r for r in reports if r["kind"] == "onboarding"), None)
        self.reports = [r for r in reports if r["kind"] in ("weekly", "monthly")]
        view = st.view("2999-01-01T00:00:00")
        self.comments = {c["tx_id"]: c["text"] for c in view.comments}            # 뒤에 쓴 것이 이긴다
        self.reactions = {r["proposal_id"]: r["decision"] for r in view.reactions}
        if st.phase != "new":
            self.sent = {r["거래ID"]: r for r in self.world.history}
            if self.day:
                d = self.d0
                while d <= self.day:
                    self.sent.update({r["거래ID"]: r for r in self.world.days.get(d.isoformat(), [])})
                    d += DAY

    def erase(self) -> None:
        """연결을 끊고 이 사람의 데이터를 모두 지운다 (탈퇴)."""
        with self.lock:
            self.service.store.erase()
            self.service.store.close()

    # ------------------------------------------------------------------ 온보딩
    def connect(self, consents: list[str], ai_consent: bool = False, ai_merchant: bool = False) -> bool:
        def go() -> None:
            if not isinstance(ai_consent, bool) or not isinstance(ai_merchant, bool):
                raise FlowError("AI 동의는 명시적으로 선택해 주세요")
            if ai_consent and ai_merchant and "가맹점" not in consents:
                raise FlowError("가맹점 수집 범위 안에서 AI 전송을 선택해 주세요")
            self.service.connect(consents, self.world.accounts, self.world.history, self._tick())
            self.service.set_ai_consent(ai_consent, ["거래", "가맹점"] if ai_merchant else ["거래"], self.clock.isoformat())
            for r in self.world.history:
                self.sent[r["거래ID"]] = r
        return self._run(go)

    def set_ai_consent(self, enabled: bool, scopes: list[str]) -> dict:
        """분석 중에도 철회할 수 있도록 긴 세션 잠금을 잡지 않는다. DB의 짧은 잠금으로 직렬화한다."""
        return self.service.set_ai_consent(enabled, scopes, dt.datetime.now().isoformat(timespec="seconds"))

    def perform(self, action: str, request_id: str) -> bool:
        """응답을 잃어 같은 버튼을 다시 눌러도 날짜/보고서를 두 번 진행하지 않는다.

        처리 도중 종료된 요청의 적용 여부를 추측해 재실행하지 않는다. 저장된 현재 화면을 확인한다.
        검색 이벤트·전체 HTTP 응답은 영속 저장하지 않는다.
        """
        if action not in ("advance", "onboarding") or not isinstance(request_id, str) or not re.fullmatch(r"[a-f0-9]{32}", request_id):
            raise ValueError("요청 식별자 형식이 맞지 않아요")
        st = self.service.store
        with self.lock:
            with st.transaction():
                rows = st._all("SELECT action, body FROM request_receipts WHERE user_id = ? AND request_id = ?", request_id)
                if rows:
                    if rows[0]["action"] != action:
                        raise ValueError("같은 요청 식별자를 다른 동작에 사용할 수 없어요")
                    body = json.loads(rows[0]["body"])
                    if body["state"] != "completed":
                        body["state"] = "unknown"
                        st._s.db.execute("UPDATE request_receipts SET body = ? WHERE user_id = ? AND request_id = ?",
                                         (json.dumps(body), st.user_id, request_id))
                    self.error = "이전 요청의 적용 여부를 현재 화면에서 확인해 주세요." if body["state"] != "completed" else body.get("error", "")
                    return bool(body.get("ok", False))
                st._insert("request_receipts", request_id=request_id, action=action,
                           body=json.dumps({"state": "started", "ok": None}))
            with ops.request_scope(request_id):
                ok = getattr(self, action)()
            with st.transaction():
                self._save()
                # 오류 원문/모델 응답은 저장하지 않는다. 화면 안내도 정해진 문구만 남긴다.
                body = {"state": "completed", "ok": ok,
                        "error": "이 요청을 완료하지 못했어요. 현재 상태를 확인한 뒤 다시 요청해 주세요." if not ok else ""}
                st._s.db.execute("UPDATE request_receipts SET body = ? WHERE user_id = ? AND request_id = ?",
                                 (json.dumps(body), st.user_id, request_id))
            return ok

    def answer(self, question_id: str, choices: list[str], text: str) -> bool:
        return self._run(lambda: self.service.answer(question_id, self._tick(), choices=choices, text=text))

    def onboarding(self) -> bool:
        def go() -> None:
            self.report0 = self.service.onboarding(self._tick())
        return self._run(go)

    def set_goal(self, name: str, amount: int, deadline: str, current_saved: int) -> bool:
        def go() -> None:
            self.service.set_goal(name, int(amount), deadline, int(current_saved), self._tick())
            if self.day is None:                         # 운영 중에 목표를 다시 정해도 날짜는 그대로다
                self.day = self.d0 - DAY
        return self._run(go)

    # ------------------------------------------------------------------ 매일
    def advance(self) -> bool:
        """하루를 넘긴다: 그날 거래가 들어오고, 피드백 날이면 주간·월간이 돈다.

        피드백을 만들다 실패하면 그날을 밀린 피드백(pending)으로 남긴다. 다음에 누르면 날짜를 넘기기 전에
        그 피드백부터 다시 만든다. 그래야 한 번의 실패로 그 주 리포트가 조용히 사라지지 않는다."""
        def go() -> None:
            if self.phase != "live" or self.day is None:
                raise FlowError("목표를 만든 뒤에 하루를 넘길 수 있다")
            if self.pending is None:
                nxt = self.day + DAY
                if nxt >= self.world.end:
                    raise FlowError("데모 기간이 끝났다")
                if self.day >= self.d0:
                    # 어젯밤(점검 뒤)에 쓴 코멘트. 점검 바로 뒤에 넣으면 방금 나온 리포트가 '이전 자료'로 표시되므로
                    # 다음 날로 넘어갈 때 넣는다. 쓴 시각은 그대로라 판단 입력은 sim.run 과 같다.
                    self._virtual_comments(self.day, night=True)
                self.clock = max(self.clock, dt.datetime.fromisoformat(schedule.cutoff_on(nxt)))
                rows = self.world.days[nxt.isoformat()]
                self.service.add_day(rows, self.clock.isoformat())
                for r in rows:
                    self.sent[r["거래ID"]] = r
                self.day = self.pending = nxt
                self._virtual_comments(nxt, night=False)  # 점검 전에 쓴 것 (지난 거래의 코멘트)
            due = self.pending
            try:
                rep = self.service.feedback(due)
            except Exception as e:                       # 어떤 실패든 그날을 남기고, 내부 내용은 화면에 넣지 않는다
                print(f"[coach 화면] {due} 피드백 실패: {e.__class__.__name__}")
                raise FlowError(f"{due.month}월 {due.day}일 피드백을 만들지 못했어요. 다시 넘기면 그 피드백부터 다시 만들어요.") from e
            self.pending = None
            if rep:
                self.reports.append(rep)
        return self._run(go)

    def _virtual_comments(self, day: dt.date, night: bool) -> None:
        """가상 유저가 그날 쓴 코멘트를 쓴 시각 그대로 넣는다. 점검 시각 전과 뒤를 나눠 넣는 것은 sim.run 과 같다."""
        if not self.virtual:
            return
        cutoff = schedule.cutoff_on(day)
        for at, tx_id, text in self.virtual.comments_on(day):
            if (at >= cutoff) == night:
                self.service.comment(tx_id, text, at)
                self.comments[tx_id] = " ".join(text.split())

    def comment(self, tx_id: str, text: str) -> bool:
        def go() -> None:
            t = " ".join(str(text).split())
            if tx_id not in self.sent:
                raise FlowError("아직 들어오지 않은 거래다")
            if not t or len(t) > COMMENT_MAX:
                raise FlowError(f"코멘트는 1~{COMMENT_MAX}자")
            self.service.comment(tx_id, t, self._tick())
            self.comments[tx_id] = t
        return self._run(go)

    def react(self, proposal_id: str, decision: str) -> bool:
        def go() -> None:
            at = self._tick()
            self.service.react(proposal_id, decision, at)
            self.reactions[proposal_id] = decision
            if self.virtual and self.day:
                view = self.service.store.view(at)
                proposal = next(p for p in view.proposals if p["proposal_id"] == proposal_id)
                self.virtual.react(proposal, decision, self.day, view)
                self.world = self.virtual.world
        return self._run(go)

    # ------------------------------------------------------------------ 화면에 내보내기
    def snapshot(self) -> dict:
        with self.lock, lifecycle.operation(self.service) as basis:
            sv, phase = self.service, self.phase
            if phase != "new":
                self.sent = {r["거래ID"]: r for r in sv.store.view(self.clock.isoformat()).rows}
            out: dict = {"persona": self.pid, "phase": phase, "error": self.error, "consents": CONSENTS, "mode": self.mode,
                         "today": self.day.isoformat() if self.day else None,
                         "start": self.d0.isoformat(), "end": (self.world.end - DAY).isoformat(),
                         "goal_min": (self.clock.date() + DAY).isoformat()}    # 목표 기한은 서비스 시계의 다음 날부터
            consent = sv.store.ai_consent()
            if self.mode.get("id") == "unspecified":
                analysis = "판단 방식 미지정"
            elif not self.mode.get("real"):
                analysis = "가상 데이터 · 로컬 판단 시연"
            elif not consent["enabled"]:
                analysis = "외부 AI 분석 꺼짐"
            elif not control.state()["enabled"]:
                analysis = "외부 AI 분석 운영 중지"
            else:
                analysis = "외부 AI 분석 허용 · 필요한 정보만 전송"
            out["analysis_status"] = analysis
            if phase == "connected":
                out["questions"] = self._with_basis(sv.questions(self.clock.isoformat()))
                out["progress"] = self._progress(out["questions"])
                out["asked"] = self._asked()
                out["ready_for_report"] = not out["questions"] and self.report0 is None
            if phase == "new":
                out["institutions"] = [{"name": n, "group": g} for n, g, _ in self._institutions()]
            if phase == "connected":      # 연결 결과 화면: 동의한 뒤에만 계좌와 거래 건수를 보인다
                # 카드는 잔액이 없다. 연결한 내역의 마지막 달에 그 카드로 쓴 돈을 보인다 (환급은 뺀다, 없으면 0)
                month = max((r["날짜"][:7] for r in self.sent.values()), default="")
                cards = [{"institution": n, "kind": "카드", "balance": None, "month": month,
                          "spent": -sum(r["금액"] for r in self.sent.values()
                                        if r["결제수단"] == n and r["타입"] == "지출" and r["날짜"].startswith(month))}
                         for n, g, _ in self._institutions() if g == "카드"]
                out["assets"] = {"accounts": [{k: a[k] for k in ("institution", "kind", "balance")} for a in self.world.accounts] + cards,
                                 "rows": len(self.sent)}
            if self.report0:
                out["onboarding"] = self._report(self.report0)
                out["saved_hint"] = saved_now(sv.store.view(self.clock.isoformat()))      # 목표 화면의 '모은 돈' 기본값 (적금 잔액 합)
            if phase in ("onboarded", "live"):
                out["goal"] = sv.store.view("2999-01-01T00:00:00").goal
            if phase == "live" and self.day:
                since = min(self.day.replace(day=1), self.day - DAY * (RECENT_DAYS - 1)).isoformat()
                out["rows"] = [{**_tx(r), "comment": self.comments.get(r["거래ID"], "")}
                               for r in reversed(list(self.sent.values())) if r["날짜"] >= since]
                out["next_kind"] = schedule.kind_on(self.day + DAY)
                out["can_advance"] = self.day + DAY < self.world.end or self.pending is not None
                out["pending_feedback"] = self.pending.isoformat() if self.pending else None
                out["reports"] = [self._report(r) for r in reversed(self.reports)]
                out["home"] = self._home()
                out["start"] = self.d0.isoformat()                    # 운영 첫날. 이 전에는 "내일부터"라고 알린다
                out["settings"] = self._settings()
                out["links"] = links_for("public_benefit")            # 허용한 사이트의 주소만 (docs/06)
            basis.check()
            return out

    def _home(self) -> dict:
        """현재 거래의 예상은 계산 엔진에서 다시 얻고, 과거 점검·수락 기록은 그때 기록으로 구분한다."""
        last = self.reports[-1] if self.reports else None
        state = {f["proposal_id"]: f["state"] for f in (last or {}).get("follow_ups") or []}
        plans = [{"proposal_id": p["proposal_id"], "target": p["target"], "action": p["action"], "text": p["text"],
                  "monthly": (p.get("effect") or {}).get("monthly") if self.service.proposal_current(p["proposal_id"]) else None,
                  "state": state.get(p["proposal_id"], "아직 모름"),
                  "accepted_on": r["feedback_at"][:10]}
                 for r in self.reports for p in r.get("proposals", []) if self.reactions.get(p["proposal_id"]) == "수락"]
        monthly = next((r for r in reversed(self.reports) if r.get("achievement")), None)
        return {"as_of": last["feedback_at"][:10] if last else None, "kind": last["kind"] if last else None,
                "forecast": self.service.current_forecast(self.clock.isoformat()), "forecast_as_of": self.clock.date().isoformat(), "plans": plans,
                "pending": sum(1 for p in _shown(last or {}) if p["proposal_id"] not in self.reactions),
                "achievement": monthly["achievement"] if monthly and self.service.report_status(monthly)["current"] else None}

    def _understood(self, r: dict) -> list[dict]:
        """이 점검에서 처음 읽은 코멘트와 거기서 뽑은 이유. 지난 점검 뒤부터 이번 점검까지 쓴 것이다."""
        if r.get("kind") not in ("weekly", "monthly"):
            return []
        until = r["feedback_at"]
        since = max((x["feedback_at"] for x in self.reports if x["feedback_at"] < until), default="")
        view = self.service.store.view(until)
        out = []
        for c in {c["tx_id"]: c for c in view.comments}.values():                    # 고쳐 쓴 거래는 마지막 글만
            tx = self.sent.get(c["tx_id"])
            if tx and since < c["written_at"] <= until:
                out.append({"날짜": tx["날짜"], "내용": tx["내용"], "text": c["text"],
                            "reason": (view.labels.get(c["comment_id"]) or {}).get("reason")})
        return out

    def _settings(self) -> dict:
        """설정 화면: 가입 때 지키고 싶다고 한 말, 연결한 곳, 적요 동의 여부."""
        view = self.service.store.view("2999-01-01T00:00:00")
        said = [", ".join([c for c in a["choices"] if c != "모르겠어요"] + ([a["text"]] if a["text"] else []))
                for q, a in view.answers if q["target"] == "지키고 싶은 지출"]
        return {"protect": next((x for x in said if x), ""), "institutions": [n for n, _, _ in self._institutions()],
                "memo_consent": "적요" in self.service.store.consents(), "ai_consent": self.service.store.ai_consent()}

    def _institutions(self) -> list[tuple[str, str, str]]:
        """가상 데이터에 있는 금융사 [(이름, 은행|카드, 이름)]. 카드는 계좌가 아니라 거래의 결제수단에서 찾는다."""
        banks = list(dict.fromkeys(a["institution"] for a in self.world.accounts))
        cards = list(dict.fromkeys(r["결제수단"] for r in self.world.history if r["결제수단"] not in banks))
        return [(n, "은행", n) for n in banks] + [(n, "카드", n) for n in cards]

    def _asked(self) -> list[dict]:
        """이미 답한 질문과 마지막 답. 화면에서 뒤로 가서 고칠 때 쓴다."""
        at = self.clock.isoformat()
        view = self.service.store.view(at)
        last = {q["question_id"]: a for q, a in view.answers}
        done = [{**q, "answer": {"choices": last[q["question_id"]]["choices"], "text": last[q["question_id"]]["text"]}}
                for q in self.service.store.questions(at) if q["question_id"] in last]
        return self._with_basis(done)

    def _progress(self, left: list[dict]) -> dict:
        """온보딩 질문 진행: 답한 수와 전체 수. 아직 만들지 않은 단계의 질문 수는 어림한다 (확인 문장은 판단기가 정하므로 3개로 본다)."""
        at = self.clock.isoformat()
        sv = self.service
        done = len({a["question_id"] for a in sv.store.answers(at)})
        made = {q["kind"] for q in sv.store.questions(at)}
        order = ["fixed", "reason", "confirm", "goal"]
        ahead = order[max((order.index(k) for k in made if k in order), default=-1) + 1:]          # 아직 만들지 않은 뒤 단계
        later = sum({"reason": lambda: min(MAX_REASON, len(sv.reason_items(sv.store.view(at), MAX_REASON))),
                     "confirm": lambda: 3, "goal": lambda: len(GOAL) if sv.ask_goal else 0}.get(k, lambda: 0)() for k in ahead)
        return {"done": done, "total": done + len(left) + later}

    def _with_basis(self, questions: list[dict]) -> list[dict]:
        """이유 질문에 거래 내역의 근거(횟수·금액)를 붙인다. 숫자는 계산 코드가 질문 대상을 고를 때 쓴 값 그대로다."""
        if not any(q["kind"] == "reason" for q in questions):
            return questions
        view = self.service.store.view(self.clock.isoformat())
        by = {x["target"]: x for x in self.service.reason_items(view, 99)}
        return [{**q, "basis": {k: by[q["target"]][k] for k in ("kind", "count", "amount", "monthly", "uses") if k in by[q["target"]]}}
                if q["kind"] == "reason" and q["target"] in by else q for q in questions]

    def _report(self, r: dict) -> dict:
        out = {k: r.get(k) for k in REPORT_KEYS}
        status = self.service.report_status(r)
        out["stale"], out["stale_notice"] = not status["current"], status["notice"]
        out["safe"] = bool((r.get("meta") or {}).get("safe"))
        out["proposals"] = [{**p, "available": self.service.proposal_current(p["proposal_id"])} for p in _shown(r)]
        # 쟁점의 근거 거래: 무엇을 말하는지 화면에서 이름으로 보인다
        out["issues"] = [{**i, "items": [{k: self.sent[t][k] for k in ("날짜", "내용", "금액")} for t in i.get("evidence") or [] if t in self.sent]}
                         for i in r.get("issues") or []]
        out["reactions"] = {p["proposal_id"]: self.reactions.get(p["proposal_id"]) for p in _shown(r)}
        out["understood"] = self._understood(r)
        return out
