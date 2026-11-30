import pytest

from spending_agent.search import link_sites as L


def test_only_allowed_sites_go_out():
    out = L.links_for("public_benefit")
    assert [x["name"] for x in out["links"]] == ["온통청년"] and out["note"] == L.NOTE


def test_cheap_info_needs_two_operators():
    # 에누리만 허용, 다나와는 미확인이자 같은 회사 → 보여 주지 않는다
    assert L.links_for("cheap_compare")["links"] == []
    assert L.links_for("cheap_expiring")["links"] == []


def test_same_operator_does_not_count_twice(monkeypatch):
    sites = [dict(s) for s in L.SITES]
    for s in sites:
        if s["name"] == "다나와":
            s["status"] = "허용"
    monkeypatch.setattr(L, "SITES", sites)
    assert L.links_for("cheap_compare")["links"] == []        # 에누리·다나와 둘 다 커넥트웨이브


def test_unchecked_topics_are_blocked():
    for t in ("transit_pass", "energy_cashback", "cheap_gifticon"):
        assert L.links_for(t)["links"] == []


def test_tracking_or_http_urls_are_rejected():
    assert L._clean("https://www.enuri.com/?utm_source=x") is None
    assert L._clean("http://www.enuri.com") is None
    assert all(L._clean(s["url"]) for s in L.SITES)


def test_unknown_topic_raises():
    with pytest.raises(ValueError):
        L.links_for("casino")
