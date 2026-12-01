"""스마트초이스 클라이언트. 실제 API 는 부르지 않는다 (응답 저장 금지 → 직접 만든 가짜 XML)."""
import urllib.error

from spending_agent.search import smartchoice as sc
from spending_agent.search.plan_spec import to_spec


def _item(tel, price, name, data, rn, voice="유무선 기본", sms="기본제공"):
    return (f"<item><v_tel>{tel}</v_tel><v_plan_price>{price}</v_plan_price><v_dis_price>0</v_dis_price>"
            f"<v_plan_over>null</v_plan_over><v_add_name>    {price:,}원</v_add_name><v_plan_name>{name}</v_plan_name>"
            f"<v_plan_display_voice>{voice}</v_plan_display_voice><v_plan_display_data>{data}</v_plan_display_data>"
            f"<v_plan_display_sms>{sms}</v_plan_display_sms><rn>{rn}</rn></item>")


FAKE = ('<?xml version="1.0" encoding="UTF-8"?><root><result_code>100</result_code>'
        "<result_date>2026-11-30 12:00:00</result_date><result_count>4</result_count><items>"
        + _item("가사", 47000, "가짜플랜 15", "15GB + 400kbps 속도제어", 1)
        + _item("나사", 37000, "가짜플랜 8 청년", "8GB + 400kbps 속도제어", 2)
        + _item("다사", 55000, "가짜플랜 26", "26GB + 1Mbps 속도제어", 3)
        + _item("가사", 69000, "가짜 무제한", "무제한", 3)
        + "</items></root>")


def test_params_mapping_and_validation():
    p = sc.to_params({"voice_min": 200, "data_mb": 10240, "sms": None, "age_group": "성인", "network": "5G",
                      "contract_months": 24})
    assert p == {"voice": 200, "data": 10240, "sms": 999999, "age": 20, "type": 6, "dis": 24}
    for bad in ({"age_group": "27세"}, {"network": "4G"}, {"contract_months": 6}, {"data_mb": -1}):
        try:
            sc.to_params(bad)
        except ValueError:
            continue
        raise AssertionError(bad)


def test_from_spec_converts_gb_and_unlimited():
    q = sc.from_spec({"data_gb_min": 12, "unlimited_calls": True})
    assert q["data_mb"] == 12 * 1024 and q["voice_min"] is None
    assert sc.from_spec({"data_gb_min": 150})["data_mb"] is None           # 100GB 이상은 데이터 무제한


def test_parse_data_text():
    assert sc.parse_data("15GB + 400kbps 속도제어") == (15.0, 400)
    assert sc.parse_data("26GB + 1Mbps 속도제어") == (26.0, 1000)
    assert sc.parse_data("무제한") == (None, None)
    assert sc.parse_data("기본 10GB + 추가 2GB") == (12.0, None)
    assert sc.parse_data("매일 2GB + 3Mbps")[0] == 60.0                     # 하루 제공형 → 월


def test_parse_fake_response():
    r = sc.parse(FAKE)
    assert r["status"] == "ok" and r["count"] == 4 and r["as_of"] == "2026-11-30 12:00:00"
    first = r["plans"][0]
    assert first["monthly_price"] == 47000 and first["rank"] == "으뜸" and first["data_gb"] == 15.0
    assert r["plans"][1]["age_limited"] and not first["age_limited"]
    assert any("나이" in c for c in r["caveats"]) and r["attribution"].startswith("[자료 출처: 스마트초이스")


def test_matching_refilters_by_spec_and_sorts_by_price():
    r = sc.parse(FAKE)
    spec = {"data_gb_min": 10, "throttle_mbps_min": None}
    assert [p["name"] for p in sc.matching(r, spec)] == ["가짜플랜 15", "가짜플랜 26", "가짜 무제한"]  # 8GB 알뜰은 빠짐
    spec_video = {"data_gb_min": 10, "throttle_mbps_min": 1}                 # 다 써도 1Mbps 이상
    assert [p["name"] for p in sc.matching(r, spec_video)] == ["가짜플랜 26", "가짜 무제한"]


def test_matching_with_real_plan_spec():
    spec = to_spec({"activities": ["sns_web"], "outside": "1h", "wifi": "half"})
    assert all(p["data_gb"] is None or p["data_gb"] >= spec["data_gb_min"] for p in sc.matching(sc.parse(FAKE), spec))


def test_error_codes_and_bad_xml():
    for code, word in (("001", "인증키"), ("002", "10,000"), ("099", "오류")):
        r = sc.parse(f"<root><result_code>{code}</result_code></root>")
        assert r["status"] == "error" and word in r["error"] and r["plans"] == []
    assert sc.parse("not xml")["status"] == "error"


