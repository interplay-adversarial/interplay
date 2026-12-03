"""A local chat endpoint whose status, delay and body a test controls.

It binds 127.0.0.1 on an ephemeral port and answers ``POST /chat/completions``. Every request
is recorded (headers and arrival time). No test that uses it sends traffic anywhere else.
"""

import contextlib
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

GOOD = json.dumps(
    {"choices": [{"message": {"role": "assistant", "content": "hello"}, "finish_reason": "stop"}]}
).encode()


class FakeTarget:
    def __init__(self, *, status=200, delay=0.0, body=GOOD, headers=None, on_request=None):
        # status and delay may be a value or a function of the 0-based request number.
        self.status, self.delay, self.body = status, delay, body
        self.extra_headers = headers or {}
        self.on_request = on_request
        self.requests: list[dict] = []
        self._lock = threading.Lock()
        target = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                self.rfile.read(length)
                with target._lock:
                    number = len(target.requests)
                    target.requests.append(
                        {
                            "path": self.path,
                            "headers": {k.lower(): v for k, v in self.headers.items()},
                            "at": time.monotonic(),
                        }
                    )
                if target.on_request:
                    target.on_request(number)
                wait = target.delay(number) if callable(target.delay) else target.delay
                time.sleep(wait)
                code = target.status(number) if callable(target.status) else target.status
                payload = target.body(number) if callable(target.body) else target.body
                self.send_response(code)
                for name, value in target.extra_headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                with contextlib.suppress(OSError):
                    self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_address[1]}/chat/completions"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
