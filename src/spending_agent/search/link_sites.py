"""링크만 보여 주는 사이트 목록 (docs/architecture/external-info-pipeline.md 4.4·4.5).

- 가격·내용을 가져오지 않는다. 주소만 보여 주고, 확인은 유저가 공식 사이트에서 한다.
- 약관·운영 주체를 확인한 사이트(status="허용")만 나간다. "미확인"·"보류"는 코드가 막는다.
- 싸게 사는 정보(cheap_*)는 **운영사가 다른 허용 사이트가 2곳 이상**일 때만 보여 준다 (특정 업체 홍보 방지).
- 추적·제휴 파라미터 없는 원래 주소만 쓴다.
확인 기록은 261130 A (사이트 직접 열람). 약관은 링크 제한 조항 위주로만 봤다.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

MIN_OPERATORS = 2         # 싸게 사는 정보는 운영사가 다른 곳이 이만큼 있어야 보여 준다
NOTE = "가격과 조건은 공식 사이트에서 직접 확인해 주세요."

# topic: 어떤 팁에 붙는 링크인가. cheap_ 로 시작하면 '싸게 사는 정보' (여러 곳 원칙 적용)
SITES: list[dict] = [
    {"name": "온통청년", "url": "https://www.youthcenter.go.kr", "topic": "public_benefit",
     "operator": "한국고용정보원", "kind": "공공", "status": "허용", "checked": "2026-11-30",
     "terms": "링크 제한 없음 (자동화 수단으로 개인정보 긁기만 금지)"},
    {"name": "에누리", "url": "https://www.enuri.com", "topic": "cheap_compare",
     "operator": "커넥트웨이브", "kind": "민간", "status": "허용", "checked": "2026-11-30",
     "terms": "링크 제한 없음"},
    {"name": "다나와", "url": "https://www.danawa.com", "topic": "cheap_compare",
     "operator": "커넥트웨이브", "kind": "민간", "status": "미확인", "checked": "2026-11-30",
     "terms": "약관 페이지 404"},
    {"name": "임박몰", "url": "https://www.imbak.co.kr", "topic": "cheap_expiring",
     "operator": "임박몰", "kind": "민간", "status": "허용", "checked": "2026-11-30",
     "terms": "링크 제한 없음 (영리 목적 복제·배포만 사전 승낙)"},
    {"name": "기프티스타", "url": "https://portal.giftistar.net", "topic": "cheap_gifticon",
     "operator": "기프티스타", "kind": "민간", "status": "미확인", "checked": "2026-11-30",
     "terms": "이용약관 링크 없음"},
    {"name": "K-패스", "url": "https://korea-pass.kr", "topic": "transit_pass",
     "operator": None, "kind": "공공", "status": "미확인", "checked": "2026-11-30",
     "terms": "운영 기관·약관 본문 확인 못 함"},
    {"name": "도시가스 캐시백", "url": "https://k-gascashback.or.kr", "topic": "energy_cashback",
     "operator": None, "kind": "공공", "status": "미확인", "checked": "2026-11-30",
     "terms": "www 주소 인증서 오류, 약관 못 읽음"},
    {"name": "한전ON", "url": "https://online.kepco.co.kr", "topic": "energy_cashback",
     "operator": "한국전력공사", "kind": "공공", "status": "미확인", "checked": "2026-11-30",
     "terms": "약관·캐시백 안내 위치 못 찾음"},
    {"name": "복지로", "url": "https://www.bokjiro.go.kr", "topic": "public_benefit",
     "operator": None, "kind": "공공", "status": "미확인", "checked": "2026-11-30",
     "terms": "화면이 스크립트라 못 읽음"},
    {"name": "정부24 보조금24", "url": "https://www.gov.kr", "topic": "public_benefit",
     "operator": None, "kind": "공공", "status": "미확인", "checked": "2026-11-30",
     "terms": "화면이 스크립트라 못 읽음"},
]
TOPICS = sorted({s["topic"] for s in SITES})
_TRACKING = ("utm_", "ref", "affiliate", "aff", "partner", "fbclid", "gclid")


def _clean(url: str) -> str | None:
    """https 이고 쿼리·조각이 없는 원래 주소만 통과."""
    u = urlsplit(url)
    if u.scheme != "https" or not u.netloc or u.query or u.fragment:
        return None
    return url


def links_for(topic: str) -> dict:
    """팁 하나에 붙일 링크. 보여 줄 게 없으면 links=[] 와 이유."""
    if topic not in TOPICS:
        raise ValueError(f"모르는 주제: {topic}")
    ok = [s for s in SITES if s["topic"] == topic and s["status"] == "허용" and _clean(s["url"])]
    if topic.startswith("cheap_"):
        operators = {s["operator"] for s in ok if s["operator"]}
        if len(operators) < MIN_OPERATORS:
            return {"topic": topic, "links": [], "reason": f"운영사가 다른 허용 사이트가 {MIN_OPERATORS}곳 미만 (여러 곳 원칙)"}
    if not ok:
        return {"topic": topic, "links": [], "reason": "허용된 사이트 없음 (약관·운영 주체 미확인)"}
    return {"topic": topic, "links": [{"name": s["name"], "url": s["url"], "kind": s["kind"]} for s in ok], "note": NOTE}


_URL = re.compile(r"https?://[^\s)\]>,]+")


def allowed_urls() -> set[str]:
    return {s["url"].rstrip("/") for s in SITES if s["status"] == "허용"}


def strip_unknown_urls(text: str) -> str:
    """메시지 속 주소 중 허용 사이트(같은 도메인)가 아닌 것은 지운다. LLM 이 주소를 지어내지 못하게."""
    from .plan_spec import ALLOWED_DOMAINS  # 요금제 출처 표시(스마트초이스 등)도 허용
    hosts = {urlsplit(u).netloc for u in allowed_urls()}
    plan = {d["domain"] for d in ALLOWED_DOMAINS}

    def ok(url: str) -> bool:
        h = urlsplit(url).netloc
        return h in hosts or any(h == d or h.endswith("." + d) for d in plan)
    return _URL.sub(lambda m: m.group(0) if ok(m.group(0)) else "", text)
