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
  - 결제 임박: 다음 피드백 전에 결제될 반복결제가 쟁점인데 제안이 없으면 한 번 되돌린다 (P1: 무비온·웹툰패스 해지가
    결제일 뒤로 밀려 18,400원 차이)
가입 피드백의 제안은 '결제 임박 해지'만 허용한다 (습관 제안은 다음 주부터, 개선 계획 A1).
요금제 점검: manager 의 compare_plans 도구 (docs/architecture/external-info-pipeline.md ④⑤⑥).
  사용 패턴 답 → plan_spec → 스마트초이스 3사 요금제(평가는 가상 표 fake_search) → 본인 몫과 비교 (숫자는 코드).
  결과를 쓴 응답에는 출처 문구를 코드가 붙인다. 알뜰폰은 비교하지 않고 검색 창 링크로.
"""
from __future__ import annotations

import calendar
import datetime as dt
import json
import re
from collections.abc import Callable

from ..baseline.harness import FeedbackCtx
from ..baseline.single import COMMON, KIND, STATUSES, WEEKDAYS
from ..demo.generator import ISSUE_TYPES
from ..demo.responses import ACTIONS
from ..search import link_sites, smartchoice
from ..search.compare_plans import compare, own_cost
from ..search.plan_spec import to_spec
from .cashflow import monthly_report
from .memory import Board, HandoffNote
from .saving_evidence import saving_verdicts
from .swarm import CONTROL_SPECS, DOMAIN, RULES, SwarmAgent, _dump, _same_target
from .tone import update_tone, week_signal
from .weekly_review import weekly_review

DUO_DOMAIN = sorted(set(DOMAIN["analyst"]) | set(DOMAIN["strategist"]))
DUO_CONTROL: dict[str, list[str]] = {
    "advisor": ["update_issue", "calculate_many", "cashflow_report", "set_report", "propose_goal", "check_goal",
                "propose_action",
                "drop_action", "respond_to_user"],
    "manager": ["update_issue", "calculate_many", "propose_action", "drop_action", "check_gap_coverage",
                "compare_plans", "site_links", "respond_to_user", "edit_suggestion_text"],
}
_B = {"type": "boolean"}
DUO_SPECS = {
    "site_links": {
        "description": ("팁에 붙일 공식·허용 사이트 링크를 코드가 돌려준다 (가격·내용 없음, 주소만). links 가 비면 링크 없이 말한다. "
                        "public_benefit=청년·공공 혜택, cheap_compare=가격 비교, cheap_expiring=임박 상품, cheap_gifticon=기프티콘, "
                        "transit_pass=교통패스, energy_cashback=전기·가스 캐시백. cheap_* 는 유저가 이미 사는 품목에만."),
        "parameters": {"type": "object", "properties": {
            "topic": {"type": "string", "enum": link_sites.TOPICS}}, "required": ["topic"]}},
    "cashflow_report": {
        "description": ("달마다 수입·쓴 돈·남는 돈을 코드가 계산한다 (카드대금·충전 제외, 정산 입금 포함, 환불 반영). "
                        "매달 나가는 이름 없는 출금 중 ask_user 답으로 저축임을 확인한 금액만 쓴 돈에서 뺀다. "
                        "답에는 해당 금액과 저축 목적을 분명히 확인한다. 모호하면 다시 묻는다."),
        "parameters": {"type": "object", "properties": {
            "saving_amounts": {"type": "array", "items": {"type": "integer"},
                               "description": "저축으로 확인된 이름 없는 출금 금액 (unknown_outflows 의 amount 중에서)"}},
            "required": []}},
    "compare_plans": {
        "description": ("요금제 점검. 유저 사용 패턴 답으로 필요한 스펙을 코드가 계산하고, 3사 요금제와 지금 통신비 본인 몫을 비교해 "
                        "월 절감액을 코드가 계산한다. 지금 통신비는 거래에서 코드가 찾는다. 답이 모자라면 무엇을 물을지 알려준다."),
        "parameters": {"type": "object", "properties": {
            "activities": {"type": "array", "items": {"type": "string", "enum": ["video", "music", "sns_web", "game", "navi"]},
                           "description": "밖에서 주로 하는 것"},
            "outside": {"type": "string", "enum": ["le30m", "1h", "2to3h", "gt3h"], "description": "하루 밖에서 쓰는 시간"},
            "wifi": {"type": "string", "enum": ["mostly", "half", "rarely"]},
            "heavy_calls": _B, "tethering": _B,
            "measured_gb_monthly": {"type": "number", "description": "통신사 앱 실측 월 사용량 (있으면)"},
            "shared": {"type": ["boolean", "null"], "description": "가족결합·대표결제인지 (모르면 null)"},
            "lines": {"type": ["integer", "null"], "description": "대표결제 회선 수 (유저가 말한 값)"},
            "reimbursed": {"type": ["integer", "null"],
                           "description": "가족에게 돌려받는 월 금액 (유저가 말한 값이나 calculate 로 계산한 값만)"},
            "contract_left_months": {"type": ["integer", "null"], "description": "남은 약정 개월 (모르면 null)"}},
            "required": []}},
}
DAYS_PER_MONTH = 30      # 주간 목표 = 월 금액 × 7 / 30
PLAN_NUDGE_MAX = 3       # 비교 없이 권유만 이만큼 반복되면 '보류'로 보고 쿨다운 (실험용 초기값)
SAFE_MESSAGE = "이번 점검은 계산으로 확인된 내용만 보여 드려요. 숫자가 들어간 설명은 다음 점검에서 다시 정리할게요."
PLAN_CHECK_DAYS = 56     # 요금제 점검(또는 점검 권유) 뒤 다시 권하지 않는 기간 (일, 실험용 초기값)
MAX_STEPS = 16          # 혼자 여러 역할을 하므로 차례가 길다 (4명은 사람마다 10)

DUO_ROLE = {
    "advisor": """너는 '상담(advisor)'이다. 가입한 유저를 처음 만난다. 유저에게 말하는 유일한 창구다.
