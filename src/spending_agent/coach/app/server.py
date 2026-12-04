"""coach 화면 서버 (표준 라이브러리만). 화면 한 장(static/index.html)과 JSON API.

GET  /                 화면
GET  /api/state        세션 상태
GET  /api/alternatives 개인정보·검색어 없이 허용된 안내 링크 조회 (세션·DB 비저장)
POST /api/connect      {"consents": ["거래", ...]}
POST /api/answer       {"question_id": "Q1", "choices": [...], "text": "..."}
POST /api/onboarding   보고서·목표안 만들기
POST /api/goal         {"name", "amount", "deadline", "current_saved"}
POST /api/advance      하루 넘기기 (피드백 날이면 주간·월간이 돈다)
POST /api/comment      {"tx_id": "T...", "text": "..."}
POST /api/react        {"proposal_id": "P1", "decision": "수락|보류|거절"}
POST /api/reset        {"confirm": true}  처음부터 = 저장된 데이터까지 지우고 새로 시작 (확인 없이는 받지 않는다)

로컬 시연용이다 (127.0.0.1, 세션 하나). 파이썬 `http.server` 의 보안 검사는 기본 수준이라 아래를 덧붙였다. 서비스로 쓰는 것은 아니다.
- 허용한 Host·Origin 만 받는다 (다른 사이트가 이 주소로 요청을 보내거나 DNS 를 바꿔 치기해서 부르는 것을 막는다).
- POST 는 JSON 만 받고, 본문 크기와 읽는 시간을 제한한다. 기다리는 연결 하나가 서버 전체를 붙잡지 못하게 한다.
- 처음부터 다시(reset)는 확인 값이 있어야 한다.
- 응답에는 오류 내용(경로·트레이스백)을 넣지 않는다. 보안 헤더를 붙인다.
비밀값은 .env 에서 읽고 화면·응답에 넣지 않는다.
"""
from __future__ import annotations

import json
import pathlib
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .alternatives import catalog
from .session import AppSession

STATIC = pathlib.Path(__file__).with_name("static")
HOST = "127.0.0.1"
MAX_BODY = 64 * 1024              # 이 화면이 보내는 값은 코멘트·답·목표 정도라 이보다 클 일이 없다
REQUEST_TIMEOUT = 10              # 초. 요청을 이 안에 다 보내지 않으면 연결을 끊는다
# 이 화면을 다른 화면 안에 넣어 보여 주는 쪽: 같은 주소, 로컬 주소, VS Code 의 웹뷰(MobileView·Simple Browser 가 이렇게 연다).
# 인터넷의 다른 사이트가 이 화면을 품는 것(클릭 가로채기)은 막는다. X-Frame-Options 는 허용 목록을 쓸 수 없어서 쓰지 않는다.
FRAME_ANCESTORS = "frame-ancestors 'self' vscode-webview: http://127.0.0.1:* http://localhost:*"
CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
       f"font-src https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self'; {FRAME_ANCESTORS}; "
       "base-uri 'none'; form-action 'none'")
SECURITY_HEADERS = {"X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
                    "Content-Security-Policy": CSP, "Cache-Control": "no-store"}


def allowed_hosts(port: int) -> set[str]:
    return {f"{HOST}:{port}", f"localhost:{port}"}


def allowed_origins(port: int) -> set[str]:
    return {f"http://{h}" for h in allowed_hosts(port)}


