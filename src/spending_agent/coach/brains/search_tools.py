"""Strategist 용 외부 도구 어댑터 (docs/06-search-policy.md, docs/architecture/external-info-pipeline.md).

- T1 공식 API (`compare_plans`): 본인 몫·스펙이 확인된 경우에만 공식 API 결과를 받아 Python 코드로 절감액을 계산한다.
  기본은 오프라인(실제 외부 API 를 부르지 않음). `plan_fetcher` 를 주입할 때만 조회한다.
- T2 격리 검색 창 (`open_search_panel`): 허용 사이트 목록(`link_sites`) 또는 GPT 웹 검색(`gpt_search`)으로
  `SearchPanelEvent` 를 만들어 UI 콜렉터(`panels`)에만 적재한다.
  에이전트에게는 `panel_id` 와 안내 문구만 돌려주어, URL·제목·요약·가격이 에이전트 입력·State·DB 에 들어가지 않게 한다.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ...contracts import SEARCH_NOTICE, SearchPanelEvent, SearchSource
from ...search import compare_plans as CP
from ...search import gpt_search as GS
from ...search import link_sites as LS
from ...search import plan_spec as PS
from .loop import Tool

PlanFetcher = Callable[[dict], dict]
ALLOWED_TOPICS = ("mobile_plan", *LS.TOPICS)
LINK_PANEL_TEXT = "공식·허용 사이트 안내 링크입니다. 가격과 조건은 사이트에서 직접 확인해 주세요."


def _link_site_panel(topic: str) -> tuple[SearchPanelEvent | None, str]:
    """link_sites 허용 목록 → SearchPanelEvent. 약관 미확인·보류 사이트는 자동 제외된다."""
    res = LS.links_for(topic)
    links = res.get("links") or []
    if not links:
        return None, str(res.get("reason") or "허용된 링크가 없다")
    sources: list[SearchSource] = [{"title": x["name"], "uri": x["url"], "domain": x["kind"]} for x in links]
    event: SearchPanelEvent = {
        "type": "search_panel",
        "panel_id": GS.panel_id(topic, sources),
        "query": topic,
        "text": LINK_PANEL_TEXT,
        "suggestions_html": None,
        "sources": sources,
        "notice": SEARCH_NOTICE,
    }
    return event, ""


def build_search_tools(
    panels: list[dict],
    *,
    plan_fetcher: PlanFetcher | None = None,
    searcher: Any = None,
) -> list[Tool]:
    """Strategist 용 T1/T2 도구 목록. `panels` 에는 UI 직행 SearchPanelEvent 만 쌓인다."""

    def compare_plans(a: dict) -> dict:
        current: CP.CurrentCost = {
            "charged": int(a["charged"]),
            **({"shared": a["shared"]} if a.get("shared") is not None else {}),
            **({"reimbursed": int(a["reimbursed"])} if a.get("reimbursed") is not None else {}),
            **({"lines": int(a["lines"])} if a.get("lines") is not None else {}),
            **({"contract_left_months": int(a["contract_left_months"])} if a.get("contract_left_months") is not None else {}),
        }
        own, calc, confirm = CP.own_cost(current)
        if own is None:                                         # 본인 몫을 모르면 외부 API 를 부르지 않는다
            return {"status": "needs_info", "own_cost": None, "own_cost_calc": calc,
                    "candidates": [], "needs_confirm": confirm, "note": CP.MVNO_NOTE}
        if plan_fetcher is None:
            return {"status": "offline", "own_cost": own, "own_cost_calc": calc, "candidates": [],
                    "needs_confirm": confirm, "note": "공식 요금제 API 가 연결되지 않아 오프라인 상태다. " + CP.MVNO_NOTE}
        spec = {
            **({"data_gb_min": float(a["data_gb_min"])} if a.get("data_gb_min") is not None else {}),
            **({"throttle_mbps_min": float(a["throttle_mbps_min"])} if a.get("throttle_mbps_min") is not None else {}),
        }
        result = plan_fetcher(spec)
        return dict(CP.compare(current, result, spec))          # type: ignore[arg-type]

    def open_search_panel(a: dict) -> dict:
        topic = str(a.get("topic") or "").strip()
        if topic not in ALLOWED_TOPICS:
            return {"opened": False, "reason": f"허용되지 않은 검색 주제다. 고를 수 있는 주제: {', '.join(ALLOWED_TOPICS)}"}
        if topic == "mobile_plan":
            query = str(a.get("query") or "").strip()
            if searcher is not None and query:
                domains = [d["domain"] for d in PS.ALLOWED_DOMAINS]
                try:
                    event = searcher.panel(query, domains, topic="mobile_plan")
                except (ValueError, RuntimeError) as e:
                    return {"opened": False, "reason": str(e)}
            else:
                event = GS.pinned_panel("mobile_plan")
        else:
            event, why = _link_site_panel(topic)
            if event is None:
                return {"opened": False, "reason": why}
        if all(p.get("panel_id") != event["panel_id"] for p in panels):
            panels.append(dict(event))
        # docs/06: 검색 결과 본문·URL·제목·가격은 에이전트에 절대 돌려주지 않고 panel_id 만 반환한다
        return {"opened": True, "panel_id": event["panel_id"],
                "notice": "검색 창을 열었습니다. 결과와 실제 가격은 검색 창에서 사용자가 직접 확인합니다."}

    return [
        Tool(
            "compare_plans",
            "통신비 본인 몫을 공식 요금제 API 와 비교해 월 절감액을 계산한다. 본인 몫을 모르면 needs_info 를 돌려준다.",
            {
                "type": "object",
                "properties": {
                    "charged": {"type": "integer", "description": "이번 달 통신비 결제액 (원)"},
                    "shared": {"type": "boolean", "description": "가족결합·대표결제 여부"},
                    "reimbursed": {"type": "integer", "description": "가족·지인에게 돌려받는 월 금액 (원)"},
                    "lines": {"type": "integer", "description": "대표결제 회선 수"},
                    "contract_left_months": {"type": "integer", "description": "남은 약정 개월 수"},
                    "data_gb_min": {"type": "number", "description": "최소 월 데이터 (GB)"},
                    "throttle_mbps_min": {"type": "number", "description": "소진 후 최소 속도 (Mbps)"},
                },
                "required": ["charged"],
            },
            compare_plans,
        ),
        Tool(
            "open_search_panel",
            "사용자가 직접 확인할 수 있도록 별도 검색 창을 연다. 결과는 화면에만 보이고 에이전트에는 panel_id 만 돌아온다.",
            {
                "type": "object",
                "properties": {
                    "topic": {"type": "string", "description": f"주제: {', '.join(ALLOWED_TOPICS)}"},
                    "query": {"type": "string", "description": "mobile_plan 실검색 시 스펙 단어만 담은 검색어 (금액·개인정보 금지)"},
                },
                "required": ["topic"],
            },
            open_search_panel,
        ),
    ]
