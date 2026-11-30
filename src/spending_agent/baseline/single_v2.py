"""싱글 에이전트 v2: 고도화·최적화 실험본 (docs/todo/single-agent-opt.md).

원본 기준선(single.py)은 비교 기준으로 그대로 두고, 바꾸는 것은 이 파일에만 한다.

원본과 다른 점 (프롬프트로 알리고 코드로도 막는다)
- 한국어: 질문·메시지·제안·보고서에 일본어·한자가 있으면 다시 쓰게 한다.
- 같은 질문: 지난 피드백에서 답을 받은 대상은 다시 묻지 않고 그 답을 돌려준다 (질문 한도를 쓰지 않는다).
  단, 그 대상의 제안을 유저가 수락한 뒤에는 진행 확인을 한 번 더 물을 수 있다.
- 나눠 낸 결제 후보: 이름 없는 입금이 어느 결제의 정산일 수 있는지 코드가 찾아 알려 준다 (확정은 유저에게 묻는다).
- 쟁점 빠뜨림: 제안한 대상과 목표 진척이 issues 에 없으면 다시 쓰게 한다.
- 설명: 유저가 기록에 남긴 궁금증, 새로 시작된 결제, 확인할 수 없는 것을 메시지에서 말하게 한다.
- 계산 여러 개를 한 번에: calculate_many (식마다 calculate 로 남아 숫자 검증 기준은 같다).
- 같은 제안: 쿨다운 안의 제안은 빼게 하고, 남아 있으면 코드가 뺀다.

LLM 하나를 두 가지 방식으로 부른다 (docs/10 §2).
- 피드백 (온보딩·주간·월간): 도구로 내역을 보고, 필요하면 질문하고, 쟁점·목표 달성도·제안·메시지를 JSON 으로 낸다.
  온보딩은 보고서(달마다 수입·지출·남는 돈, 카테고리, 패턴)와 목표안도 낸다. 목표는 유저와 대화로 정한다.
- 유저 이해 (기록, 질문 답, 제안 반응): 도구 없이 유저 정보를 갱신한다. 유저에게 말하지 않는다.
호출 사이에는 대화 전체가 아니라 요약 상태(memory)만 넘긴다. 1차 기준선(261126)의 입력 토큰 누적을 피하기 위해서다.
숫자 검증에 걸리면 한 번 고쳐 내게 한다 (하네스 검증기를 쓰므로 멀티 에이전트와 같은 기준).
"""
from __future__ import annotations

import datetime as dt
import json
import re

from ..demo.generator import ISSUE_TYPES
from ..demo.responses import ACTIONS
from .harness import FeedbackCtx, UnderstandCtx
from .llm import LLM, Step

STATUSES = ("새로 생김", "그대로", "개선", "악화", "해결")
WEEKDAYS = "월화수목금토일"
KIND = {"onboarding": "온보딩", "weekly": "주간 피드백", "monthly": "월간 피드백"}

COMMON = """너는 목표 지향 소비 관리 앱의 AI 코치다. 유저의 통합 거래내역과 목표를 보고, 짚어야 할 쟁점을 찾고, 목표에 맞는 작은 변화를 제안한다.
원칙:
1. 유저에게 보이는 숫자(금액·기간·절감액·비율)는 이번 호출의 도구 결과에 있는 숫자만 쓴다. 암산하지 말고 calculate 로 계산한다.
2. 거래내역만으로 알 수 없는 것(이체 용도, 계속 쓸지, 정산 여부)은 추측하지 말고 묻는다. 이미 알 수 있는 것은 묻지 않는다.
3. 유저가 지키고 싶다고 한 소비(보호 지출)는 줄이라고 하지 않는다.
4. 해지·변경 결정은 유저가 한다. 선택지와 근거만 낸다.
5. 이중 집계를 조심한다: 카드대금 이체, 간편결제 충전, 대표 결제 뒤 정산 입금, 환불.
6. 개입할 가치가 없으면 제안하지 않는다.
7. 질문·메시지·제안·보고서는 모두 한국어로 쓴다 (일본어·한자를 섞지 않는다).
8. 이미 답을 받은 질문과, 이미 수락·거절·보류된 제안은 다시 내지 않는다. 필요하면 메시지에서 진행 상황만 짧게 짚는다."""

