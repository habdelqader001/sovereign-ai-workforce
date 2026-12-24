"""The gateway's working parts: finding Sparks, one connection to one Spark, its keys, confirmations.

The connection is a small state machine that the dashboard shows as it moves:

    idle -> connecting (locate, signin, keys, start, open) -> connected
                 |                                               |
                 +-> needs_login -> connecting ...               +-> reconnecting -> connected
                 +-> error -> installing (copy, set up) -> connecting ...

    connected -> restarting -> connecting ...      (a restart of the Spark, asked for at the dashboard)
    connected -> updating -> connecting ...        (the app on the Spark brought up to date, see update.py)

A Spark without the app ends in "error" with what the connect screen needs to go on: the folder
that was looked in, and whether the app can be installed from this computer. Installing is a step
of its own that only starts from a plan the person has been shown (see install.py).

API keys exist in three places only: the Spark's own .env, this process's memory while it is
connected, and the keychain. No method here returns them to a caller outside this module except
`forward`, which puts them on the request it sends to the Spark.
"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import platform
import re
import secrets
import shlex
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from . import __version__, appupdate, install, netscan, releases, sshlink, tailnet, update, windows
from .store import PLACES, Registry, SecretStore, Sessions, move, read_json, write_private

APPROVER_ROUTES = (
    re.compile(r"^/api/models/(?:stage|approve|activate|reject|evaluate|evaluate/search)$"),
    re.compile(r"^/api/rollback$"),
    re.compile(r"^/api/approvals/\d+/decide$"),
    re.compile(r"^/api/assistant/commands/a[0-9a-f]{12}/run$"),      # the AI System Assistant may run a change
    re.compile(r"^/api/assistant/conversations/c[0-9a-f]{12}/full-control$"),   # it may work on the Spark's screen without asking
    re.compile(r"^/api/assistant/screen/setup$"),                    # builds the container for it, which downloads about 500 MB
    re.compile(r"^/api/jobs/job-\d{8}-\d{6}-[0-9a-f]{6}/desktop/allow$"),   # a step on a web site that can send or change something
    re.compile(r"^/api/jobs/job-\d{8}-\d{6}-[0-9a-f]{6}/ability/add$"),    # a run may add a tool to the sandbox, or write one for itself
    re.compile(r"^/api/abilities/[a-z]{2,20}/(?:add|remove)$"),
    re.compile(r"^/api/jobs/job-\d{8}-\d{6}-[0-9a-f]{6}/delete$"),    # a run goes for good, with its audit trail
)
AUTO_SWEEP_EVERY = 300     # the gateway knocks on a network's SSH ports by itself at most this often (seconds)
PAGE_IDLE = 120            # with no dashboard page asking for this long, a lost connection is not chased
TICKET_TTL = 60            # a confirmation is good for one request within a minute
LAUNCH_TTL = 120           # a launcher link signs a browser in within two minutes, once
UPSTREAM_TIMEOUT = 120
START_TIMEOUT = 600
PLAN_TTL = 600             # a list of installation steps can be confirmed for ten minutes, once
INSTALL_TIMEOUT = 45 * 60  # how long the gateway watches a setup before it says so
MODEL_INSTALL_TIMEOUT = 10 * 3600   # ...when the setup also downloads the model (about 37 GB)
RESTART_DOWN = 180         # a Spark that still runs this long after its restart was set did not restart
RESTART_UP = 15 * 60       # how long the gateway waits for it to come back
UPDATE_TIMEOUT = 8 * 60    # how long the gateway watches an update before it says so
UPDATE_PIP_TIMEOUT = 25 * 60   # ...when the update also installs Python packages
UPDATE_PEEK_EVERY = 600    # with a dashboard page open, the connected Spark is compared with this computer this often (seconds)
UPDATE_SHOWN_FOR = 3600    # how long the outcome of the last update is offered to the dashboard
FEATURES = ("install", "remote_dir", "auto_setup", "restart", "update", "releases", "app_update", "tailscale")


def is_approver_route(path: str) -> bool:
    """Requests the API accepts only with the approver token. A unit test keeps this list in step with the API."""
    return any(rule.match(path) for rule in APPROVER_ROUTES)


class _Stop(Exception):
    """This attempt was replaced by a newer one."""


class _Fail(Exception):
    def __init__(self, code: str, message: str, extra: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra or {}                 # further fields of the error the dashboard is shown


def _check_password(password: object) -> None:
    if not isinstance(password, str) or len(password) > 1024 or "\n" in password or "\r" in password:
        raise ValueError("That password cannot be used here.")


def _is_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
        return True
    except ValueError:
        return False


def _own_name(hostname: Any) -> str:
    """The Spark's own short name (spark-1a2b) from the host name it reports, or "" when it gives none worth showing."""
    if not isinstance(hostname, str) or not hostname or _is_ip(hostname):
        return ""
    short = hostname.split(".")[0]
    return short if netscan.valid_host(short) and short.lower() not in ("localhost", "ubuntu") else ""