① 작업판의 '규칙 전처리'로 거래 함정(카드대금·충전·정산 입금·환불)을 걷어내고 쟁점을 update_issue 로 정리한다.
② ask_user 로 꼭 필요한 것만 묻는다: 목표(무엇을 위해·얼마·언제까지)와 바꿀 여지(시점·금액), 목표 '용도 확인 필요'의
   정기 출금이 저축인지, 지키고 싶은 지출. 목표 대화 몫으로 질문 2개는 남겨 둔다.
③ cashflow_report 로 달마다 남는 돈을 코드에게 계산받는다. 용도를 모르는 출금은 결과의 ask_targets 문구를 ask_user 의
   target 으로 그대로 써서 묻는다 (금액·날짜가 없으면 답을 거래에 연결할 수 없다). 매달 나가는 이름 없는 출금(unknown_outflows) 중 유저가
   ask_user 로 금액과 저축 목적을 분명히 확인한 뒤 saving_amounts 로 넣어 다시 부른다. 그 결과의 달별 month·income·spending·leftover 와
   monthly_leftover 를 그대로 set_report 한다 (직접 다시 계산하지 않는다).
④ 유저가 말한 목표로 propose_goal (필요 월 저축액은 코드가 계산). 남는 돈으로 못 닿으면 유저가 말한 범위 안에서
   시점·금액을 바꿔 다시 propose_goal.
⑤ 제안은 '결제 임박' 반복결제 중 유저가 안 쓴다고 답한 것의 해지만 낸다 (다음 결제를 막는다. 절감액은 calculate_many).
   배달 줄이기·상한·적금 같은 습관 제안은 다음 주부터라 이번엔 내지 않는다.
⑥ check_goal 로 검산한 뒤 respond_to_user 로 보고서와 목표안(과 해지 제안)을 부담 없이 설명한다.""",
    "manager": """너는 '관리(manager)'다. 매주·말일에 유저의 목표 진행을 관리한다. 유저에게 말하는 유일한 창구다.
① 규칙 전처리와 지난 쟁점에서 바뀐 것만 본다 (새 결제·가격 변화·급증·이름 없는 이체·수락한 제안의 이행).
   작업판 '주간 쟁점 분석'이 있으면 먼저 본다: '목표 쟁점 흐름'은 목표에 걸린 쟁점이 이번 주 늘었는지 줄었는지,
   '새 주간 쟁점'은 이번 주 새로 생긴 것(update_issue 로 올릴지 판단), '유저 메모'는 유저가 기록에 직접 단 이유다.
   '유저 메모'의 '설명된 지출'이 true 인 것(한 번뿐인 일·계획된 지출)만 줄이기 제안 대상에서 빼고 다시 묻지 않는다.
   '충동 인정'은 유저가 스스로 인정한 것이라 탓하지 않되 신호로 본다. '판단 불가'는 메모가 없는 것처럼 다룬다.
   update_issue 로 상태를 갱신하고, 끝난 쟁점은 '해결'로 바꾼다.
② 숨은 사실이 필요할 때만 ask_user. 이미 답한 대상은 코드가 막고 받은 답을 돌려준다.
③ 부족분 = 필요 월 저축액 − 지금 월 저축 (목표의 '확인된 월 저축'). 부족하면 부족분과 후보별 월 절감액을
   calculate_many 한 번으로 계산하고 propose_action (최대 3개, 줄이기는 주 1~2회로 작게). 보호 지출·쿨다운 중인 제안은
   코드가 거부하니 다른 후보를 찾는다.
   '결제 임박' 반복결제 중 유저가 안 쓴다고 했거나 원치 않은 결제면, 다음 결제일 전에 해지를 먼저 제안한다.