FEEDBACK = """지금은 {kind} 시간이다. 도구로 내역을 확인하고, 마지막에 아래 JSON 하나만 답한다 (앞뒤 설명 없이).
- 온보딩: 3개월 내역을 처음 본다. 아래 '온보딩에서 할 일'을 따른다.
- 주간: 지난 피드백 이후 바뀐 것을 보고 쟁점 상태를 갱신한다. 새 결제·가격 변화·이름 없는 이체를 확인한다.
- 월간: 한 달을 정리하고 목표 달성도를 도구 결과로 말한다.
질문은 ask_user 로 하고, 이번 피드백에서 최대 {max_q}개다. 제안은 최대 3개, 크기 순서로 낸다.
목표는 온보딩에서 유저가 만든 것이다 (유저 정보의 '목표'). 진척은 goal_progress 로 본다.
계산이 여러 개면 calculate_many 로 한 번에 한다.
issues 에는 제안하는 대상을 모두 쟁점으로 적고, 목표(안)가 있으면 '목표 진척' 쟁점도 적는다.
message 에서 빠뜨리지 않는다:
- 유저가 기록에 남긴 궁금증에는 답한다. 금액이 어떻게 나왔는지 물었으면 도구의 계산식을 그대로 보여 준다.
- 온보딩 뒤 처음 보인 결제는 새로 시작됐다고 알리고 계속 쓸지 묻는다.
- 도구가 내역으로 확인할 수 없다고 한 것은 그렇다고 말한다.
쟁점 유형: {issue_types}
쟁점 상태: {statuses}
제안 행동: {actions}.
제안 강도는 행동에 맞는 칸만 적고 나머지 칸은 뺀다:
- 줄이기: per_week (주 몇 회 줄일지)
- 저축 늘리기: amount (월 몇 원 더 넣을지) / 상한 정하기: amount (월 상한 금액)
- 바꾸기: to (무엇으로 바꿀지, 짧은 말)
- 목표 조정: deadline (새 마감일 YYYY-MM-DD), 금액도 바꾸면 amount (새 목표 금액)
JSON:
{{"issues": [{{"type": "쟁점 유형", "target": "대상 (가맹점·항목)", "status": "쟁점 상태",
              "evidence": ["근거 거래ID (도구 결과의 거래ID·tx)"], "summary": "한 줄"}}],
 "goal": {{"on_track": true | false | null, "summary": "한 줄"}},
 "suggestions": [{{"target": "대상", "action": "제안 행동", "per_week": 1, "amount": 30000, "to": "바꿀 것",
                  "deadline": "YYYY-MM-DD", "text": "유저에게 보일 문장"}}],
 "message": "유저에게 보낼 메시지 (숫자는 도구 결과에서만)"}}"""

