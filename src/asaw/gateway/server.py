"""The gateway's HTTP side: the dashboard page, a small API under /gateway, and the proxy to the Spark.

It listens on this computer only (127.0.0.1 and ::1). What protects it from other programs and web pages on it:

  * Host header: only "localhost:<port>" and "127.0.0.1:<port>" are served, so a foreign name that
    was made to resolve to this computer (DNS rebinding) gets nothing.
  * Session cookie: HttpOnly and SameSite=Strict. Page scripts cannot read it and other sites'
    requests do not carry it. It is issued for a one-time code that only the launcher can obtain.
  * Every /gateway and /api request must carry the header "X-ASAW-Gateway: 1" and, when the browser
    states where it comes from (Origin, Sec-Fetch-Site), it must be this very page. A form or a
    script on another site cannot send that.
  * The page's scripts never see an API key: the gateway adds the keys on the way to the Spark and
    removes anything key-like the browser might have sent itself.
"""
from __future__ import annotations

import errno
import hmac
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterable, List, Optional, Tuple
from urllib.parse import urlsplit

from . import __version__, install, releases, windows
from .core import TICKET_TTL, Gateway, is_approver_route
from .store import SESSION_MAX_AGE, control_key, default_secret_store, home, write_private
from .store import digest as store_digest

COOKIE = "asaw_gateway"
MAX_BODY = 2 * 1024 * 1024
# One uploaded document travels as the body of one request. The Spark's API applies its own limit
# per file (5 MB unless configured otherwise); this is only the most the gateway will carry.
UPLOAD_ROUTE = re.compile(r"^/api/uploads/[A-Za-z0-9-]{1,40}/files(/[A-Za-z0-9][A-Za-z0-9._-]{0,79}/parts)?$")
MAX_UPLOAD_BODY = 64 * 1024 * 1024
DEFAULT_PORT = 8780
QUESTION = re.compile(r"^[0-9a-f]{32}\Z")
INDEX = Path(__file__).resolve().parents[1] / "ui" / "static" / "index.html"
PAGE_POLICY = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; "
               "img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


class _Reply(Exception):
    """Ends request handling with this answer."""

    def __init__(self, status: int, detail: str, code: Optional[str] = None) -> None:
        super().__init__(detail)
        self.status = status
        self.payload = {"detail": detail}
        if code:
            self.payload["gateway"] = code


def proof(control: str, port: int, question: str) -> str:
    """The answer to a question that only this person's own gateway can give, because it knows control.key. Whoever starts or
    asks the gateway wants it before that key or the browser goes there: another program on this computer can sit on the
    port. The port is part of the answer, so it cannot have the question answered by the real gateway on another one."""
    return hmac.new(control.encode("utf-8"), ("asaw-gateway %d %s" % (port, question)).encode("utf-8"), "sha256").hexdigest()


def approver_subject(body: bytes) -> dict:
    """What an approver request is about, for the audit line: the model or the decision. Never the free text."""
    try:
        data = json.loads(body.decode("utf-8")) if body else {}
    except (ValueError, UnicodeDecodeError):
        return {}
    out = {}
    if isinstance(data, dict):
        if isinstance(data.get("model"), str) and data["model"]:
            out["model"] = data["model"][:200]
        if isinstance(data.get("approve"), bool):
            out["approve"] = data["approve"]
    return out


class GatewayServer(ThreadingHTTPServer):
    daemon_threads = True
    # No other program may listen on the same port at the same time. On Windows that is what "reuse the address" allows, so
    # there the gateway asks for the opposite; elsewhere it only means that the port is free again at once after a restart.
    allow_reuse_address, allow_reuse_port = not windows.NT, False

    def server_bind(self) -> None:
        if windows.NT:
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)       # type: ignore[attr-defined]
        super().server_bind()

    def handle_error(self, request: Any, client_address: Any) -> None:
        if not isinstance(sys.exc_info()[1], ConnectionError):         # a browser that closes a connection is nothing to write down
            super().handle_error(request, client_address)

    def __init__(self, port: int, gw: Gateway, control: str, address: str = "127.0.0.1") -> None:
        self.address_family = socket.AF_INET6 if ":" in address else socket.AF_INET
        super().__init__((address, port), Handler)
        self.gw = gw
        self.control = control
        self.port = self.server_address[1]
        self.hosts = {"localhost:%d" % self.port, "127.0.0.1:%d" % self.port}
        self.origins = {"http://" + host for host in self.hosts}
        self.index = INDEX


