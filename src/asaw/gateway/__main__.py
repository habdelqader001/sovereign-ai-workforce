"""Command line of the local gateway.

    python3 -m asaw.gateway            start it if needed and open the dashboard, signed in
    python3 -m asaw.gateway start      start it in the background without opening a browser
    python3 -m asaw.gateway status     what it is connected to and which browsers are signed in
    python3 -m asaw.gateway stop       stop it
    python3 -m asaw.gateway restart    stop it and start it again; signed-in browsers stay signed in
    python3 -m asaw.gateway doctor     check, without touching any key, that a first connection will work
    python3 -m asaw.gateway url        print a one-time sign-in link for another browser
    python3 -m asaw.gateway forget ID  remove a Spark's saved keys from this computer
    python3 -m asaw.gateway serve      run in the foreground (what "open" starts in the background)
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any, Optional, Tuple

from . import netscan, releases
from .core import Gateway
from .server import DEFAULT_PORT, runtime_path, serve
from .store import control_key, default_secret_store, home, read_json


def _call(port: int, method: str, path: str, control: Optional[str] = None, timeout: float = 5) -> Tuple[int, Any]:
    headers = {"Host": "localhost:%d" % port}
    if control:
        headers["X-ASAW-Control"] = control
        headers["Content-Length"] = "0"
    try:
        link = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        link.request(method, path, headers=headers)
        answer = link.getresponse()
        raw = answer.read()
        link.close()
    except (OSError, http.client.HTTPException):
        return 0, None
    try:
        return answer.status, json.loads(raw.decode("utf-8"))
    except ValueError:
        return answer.status, None


def _running(root: Path, port: Optional[int]) -> Optional[int]:
    """The port of a gateway that answers on this computer, or None."""
    info = read_json(runtime_path(root), {})
    candidates = [p for p in (port, info.get("port") if isinstance(info, dict) else None) if p]
    for candidate in dict.fromkeys(candidates):
        status, data = _call(int(candidate), "GET", "/healthz", timeout=2)
        if status == 200 and isinstance(data, dict) and data.get("service") == "asaw-gateway":
            return int(candidate)
    return None


SRC = Path(__file__).resolve().parents[2]


def _hand_over(root: Path, argv: list) -> None:
    """When the dashboard was moved to a published version that is newer than this folder, go on as that one.
    Its files are checked against the signed list first; if they are not right, this folder's code runs."""
    if os.environ.get("ASAW_GATEWAY_HANDED"):
        return
    better = releases.Releases(root).better_than(SRC.parent)
    if better is None:
        return
    env = dict(os.environ, PYTHONPATH=str(better / "src"), ASAW_GATEWAY_HANDED="1")
    os.chdir(str(root))                                       # "python3 -m" looks in the current folder first
    sys.stdout.flush()
    os.execve(sys.executable, [sys.executable, "-m", "asaw.gateway"] + argv, env)


def _outdated(port: int) -> bool:
    """Does an older version than this one run? (A new copy was downloaded while the old gateway kept running.)"""
    _, data = _call(port, "GET", "/healthz", timeout=2)
    return isinstance(data, dict) and "app" in data and releases.newer(releases.version_of(SRC.parent), data.get("app"))


