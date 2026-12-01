"""지금 통신비 vs 스마트초이스 3사 요금제 → 월 절감액 (숫자는 모두 이 모듈이 계산한다).

설계: docs/architecture/external-info-pipeline.md ⑥. 지킬 것: docs/06 (가격 출처 public_api, 화면에 출처 문구).
- 지금 비용은 **본인 몫**으로 비교한다. 가족결합을 대표결제하고 돈을 돌려받으면 (P1: 132,000원, 4회선, 3명이 1/4씩)
  돌려받는 돈을 뺀다. 본인 몫을 모르면 절감액을 확정하지 않고 status=needs_info 로 돌려준다.
- 결합 할인 해제·위약금·나이 조건은 이 API로 알 수 없다 → needs_confirm 에 적고, 절감액은 '조건부'다.
- 조건(plan_spec)을 채우는 요금제만 후보다. 다 쓴 뒤 속도만 모자란 요금제는 near(가까운 후보)로 따로 이유를 붙인다.
- 알뜰폰은 비교하지 않는다 (API에 없음). 결과에 링크 안내 문구를 붙이고, 링크는 gpt_search 검색 창이 보여 준다.
"""
from __future__ import annotations

from typing import Literal, TypedDict

from .smartchoice import ATTRIBUTION, Plan, PlanResult, data_ok, meets

MAX_CANDIDATES = 3
MAX_NEAR = 2
MIN_SAVING = 3000       # 이보다 적게 아끼면 바꿀 이유가 약하다고 본다 (원/월, 실험용 초기값)


class CurrentCost(TypedDict, total=False):
    charged: int                # 이번 달 통신비 결제액 (반복결제에서, 원)
    reimbursed: int | None      # 가족·지인에게 돌려받는 월 금액 (정산 입금 합계 또는 유저 답)
    lines: int | None           # 대표결제 회선 수 (유저 답). 회선 수만으로 본인 몫을 추정하지 않는다
    shared: bool | None         # 대표결제·결합인지 (None = 모름)
    contract_left_months: int | None   # 남은 약정 (모르면 None)


class Candidate(TypedDict):
    carrier: str
    name: str
    monthly_price: int
    saving_monthly: int
    calc: str
    data_text: str
    age_limited: bool


class Comparison(TypedDict):
    status: Literal["saving", "current_cheaper", "no_match", "needs_info", "error"]
    own_cost: int | None
    own_cost_calc: str
    candidates: list[Candidate]
    near: list[dict]
    needs_confirm: list[str]
    attribution: str
    as_of: str | None
    note: str


MVNO_NOTE = "알뜰폰 요금제는 비교에 없다. 검색 창의 알뜰폰허브·알뜰폰 사이트 링크에서 확인"
ZERO_OWN_NOTE = "본인 몫이 0원이라 요금제를 바꿔도 줄일 돈이 없다."     # 결제액을 전부 돌려받는 경우. 모르는 값이 아니라 확인된 0원이다


def own_cost(c: CurrentCost) -> tuple[int | None, str, list[str]]:
    """본인 몫 월 통신비. (금액 | None, 계산식, 확인할 것)."""
    charged = c.get("charged")
    if type(charged) is not int or charged <= 0:
        return None, "통신비 결제액을 모른다", ["이번 달 통신비 결제액"]
    reimbursed = c.get("reimbursed")
    if reimbursed is not None:
        if type(reimbursed) is not int or not 0 <= reimbursed <= charged:
            return None, "돌려받는 금액을 확인해야 한다", ["돌려받는 월 금액 (0 이상, 결제액 이하)"]
        own = charged - reimbursed
        return own, f"결제 {charged:,} − 돌려받는 돈 {reimbursed:,} = 본인 몫 {own:,}", []
    if c.get("shared") is False and c.get("lines") in (None, 1):
        return charged, f"본인 혼자 결제 {charged:,}", []
    if c.get("shared") is True or (isinstance(c.get("lines"), int) and c["lines"] > 1):
        return None, f"결제 {charged:,} 는 대표결제라 본인 몫을 모른다", ["실제로 돌려받는 월 금액"]
    return None, "가족결합·대표결제 여부를 모른다", ["가족결합·대표결제인지, 실제로 돌려받는 월 금액"]


def compare(current: CurrentCost, result: PlanResult, spec: dict) -> Comparison:
    """지금 비용과 API 결과를 조건(spec)으로 비교한다. 화면에는 attribution 을 반드시 함께 보여 준다."""
    base = {"attribution": ATTRIBUTION, "as_of": result.get("as_of"), "note": MVNO_NOTE}
    own, calc, confirm = own_cost(current)
    confirm = confirm + _switch_checks(current)
    if result.get("status") != "ok":
        return {"status": "error", "own_cost": own, "own_cost_calc": calc, "candidates": [], "near": [],
                "needs_confirm": confirm, **base, "note": f"요금제 비교 실패: {result.get('error')}. {MVNO_NOTE}"}
    priced = [p for p in result["plans"] if p["monthly_price"]]
    ok = sorted((p for p in priced if meets(p, spec)), key=lambda p: p["monthly_price"])
    near = [_near(p, spec) for p in sorted(priced, key=lambda p: p["monthly_price"]) if not meets(p, spec)
            and _data_ok(p, spec)][:MAX_NEAR]
    if any(p["age_limited"] for p in ok):
        confirm.append("청년·Y 등 나이 조건 요금제의 가입 가능 나이")
    if own is None:
        return {"status": "needs_info", "own_cost": None, "own_cost_calc": calc, "candidates": [], "near": near,
                "needs_confirm": confirm, **base}
    if own == 0:
        base["note"] = f"{ZERO_OWN_NOTE} {MVNO_NOTE}"
    if not ok:
        return {"status": "no_match", "own_cost": own, "own_cost_calc": calc, "candidates": [], "near": near,
                "needs_confirm": confirm, **base}
    cands: list[Candidate] = []
    for p in ok:
        saving = own - p["monthly_price"]
        if saving < MIN_SAVING:
            continue
        cands.append({"carrier": p["carrier"], "name": p["name"], "monthly_price": p["monthly_price"],
                      "saving_monthly": saving,
                      "calc": f"본인 몫 {own:,} − {p['carrier']} {p['name']} {p['monthly_price']:,} = 월 {saving:,}",
                      "data_text": p["data_text"], "age_limited": p["age_limited"]})
    status = "saving" if cands else "current_cheaper"
    return {"status": status, "own_cost": own, "own_cost_calc": calc, "candidates": cands[:MAX_CANDIDATES],
            "near": near, "needs_confirm": confirm, **base}


def _switch_checks(c: CurrentCost) -> list[str]:
    out = []
    left = c.get("contract_left_months")
    if left is None:
        out.append("남은 약정과 위약금")
    elif left > 0:
        out.append(f"남은 약정 {left}개월의 위약금")
    if c.get("shared") is not False:
        out.append("결합 할인이 깨지면 가족 요금이 오르는지")
    return out


def _data_ok(p: Plan, spec: dict) -> bool:
    return data_ok(p, spec.get("data_gb_min"))                    # 제공량을 모르는 요금제는 가까운 후보도 아니다


def _near(p: Plan, spec: dict) -> dict:
    need = spec.get("throttle_mbps_min") or 0
    have = (p["throttle_kbps"] or 0) / 1000
    return {"carrier": p["carrier"], "name": p["name"], "monthly_price": p["monthly_price"], "data_text": p["data_text"],
            "why": f"다 쓴 뒤 속도 {have:g}Mbps < 필요 {need:g}Mbps (데이터를 다 쓰면 영상이 끊길 수 있다)"}
