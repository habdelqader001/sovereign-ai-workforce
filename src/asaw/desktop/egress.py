"""The only way out of a desktop: a small proxy on the host that lets listed sites through and nothing else.

The desktop has no network interface, so a program that ignores the proxy settings reaches nothing. Here each new
connection is checked by name against the sites the run was allowed, by port (443 and, for plain pages, 80), and by the
address the name resolves to: private, loopback and link-local addresses are refused, so a listed name cannot be pointed
at this network. The connection then goes to the address that was checked. Every request, passed or refused, is reported
to the run. What travels inside an encrypted connection is not seen: allowing a site means allowing data to go to it.
"""
from __future__ import annotations

import ipaddress
import os
import re
import select
import socket
import threading
import time
from pathlib import Path
from typing import Any, Callable

_HOST = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+$")


def check_site(site: str) -> str:
    """A site as it may be listed: a host name ("example.com", which covers its subdomains only as "*.example.com")."""
    name = site.strip().lower().rstrip(".")
    bare = name[2:] if name.startswith("*.") else name
    try:
        ipaddress.ip_address(bare)
    except ValueError:
        if _HOST.match(bare):
            return name
    raise ValueError(f"not a site name: {site!r}")


def listed(host: str, sites: list[str]) -> bool:
    host = host.lower().rstrip(".")
    return any(host == s or (s.startswith("*.") and host.endswith(s[1:])) for s in sites)


def public_address(host: str, port: int) -> str:
    """An address of `host` that is on the internet. OSError when it has none, or when any of them is not."""
    found = [info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]
    for address in found:
        if not ipaddress.ip_address(address.split("%")[0]).is_global:
            raise OSError("it resolves to an address that is not on the internet")
    if not found:
        raise OSError("it has no address")
    return found[0]


class Egress:
    def __init__(self, path: Path, sites: list[str], on_request: Callable[[dict[str, Any]], None] | None = None,
                 internal: dict[str, str] | None = None):
        """`internal` names sites of this network with the address they are at ("erp.example": "10.0.0.5:8080"). Only the
        operator's settings can name one: every other listed site must be on the internet."""
        self.path, self.sites = path, [check_site(s) for s in sites]
        self.internal = {check_site(k): str(v) for k, v in (internal or {}).items()}
        self.report = on_request or (lambda _: None)
        self.seen: list[dict[str, Any]] = []
        self._server: socket.socket | None = None

    def start(self) -> None:
        self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server.bind(str(self.path))
        os.chmod(self.path, 0o600)
        self._server.listen(64)
        threading.Thread(target=self._accept, args=(self._server,), daemon=True, name="desktop-egress").start()

    def stop(self) -> None:
        if self._server:
            self._server.close()
            self._server = None

    def _accept(self, server: socket.socket) -> None:
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _note(self, host: str, port: int, allowed: bool, why: str) -> None:
        entry = {"site": host[:253], "port": port, "allowed": allowed, "why": why}
        if len(self.seen) < 2000:
            self.seen.append(entry)
        self.report(entry)

    def _serve(self, conn: socket.socket) -> None:
        out = None
        try:
            conn.settimeout(20)
            head = b""
            while b"\r\n\r\n" not in head:
                piece = conn.recv(4096)
                if not piece or len(head) > 32768:
                    return
                head += piece
            first, rest = head.split(b"\r\n", 1)
            method, target, *_ = first.decode("latin-1").split(" ") + ["", ""]
            if method == "CONNECT":
                host, _, port_text = target.rpartition(":")
                port, forward = int(port_text or 0), head.split(b"\r\n\r\n", 1)[1]
            else:                                                   # a plain page: http://host[:port]/path
                m = re.match(r"^http://([^/:]+)(?::(\d+))?(/.*)?$", target)
                if not m:
                    conn.sendall(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
                    return
                host, port = m.group(1), int(m.group(2) or 80)
                # one request per connection, so that the next one is checked again
                lines = [l for l in rest.split(b"\r\n\r\n", 1)[0].split(b"\r\n") if not l.lower().startswith((b"proxy-", b"connection:"))]
                forward = f"{method} {m.group(3) or '/'} HTTP/1.1\r\n".encode("latin-1") + b"\r\n".join(lines) + b"\r\nConnection: close\r\n\r\n" + head.split(b"\r\n\r\n", 1)[1]
            why = "" if listed(host, self.sites) else "the site is not on this run's list"
            inside = self.internal.get(host.lower()) if not why else None
            if not why and not inside and port != (443 if method == "CONNECT" else 80):
                why = f"port {port} is not allowed"
            address, at = "", port
            if inside:
                address, _, own = inside.partition(":")
                at = int(own or port)
            elif not why:
                try:
                    address = public_address(host, port)
                except (OSError, UnicodeError) as exc:
                    why = str(exc) or "it could not be resolved"
            self._note(host, port, not why, why or "listed")
            if why:
                body = f"This desktop may not open {host}: {why}.".encode()
                conn.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Type: text/plain\r\nConnection: close\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
                return
            out = socket.create_connection((address, at), timeout=15)
            if method == "CONNECT":
                conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            if forward:
                out.sendall(forward)
            self._copy(conn, out)
        except (OSError, ValueError):
            pass
        finally:
            conn.close()
            if out:
                out.close()

    @staticmethod
    def _copy(a: socket.socket, b: socket.socket, idle: float = 120) -> None:
        a.settimeout(None)
        b.settimeout(None)
        last = time.monotonic()
        while time.monotonic() - last < idle:
            for s in select.select([a, b], [], [], 5)[0]:
                data = s.recv(65536)
                if not data:
                    return
                (b if s is a else a).sendall(data)
                last = time.monotonic()
