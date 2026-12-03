"""coach 화면 서버의 보호 (코덱스 점검 D8): 허용한 Host·Origin 만, JSON 만, 크기·시간 제한, reset 확인, 오류 내용 숨기기.

실제 서버를 포트 0 으로 띄워 요청을 보낸다. 세션은 저장소(SQLite)를 쓰지 않는 가짜라서 서버 스레드에서 써도 된다.
"""
import http.client
import json
import socket
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

import pytest

from spending_agent.coach.app import server as srv


class StubSession:
    made = 0
    erased = 0

    def __init__(self):
        StubSession.made += 1
        self.calls = []

    def erase(self):
        StubSession.erased += 1

    def snapshot(self):
        return {"phase": "new", "mode": {"id": "stub", "label": "시험", "real": False, "note": "시험용"}}

    def advance(self):
        self.calls.append("advance")
        return True

    def onboarding(self):
        return True

    def connect(self, consents):
        return True

    def set_ai_consent(self, enabled, scopes):
        self.calls.append(("ai-consent", enabled, scopes))
        return {"enabled": enabled, "scopes": scopes if enabled else [], "revision": "test"}

    def answer(self, question_id, choices, text):
        return True

    def set_goal(self, name, amount, deadline, current_saved):
        return True

    def react(self, proposal_id, decision):
        return True

    def comment(self, tx_id, text):
        self.calls.append(("comment", tx_id, text))
        return True


@pytest.fixture()
def running(monkeypatch):
    StubSession.made = 0
    monkeypatch.setattr(srv, "REQUEST_TIMEOUT", 0.5)
    httpd = srv.make_server(StubSession, 0)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    port = httpd.server_address[1]
    yield httpd, port
    httpd.shutdown()
    httpd.server_close()


