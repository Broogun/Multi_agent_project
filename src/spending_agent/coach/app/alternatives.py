"""사용자가 여는 안내 링크 목록. 외부 조회·검색어·세션·LLM·DB 없이 허용 목록만 읽는다."""
from __future__ import annotations

from urllib.parse import urlsplit

from ...search import gpt_search, link_sites, plan_spec

GROUPS = (
    ("mobile_plan", "통신 요금제", "데이터·통화·약정 조건을 직접 비교해 보세요.", "📱"),
    ("public_benefit", "청년 지원", "내게 맞는 지원 사업과 신청 조건을 확인해 보세요.", "🌱"),
    ("transit_pass", "교통·패스", "이동에 맞는 교통비 대안을 준비하고 있어요.", "🚌"),
    ("cheap_compare", "쇼핑·가격 비교", "구매 전에 비교할 수 있는 곳을 준비하고 있어요.", "🛍️"),
    ("cheap_expiring", "알뜰 장보기", "생활용품과 식품을 살펴볼 곳을 준비하고 있어요.", "🛒"),
    ("energy_cashback", "생활요금·에너지", "생활요금을 점검할 안내를 준비하고 있어요.", "💡"),
    ("cheap_gifticon", "기프티콘", "쓰지 않는 기프티콘을 확인할 곳을 준비하고 있어요.", "🎁"),
)
NOTICE = "실시간 검색 결과가 아닌 안내 링크예요. 가격·약정·가입·신청 조건은 열린 사이트에서 직접 확인해 주세요."


def _safe(url: str, domains=None) -> bool:
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
        return bool(parts.scheme == "https" and parts.hostname and not parts.username and not parts.password
                    and parts.port is None and not parts.query and not parts.fragment
                    and (domains is None or any(parts.hostname == domain or parts.hostname.endswith("." + domain) for domain in domains)))
    except (TypeError, ValueError):
        return False


def catalog() -> dict:
    groups = []
    for topic, title, description, icon in GROUPS:
        if topic == "mobile_plan":
            domains = [d["domain"] for d in plan_spec.ALLOWED_DOMAINS]
            links = [{"name": x["title"], "url": x["uri"], "kind": "요금제 비교"}
                     for x in gpt_search.PINNED.get(topic, []) if _safe(x.get("uri"), domains)]
        else:
            links = [x for x in link_sites.links_for(topic).get("links", []) if _safe(x.get("url"))]
            if topic.startswith("cheap_"):
                urls = {x["url"] for x in links}
                operators = {s["operator"] for s in link_sites.SITES if s["topic"] == topic and s["status"] == "허용"
                             and s["url"] in urls and s["operator"]}
                if len(operators) < link_sites.MIN_OPERATORS:
                    links = []
        groups.append({"id": topic, "title": title, "description": description, "icon": icon,
                       "status": "ready" if links else "pending", "links": links})
    return {"mode": "links_only", "notice": NOTICE, "groups": groups}
