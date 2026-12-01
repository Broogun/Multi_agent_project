from test_smartchoice import FAKE, MISSING

from spending_agent.search import smartchoice as sc
from spending_agent.search.compare_plans import compare, own_cost

RESULT = sc.parse(FAKE)            # 가짜플랜 15 (47,000·15GB·400kbps), 8 청년 (37,000·8GB), 26 (55,000·26GB·1Mbps), 무제한 69,000
SPEC_10 = {"data_gb_min": 10, "throttle_mbps_min": None}


def test_p1_family_bundle_compares_own_share_not_card_charge():
    # P1: 가족결합 4회선 132,000원을 대표결제, 3명이 33,000원씩 돌려준다 → 본인 몫 33,000원
    c = compare({"charged": 132000, "reimbursed": 99000, "shared": True, "contract_left_months": 0}, RESULT, SPEC_10)
    assert c["own_cost"] == 33000 and "132,000 − 돌려받는 돈 99,000" in c["own_cost_calc"]
    assert c["status"] == "current_cheaper" and c["candidates"] == []          # 3사 요금제가 더 비싸다
    assert any("결합 할인" in x for x in c["needs_confirm"])
    assert c["attribution"].startswith("[자료 출처: 스마트초이스") and "알뜰폰" in c["note"]


def test_solo_user_saving_is_calculated_with_formula():
    c = compare({"charged": 69000, "shared": False, "contract_left_months": 0}, RESULT, SPEC_10)
    assert c["status"] == "saving"
    first = c["candidates"][0]
    assert first["name"] == "가짜플랜 15" and first["saving_monthly"] == 22000
    assert first["calc"] == "본인 몫 69,000 − 가사 가짜플랜 15 47,000 = 월 22,000"
    assert all(x["name"] != "가짜플랜 8 청년" for x in c["candidates"])         # 8GB 는 조건 미달


def test_shared_without_amount_needs_info_even_with_lines():
    c = compare({"charged": 132000, "shared": True}, RESULT, SPEC_10)
    assert c["status"] == "needs_info" and c["own_cost"] is None
    assert own_cost({"charged": 132000, "lines": 4})[0] is None


def test_throttle_shortfall_goes_to_near_with_reason():
    c = compare({"charged": 80000, "shared": False, "contract_left_months": 0}, RESULT,
                {"data_gb_min": 10, "throttle_mbps_min": 3})
    assert [x["name"] for x in c["candidates"]] == ["가짜 무제한"]              # 무제한은 속도 하한을 안 따진다
    assert [x["name"] for x in c["near"]] == ["가짜플랜 15", "가짜플랜 26"]
    assert "0.4Mbps < 필요 3Mbps" in c["near"][0]["why"]


def test_api_error_is_passed_through_with_links_note():
    c = compare({"charged": 50000, "shared": False}, sc.parse("<root><result_code>002</result_code></root>"), SPEC_10)
    assert c["status"] == "error" and "10,000" in c["note"] and "알뜰폰" in c["note"]


def test_small_saving_is_not_a_candidate():
    c = compare({"charged": 49000, "shared": False, "contract_left_months": 0}, RESULT, SPEC_10)
    assert c["status"] == "current_cheaper"                                    # 2,000원 차이는 후보 아님


def test_plan_with_unknown_data_is_not_a_candidate_nor_near():
    c = compare({"charged": 90000, "shared": False, "contract_left_months": 0}, sc.parse(MISSING), SPEC_10)
    names = [x["name"] for x in c["candidates"]] + [x["name"] for x in c.get("near", [])]
    assert "가짜 빈값" not in names and "가짜 별도문의" not in names          # 값이 비어 가장 싸 보여도 제안하지 않는다
    assert any(x["name"] == "가짜플랜 15" for x in c["candidates"])


# ---------------------------------------------------------------- 돌려받는 돈이 결제액과 같거나 넘을 때 (코드 리뷰 지적 확인)
def test_full_reimbursement_is_a_known_zero_and_says_why_nothing_can_be_saved():
    c = compare({"charged": 132000, "reimbursed": 132000, "shared": True, "contract_left_months": 0}, RESULT, SPEC_10)
    assert c["own_cost"] == 0 and c["status"] == "current_cheaper" and c["candidates"] == []
    assert "본인 몫이 0원" in c["note"] and "알뜰폰" in c["note"]                    # 이유를 말하고 기존 안내도 그대로


def test_the_zero_note_only_appears_when_own_cost_is_actually_zero():
    partly = compare({"charged": 132000, "reimbursed": 99000, "shared": True, "contract_left_months": 0}, RESULT, SPEC_10)
    assert "본인 몫이 0원" not in partly["note"]
    unknown = compare({"charged": 132000, "shared": True}, RESULT, SPEC_10)
    assert unknown["status"] == "needs_info" and "본인 몫이 0원" not in unknown["note"]


def test_own_cost_is_never_negative_and_a_saving_never_exceeds_it():
    for reimbursed in [*range(-3, 132010, 997), 131999, 132000, 132001, 200000]:
        c = compare({"charged": 132000, "reimbursed": reimbursed, "shared": True, "contract_left_months": 0}, RESULT, SPEC_10)
        assert c["own_cost"] is None or 0 <= c["own_cost"] <= 132000, reimbursed
        assert all(x["saving_monthly"] <= (c["own_cost"] or 0) for x in c["candidates"]), reimbursed
        if reimbursed > 132000 or reimbursed < 0:
            assert c["status"] == "needs_info" and c["candidates"] == [], reimbursed        # 결제액을 넘는 값은 받지 않는다