def make_handler(get: Callable[[], AppSession], reset: Callable[[], None]):
    gate = threading.Lock()                  # 세션·저장소를 만지는 일은 한 번에 하나만 (연결만 열어 둔 요청이 다른 요청을 막지 않게 서버는 스레드로 받는다)

    class Handler(BaseHTTPRequestHandler):
        timeout = REQUEST_TIMEOUT

        def log_message(self, fmt, *args):
            pass

        # ------------------------------------------------------------------ 응답
        def _send(self, code: int, data: bytes, kind: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", kind)
            for k, v in SECURITY_HEADERS.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _json(self, code: int, body: dict) -> None:
            self._send(code, json.dumps(body, ensure_ascii=False, default=str).encode("utf-8"), "application/json; charset=utf-8")

        # ------------------------------------------------------------------ 검사
        def _port(self) -> int:
            return self.server.server_address[1]

        def _refuse_host(self) -> bool:
            """허용한 Host 가 아니면 거절한다 (DNS 바꿔치기로 이 서버에 닿는 것을 막는다)."""
            if (self.headers.get("Host") or "").lower() not in allowed_hosts(self._port()):
                self._json(403, {"error": "허용되지 않은 주소다"})
                return True
            return False

        def _refuse_origin(self) -> bool:
            """다른 사이트에서 온 요청이면 거절한다. Origin 이 없는 요청(터미널 도구 등)은 로컬 사용으로 본다."""
            origin, site = self.headers.get("Origin"), self.headers.get("Sec-Fetch-Site")
            if (origin is not None and origin not in allowed_origins(self._port())) or site not in (None, "same-origin", "none"):
                self._json(403, {"error": "다른 사이트에서 보낸 요청은 받지 않는다"})
                return True
            return False

        def _take_body(self) -> bytes | None:
            """본문을 (크기 한도 안에서) 먼저 다 읽는다. 거절 응답을 보내기 전에 읽어 두어야 한다:
            본문을 읽지 않고 응답한 뒤 연결을 닫으면, 보내는 중인 클라이언트가 거절 응답 대신 연결 중단 오류를 받는다."""
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                self.close_connection = True
                self._json(400, {"error": "본문 길이가 맞지 않는다"})
                return None
            if n < 0 or n > MAX_BODY:
                self.close_connection = True                  # 한도를 넘는 본문은 읽지 않고 연결을 끊는다
                self._json(413, {"error": "본문이 너무 크다"})
                return None
            return self.rfile.read(n) if n else b""

        def _parse_json(self, raw: bytes) -> dict | None:
            """읽어 둔 본문을 JSON 객체로 바꾼다. 받을 수 없으면 오류 응답을 보내고 None."""
            if not (self.headers.get("Content-Type") or "").lower().startswith("application/json"):
                self._json(415, {"error": "JSON 만 받는다"})
                return None
            try:
                body = json.loads(raw or b"{}")
            except (json.JSONDecodeError, UnicodeDecodeError):
                self._json(400, {"error": "JSON 형식이 아니다"})
                return None
            if not isinstance(body, dict):
                self._json(400, {"error": "JSON 객체가 아니다"})
                return None
            return body

        # ------------------------------------------------------------------ 요청
        def do_GET(self):
            if self._refuse_host():
                return
            path = self.path.split("?", 1)[0]
            try:
                if path in ("/", "/index.html"):
                    self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
                elif path == "/api/alternatives":
                    if self.path != path:
                        return self._json(400, {"error": "안내 링크 조회에는 검색어나 개인 정보를 보내지 않아요"})
                    self._json(200, catalog())
                elif path == "/api/state":
                    with gate:
                        self._json(200, get().snapshot())
                else:
                    self._json(404, {"error": "없는 주소"})
            except Exception as e:  # noqa: BLE001  요청 경계의 마지막 안전망: 종류만 서버 콘솔에 남기고 응답에는 넣지 않는다
                print(f"[coach 화면] 요청 처리 중 오류: {e.__class__.__name__}")
                self._json(500, {"error": "서버에 문제가 생겼다"})

        def do_POST(self):
            raw = self._take_body()                              # 거절하더라도 본문은 먼저 읽어 둔다
            if raw is None or self._refuse_host() or self._refuse_origin():
                return
            body = self._parse_json(raw)
            if body is None:
                return
            path = self.path.split("?", 1)[0]
            try:
                if path == "/api/ai-consent":
                    if set(body) - {"enabled", "scopes"} or not isinstance(body.get("enabled"), bool):
                        return self._json(400, {"error": "AI 동의 형식이 맞지 않는다"})
                    scopes = body.get("scopes", [])
                    if not isinstance(scopes, list) or any(not isinstance(s, str) for s in scopes):
                        return self._json(400, {"error": "AI 동의 범위 형식이 맞지 않는다"})
                    # 진행 중인 분석의 gate를 기다리지 않고 최신 동의부터 변경한다.
                    state = get().set_ai_consent(body["enabled"], scopes)
                    return self._json(200, {"ok": True, "ai_consent": state})
                with gate:
                    if path == "/api/reset":
                        if body.get("confirm") is not True:
                            return self._json(400, {"error": "처음부터 다시 하려면 확인이 필요하다"})
                        reset()
                        return self._json(200, {"ok": True, "state": get().snapshot()})
                    s = get()
                    actions = {
                        "/api/connect": lambda: s.connect([str(x) for x in body.get("consents") or []],
                                                          body.get("ai_consent", False), body.get("ai_merchant", False))
                        if "ai_consent" in body or "ai_merchant" in body else s.connect([str(x) for x in body.get("consents") or []]),
                        "/api/answer": lambda: s.answer(str(body.get("question_id", "")), [str(x) for x in body.get("choices") or []],
                                                        str(body.get("text", ""))),
                        "/api/onboarding": lambda: s.perform("onboarding", body["request_id"]) if "request_id" in body else s.onboarding(),
                        "/api/goal": lambda: s.set_goal(str(body.get("name", "")), int(body.get("amount")), str(body.get("deadline", "")),
                                                        int(body.get("current_saved"))),
                        "/api/advance": lambda: s.perform("advance", body["request_id"]) if "request_id" in body else s.advance(),
                        "/api/comment": lambda: s.comment(str(body.get("tx_id", "")), str(body.get("text", ""))),
                        "/api/react": lambda: s.react(str(body.get("proposal_id", "")), str(body.get("decision", ""))),
                    }
                    act = actions.get(path)
                    if act is None:
                        return self._json(404, {"error": "없는 주소"})
                    ok = act()
                    return self._json(200 if ok else 409, {"ok": bool(ok), "state": s.snapshot()})
            except (TypeError, ValueError):
                return self._json(400, {"error": "값의 형식이 맞지 않는다"})
            except Exception as e:  # noqa: BLE001  같은 이유
                print(f"[coach 화면] 요청 처리 중 오류: {e.__class__.__name__}")
                return self._json(500, {"error": "서버에 문제가 생겼다"})

    return Handler


def make_server(factory: Callable[[], AppSession], port: int = 8766) -> ThreadingHTTPServer:
    """서버를 만든다 (127.0.0.1 에만 연다). 시험에서 포트 0 으로 불러 쓸 수 있다."""
    box = {"s": factory()}

    def reset() -> None:
        box["s"].erase()                       # 저장 파일의 데이터도 지운다. 안 지우면 새 세션이 옛 데이터를 이어 받는다
        box["s"] = factory()

    # 연결은 스레드로 받고, 세션·저장소를 쓰는 일은 gate 로 한 번에 하나만 한다 (저장소 연결은 check_same_thread=False)
    return ThreadingHTTPServer((HOST, port), make_handler(lambda: box["s"], reset))


def serve(factory: Callable[[], AppSession], port: int = 8766) -> None:
    httpd = make_server(factory, port)
    print(f"coach 화면: http://{HOST}:{httpd.server_address[1]}  (끄려면 Ctrl+C)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