④ 제안을 올렸으면 check_gap_coverage 로 검산한다.
   통신비 점검: 통신비가 쟁점이고 최근 점검하지 않았으면 ask_user 로 사용 패턴(밖에서 하는 일·시간·와이파이)과
   가족결합·대표결제 여부를 묻고 compare_plans. status=saving 이면 그 saving_monthly 로 propose_action(바꾸기, to=요금제),
   current_cheaper 면 지금 요금이 적당하다고만 전한다. needs_confirm 은 유저에게 확인할 것으로 전한다.
   팁에 사이트를 안내할 때는 site_links 로 받은 주소만 그대로 쓴다 (주소를 지어내지 않는다, 가격을 말하지 않는다).
   작업판 '주간 지출 목표'가 있으면 이번 주 목표와 지난 7일 쓴 돈을 한 줄로 전한다 (숫자는 그대로).
   월말에 '남은 돈 저축'이 있으면 그 금액 안에서, 유저가 말한 더 넣을 수 있는 한도를 넘지 않게 저축 늘리기를 제안한다
   (amount 와 saving_monthly 는 같은 값. 한도를 모르면 먼저 ask_user 로 묻는다).
⑤ respond_to_user 로 끝낸다. 서비스와 무관한 변화(연말·방학·약정 종료·월급 시기)를 제안의 성과로 말하지 않는다.
   숫자는 도구 결과만 쓴다.
