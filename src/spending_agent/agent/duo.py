"""LLM 2명 구조 (실험): 가입 때 상담(advisor), 매주·말일 관리(manager). reviewer 는 코드 게이트로 바꾼다.

Swarm 4명(swarm.py)과 비교하려는 실험 구현이다. swarm.py 는 바꾸지 않고, 도구·검증·메모리는 그대로 물려받는다.
  advisor  (상담)  가입 피드백 하나를 맡는다: 함정 정리 → 확인 질문·목표 대화 → 보고서 → 목표안 → 목표 검산 → 전달
  manager  (관리)  주간·월간 피드백을 맡는다: 바뀐 쟁점 → 필요한 질문 → 제안 → 부족분 검산 → 전달
코드 게이트 (예전 reviewer 자리):
  - 목표안은 check_goal 검산을 거쳐야 나간다 (안 했으면 하네스가 대신 돌린다)
  - 제안은 check_gap_coverage 검산을 거쳐야 나간다. 월 저축을 몰라 검산할 수 없으면 한 번 되돌리고, 그래도 없으면
    '검산 없음'을 표시하고 통과시킨다 (핑퐁 대신)
  - 부족분이 남고 제안 안 된 쟁점이 있으면 한 번만 되돌려 후보를 더 보게 한다 (예전 reviewer 의 '후보 남음' 반려)
  - 보호 지출·쿨다운·계산 안 한 절감액은 propose_action 에서 이미 코드가 막는다
"""
from __future__ import annotations

import datetime as dt
import json

from ..baseline.harness import FeedbackCtx
from ..baseline.single import COMMON, KIND, STATUSES, WEEKDAYS
from ..demo.generator import ISSUE_TYPES
from ..demo.responses import ACTIONS
from .memory import Board, HandoffNote
from .swarm import CONTROL_SPECS, DOMAIN, RULES, SwarmAgent, _dump

DUO_DOMAIN = sorted(set(DOMAIN["analyst"]) | set(DOMAIN["strategist"]))
DUO_CONTROL: dict[str, list[str]] = {
    "advisor": ["update_issue", "calculate_many", "set_report", "propose_goal", "check_goal", "respond_to_user"],
    "manager": ["update_issue", "calculate_many", "propose_action", "drop_action", "check_gap_coverage",
                "respond_to_user", "edit_suggestion_text"],
}
MAX_STEPS = 16          # 혼자 여러 역할을 하므로 차례가 길다 (4명은 사람마다 10)

DUO_ROLE = {
    "advisor": """너는 '상담(advisor)'이다. 가입한 유저를 처음 만난다. 유저에게 말하는 유일한 창구다.
① 작업판의 '규칙 전처리'로 거래 함정(카드대금·충전·정산 입금·환불)을 걷어내고 쟁점을 update_issue 로 정리한다.
② ask_user 로 꼭 필요한 것만 묻는다: 목표(무엇을 위해·얼마·언제까지)와 바꿀 여지(시점·금액), 목표 '용도 확인 필요'의
   정기 출금이 저축인지, 지키고 싶은 지출. 목표 대화 몫으로 질문 2개는 남겨 둔다.
③ flow_summary·spending_summary 로 달마다 수입·지출을 보고 이중 집계를 걸러 calculate_many 로 달마다 남는 돈과 평균을
   계산해 set_report.
④ 유저가 말한 목표로 propose_goal (필요 월 저축액은 코드가 계산). 남는 돈으로 못 닿으면 유저가 말한 범위 안에서
   시점·금액을 바꿔 다시 propose_goal.
⑤ check_goal 로 검산한 뒤 respond_to_user 로 보고서와 목표안을 부담 없이 설명한다. 절약 제안은 다음 주부터라 이번엔 하지 않는다.""",
    "manager": """너는 '관리(manager)'다. 매주·말일에 유저의 목표 진행을 관리한다. 유저에게 말하는 유일한 창구다.
① 규칙 전처리와 지난 쟁점에서 바뀐 것만 본다 (새 결제·가격 변화·급증·이름 없는 이체·수락한 제안의 이행).
   update_issue 로 상태를 갱신하고, 끝난 쟁점은 '해결'로 바꾼다.
② 숨은 사실이 필요할 때만 ask_user. 이미 답한 대상은 코드가 막고 받은 답을 돌려준다.
③ 부족분 = 필요 월 저축액 − 지금 월 저축 (목표의 '확인된 월 저축'). 부족하면 부족분과 후보별 월 절감액을
   calculate_many 한 번으로 계산하고 propose_action (최대 3개, 줄이기는 주 1~2회로 작게). 보호 지출·쿨다운 중인 제안은
   코드가 거부하니 다른 후보를 찾는다.
④ 제안을 올렸으면 check_gap_coverage 로 검산한다.
⑤ respond_to_user 로 끝낸다. 서비스와 무관한 변화(연말·방학·약정 종료·월급 시기)를 제안의 성과로 말하지 않는다.
   숫자는 도구 결과만 쓴다.""",
}