NO_IPV6 = {getattr(errno, name) for name in ("EAFNOSUPPORT", "EADDRNOTAVAIL", "EPROTONOSUPPORT") if hasattr(errno, name)}


def listen(port: int, gw: Gateway, control: str) -> List[GatewayServer]:
    """The gateway on both addresses that "localhost" stands for. A browser tries ::1 first, so a program that sat there could
    pass for the dashboard: it is both or none, but for a computer that has no IPv6. Raises OSError when a port is taken."""
    first = GatewayServer(port, gw, control)
    try:
        return [first, GatewayServer(first.port, gw, control, "::1")]
    except OSError as exc:
        if exc.errno in NO_IPV6:
            return [first]
        first.server_close()
        raise


def taken(port: int) -> bool:
    """Does something listen on this port already, on either address?"""
    for family, address in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        try:
            with socket.socket(family, socket.SOCK_STREAM) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE if windows.NT else socket.SO_REUSEADDR, 1)       # type: ignore[attr-defined]
                sock.bind((address, port))
        except OSError as exc:
            if family == socket.AF_INET or exc.errno not in NO_IPV6:
                return True
    return False


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "asaw-gateway/" + __version__
    sys_version = ""
    server: GatewayServer

    def log_message(self, fmt: str, *args: Any) -> None:               # no access log: nothing here needs one
        return

    # ------------------------------------------------------------------ answers
    def _send(self, status: int, body: bytes, ctype: str, extra: Iterable[Tuple[str, str]] = ()) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for key, value in extra:
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, payload: Any, extra: Iterable[Tuple[str, str]] = ()) -> None:
        self._send(status, json.dumps(payload).encode("utf-8"), "application/json", extra)

    def _cookie_header(self, value: str, max_age: int) -> Tuple[str, str]:
        return ("Set-Cookie", "%s=%s; Path=/; HttpOnly; SameSite=Strict; Max-Age=%d" % (COOKIE, value, max_age))

    # ------------------------------------------------------------------ what came in
    def _read_body(self, limit: int = MAX_BODY) -> bytes:
        raw = self.headers.get("Content-Length")
        if raw is None:
            if self.headers.get("Transfer-Encoding"):
                self.close_connection = True
                raise _Reply(411, "Send a Content-Length.")
            return b""
        try:
            size = int(raw)
        except ValueError:
            self.close_connection = True
            raise _Reply(400, "Bad Content-Length.")
        if size < 0 or size > limit:
            self.close_connection = True
            raise _Reply(413, "The request is too large.")
        return self.rfile.read(size) if size else b""

    @staticmethod
    def _object(body: bytes) -> dict:
        try:
            data = json.loads(body.decode("utf-8")) if body else {}
        except (ValueError, UnicodeDecodeError):
            raise _Reply(400, "The request body is not valid JSON.")
        if not isinstance(data, dict):
            raise _Reply(400, "The request body must be a JSON object.")
        return data

    def _session_value(self) -> Optional[str]:
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        jar: cookies.SimpleCookie = cookies.SimpleCookie()
        try:
            jar.load(raw)
        except cookies.CookieError:
            return None
        morsel = jar.get(COOKIE)
        return morsel.value if morsel else None

    def _from_this_page(self) -> bool:
        """The request was made by the dashboard's own script, not by another site or a plain link."""
        if self.headers.get("X-ASAW-Gateway") != "1":
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin not in self.server.origins:
            return False
        site = self.headers.get("Sec-Fetch-Site")
        return site is None or site in ("same-origin", "none")

    # ------------------------------------------------------------------ routing
    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")

    def _refuse_method(self) -> None:
        self.close_connection = True
        self._json(405, {"detail": "Method not allowed."})

    do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_HEAD = _refuse_method     # type: ignore[assignment]

    def _handle(self, method: str) -> None:
        try:
            self._route(method)
        except _Reply as reply:
            self._json(reply.status, reply.payload)
        except ConnectionError:                                        # the browser has gone meanwhile
            self.close_connection = True
        except Exception as exc:                                       # reported in the log, never as a stack trace to the page
            self.server.gw.log("request_failed", path=urlsplit(self.path).path, error="%s: %s" % (type(exc).__name__, exc))
            try:
                self.close_connection = True
                self._json(500, {"detail": "The gateway hit an unexpected problem. See gateway.log.", "gateway": "internal"})
            except OSError:
                pass

    def _route(self, method: str) -> None:
        gw = self.server.gw
        if (self.headers.get("Host") or "").lower() not in self.server.hosts:
            self.close_connection = True
            raise _Reply(403, "This address is not served here.")
        parts = urlsplit(self.path)
        path = parts.path
        upload = method == "POST" and bool(UPLOAD_ROUTE.match(path))
        if upload:
            # A large body is read only from a signed-in dashboard page; anyone else is answered before a byte of it is taken.
            if not self._from_this_page():
                self.close_connection = True
                raise _Reply(403, "This request did not come from the dashboard page.", "origin")
            if not gw.sessions.check(self._session_value()):
                self.close_connection = True
                raise _Reply(401, "This browser is not signed in to the gateway.", "session")
        body = self._read_body(MAX_UPLOAD_BODY if upload else MAX_BODY) if method == "POST" else b""

        if method == "GET" and path in ("/", "/index.html"):
            return self._page()
        if method == "GET" and path == "/healthz":
            said = {"ok": True, "service": "asaw-gateway", "version": __version__, "app": releases.version_of(install.source_root())}
            question = self.headers.get("X-ASAW-Ask") or ""
            if QUESTION.match(question):
                said["proof"] = proof(self.server.control, self.server.port, question)
            return self._json(200, said)
        if path.startswith("/gateway/control/"):
            return self._control(method, path)
        if not (path.startswith("/gateway/") or path.startswith("/api/")):
            raise _Reply(404, "Not found.")
        if not self._from_this_page():
            raise _Reply(403, "This request did not come from the dashboard page.", "origin")

        value = self._session_value()
        session = gw.sessions.check(value)
        if session:
            gw.touch()
        if path.startswith("/gateway/"):
            return self._gateway(method, path, body, session, value)
        if not session:
            raise _Reply(401, "This browser is not signed in to the gateway.", "session")
        return self._proxy(method, path, parts.query, body, session)

    # ------------------------------------------------------------------ the page
    def _page(self) -> None:
        try:
            data = self.server.index.read_bytes()
        except OSError:
            raise _Reply(500, "The dashboard file is missing. Run scripts/build_ui.py.")
        self._send(200, data, "text/html; charset=utf-8", [
            ("Content-Security-Policy", PAGE_POLICY), ("X-Frame-Options", "DENY"), ("Cross-Origin-Opener-Policy", "same-origin")])

    # ------------------------------------------------------------------ the launcher's side door
    def _control(self, method: str, path: str) -> None:
        given = self.headers.get("X-ASAW-Control") or ""
        if method != "POST" or not hmac.compare_digest(given.encode(), self.server.control.encode()):
            raise _Reply(403, "Not allowed.")
        gw = self.server.gw
        if path == "/gateway/control/launch-code":
            return self._json(200, {"code": gw.mint_launch_code()})
        if path == "/gateway/control/status":
            state = gw.public_state(True)
            return self._json(200, {"pid": os.getpid(), "port": self.server.port, "version": __version__, "sessions": gw.sessions.count(),
                                    "browsers": gw.sessions.listing(), "connection": state["connection"], "sparks": state["sparks"],
                                    "keys_kept_in": gw.secrets.kind, "app_update": gw.app_update.status()})
        if path == "/gateway/control/app-update":
            try:
                return self._json(200, {"ok": True, "next": gw.app_update_now()})
            except ValueError as exc:
                raise _Reply(400, str(exc))
        if path == "/gateway/control/stop":
            self._json(200, {"ok": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return None
        raise _Reply(404, "Not found.")

    # ------------------------------------------------------------------ /gateway: sign-in, discovery, connection
    def _gateway(self, method: str, path: str, body: bytes, session: Optional[str], value: Optional[str]) -> None:
        gw = self.server.gw
        if path == "/gateway/state" and method == "GET":
            if session and gw.scan.get("finished") is None:
                gw.discover()                                          # the first look around starts with the first signed-in page
            if session:
                gw.peek_if_due()                                       # is the connected Spark behind this computer's copy of the app? (reading only)
                gw.releases_if_due()                                   # is there a new published version? (one question to GitHub, every six hours at most)
            return self._json(200, gw.public_state(bool(session)))
        if method != "POST":
            raise _Reply(405, "Method not allowed.")
        data = self._object(body)

        if path == "/gateway/session/launch":
            if not gw.allow("launch", 10, 60):
                raise _Reply(429, "Too many attempts. Wait a minute.")
            if not gw.redeem_launch_code(data.get("code") or ""):
                raise _Reply(403, "This sign-in link has expired or was already used. Open the dashboard again the way you started it.", "launch")
            fresh = gw.sessions.create()
            gw.log("browser_signed_in", browser=store_digest(fresh)[:8])
            gw.discover()
            return self._json(200, {"ok": True}, [self._cookie_header(fresh, SESSION_MAX_AGE)])

        if not session:
            raise _Reply(401, "This browser is not signed in to the gateway.", "session")

        if path == "/gateway/session/logout":
            gw.sessions.revoke(value)
            gw.log("browser_signed_out", browser=session[:8])
            return self._json(200, {"ok": True}, [self._cookie_header("", 0)])
        if path == "/gateway/discover":
            return self._json(200, {"ok": True, "started": gw.discover(sweep=bool(data.get("sweep")))})
        if path == "/gateway/sparks/add":
            try:
                return self._json(200, {"ok": True, "id": gw.add_manual(str(data.get("host") or "").strip())})
            except ValueError as exc:
                raise _Reply(400, str(exc))
        if path == "/gateway/sparks/forget":
            gw.forget(str(data.get("id") or ""))
            return self._json(200, {"ok": True})
        if path == "/gateway/connect":
            spark_id = str(data.get("id") or "")
            if not gw.registry.get(spark_id) and spark_id not in gw.new:
                raise _Reply(404, "That Spark is not on the list any more. Search again.")
            if "path" in data:                                       # the folder of the app on that Spark, as typed on the connect screen
                try:
                    gw.set_remote_dir(spark_id, data.get("path") if isinstance(data.get("path"), str) else "")
                except ValueError as exc:
                    raise _Reply(400, str(exc))
            gw.connect(spark_id)
            return self._json(200, {"ok": True})
        if path == "/gateway/install/plan":
            # Reads on the Spark, changes nothing. The answer lists every step; it has to come back with /gateway/install/start.
            if not gw.allow("install-plan", 20, 60):
                raise _Reply(429, "Too many requests. Wait a minute.")
            try:
                return self._json(200, gw.install_plan(str(data.get("id") or ""), data.get("path") if isinstance(data.get("path"), str) else None,
                                                       model=data.get("model") is True))
            except ValueError as exc:
                raise _Reply(400, str(exc))
        if path == "/gateway/install/start":
            if not gw.allow("install-start", 6, 300):
                raise _Reply(429, "Too many installations were started. Wait a few minutes.")
            try:
                gw.install_start(str(data.get("id") or ""), str(data.get("plan") or ""), data.get("password") or "", model=data.get("model") is True)
            except ValueError as exc:
                raise _Reply(400, str(exc))
            gw.log("install_confirmed", spark=str(data.get("id") or ""), browser=session[:8])
            return self._json(200, {"ok": True})
        if path == "/gateway/install/auto":
            # "Set up this Spark": look, fix what needs administrator rights (with the password, once), copy, set up, connect.
            if not gw.allow("install-start", 6, 300):
                raise _Reply(429, "Too many installations were started. Wait a few minutes.")
            try:
                gw.install_auto(str(data.get("id") or ""), data.get("path") if isinstance(data.get("path"), str) else None,
                                data.get("password") or "", model=data.get("model") is True)
            except ValueError as exc:
                raise _Reply(400, str(exc))
            gw.log("install_confirmed", spark=str(data.get("id") or ""), browser=session[:8], auto=True)
            return self._json(200, {"ok": True})
        if path == "/gateway/restart/check":
            try:
                return self._json(200, gw.restart_check())
            except ValueError as exc:
                raise _Reply(400, str(exc))
        if path == "/gateway/restart/start":
            if not gw.allow("restart", 4, 300):
                raise _Reply(429, "Too many restarts were asked for. Wait a few minutes.")
            try:
                gw.restart_start(data.get("password") or "", force=data.get("force") is True)
            except ValueError as exc:
                raise _Reply(400, str(exc))
            gw.log("restart_confirmed", browser=session[:8])
            return self._json(200, {"ok": True})
        if path == "/gateway/tailscale/status":
            if not gw.allow("tailscale-status", 30, 60):
                raise _Reply(429, "Too many requests. Wait a minute.")
            try:
                return self._json(200, gw.tailscale_status())
            except ValueError as exc:
                raise _Reply(400, str(exc))
        if path in ("/gateway/tailscale/up", "/gateway/tailscale/down"):
            # The auth key and the password go to the Spark for this one action; neither is kept or logged.
            if not gw.allow("tailscale-change", 6, 300):
                raise _Reply(429, "Too many Tailscale changes were asked for. Wait a few minutes.")
            gw.log("tailscale_confirmed", browser=session[:8], action=path.rsplit("/", 1)[1])
            try:
                if path.endswith("/up"):
                    key = data.get("key")
                    return self._json(200, gw.tailscale_up(key if isinstance(key, str) else "", data.get("password") or "", ssh_key=data.get("ssh_key") is True,
                                                               finish_update=data.get("finish_update") is True))
                return self._json(200, gw.tailscale_down(logout=data.get("logout") is True, stop_service=data.get("stop") is True,
                                                         password=data.get("password") or ""))
            except ValueError as exc:
                raise _Reply(400, str(exc))
        if path == "/gateway/install/stop":
            return self._json(200, {"ok": True, "stopped": gw.install_stop()})
        if path == "/gateway/update/check":
            # Reads on the Spark, changes nothing. The answer lists what would change; it has to come back with /gateway/update/start.
            if not gw.allow("update-check", 20, 60):
                raise _Reply(429, "Too many requests. Wait a minute.")
            version = data.get("version")
            if version is not None and not releases.valid(version):
                raise _Reply(400, "That is not a version.")
            try:
                return self._json(200, gw.update_check(version))
            except ValueError as exc:
                raise _Reply(400, str(exc))
        if path == "/gateway/update/start":
            if not gw.allow("update-start", 6, 300):
                raise _Reply(429, "Too many updates were started. Wait a few minutes.")
            try:
                gw.update_start(str(data.get("plan") or ""), force=data.get("force") is True)
            except ValueError as exc:
                raise _Reply(400, str(exc))
            gw.log("update_confirmed", browser=session[:8], forced=data.get("force") is True)
            return self._json(200, {"ok": True})
        if path == "/gateway/update/seen":
            gw.update_seen()
            return self._json(200, {"ok": True})
        if path == "/gateway/releases":
            # The versions that are known; with "refresh" GitHub is asked first.
            if data.get("refresh") is True:
                if not gw.allow("releases", 6, 60):
                    raise _Reply(429, "GitHub was just asked. Wait a minute.")
                return self._json(200, gw.releases_refresh())
            return self._json(200, gw.versions(full=True))
        if path == "/gateway/releases/auto":
            gw.releases.set_auto(data.get("on") is True)
            return self._json(200, {"ok": True, "auto": gw.releases.auto})
        if path == "/gateway/app-update/now":
            if not gw.allow("app-update", 4, 300):
                raise _Reply(429, "Too many requests. Wait a few minutes.")
            try:
                next_step = gw.app_update_now()
            except ValueError as exc:
                raise _Reply(400, str(exc))
            gw.log("app_update_asked", browser=session[:8], next=next_step)
            return self._json(200, {"ok": True, "next": next_step})
        if path == "/gateway/app-update/auto":
            gw.app_update.set_auto(data.get("on") is True)
            return self._json(200, {"ok": True, "auto": gw.app_update.auto})
        if path == "/gateway/releases/dashboard":
            if not releases.valid(data.get("version")):
                raise _Reply(400, "That is not a version.")
            if not gw.allow("dashboard", 4, 300):
                raise _Reply(429, "Too many requests. Wait a few minutes.")
            try:
                gw.dashboard_use(data["version"])
            except ValueError as exc:
                raise _Reply(400, str(exc))
            return self._json(200, {"ok": True})
        if path == "/gateway/login":
            if not gw.allow("login", 6, 60):
                raise _Reply(429, "Too many sign-in attempts. Wait a minute and try again.")
            try:
                gw.login(str(data.get("id") or ""), str(data.get("username") or "").strip(), data.get("password") or "",
                         setup=data.get("setup") is True, model=data.get("model") is True)
            except ValueError as exc:
                raise _Reply(400, str(exc))
            return self._json(200, {"ok": True})
        if path == "/gateway/disconnect":
            gw.disconnect()
            return self._json(200, {"ok": True})
        if path == "/gateway/confirm":
            wanted = data.get("body")
            ticket = gw.issue_ticket(session, str(data.get("method") or ""), str(data.get("path") or ""),
                                     wanted.encode("utf-8") if isinstance(wanted, str) else b"")
            if not ticket:
                raise _Reply(400, "This request does not take a confirmation.")
            gw.log("approver_confirmed", path=str(data.get("path")), browser=session[:8])
            return self._json(200, {"ticket": ticket, "expires_in": TICKET_TTL})
        raise _Reply(404, "Not found.")

    # ------------------------------------------------------------------ /api: on to the Spark, with the keys added here
    def _proxy(self, method: str, path: str, query: str, body: bytes, session: str) -> None:
        gw = self.server.gw
        # Every approver request leaves a line in gateway.log: when, what, from which signed-in browser,
        # and what the Spark answered. A request without a valid confirmation is refused and logged too.
        approver = method == "POST" and is_approver_route(path)
        subject = approver_subject(body) if approver else {}
        if approver and not gw.redeem_ticket(self.headers.get("X-ASAW-Confirm") or "", session, method, path, body):
            gw.log("approver_refused", path=path, browser=session[:8], reason="no valid confirmation", **subject)
            raise _Reply(403, "This action needs a fresh confirmation. Open it again and confirm.", "confirm")
        status, headers, data = gw.forward(method, path + ("?" + query if query else ""), body if method == "POST" else None,
                                           self.headers.get("Content-Type"), self.headers.get("Accept"), approver)
        if approver:
            gw.log("approver_request", path=path, browser=session[:8], answer=status, **subject)
        ctype = next((v for k, v in headers if k.lower() == "content-type"), "application/octet-stream")
        extra = [(k, v) for k, v in headers if k.lower() == "content-disposition"]
        self._send(status, data, ctype, extra)


def runtime_path(root: Path) -> Path:
    return root / "gateway.json"


def serve(port: int = DEFAULT_PORT, root: Optional[Path] = None, announce: bool = True) -> int:
    """Run the gateway until it is told to stop. Returns a process exit code."""
    root = root or home()
    gw = Gateway(root, default_secret_store(root))
    servers: List[GatewayServer] = []
    for attempt in range(12 if windows.NT else 1):                # Windows gives the port of a gateway that has just ended free a moment later
        try:
            servers = listen(port, gw, control_key(root))
            break
        except OSError as exc:
            why = exc
            time.sleep(0.25 if windows.NT else 0)
    if not servers:
        print("The gateway could not listen on 127.0.0.1:%d (%s)." % (port, why))
        return 1
    server = servers[0]

    def start_again(version: str) -> None:
        """Hand over to the gateway of another version: a helper stops this one and starts that one on the same port."""
        tree = gw.releases.folder(version)
        if tree is None:
            raise releases.ReleaseError("The files of version %s are not complete on this computer." % version)
        here = str(Path(__file__).resolve().parents[2])
        env = dict(os.environ, PYTHONPATH=here)                        # the helper is this version's code: it is known to work
        with open(str(root / "gateway.out"), "a", encoding="utf-8") as out:
            subprocess.Popen([sys.executable, "-m", "asaw.gateway", "restart", "--port", str(server.port), "--to", str(tree / "src")], env=env, cwd=str(root),
                             stdin=subprocess.DEVNULL, stdout=out, stderr=out, **windows.APART)

    for other in servers[1:]:
        threading.Thread(target=other.serve_forever, kwargs={"poll_interval": 0.3}, daemon=True, name="second").start()

    gw.switcher = start_again
    gw.port = server.port
    write_private(runtime_path(root), json.dumps({"pid": os.getpid(), "port": server.port, "started": time.time()}) + "\n")
    threading.Thread(target=gw.watch, daemon=True, name="watch").start()
    if gw.sessions.count():
        gw.discover()                                                  # a browser is already signed in: go to its Spark

    def stop(*_: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, stop)
        except (ValueError, OSError):
            pass
    try:
        # Started in the background by the launcher, it must outlive the terminal window that started it.
        signal.signal(signal.SIGHUP, stop if os.isatty(0) else signal.SIG_IGN)
    except (ValueError, OSError, AttributeError):
        pass
    gw.log("gateway_started", port=server.port, keys_kept_in=gw.secrets.kind)
    if announce:
        print("Sovereign AI Workforce gateway on http://localhost:%d (this computer only)." % server.port, flush=True)
    try:
        server.serve_forever(poll_interval=0.3)
    finally:
        gw.close()
        for other in servers[1:]:
            other.shutdown()
        for one in servers:
            one.server_close()
        try:
            runtime_path(root).unlink()
        except OSError:
            pass
        gw.log("gateway_stopped")
    return 0