⑥ 말투는 작업판 '말투 단계'를 따른다 (단계는 코드가 정한다, 스스로 올리거나 내리지 않는다).
   1 부드럽게: 칭찬 먼저, 가볍게. 2 분명하게: 사실을 숫자로, 구체적 주 상한 제안.
   3 현실적으로: 짧고 딱딱하게, 결과를 도구 숫자로, 상한과 목표 조정 중 선택을 요청. 어느 단계든 비난하지 않는다.""",
}


def _next_charge(last: str) -> str:
    """지난 결제일 + 한 달 (같은 날, 그 달에 없으면 말일)."""
    d = dt.date.fromisoformat(last)
    y, m = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
    return dt.date(y, m, min(d.day, calendar.monthrange(y, m)[1])).isoformat()


def _ask_targets(rows: list[dict], amounts) -> list[str]:
    """용도를 물을 출금을 금액·날짜가 들어간 문구로 (답을 거래에 연결하려면 질문 대상에 둘 다 있어야 한다)."""
    out = []
    for amount in sorted(amounts, reverse=True):
        days = sorted({int(r["날짜"][8:10]) for r in rows if r.get("타입") == "이체" and r.get("대분류") == "미분류"
                       and -int(r["금액"]) == amount})
        if days:
            out.append(f"매달 {'·'.join(map(str, days))}일 {amount:,}원 출금")
    return out


PlanSearch = Callable[[smartchoice.PlanQuery], smartchoice.PlanResult]
_DIGITS = re.compile(r"\d[\d,]*")


class DuoAgent(SwarmAgent):
    name = "duo"

    def __init__(self, llm, plan_search: PlanSearch | None = smartchoice.fake_search, **kw):
        """plan_search: 평가는 가상 표(fake_search), 데모는 smartchoice.search (실제 API), None 이면 요금제 비교를 끈다."""
        super().__init__(llm, **kw)
        self._plan_search = plan_search

    def _known(self, ctx) -> set[int]:
        """직접 계산한 값 + 코드 도구가 계산한 값 (compare_plans 본인 몫·절감액, cashflow_report 남는 돈, 남은 돈 저축)."""
        out = super()._known(ctx)
        for t in ctx.tools.log:
            if t.get("name") == "남은 돈 저축":
                out.add(t["output"]["value"]["더 모을 수 있는 돈"])
            if t.get("name") == "settlement_hint":
                out.add(t["output"]["value"]["monthly"])
            if t.get("name") == "cashflow_report" and (t.get("output") or {}).get("status") == "ok":
                v = t["output"]["value"]
                out |= {abs(m["leftover"]) for m in v["months"]}
                if isinstance(v.get("monthly_leftover"), int):
                    out.add(abs(v["monthly_leftover"]))
            if t.get("name") == "compare_plans" and (t.get("output") or {}).get("status") == "ok":
                v = t["output"]["value"]
                out |= {c["saving_monthly"] for c in v.get("candidates", [])}
                if isinstance(v.get("own_cost"), int):
                    out.add(v["own_cost"])
        return out

    def _user_numbers(self, ctx) -> set[int]:
        answers = [q.get("answer", "") for q in getattr(ctx.tools, "questions", [])]
        answers += [q.get("answer", "") for q in self.memory.get("answered", [])]
        return {int(x.replace(",", "")) for a in answers for x in _DIGITS.findall(str(a))}

    def _phone_charge(self, ctx) -> int | None:
        rec = next((t["output"].get("value") or {} for t in reversed(ctx.tools.log)
                    if t["name"] == "recurring_payments" and isinstance(t.get("output"), dict)), {})
        for x in rec.get("recurring", []):
            if re.search(r"통신|휴대폰", str(x.get("category", ""))):
                return x["charges"][-1]["amount"]
        return None

    def _settlement_hint(self, ctx) -> dict | None:
        """이름 없는 입금 중 여러 달 반복되는 것을 달 평균으로 더해 '돌려받는 돈' 후보로 (코드 계산, 확인은 유저에게)."""
        groups = next(((t["output"].get("value") or {}).get("groups", []) for t in reversed(ctx.tools.log)
                       if t["name"] == "unnamed_transfers" and isinstance(t.get("output"), dict)), [])
        picks = []
        for g in groups:
            months = {d[:7] for d in g.get("dates", [])}
            if g.get("direction") == "입금" and len(months) >= 2:
                per_month = round(g["amount"] * g["count"] / len(months))
                picks.append((g["amount"], g["count"], len(months), per_month))
        if not picks:
            return None
        monthly = sum(p[3] for p in picks)
        calc = " + ".join(f"{amt:,}원 × {cnt}건 ÷ {m}개월" for amt, cnt, m, _ in picks) + f" = 달마다 약 {monthly:,}원"
        ctx.tools.log.append({"name": "settlement_hint", "args": {}, "output": {
            "status": "ok", "value": {"monthly": monthly, "calc": calc}, "calc": {"calc": calc}, "sources": [],
            "as_of": ctx.today, "caveats": ["정산인지 용돈인지는 유저 확인이 필요하다"]}})
        return {"monthly": monthly, "calc": calc}

    def _c_cashflow_report(self, ctx, board: Board, a: dict) -> dict:
        rows = ctx.tools.view.rows
        base = monthly_report(rows, ctx.today)
        allowed = {g["amount"] for g in base["unknown_outflows"]}
        asked = a.get("saving_amounts", [])
        if not isinstance(asked, list) or any(type(x) is not int or x <= 0 for x in asked):
            return {"ok": False, "error": "saving_amounts 는 양의 정수 금액 목록이어야 한다."}
        bad = [x for x in asked if x not in allowed]
        if bad:
            return {"ok": False, "error": f"saving_amounts 는 매달 나가는 이름 없는 출금 금액 중에서만: "
                                          f"{', '.join(f'{x:,}' for x in sorted(allowed)) or '없음'}"}
        known = self._confirm_savings(ctx)
        unconfirmed = set(asked) - set(known)
        if unconfirmed:
            return {"ok": False, "status": "needs_info", "ask_targets": _ask_targets(rows, unconfirmed),
                    "error": "저축이라는 사용자 확인 근거가 없다. ask_user 의 target 을 ask_targets 문구 그대로 써서 "
                             "해당 출금이 저축인지 확인한 뒤 다시 계산하라: " + ", ".join(f"{x:,}원" for x in sorted(unconfirmed))}
        rep_ = monthly_report(rows, ctx.today, sorted(set(asked) | ({*known} & allowed)))
        rep_ = {**rep_, "ask_targets": _ask_targets(rows, allowed - set(known))}   # 아직 용도를 모르는 출금: 물을 문구
        ctx.tools.log.append({"name": "cashflow_report", "args": a,
                              "output": {"status": "ok", "value": rep_, "calc": {"avg": rep_["calc"],
                                         **{m["month"]: m["calc"] for m in rep_["months"]}},
                                         "sources": [], "as_of": ctx.today, "caveats": rep_["caveats"]}})
        return {"ok": True, **rep_}

    def _c_site_links(self, ctx, board: Board, a: dict) -> dict:
        try:
            out = link_sites.links_for(str(a.get("topic", "")))
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        ctx.tools.log.append({"name": "site_links", "args": a, "output": out})
        return {"ok": True, **out}

    def _c_compare_plans(self, ctx, board: Board, a: dict) -> dict:
        if self._plan_search is None:
            return {"ok": False, "error": "요금제 비교가 꺼져 있다. 검색 창의 공식 사이트 링크로만 안내하라."}
        out = self._compare_plans(ctx, board, a)
        if out.get("status") == "needs_info":
            prev = self.memory.get("plan_check") or {}
            self.memory["plan_check"] = {"date": ctx.today, "status": "질문 대기", "tries": prev.get("tries", 0),
                                         "needs": out.get("needs_confirm") or out.get("error", "")[:80]}
        return out

    def _compare_plans(self, ctx, board: Board, a: dict) -> dict:
        charged = self._phone_charge(ctx)
        if not charged:
            return {"ok": False, "error": "거래에서 통신비 반복결제를 찾지 못했다. 요금제 점검을 하지 않는다."}
        usage = {k: a[k] for k in ("activities", "outside", "wifi", "heavy_calls", "tethering", "measured_gb_monthly")
                 if a.get(k) is not None}
        if not (usage.get("measured_gb_monthly") or 0) > 0:            # 실측 0GB 같은 빈 값은 답이 아니다
            usage.pop("measured_gb_monthly", None)
        if not usage.get("activities") and "measured_gb_monthly" not in usage:
            return {"ok": False, "status": "needs_info",
                    "error": "사용 패턴 답이 없다. ask_user 로 밖에서 주로 하는 것·하루 시간·와이파이(또는 통신사 앱 실측 GB)를 "
                             "물은 뒤 그 답으로 다시 불러라. 답을 지어내지 않는다."}
        spec = to_spec(usage)
        if spec["data_gb_min"] <= 0:
            return {"ok": False, "status": "needs_info",
                    "error": "사용 패턴이 없다. ask_user 로 밖에서 주로 하는 것·하루 시간·와이파이(또는 통신사 앱 실측 GB)를 물어라."}
        if a.get("shared") and a.get("reimbursed") is None and not a.get("lines"):
            hint = self._settlement_hint(ctx)
            if hint:
                return {"ok": False, "status": "needs_info", "settlement_candidate": hint,
                        "error": (f"대표결제인데 돌려받는 돈을 모른다. 거래에 정산으로 보이는 입금이 있다: {hint['calc']}. "
                                  "ask_user 로 이 돈이 통신비를 돌려받는 것인지 확인하고, 맞으면 reimbursed="
                                  f"{hint['monthly']} 로 다시 불러라 (아니면 회선 수 lines 를 물어라).")}
        reimbursed = a.get("reimbursed")
        if reimbursed is not None and reimbursed not in self._known(ctx) | self._user_numbers(ctx):
            return {"ok": False, "error": "reimbursed 는 유저가 말한 금액이나 calculate 로 계산한 값이어야 한다."}
        current = {"charged": charged, "reimbursed": reimbursed, "lines": a.get("lines"), "shared": a.get("shared"),
                   "contract_left_months": a.get("contract_left_months")}
        own, _, needed = own_cost(current)
        if own is None:
            return {"ok": False, "status": "needs_info", "needs_confirm": needed,
                    "error": "본인 부담액을 확인한 뒤 다시 비교하라: " + ", ".join(needed)}
        result = self._plan_search(smartchoice.from_spec(spec))
        cmp = compare(current, result, spec)
        cmp = {**cmp, "spec": {"data_gb_min": spec["data_gb_min"], "throttle_mbps_min": spec["throttle_mbps_min"],
                               "assumptions": spec["assumptions"]}, "source": result.get("source")}
        ctx.tools.log.append({"name": "compare_plans", "args": a,
                              "output": {"status": "ok", "value": cmp,
                                         "calc": {"own": cmp["own_cost_calc"],
                                                  **{f"c{i}": c["calc"] for i, c in enumerate(cmp["candidates"])}},
                                         "sources": [result.get("source") or smartchoice.SOURCE],
                                         "as_of": result.get("as_of"), "caveats": result.get("caveats", [])}})
        board.plan_compare = True                       # 응답에 출처 문구를 붙이려고 표시
        self.memory["plan_check"] = {"date": ctx.today, "status": "비교 완료", "result": cmp["status"]}
        return {"ok": True, **{k: cmp[k] for k in ("status", "own_cost", "own_cost_calc", "candidates", "near",
                                                   "needs_confirm", "note", "spec")}}

    def _pre_run(self, ctx: FeedbackCtx) -> dict:
        """공통 전처리 + 결제 임박 (다음 피드백 전에 결제될 반복결제). swarm.py 의 전처리는 그대로 둔다."""
        self._confirm_savings(ctx)
        out = super()._pre_run(ctx)
        rec = next((t["output"].get("value") or {} for t in reversed(ctx.tools.log)
                    if t["name"] == "recurring_payments"), {})
        until = ctx.next_feedback or ctx.today
        due = []
        for x in rec.get("recurring", []) + rec.get("new_since_onboarding", []):
            last = x["charges"][-1]
            nxt = _next_charge(last["date"])
            if ctx.today <= nxt <= until and not any(d["merchant"] == x["merchant"] for d in due):
                due.append({"merchant": x["merchant"], "amount": last["amount"], "next_date": nxt,
                            "calc": f"지난 결제 {last['date']} + 1개월 = {nxt} (다음 피드백 {until} 전)"})
        out["결제 임박"] = sorted(due, key=lambda d: d["next_date"])[:8]
        if ctx.kind != "onboarding" and (sig := self._plan_signal(ctx)):
            out["요금제 점검"] = sig
        if ctx.kind != "onboarding":
            fixed = {x["merchant"] for x in rec.get("recurring", [])}
            review = weekly_review(ctx.tools.view.rows, ctx.today, self.memory.get("active_issues", []), fixed)
            if review["목표 쟁점 흐름"] or review["새 주간 쟁점"] or review["유저 메모"]:
                out["주간 쟁점 분석"] = review
                ctx.tools.log.append({"name": "주간 쟁점 분석", "args": {}, "output": {
                    "status": "ok", "value": review, "calc": {}, "sources": [], "as_of": ctx.today, "caveats": []}})
            need = (out.get("목표") or {}).get("monthly_required")
            for name, fn in (("주간 지출 목표", self._weekly_budget), ("남은 돈 저축", self._month_surplus)):
                if need and (v := fn(ctx, rec, int(need))):
                    out[name] = v
                    ctx.tools.log.append({"name": name, "args": {}, "output": {
                        "status": "ok", "value": v, "calc": {"calc": v["calc"]}, "sources": [], "as_of": ctx.today,
                        "caveats": []}})
            reasons = week_signal(ctx.tools.view.rows, ctx.today, out.get("주간 지출 목표"), review)
            goal_late = (out.get("목표") or {}).get("on_track") is False
            out["말투 단계"] = update_tone(self.memory.setdefault("tone", {}), ctx.today, reasons, goal_late)
        return out

    def _savings(self) -> list[int]:
        return [int(k.split("|")[1]) for k, v in self.memory.get("transfers", {}).items()
                if k.startswith("출금|") and v.get("is_saving") is True and v.get("confirmed_by")]

    def _confirm_savings(self, ctx: FeedbackCtx) -> list[int]:
        """LLM 분류만 있는 저축은 제거하고, 실제 사용자 답의 근거를 이체 메모리에 남긴다."""
        transfers = self.memory.setdefault("transfers", {})
        for key, value in list(transfers.items()):
            if key.startswith("출금|") and value.get("is_saving"):
                proof = value.get("confirmed_by")
                valid = saving_verdicts(ctx.tools.view.rows, [proof]) if proof else {}
                if not valid.get(int(key.split("|")[1]), {}).get("is_saving"):
                    del transfers[key]
        replies = self.memory.get("answered", []) + [dict(q, date=ctx.today) for q in getattr(ctx.tools, "questions", [])]
        for amount, proof in saving_verdicts(ctx.tools.view.rows, replies).items():
            if proof["uncertain"]:
                transfers.pop(f"출금|{amount}", None)      # 모른다는 답은 일반 지출 확정도 아니다. 다음에 확인 가능하게 둔다
                continue
            transfers[f"출금|{amount}"] = {"purpose": "사용자 확인 저축" if proof["is_saving"] else "사용자 확인 일반 출금",
                                          "is_saving": proof["is_saving"], "evidence": proof["answer"],
                                          "confirmed_by": proof}
        return self._savings()

    def _apply_understanding(self, out: dict, ref: str | None = None) -> None:
        proofs = {k: v["confirmed_by"] for k, v in self.memory.get("transfers", {}).items() if v.get("confirmed_by")}
        super()._apply_understanding(out, ref)
        for key, proof in proofs.items():
            if self.memory["transfers"].get(key, {}).get("is_saving") is proof["is_saving"]:
                self.memory["transfers"][key]["confirmed_by"] = proof

    @staticmethod
    def _variable(rows: list[dict], fixed: set[str], start: str, end: str) -> int:
        """[start, end) 기간의 변동 지출 (지출 행 중 반복결제 가맹점 제외, 환불은 뺌)."""
        return sum(-int(r["금액"]) for r in rows
                   if r["타입"] == "지출" and start <= r["날짜"] < end and r["내용"] not in fixed)

    def _weekly_budget(self, ctx: FeedbackCtx, rec: dict, need: int) -> dict | None:
        """이번 주 쓸 수 있는 돈 = (월 평균 변동 지출 − 목표까지 모자란 월 금액) × 7 / 30. 지난 7일 변동 지출과 비교."""
        rows = ctx.tools.view.rows
        rep_ = monthly_report(rows, ctx.today, self._savings())
        if not rep_["months"] or rep_["monthly_leftover"] is None:
            return None
        fixed = {x["merchant"] for x in rec.get("recurring", [])}
        months = [m["month"] for m in rep_["months"]]
        var_avg = round(sum(self._variable(rows, fixed, f"{m}-01", f"{m}-32") for m in months) / len(months))
        gap = max(0, need - rep_["monthly_leftover"])
        week = max(0, round((var_avg - gap) * 7 / DAYS_PER_MONTH / 100) * 100)
        start = (dt.date.fromisoformat(ctx.today) - dt.timedelta(days=7)).isoformat()
        spent = self._variable(rows, fixed, start, ctx.today)
        return {"이번 주 목표": week, "지난 7일 변동 지출": spent, "남거나 넘은 돈": week - spent,
                "calc": (f"(월 평균 변동 지출 {var_avg:,} − 목표까지 모자란 월 금액 max(0, 필요 {need:,} − 남는 돈 "
                         f"{rep_['monthly_leftover']:,}) = {gap:,}) × 7 ÷ {DAYS_PER_MONTH} ≈ {week:,} (100원 단위). "
                         f"지난 7일({start}~) 변동 지출 {spent:,}")}

    def _month_surplus(self, ctx: FeedbackCtx, rec: dict, need: int) -> dict | None:
        """월말: 이번 달 남는 돈이 필요 월 저축보다 많으면 그 차이 (더 모을 수 있는 돈). 없으면 None."""
        if ctx.kind != "monthly":
            return None
        d = dt.date.fromisoformat(ctx.today)
        nxt = (d.replace(day=28) + dt.timedelta(days=4)).replace(day=1).isoformat()
        rep_ = monthly_report(ctx.tools.view.rows, nxt, self._savings())
        cur = next((m for m in rep_["months"] if m["month"] == ctx.today[:7]), None)
        if not cur or cur["leftover"] - need <= 0:
            return None
        extra = cur["leftover"] - need
        return {"이번 달 남는 돈": cur["leftover"], "필요 월 저축": need, "더 모을 수 있는 돈": extra,
                "calc": f"{cur['calc']} − 필요 월 저축 {need:,} = {extra:,}"}

    def _plan_signal(self, ctx: FeedbackCtx) -> dict | None:
        """통신비 반복결제가 있고 최근 PLAN_CHECK_DAYS 안에 점검·권유하지 않았으면 점검 후보로 올린다."""
        if self._plan_search is None:
            return None
        charged = self._phone_charge(ctx)
        if not charged:
            return None
        last = self.memory.get("plan_check")
        waiting = last and last.get("status") in ("권유", "질문 대기")     # 아직 비교를 못 했다: 쿨다운을 걸지 않는다
        if last and not waiting and                 (dt.date.fromisoformat(ctx.today) - dt.date.fromisoformat(last["date"])).days < PLAN_CHECK_DAYS:
            return None
        return {"통신비": charged, "마지막 점검": last["date"] if last else None,
                "할 일": "ask_user 로 사용 패턴(밖에서 하는 일·하루 시간·와이파이)과 가족결합·대표결제 여부를 묻고 compare_plans"}

    def _c_propose_action(self, ctx, board: Board, a: dict) -> dict:
        if ctx.kind == "onboarding":                # 가입 주: 결제 임박 해지만 (습관 제안은 다음 주부터)
            due = [d["merchant"] for d in board.precomputed.get("결제 임박", [])]
            if a.get("action") != "해지" or not any(_same_target(str(a.get("target", "")), m) for m in due):
                return {"ok": False, "error": "가입 피드백에서는 '결제 임박' 반복결제의 해지만 제안할 수 있다 "
                                              f"(결제 임박: {', '.join(due) or '없음'}). 습관 제안은 다음 주부터."}
        return super()._c_propose_action(ctx, board, a)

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
            val = {**val, "message": link_sites.strip_unknown_urls(str(val.get("message", "")))} if val.get("message") else val
            v = ctx.verify(val)
            if v.get("ok"):
                return val
            if retries >= self.max_retries:
                return self._safe_finish(ctx, val, v, meta)
            retries += 1
            meta["retries"] += 1
            bad = v.get("bad", [])
            where = [f"제안 {i}" for i, s in enumerate(val.get("suggestions", []))
                     if any(b in str(s.get("text", "")).replace(",", "") for b in bad)]
            note = HandoffNote(from_agent="harness", to_agent=role, focus=where,
                               reason=(f"도구 결과에 없는 숫자가 있다: {', '.join(bad)}. 메시지면 빼거나 도구 결과로 바꾸고, "
                                       "제안 문장이면 edit_suggestion_text 로 고친 뒤 다시 respond_to_user."))

    @staticmethod
    def _safe_finish(ctx: FeedbackCtx, val: dict, v: dict, meta: dict) -> dict:
        """재시도 뒤에도 숫자 검증에 실패하면 그대로 내보내지 않는다: 걸린 숫자가 든 제안은 빼고, 메시지는 고정 문구로.
        보고서·목표안은 코드 검산을 거친 것이라 남긴다. 그래도 실패하면 제안을 모두 빼고 보고서·목표안도 내리지 않는다."""
        bad = [str(b) for b in v.get("bad", [])]
        hit = lambda t: any(b in str(t or "").replace(",", "") for b in bad)
        kept = [s for s in val.get("suggestions", []) if not hit(s.get("text"))]
        out = {**val, "suggestions": kept, "message": val.get("message") if not hit(val.get("message")) else SAFE_MESSAGE}
        step = "제안·메시지에서 걸린 숫자 제거"
        if not ctx.verify(out).get("ok"):
            out = {**out, "suggestions": [], "message": SAFE_MESSAGE}
            step = "제안 모두 제외, 고정 문구"
            if not ctx.verify(out).get("ok"):
                out = {k: x for k, x in out.items() if k not in ("report", "goal_proposal")}
                step = "제안·보고서·목표안 제외, 고정 문구"
        meta["safe_finish"] = {"bad": bad, "dropped_suggestions": len(val.get("suggestions", [])) - len(out["suggestions"]),
                               "step": step}
        return out

    # ---------------------------------------------------------------- 한 사람의 차례 (바통 없음)
    def _turn(self, role: str, ctx: FeedbackCtx, board: Board, note, meta: dict, nudged: set[str]):
        control = DUO_CONTROL[role]
        specs = [s for s in ctx.tools.specs() if s["name"] in DUO_DOMAIN]
        specs += [{"name": n, **(CONTROL_SPECS.get(n) or DUO_SPECS[n])} for n in control]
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
                            if getattr(board, "plan_compare", False) and smartchoice.ATTRIBUTION not in r["out"]["message"]:
                                r["out"]["message"] = f'{r["out"]["message"]}\n{smartchoice.ATTRIBUTION}'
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
        if (why := self._due_left(board, nudged, ctx.kind == "onboarding")):
            return {"ok": False, "error": why}
        if (why := self._plan_left(ctx, board, nudged)):
            return {"ok": False, "error": why}
        if not board.proposals:
            return None
        if ctx.kind == "onboarding":                # 가입: 목표 검산(check_goal)이 제안 절감까지 본다
            board.review = board.review or {"ok": True, "auto": True, "reason": "가입: 결제 임박 해지만"}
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

    def _plan_left(self, ctx: FeedbackCtx, board: Board, nudged: set[str]) -> str | None:
        """요금제 점검 후보인데 이번에 compare_plans 를 안 했으면 한 번 되돌린다. 되돌린 것도 권유로 기록한다 (반복 방지)."""
        sig = board.precomputed.get("요금제 점검")
        if not sig or "plan" in nudged or getattr(board, "plan_compare", False):
            return None
        nudged.add("plan")
        last = self.memory.get("plan_check") or {}
        tries = (last.get("tries", 0) if last.get("status") in ("권유", "질문 대기") else 0) + 1
        # 권유만 반복되고 비교가 안 되면 유저가 원하지 않는 것으로 보고 보류 (8주 쿨다운)
        self.memory["plan_check"] = {"date": ctx.today, "status": "보류" if tries >= PLAN_NUDGE_MAX else "권유",
                                     "tries": tries}
        return ("요금제 점검 후보다 (통신비 반복결제, 아직 비교 안 함). 질문 한도가 남았으면 ask_user 로 사용 패턴과 "
                "가족결합·대표결제 여부를 묻고 compare_plans 를 불러라. 질문 한도가 없거나 이번 주에 맞지 않으면 그대로 "
                "다시 respond_to_user (다음 점검에서 다시 권한다).")

    def _due_left(self, board: Board, nudged: set[str], onboarding: bool = False) -> str | None:
        """결제 임박인데 아직 제안·수락·보호가 아닌 것이 있으면 한 번 되돌린다.
        주간·월간은 쟁점으로 올라온 것만, 가입 때는 쟁점이 아니어도 (첫 피드백에서 놓치면 결제가 바로 나간다, P1 무비온 12/3)."""
        if "due" in nudged:
            return None
        live = [str(i.get("target", "")) for i in board.issues.values() if i.get("status") != "해결"]
        left = [d for d in board.precomputed.get("결제 임박", [])
                if (onboarding or any(_same_target(d["merchant"], t) for t in live))
                and not any(_same_target(d["merchant"], str(p.get("target", ""))) for p in board.proposals)
                and not self._blocked(d["merchant"], "해지")]
        if not left:
            return None
        nudged.add("due")
        items = ", ".join(f"{d['merchant']} {d['next_date']}" for d in left[:4])
        return (f"결제 임박: {items}. 유저가 안 쓴다고 했거나 원치 않은 결제면 결제일 전에 해지를 제안하라. "
                "쓰는지 모르면 질문 한도 안에서 ask_user 로 확인하라. 계속 쓰는 것이면 그대로 다시 respond_to_user.")
