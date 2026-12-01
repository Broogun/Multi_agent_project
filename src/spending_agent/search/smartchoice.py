"""스마트초이스 요금제 추천 open API 클라이언트 (3사 요금제, 공식 출처 T1).

설계: docs/architecture/external-info-pipeline.md. 지킬 것: docs/06 (계산에 쓰는 가격 출처 `public_api`).
- 키는 .env 의 SMART_CHOICE_API_KEY 에서만 읽는다. 키를 로그·오류 메시지·결과에 넣지 않는다.
- 응답은 저장하지 않는다 (약관에 저장·캐싱 허용이 명시되어 있지 않다. 문의 전까지 매번 호출).
- 결과를 보여 주는 화면에는 ATTRIBUTION 문구를 반드시 붙인다 (API 이용 조건).
- 알뜰폰 요금제는 이 API에 없다 (SKT·KT·LGU+ 만). 알뜰폰은 검색 창 링크(gpt_search)로 보여 준다.

API (261130 실제 호출로 확인, 문서와 다른 점은 ⚠️):
- 주소 https://api.smartchoice.or.kr/api/openAPI.xml  ⚠️ 문서의 /openAPI.xml 은 404
  (261201: 키 없이 연결해 HTTPS 인증서 검증과 같은 XML 형식(result_code)을 확인했다. 실제 키로 부른 결과는 이 시점에 다시 확인하지 않았다.
   키를 쿼리에 실어 보내는 것이 이 API의 방식이라 HTTP가 아닌 주소로만 보낸다)
- 입력 (모두 필수): authkey, voice(분), data(MB), sms(건), age(20 성인·18 청소년·65 실버), type(2 3G·3 LTE·6 5G),
  dis(약정 0·12·24개월). 무제한은 999999.
- 응답 XML  ⚠️ 이름이 문서와 다르다: root/{result_code, result_date, result_count, items/item/{v_tel, v_plan_price,
  v_dis_price, v_plan_over, v_add_name, v_plan_name, v_plan_display_voice, v_plan_display_data, v_plan_display_sms, rn}}
- result_code: 100 성공, 001 인증키 없음, 002 하루 10,000회 초과, 099 그 외 오류
- rn: 1 으뜸, 2 알뜰, 3 넉넉. ⚠️ 알뜰 추천은 요청량보다 데이터가 적을 수 있다 → meets() 로 다시 거른다
- ⚠️ 성인(20)으로 요청해도 청년 요금제(청년·Y덤·유쓰 등)가 섞인다 → age_limited 표시
"""
from __future__ import annotations

import re
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable
from typing import Literal, TypedDict

from .. import config
from .plan_spec import UNLIMITED_FROM_GB

URL = "https://api.smartchoice.or.kr/api/openAPI.xml"
ATTRIBUTION = "[자료 출처: 스마트초이스(http://www.smartchoice.or.kr)]"
SOURCE = {"id": "SMARTCHOICE_API", "name": "스마트초이스 요금제 추천 open API", "type": "public_api",
          "url": "http://www.smartchoice.or.kr"}
UNLIMITED = 999999
TIMEOUT = 10
MB_PER_GB = 1024

AGE = {"성인": 20, "청소년": 18, "실버": 65}
NETWORK = {"3G": 2, "LTE": 3, "5G": 6}
CONTRACT = (0, 12, 24)
RANK = {"1": "으뜸", "2": "알뜰", "3": "넉넉"}
ERRORS = {"001": "인증키가 없거나 틀렸다", "002": "하루 호출 한도(10,000회)를 넘었다", "099": "스마트초이스 쪽 오류"}
LIMITED, UNLIMITED_DATA, UNKNOWN_DATA = "제한", "무제한", "모름"
AGE_LIMITED = re.compile(r"청년|청소년|유쓰|Y덤|\bY\b|0청년|시니어|실버|어르신|키즈|주니어")


class PlanQuery(TypedDict, total=False):
    voice_min: int          # 월 통화 (분). None 이면 무제한
    data_mb: int            # 월 데이터 (MB). None 이면 무제한
    sms: int                # 월 문자 (건). None 이면 무제한
    age_group: str          # 성인 | 청소년 | 실버 (나이 숫자는 받지 않는다)
    network: str            # 3G | LTE | 5G
    contract_months: int    # 0 | 12 | 24