ONBOARDING = """온보딩에서 할 일 (순서대로). 목표는 고정 답변에 없다. 유저와 정한다.
1. 3개월 내역으로 달마다 수입·지출·남는 돈(수입 − 지출)을 계산한다. flow_summary·spending_summary 로 합계를 보고,
   이중 집계를 걸러 calculate 로 계산한다: 카드대금 이체·간편결제 충전은 빼고, 정산 입금·환불은 지출에서 빼고,
   월세 같은 생활 이체와 현금 인출은 지출에 넣고, 저축 이체는 쓴 돈이 아니라 남는 돈으로 본다. 할부 같은 일회성 큰 결제는 따로 짚는다.
2. 카테고리별 월평균 소비와 소비 패턴을 정리한다.
3. 꼭 필요한 것만 묻는다 (확인 질문 + 목표 대화, 합쳐서 최대 {max_q}개). 목표 대화: 무엇을 위해·얼마를·언제까지 모으려는지,
   그 목표를 바꿀 여지(시점·금액)가 있는지.
4. 목표안을 만든다: forecast_goal 로 필요 월 저축액을 계산하고, 남는 돈과의 차이(줄여야 할 금액)를 calculate 로 낸다.
   그 차이를 현실적인 지출 조정으로 채울 수 없으면, 유저가 말한 범위 안에서 시점·금액을 바꾼 목표안을 낸다.
5. 보고서(report)와 목표안(goal_proposal)을 낸다. 유저가 목표안을 확인하고 고친 뒤 목표 생성 버튼을 누른다.
온보딩 JSON 에는 위 형식에 아래 두 칸을 더한다 (숫자는 모두 도구 결과):
 "report": {{"months": [{{"month": "YYYY-MM", "income": 0, "spending": 0, "leftover": 0}}], "monthly_leftover": 0,
             "categories": [{{"category": "분류", "monthly": 0}}], "patterns": ["소비 패턴"], "required_cut": 0, "summary": "한 줄"}},
 "goal_proposal": {{"name": "목표 이름", "amount": 0, "deadline": "YYYY-MM-DD", "current_saved": 0, "monthly_required": 0}}"""

UNDERSTAND = """지금은 유저 이해 시간이다. 유저가 방금 한 일(기록, 질문 답, 제안 반응)을 보고 유저 정보를 갱신한다.
유저에게 말하지 않는다. 도구는 없다. 아래 JSON 하나만 답한다 (앞뒤 설명 없이).
- 유저가 직접 말한 것은 사실, 짐작은 추정으로 구분하고 근거(기록ID·거래ID·피드백 날짜)를 적는다.
- patterns 와 questions_for_next 는 지금까지의 전체 목록으로 다시 적는다 (유효하지 않은 것은 뺀다).
JSON:
{"profile_updates": [{"field": "항목 이름", "value": "내용", "kind": "사실 | 추정", "evidence": "근거"}],
 "patterns": ["파악한 소비 패턴 (최대 10개)"],
 "questions_for_next": [{"target": "대상", "question": "다음 피드백에 물을 질문 (최대 5개)"}]}"""


# 일본어 가나와 한자. 이 앱이 유저에게 보이는 글은 한국어다
FOREIGN = re.compile(r"[぀-ヿ一-鿿]")

# 같은 대상 판정과 쿨다운 기간은 Swarm (PR #27·#28) 과 맞춘다. 실험용 초기값
COOLDOWN_DAYS = {"거절": 56, "수락": 56, "보류": 14}
ASK_AGAIN_DAYS = 28          # 이보다 오래된 답은 다시 물어도 된다
GENERIC = {"결제", "정기결제", "여부", "해지", "이용", "사용", "계속", "무료체험", "이후", "현재", "목표", "목표의", "방식",
           "상태", "확인", "진행", "자동갱신", "실제", "월", "매달", "매월", "출금", "입금", "거래", "이름", "없는", "원", "및", "첫",
           "완료", "용도", "금액", "저축", "저축액", "적립액", "구독", "정산", "가격", "변경", "인상", "새", "정기", "후"}


def target_keys(target: str) -> set[str]:
    """대상에서 핵심 낱말(가맹점·금액)만. 일반 낱말·날짜·거래ID 는 뺀다."""
    keys = set()
    for t in re.findall(r"[가-힣A-Za-z]+|\d[\d,]*", re.sub(r"T[0-9A-F]{8,}", " ", str(target))):
        if t[0].isdigit():
            n = int(t.replace(",", ""))
            if n >= 1000 and not re.fullmatch(r"20\d\d", t):
                keys.add(str(n))
        elif t not in GENERIC and len(t) >= 2:
            keys.add(t)
    return keys


def same_target(a: str, b: str) -> bool:
    ka, kb = target_keys(a), target_keys(b)
    return bool(ka & kb) or any(k in str(b) for k in ka) or any(k in str(a) for k in kb)


def _days(since: str, today: str) -> int:
    return (dt.date.fromisoformat(today[:10]) - dt.date.fromisoformat(since[:10])).days