def test_search_uses_fetch_and_never_leaks_key():
    seen = {}

    def fake_fetch(url, timeout):
        seen["url"] = url
        return FAKE.encode("utf-8")

    r = sc.search({"data_mb": 10240}, key="SECRET-KEY", fetch=fake_fetch)
    assert r["status"] == "ok" and seen["url"].startswith(sc.URL) and "data=10240" in seen["url"]
    assert "SECRET-KEY" not in str(r)

    def broken(url, timeout):
        raise urllib.error.URLError(f"failed {url}")
    r = sc.search({}, key="SECRET-KEY", fetch=broken)
    assert r["status"] == "error" and "SECRET-KEY" not in str(r)


def test_missing_key_is_error_not_exception(monkeypatch):
    monkeypatch.delenv("SMART_CHOICE_API_KEY", raising=False)
    monkeypatch.setattr(sc.config, "get", lambda *a, **k: None)
    assert "SMART_CHOICE_API_KEY" in sc.search({})["error"]


# ---------------------------------------------------------------- 누락값은 요구량을 채운다고 보지 않는다 (코덱스 점검 D1a)
MISSING = ('<?xml version="1.0" encoding="UTF-8"?><root><result_code>100</result_code>'
           "<result_date>2026-12-01 12:00:00</result_date><result_count>4</result_count><items>"
           + _item("가사", 47000, "가짜플랜 15", "15GB + 400kbps 속도제어", 1)
           + _item("나사", 30000, "가짜 빈값", "", 2)
           + _item("다사", 31000, "가짜 별도문의", "별도 문의", 2)
           + _item("라사", 69000, "가짜 무제한", "무제한", 3)
           + "</items></root>")


def test_data_kind_separates_limited_unlimited_and_unknown():
    kinds = {p["name"]: p["data_kind"] for p in sc.parse(MISSING)["plans"]}
    assert kinds == {"가짜플랜 15": "제한", "가짜 빈값": "모름", "가짜 별도문의": "모름", "가짜 무제한": "무제한"}
    assert sc.parse_data("") == (None, None) and sc.parse_data("무제한") == (None, None)      # 읽는 값은 그대로, 뜻은 data_kind 로 가른다


def test_unknown_data_never_meets_a_data_requirement():
    r = sc.parse(MISSING)
    names = [p["name"] for p in sc.matching(r, {"data_gb_min": 10, "throttle_mbps_min": None})]
    assert names == ["가짜플랜 15", "가짜 무제한"]                       # 값이 싼 빈값·별도문의 요금제가 앞서 나오면 안 된다
    assert sc.matching(r, {"data_gb_min": None, "throttle_mbps_min": 1}) == [p for p in r["plans"] if p["name"] == "가짜 무제한"]


def test_unknown_data_is_reported_as_a_caveat():
    assert any("읽지 못한" in c for c in sc.parse(MISSING)["caveats"])
    assert not any("읽지 못한" in c for c in sc.parse(FAKE)["caveats"])


def test_plans_without_data_kind_keep_the_old_meaning():
    old = {"data_gb": None, "throttle_kbps": None}
    assert sc.data_ok(old, 100) is True                                     # 옛 방식으로 만든 값: None = 무제한


# ---------------------------------------------------------------- 인증키는 HTTPS 로만 보낸다 (D1b)
def test_key_goes_out_only_over_https(monkeypatch):
    sent = []
    sc.search({}, key="가짜키", fetch=lambda url, timeout: (sent.append(url), FAKE.encode())[1])
    assert sent and sent[0].startswith("https://")
    sent.clear()
    monkeypatch.setattr(sc, "URL", "http://api.example.invalid/api/openAPI.xml")
    out = sc.search({}, key="가짜키", fetch=lambda url, timeout: (sent.append(url), FAKE.encode())[1])
    assert out["status"] == "error" and sent == []                         # 네트워크 호출 자체가 일어나지 않는다
    assert "가짜키" not in str(out)


def test_limited_without_a_value_is_unknown_not_a_crash():
    hand_made = {"data_kind": "제한", "data_gb": None, "throttle_kbps": 1000}      # 손으로 만든 앞뒤가 맞지 않는 값
    assert sc.data_ok(hand_made, 10) is False
    assert sc.meets(hand_made, {"data_gb_min": 10, "throttle_mbps_min": None}) is False
    assert sc.meets(hand_made, {"data_gb_min": None, "throttle_mbps_min": 1}) is False      # 모름은 속도 조건도 채운다고 보지 않는다


def test_https_check_looks_at_the_url_that_will_be_sent():
    assert sc._https_only("https://api.example.invalid/x?authkey=가짜키") is None
    why = sc._https_only("http://api.example.invalid/x?authkey=가짜키")
    assert why and "가짜키" not in why                                           # 이유 문구에 주소(키)가 없다
    assert sc._https_only("ftp://api.example.invalid/x") is not None