class Plan(TypedDict):
    carrier: str
    name: str
    monthly_price: int | None       # 원 (v_plan_price)
    contract_discount: int | None   # 원 (v_dis_price)
    rank: str                       # 으뜸 | 알뜰 | 넉넉
    data_gb: float | None           # None 이면 무제한이거나 모름. 구분은 data_kind 로 한다
    data_kind: str                  # 제한 | 무제한 | 모름 (모름은 요구량을 채운다고 보지 않는다)
    throttle_kbps: int | None       # 다 쓴 뒤 속도. 없으면 None
    data_text: str
    voice_text: str
    sms_text: str
    age_limited: bool               # 나이 조건이 있어 보이는 요금제 (가입 조건 확인 필요)


class PlanResult(TypedDict):
    status: Literal["ok", "error"]
    plans: list[Plan]
    count: int
    as_of: str | None
    error: str | None
    source: dict
    attribution: str
    caveats: list[str]


CAVEATS = ["통신 3사 요금제만 있다 (알뜰폰은 검색 창 링크로 확인)",
           "약정·결합 할인·위약금은 반영되지 않았다",
           "요금과 조건은 바뀔 수 있다. 가입 전 통신사에서 확인"]


# ------------------------------------------------------------------ 요청
def to_params(q: PlanQuery) -> dict[str, int]:
    """질의를 API 입력으로. 허용값이 아니면 ValueError (조용히 바꾸지 않는다)."""
    age, net, dis = q.get("age_group", "성인"), q.get("network", "LTE"), q.get("contract_months", 0)
    if age not in AGE:
        raise ValueError(f"age_group 은 {', '.join(AGE)} 중 하나")
    if net not in NETWORK:
        raise ValueError(f"network 는 {', '.join(NETWORK)} 중 하나")
    if dis not in CONTRACT:
        raise ValueError("contract_months 는 0, 12, 24 중 하나")

    def amount(key: str) -> int:
        v = q.get(key)
        if v is None:
            return UNLIMITED
        if not isinstance(v, int) or isinstance(v, bool) or v < 0:
            raise ValueError(f"{key} 는 0 이상의 정수 (무제한은 None)")
        return min(v, UNLIMITED)

    return {"voice": amount("voice_min"), "data": amount("data_mb"), "sms": amount("sms"),
            "age": AGE[age], "type": NETWORK[net], "dis": dis}


def from_spec(spec: dict, *, voice_min: int | None = 300, sms: int | None = 100, age_group: str = "성인",
              network: str = "LTE", contract_months: int = 0) -> PlanQuery:
    """plan_spec.PlanSpec → 질의. 데이터는 GB → MB, 통화 무제한이 필요하면 voice 무제한."""
    gb = spec.get("data_gb_min")
    data_mb = None if gb is None or gb >= UNLIMITED_FROM_GB else int(gb) * MB_PER_GB
    return {"voice_min": None if spec.get("unlimited_calls") else voice_min, "data_mb": data_mb, "sms": sms,
            "age_group": age_group, "network": network, "contract_months": contract_months}


# ------------------------------------------------------------------ 응답 정리
_GB = re.compile(r"(\d+(?:\.\d+)?)\s*GB", re.IGNORECASE)
_MB = re.compile(r"(\d+(?:\.\d+)?)\s*MB(?!ps)", re.IGNORECASE)               # 3Mbps 는 데이터가 아니다
_SPEED = re.compile(r"(\d+(?:\.\d+)?)\s*(kbps|Mbps)", re.IGNORECASE)


def parse_data(text: str) -> tuple[float | None, int | None]:
    """'15GB + 400kbps 속도제어' → (15.0, 400). '무제한' → (None, None). 여러 GB 가 있으면 더한다 (기본 + 추가).
    하루 제공형('매일 2GB')은 30일로 곱해 월로 바꾼다 (하루 한도는 data_text 에 그대로 남는다)."""
    t = text or ""
    gbs = [float(x) for x in _GB.findall(t)] + [float(x) / MB_PER_GB for x in _MB.findall(t)]
    if gbs and re.search(r"매일|하루|일\s*\d+(?:\.\d+)?\s*[GM]B", t):
        gbs = [x * 30 for x in gbs]
    gb = None if ("무제한" in t and not gbs) else (round(sum(gbs), 2) if gbs else None)
    sp = _SPEED.search(t)
    kbps = None if not sp else int(float(sp.group(1)) * (1000 if sp.group(2).lower() == "mbps" else 1))
    return gb, kbps


