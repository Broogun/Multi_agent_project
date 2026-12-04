"""대안 링크는 별도 UI로만. 검색 호출·개인 입력·장부/실행 저장 없이 허용 목록을 따른다."""
from __future__ import annotations

import json
import socket
import threading

import pytest
from test_coach_app import AppSessionN1
from test_coach_app_server import StubSession, call

from spending_agent.coach.app import alternatives
from spending_agent.coach.app.server import make_server
from spending_agent.search import gpt_search, link_sites


def group(topic):
    return next(x for x in alternatives.catalog()["groups"] if x["id"] == topic)


def test_catalog_contains_existing_plan_and_public_links_without_faking_other_categories():
    catalog = alternatives.catalog()
    assert catalog["mode"] == "links_only" and "실시간 검색 결과가 아닌" in catalog["notice"]
    assert {g["id"] for g in catalog["groups"] if g["status"] == "ready"} == {"mobile_plan", "public_benefit"}
    assert {x["url"] for x in group("mobile_plan")["links"]} == {x["uri"] for x in gpt_search.PINNED["mobile_plan"]}
    assert group("public_benefit")["links"] == link_sites.links_for("public_benefit")["links"]
    assert all(not g["links"] for g in catalog["groups"] if g["status"] == "pending")
    assert not any("price" in x or "savings" in x for g in catalog["groups"] for x in g["links"])


@pytest.mark.parametrize("url", ["javascript:alert(1)", "http://www.smartchoice.or.kr", "https://www.smartchoice.or.kr.evil.test",
                                  "https://www.smartchoice.or.kr@evil.test", "https://u:p@www.smartchoice.or.kr",
                                  "https://www.smartchoice.or.kr:444/", "https://www.smartchoice.or.kr/?utm_source=x",
                                  "https://www.smartchoice.or.kr/#secret", None, 123])
def test_malformed_or_unknown_plan_links_never_reach_the_screen(monkeypatch, url):
    monkeypatch.setitem(gpt_search.PINNED, "mobile_plan", [{"title": "untrusted", "uri": url}])
    assert group("mobile_plan")["links"] == [] and group("mobile_plan")["status"] == "pending"


def test_shopping_requires_two_allowed_operators_even_after_url_validation(monkeypatch):
    sites = [s for s in link_sites.SITES if s["topic"] != "cheap_compare"]
    def site(url, operator):
        return {"name": operator, "url": url, "operator": operator, "kind": "민간", "status": "허용", "topic": "cheap_compare"}
    monkeypatch.setattr(link_sites, "SITES", sites + [site("https://one.example.test", "one")])
    assert not group("cheap_compare")["links"]
    link_sites.SITES.append(site("https://two.example.test", "two"))
    assert len(group("cheap_compare")["links"]) == 2
    link_sites.SITES[-1]["url"] = "https://two.example.test:444/"
    assert not group("cheap_compare")["links"]


def test_catalog_does_not_fetch_search_results_or_linked_pages(monkeypatch):
    def no_network(*_, **__):
        raise AssertionError("catalog attempted network access")
    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.setattr(gpt_search, "pinned_panel", no_network)
    assert group("mobile_plan")["links"]


def test_public_endpoint_does_not_read_the_session_or_accept_private_query_input(monkeypatch):
    def no_session(_):
        raise AssertionError("public catalog attempted session access")
    monkeypatch.setattr(StubSession, "snapshot", no_session)
    server = make_server(StubSession, 0)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        port = server.server_address[1]
        status, headers, raw = call(port, "GET", "/api/alternatives")
        assert status == 200 and headers["Cache-Control"] == "no-store"
        assert json.loads(raw)["mode"] == "links_only"
        status, _, raw = call(port, "GET", "/api/alternatives?query=PRIVATE_MARKER")
        assert status == 400 and b"PRIVATE_MARKER" not in raw
        assert call(port, "GET", "/api/alternatives", host="evil.test")[0] == 403
    finally:
        server.shutdown()
        server.server_close()


def test_listing_and_switching_categories_do_not_create_database_or_agent_records():
    session = AppSessionN1()
    database = session.service.store._s.db
    before = list(database.iterdump())
    server = make_server(lambda: session, 0)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        for _ in range(2):
            assert call(server.server_address[1], "GET", "/api/alternatives")[0] == 200
        assert list(database.iterdump()) == before
        assert session.phase == "new"
    finally:
        server.shutdown()
        server.server_close()