def _start_background(root: Path, port: int, src: Optional[str] = None) -> Optional[int]:
    env = dict(os.environ)
    env["PYTHONPATH"] = src or str(SRC)
    log = open(str(root / "gateway.out"), "a", encoding="utf-8")
    try:
        os.chmod(str(root / "gateway.out"), 0o600)
        subprocess.Popen([sys.executable, "-m", "asaw.gateway", "serve", "--port", str(port)], env=env, cwd=str(root),
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    finally:
        log.close()
    for _ in range(100):
        time.sleep(0.15)
        found = _running(root, port)
        if found:
            return found
    return None


def _launch_url(root: Path, port: int) -> Optional[str]:
    status, data = _call(port, "POST", "/gateway/control/launch-code", control_key(root))
    if status != 200 or not isinstance(data, dict) or not data.get("code"):
        return None
    return "http://localhost:%d/#launch=%s" % (port, data["code"])


def cmd_open(args: argparse.Namespace) -> int:
    root = home()
    port = _running(root, args.port)
    if port and _outdated(port) and _stop(root, port):
        args.port, port = port, None
    if not port:
        port = _start_background(root, args.port or DEFAULT_PORT)
        if not port:
            print("The gateway did not start. See %s." % (root / "gateway.out"))
            return 1
    url = _launch_url(root, port)
    if not url:
        print("The gateway is running on port %d but did not give out a sign-in link." % port)
        return 1
    if args.print_only:
        print(url)
        return 0
    opened = subprocess.call(["open", url]) == 0 if sys.platform == "darwin" else webbrowser.open(url)
    print("Sovereign AI Workforce dashboard: http://localhost:%d" % port)
    if opened:
        print("It is open in your browser and signed in. You can close this window; the gateway keeps running in the background.")
    else:
        print("Open this link within two minutes to sign in (it works once):\n  " + url)
    if not os.environ.get("ASAW_GATEWAY_APP"):                  # the Mac app has a menu for that
        print("Stop it with:  ./open-dashboard.command stop")
    return 0


def cmd_start(args: argparse.Namespace) -> int:
    """Start the gateway in the background without opening a browser."""
    root = home()
    port = _running(root, args.port)
    if port:
        print("The gateway is already running on http://localhost:%d." % port)
        return 0
    port = _start_background(root, args.port or DEFAULT_PORT)
    if not port:
        print("The gateway did not start. See %s." % (root / "gateway.out"))
        return 1
    print("Gateway started on http://localhost:%d. Browsers that were signed in stay signed in." % port)
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    root = home()
    if _running(root, args.port):
        print("A gateway is already running.")
        return 1
    return serve(args.port or DEFAULT_PORT, root)


def cmd_status(args: argparse.Namespace) -> int:
    root = home()
    port = _running(root, args.port)
    if not port:
        print("The gateway is not running.")
        return 1
    status, data = _call(port, "POST", "/gateway/control/status", control_key(root))
    if status != 200 or not isinstance(data, dict):
        print("The gateway on port %d did not answer the status request." % port)
        return 1
    conn = data.get("connection") or {}
    spark = conn.get("spark") or {}
    place = {"keychain": "the keychain", "file": "a private file"}.get(str(data.get("keys_kept_in")), "memory only")
    print("Gateway: http://localhost:%d  (pid %s, keys kept in %s)" % (port, data.get("pid"), place))
    print("Signed-in browsers: %s" % data.get("sessions"))
    for item in data.get("browsers") or []:
        print("  browser %s  signed in %s, last used %s" % (item.get("id"), time.strftime("%Y-%m-%d %H:%M", time.localtime(item.get("created") or 0)),
                                                      time.strftime("%H:%M", time.localtime(item.get("seen") or 0))))
    print("Connection: %s%s%s" % (conn.get("state"), (" to " + str(spark.get("name"))) if spark.get("name") else "",
                                  (" at " + str(conn.get("address"))) if conn.get("address") else ""))
    if conn.get("error"):
        print("  " + str(conn["error"].get("message")))
    for sp in data.get("sparks") or []:
        print("  %-18s %-16s %s" % (sp.get("name"), sp.get("address") or "not on this network", "saved keys" if sp.get("keys_saved") else ""))
    return 0


def _stop(root: Path, port: int) -> bool:
    _call(port, "POST", "/gateway/control/stop", control_key(root))
    for _ in range(50):
        if not _running(root, port):
            return True
        time.sleep(0.2)
    return False


def cmd_stop(args: argparse.Namespace) -> int:
    root = home()
    port = _running(root, args.port)
    if not port:
        print("The gateway is not running.")
        return 0
    if _stop(root, port):
        print("Gateway stopped.")
        return 0
    print("The gateway did not stop.")
    return 1


def cmd_restart(args: argparse.Namespace) -> int:
    """Stop the gateway and start it again. With --to (the gateway moving itself to another version) the code in that
    folder takes its place; when it does not start, this version runs again and stays the chosen one."""
    root = home()
    port = _running(root, args.port)
    if port:
        time.sleep(0.5)                                       # the answer to the page that asked for this goes out first
        if not _stop(root, port):
            print("The gateway did not stop.")
            return 1
    port = port or args.port or DEFAULT_PORT
    found = _start_background(root, port, src=args.to)
    if not found and args.to:
        print("The gateway in %s did not start; this version runs again." % args.to)
        kept = releases.Releases(root)
        kept.use(releases.version_of(SRC.parent) if kept.dir.resolve() in SRC.parents else None, check=False)
        found = _start_background(root, port)
    print("Gateway started on http://localhost:%d." % found if found else "The gateway did not start. See %s." % (root / "gateway.out"))
    return 0 if found else 1


def cmd_doctor(args: argparse.Namespace) -> int:
    """Looks for Sparks and signs in with the saved key to read facts. It does not read, create or store any API key."""
    root = home()
    gw = Gateway(root, default_secret_store(root))
    nets = netscan.local_networks()
    print("This computer: %s" % (", ".join("%s on %s" % (n["address"], n["iface"]) for n in nets) or "no local network"))
    gw.discover(wait=True)
    sparks = [c for c in gw.candidates() if c["known"]]
    if not sparks:
        print("No known Spark. Open the dashboard to add one.")
        return 1
    worst = 0
    for cand in sparks:
        print("\n%s  (%s, key %s)" % (cand["name"], cand["origin"], cand["fingerprint"]))
        if not cand["found"]:
            print("  not found on this network")
            worst = 1
            continue
        sp = gw.registry.get(cand["id"]) or {}
        print("  found at %s (%s)" % (cand["address"], cand["via"]))
        facts, why = gw._inspect(gw._target(sp, cand["address"]), sp, keys=False)
        if facts is None:
            print("  sign-in with the saved key failed (%s): the dashboard will ask for the Spark's user name and password once" % why)
            worst = 1
            continue
        print("  signed in as %s on %s (%s, %s GiB memory)" % (facts.get("user"), facts.get("hostname"), facts.get("product") or "unknown product", facts.get("memory_gib")))
        if not facts.get("deployment"):
            print("  the Sovereign AI Workforce is NOT installed in %s" % facts.get("dir"))
            worst = 1
            continue
        print("  Sovereign AI Workforce found in %s; API port %s" % (facts.get("dir"), facts.get("api_port")))
        print("  API keys on the Spark: %s" % ("present" if facts.get("keys_present") else "missing (they will be created on first connection)"))
        print("  API: %s" % ("running" if facts.get("api_running") else "not running (the first connection starts it)"))
    return worst


def cmd_forget(args: argparse.Namespace) -> int:
    root = home()
    if _running(root, args.port):
        print("Stop the gateway first (./open-dashboard.command stop), or use Forget in the dashboard.")
        return 1
    gw = Gateway(root, default_secret_store(root))
    match = [sid for sid, sp in gw.registry.sparks().items() if args.spark in (sid, sp.get("name"))]
    if not match:
        print("No Spark with that id or name.")
        return 1
    gw.forget(match[0])
    print("Removed the saved keys of %s from this computer." % args.spark)
    return 0


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m asaw.gateway", description="Local gateway of the Sovereign AI Workforce dashboard.")
    parser.add_argument("--port", type=int, default=None, help="port on 127.0.0.1 (default %d)" % DEFAULT_PORT)
    # the same option after the command name; SUPPRESS keeps a value given before it
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--port", type=int, default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("open", parents=[common], help="start the gateway if needed and open the dashboard, signed in")
    sub.add_parser("url", parents=[common], help="print a one-time sign-in link")
    sub.add_parser("start", parents=[common], help="start the gateway in the background without opening a browser")
    sub.add_parser("serve", parents=[common], help="run in the foreground")
    sub.add_parser("status", parents=[common], help="show what the gateway is connected to")
    sub.add_parser("stop", parents=[common], help="stop the gateway")
    sub.add_parser("doctor", parents=[common], help="check that a first connection will work, without touching any key")
    again = sub.add_parser("restart", parents=[common], help="stop the gateway and start it again")
    again.add_argument("--to", help=argparse.SUPPRESS)
    forget = sub.add_parser("forget", parents=[common], help="remove a Spark's saved keys from this computer")
    forget.add_argument("spark")
    args = parser.parse_args(argv)
    env_port = os.environ.get("ASAW_GATEWAY_PORT")
    if args.port is None and env_port and env_port.isdigit():
        args.port = int(env_port)
    command = args.command or "open"
    if command in ("open", "url", "start", "serve") or (command == "restart" and not args.to):
        _hand_over(home(), list(sys.argv[1:] if argv is None else argv))
    if command in ("open", "url"):
        args.print_only = command == "url"
        return cmd_open(args)
    return {"start": cmd_start, "serve": cmd_serve, "status": cmd_status, "stop": cmd_stop, "restart": cmd_restart, "doctor": cmd_doctor, "forget": cmd_forget}[command](args)


if __name__ == "__main__":
    sys.exit(main())
