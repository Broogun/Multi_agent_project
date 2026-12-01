"""라이브 데모 서버 (표준 라이브러리만). 화면 한 장(static/index.html)과 JSON API.

GET  /                화면
GET  /api/state       세션 상태 (화면이 1초마다 읽는다)
POST /api/next        다음 피드백 시작
POST /api/answer      {"answer": "..."}  에이전트 질문에 답
POST /api/react       {"decisions": [{"index": 0, "decision": "수락"}], "goal": {...} | null}
POST /api/record      {"text": "..."}  기록 남기기
POST /api/reset       세션 처음부터
로컬에서만 연다 (127.0.0.1). 비밀값은 .env 에서 읽고 화면·응답에 넣지 않는다.
"""
from __future__ import annotations

import json
import pathlib
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .session import LiveSession

STATIC = pathlib.Path(__file__).with_name("static")


def make_handler(get: Callable[[], LiveSession], reset: Callable[[], None]):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):          # 요청 로그는 조용히
            pass

        def _json(self, code: int, body: dict) -> None:
            data = json.dumps(body, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                data = (STATIC / "index.html").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            elif self.path == "/api/state":
                self._json(200, get().snapshot())
            else:
                self._json(404, {"error": "없는 주소"})

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(n) or b"{}") if n else {}
            except json.JSONDecodeError:
                return self._json(400, {"error": "JSON 형식이 아니다"})
            s = get()
            ok = {"/api/next": lambda: s.next_feedback(body.get("fixed_answers")),
                  "/api/answer": lambda: s.answer(str(body.get("answer", ""))),
                  "/api/react": lambda: s.react(list(body.get("decisions") or []), body.get("goal")),
                  "/api/record": lambda: s.record(str(body.get("text", ""))),
                  "/api/reset": lambda: (reset(), True)[1]}.get(self.path)
            if ok is None:
                return self._json(404, {"error": "없는 주소"})
            done = ok()
            self._json(200 if done else 409, {"ok": bool(done), "state": get().snapshot()["state"]})

    return Handler


def serve(factory: Callable[[], LiveSession], port: int = 8765) -> None:
    box = {"s": factory()}

    def reset():
        box["s"] = factory()

    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(lambda: box["s"], reset))
    print(f"라이브 데모: http://127.0.0.1:{port}  (끄려면 Ctrl+C)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