def data_kind(text: str, gb: float | None) -> str:
    """제공량 표기에서 읽은 값이 있으면 제한, 무제한이라고 적혀 있으면 무제한, 그 밖에(빈 값·알 수 없는 말)는 모름."""
    if gb is not None:
        return LIMITED
    return UNLIMITED_DATA if "무제한" in (text or "") else UNKNOWN_DATA


def _int(text: str | None) -> int | None:
    digits = re.sub(r"[^\d]", "", text or "")
    return int(digits) if digits else None


def parse(xml_text: str) -> PlanResult:
    """XML 응답 → 정리된 결과. 형식이 다르면 status=error (예외를 밖으로 내지 않는다)."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as e:
        return _error(f"응답이 XML 이 아니다 ({e.__class__.__name__})")
    code = (root.findtext("result_code") or "").strip()
    if code != "100":
        return _error(ERRORS.get(code, f"알 수 없는 결과 코드 {code or '없음'}"))
    plans: list[Plan] = []
    for it in root.iter("item"):
        g = {c.tag: (c.text or "").strip() for c in it}
        data_text = g.get("v_plan_display_data", "")
        gb, kbps = parse_data(data_text)
        name = g.get("v_plan_name", "")
        plans.append({"carrier": g.get("v_tel", ""), "name": name, "monthly_price": _int(g.get("v_plan_price")),
                      "contract_discount": _int(g.get("v_dis_price")), "rank": RANK.get(g.get("rn", ""), "기타"),
                      "data_gb": gb, "data_kind": data_kind(data_text, gb), "throttle_kbps": kbps, "data_text": data_text,
                      "voice_text": g.get("v_plan_display_voice", ""), "sms_text": g.get("v_plan_display_sms", ""),
                      "age_limited": bool(AGE_LIMITED.search(name))})
    caveats = list(CAVEATS)
    if any(p["data_kind"] == UNKNOWN_DATA for p in plans):
        caveats.append("데이터 제공량을 읽지 못한 요금제가 있다. 조건 비교에서는 뺀다")
    if any(p["age_limited"] for p in plans):
        caveats.append("이름에 나이 조건(청년·Y 등)이 보이는 요금제가 있다. 가입 가능 나이 확인 필요")
    return {"status": "ok", "plans": plans, "count": len(plans), "as_of": (root.findtext("result_date") or None),
            "error": None, "source": SOURCE, "attribution": ATTRIBUTION, "caveats": caveats}


def _error(msg: str) -> PlanResult:
    return {"status": "error", "plans": [], "count": 0, "as_of": None, "error": msg, "source": SOURCE,
            "attribution": ATTRIBUTION, "caveats": ["요금제 비교를 못 했다. 검색 창의 공식 사이트 링크로 확인"]}


# ------------------------------------------------------------------ 조건 다시 거르기
def _kind(plan: Plan) -> str:
    """data_kind 가 없는 값(옛 방식으로 만든 것)은 이전 약속을 따른다: data_gb 가 None 이면 무제한."""
    kind = plan.get("data_kind") or (UNLIMITED_DATA if plan.get("data_gb") is None else LIMITED)
    return UNKNOWN_DATA if kind == LIMITED and plan.get("data_gb") is None else kind      # 제한이라면서 값이 없으면 모르는 것이다


def data_ok(plan: Plan, need_gb: float | None) -> bool:
    """데이터 요구량을 채운다고 **확인할 수 있는지**. 무제한은 통과, 모름은 채운다고 보지 않는다."""
    if need_gb is None:
        return True
    kind = _kind(plan)
    return kind == UNLIMITED_DATA or (kind == LIMITED and plan["data_gb"] >= need_gb)


def meets(plan: Plan, spec: dict) -> bool:
    """plan_spec 의 필요 조건을 채우는지. 데이터는 하한 이상(무제한은 통과, 모름은 탈락), 다 쓴 뒤 속도는 하한 이상."""
    need_mbps = spec.get("throttle_mbps_min")
    if not data_ok(plan, spec.get("data_gb_min")):
        return False
    if need_mbps:
        kind = _kind(plan)
        if kind == UNKNOWN_DATA:
            return False                                       # 제공량을 모르면 다 쓴 뒤 속도도 확인할 수 없다
        if kind == LIMITED and (plan["throttle_kbps"] or 0) < need_mbps * 1000:
            return False                                       # 무제한이면 속도 하한은 따지지 않는다
    return True


def matching(result: PlanResult, spec: dict) -> list[Plan]:
    """조건을 채우는 요금제를 싼 순서로 (가격을 모르는 것은 뒤로)."""
    ok = [p for p in result["plans"] if meets(p, spec)]
    return sorted(ok, key=lambda p: (p["monthly_price"] is None, p["monthly_price"] or 0))


# ------------------------------------------------------------------ 호출
Fetch = Callable[[str, float], bytes]


def _http_get(url: str, timeout: float) -> bytes:
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.read()


def _https_only(url: str) -> str | None:
    """인증키가 실린 주소가 HTTPS 가 아니면 보내지 않을 이유를 돌려준다. 주소(키)는 문구에 넣지 않는다."""
    return None if urllib.parse.urlparse(url).scheme == "https" else "HTTPS 가 아닌 주소로는 인증키를 보내지 않는다"


def search(q: PlanQuery, *, key: str | None = None, fetch: Fetch = _http_get, timeout: float = TIMEOUT) -> PlanResult:
    """요금제 추천을 한 번 조회한다. 실패해도 예외 대신 status=error 를 돌려준다 (호출부는 링크만 보여 주면 된다)."""
    key = key or config.get("SMART_CHOICE_API_KEY")
    if not key:
        return _error("SMART_CHOICE_API_KEY 가 .env 에 없다")
    try:
        params = to_params(q)
    except ValueError as e:
        return _error(str(e))
    url = f"{URL}?{urllib.parse.urlencode({'authkey': key, **params})}"
    if (why := _https_only(url)):                                       # 상수가 아니라 실제로 보낼 주소를 본다 (키가 쿼리에 실린다)
        return _error(why)
    try:
        body = fetch(url, timeout)
    except (urllib.error.URLError, TimeoutError, OSError) as e:     # 메시지에 주소(키)가 들어갈 수 있어 이름만 남긴다
        return _error(f"연결 실패 ({e.__class__.__name__})")
    return parse(body.decode("utf-8", "replace"))


# ------------------------------------------------------------------ 평가·테스트용 가짜 (실제 응답을 저장하지 않으므로 직접 만든 값)
FAKE_CATALOG = [  # (통신사, 요금제, 월 요금, 데이터 표시, 추천 구분)  ⚠️ 실제 요금제가 아니다
    ("가상통신A", "예시 라이트 7", 39000, "7GB + 400kbps 속도제어", "2"),
    ("가상통신B", "예시 베이직 12", 45000, "12GB + 400kbps 속도제어", "1"),
    ("가상통신C", "예시 데이터 20", 52000, "20GB + 1Mbps 속도제어", "1"),
    ("가상통신A", "예시 데이터 50", 62000, "50GB + 1Mbps 속도제어", "3"),
    ("가상통신B", "예시 플러스 100", 69000, "100GB + 3Mbps 속도제어", "3"),
    ("가상통신C", "예시 무제한", 85000, "무제한", "3"),
]


def fake_search(q: PlanQuery, **_kw) -> PlanResult:
    """실제 API 대신 가상 요금제 표로 같은 형식의 결과를 만든다 (평가 실행이 매번 같게). 데이터 요청량 근처만 돌려준다."""
    try:
        to_params(q)
    except ValueError as e:
        return _error(str(e))
    items = "".join(
        f"<item><v_tel>{t}</v_tel><v_plan_price>{p}</v_plan_price><v_dis_price>0</v_dis_price>"
        f"<v_plan_name>{n}</v_plan_name><v_plan_display_voice>유무선 기본</v_plan_display_voice>"
        f"<v_plan_display_data>{d}</v_plan_display_data><v_plan_display_sms>기본제공</v_plan_display_sms><rn>{r}</rn></item>"
        for t, n, p, d, r in FAKE_CATALOG)
    out = parse(f"<root><result_code>100</result_code><result_date>가상 데이터</result_date><items>{items}</items></root>")
    out["source"] = {**SOURCE, "id": "SMARTCHOICE_FAKE", "name": "가상 요금제 표 (평가용, 실제 요금 아님)"}
    out["caveats"] = ["평가용 가상 요금제다. 실제 요금이 아니다", *out["caveats"]]
    return out