class DuoAgent(SwarmAgent):
    name = "duo"

    def _swarm(self, ctx: FeedbackCtx, board: Board, meta: dict) -> dict:
        role = "advisor" if ctx.kind == "onboarding" else "manager"
        note: HandoffNote | None = None
        retries = 0
        nudged: set[str] = set()
        while True:
            kind, val = self._turn(role, ctx, board, note, meta, nudged)
            if kind == "stall":
                board.forced = f"{role} 가 respond_to_user 없이 멈췄다"
                return self._fallback(board)
            v = ctx.verify(val)
            if v.get("ok") or retries >= self.max_retries:
                return val
            retries += 1
            meta["retries"] += 1
            bad = v.get("bad", [])
            where = [f"제안 {i}" for i, s in enumerate(val.get("suggestions", []))
                     if any(b in str(s.get("text", "")).replace(",", "") for b in bad)]
            note = HandoffNote(from_agent="harness", to_agent=role, focus=where,
                               reason=(f"도구 결과에 없는 숫자가 있다: {', '.join(bad)}. 메시지면 빼거나 도구 결과로 바꾸고, "
                                       "제안 문장이면 edit_suggestion_text 로 고친 뒤 다시 respond_to_user."))

    # ---------------------------------------------------------------- 한 사람의 차례 (바통 없음)
    def _turn(self, role: str, ctx: FeedbackCtx, board: Board, note, meta: dict, nudged: set[str]):
        control = DUO_CONTROL[role]
        specs = [s for s in ctx.tools.specs() if s["name"] in DUO_DOMAIN]
        specs += [{"name": n, **CONTROL_SPECS[n]} for n in control]
        day = dt.date.fromisoformat(ctx.today)
        system = f"{COMMON}\n\n{DUO_ROLE[role]}\n\n" + RULES.format(
            today=ctx.today, wd=WEEKDAYS[day.weekday()], kind=KIND[ctx.kind], nxt=ctx.next_feedback or "없음",
            max_q=ctx.tools.max_questions, issue_types=", ".join(ISSUE_TYPES), statuses=", ".join(STATUSES),
            actions=", ".join(ACTIONS))
        user = (f"[압축 유저 메모리]\n{self._memory_text('analyst')}\n"
                f"[작업판]\n{json.dumps(board.view('analyst'), ensure_ascii=False, default=str)}\n"
                f"[하네스 메모]\n{json.dumps(note, ensure_ascii=False) if note else '없음'}")
        transcript: list[dict] = [{"role": "user", "text": user}]
        for _ in range(MAX_STEPS):
            st = self._step(role, system, transcript, specs, meta)
            transcript.append({"role": "assistant", "text": st.text, "calls": st.calls, "native": st.native})
            if not st.calls:
                transcript.append({"role": "user", "text": "도구로 일하라. 끝낼 때는 respond_to_user 를 부른다."})
                continue
            for c in st.calls:
                args = c.args or {}
                if c.name == "respond_to_user":
                    out = self._gate(ctx, board, nudged)
                    if out is None:
                        r = self._respond(board, args)
                        if r.get("ok"):
                            return "final", r["out"]
                        out = r
                elif c.name in control:
                    out = getattr(self, f"_c_{c.name}")(ctx, board, args)
                elif c.name in DUO_DOMAIN:
                    out = self._domain(role, ctx, board, c.name, args)
                else:
                    out = {"ok": False, "error": f"{role} 은(는) {c.name} 을 쓸 수 없다"}
                transcript.append({"role": "tool", "call_id": c.id, "name": c.name, "output": _dump(out)})
        return "stall", None

    # ---------------------------------------------------------------- 코드 게이트 (예전 reviewer)
    def _gate(self, ctx: FeedbackCtx, board: Board, nudged: set[str]) -> dict | None:
        """respond_to_user 직전 검사. 되돌릴 일이 있으면 안내를, 통과면 None. 통과 시 board.review 를 채운다."""
        if board.goal_proposal:
            if not board.goal_check:
                self._c_check_goal(ctx, board, {})          # 검산은 코드 일이다: 빠졌으면 하네스가 대신 돌린다
            board.review = {"ok": True, "auto": True, "reason": f"코드 검산: {board.goal_check.get('calc', '')}"}
        if not board.proposals:
            return None
        if not board.gap:
            if "gap" not in nudged:
                nudged.add("gap")
                return {"ok": False, "error": "제안을 내기 전에 check_gap_coverage 로 부족분을 검산하라 "
                                               "(부족분을 계산할 수 없으면 그대로 다시 respond_to_user)."}
            board.review = {"ok": True, "auto": True, "reason": "부족분 검산 없음 (월 저축 미확인): 조건부 제안"}
            return None
        proposed = " ".join(str(p.get("target", "")) for p in board.proposals)
        left = [i.get("target") for i in board.issues.values()
                if i.get("status") not in ("해결", "개선") and i.get("target") and str(i["target"]) not in proposed]
        if board.gap.get("remaining_gap") and left and "more" not in nudged:
            nudged.add("more")
            return {"ok": False, "error": f"남은 부족분 {board.gap['remaining_gap']:,}원. 아직 제안하지 않은 쟁점이 있다: "
                                          f"{', '.join(map(str, left[:4]))}. 현실적인 후보가 있으면 더하고, 없으면 그대로 "
                                          "다시 respond_to_user."}
        board.review = {"ok": True, "auto": True, "reason": f"코드 검산: {board.gap.get('calc', '')}"}
        return None
