#!/usr/bin/env python3
"""Preview the dashboard from this checkout against an API that is already running.

The dashboard is one static file, but it only works next to the API (same origin). This serves
src/asaw/ui/static/index.html from this checkout on 127.0.0.1 and forwards /api/* and /healthz
to a running API, so a UI change can be looked at before it is synced to the DGX Spark:

    ssh -N -L 8700:127.0.0.1:8700 <spark>          # tunnel to the API (or a throwaway instance)
    scripts/build_ui.py && scripts/ui_preview.py   # then open http://localhost:8790/

    scripts/ui_preview.py --port 8790 --api http://127.0.0.1:8700

It binds to loopback only, forwards to a loopback address only, and stores nothing. The API
token travels in the Authorization header exactly as the browser sent it. Standard library only.
"""
from __future__ import annotations

import argparse
import http.client
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

INDEX = Path(__file__).resolve().parents[1] / "src" / "asaw" / "ui" / "static" / "index.html"
FORWARD_HEADERS = ("authorization", "x-approver-token", "content-type", "accept")
LOOPBACK = ("127.0.0.1", "localhost", "::1")


class Handler(BaseHTTPRequestHandler):
    upstream_host = "127.0.0.1"
    upstream_port = 8700
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:      # one quiet line per request, never a header value
        sys.stderr.write("%s %s\n" % (self.command, self.path.split("?")[0]))

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _index(self) -> None:
        try:
            body = INDEX.read_bytes()
        except OSError:
            self._send(500, b"static/index.html is missing: run scripts/build_ui.py", "text/plain; charset=utf-8")
            return
        self._send(200, body, "text/html; charset=utf-8")

    def _forward(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        headers = {k: v for k, v in self.headers.items() if k.lower() in FORWARD_HEADERS}
        conn = http.client.HTTPConnection(self.upstream_host, self.upstream_port, timeout=120)
        try:
            conn.request(self.command, self.path, body=body, headers=headers)
            res = conn.getresponse()
            data = res.read()
        except OSError as exc:
            self._send(502, ('{"detail": "preview: the API at %s:%d did not answer (%s)"}'
                             % (self.upstream_host, self.upstream_port, type(exc).__name__)).encode(), "application/json")
            return
        finally:
            conn.close()
        self._send(res.status, data, res.getheader("Content-Type") or "application/json")

    def _route(self) -> None:
        path = urlsplit(self.path).path
        if path in ("/", "/index.html"):
            self._index()
        elif path.startswith("/api/") or path == "/healthz":
            self._forward()
        else:
            self._send(404, b'{"detail": "not found"}', "application/json")

    do_GET = do_POST = do_HEAD = _route


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=8790, help="local port for the preview (default 8790)")
    ap.add_argument("--api", default="http://127.0.0.1:8700", help="running API to forward to (loopback only)")
    args = ap.parse_args()
    target = urlsplit(args.api)
    if target.scheme != "http" or target.hostname not in LOOPBACK:
        print("--api must be an http:// address on this machine (use an SSH tunnel to reach the Spark)", file=sys.stderr)
        return 2
    Handler.upstream_host = target.hostname
    Handler.upstream_port = target.port or 80
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"preview: http://localhost:{args.port}/  ->  API at {args.api}  (Ctrl-C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