def call(port, method, path, body=None, headers=None, host=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    h = {"Host": host or f"127.0.0.1:{port}", **(headers or {})}
    if body is not None and "Content-Type" not in h:
        h["Content-Type"] = "application/json"
    data = body if isinstance(body, bytes) or body is None else (body if isinstance(body, str) else json.dumps(body))
    if isinstance(data, str):
        data = data.encode("utf-8")                      # http.client 는 문자열 본문을 latin-1 로 보낸다
    c.request(method, urllib.parse.quote(path, safe="/?=&"), body=data, headers=h)    # 경로는 ASCII 여야 한다
    r = c.getresponse()
    raw = r.read()
    c.close()
    return r.status, r.headers, raw


def test_state_has_security_headers(running):
    _, port = running
    status, headers, raw = call(port, "GET", "/api/state")
    assert status == 200 and json.loads(raw)["phase"] == "new"
    assert headers["X-Content-Type-Options"] == "nosniff" and headers["Cache-Control"] == "no-store"
    assert "X-Frame-Options" not in headers                      # DENY 를 쓰면 VS Code 웹뷰(MobileView)에서 화면이 비어 보인다


def test_only_local_pages_and_vscode_webviews_may_embed_the_app(running):
    """다른 화면 안에 넣어 보여 주는 도구(MobileView 등)는 되고, 인터넷의 사이트가 품는 것은 안 된다."""
    _, port = running
    csp = call(port, "GET", "/api/state")[1]["Content-Security-Policy"]
    ancestors = next(x for x in csp.split("; ") if x.startswith("frame-ancestors")).split()[1:]
    assert set(ancestors) == {"'self'", "vscode-webview:", "http://127.0.0.1:*", "http://localhost:*"}
    assert not any(a.startswith("https:") or a == "*" or "evil" in a for a in ancestors)


def test_page_is_served_with_the_same_headers(running):
    _, port = running
    status, headers, raw = call(port, "GET", "/")
    assert status == 200 and b"<title>" in raw and headers["Content-Security-Policy"]


def test_unknown_host_is_refused_but_localhost_is_allowed(running):
    _, port = running
    assert call(port, "GET", "/api/state", host="evil.example")[0] == 403           # DNS 바꿔치기로 들어온 요청
    assert call(port, "GET", "/api/state", host=f"localhost:{port}")[0] == 200
    assert call(port, "GET", "/api/state", host=f"127.0.0.1:{port + 1}")[0] == 403   # 포트가 다르면 다른 서비스다


@pytest.mark.parametrize("headers", [{"Origin": "http://evil.example"}, {"Origin": "null"}, {"Sec-Fetch-Site": "cross-site"},
                                     {"Sec-Fetch-Site": "same-site"}])
def test_cross_site_posts_are_refused_and_do_nothing(running, headers):
    _, port = running
    assert call(port, "POST", "/api/advance", {}, headers)[0] == 403


def test_same_origin_and_terminal_clients_are_allowed(running):
    _, port = running
    assert call(port, "POST", "/api/advance", {}, {"Origin": f"http://127.0.0.1:{port}", "Sec-Fetch-Site": "same-origin"})[0] == 200
    assert call(port, "POST", "/api/advance", {})[0] == 200                           # Origin 이 없는 요청은 로컬 도구로 본다


def test_only_json_is_accepted(running):
    _, port = running
    assert call(port, "POST", "/api/advance", "x=1", {"Content-Type": "application/x-www-form-urlencoded"})[0] == 415
    assert call(port, "POST", "/api/advance", "x=1", {"Content-Type": "text/plain"})[0] == 415
    assert call(port, "POST", "/api/advance", "{깨진", None)[0] == 400
    assert call(port, "POST", "/api/advance", "[1, 2]", None)[0] == 400                # 객체가 아니다


def test_oversized_body_is_refused_before_reading(running):
    _, port = running
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.putrequest("POST", "/api/advance", skip_host=True)
    c.putheader("Host", f"127.0.0.1:{port}")
    c.putheader("Content-Type", "application/json")
    c.putheader("Content-Length", str(srv.MAX_BODY + 1))
    c.endheaders()                                                                     # 본문은 보내지 않는다
    assert c.getresponse().status == 413
    c.close()


def test_reset_needs_confirmation(running):
    _, port = running
    before, erased = StubSession.made, StubSession.erased
    assert call(port, "POST", "/api/reset", {})[0] == 400
    assert call(port, "POST", "/api/reset", {"confirm": "true"})[0] == 400              # 문자열 "true" 도 확인으로 보지 않는다
    assert StubSession.made == before and StubSession.erased == erased        # 확인이 없으면 지우지 않는다
    assert call(port, "POST", "/api/reset", {"confirm": True})[0] == 200
    assert StubSession.made == before + 1 and StubSession.erased == erased + 1  # 저장된 옛 데이터를 지우고 새로 시작한다


def test_internal_errors_do_not_leak_details(running):
    _, port = running
    originals = []
    orig = StubSession.snapshot

    def boom(self):
        originals.append(1)
        raise RuntimeError("비밀경로 C:\\Users\\누군가\\secret.db 를 열 수 없다")
    StubSession.snapshot = boom
    try:
        status, _, raw = call(port, "GET", "/api/state")
    finally:
        StubSession.snapshot = orig
    assert status == 500 and originals
    text = raw.decode("utf-8")
    assert "비밀경로" not in text and "secret" not in text and "Traceback" not in text and "RuntimeError" not in text


def test_a_silent_connection_does_not_block_the_server_forever(running):
    _, port = running
    idle = socket.create_connection(("127.0.0.1", port), timeout=5)                    # 연결만 하고 아무것도 보내지 않는다
    started = time.time()
    try:
        status, _, _ = call(port, "GET", "/api/state")
    finally:
        idle.close()
    assert status == 200 and time.time() - started < 4                                 # REQUEST_TIMEOUT(0.5초) 뒤에 다음 요청을 받는다


def test_unknown_paths_and_methods(running):
    _, port = running
    assert call(port, "GET", "/api/없는길")[0] == 404
    assert call(port, "POST", "/api/없는길", {})[0] == 404
    assert call(port, "GET", "/api/state?x=1")[0] == 200                               # 쿼리는 무시한다


def test_server_only_binds_to_loopback(running):
    httpd, _ = running
    assert httpd.server_address[0] == "127.0.0.1"


def test_page_uses_the_confirmation_and_shows_the_mode():
    html = (srv.STATIC / "index.html").read_text(encoding="utf-8")
    assert "confirm: true" in html and "modePill" in html


def test_refusal_reaches_a_client_that_is_still_sending_a_large_body(running):
    """본문을 읽기 전에 거절하고 연결을 닫으면 Windows 에서 클라이언트가 거절 응답 대신 연결 중단(10053)을 받았다. 여러 번 반복해서 확인한다."""
    _, port = running
    big = json.dumps({"text": "가" * 15000}, ensure_ascii=False)   # 약 45KB: 한도(64KB) 안이지만 한 번에 못 보내는 크기
    assert len(big.encode("utf-8")) < srv.MAX_BODY
    for _ in range(25):
        assert call(port, "POST", "/api/comment", big, {"Origin": "http://evil.example"})[0] == 403
        assert call(port, "POST", "/api/comment", big, {"Content-Type": "text/plain"})[0] == 415
        assert call(port, "POST", "/api/comment", big, host="evil.example")[0] == 403


def test_ai_consent_route_keeps_origin_and_body_validation(running):
    _, port = running
    body = {"enabled": False, "scopes": []}
    assert call(port, "POST", "/api/ai-consent", body, {"Origin": "http://evil.example"})[0] == 403
    assert call(port, "POST", "/api/ai-consent", {"enabled": "true"})[0] == 400
    assert call(port, "POST", "/api/ai-consent", {**body, "user_id": "other"})[0] == 400
    status, _, raw = call(port, "POST", "/api/ai-consent", body)
    assert status == 200 and json.loads(raw)["ai_consent"]["enabled"] is False


def test_ai_revocation_does_not_wait_for_a_long_analysis():
    started, release = threading.Event(), threading.Event()
    class SlowSession(StubSession):
        def advance(self):
            started.set()
            assert release.wait(5)
            return True
    httpd = srv.make_server(SlowSession, 0)
    worker = threading.Thread(target=httpd.serve_forever, daemon=True)
    worker.start()
    port = httpd.server_address[1]
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            analysis = pool.submit(call, port, "POST", "/api/advance", {})
            assert started.wait(2)
            revocation = pool.submit(call, port, "POST", "/api/ai-consent", {"enabled": False, "scopes": []})
            try:
                assert revocation.result(timeout=2)[0] == 200
            finally:
                release.set()
            assert analysis.result(timeout=2)[0] == 200
    finally:
        release.set()
        httpd.shutdown()
        httpd.server_close()
