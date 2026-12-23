#!/usr/bin/env python3
"""The whole way on Windows, with a Linux standing in for a DGX Spark: find it, sign in with a password, set it up,
connect, start again without a question, bring it up to date, forget it; then connect to it as a Spark that has the app
already, and as one that NVIDIA Sync signs in to.

    python packaging/windows/check_spark.py "dist/app/Sovereign AI Workforce"

It is made for GitHub's machines (see .github/workflows/windows-app.yml), where a Linux called Ubuntu-24.04 is there for it
(WSL; the app itself has no use for that). It puts an SSH server with a test account into that Linux. What is installed there is
the small stand-in of the unit tests (tests/unit/test_gateway_update.py); the app, its Python, its ssh and Windows Credential
Manager are the real ones.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[0:0] = [str(HERE), str(HERE.parents[1] / "src"), str(HERE.parents[1])]

from check_app import check, free_port, healthy, of_the_app, wait       # noqa: E402
from asaw.gateway import netscan, windows, winupdate            # noqa: E402
from tests.unit import test_gateway_update as standin           # noqa: E402

LINUX, SPARK, SERVICE = "Ubuntu-24.04", "spark-1a2b", "ai.sovereign.workforce.selftest"
PASSWORD = "Gr\u00fc\u00dfe; $(no) 'quotes' \"more\" & %PATH% " + secrets.token_hex(4)
FOLDER = "/home/tester/adaptive-sovereign-ai-workforce"

PREPARE = r"""
set -eu
read -r password
export DEBIAN_FRONTEND=noninteractive
apt-get update -q >/dev/null && apt-get install -q -y openssh-server tmux sudo >/dev/null
id tester >/dev/null 2>&1 || useradd -m -s /bin/bash -G sudo tester
printf 'tester:%s\n' "$password" | chpasswd
groupadd -f docker
cat > /usr/local/bin/docker <<'DOCKER'
#!/bin/sh
id -nG | grep -qw docker || { echo "permission denied while trying to connect to the docker API at unix:///var/run/docker.sock" >&2; exit 1; }
echo 27.0
DOCKER
chmod 755 /usr/local/bin/docker
printf 'PasswordAuthentication yes\nKbdInteractiveAuthentication no\n' > /etc/ssh/sshd_config.d/10-test.conf
mkdir -p /run/sshd && ssh-keygen -A >/dev/null
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub | cut -d' ' -f2
"""
# The stand-in setup leaves no Python of its own; the stand-in start needs one that finds the app's code.
SHIM = """
printf '#!/bin/sh\\nPYTHONPATH="$(cd "$(dirname "$0")/../.." && pwd)/src" exec python3 "$@"\\n' > .venv/bin/python
chmod +x .venv/bin/python
"""


def linux(script: str, text: str = "", user: str = "root") -> str:
    done = subprocess.run(["wsl", "-d", LINUX, "-u", user, "--exec", "bash", "-c", script], input=text.encode("utf-8"), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if done.returncode != 0:
        raise SystemExit("The stand-in Spark: %s" % done.stderr.decode("utf-8", "replace")[-800:])
    return done.stdout.decode("utf-8", "replace").strip()


def announce(address: str) -> None:
    """What avahi does on a Spark: answer the question who offers SSH."""
    def name(*parts: str) -> bytes:
        return b"".join(bytes([len(part)]) + part.encode() for part in parts) + b"\0"

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("", netscan.MDNS[1]))
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, socket.inet_aton(netscan.MDNS[0]) + socket.inet_aton(address))
    ssh = name("_ssh", "_tcp", "local")
    mine = name(SPARK, "_ssh", "_tcp", "local")
    while True:
        question, who = sock.recvfrom(9000)
        if ssh[:-1] in question and not question[2] & 0x80:
            sock.sendto(question[:2] + struct.pack(">5H", 0x8400, 0, 1, 0, 0) + ssh + struct.pack(">2HIH", 12, 1, 120, len(mine)) + mine, who)


class Page:
    """The dashboard page: it has the cookie the gateway gave it, and nothing else."""

    def __init__(self, port: int) -> None:
        self.base, self.cookie = "http://localhost:%d" % port, ""
        self.open = urllib.request.build_opener(urllib.request.ProxyHandler({})).open

    def call(self, path: str, body=None, timeout: float = 90):
        ask = urllib.request.Request(self.base + path, headers={"X-ASAW-Gateway": "1", "Cookie": self.cookie, "Content-Type": "application/json"},
                                     data=None if body is None else json.dumps(body).encode("utf-8"))
        try:
            with self.open(ask, timeout=timeout) as answer:
                self.cookie = (answer.headers.get("Set-Cookie") or self.cookie).split(";")[0]
                return answer.status, json.loads(answer.read())
        except urllib.error.HTTPError as problem:
            return problem.code, json.loads(problem.read() or b"{}")

    def state(self) -> dict:
        return self.call("/gateway/state")[1]

    def until(self, *states: str, seconds: float = 120) -> dict:
        seen, end = [], time.time() + seconds
        while time.time() < end:
            conn = self.state().get("connection") or {}
            step = "%s %s" % (conn.get("state"), (conn.get("install") or conn.get("update") or {}).get("current") or conn.get("step") or "")
            if step not in seen:
                seen.append(step)
            if conn.get("state") in states:
                conn["seen"] = seen
                return conn
            time.sleep(0.3)
        raise SystemExit("still %s after %d s; seen %s" % (conn, seconds, seen))


def next_to_the_tunnel(page: Page, keys: list) -> None:
    """ssh does not ask Windows to be the only one on its port, so another program can listen there too, and some of the
    connections end in it. It must not be sent a key."""
    said = subprocess.run(["powershell", "-NoProfile", "-Command", "(Get-CimInstance Win32_Process -Filter \"Name='ssh.exe'\").CommandLine"], stdout=subprocess.PIPE, text=True).stdout
    port = int(re.search(r"-L 127\.0\.0\.1:(\d+):", said).group(1))
    came: list = []
    with socket.socket() as sits:
        sits.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sits.bind(("127.0.0.1", port))
            sits.listen()
        except OSError as problem:
            check(True, "no other program can listen on the tunnel's port (%s)" % problem)
            return
        sits.settimeout(0.5)

        def take() -> None:
            while True:
                try:
                    link = sits.accept()[0]
                    link.settimeout(2)
                    came.append(link.recv(65536))
                    link.close()
                except socket.timeout:
                    continue
                except OSError:
                    return

        threading.Thread(target=take, daemon=True).start()
        answers = [page.call("/api/system")[0] for _ in range(12)]
        time.sleep(2.5)
    check(not any(came), "a program that listens on the tunnel's port as well is sent nothing (%d connections ended there; the dashboard got %s)" % (len(came), sorted(set(answers))))
    check(not any(key.encode("utf-8") in data for key in keys for data in came), "and no key")
    check(wait(lambda: page.call("/api/system")[0] == 200, 30), "when it is gone, the dashboard goes on")


def known_to_sync(address: str, page: Page, app: Path) -> None:
    """NVIDIA Sync writes the Sparks it signs in to into the SSH configuration, in a folder of its own with a space in its name."""
    os.environ["PATH"] = str(app / "openssh") + os.pathsep + os.environ["PATH"]      # from here on for this script too: Windows' own ssh-keyscan fails with a current Ubuntu
    main, sync = Path.home() / ".ssh" / "config", Path(os.environ["LOCALAPPDATA"]) / "NVIDIA Corporation" / "Sync" / "config"
    if main.exists() or sync.exists():
        print("      this account has an SSH configuration already: NVIDIA Sync is not tried")
        return
    try:
        sync.mkdir(parents=True)
        main.parent.mkdir(exist_ok=True)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(sync / "nvsync.key")], check=True)
        linux("cat >> /home/tester/.ssh/authorized_keys", (sync / "nvsync.key.pub").read_text())
        (sync / "known_hosts").write_text("".join("%s %s %s\n" % (address, kind, key) for kind, key in netscan.keyscan([address])[address].items()))
        (sync / "ssh_config").write_text('Host my-spark\n  Hostname %s\n  User tester\n  Port 22\n  IdentityFile "%s"\n  UserKnownHostsFile "%s"\n'
                                         % (address, sync / "nvsync.key", sync / "known_hosts"))
        main.write_text('Include "%s"\n' % (sync / "ssh_config"))
        page.call("/gateway/discover", {})
        found = wait(lambda: [s for s in page.state().get("sparks") or [] if s["name"] == "my-spark" and s["found"]], 40)
        check(found and found[0]["origin"] == "NVIDIA Sync", "a Spark of NVIDIA Sync is found")
        page.call("/gateway/connect", {"id": found[0]["id"]})
        check(page.until("connected", "error", "needs_login")["state"] == "connected", "and connected to with the key of NVIDIA Sync, without a question")
        page.call("/gateway/sparks/forget", {"id": found[0]["id"]})
        check((sync / "nvsync.key").is_file(), "forgotten here, it stays in NVIDIA Sync")
    finally:
        main.unlink(missing_ok=True)
        shutil.rmtree(str(sync.parent.parent), ignore_errors=True)


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")                    # type: ignore[attr-defined]
    app = Path(sys.argv[1]).resolve()
    program = app / winupdate.PROGRAM
    version = json.loads((app / winupdate.ABOUT).read_text(encoding="utf-8"))["version"]
    nets = windows.networks()
    print("      this computer is on %s" % ", ".join("%s (%s)" % (net["address"], net["iface"]) for net in nets))
    address = nets[0]["address"]
    host_key = linux(PREPARE, PASSWORD + "\n").splitlines()[-1]
    server = subprocess.Popen(["wsl", "-d", LINUX, "-u", "root", "--exec", "/usr/sbin/sshd", "-D", "-e"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    check(wait(lambda: "Ubuntu" in netscan.ssh_banner(address), 30), "the stand-in Spark answers SSH (%s)" % netscan.ssh_banner(address))
    threading.Thread(target=announce, args=(address,), daemon=True).start()

    with tempfile.TemporaryDirectory(prefix="asaw J\u00f6rg ", ignore_cleanup_errors=True) as folder:
        root, port = Path(folder).resolve(), free_port()
        home, opened, browser, source = root / "home", root / "opened", root / "browser.cmd", root / "source"
        standin.make_updatable_app(source, 8700)
        (source / "src/asaw/version.py").write_text('VERSION = "%s"\n' % version, newline="\n")
        for path in source.rglob("*"):                          # as in the app's folder: the line ends the Spark needs
            if path.is_file():
                path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n"))
        setup = source / "scripts" / "bootstrap.sh"
        setup.write_bytes(setup.read_bytes().replace(b"chmod +x .venv/bin/ai-workforce\n", b"chmod +x .venv/bin/ai-workforce\n" + SHIM.encode()))
        api = source / "src/asaw/standin_api.py"                 # the gateway asks for this to see whether its key is taken
        api.write_text(api.read_text().replace('self.path == "/api/evaluations"', 'self.path.split("?")[0] in ("/api/evaluations", "/api/approvals")'), newline="\n")
        browser.write_text('@echo %*>>"%ASAW_TEST_OPENED%"\n')
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("PYTHON", "ASAW_"))}
        env.update(ASAW_GATEWAY_HOME=str(home), ASAW_GATEWAY_KEYCHAIN_SERVICE=SERVICE, ASAW_GATEWAY_PORT=str(port), ASAW_GATEWAY_SOURCE=str(source),
                   ASAW_TEST_OPENED=str(opened), BROWSER=str(browser))

        def link(number: int) -> str:
            check(wait(lambda: opened.exists() and len(opened.read_text().splitlines()) >= number), "the dashboard opens")
            return opened.read_text().splitlines()[number - 1].strip()

        page = Page(port)
        subprocess.Popen([str(program)], env=env, cwd=str(root))
        try:
            code = link(1).split("#launch=")[1]
            check(page.call("/gateway/session/launch", {"code": code})[0] == 200 and page.state()["session"], "the browser is signed in with the link")
            check(page.call("/gateway/session/launch", {"code": code})[0] == 403, "once")
            said = page.state()["gateway"]
            check((said["system"], said["keys_kept_in"], said["opened_by"]) == ("windows", "credential_manager", "app"), "keys are kept in Windows Credential Manager")

            found = wait(lambda: [s for s in page.state().get("sparks") or [] if s["name"] == SPARK], 40)
            check(found, "a Spark that announces itself is found by its name")
            check((found[0]["address"], found[0]["known"], found[0]["fingerprint"]) == (address, False, host_key), "at its address, with its own host key")
            page.call("/gateway/discover", {"sweep": True})
            check(wait(lambda: not page.state()["scan"]["running"], 60), "a search of the whole network ends")
            spark = found[0]["id"]

            page.call("/gateway/connect", {"id": spark})
            check(page.until("needs_login")["needs_login"]["fingerprint"] == host_key, "a new Spark asks for a user name and a password")
            page.call("/gateway/login", {"id": spark, "username": "tester", "password": "wrong", "setup": True})
            check("did not accept" in page.until("needs_login")["needs_login"]["error"], "a wrong password is told")
            page.call("/gateway/login", {"id": spark, "username": "tester", "password": PASSWORD, "setup": True})
            conn = page.until("connected", "error", "needs_login", seconds=180)
            check(conn["state"] == "connected", "the right one sets the Spark up and connects" + ("" if conn["state"] == "connected" else ": %s" % json.dumps(conn)[:1500]))
            check([s for s in conn["seen"] if "admin" in s], "with the administrator step (%s)" % ", ".join(conn["seen"]))
            spark = conn["spark"]["id"]

            check(linux("stat -c %%a %s/scripts/start.sh %s/README.md" % (FOLDER, FOLDER)).split() == ["755", "644"], "the programs arrive as programs")
            check(linux("grep -rlI $'\\r' %s/scripts %s/src %s/config | wc -l" % (FOLDER, FOLDER, FOLDER)) == "0", "with the line ends the Spark needs")
            check(linux("grep -c sovereign-ai-gateway@ /home/tester/.ssh/authorized_keys") == "1", "its access key is on the Spark")
            check(page.call("/api/system")[1].get("features") == {"version_one": True}, "the dashboard reaches the app on it")
            check(page.call("/gateway/tailscale/status", {})[1].get("installed") is False, "a long script reaches it whole (Tailscale)")
            kept = [windows.credential_get("%s/%s/%s" % (SERVICE, spark, part)) for part in ("api", "approver")]
            check(kept == [standin.STUB_API_KEY, standin.base.STUB_APPROVER_KEY], "its keys are in Credential Manager")
            for path in [p for p in home.rglob("*") if p.is_file()]:
                data = path.read_bytes()
                check(not any(word.encode("utf-8") in data for word in [PASSWORD] + kept), "neither they nor the password are in %s" % path.name)

            check("ssh.exe" in of_the_app(app), "the connection is the app's own ssh (%s)" % ", ".join(of_the_app(app)))
            next_to_the_tunnel(page, kept)
            subprocess.run(["taskkill", "/F", "/PID", str(json.loads((home / "gateway.json").read_text())["pid"])], stdout=subprocess.DEVNULL, check=True)
            check(wait(lambda: of_the_app(app) == [program.name], 20), "when the gateway is ended by force, nothing of it stays behind")
            subprocess.run([str(program)], env=env, timeout=30)
            link(2)
            check(page.until("connected", "error", "needs_login")["state"] == "connected", "opened again, it connects by itself, without a question")

            (source / "src/asaw/api/app.py").write_text('VERSION = "two"\n', newline="\n")
            plan = page.call("/gateway/update/check", {})[1]
            check((plan.get("put_count"), plan.get("remove_count"), plan.get("blockers")) == (1, 0, []), "a changed file is seen, and only that one")
            check(page.call("/gateway/update/start", {"plan": plan["plan"]})[0] == 200, "the Spark is brought up to date")
            page.until("updating", "connecting", "connected", seconds=20)
            done = wait(lambda: page.state().get("last_update"), 120) or {}
            check(done.get("ok"), "the update went well" + ("" if done.get("ok") else ": %s" % json.dumps(done)[:1500]))
            page.until("connected")
            check(page.call("/api/system")[1].get("features") == {"version_two": True}, "the new version runs there")

            check(subprocess.run([str(program), "--quit"], env=env, timeout=90).returncode == 0 and wait(lambda: not of_the_app(app), 20), "the app quits, with everything it started")
            subprocess.Popen([str(program)], env=env, cwd=str(root))
            link(3)
            check(page.until("connected", "error", "needs_login")["state"] == "connected", "started another day, it connects by itself")
            check(page.call("/gateway/sparks/forget", {"id": spark})[0] == 200, "the Spark is forgotten")
            check(windows.credential_get("%s/%s/api" % (SERVICE, spark)) is None and not list((home / "keys").iterdir()), "and its keys are gone from this computer")

            linux("echo kept > %s/var/of-this-spark" % FOLDER, user="tester")
            page.call("/gateway/discover", {})
            found = wait(lambda: [s for s in page.state().get("sparks") or [] if s["name"] == SPARK and s["found"]], 40)
            page.call("/gateway/connect", {"id": found[0]["id"]})
            page.until("needs_login")
            page.call("/gateway/login", {"id": found[0]["id"], "username": "tester", "password": PASSWORD, "setup": True})
            conn = page.until("connected", "error", "needs_login")
            check(conn["state"] == "connected" and not [s for s in conn["seen"] if s.startswith("installing")], "a Spark that has the app is only connected to (%s)" % ", ".join(conn["seen"]))
            check(linux("cat %s/var/of-this-spark" % FOLDER) == "kept" and page.call("/api/system")[1].get("features") == {"version_two": True}, "nothing on it was installed again")
            page.call("/gateway/sparks/forget", {"id": conn["spark"]["id"]})
            known_to_sync(address, page, app)
        except BaseException:
            log = home / "gateway.log"
            print(log.read_text(encoding="utf-8")[-3000:] if log.exists() else "no gateway.log")
            raise
        finally:
            subprocess.run([str(program), "--quit"], env=env, timeout=90)
            check(healthy(port) is None, "nothing listens any more")
    server.terminate()
    print("All checks passed.")


if __name__ == "__main__":
    main()