class Gateway:
    def __init__(self, root: Path, secret_store: SecretStore, remote_dir: Optional[str] = None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.root = root
        self.registry = Registry(root)
        self.sessions = Sessions(root)
        self.secrets = secret_store
        self.remote_dir = remote_dir or os.environ.get("ASAW_GATEWAY_REMOTE_DIR") or sshlink.DEFAULT_REMOTE_DIR
        self.known_hosts = root / "known_hosts"
        self._sleep = sleep
        self._lock = threading.RLock()
        self._gen = 0
        self.conn: Dict[str, Any] = self._blank()
        self.found: Dict[str, dict] = {}
        self.new: Dict[str, dict] = {}
        self.scan: Dict[str, Any] = {"running": False, "finished": None, "sweep": False, "network": None, "note": None}
        self._tunnel: Optional[sshlink.Tunnel] = None
        self._tokens: Dict[str, str] = {}
        self._live: Optional[dict] = None           # the connected Spark: record, target and facts
        self._tickets: Dict[str, dict] = {}
        self._plans: Dict[str, dict] = {}           # installation plans that were shown and may be confirmed
        self._launch: Dict[str, float] = {}
        self._hits: Dict[str, List[float]] = {}
        self._swept: Dict[str, float] = {}          # network -> when its SSH ports were last tried
        self._page_seen = 0.0                       # when a signed-in dashboard page last asked for anything
        self._closing = False
        self._hint: Dict[str, Any] = {}             # the connected Spark compared with this computer's copy of the app
        self._peeking = False
        self._stamp_at = 0.0
        kept = read_json(root / "last_update.json", None)
        self._update_result: Optional[dict] = kept if isinstance(kept, dict) else None   # how the last update ended, until the dashboard has shown it
        self.releases = releases.Releases(root)
        self.switcher: Optional[Callable[[str], None]] = None     # starts the gateway again from another version (server.serve sets it)
        self.port: Optional[int] = None                              # where it listens (server.serve sets it)
        self.app_update = appupdate.updater(root, self.releases, self.log)   # the Mac or Windows app, when the gateway runs from it

    # ------------------------------------------------------------------ small helpers
    def _blank(self, auto: bool = True) -> Dict[str, Any]:
        return {"state": "idle", "spark": None, "step": None, "message": "", "error": None, "needs_login": None,
                "address": None, "since": time.time(), "started_system": False, "auto": auto, "install": None, "restart": None, "update": None}

    def log(self, event: str, **fields: Any) -> None:
        """One line per event in gateway.log. Callers pass names, states and addresses, never a key or a password."""
        line = json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": event, **fields}, default=str)
        path = self.root / "gateway.log"
        try:
            if path.exists() and path.stat().st_size > 1_000_000:
                move(path, Path(str(path) + ".1"))
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError:
            pass

    def touch(self) -> None:
        """A signed-in dashboard page is open and asking."""
        self._page_seen = time.time()

    def allow(self, name: str, limit: int, window: float) -> bool:
        """A plain rate limit: at most `limit` calls under this name per `window` seconds."""
        now = time.time()
        with self._lock:
            hits = [t for t in self._hits.get(name, []) if now - t < window]
            if len(hits) >= limit:
                self._hits[name] = hits
                return False
            hits.append(now)
            self._hits[name] = hits
            return True

    # ------------------------------------------------------------------ sign-in codes and confirmations
    def mint_launch_code(self) -> str:
        code = secrets.token_urlsafe(32)
        with self._lock:
            now = time.time()
            self._launch = {k: v for k, v in self._launch.items() if v > now}
            self._launch[hashlib.sha256(code.encode()).hexdigest()] = now + LAUNCH_TTL
        return code

    def redeem_launch_code(self, code: str) -> bool:
        if not isinstance(code, str) or not code or len(code) > 200:
            return False
        key = hashlib.sha256(code.encode()).hexdigest()
        with self._lock:
            expires = self._launch.pop(key, None)
        return bool(expires and expires > time.time())

    def issue_ticket(self, session: str, method: str, path: str, body: bytes) -> Optional[str]:
        """A one-time confirmation for exactly this request from exactly this browser."""
        if not is_approver_route(path) or method != "POST":
            return None
        ticket = secrets.token_urlsafe(32)
        with self._lock:
            now = time.time()
            self._tickets = {k: v for k, v in self._tickets.items() if v["expires"] > now}
            if len(self._tickets) >= 32:
                return None
            self._tickets[hashlib.sha256(ticket.encode()).hexdigest()] = {
                "session": session, "method": method, "path": path,
                "body": hashlib.sha256(body).hexdigest(), "expires": now + TICKET_TTL}
        return ticket

    def redeem_ticket(self, ticket: str, session: str, method: str, path: str, body: bytes) -> bool:
        if not isinstance(ticket, str) or not ticket or len(ticket) > 200:
            return False
        key = hashlib.sha256(ticket.encode()).hexdigest()
        with self._lock:
            item = self._tickets.pop(key, None)                      # used or not, it is gone
        if not item or item["expires"] <= time.time():
            return False
        return (hmac.compare_digest(item["session"], session) and item["method"] == method and item["path"] == path
                and hmac.compare_digest(item["body"], hashlib.sha256(body).hexdigest()))

    # ------------------------------------------------------------------ what the dashboard may see
    def public_state(self, authed: bool) -> Dict[str, Any]:
        base: Dict[str, Any] = {"gateway": {"version": __version__, "computer": platform.node().split(".")[0],
                                             "keys_kept_in": self.secrets.kind, "features": list(FEATURES), "system": "windows" if windows.NT else platform.system().lower(),
                                             "app": releases.version_of(install.source_root()),
                                             "opened_by": "app" if os.environ.get("ASAW_GATEWAY_APP") else "folder"}, "session": bool(authed)}
        if not authed:
            return base
        with self._lock:
            base["connection"] = json.loads(json.dumps(self.conn, default=str))
            base["scan"] = dict(self.scan)
            live = self.conn["state"] == "connected" and self._hint.get("spark") == (self.conn.get("spark") or {}).get("id")
            base["update"] = dict(self._hint) if live else None
            last = self._update_result
            base["last_update"] = dict(last) if last and time.time() - last.get("at", 0) < UPDATE_SHOWN_FOR else None
        base["releases"] = self.versions()
        base["app_update"] = self.app_update.status()
        base["sparks"] = self.candidates()
        base["last"] = self.registry.last
        return base

    def candidates(self) -> List[dict]:
        out: List[dict] = []
        known = self.registry.sparks()
        with self._lock:
            found = dict(self.found)
            new = dict(self.new)
        for sid, sp in sorted(known.items(), key=lambda kv: -(kv[1].get("last_connected") or 0)):
            if sp.get("hidden"):
                continue
            hit = found.get(sid)
            kind, fp = netscan.best_fingerprint(sp.get("host_keys") or {})
            out.append({"id": sid, "name": sp.get("name") or sid, "known": True, "found": bool(hit),
                        "address": hit["address"] if hit else None, "via": hit["via"] if hit else None,
                        "user": sp.get("user") or "", "origin": sp.get("origin_label") or "this dashboard",
                        "last_connected": sp.get("last_connected"), "fingerprint": fp, "key_type": kind,
                        "product": sp.get("product") or "", "keys_saved": bool(sp.get("keys_saved"))})
        for cid, cand in new.items():
            kind, fp = netscan.best_fingerprint(cand.get("keys") or {})
            out.append({"id": cid, "name": cand.get("name") or cand["address"], "known": False, "found": True,
                        "address": cand["address"], "via": cand.get("via"), "user": "", "origin": cand.get("origin") or "",
                        "last_connected": None, "fingerprint": fp, "key_type": kind, "product": cand.get("hint") or "",
                        "keys_saved": False})
        return out

    # ------------------------------------------------------------------ discovery
    def import_ssh_config(self) -> None:
        """Adopt the Sparks this computer already signs in to (NVIDIA Sync writes them into the SSH configuration)."""
        for entry in netscan.ssh_config_hosts():
            alias = entry["alias"]
            from_sync = bool(re.search(r"[\\/]NVIDIA(?: Corporation)?[\\/]Sync[\\/]", entry["file"]))      # on Windows its folder has the longer name
            eff = netscan.ssh_effective(alias)
            hostname = eff.get("hostname") or alias
            if not (from_sync or netscan.looks_like_spark(alias, hostname)):
                continue
            user = eff.get("user") or ""
            if not netscan.valid_user(user) or not netscan.valid_host(hostname):
                continue
            files = [p for p in eff.get("userknownhostsfile", []) if os.path.isfile(p)]
            key_alias = eff.get("hostkeyalias") or hostname
            pinned = netscan.pinned_keys([key_alias, alias], files)
            if not pinned:
                continue                                              # never connected from here: nothing to trust yet
            sid = netscan.spark_id(pinned)
            existing = self.registry.get(sid)
            if existing and existing.get("origin") == "gateway":
                continue                                              # a sign-in made through the gateway stays as it is
            identity = next((p for p in eff.get("identityfile", []) if os.path.isfile(p)), None)
            try:
                port = int(eff.get("port") or 22)
            except ValueError:
                port = 22
            record = dict(existing or {"id": sid, "addresses": {}, "created": time.time()})
            own = _own_name((existing or {}).get("hostname")) if _is_ip(alias) and _is_ip(hostname) else ""
            record.update({"name": own or (alias if _is_ip(hostname) else hostname.split(".")[0]),   # an address alone: the name it reports
                           "hostnames": ([own + ".local"] if own else []) if _is_ip(hostname) else [hostname], "user": user, "port": port,
                           "identity": identity, "known_hosts": files, "host_key_alias": key_alias, "host_keys": pinned,
                           "origin": "ssh-config", "ssh_alias": alias,
                           "origin_label": "NVIDIA Sync" if from_sync else "your SSH configuration"})
            if record != existing:
                self.registry.put(record)

    def _adopt_own_name(self, spark_id: str) -> str:
        """A Spark added by its address is shown by the name it reports (spark-1a2b), not by that address, and is
        also looked for by that name on the next search. A name taken from the SSH configuration stays. Returns the
        new name, or "" when nothing changed."""
        sp = self.registry.get(spark_id)
        own = _own_name((sp or {}).get("hostname"))
        if not sp or not own or (sp.get("name") and not _is_ip(sp["name"])):
            return ""
        hostnames = list(sp.get("hostnames") or [])
        if own + ".local" not in hostnames:
            hostnames.append(own + ".local")
        self.registry.update(spark_id, name=own, hostnames=hostnames)
        return own

    def _legacy_hints(self, nets: Iterable[dict]) -> List[str]:
        """Addresses the `spark` command remembered per network. Only a hint: the host key decides."""
        hints = []
        for net in nets:
            path = Path.home() / ".cache" / "spark" / ("ip-" + netscan.net_key(net["address"]))
            try:
                text = path.read_text(encoding="utf-8").strip()
            except OSError:
                continue
            if _is_ip(text):
                hints.append(text)
        return hints

    def _match(self, known: Dict[str, dict], addresses: Iterable[str], seen: Dict[str, Dict[str, str]], via: str,
               done: set) -> None:
        """Scan the host keys of these addresses and note which known Sparks they are."""
        addresses = list(dict.fromkeys(addresses))
        todo = [a for a in addresses if a not in seen and _is_ip(a)]
        if todo:
            keys = netscan.keyscan(todo)
            for address in todo:
                seen[address] = keys.get(address, {})
        arp = None
        for sid, sp in known.items():
            if sid in done:
                continue
            for address in addresses:
                if seen.get(address) and netscan.same_host(sp.get("host_keys") or {}, seen[address]):
                    arp = netscan.arp_table() if arp is None else arp
                    self._note_found(sp, address, via, arp.get(address))
                    done.add(sid)
                    break

    def _note_found(self, sp: dict, address: str, via: str, mac: Optional[str] = None) -> None:
        with self._lock:
            self.found[sp["id"]] = {"address": address, "via": via, "at": time.time()}
        addresses = dict(sp.get("addresses") or {})
        addresses[netscan.net_key(address)] = address
        fields: Dict[str, Any] = {"addresses": addresses}
        if mac:
            fields["mac"] = mac
        self.registry.update(sp["id"], **fields)

    def discover(self, sweep: bool = False, wait: bool = False) -> bool:
        """Look for Sparks. Returns False when a search is already running."""
        with self._lock:
            if self.scan["running"]:
                return False
            self.scan.update(running=True, sweep=bool(sweep), note=None, started=time.time())
        thread = threading.Thread(target=self._discover, args=(bool(sweep),), daemon=True, name="discover")
        thread.start()
        if wait:
            thread.join()
        return True

    def _discover(self, sweep: bool) -> None:
        try:
            nets = netscan.local_networks()
            with self._lock:
                self.scan["network"] = ", ".join(netscan.describe_network(n) for n in nets) or None
                if sweep:
                    self.new = {k: v for k, v in self.new.items() if v.get("via") == "manual"}
            self.import_ssh_config()
            for sid in self.registry.sparks():
                self._adopt_own_name(sid)
            known = {sid: sp for sid, sp in self.registry.sparks().items() if not sp.get("hidden")}
            seen: Dict[str, Dict[str, str]] = {}
            done: set = set()                                         # Sparks this search has found; older findings stay until it ends
            arp = netscan.arp_table()

            # 1. where each Spark was last seen on this network, and neighbours with its hardware address
            guesses: List[str] = []
            for sp in known.values():
                for net in nets:
                    remembered = (sp.get("addresses") or {}).get(netscan.net_key(net["address"]))
                    if remembered:
                        guesses.append(remembered)
                if sp.get("mac"):
                    guesses += [ip for ip, mac in arp.items() if mac == sp["mac"]]
            guesses += self._legacy_hints(nets)
            self._match(known, guesses, seen, "remembered", done)
            self._auto_connect(early=True)                            # the usual Spark is there: no need to wait for the rest of the search

            # 2. names: what is announced on the network, and the Sparks' own host names
            announced = netscan.mdns_names()
            names = {h for sp in known.values() if sp["id"] not in done for h in (sp.get("hostnames") or [])}
            names |= {entry["host"] for entry in announced}
            resolved = self._resolve_all(names)
            resolved.update({entry["host"]: entry["address"] for entry in announced if entry.get("address")})   # it answered from there itself
            self._match(known, resolved.values(), seen, "name", done)

            # 3. Try the SSH port of every address on this network. Always when the operator asks. By
            #    itself only for a known Spark that is missing on a network where it has been before,
            #    and not often: a laptop carried to another network must not start probing it.
            swept: List[str] = []
            missing = [sid for sid in known if sid not in done]
            now = time.time()
            for net in nets:
                key = netscan.net_key(net["address"])
                at_home = any((known[sid].get("addresses") or {}).get(key) for sid in missing) or bool(self._legacy_hints([net]))
                if sweep or (missing and at_home and now - self._swept.get(key, 0) > AUTO_SWEEP_EVERY):
                    self._swept[key] = now
                    swept += netscan.open_ssh_hosts(netscan.scan_range(net))
            if swept:
                self._match(known, swept, seen, "scan", done)
            still = [known[sid].get("name") or sid for sid in known if sid not in done]
            if still and nets:
                who = "%s %s" % (", ".join(still), "was" if len(still) == 1 else "were")
                with self._lock:
                    self.scan["note"] = (who + " not found on %s. Check that it is on and joined to this network." % self.scan["network"]) if swept or sweep else (
                        who + " not found on %s by the quick checks. Search again tries every address on it." % self.scan["network"])
            with self._lock:
                self.found = {sid: hit for sid, hit in self.found.items() if sid in done}

            # 4. devices that are not known yet: announced Spark names, and on request any Ubuntu SSH host
            taken = {hit["address"] for hit in self.found.values()}
            fresh: Dict[str, dict] = {}
            for entry in announced:
                address = resolved.get(entry["host"])
                if not address or address in taken or not netscan.looks_like_spark(entry["name"]):
                    continue
                if address not in seen:
                    seen[address] = netscan.keyscan([address]).get(address, {})
                if seen[address]:
                    fresh["new:" + address] = {"id": "new:" + address, "name": entry["name"], "host": entry["host"], "address": address,
                                               "port": 22, "keys": seen[address], "via": "name", "hint": "Announced on this network"}
            if sweep:
                for address in swept:
                    if address in taken or "new:" + address in fresh or not seen.get(address):
                        continue
                    banner = netscan.ssh_banner(address)
                    if "ubuntu" not in banner.lower():
                        continue                                      # DGX OS is Ubuntu; other SSH devices are left out
                    fresh["new:" + address] = {"id": "new:" + address, "name": address, "host": "", "address": address, "port": 22,
                                               "keys": seen[address], "via": "scan", "hint": "Answers SSH (" + banner.split()[-1][:40] + ")"}
            with self._lock:
                manual = {k: v for k, v in self.new.items() if v.get("via") == "manual" and v["address"] not in taken}
                self.new = {**fresh, **manual}
                if not nets:
                    self.scan["note"] = "This computer is not on a local network."
                elif not self.found and not self.new and not self.scan.get("note"):
                    self.scan["note"] = ("No network connection was found." if not nets else
                                         "Nothing was found on %s. Some networks keep devices from seeing each other." % self.scan["network"])
        except Exception as exc:                                      # a search must never take the gateway down
            self.log("discover_failed", error="%s: %s" % (type(exc).__name__, exc))
            with self._lock:
                self.scan["note"] = "The search could not finish (%s)." % type(exc).__name__
        finally:
            with self._lock:
                self.scan.update(running=False, finished=time.time())
            self._auto_connect()

    def _resolve_all(self, names: Iterable[str]) -> Dict[str, str]:
        out: Dict[str, str] = {}
        threads = []

        def work(name: str) -> None:
            address = netscan.resolve(name, 1.5)
            if address:
                out[name] = address

        for name in names:
            thread = threading.Thread(target=work, args=(name,), daemon=True)
            thread.start()
            threads.append(thread)
        for thread in threads:
            thread.join(2.0)
        return dict(out)

    def add_manual(self, host: str) -> str:
        """Add a device by host name or address. Returns the id to connect to."""
        if not netscan.valid_host(host):
            raise ValueError("Enter a host name or an IPv4 address.")
        address = netscan.resolve(host, 2.5)
        if not address:
            raise ValueError("That name could not be found from this computer.")
        keys = netscan.keyscan([address]).get(address)
        if not keys:
            raise ValueError("Nothing answers SSH at %s." % address)
        for sid, sp in self.registry.sparks().items():
            if netscan.same_host(sp.get("host_keys") or {}, keys):
                self.registry.update(sid, hidden=False)
                self._note_found(sp, address, "manual", netscan.arp_table().get(address))
                return sid
        cid = "new:" + address
        with self._lock:
            self.new[cid] = {"id": cid, "name": host if not _is_ip(host) else address, "host": "" if _is_ip(host) else host,
                             "address": address, "port": 22, "keys": keys, "via": "manual", "hint": "Added by address"}
        return cid

    # ------------------------------------------------------------------ connecting
    def _target(self, sp: dict, address: str) -> sshlink.Target:
        return sshlink.Target(address, sp["user"], sp.get("port") or 22, sp.get("identity"),
                              sp.get("known_hosts") or [str(self.known_hosts)], sp.get("host_key_alias"))

    def _locate(self, sp: dict) -> Optional[str]:
        with self._lock:
            hit = self.found.get(sp["id"])
        if hit and time.time() - hit.get("at", 0) < 20:
            return hit["address"]
        # quick: where it was last seen on this network, or a neighbour with its hardware address
        nets = netscan.local_networks()
        guesses = [(sp.get("addresses") or {}).get(netscan.net_key(n["address"])) for n in nets]
        if sp.get("mac"):
            guesses += [ip for ip, mac in netscan.arp_table().items() if mac == sp["mac"]]
        guesses = [g for g in dict.fromkeys(guesses + self._legacy_hints(nets)) if g]
        if guesses:
            keys = netscan.keyscan(guesses, timeout=2)
            for address in guesses:
                if keys.get(address) and netscan.same_host(sp.get("host_keys") or {}, keys[address]):
                    self._note_found(sp, address, "remembered")
                    return address
        self.discover(wait=True)                                      # one search covers every other way of finding it
        while True:
            with self._lock:
                if not self.scan["running"]:
                    hit = self.found.get(sp["id"])
                    return hit["address"] if hit else None
            self._sleep(0.2)

    def remote_dir_of(self, sp: dict) -> str:
        """The folder of the app on this Spark: the one set for it, else the default in the account's home."""
        return sp.get("remote_dir") or self.remote_dir

    def _inspect(self, target: sshlink.Target, sp: dict, keys: bool) -> Tuple[Optional[dict], str]:
        remote_dir = self.remote_dir_of(sp)
        code, out, err = sshlink.run_remote(target, sshlink.INSPECT, [remote_dir, "keys" if keys else "facts"], timeout=30)
        if code != 0:
            return None, sshlink.classify(code, err)
        try:
            facts = json.loads(out.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return None, "remote"
        return (facts, "") if isinstance(facts, dict) else (None, "remote")

    def connect(self, spark_id: str) -> None:
        """Start connecting to a Spark. Progress is in public_state()."""
        with self._lock:
            self._gen += 1
            gen = self._gen
            self._drop_link()
            name = spark_id
            sp = self.registry.get(spark_id)
            if sp:
                name = sp.get("name") or spark_id
            elif spark_id in self.new:
                name = self.new[spark_id].get("name") or spark_id
            self.conn = self._blank()
            self.conn.update(state="connecting", step="locate", spark={"id": spark_id, "name": name},
                             message="Looking for %s on this network" % name)
        threading.Thread(target=self._connect, args=(spark_id, gen, False), daemon=True, name="connect").start()

    def _step(self, gen: int, step: Optional[str], message: str = "", **more: Any) -> None:
        with self._lock:
            if gen != self._gen or self._closing:
                raise _Stop()
            self.conn.update(step=step, message=message, **more)

    def _ask_login(self, gen: int, spark_id: str, name: str, address: str, keys: Dict[str, str], username: str,
                   reason: str, error: str = "") -> None:
        kind, fp = netscan.best_fingerprint(keys)
        with self._lock:
            if gen != self._gen:
                raise _Stop()
            self.conn.update(state="needs_login", step="signin", message="", address=address, needs_login={
                "id": spark_id, "name": name, "address": address, "username": username, "fingerprint": fp,
                "key_type": kind.replace("ssh-", "").replace("-sha2-nistp256", "").upper(), "reason": reason, "error": error})

    def _connect(self, spark_id: str, gen: int, reconnecting: bool) -> None:
        delay = 4.0
        while True:
            try:
                self._connect_once(spark_id, gen, reconnecting)
                return
            except _Stop:
                return
            except _Fail as fail:
                self.log("connect_failed", spark=spark_id, code=fail.code)
                retry = reconnecting and fail.code in ("locate", "unreachable", "tunnel", "upstream")
                with self._lock:
                    if gen != self._gen:
                        return
                    self._drop_link()
                    if retry:
                        self.conn.update(state="reconnecting", message=fail.message)
                    else:
                        self.conn.update(state="error", error={"code": fail.code, "message": fail.message, **fail.extra}, message="",
                                         auto=False, install=None)
                if not retry:
                    return
            except Exception as exc:                                  # an unexpected fault is reported, never swallowed
                self.log("connect_crashed", spark=spark_id, error="%s: %s" % (type(exc).__name__, exc))
                with self._lock:
                    if gen == self._gen:
                        self._drop_link()
                        self.conn.update(state="error", auto=False, message="", install=None, error={
                            "code": "internal", "message": "The gateway hit an unexpected problem (%s). See gateway.log." % type(exc).__name__})
                return
            self._sleep(delay)                                        # the network may be changing: wait, then look again
            delay = min(30.0, delay * 1.5)
            while True:                                               # nobody is looking: wait for a dashboard page before trying again
                with self._lock:
                    if gen != self._gen or self._closing:
                        return
                if time.time() - self._page_seen < PAGE_IDLE:
                    break
                self._sleep(2)

    def _connect_once(self, spark_id: str, gen: int, reconnecting: bool) -> None:
        if spark_id.startswith("new:"):
            with self._lock:
                cand = self.new.get(spark_id)
            if not cand:
                raise _Fail("locate", "That device is no longer on the list. Search again.")
            self._ask_login(gen, spark_id, cand.get("name") or cand["address"], cand["address"], cand["keys"], "", "first")
            return
        sp = self.registry.get(spark_id)
        if not sp:
            raise _Fail("locate", "This Spark is not known to the gateway any more.")
        name = sp.get("name") or spark_id
        if reconnecting:
            with self._lock:
                if gen != self._gen:
                    raise _Stop()
                self.conn.update(state="reconnecting", message="The connection to %s was lost. Reconnecting." % name)
        else:
            self._step(gen, "locate", "Looking for %s on this network" % name)
        address = self._locate(sp)
        if not address:
            raise _Fail("locate", "%s was not found on this network. Check that it is on and joined to the same network as this computer." % name)
        sp = self.registry.get(spark_id) or sp
        target = self._target(sp, address)

        if not reconnecting:
            self._step(gen, "signin", "Signing in to %s as %s" % (name, sp["user"]), address=address)
        facts, why = self._inspect(target, sp, keys=False)
        if facts is None:
            if why == "auth":
                self._ask_login(gen, spark_id, name, address, sp.get("host_keys") or {}, sp.get("user") or "", "rejected")
                return
            if why == "hostkey":
                raise _Fail("hostkey", "The device at %s does not present the identity saved for %s, so nothing was sent to it." % (address, name))
            if why == "unreachable":
                raise _Fail("unreachable", "%s did not answer at %s." % (name, address))
            raise _Fail("remote", "Signing in to %s worked, but it could not be inspected (python3 is needed on the Spark)." % name)
        if facts.get("install_running") and not reconnecting:
            # An installation started earlier (before a restart of this gateway, say) is still running there: show it, then go on.
            self._show_install(gen, spark_id, name, address, self.remote_dir_of(sp), "The installation that was started earlier is still running on %s." % name)
            self._follow_install(gen, target, sp, name, address)
            with self._lock:
                if gen != self._gen:
                    raise _Stop()
                self.conn.update(state="connecting", step="signin", install=None, message="The installation finished. Signing in to %s" % name)
            facts, why = self._inspect(target, sp, keys=False)
            if facts is None:
                raise _Fail("remote", "The installation on %s finished, but the Spark could not be inspected afterwards (%s). Try again." % (name, why or "no answer"))
        where = facts.get("dir") or self.remote_dir_of(sp)
        who = facts.get("user") or sp.get("user") or "the account"
        if not facts.get("deployment"):
            raise _Fail("no_deployment",
                        "The Sovereign AI Workforce is not installed on %s. Signing in as %s worked, but the app is not in %s%s. "
                        "Install it there from the connect screen, or enter the folder it is in."
                        % (name, who, where, "" if sp.get("remote_dir") else ", the default folder in the home of that account"),
                        self._folder_hint(sp, facts))
        if facts.get("set_up") is False:
            raise _Fail("not_set_up",
                        "The app's files are in %s on %s, but its setup (scripts/bootstrap.sh) has not been run there or did not finish, so it cannot be started. "
                        "Finish the installation from the connect screen." % (where, name), self._folder_hint(sp, facts))
        product = ((facts.get("dgx") or {}).get("DGX_PRETTY_NAME") or facts.get("product") or "").replace("_", " ")
        self.registry.update(spark_id, product=product, hostname=facts.get("hostname") or "")
        name = self._adopt_own_name(spark_id) or name

        if not reconnecting:
            self._step(gen, "keys", "Preparing the access key")
        tokens = {"api": self.secrets.get(spark_id + "/api") or "", "approver": self.secrets.get(spark_id + "/approver") or ""}
        if not (tokens["api"] and tokens["approver"]) or not facts.get("keys_present"):
            tokens = self._fetch_keys(target, sp, facts)

        started = False
        if not facts.get("api_running"):
            if reconnecting:
                raise _Fail("stopped", "%s is reachable again, but the AI Workforce is not running on it (it does not start after a restart). Connect to start it." % name)
            self._step(gen, "start", "Starting the AI Workforce on %s" % name)
            self._start_remote(target, sp, facts, gen, name)
            started = True

        if not reconnecting:
            self._step(gen, "open", "Opening the dashboard")
        tunnel = sshlink.Tunnel(target, int(facts.get("api_port") or 8700))
        if not tunnel.start():
            raise _Fail("tunnel", "The secure connection to %s could not be opened%s." % (name, (": " + tunnel.error) if tunnel.error else ""))
        with self._lock:
            if gen != self._gen or self._closing:
                tunnel.stop()
                raise _Stop()
            self._tunnel = tunnel
            self._tokens = tokens
            self._live = {"id": spark_id, "target": target, "facts": facts, "record": sp}
        status = self._probe_api()
        if status == 401:
            self._fetch_keys(target, sp, facts, store_in_place=True)
            status = self._probe_api()
        if status == 401:
            raise _Fail("key", "%s does not accept its own API key. The API there was probably started before its key file changed: restart it on the Spark (scripts/stop.sh && scripts/start.sh)." % name)
        if status != 200:
            raise _Fail("upstream", "The API on %s did not answer through the secure connection (status %s)." % (name, status or "none"))
        now = time.time()
        self.registry.update(spark_id, last_connected=now)
        self.registry.set_last(spark_id)
        with self._lock:
            if gen != self._gen:
                raise _Stop()
            self.conn.update(state="connected", step=None, message="", error=None, needs_login=None, address=address,
                             started_system=started or self.conn.get("started_system", False), since=now, auto=True,
                             spark={"id": spark_id, "name": name, "product": product, "user": sp["user"], "address": address})
        self.log("connected", spark=spark_id, address=address, reconnect=reconnecting)
        if time.time() - self._page_seen < PAGE_IDLE:
            self.peek_if_due()                                        # a dashboard is open: is this Spark behind this computer's copy of the app?

    def _fetch_keys(self, target: sshlink.Target, sp: dict, facts: dict, store_in_place: bool = False) -> Dict[str, str]:
        """Read the two API keys from the Spark (creating them there if they are missing) and keep them in the keychain."""
        got, why = self._inspect(target, sp, keys=True)
        keys = (got or {}).get("keys") or {}
        if not keys.get("api") or not keys.get("approver"):
            raise _Fail("key", "The API keys could not be read from the Spark%s." % ((" (" + why + ")") if why else ""))
        if got.get("generated") and facts.get("api_running"):
            raise _Fail("key", "The API keys were created on the Spark just now, but its API is already running without them. Restart it there (scripts/stop.sh && scripts/start.sh), then connect again.")
        tokens = {"api": str(keys["api"]), "approver": str(keys["approver"])}
        for part, value in tokens.items():
            account = sp["id"] + "/" + part
            try:
                if self.secrets.get(account) != value:
                    self.secrets.put(account, value)
            except OSError as exc:
                self.log("keychain_failed", spark=sp["id"], part=part, error=str(exc)[:120])   # the key still works from memory
        self.registry.update(sp["id"], keys_saved=bool(self.secrets.get(sp["id"] + "/api")))
        if store_in_place:
            with self._lock:
                self._tokens = tokens
        if got.get("generated"):
            self.log("keys_created", spark=sp["id"], names=got["generated"])
        return tokens

    def _start_remote(self, target: sshlink.Target, sp: dict, facts: dict, gen: int, name: str) -> None:
        remote_dir = self.remote_dir_of(sp)
        code, out, err = sshlink.run_remote(target, sshlink.START, [remote_dir, sshlink.start_session_name(remote_dir)],
                                            interpreter="bash -s --", timeout=40)
        if "no-tmux" in out:
            raise _Fail("start", "tmux is needed on %s to start the system; it is not installed there." % name)
        if code != 0:
            raise _Fail("start", "The start command could not be run on %s." % name)
        deadline = time.time() + START_TIMEOUT
        quiet = 0
        while time.time() < deadline:
            self._sleep(3)
            code, out, err = sshlink.run_remote(target, sshlink.PROGRESS, [remote_dir, str(int(facts.get("api_port") or 8700))], timeout=25)
            try:
                info = json.loads(out.strip().splitlines()[-1]) if code == 0 else {}
            except (ValueError, IndexError):
                info = {}
            self._step(gen, "start", "Starting the AI Workforce on %s%s" % (name, (": " + info["last"]) if info.get("last") else ""))
            if info.get("api_running"):
                return                                               # the model keeps loading there; the dashboard shows it
            if info.get("failed"):
                raise _Fail("start", "The system did not start on %s: %s" % (name, info.get("last") or "see var/start-latest.log there"))
            if info.get("finished"):
                quiet += 1
                if quiet >= 3:
                    raise _Fail("start", "The start finished on %s but its API does not answer: %s" % (name, info.get("last") or "see logs/api.log there"))
        raise _Fail("start", "Starting the system on %s took longer than ten minutes. It may still be starting; connect again in a moment." % name)

    def _probe_api(self) -> int:
        """One cheap authenticated request through the tunnel: is the stored key accepted?"""
        with self._lock:
            tunnel, token = self._tunnel, self._tokens.get("api", "")
        if not tunnel:
            return 0
        for _ in range(3):
            try:
                link = tunnel.connect(30)
                link.request("GET", "/api/approvals?status=pending", headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
                answer = link.getresponse()
                answer.read()
                link.close()
                return answer.status
            except (OSError, http.client.HTTPException):
                self._sleep(0.5)
        return 0

    def login(self, spark_id: str, username: str, password: str, setup: bool = False, model: bool = False) -> None:
        """Sign in to a Spark with its own user name and password, once, and leave a key behind for next time.

        setup: when the app is not on the Spark (or its setup did not finish), set it up right away, with
        the administrator step if one is needed, using this same password once. model: download the
        baseline model as part of that setup."""
        if not netscan.valid_user(username):
            raise ValueError("Enter the user name of your account on the Spark (lower-case letters, digits, - and _).")
        _check_password(password)
        with self._lock:
            ask = self.conn.get("needs_login")
            if self.conn["state"] != "needs_login" or not ask or ask["id"] != spark_id:
                raise ValueError("There is no sign-in waiting for that Spark.")
            self._gen += 1
            gen = self._gen
            self.conn.update(state="connecting", step="signin", message="Signing in to %s as %s" % (ask["name"], username), needs_login=None, error=None)
        threading.Thread(target=self._login, args=(spark_id, gen, username, password, dict(ask), bool(setup), bool(model)),
                         daemon=True, name="login").start()

    def _login(self, spark_id: str, gen: int, username: str, password: str, ask: dict, setup: bool = False, model: bool = False) -> None:
        try:
            sid = self._login_once(spark_id, gen, username, password, ask)
        except _Stop:
            return
        except _Fail as fail:
            self.log("sign_in_failed", spark=spark_id, code=fail.code)
            with self._lock:
                if gen != self._gen:
                    return
                if fail.code in ("login", "password"):                 # wrong details: ask again, keep the form
                    again = dict(ask)
                    again.update(username=username, error=fail.message)
                    self.conn.update(state="needs_login", step="signin", message="", needs_login=again)
                else:
                    self.conn.update(state="error", error={"code": fail.code, "message": fail.message}, message="", auto=False)
            return
        except Exception as exc:
            self.log("login_crashed", error="%s: %s" % (type(exc).__name__, exc))
            with self._lock:
                if gen == self._gen:
                    self.conn.update(state="error", error={"code": "internal", "message": "The gateway hit an unexpected problem (%s). See gateway.log." % type(exc).__name__}, auto=False)
            return
        if setup:                                                     # the password is passed on once more, for sudo, and kept nowhere
            self._install(sid, gen, ask["address"], password=password, model=model, login=True)
        else:
            self._connect(sid, gen, False)

    def _login_once(self, spark_id: str, gen: int, username: str, password: str, ask: dict) -> str:
        if spark_id.startswith("new:"):
            with self._lock:
                cand = self.new.get(spark_id)
            if not cand:
                raise _Fail("locate", "That device is no longer on the list. Search again.")
            keys, address = cand["keys"], cand["address"]
            sid = netscan.spark_id(keys)
            record = self.registry.get(sid) or {"id": sid, "addresses": {}, "created": time.time()}
            record.update({"name": record.get("name") or cand.get("name") or address, "hostnames": [cand["host"]] if cand.get("host") else [],
                           "port": cand.get("port") or 22, "host_keys": keys, "host_key_alias": "gw-" + sid,
                           "known_hosts": [str(self.known_hosts)], "origin": "gateway", "origin_label": "this dashboard", "hidden": False})
            self._pin(record["host_key_alias"], keys)
        else:
            record = self.registry.get(spark_id)
            if not record:
                raise _Fail("locate", "This Spark is not known to the gateway any more.")
            sid, address = spark_id, ask["address"]
        base = sshlink.Target(address, username, record.get("port") or 22, None,
                              record.get("known_hosts") or [str(self.known_hosts)], record.get("host_key_alias"))
        identity: Optional[str] = None
        ok, why = sshlink.key_auth(base)                             # a key this computer already has may be enough
        if not ok:
            if why == "hostkey":
                raise _Fail("hostkey", "The device at %s does not present the identity shown for it, so nothing was sent to it." % address)
            if why != "auth":
                raise _Fail("unreachable", "%s did not answer at %s." % (ask["name"], address))
            if not password:
                raise _Fail("password", "Enter the password of %s on %s." % (username, ask["name"]))
            key_path = str(self.root / "keys" / (sid + "_ed25519"))
            public = sshlink.generate_key(key_path, "sovereign-ai-gateway@" + platform.node().split(".")[0])
            self._step(gen, "signin", "Signing in to %s as %s" % (ask["name"], username))
            code, out, err, asked = sshlink.password_run(base, password, sshlink.INSTALL_KEY, [public])
            if code != 0 or "key-installed" not in out:
                kind = sshlink.classify(code, err)
                if kind == "auth" and not asked:
                    raise _Fail("login", "%s does not offer password sign-in for %s (it accepts keys only). Add a key for this computer on the Spark, or sign in with NVIDIA Sync once, then connect again." % (ask["name"], username))
                if kind == "auth":
                    raise _Fail("login", "%s did not accept that user name and password." % ask["name"])
                if kind == "hostkey":
                    raise _Fail("hostkey", "The device at %s does not present the identity shown for it, so the password was not sent." % address)
                raise _Fail("unreachable", "%s did not answer at %s." % (ask["name"], address))
            identity = key_path
            ok, why = sshlink.key_auth(sshlink.Target(address, username, base.port, identity, base.known_hosts, base.host_key_alias))
            if not ok:
                raise _Fail("login", "The access key was installed on %s, but it is still refused there (%s)." % (ask["name"], why))
            self.log("key_installed", spark=sid)
        record.update({"user": username, "identity": identity})
        if record.get("origin") == "ssh-config":
            record.update(origin="gateway", origin_label="this dashboard")   # the gateway's own key is in use from now on
        self.registry.put(record)
        with self._lock:
            self.new.pop(spark_id, None)
        self._note_found(record, address, "sign-in", netscan.arp_table().get(address))
        return sid

    def _pin(self, alias: str, keys: Dict[str, str]) -> None:
        """Remember a Spark's host keys under the gateway's own name for it."""
        try:
            lines = self.known_hosts.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
        kept = [line for line in lines if line.split()[:1] != [alias]]
        kept += ["%s %s %s" % (alias, kind, key) for kind, key in sorted(keys.items())]
        write_private(self.known_hosts, "\n".join(kept) + "\n")

    def disconnect(self, manual: bool = True) -> None:
        with self._lock:
            self._gen += 1
            self._drop_link()
            self.conn = self._blank(auto=not manual)
        self.log("disconnected", manual=manual)

    def _drop_link(self) -> None:
        tunnel, self._tunnel = self._tunnel, None
        self._tokens = {}
        self._live = None
        if tunnel:
            tunnel.stop()

    def forget(self, spark_id: str) -> None:
        """Remove a Spark's saved keys and sign-in from this computer."""
        sp = self.registry.get(spark_id)
        with self._lock:
            connected = bool(self._live and self._live["id"] == spark_id) or (self.conn.get("spark") or {}).get("id") == spark_id
        if connected:
            self.disconnect()
        for part in ("api", "approver"):
            self.secrets.delete(spark_id + "/" + part)
        with self._lock:
            self.found.pop(spark_id, None)
            self.new.pop(spark_id, None)
        if not sp:
            return
        identity = sp.get("identity") or ""
        if sp.get("origin") == "gateway" and identity.startswith(str(self.root / "keys")):
            for path in (identity, identity + ".pub"):
                try:
                    os.remove(path)
                except OSError:
                    pass
            self.registry.remove(spark_id)
        else:
            self.registry.update(spark_id, hidden=True, keys_saved=False)   # it stays in the SSH configuration; just not listed here
        self.log("forgot", spark=spark_id)

    def _auto_connect(self, early: bool = False) -> None:
        """Go straight to the Spark that was used last, or to the only one there is.

        early: the search is still running. Then only a certain choice is taken: the Spark used
        last, or the single Spark this computer knows.
        """
        with self._lock:
            if self._closing or self.conn["state"] != "idle" or not self.conn.get("auto") or not self.sessions.count():
                return
            known = [sid for sid, sp in self.registry.sparks().items() if not sp.get("hidden")]
            found = [sid for sid in self.found if sid in known]
            last = self.registry.last
            if last in found:
                pick = last
            elif len(found) == 1 and (len(known) == 1 if early else not self.new):
                pick = found[0]
            else:
                pick = None
        if pick:
            self.connect(pick)

    # ------------------------------------------------------------------ the folder of the app on a Spark, and installing into it
    def _keys_place(self) -> str:
        return PLACES.get(self.secrets.kind, "this computer")

    def _folder_hint(self, sp: dict, facts: dict) -> Dict[str, Any]:
        """What the connect screen needs to offer another folder or an installation. No secrets."""
        configured = self.remote_dir_of(sp)
        return {"install": {"path": configured, "resolved": facts.get("dir") or configured, "home": facts.get("home") or "",
                            "user": facts.get("user") or sp.get("user") or "", "default": not sp.get("remote_dir"),
                            "default_path": self.remote_dir, "available": install.source_root() is not None}}

    def _wanted_dir(self, sp: dict, path: Optional[str]) -> str:
        if path is None or not str(path).strip():
            return self.remote_dir_of(sp)
        clean = sshlink.clean_remote_dir(path)
        if not clean:
            raise ValueError("Enter a folder on the Spark such as ~/adaptive-sovereign-ai-workforce (in the home of the account) or a full path "
                             "such as /opt/ai-workforce. Between the slashes use letters, digits, '.', '_' and '-' only.")
        return clean

    def set_remote_dir(self, spark_id: str, path: Optional[str]) -> str:
        """Remember where the app is (or is to be) on this Spark. An empty path means the default again."""
        sp = self.registry.get(spark_id)
        if not sp:
            raise ValueError("This Spark is not known to the gateway any more. Choose it again.")
        with self._lock:
            busy = (self.conn.get("spark") or {}).get("id") == spark_id and self.conn["state"] in ("connected", "reconnecting", "connecting", "installing", "restarting", "updating")
        if busy:
            raise ValueError("The folder cannot be changed while the gateway is connected to this Spark or working on it.")
        wanted = self.remote_dir if path is None or not str(path).strip() else self._wanted_dir(sp, path)
        self.registry.update(spark_id, remote_dir=None if wanted == self.remote_dir else wanted)
        self.log("folder_set", spark=spark_id, path=wanted)
        return wanted

    def _preflight(self, sp: dict, address: str, remote_dir: str, root: Path) -> Dict[str, Any]:
        """What PREFLIGHT finds on the Spark (reading only). Raises ValueError with words for the screen."""
        name = sp.get("name") or sp["id"]
        boot = install.bootstrap_facts(root)
        code, out, err = sshlink.run_remote(self._target(sp, address), sshlink.PREFLIGHT,
                                            [remote_dir, install.model_cache_name(boot["baseline"]), install.INDEX_URL, str(install.API_PORT)], timeout=50)
        facts: Any = None
        if code == 0:
            try:
                facts = json.loads(out.strip().splitlines()[-1])
            except (ValueError, IndexError):
                facts = None
        if not isinstance(facts, dict):
            why = sshlink.classify(code, err)
            raise ValueError({"auth": "%s no longer accepts the saved sign-in. Choose the Spark again and sign in." % name,
                              "hostkey": "The device at %s does not present the identity saved for %s, so nothing was sent to it." % (address, name),
                              "unreachable": "%s did not answer at %s." % (name, address)}.get(
                                  why, "Signing in to %s worked, but it could not be inspected (python3 is needed on the Spark)." % name))
        return facts

    def install_plan(self, spark_id: str, path: Optional[str] = None, model: bool = False) -> Dict[str, Any]:
        """Look at the Spark (reading only) and return everything an installation would do there. Nothing is changed."""
        sp = self.registry.get(spark_id)
        if not sp:
            raise ValueError("This Spark is not known to the gateway any more. Choose it again.")
        name = sp.get("name") or spark_id
        root = install.source_root()
        if root is None:
            raise ValueError("The app's files are not on this computer next to the gateway, so it cannot be installed from here. "
                             "Copy the project folder to the Spark yourself and run scripts/bootstrap.sh there.")
        remote_dir = self._wanted_dir(sp, path)
        with self._lock:
            same = (self.conn.get("spark") or {}).get("id") == spark_id
            if same and self.conn["state"] == "installing":
                raise ValueError("An installation is already running on %s." % name)
            if same and self.conn["state"] in ("connected", "reconnecting"):
                raise ValueError("The gateway is connected to %s: the app is installed there." % name)
            address = self.conn.get("address") if same else None
        address = address or self._locate(sp)
        if not address:
            raise ValueError("%s was not found on this network. Check that it is on and joined to the same network as this computer." % name)
        facts = self._preflight(sp, address, remote_dir, root)
        plan = install.build_plan(root, sp, address, remote_dir, facts, self._keys_place(), model=bool(model))
        token = secrets.token_urlsafe(24)
        with self._lock:
            now = time.time()
            self._plans = {k: v for k, v in self._plans.items() if v["expires"] > now}
            if len(self._plans) >= 16:
                self._plans.clear()
            self._plans[hashlib.sha256(token.encode()).hexdigest()] = {
                "kind": "install", "spark": spark_id, "path": remote_dir, "address": address, "expires": now + PLAN_TTL, "blocked": bool(plan["blockers"]),
                "admin": list(plan["admin"])}
        plan.update(plan=token, expires_in=PLAN_TTL)
        self.log("install_planned", spark=spark_id, path=remote_dir, blockers=len(plan["blockers"]))
        return plan

    def install_start(self, spark_id: str, token: str, password: str = "", model: bool = False) -> None:
        """Start the installation that was shown as a plan. The plan is good for one start. The password is
        for the administrator step, when the plan has one."""
        _check_password(password)
        key = hashlib.sha256(token.encode()).hexdigest() if isinstance(token, str) and 0 < len(token) <= 200 else ""
        with self._lock:
            item = self._plans.pop(key, None)
        if not item or item.get("kind") != "install" or item["expires"] <= time.time() or item["spark"] != spark_id:
            raise ValueError("That list of steps is no longer current. Open the installation again to see it afresh.")
        if item["blocked"]:
            raise ValueError("Something on the Spark has to be fixed before the installation can start. Open the installation again to see what.")
        if item.get("admin") and not password:
            raise ValueError("Enter the password of your account on the Spark: the setup needs it once, for the administrator step.")
        self._begin_setup(spark_id, item["path"], item["address"], password, bool(model))

    def install_auto(self, spark_id: str, path: Optional[str], password: str = "", model: bool = False) -> None:
        """Set up the app on this Spark from start to end: look, make the system changes it needs (with the
        password, through sudo), copy, set up, connect. Something that cannot be fixed from here stops it
        before anything is changed, and the screen says what."""
        _check_password(password)
        sp = self.registry.get(spark_id)
        if not sp:
            raise ValueError("This Spark is not known to the gateway any more. Choose it again.")
        if install.source_root() is None:
            raise ValueError("The app's files are not on this computer next to the gateway, so it cannot be installed from here.")
        remote_dir = self._wanted_dir(sp, path)
        with self._lock:
            same = (self.conn.get("spark") or {}).get("id") == spark_id
            if same and self.conn["state"] in ("connected", "reconnecting"):
                raise ValueError("The gateway is connected to %s: the app is installed there." % (sp.get("name") or spark_id))
            address = self.conn.get("address") if same else None
        address = address or self._locate(sp)
        if not address:
            raise ValueError("%s was not found on this network. Check that it is on and joined to the same network as this computer." % (sp.get("name") or spark_id))
        self._begin_setup(spark_id, remote_dir, address, password, bool(model))

    def _begin_setup(self, spark_id: str, remote_dir: str, address: str, password: str, model: bool) -> None:
        sp = self.registry.get(spark_id)
        root = install.source_root()
        if not sp or root is None:
            raise ValueError("This Spark is not known to the gateway any more. Choose it again.")
        name = sp.get("name") or spark_id
        with self._lock:
            if self.conn["state"] == "installing":
                raise ValueError("An installation is already running.")
            self._gen += 1
            gen = self._gen
            self._drop_link()
            self.conn = self._blank(auto=False)
            self.conn.update(state="installing", step="install", spark={"id": spark_id, "name": name}, address=address,
                             message="Setting up %s" % name,
                             install={"path": remote_dir, "steps": install.progress_steps(root, check=True), "current": "check", "tail": [],
                                      "note": "Looking at %s" % name, "started": time.time(), "model": model})
        self.registry.update(spark_id, remote_dir=None if remote_dir == self.remote_dir else remote_dir)
        self.log("install_started", spark=spark_id, path=remote_dir, model=model)
        threading.Thread(target=self._install, args=(spark_id, gen, address), kwargs={"password": password, "model": model},
                         daemon=True, name="install").start()

    def install_stop(self) -> bool:
        """Stop the installation that is being watched: the setup on the Spark is ended, what it made so far stays."""
        with self._lock:
            if self.conn["state"] != "installing":
                return False
            spark_id = (self.conn.get("spark") or {}).get("id") or ""
            address = self.conn.get("address")
            self._gen += 1                                            # the watcher lets go
            self.conn = self._blank(auto=False)
        sp = self.registry.get(spark_id)
        if sp and address:
            sshlink.run_remote(self._target(sp, address), sshlink.INSTALL_STOP, [self.remote_dir_of(sp)], timeout=25)
        self.log("install_stopped", spark=spark_id)
        return True

    def _show_install(self, gen: int, spark_id: str, name: str, address: str, remote_dir: str, note: str = "") -> None:
        with self._lock:
            if gen != self._gen or self._closing:
                raise _Stop()
            steps = install.progress_steps(install.source_root())
            self.conn.update(state="installing", step="install", message="Installing on %s" % name, address=address, error=None,
                             install={"path": remote_dir, "steps": steps, "current": steps[1]["id"] if len(steps) > 2 else "copy",
                                      "tail": [], "note": note, "started": time.time()})

    def _install_update(self, gen: int, **fields: Any) -> None:
        with self._lock:
            if gen != self._gen or self._closing:
                raise _Stop()
            shown = dict(self.conn.get("install") or {})
            shown.update(fields)
            self.conn["install"] = shown

    def _install_failure(self, sp: dict, address: str, step_id: str, title: str, tail: List[str], what: str,
                         admin: Optional[List[str]] = None) -> _Fail:
        """The error the connect screen shows when an installation stops: the step, its real output, and a way to do it by hand."""
        name = sp.get("name") or sp["id"]
        remote_dir = self.remote_dir_of(sp)
        hint = self._folder_hint(sp, {})["install"]
        commands = install.manual_commands(install.source_root(), sp.get("user") or "", address, remote_dir, remote_dir)
        by_hand = [commands[key] for key in (("copy", "setup") if step_id in ("copy", "check", "admin") else ("setup",)) if key in commands]
        if admin:
            by_hand = ["ssh -t %s@%s %s" % (sp.get("user") or "", address, shlex.quote(" && ".join(install.admin_commands(admin, sp.get("user") or ""))))] + by_hand
        hint.update(failed={"id": step_id, "title": title}, output=[str(line)[:400] for line in tail][-30:],
                    help=install.failure_help(step_id, tail, sp.get("user") or ""), commands=by_hand,
                    log=None if step_id in ("copy", "check", "admin") else remote_dir + "/var/install-latest.log")
        return _Fail("install_failed", "The installation on %s stopped at \"%s\": %s" % (name, title, what), {"install": hint})

    def _install(self, spark_id: str, gen: int, address: str, password: str = "", model: bool = False, login: bool = False) -> None:
        sp = self.registry.get(spark_id) or {"id": spark_id}
        name = sp.get("name") or spark_id
        try:
            if not self._setup_once(sp, gen, name, address, password, model, login):
                self._connect(spark_id, gen, False)                   # the app is there already: nothing to set up
                return
        except _Stop:
            return
        except _Fail as fail:
            self.log("install_failed", spark=spark_id, code=fail.code, step=((fail.extra.get("install") or {}).get("failed") or {}).get("id"))
            with self._lock:
                if gen == self._gen:
                    self.conn.update(state="error", error={"code": fail.code, "message": fail.message, **fail.extra}, message="", auto=False, install=None)
            return
        except Exception as exc:                                      # an unexpected fault is reported, never swallowed
            self.log("install_crashed", spark=spark_id, error="%s: %s" % (type(exc).__name__, exc))
            with self._lock:
                if gen == self._gen:
                    self.conn.update(state="error", auto=False, message="", install=None, error={
                        "code": "internal", "message": "The gateway hit an unexpected problem while installing (%s). See gateway.log." % type(exc).__name__})
            return
        self.log("install_finished", spark=spark_id)
        with self._lock:
            if gen != self._gen:
                return
            self.conn.update(state="connecting", step="locate", install=None, message="The installation finished. Connecting to %s" % name)
        self._connect(spark_id, gen, False)

    def _setup_once(self, sp: dict, gen: int, name: str, address: str, password: str, model: bool, login: bool) -> bool:
        """Look at the Spark, then set the app up there. Returns False when there was nothing to set up
        (right after a sign-in to a Spark that has the app). Raises what the screen shows otherwise."""
        root = install.source_root()
        target = self._target(sp, address)
        remote_dir = self.remote_dir_of(sp)
        if login:
            if root is None:
                return False                                           # the connection says it is not installed, and why it cannot be from here
            self._step(gen, "signin", "Looking for the AI Workforce on %s" % name, address=address)
            facts, _why = self._inspect(target, sp, keys=False)
            if facts is None or facts.get("set_up") or facts.get("install_running"):
                return False                                           # set up already, or being set up: connecting shows it
            with self._lock:
                if gen != self._gen or self._closing:
                    raise _Stop()
                self.conn.update(state="installing", step="install", message="Setting up %s" % name, error=None, auto=False,
                                 install={"path": remote_dir, "steps": install.progress_steps(root, check=True), "current": "check", "tail": [],
                                          "note": "The app is not on %s yet. Looking at what the setup needs." % name, "started": time.time(), "model": model})
            self.log("install_started", spark=sp["id"], path=remote_dir, model=model, after="sign-in")
        if root is None:
            raise _Fail("install_failed", "The app's files are no longer on this computer next to the gateway.")
        try:
            facts = self._preflight(sp, address, remote_dir, root)
        except ValueError as exc:
            raise self._install_failure(sp, address, "check", "Look at the Spark", [str(exc)], str(exc))
        plan = install.build_plan(root, sp, address, remote_dir, facts, self._keys_place(), model=model)
        if plan["blockers"]:
            hint = self._folder_hint(sp, facts)
            hint["install"].update(blockers=plan["blockers"], checks=plan["checks"])
            raise _Fail("install_blocked", "%s cannot be set up from here yet: %s" % (name, " ".join(plan["blockers"])), hint)
        self._install_update(gen, steps=install.progress_steps(root, admin=bool(plan["admin"]), check=True), model=plan["model"]["chosen"])
        self._install_once(sp, gen, name, address, password, plan["admin"], plan["model"]["chosen"])
        return True

    def _admin_step(self, sp: dict, gen: int, name: str, address: str, password: str, admin: List[str]) -> None:
        """The system changes the app needs, through sudo, with the password typed on the dashboard. Checked afterwards."""
        title = "Prepare the Spark (administrator rights)"
        user = sp.get("user") or ""
        self._install_update(gen, current="admin", note="Running on %s with administrator rights: %s" % (name, "; ".join(install.admin_commands(admin, user))))
        target = self._target(sp, address)
        code, out, err = sshlink.admin_run(target, password, admin)
        try:
            info = json.loads(out.strip().splitlines()[-1]) if out.strip() else None
        except (ValueError, IndexError):
            info = None
        if not isinstance(info, dict):
            lines = [line for line in (err or "").strip().splitlines()[-5:]] or ["no answer from the Spark"]
            raise self._install_failure(sp, address, "admin", title, lines, "the administrator step could not be run on the Spark.", admin)
        tail = [str(line) for line in info.get("output") or []]
        if password:
            tail = [line.replace(password, "(hidden)") for line in tail]
        if info.get("failed"):
            failed = str((info["failed"] or {}).get("action") or "")
            self.log("admin_failed", spark=sp["id"], action=failed, done=info.get("done") or [])
            raise self._install_failure(sp, address, "admin", title, tail or ["sudo ended with exit code %s" % (info["failed"] or {}).get("code")],
                                        "\"%s\" did not work." % {"docker-start": "Start Docker", "docker-group": "Give %s access to Docker" % user,
                                                                   "packages": "Install the missing system packages"}.get(failed, failed), admin)
        self.log("admin_done", spark=sp["id"], actions=admin)
        self._install_update(gen, tail=tail[-14:], note="Checking that the changes took effect")
        root = install.source_root()
        try:
            facts = self._preflight(sp, address, self.remote_dir_of(sp), root) if root else {}
        except ValueError as exc:
            raise self._install_failure(sp, address, "admin", title, [str(exc)], str(exc), admin)
        still = []
        if any(a.startswith("docker-") for a in admin) and not facts.get("docker_ok"):
            still.append("Docker still does not answer for %s (%s)." % (user or "the account", facts.get("docker_note") or "no answer"))
        if "pkg-python3-venv" in admin and not facts.get("venv"):
            still.append("Python still cannot create environments.")
        if "pkg-tmux" in admin and not facts.get("tmux"):
            still.append("tmux is still not there.")
        if still:
            raise self._install_failure(sp, address, "admin", title, tail + still, " ".join(still), admin)

    def _install_once(self, sp: dict, gen: int, name: str, address: str, password: str = "", admin: Optional[List[str]] = None,
                      model: bool = False) -> None:
        root = install.source_root()
        if root is None:
            raise _Fail("install_failed", "The app's files are no longer on this computer next to the gateway.")
        if admin:
            self._admin_step(sp, gen, name, address, password, list(admin))
        password = ""                                                 # noqa: F841  (not needed past the administrator step)
        target = self._target(sp, address)
        remote_dir = self.remote_dir_of(sp)
        self._install_update(gen, current="copy", tail=[], note="Copying the app to %s" % name)
        ok, why = install.send(target, root, remote_dir)
        if not ok:
            raise self._install_failure(sp, address, "copy", "Copy the app to the Spark", [why], why)
        steps = install.progress_steps(root)
        first = steps[1] if len(steps) > 2 else {"id": "setup-1", "title": "Set up"}
        self._install_update(gen, current=first["id"], note="Starting scripts/bootstrap.sh on %s" % name)
        code, out, err = sshlink.run_remote(target, sshlink.INSTALL_START, [remote_dir, "with-model" if model else ""], timeout=40)
        try:
            info = json.loads(out.strip().splitlines()[-1]) if code == 0 else {}
        except (ValueError, IndexError):
            info = {}
        if not (info.get("started") or info.get("why") == "already-running"):
            what = {"no-bootstrap": "scripts/bootstrap.sh is not in the folder after the copy.",
                    "no-folder": "the folder is not there after the copy."}.get(info.get("why") or "", "the setup could not be started on the Spark.")
            raise self._install_failure(sp, address, first["id"], first["title"], [line for line in (err or "").strip().splitlines()[-5:]], what)
        self._follow_install(gen, target, sp, name, address, MODEL_INSTALL_TIMEOUT if model else INSTALL_TIMEOUT)

    def _follow_install(self, gen: int, target: sshlink.Target, sp: dict, name: str, address: str, timeout: float = INSTALL_TIMEOUT) -> None:
        """Watch scripts/bootstrap.sh on the Spark until it ends. Returns when it succeeded; raises what the screen shows otherwise.

        The setup runs in a session of its own on the Spark, so a dropped connection does not stop it: the
        gateway keeps asking until the Spark answers again.
        """
        remote_dir = self.remote_dir_of(sp)
        steps = {step["id"]: step["title"] for step in install.progress_steps(install.source_root())}
        current = next((sid for sid in steps if sid.startswith("setup-")), "setup-1")
        deadline = time.time() + timeout
        unseen = quiet = 0
        tail: List[str] = []
        while True:
            self._sleep(2)
            code, out, err = sshlink.run_remote(target, sshlink.INSTALL_PROGRESS, [remote_dir], timeout=25)
            try:
                info = json.loads(out.strip().splitlines()[-1]) if code == 0 else None
            except (ValueError, IndexError):
                info = None
            if not isinstance(info, dict):
                unseen += 1
                if unseen > 60:
                    raise self._install_failure(sp, address, current, steps.get(current, "Set up"), tail,
                                                "%s has not answered for several minutes. The setup may still be running there; Try again shows it." % name)
                self._install_update(gen, note="%s does not answer right now. The setup goes on there; waiting to see it again." % name)
                continue
            unseen = 0
            step = info.get("step") or {}
            if isinstance(step.get("n"), int):
                current = "setup-%d" % step["n"]
                steps.setdefault(current, str(step.get("title") or "Set up"))
            tail = [str(line) for line in (info.get("tail") or [])]
            self._install_update(gen, current=current, tail=tail[-14:], note="")
            if info.get("exit") == 0:
                return
            if info.get("exit") is not None:
                raise self._install_failure(sp, address, current, steps.get(current, "Set up"), tail, "scripts/bootstrap.sh ended with exit code %s." % info["exit"])
            quiet = 0 if info.get("running") else quiet + 1
            if quiet >= 3:
                raise self._install_failure(sp, address, current, steps.get(current, "Set up"), tail,
                                            "the setup is no longer running on the Spark and did not say how it ended (it was stopped, or the Spark restarted).")
            if time.time() > deadline:
                raise self._install_failure(sp, address, current, steps.get(current, "Set up"), tail,
                                            "it has been running for more than %d minutes. It may still be running on the Spark; Try again shows it." % (timeout // 60))

    # ------------------------------------------------------------------ restarting the connected Spark
    def _api_get(self, path: str) -> Optional[Any]:
        """A GET to the connected Spark's API through the tunnel, with the API key. None when it does not answer."""
        with self._lock:
            tunnel, token = self._tunnel, self._tokens.get("api", "")
        if not tunnel:
            return None
        try:
            link = tunnel.connect(20)
            link.request("GET", path, headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
            answer = link.getresponse()
            body = answer.read()
            link.close()
            return json.loads(body.decode("utf-8")) if answer.status == 200 else None
        except (OSError, http.client.HTTPException, ValueError):
            return None

    def _connected(self) -> Tuple[str, dict, sshlink.Target, str]:
        with self._lock:
            live = self._live
            if self.conn["state"] != "connected" or not live:
                raise ValueError("The dashboard is not connected to a Spark right now.")
            return live["id"], live["record"], live["target"], self.conn.get("address") or live["target"].address

    def restart_check(self) -> Dict[str, Any]:
        """What a restart of the connected Spark would interrupt. Reads only."""
        spark_id, sp, target, address = self._connected()
        system = self._api_get("/api/system") or {}
        tasks = sorted(name for name, task in (system.get("background_tasks") or {}).items() if (task or {}).get("status") == "running")
        jobs = system.get("jobs_running") if isinstance(system.get("jobs_running"), int) else None
        busy = (["%d run%s queued or running" % (jobs, "" if jobs == 1 else "s")] if jobs else []) + ["the background task \"%s\"" % name for name in tasks]
        return {"spark": {"id": spark_id, "name": sp.get("name") or spark_id, "address": address, "user": sp.get("user") or ""},
                "busy": busy, "jobs_running": jobs, "tasks": tasks, "answered": bool(system)}

    def restart_start(self, password: str, force: bool = False) -> None:
        """Restart the connected Spark through sudo, then wait for it, start the app again and reconnect.

        The password is checked by sudo before anything happens; a wrong one leaves the connection as it is.
        Runs and background tasks that would be cut off stop the restart unless `force`."""
        _check_password(password)
        check = self.restart_check()
        if check["busy"] and not force:
            raise ValueError("Restarting now would stop %s. Wait until they finish, or confirm that they may be stopped." % " and ".join(check["busy"]))
        spark_id, sp, target, address = self._connected()
        name = sp.get("name") or spark_id
        before = sshlink.boot_id(target)
        if not before:
            raise ValueError("%s did not answer just now, so it was not restarted. Try again in a moment." % name)
        code, out, err = sshlink.admin_run(target, password, ["reboot"], timeout=90)
        try:
            info = json.loads(out.strip().splitlines()[-1]) if out.strip() else None
        except (ValueError, IndexError):
            info = None
        if not isinstance(info, dict):
            raise ValueError("The restart could not be asked for on %s (%s)." % (name, (err.strip().splitlines() or ["no answer"])[-1][:200]))
        if info.get("failed") or info.get("done") != ["reboot"]:
            said = [str(line).replace(password, "(hidden)") if password else str(line) for line in info.get("output") or []]
            self.log("restart_refused", spark=spark_id)
            text = "\n".join(said).lower()
            user = sp.get("user") or "the account"
            if "not in the sudoers" in text or "not allowed to execute" in text:
                why = "%s is not an administrator on %s, so it cannot restart it. Restart it with an administrator account, or with its power button." % (user, name)
            elif "password" in text or "sorry, try again" in text or "terminal is required" in text:
                why = "sudo on %s did not accept that password. Enter the password of %s on the Spark." % (name, user)
            else:
                why = "sudo on %s refused the restart%s." % (name, (": " + said[-1][:200]) if said else "")
            raise ValueError(why)
        self.log("restart_requested", spark=spark_id, forced=bool(force and check["busy"]))
        with self._lock:
            self._gen += 1
            gen = self._gen
            self._drop_link()
            self.conn = self._blank(auto=False)
            self.conn.update(state="restarting", step="down", spark={"id": spark_id, "name": name}, address=address, since=time.time(),
                             message="%s is restarting" % name, restart={"started": time.time(), "current": "down"})
        threading.Thread(target=self._restart_wait, args=(spark_id, gen, address, before), daemon=True, name="restart").start()

    # ------------------------------------------------------------------ Tailscale on the connected Spark
    def tailscale_status(self) -> Dict[str, Any]:
        """Is Tailscale on the connected Spark, and is it in a network? Reads only."""
        spark_id, sp, target, address = self._connected()
        extra = tailnet.access_key(self.root)
        answer, why = tailnet.remote(target, "look", timeout=60, access=extra)
        if answer is None:
            raise ValueError("%s did not say whether Tailscale is on it (%s)." % (sp.get("name") or spark_id, why))
        return {"spark": {"id": spark_id, "name": sp.get("name") or spark_id, "user": sp.get("user") or ""}, "ssh_key_name": extra.split()[-1] if extra else None,
                **tailnet.public(answer.get("facts"))}

    def tailscale_up(self, key: str, password: str = "", ssh_key: bool = False, finish_update: bool = False) -> Dict[str, Any]:
        """Join the connected Spark to a Tailscale network: install Tailscale and start its service if needed,
        then `tailscale up` with the auth key. The key and the password are used for this and not kept.
        ssh_key: also let the extra key of this computer (tailnet.access_key) log in to the Spark's account; every
        disconnect removes it.
        finish_update: first finish a system update that was cut off (`dpkg --configure -a`), which Ubuntu
        requires before it installs anything; only when the person chose it, since it also restarts what
        those packages run, Docker among them."""
        _check_password(password)
        if key:
            cleaned = tailnet.clean_key(key)
            if not cleaned:
                raise ValueError("That is not a Tailscale auth key. It starts with tskey- (for example tskey-auth-...).")
            key = cleaned
        extra = tailnet.access_key(self.root)
        if ssh_key and not extra:
            raise ValueError("No extra SSH key is set up on this computer.")
        spark_id, sp, target, address = self._connected()
        self.log("tailscale_up_requested", spark=spark_id, with_key=bool(key), ssh_key=bool(ssh_key), finish_update=bool(finish_update))
        options = tuple(name for name, on in (("ssh-key", ssh_key), ("finish-update", finish_update)) if on)
        answer, why = tailnet.remote(target, "up", options, password=password, key=key, timeout=3600 if finish_update else 1500, access=extra)
        return self._tailscale_answer("up", spark_id, sp, answer, why, password, key)

    def tailscale_down(self, logout: bool = False, stop_service: bool = False, password: str = "") -> Dict[str, Any]:
        """Disconnect the connected Spark from its Tailscale network (logout: leave it for good), and
        optionally stop the Tailscale service there."""
        _check_password(password)
        spark_id, sp, target, address = self._connected()
        options = tuple(name for name, on in (("logout", logout), ("stop-service", stop_service)) if on)
        self.log("tailscale_down_requested", spark=spark_id, logout=bool(logout), stop_service=bool(stop_service))
        answer, why = tailnet.remote(target, "down", options, password=password, timeout=300, access=tailnet.access_key(self.root))
        return self._tailscale_answer("down", spark_id, sp, answer, why, password, "")

    def _tailscale_answer(self, action: str, spark_id: str, sp: dict, answer: Optional[dict], why: str, password: str, key: str) -> Dict[str, Any]:
        name, user = sp.get("name") or spark_id, sp.get("user") or "the account"
        if answer is None:
            self.log("tailscale_failed", spark=spark_id, action=action, why="no answer")
            raise ValueError("%s did not answer about Tailscale (%s). Nothing was confirmed; look at its state again." % (name, why))
        fail = answer.get("failed")
        if fail:
            text = str(fail.get("text") or "")
            for s in (password, key):
                if s:
                    text = text.replace(s, "(hidden)")
            low = text.lower()
            self.log("tailscale_failed", spark=spark_id, action=action, step=fail.get("step"), code=fail.get("code"))
            if fail.get("step") == "unfinished" or "dpkg was interrupted" in low:
                count = fail.get("unfinished")
                why2 = ("%s has a system update that was cut off: %s unpacked but not set up, and Ubuntu installs nothing new until "
                        "that is finished. Choose to finish it first and connect again, or run sudo dpkg --configure -a on the Spark yourself."
                        % (name, ("%d packages were" % count) if isinstance(count, int) else "some packages were"))
            elif "needs to be reinstalled" in low:
                found = re.search(r"package (\S+) needs to be reinstalled", text)
                what = found.group(1).split(":")[0] if found and re.fullmatch(r"[a-z0-9][a-z0-9+.-]{0,80}", found.group(1).split(":")[0]) else "<package>"
                why2 = ("Ubuntu on %s will not install anything: an earlier update left %s half-installed, and that version can no longer "
                        "be downloaded. Run sudo dpkg --remove --force-remove-reinstreq %s on the Spark, then connect again." % (name, what, what))
            elif fail.get("needs_key"):
                why2 = "%s is not signed in to a Tailscale network yet: enter an auth key." % name
            elif fail.get("needs_password") or "a password is required" in low or "terminal is required" in low:
                why2 = "This needs administrator rights on %s once: enter the password of %s." % (name, user)
            elif "not in the sudoers" in low or "not allowed to execute" in low:
                why2 = "%s is not an administrator on %s, so it cannot install or start Tailscale there." % (user, name)
            elif "incorrect password" in low or "sorry, try again" in low:
                why2 = "sudo on %s did not accept that password. Enter the password of %s on the Spark." % (name, user)
            elif fail.get("step") == "connect" and ("invalid key" in low or "auth key" in low or "authkey" in low or "expired" in low):
                why2 = "Tailscale refused the auth key: it may be used up, expired or mistyped. Ask for a new one. (%s)" % text.splitlines()[-1][:200]
            else:
                steps = {"ssh-key": "changing the SSH access key", "verify": "checking the disconnect", "download": "downloading Tailscale's package key", "finish": "finishing the cut-off system update", "install": "installing Tailscale", "service": "starting or stopping the Tailscale service",
                         "connect": "connecting to the network", "disconnect": "disconnecting", "logout": "leaving the network"}
                why2 = "%s failed on %s%s" % (steps.get(str(fail.get("step")), "Tailscale"), name, (": " + text.splitlines()[-1][:300]) if text.strip() else ".")
                why2 = why2[0].upper() + why2[1:]
            raise ValueError(why2)
        self.log("tailscale_" + action, spark=spark_id, done=answer.get("done"), state=(answer.get("facts") or {}).get("state"))
        return {"spark": {"id": spark_id, "name": name, "user": sp.get("user") or ""}, "done": answer.get("done") or [],
                "ssh_key_name": (tailnet.access_key(self.root).split() or [None])[-1], **tailnet.public(answer.get("facts"))}

    def _restart_update(self, gen: int, current: str, message: str) -> None:
        with self._lock:
            if gen != self._gen or self._closing:
                raise _Stop()
            self.conn.update(step=current, message=message, restart=dict(self.conn.get("restart") or {}, current=current))

    def _restart_wait(self, spark_id: str, gen: int, address: str, before: str) -> None:
        sp = self.registry.get(spark_id) or {"id": spark_id}
        name = sp.get("name") or spark_id
        try:
            started = time.time()
            target = self._target(sp, address)
            while True:                                               # until it no longer answers, or answers with a new boot id
                self._sleep(3)
                now = sshlink.boot_id(target, timeout=8)
                if now != before:
                    break
                if time.time() - started > RESTART_DOWN:
                    raise _Fail("restart", "%s was asked to restart, but it is still running after %d minutes. Connect to it again, or restart it by hand."
                                % (name, RESTART_DOWN // 60))
            self.log("restart_down", spark=spark_id)
            self._restart_update(gen, "up", "Waiting for %s to come back" % name)
            started = time.time()
            while True:
                if now and now != before:
                    break
                if now == before and time.time() - started > RESTART_DOWN:  # it only stopped answering for a moment
                    raise _Fail("restart", "%s was asked to restart, but it is still running (same start as before). Connect to it again, or restart it by hand." % name)
                self._sleep(5)
                found = address if sshlink.boot_id(target, timeout=8) else None
                if not found and time.time() - started > 60:
                    found = self._locate(sp)                          # it may have come back at another address
                if found:
                    target = self._target(sp, found)
                    address = found
                    now = sshlink.boot_id(target, timeout=8)
                if time.time() - started > RESTART_UP:
                    raise _Fail("restart", "%s has not come back %d minutes after its restart. Check that it is on and joined to this network, then connect to it again."
                                % (name, RESTART_UP // 60))
            self.log("restart_up", spark=spark_id, address=address, seconds=int(time.time() - started))
            self._restart_update(gen, "start", "%s is back. Starting the AI Workforce" % name)
        except _Stop:
            return
        except _Fail as fail:
            self.log("restart_failed", spark=spark_id)
            with self._lock:
                if gen == self._gen:
                    self.conn.update(state="error", error={"code": fail.code, "message": fail.message}, message="", restart=None, auto=False)
            return
        with self._lock:
            if gen != self._gen:
                return
            self.conn.update(state="connecting", step="locate", restart=None, message="%s is back. Connecting" % name)
        self._connect(spark_id, gen, False)                           # starts the app and the model, as after any restart

    # ------------------------------------------------------------------ bringing the app on the connected Spark up to date
    def _look(self, sp: dict, target: sshlink.Target) -> Dict[str, Any]:
        """What LOOK finds on the Spark (reading only). Raises ValueError with words for the screen."""
        name = sp.get("name") or sp["id"]
        seen, why = update.look(target, self.remote_dir_of(sp))
        if seen is None:
            raise ValueError({"auth": "%s no longer accepts the saved sign-in. Choose the Spark again and sign in." % name,
                              "hostkey": "The device at %s does not present the identity saved for %s, so nothing was sent to it." % (target.address, name),
                              "unreachable": "%s did not answer just now. Try again in a moment." % name}.get(
                                  why, "%s could not be compared with this computer (python3 is needed on the Spark)." % name))
        return seen

    def _note_hint(self, spark_id: str, **fields: Any) -> Dict[str, Any]:
        root = install.source_root()
        hint = {"spark": spark_id, "checked": time.time(), "stamp": update.local_stamp(root) if root else "", **fields}
        with self._lock:
            self._hint = hint
        return hint

    def update_peek(self) -> Optional[Dict[str, Any]]:
        """Compare the connected Spark with this computer's copy of the app (reading only) and keep the answer
        for the dashboard: is there something to update?"""
        try:
            spark_id, sp, target, _address = self._connected()
        except ValueError:
            return None
        root = install.source_root()
        if root is None:
            return self._note_hint(spark_id, possible=False, available=False, changes=0)
        try:
            seen = self._look(sp, target)
        except ValueError as exc:
            return self._note_hint(spark_id, possible=None, available=False, changes=0, error=str(exc))
        diff = update.compare(update.local_files(root), seen)
        return self._note_hint(spark_id, possible=bool(seen.get("deployment")), available=bool(diff["put"] or diff["remove"]),
                               changes=len(diff["put"]) + len(diff["remove"]), build_here=diff["build_here"], build_spark=diff["build_spark"],
                               last=seen.get("last"), declared=seen.get("declared"))

    def peek_if_due(self) -> bool:
        """Called when a dashboard page asks for the state: start a comparison when none was made for this
        Spark, the last one is old, or the app's files on this computer changed. Never waits for it."""
        now = time.time()
        with self._lock:
            if self._peeking or self._closing or self.conn["state"] != "connected" or not self._live:
                return False
            spark_id = self._live["id"]
            hint = dict(self._hint)
            due = hint.get("spark") != spark_id or now - hint.get("checked", 0) > UPDATE_PEEK_EVERY
            if not due and now - self._stamp_at < 20:
                return False
            self._stamp_at = now
        if not due:
            root = install.source_root()
            due = bool(root) and update.local_stamp(root) != hint.get("stamp")
        if not due:
            return False
        with self._lock:
            if self._peeking:
                return False
            self._peeking = True

        def work() -> None:
            try:
                self.update_peek()
            except Exception as exc:                                  # a comparison must never take the gateway down
                self.log("update_peek_failed", error="%s: %s" % (type(exc).__name__, exc))
            finally:
                self._peeking = False

        threading.Thread(target=work, daemon=True, name="update-peek").start()
        return True

    # ---- published versions
    def versions(self, full: bool = False) -> Dict[str, Any]:
        """What the dashboard shows about versions. `full` adds the list with the notes."""
        own = install.source_root()
        out = self.releases.summary()                          # before the list: a check that ends in between must not pass for finished with the old one
        known = self.releases.known()
        with self._lock:
            live = self.conn["state"] == "connected" and self._hint.get("spark") == (self.conn.get("spark") or {}).get("id")
            build = self._hint.get("build_spark") if live else None
            declared = self._hint.get("declared") if live else None
        mine = releases.version_of(own)
        latest = known[0]["version"] if known else None
        working = releases.is_working_copy(own)
        # `version`: the published version whose files the Spark has exactly. `declared`: what its own version file says,
        # which is all that is known about a build that was never published.
        out.update(latest=latest, spark={"version": self._release_of(build, known), "build": build, "declared": declared if releases.valid(declared) else None},
                   dashboard={"version": mine, "working_copy": working, "behind": bool(not working and own and releases.newer(latest, mine))})
        if full:
            out["items"] = known
            out["own_app"] = self.app_update.status()
        return out

    def _release_of(self, build: Optional[str], known: Optional[List[Dict[str, Any]]] = None) -> Optional[str]:
        """The published version whose files are exactly these, or None."""
        return next((item["version"] for item in (known if known is not None else self.releases.known()) if build and item["build"] == build), None)

    def releases_if_due(self) -> bool:
        """Called when a dashboard page asks for the state: ask GitHub for new versions when that was long ago. Never waits for it."""
        if self._closing or not self.releases.due():
            return False
        threading.Thread(target=self.releases_refresh, daemon=True, name="releases").start()
        return True

    def releases_refresh(self) -> Dict[str, Any]:
        self.releases.refresh()
        state = self.releases.summary()
        self.log("releases_checked", error=state["error"], refused=[item["version"] for item in state["refused"]])
        return self.versions(full=True)

    def dashboard_use(self, version: str) -> None:
        """Move the dashboard on this computer to a newer published version. The gateway starts again from it."""
        own = install.source_root()
        if releases.is_working_copy(own):
            raise ValueError("This dashboard runs from a working copy of the project (%s), which is not replaced. Update that folder itself." % own)
        if not releases.newer(version, releases.version_of(own)):
            raise ValueError("The dashboard on this computer already runs that version or a newer one.")
        with self._lock:
            if self.conn["state"] in ("installing", "updating", "restarting"):
                raise ValueError("Something is under way on the Spark. Update the dashboard when it has finished.")
        self._move_to(version)

    def _move_to(self, version: str) -> None:
        if self.switcher is None:
            raise ValueError("This gateway cannot start itself again. Stop it and open the dashboard again.")
        before = self.releases.current()
        try:
            self.releases.use(version)
            self.switcher(version)
        except (releases.ReleaseError, OSError) as exc:
            if self.releases.current() != before:
                self.releases.use(before, check=False)
            self.log("dashboard_move_failed", version=version, error=str(exc), before=before)
            raise ValueError(str(exc) if isinstance(exc, releases.ReleaseError) else "The dashboard could not be moved to version %s (%s)." % (version, type(exc).__name__))
        self.log("dashboard_moved", version=version)

    def _source(self, version: Optional[str]) -> Path:
        """The files an update copies: a published version, or this computer's own copy of the app."""
        if version is not None:
            try:
                return self.releases.ensure(version)
            except releases.ReleaseError as exc:
                raise ValueError(str(exc))
            except OSError as exc:
                raise ValueError("Version %s could not be kept on this computer (%s)." % (version, type(exc).__name__))
        root = install.source_root()
        if root is None:
            raise ValueError("The app's files are not on this computer next to the gateway, so a Spark cannot be updated from here.")
        return root

    def _plan_for(self, root: Path, sp: dict, address: str, seen: Dict[str, Any], version: Optional[str],
                  local: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
        older = False
        if version is not None:
            there = self._release_of(update.build_id(seen["files"])) if seen.get("files") else None
            older = releases.newer(there, version)
        return update.build_plan(root, sp, address, self.remote_dir_of(sp), seen, local, release=version, older=older, follows=self._follows(version))

    def _follows(self, version: Optional[str]) -> bool:
        """Does the dashboard on this computer move to this version once a Spark runs it? Only forward, and never a working copy."""
        own = install.source_root()
        return bool(version and self.switcher and own and not releases.is_working_copy(own) and releases.newer(version, releases.version_of(own)))

    def update_check(self, version: Optional[str] = None) -> Dict[str, Any]:
        """Look at the connected Spark (reading only) and return everything an update would do there. Nothing is
        changed on it. `version`: a published version instead of this computer's own copy."""
        spark_id, sp, target, address = self._connected()
        root = self._source(version)
        seen = self._look(sp, target)
        plan = self._plan_for(root, sp, address, seen, version)
        token = secrets.token_urlsafe(24)
        with self._lock:
            now = time.time()
            self._plans = {k: v for k, v in self._plans.items() if v["expires"] > now}
            if len(self._plans) >= 16:
                self._plans.clear()
            self._plans[hashlib.sha256(token.encode()).hexdigest()] = {"kind": "update", "spark": spark_id, "digest": plan.pop("digest"), "expires": now + PLAN_TTL, "version": version}
        if version is None:
            self._note_hint(spark_id, possible=bool(seen.get("deployment")), available=not plan["nothing"], changes=plan["put_count"] + plan["remove_count"],
                            build_here=plan["build"]["here"], build_spark=plan["build"]["spark"], last=seen.get("last"), declared=seen.get("declared"))
        plan.update(plan=token, expires_in=PLAN_TTL)
        self.log("update_planned", spark=spark_id, version=version, files=plan["put_count"], removed=plan["remove_count"], blockers=len(plan["blockers"]))
        return plan

    def update_start(self, token: str, force: bool = False) -> None:
        """Start the update that was shown as a plan. The plan is good for one start, and only while the
        files it listed are still the files that differ. `force`: work that is running on the Spark may be stopped."""
        key = hashlib.sha256(token.encode()).hexdigest() if isinstance(token, str) and 0 < len(token) <= 200 else ""
        with self._lock:
            item = self._plans.pop(key, None)
        spark_id, sp, target, address = self._connected()
        name = sp.get("name") or spark_id
        stale = "That list of changes is no longer current. Open the update again to see it afresh."
        if not item or item.get("kind") != "update" or item["expires"] <= time.time() or item["spark"] != spark_id:
            raise ValueError(stale)
        version = item.get("version")
        root = self._source(version)
        seen = self._look(sp, target)
        local = update.local_files(root)
        plan = self._plan_for(root, sp, address, seen, version, local)
        if plan["blockers"]:
            raise ValueError(" ".join(plan["blockers"]))
        if plan["nothing"]:
            raise ValueError("Nothing differs any more: %s has the same files as %s." % (name, "version %s" % version if version else "this computer"))
        if plan["digest"] != item["digest"]:
            raise ValueError("The files changed since that list was made, on this computer or on %s. Open the update again to see what would change now." % name)
        if plan["busy"] and not force:
            raise ValueError("Updating now would stop %s. Wait until that has finished, or confirm that it may be stopped." % " and ".join(plan["busy"]))
        diff = update.compare(local, seen)
        update_id = update.new_id()
        steps = [{"id": "send", "title": "Copy the files to the Spark"}] + [{"id": step["id"], "title": step["title"]} for step in plan["steps"]]
        with self._lock:
            if self.conn["state"] != "connected":
                raise ValueError("The dashboard is not connected to a Spark right now.")
            self._gen += 1
            gen = self._gen
            self._drop_link()
            self._update_result = None
            self.conn = self._blank(auto=False)
            self.conn.update(state="updating", step="update", spark={"id": spark_id, "name": name}, address=address, since=time.time(),
                             message=("Installing version %s on %s" % (version, name)) if version else "Updating %s" % name,
                             update={"id": update_id, "steps": steps, "current": "send", "note": "", "started": time.time(),
                                     "files": len(diff["put"]), "removed": len(diff["remove"]), "size": plan["size"], "pip": plan["pip"],
                                     "version": version})
        self.log("update_started", spark=spark_id, id=update_id, version=version, files=len(diff["put"]), removed=len(diff["remove"]), pip=plan["pip"],
                 forced=bool(force and plan["busy"]))
        threading.Thread(target=self._update, args=(spark_id, gen, address, root, local, diff, update_id, bool(force), bool(plan["pip"]), version),
                         daemon=True, name="update").start()

    def update_seen(self) -> None:
        """The dashboard has shown how the last update ended."""
        self._keep_result(None)

    def _keep_result(self, result: Optional[Dict[str, Any]]) -> None:
        """In a file as well: the gateway may start again from the new version before a page has shown it."""
        with self._lock:
            self._update_result = result
            try:
                if result is None:
                    (self.root / "last_update.json").unlink()
                else:
                    write_private(self.root / "last_update.json", json.dumps(result) + "\n")
            except OSError:
                pass

    def _update_show(self, gen: int, **fields: Any) -> None:
        with self._lock:
            if gen != self._gen or self._closing:
                raise _Stop()
            shown = dict(self.conn.get("update") or {})
            shown.update(fields)
            self.conn["update"] = shown

    def _update(self, spark_id: str, gen: int, address: str, root: Path, local: Dict[str, Dict[str, Any]], diff: Dict[str, Any],
                update_id: str, force: bool, pip: bool, version: Optional[str] = None) -> None:
        sp = self.registry.get(spark_id) or {"id": spark_id}
        name = sp.get("name") or spark_id
        remote_dir = self.remote_dir_of(sp)
        final: Dict[str, Any]
        try:
            target = self._target(sp, address)
            ok, why = update.send(target, root, remote_dir, local, diff, update_id)
            if not ok:
                raise _Fail("update_failed", "The files could not be copied to %s: %s" % (name, why), {"changed": False})
            self._update_show(gen, current="check", note="")
            info = update.start(target, remote_dir, update_id, force)
            if not info.get("started"):
                raise _Fail("update_failed", {"already-running": "Another update is already running on %s. Nothing was changed by this one." % name,
                                              "not-staged": "The files did not arrive on %s. Nothing was changed there." % name}.get(
                                                  info.get("why") or "", "The update could not be started on %s. Nothing was changed there." % name), {"changed": False})
            final = self._follow_update(gen, target, remote_dir, update_id, name, UPDATE_PIP_TIMEOUT if pip else UPDATE_TIMEOUT)
        except _Stop:
            return
        except _Fail as fail:
            final = {"ok": False, "error": fail.message, "output": fail.extra.get("output") or [], "changed": fail.extra.get("changed"), "unknown": fail.extra.get("unknown", False)}
        except Exception as exc:                                      # an unexpected fault is reported, never swallowed
            self.log("update_crashed", spark=spark_id, error="%s: %s" % (type(exc).__name__, exc))
            final = {"ok": False, "error": "The gateway hit an unexpected problem while updating (%s). See gateway.log." % type(exc).__name__, "unknown": True}
        ok = bool(final.get("ok"))
        result = {"spark": spark_id, "name": name, "id": update_id, "version": version, "at": time.time(), "ok": ok, "files": len(diff["put"]), "removed": len(diff["remove"]),
                  "message": "" if ok else str(final.get("error") or "The update did not finish."), "output": [str(line)[:400] for line in (final.get("output") or [])][-30:],
                  "rolled_back": bool(final.get("rolled_back")), "changed": bool(final.get("changed")) if final.get("changed") is not None else None,
                  "api_running": final.get("api_running"), "unknown": bool(final.get("unknown")), "busy": list(final.get("busy") or []),
                  "build": diff["build_here"] if ok else None, "kept_in": "%s/var/updates/%s" % (remote_dir, update_id) if final.get("changed") or ok or final.get("rolled_back") else None}
        self.log("update_finished" if ok else "update_failed", spark=spark_id, id=update_id, rolled_back=result["rolled_back"], api_running=result["api_running"])
        self._keep_result(result)
        with self._lock:
            self._hint = {}
            if gen != self._gen:
                return
            self.conn.update(state="connecting", step="locate", update=None,
                             message=("%s was updated. Reconnecting" if ok else "Reconnecting to %s") % name)
        if ok and version and self._follows(version):
            try:                                                      # a Spark's new features are shown by the dashboard of that version
                self._move_to(version)                                # the gateway starts again and connects to this Spark by itself
                return
            except ValueError:
                pass                                                  # logged; the dashboard goes on as it is
        self._connect(spark_id, gen, False)

    def _follow_update(self, gen: int, target: sshlink.Target, remote_dir: str, update_id: str, name: str, timeout: float) -> Dict[str, Any]:
        """Watch the update on the Spark until it says how it ended, and return that. It runs there in a
        session of its own, so a dropped connection does not stop it: the gateway keeps asking."""
        deadline = time.time() + timeout
        unseen = quiet = 0
        while True:
            self._sleep(1.5)
            info = update.progress(target, remote_dir, update_id)
            if info is None:
                unseen += 1
                if unseen > 40:
                    raise _Fail("update_failed", "%s has not answered for more than a minute. The update goes on there by itself and undoes itself if it fails; "
                                "connect again to see how it ended." % name, {"unknown": True})
                self._update_show(gen, note="%s does not answer right now. The update goes on there; waiting to see it again." % name)
                continue
            unseen = 0
            state = info.get("state") or {}
            if state:
                self._update_show(gen, current=str(state.get("step") or "check"), note=str(state.get("note") or ""))
            if state.get("done"):
                return state
            quiet = 0 if info.get("running") else quiet + 1
            if quiet >= 3:
                raise _Fail("update_failed", "The update is no longer running on %s and did not say how it ended (it was stopped, or the Spark restarted)." % name,
                            {"unknown": True, "output": [str(line) for line in info.get("log") or []], "changed": state.get("changed")})
            if time.time() > deadline:
                raise _Fail("update_failed", "The update on %s has been running for more than %d minutes. It may still be running there; connect again to see how it ended."
                            % (name, timeout // 60), {"unknown": True, "changed": state.get("changed")})

    # ------------------------------------------------------------------ keeping the connection up
    def busy(self) -> bool:
        with self._lock:
            return self.conn["state"] in ("installing", "updating", "restarting")

    def app_tick(self) -> None:
        """The app looks for a newer version of itself, also with no dashboard page open, and puts it in place
        when nothing is under way and nobody uses the dashboard."""
        if self.app_update.app is None or self._closing:
            return
        try:
            self.releases_if_due()
            self.app_update.tick(self.busy(), time.time() - self._page_seen > appupdate.IDLE, self.port)
        except Exception as exc:                                       # an update must never take the gateway down
            self.log("app_update_failed", error="%s: %s" % (type(exc).__name__, exc))

    def app_update_now(self) -> str:
        return self.app_update.now(self.busy(), self.port)

    def watch(self) -> None:
        """Runs for the life of the gateway: when the tunnel dies, find the Spark again and reopen it."""
        ticks = 0
        while not self._closing:
            self._sleep(2)
            ticks += 1
            if ticks % (appupdate.TICK_EVERY // 2) == 5:
                self.app_tick()
            with self._lock:
                broken = self.conn["state"] == "connected" and (self._tunnel is None or not self._tunnel.alive())
                spark = (self.conn.get("spark") or {}).get("id")
                if broken:
                    self._gen += 1
                    gen = self._gen
                    self._drop_link()
                    self.conn.update(state="reconnecting", message="The connection was lost. Reconnecting.")
            if broken and spark:
                self.log("link_lost", spark=spark)
                self._connect(spark, gen, True)

    def close(self) -> None:
        with self._lock:
            self._closing = True
            self._gen += 1
            self._drop_link()

    # ------------------------------------------------------------------ the one place a key leaves this module
    def forward(self, method: str, target: str, body: Optional[bytes], content_type: Optional[str], accept: Optional[str],
                approver: bool) -> Tuple[int, List[Tuple[str, str]], bytes]:
        """Send a dashboard request to the Spark's API with the keys attached. Returns (status, headers, body)."""
        for attempt in (0, 1):
            with self._lock:
                state, tunnel, tokens = self.conn["state"], self._tunnel, dict(self._tokens)
                name = (self.conn.get("spark") or {}).get("name") or "the Spark"
            if state != "connected" or not tunnel or not tokens.get("api"):
                waiting = state in ("connecting", "reconnecting")
                return self._problem(503, state, ("The connection to %s is being restored." % name) if waiting else "No Spark is connected.")
            headers = {"Accept": accept or "application/json", "Authorization": "Bearer " + tokens["api"], "Accept-Encoding": "identity"}
            if body is not None:
                headers["Content-Type"] = content_type or "application/json"
            if approver:
                headers["X-Approver-Token"] = tokens.get("approver", "")
            try:
                link = tunnel.connect(UPSTREAM_TIMEOUT)
                link.request(method, target, body=body, headers=headers)
                answer = link.getresponse()
                data = answer.read()
                link.close()
            except (OSError, http.client.HTTPException) as exc:
                return self._problem(502, "upstream", "%s did not answer through the secure connection (%s). The gateway keeps trying to reconnect."
                                     % (name, type(exc).__name__))
            stale = answer.status == 401 or (approver and answer.status == 403 and b"approver token" in data)
            if stale and attempt == 0 and self._refresh_keys():
                continue                                             # both refusals happen before the API acts, so a retry is safe
            if answer.status == 401:
                return self._problem(502, "key", "%s rejected the stored API key, and reading it again from the Spark did not help. Restart the API there (scripts/stop.sh && scripts/start.sh)." % name)
            kept = [(k, v) for k, v in answer.getheaders() if k.lower() in ("content-type", "content-disposition")]
            return answer.status, kept, data
        return self._problem(502, "key", "The stored API key was rejected.")

    def _problem(self, status: int, code: str, detail: str) -> Tuple[int, List[Tuple[str, str]], bytes]:
        return status, [("Content-Type", "application/json")], json.dumps({"detail": detail, "gateway": code}).encode("utf-8")

    def _refresh_keys(self) -> bool:
        """The Spark's keys changed since they were stored: read them again. True when they differ."""
        with self._lock:
            live, before = self._live, dict(self._tokens)
        if not live or not self.allow("refresh-keys", 3, 60):
            return False
        try:
            after = self._fetch_keys(live["target"], live["record"], {"api_running": False}, store_in_place=True)
        except _Fail:
            return False
        return after != before