def visible_texts(out: dict) -> list[str]:
    """유저에게 보이는 글 (메시지, 제안, 목표, 쟁점 요약, 온보딩 보고서·목표안 이름)."""
    def get(x, key):
        return str(x.get(key) or "") if isinstance(x, dict) else ""

    def items(key):
        return out.get(key) if isinstance(out.get(key), list) else []
    rep = out.get("report")
    texts = [str(out.get("message") or ""), get(out.get("goal"), "summary"), get(rep, "summary"),
             get(out.get("goal_proposal"), "name")]
    texts += [get(x, "text") for x in items("suggestions")] + [get(x, "summary") for x in items("issues")]
    if isinstance(rep, dict) and isinstance(rep.get("patterns"), list):
        texts += [str(p) for p in rep["patterns"]]
    return texts


def settlement_candidates(rows: list[dict], limit: int = 5) -> list[dict]:
    """유저가 대신 결제하고 나눠 받은 것으로 보이는 후보. 추정일 뿐이라 유저에게 확인해야 한다.

    같은 금액의 이름 없는 입금 n건이 한 결제 뒤 14일 안에 들어왔고, 결제액이 그 금액의 k배(2~10명)이며
    n 이 k-1(나를 뺀 사람 수)의 절반 이상이면 후보다. 다 받은 것, 받은 건수가 많은 것, 결제와 가까운 것부터
    고르고 입금 하나는 후보 하나에만 쓴다.
    """
    inflows = [r for r in rows if r["대분류"] == "미분류" and r["타입"] in ("수입", "이체") and r["금액"] >= 1000]
    options = []
    for pay in (r for r in rows if r["타입"] == "지출" and r["금액"] < 0):
        total, start = -pay["금액"], dt.date.fromisoformat(pay["날짜"])
        for share in {r["금액"] for r in inflows}:
            k, rest = divmod(total, share)
            if rest or not 2 <= k <= 10:
                continue
            got = [(gap, i) for i, r in enumerate(inflows)
                   if r["금액"] == share and 0 <= (gap := (dt.date.fromisoformat(r["날짜"]) - start).days) <= 14]
            got = sorted(got)[:k - 1]
            if got and len(got) * 2 >= k - 1:
                rank = (len(got) < k - 1, -len(got), sum(g for g, _ in got) / len(got), pay["날짜"])
                options.append((rank, pay, share, k, [i for _, i in got]))
    found, used, paid = [], set(), set()
    for _, pay, share, k, got in sorted(options, key=lambda o: o[0]):
        if used & set(got) or id(pay) in paid:
            continue
        used |= set(got)
        paid.add(id(pay))
        found.append({"paid_for": pay["내용"], "paid_date": pay["날짜"], "paid_amount": -pay["금액"], "share": share,
                      "people": k, "received_count": len(got), "received_dates": sorted(inflows[i]["날짜"] for i in got)})
    return sorted(found[:limit], key=lambda c: c["paid_date"])


CALC_MANY = {
    "name": "calculate_many",
    "description": "사칙연산 식 여러 개(최대 10개)를 한 번에 계산한다. 계산이 둘 이상이면 이걸 쓴다.",
    "parameters": {"type": "object", "properties": {"expressions": {"type": "array", "items": {"type": "string"}}},
                   "required": ["expressions"]}}


def parse_json(text: str) -> dict | None:
    if not text or "{" not in text:
        return None
    try:
        out = json.loads(text[text.index("{"): text.rindex("}") + 1])
    except json.JSONDecodeError:
        return None
    return out if isinstance(out, dict) else None


