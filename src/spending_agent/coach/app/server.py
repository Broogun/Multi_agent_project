"""coach 화면 서버 (표준 라이브러리만). 화면 한 장(static/index.html)과 JSON API.

GET  /                 화면
GET  /api/state        세션 상태
POST /api/connect      {"consents": ["거래", ...]}
POST /api/answer       {"question_id": "Q1", "choices": [...], "text": "..."}
POST /api/onboarding   보고서·목표안 만들기
POST /api/goal         {"name", "amount", "deadline", "current_saved"}
POST /api/advance      하루 넘기기 (피드백 날이면 주간·월간이 돈다)
POST /api/comment      {"tx_id": "T...", "text": "..."}
POST /api/react        {"proposal_id": "P1", "decision": "수락|보류|거절"}
POST /api/reset        처음부터
로컬에서만 연다 (127.0.0.1). 비밀값은 .env 에서 읽고 화면·응답에 넣지 않는다.
"""
from __future__ import annotations

import json
import pathlib
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer

from .session import AppSession

STATIC = pathlib.Path(__file__).with_name("static")


def make_handler(get: Callable[[], AppSession], reset: Callable[[], None]):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, code: int, data: bytes, kind: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _json(self, code: int, body: dict) -> None:
            self._send(code, json.dumps(body, ensure_ascii=False, default=str).encode("utf-8"), "application/json; charset=utf-8")

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
            elif self.path == "/api/state":
                self._json(200, get().snapshot())
            else:
                self._json(404, {"error": "없는 주소"})

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(n) or b"{}") if n else {}
            except (json.JSONDecodeError, UnicodeDecodeError):
                return self._json(400, {"error": "JSON 형식이 아니다"})
            if not isinstance(body, dict):
                return self._json(400, {"error": "JSON 객체가 아니다"})
            if self.path == "/api/reset":
                reset()
                return self._json(200, {"ok": True, "state": get().snapshot()})
            s = get()
            try:
                actions = {
                    "/api/connect": lambda: s.connect([str(x) for x in body.get("consents") or []]),
                    "/api/answer": lambda: s.answer(str(body.get("question_id", "")), [str(x) for x in body.get("choices") or []],
                                                    str(body.get("text", ""))),
                    "/api/onboarding": s.onboarding,
                    "/api/goal": lambda: s.set_goal(str(body.get("name", "")), int(body.get("amount")), str(body.get("deadline", "")),
                                                    int(body.get("current_saved"))),
                    "/api/advance": s.advance,
                    "/api/comment": lambda: s.comment(str(body.get("tx_id", "")), str(body.get("text", ""))),
                    "/api/react": lambda: s.react(str(body.get("proposal_id", "")), str(body.get("decision", ""))),
                }
                act = actions.get(self.path)
                if act is None:
                    return self._json(404, {"error": "없는 주소"})
                ok = act()
            except (TypeError, ValueError):
                return self._json(400, {"error": "값의 형식이 맞지 않는다"})
            self._json(200 if ok else 409, {"ok": bool(ok), "state": s.snapshot()})

    return Handler


def serve(factory: Callable[[], AppSession], port: int = 8766) -> None:
    box = {"s": factory()}

    def reset() -> None:
        box["s"] = factory()

    # 한 번에 한 요청만 받는다: 저장소(SQLite)는 만든 스레드에서만 쓸 수 있고, 로컬에서 한 명이 쓰는 화면이다
    httpd = HTTPServer(("127.0.0.1", port), make_handler(lambda: box["s"], reset))
    print(f"coach 화면: http://127.0.0.1:{port}  (끄려면 Ctrl+C)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