class SingleAgentV2:
    name = "single-v2"

    def __init__(self, llm: LLM, max_steps: int = 16, max_retries: int = 2):
        self.llm, self.model = llm, llm.model
        self.max_steps, self.max_retries = max_steps, max_retries
        self.memory: dict = {"fixed_answers": None, "goal": None, "profile": {}, "patterns": [], "questions_for_next": [],
                             "last_feedback": None, "suggestions": [], "qa": []}
        self._today = ""

    # -------------------------------------------------------------- 호출 방식 2가지
    def feedback(self, ctx: FeedbackCtx) -> dict:
        if ctx.fixed_answers:
            self.memory["fixed_answers"] = ctx.fixed_answers
        system = f"{COMMON}\n\n" + FEEDBACK.format(
            kind=KIND[ctx.kind], max_q=ctx.tools.max_questions, issue_types=", ".join(ISSUE_TYPES),
            statuses=", ".join(STATUSES), actions=", ".join(ACTIONS))
        if ctx.kind == "onboarding":
            system += "\n\n" + ONBOARDING.format(max_q=ctx.tools.max_questions)
        self._today = ctx.today
        day = dt.date.fromisoformat(ctx.today)
        user = (f"[오늘] {ctx.today} ({WEEKDAYS[day.weekday()]}) {KIND[ctx.kind]}. 다음 피드백: {ctx.next_feedback or '없음'}\n"
                f"[유저 정보 (요약 상태)]\n{self._memory_text()}")
        view = getattr(ctx.tools, "view", None)
        if view and (found := settlement_candidates(view.rows)):
            user += ("\n[나눠 낸 결제 후보 (코드가 찾은 추정. 확정이 아니다)]\n"
                     f"{json.dumps(found, ensure_ascii=False)}\n"
                     "아직 답을 모르면 어느 결제(이름·날짜·금액)를 대신 내고 얼마씩 돌려받은 것인지 짚어서 물어라. "
                     "유저가 맞다고 하면 그 입금은 수입이 아니라 그 지출에서 빼고 남는 돈을 계산한다.")
        out, meta = self._loop(system, user, ctx.tools, ctx.verify)
        out = out or {"issues": [], "suggestions": [], "message": ""}
        self.memory["last_feedback"] = {"date": ctx.today, "issues": out.get("issues", []),
                                        "goal": out.get("goal")}
        return {**out, "_meta": meta}

    def understand(self, ctx: UnderstandCtx) -> dict:
        ev = ctx.event
        if ev["kind"] == "replies":            # 코드가 먼저 기록해 둔다 (LLM 이 놓쳐도 남게)
            if ev.get("fixed_answers"):
                self.memory["fixed_answers"] = ev["fixed_answers"]
            if ev.get("goal"):                    # 유저가 목표 생성 버튼으로 만든 목표 (고친 칸 포함)
                self.memory["goal"] = {**ev["goal"], "edits": ev.get("goal_edits", [])}
            self.memory["qa"] += [{"date": ev["feedback_date"], **q} for q in ev["qa"]]
            self.memory["suggestions"] += [{"date": ev["feedback_date"], **r} for r in ev["reactions"]]
        system = f"{COMMON}\n\n{UNDERSTAND}"
        user = (f"[지금] {ctx.today}\n[유저 정보 (요약 상태)]\n{self._memory_text()}\n"
                f"[방금 일어난 일]\n{json.dumps(ev, ensure_ascii=False, default=str)}")
        out, meta = self._loop(system, user, None, None)
        out = out or {}
        self._apply(out, ev)
        return {**out, "_meta": meta}

    # -------------------------------------------------------------- 내부
    def _memory_text(self) -> str:
        m = self.memory
        view = {"고정 답변": m["fixed_answers"], "목표": m["goal"], "유저 정보": m["profile"], "소비 패턴": m["patterns"],
                "다음에 물을 질문": m["questions_for_next"], "지난 피드백": m["last_feedback"],
                "제안과 유저 반응": m["suggestions"][-15:], "질문과 답": m["qa"][-20:]}
        return json.dumps(view, ensure_ascii=False, default=str)

    def _apply(self, out: dict, ev: dict) -> None:
        ref = ev.get("record", {}).get("record_id") or ev.get("feedback_date")
        for u in out.get("profile_updates", []) or []:
            if isinstance(u, dict) and u.get("field"):
                self.memory["profile"][str(u["field"])] = {"value": u.get("value"), "kind": u.get("kind"),
                                                          "evidence": u.get("evidence") or ref}
        if isinstance(out.get("patterns"), list):
            self.memory["patterns"] = [str(x) for x in out["patterns"]][:10]
        if isinstance(out.get("questions_for_next"), list):
            self.memory["questions_for_next"] = out["questions_for_next"][:5]

    def _answered(self, target: str) -> dict | None:
        """지난 피드백에서 같은 대상을 물었으면 그 답을 돌려준다. '모르겠다' 는 한 번만 다시 묻는다.
        이번 피드백 안의 이어 묻기(목표 → 바꿀 여지)는 막지 않는다: qa 에는 지난 피드백 것만 있다."""
        # 제안을 수락한 뒤에는 상황이 달라졌으므로, 그 전에 받은 답은 치지 않는다 (진행 확인을 한 번 더 물을 수 있다)
        accepted = max((d["date"] for d in self.memory["suggestions"]
                        if d.get("decision") == "수락" and same_target(target, d.get("target") or "")), default="")
        same = [q for q in self.memory["qa"] if _days(q["date"], self._today) <= ASK_AGAIN_DAYS
                and q["date"] > accepted and same_target(target, q.get("target") or "")]
        known = [q for q in same if "모르" not in str(q.get("answer", ""))]
        if not known and len(same) < 2:
            return None
        q = (known or same)[-1]
        return {"ok": True, "duplicate": True, "user_answer": q.get("answer"), "asked_on": q["date"],
                "asked_target": q.get("target"),
                "note": "이미 물어본 대상이다. 이 답을 쓰고 다시 묻지 말라 (질문 한도는 쓰지 않았다)."}

    def _cooling(self, suggestion) -> str | None:
        """쿨다운 중인 제안이면 이유. 거절은 그 대상 전체, 수락·보류는 같은 행동만 막는다."""
        if not isinstance(suggestion, dict):
            return None
        target, action = str(suggestion.get("target") or ""), suggestion.get("action")
        for d in reversed(self.memory["suggestions"]):
            days = COOLDOWN_DAYS.get(d.get("decision"))
            if not days or _days(d["date"], self._today) >= days or not same_target(target, d.get("target") or ""):
                continue
            if d["decision"] == "거절" or d.get("action") == action:
                return f"'{target} {action}' 은 {d['date']}에 {d['decision']}된 제안이다"
        return None

    def _call_tool(self, tools, name: str, args: dict, meta: dict) -> dict:
        if name == "calculate_many":          # 식마다 calculate 로 남겨 숫자 검증·채점이 원본과 같게 본다
            expressions = args.get("expressions")
            if not isinstance(expressions, list) or not expressions:
                return {"ok": False, "error": "expressions 는 식 목록이다"}
            return {"results": [tools.call("calculate", {"expression": str(e)}) for e in expressions[:10]]}
        if name == "ask_user":
            # 막은 질문은 도구 로그에 남지 않으므로 실행 기록(meta)에 따로 남긴다 (과하게 막았는지 사람이 본다)
            asked = {"target": args.get("target"), "question": args.get("question")}
            if FOREIGN.search(f"{args.get('target', '')} {args.get('question', '')}"):
                meta["foreign_questions"] += 1
                meta["blocked_log"].append({**asked, "why": "한국어 아님"})
                return {"ok": False, "error": "질문은 한국어로만 쓴다. 일본어·한자 없이 다시 물어라 (질문 한도는 쓰지 않았다)."}
            if past := self._answered(str(args.get("target", ""))):
                meta["blocked_questions"] += 1
                meta["blocked_log"].append({**asked, "why": "같은 질문", "asked_target": past["asked_target"],
                                            "asked_on": past["asked_on"], "answer": past["user_answer"]})
                return past
        return tools.call(name, args)

    def _missing_issues(self, out: dict) -> list[str]:
        """issues 에 빠진 것: 제안한 대상, 목표(안)가 있을 때의 목표 진척."""
        issues = [i for i in out.get("issues") or [] if isinstance(i, dict)]
        texts = [f"{i.get('target', '')} {i.get('summary', '')}" for i in issues]
        missing = [str(s.get("target")) for s in out.get("suggestions") or []
                   if isinstance(s, dict) and not self._cooling(s) and target_keys(s.get("target", ""))
                   and not any(same_target(str(s.get("target")), t) for t in texts)]
        if (self.memory["goal"] or out.get("goal_proposal")) and not any(i.get("type") == "목표 진척" for i in issues):
            missing.append("목표 진척")
        return missing

    def _problems(self, out: dict, verify, meta: dict) -> list[str]:
        """다시 쓰게 할 이유 (숫자 검증, 한국어, 쿨다운 제안). 유저 이해(verify 없음)는 보지 않는다."""
        if not verify:
            return []
        found = []
        v = verify(out)
        if not v.get("ok"):
            found.append(f"메시지·제안 문장에 이번 도구 결과에 없는 숫자가 있다: {', '.join(v.get('bad', []))}. "
                         "도구(calculate 등)로 계산해 결과를 쓰거나, 그 숫자를 빼라.")
        if any(FOREIGN.search(t) for t in visible_texts(out)):
            meta["foreign_outputs"] += 1
            found.append("유저에게 보이는 글에 일본어·한자가 있다. 모두 한국어로 써라.")
        if repeated := [r for x in out.get("suggestions") or [] if (r := self._cooling(x))]:
            found.append(f"다시 낼 수 없는 제안이 있다: {'; '.join(repeated)}. suggestions 에서 빼라.")
        if missing := self._missing_issues(out):
            meta["missing_issues"] += 1
            found.append(f"issues 에 빠진 쟁점이 있다: {', '.join(missing)}. 근거 거래ID 와 함께 더해라.")
        return found

    def _loop(self, system: str, user: str, tools, verify) -> tuple[dict | None, dict]:
        specs = tools.specs() if tools else []
        if any(t.get("name") == "calculate" for t in specs):
            specs = specs + [CALC_MANY]
        transcript: list[dict] = [{"role": "user", "text": user}]
        meta = {"llm_calls": 0, "tool_calls": 0, "input_tokens": 0, "output_tokens": 0, "llm_seconds": 0.0,
                "retries": 0, "parse_errors": 0, "foreign_questions": 0, "foreign_outputs": 0,
                "blocked_questions": 0, "blocked_suggestions": 0, "blocked_log": [], "missing_issues": 0}
        retries = 0
        for _ in range(self.max_steps):
            st: Step = self.llm.step(system, transcript, specs)
            meta["llm_calls"] += 1
            meta["input_tokens"] += st.usage.get("input_tokens", 0)
            meta["output_tokens"] += st.usage.get("output_tokens", 0)
            meta["llm_seconds"] = round(meta["llm_seconds"] + st.seconds, 2)
            transcript.append({"role": "assistant", "text": st.text, "calls": st.calls, "native": st.native})
            if st.calls and tools:
                for c in st.calls:
                    meta["tool_calls"] += 1
                    transcript.append({"role": "tool", "call_id": c.id, "name": c.name,
                                       "output": tools.dump(self._call_tool(tools, c.name, c.args, meta))})
                continue
            out = parse_json(st.text)
            if out is None:
                meta["parse_errors"] += 1
                if retries < self.max_retries:
                    retries += 1
                    transcript.append({"role": "user", "text": "JSON 형식이 아니다. 정해진 JSON 하나만 다시 답하라."})
                    continue
                return None, meta
            problems = self._problems(out, verify, meta)
            if problems and retries < self.max_retries:
                retries += 1
                meta["retries"] += 1
                transcript.append({"role": "user", "text": " ".join(problems) + " 고쳐서 JSON 을 다시 답하라."})
                continue
            if verify and isinstance(out.get("suggestions"), list):     # 남아 있는 반복 제안은 코드가 뺀다
                kept = [x for x in out["suggestions"] if not self._cooling(x)]
                meta["blocked_suggestions"] += len(out["suggestions"]) - len(kept)
                out["suggestions"] = kept
            return out, meta
        return None, meta
