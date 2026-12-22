"""Tailscale on the connected Spark: look, join a network with an auth key, leave it.

One fixed script runs on the Spark over the gateway's SSH link. The auth key and the password
travel on its standard input only: never on a command line, in a file the gateway keeps, or in a
log. On the Spark the key goes to `tailscale up` as `--auth-key=file:<path>`, a file in a private
folder that is removed as soon as the command has finished, so it is not in the process list either.

The password is needed only for what the Spark's account cannot do by itself: installing Tailscale,
starting its service, and the first `tailscale up`, which also makes this account Tailscale's
operator. After that, connecting and disconnecting need no password.
"""

import json
import re
import shlex
import subprocess
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from . import sshlink

KEY = re.compile(r"^tskey-[A-Za-z0-9_-]{8,250}$")

# An optional extra: one more SSH public key, for example a team's, that may log in to the Spark's account while the
# Spark is in the network. It exists only where somebody put that key into this file in the gateway's private folder;
# without the file nothing about it is shown or done. It is added only when the person ticks it on Connect, after the
# Spark has joined, and every Disconnect removes it again (first, before anything else).
ACCESS_FILE = "team_ssh_key.pub"
_ACCESS = re.compile(r"^(?:ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(?:256|384|521)) [A-Za-z0-9+/]{40,2000}={0,3} [A-Za-z0-9_.@-]{1,80}$")


def access_key(root: Path) -> str:
    """The extra key of this computer's gateway ("type base64 name", on one line), or "" when there is none."""
    try:
        text = (root / ACCESS_FILE).read_text(encoding="ascii").strip()
    except (OSError, ValueError):
        return ""
    return text if _ACCESS.match(text) else ""


# What the script answers in "state" is Tailscale's own BackendState: Running, Stopped, NeedsLogin, NeedsMachineAuth,
# Starting or NoState.


def clean_key(text: object) -> Optional[str]:
    """An auth key as Tailscale gives it (tskey-auth-..., or tskey-client-... with tags), else None."""
    if not isinstance(text, str):
        return None
    text = text.strip()
    return text if KEY.match(text) else None


SCRIPT = r'''
import json, os, pwd, re, shutil, subprocess, sys, tempfile, time

action = sys.argv[1] if len(sys.argv) > 1 else "look"
options = sys.argv[2:]
user = pwd.getpwuid(os.getuid()).pw_name
password = key = ""
if action != "look":
    password = sys.stdin.readline().rstrip("\n")
    key = sys.stdin.readline().strip()
out = {"done": [], "failed": None, "output": []}


def hide(text):
    for s in (password, key):
        if s:
            text = text.replace(s, "(hidden)")
    return text


def run(cmd, timeout=30, root=False):
    if root:
        cmd = (["sudo", "-S", "-k", "-p", "", "--"] if password else ["sudo", "-n", "--"]) + cmd
    try:
        done = subprocess.run(cmd, input=(password + "\n") if root and password else "", stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, timeout=timeout)
        return done.returncode, hide(done.stdout or "")
    except subprocess.TimeoutExpired:
        return 124, "it took longer than %d seconds" % timeout
    except OSError as exc:
        return 127, str(exc)


def note(text):
    out["output"] += [line[:400] for line in text.splitlines() if line.strip()][-20:]


ACCESS_LINE = "@SSH_ACCESS_KEY@"
ACCESS_BLOB = ACCESS_LINE.split()[1] if ACCESS_LINE else ""
# which keys go again at a disconnect: the Desktop's "Disconnect VPN" reads this, it does not know the key otherwise
ACCESS_NOTE = os.path.join(os.path.expanduser("~"), ".config", "sovereign-ai-workforce", "temporary-ssh-keys")
AUTHORIZED = os.path.join(os.path.expanduser("~"), ".ssh", "authorized_keys")


def access_present():
    if not ACCESS_BLOB:
        return False
    try:
        with open(AUTHORIZED, encoding="utf-8", errors="replace") as handle:
            return any(ACCESS_BLOB in line.split() for line in handle)
    except OSError:
        return False


def access_note():
    os.makedirs(os.path.dirname(ACCESS_NOTE), mode=0o700, exist_ok=True)
    fd = os.open(ACCESS_NOTE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(ACCESS_BLOB + "\n")


def access_add():
    access_note()                                         # first: a key that is there can always be taken away again
    if access_present():
        return
    folder = os.path.dirname(AUTHORIZED)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    os.chmod(folder, 0o700)
    ends_clean = True
    if os.path.exists(AUTHORIZED):
        with open(AUTHORIZED, "rb") as handle:
            data = handle.read()
        ends_clean = not data or data.endswith(b"\n")
    fd = os.open(AUTHORIZED, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as handle:
        handle.write(("" if ends_clean else "\n") + ACCESS_LINE + "\n")
    os.chmod(AUTHORIZED, 0o600)


def access_remove():
    """Take out every line that carries this key, and only those; the rest of the file stays as it was."""
    if not access_present():
        return False
    with open(AUTHORIZED, encoding="utf-8", errors="surrogateescape") as handle:
        lines = handle.readlines()
    keep = [line for line in lines if ACCESS_BLOB not in line.split()]
    mode = os.stat(AUTHORIZED).st_mode & 0o777
    fd, temp = tempfile.mkstemp(prefix=".authorized_keys.", dir=os.path.dirname(AUTHORIZED))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape") as handle:
            handle.writelines(keep)
        os.chmod(temp, mode)
        os.replace(temp, AUTHORIZED)
    except BaseException:
        try:
            os.remove(temp)
        except OSError:
            pass
        raise
    return True


def step(name, cmd, timeout=60, root=False):
    code, text = run(cmd, timeout, root)
    note(text)
    if code != 0:
        out["failed"] = {"step": name, "code": code, "text": "\n".join(text.splitlines()[-6:])[:1200]}
        raise SystemExit
    return text


def os_release():
    facts = {}
    try:
        with open("/etc/os-release", encoding="utf-8") as handle:
            for line in handle:
                name, _, value = line.strip().partition("=")
                facts[name] = value.strip().strip('"')
    except OSError:
        pass
    return facts


def unfinished():
    """Packages a cut-off system update left unpacked but not set up. Ubuntu installs nothing new until
    `dpkg --configure -a` has finished them. Read without root: (how many, some of their names).
    A package left half-installed (H) is not counted: dpkg cannot finish it, but apt does, by installing
    its newer version along with what is asked for."""
    code, text = run(["dpkg-query", "-W", "-f=${db:Status-Abbrev}|${Package}\\n"], 30)
    if code != 0:
        return 0, []
    names = [line.split("|", 1)[1] for line in text.splitlines() if "|" in line and len(line) > 1 and line[1] in "UFWt"]
    return len(names), names


def look():
    f = {"installed": bool(shutil.which("tailscale")), "user": user, "version": None, "service": None, "enabled": None,
         "state": None, "ips": [], "name": None, "dns_name": None, "tailnet": None, "online": None, "operator": None,
         "health": [], "problem": None, "ssh_access": access_present()}
    if shutil.which("systemctl"):
        f["service"] = (run(["systemctl", "is-active", "tailscaled"], 10)[1].strip().splitlines() or [None])[-1]
        f["enabled"] = (run(["systemctl", "is-enabled", "tailscaled"], 10)[1].strip().splitlines() or [None])[-1]
    if not f["installed"]:
        f["needs_password"] = True
        count, names = unfinished()
        if count:
            f["unfinished"] = {"count": count, "some": names[:6],
                               "docker": any(n.startswith(("docker", "containerd")) for n in names),
                               "kernel": any(n.startswith(("linux-image", "linux-modules", "nvidia")) for n in names)}
        return f
    f["version"] = (run(["tailscale", "version"], 10)[1].strip().splitlines() or [None])[0]
    code, text = run(["tailscale", "status", "--json"], 15)
    try:
        st = json.loads(text) if code == 0 else None
    except ValueError:
        st = None
    if isinstance(st, dict):
        me = st.get("Self") or {}
        net = st.get("CurrentTailnet") or {}
        f.update(state=st.get("BackendState"), ips=[str(x) for x in me.get("TailscaleIPs") or []][:4], name=me.get("HostName"),
                 dns_name=(me.get("DNSName") or "").rstrip(".") or None, tailnet=net.get("Name"), online=me.get("Online"),
                 health=[str(x)[:300] for x in st.get("Health") or []][:4])
    else:
        f["problem"] = (text.strip().splitlines() or ["tailscale status did not answer"])[-1][:300]
    code, text = run(["tailscale", "debug", "prefs"], 10)
    try:
        prefs = json.loads(text) if code == 0 else {}
    except ValueError:
        prefs = {}
    f["operator"] = prefs.get("OperatorUser") if isinstance(prefs, dict) else None
    f["needs_password"] = f["service"] != "active" or f["operator"] != user
    return f


def install():
    rel = os_release()
    distro, codename = None, None
    if rel.get("ID") == "ubuntu" or "ubuntu" in rel.get("ID_LIKE", "").split():
        distro, codename = "ubuntu", rel.get("UBUNTU_CODENAME") or rel.get("VERSION_CODENAME")
    elif rel.get("ID") == "debian":
        distro, codename = "debian", rel.get("VERSION_CODENAME")
    if not distro or not re.match(r"^[a-z]{2,20}$", codename or ""):
        out["failed"] = {"step": "install", "code": 1, "text": "This Spark's system (%s) is not one this dashboard installs Tailscale on." % (rel.get("PRETTY_NAME") or "unknown")}
        raise SystemExit
    count, names = unfinished()
    if count and "finish-update" not in options:
        out["failed"] = {"step": "unfinished", "code": 1, "text": "%d packages of an earlier system update are not set up" % count, "unfinished": count}
        raise SystemExit
    if count:                                             # the person chose to finish the cut-off update first
        step("finish", ["env", "DEBIAN_FRONTEND=noninteractive", "dpkg", "--force-confdef", "--force-confold", "--configure", "-a"], 2400, True)
        left, _ = unfinished()
        if left:
            out["failed"] = {"step": "finish", "code": 1, "text": "%d packages are still not set up after dpkg --configure -a" % left}
            raise SystemExit
        out["done"].append("update-finished")
    work = tempfile.mkdtemp(prefix="asaw-tailscale-")
    try:
        keyring = os.path.join(work, "keyring.gpg")
        source = "https://pkgs.tailscale.com/stable/%s/%s.noarmor.gpg" % (distro, codename)
        step("download", ["curl", "-fsSL", "--proto", "=https", "--max-time", "60", "-o", keyring, source], 90)
        size = os.path.getsize(keyring) if os.path.exists(keyring) else 0
        with open(keyring, "rb") as handle:
            first = handle.read(1)
        if not 100 <= size <= 65536 or not first or not (first[0] & 0x80):
            out["failed"] = {"step": "download", "code": 1, "text": "Tailscale's package key from %s does not look like a key." % source}
            raise SystemExit
        listing = os.path.join(work, "tailscale.list")
        with open(listing, "w", encoding="utf-8") as handle:
            handle.write("deb [signed-by=/usr/share/keyrings/tailscale-archive-keyring.gpg] https://pkgs.tailscale.com/stable/%s %s main\n" % (distro, codename))
        os.chmod(work, 0o755)
        for path in (keyring, listing):
            os.chmod(path, 0o644)
        step("install", ["install", "-m", "0644", "-o", "root", "-g", "root", keyring, "/usr/share/keyrings/tailscale-archive-keyring.gpg"], 30, True)
        step("install", ["install", "-m", "0644", "-o", "root", "-g", "root", listing, "/etc/apt/sources.list.d/tailscale.list"], 30, True)
        step("install", ["apt-get", "-q", "-o", "Dir::Etc::sourcelist=sources.list.d/tailscale.list", "-o", "Dir::Etc::sourceparts=-",
                         "-o", "APT::Get::List-Cleanup=0", "update"], 300, True)
        step("install", ["env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "-o", "DPkg::Lock::Timeout=300", "-q", "-y",
                         "install", "tailscale", "tailscale-archive-keyring"], 900, True)
    finally:
        shutil.rmtree(work, True)
    out["done"].append("install")


def service_on():
    step("service", ["systemctl", "enable", "--now", "tailscaled"], 90, True)
    for _ in range(30):                                   # the daemon answers a moment after it starts
        if look().get("state"):
            break
        time.sleep(0.5)
    out["done"].append("service")


def up(facts):
    as_root = facts.get("operator") != user
    if as_root and not password and run(["sudo", "-n", "true"], 10)[0] != 0:
        out["failed"] = {"step": "connect", "code": 1, "text": "needs the password", "needs_password": True}
        raise SystemExit
    args = ["tailscale", "up", "--operator=" + user, "--timeout=90s"]
    private = tempfile.mkdtemp(prefix="asaw-tskey-")
    try:
        if key:
            path = os.path.join(private, "key")
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(key)
            args.insert(2, "--auth-key=file:" + path)
        code, text = run(args, 150, as_root)
        if code != 0 and "non-default" in text:            # settings made earlier by hand: start again from Tailscale's defaults
            code, text = run(args + ["--reset"], 150, as_root)
    finally:
        shutil.rmtree(private, True)
    note(text)
    if code != 0:
        out["failed"] = {"step": "connect", "code": code, "text": "\n".join(text.splitlines()[-6:])[:1200]}
        raise SystemExit
    out["done"].append("connect")


try:
    if action == "look":
        pass
    elif action == "up":
        facts = look()
        if not facts["installed"]:
            install()
        if not shutil.which("systemctl") or facts["service"] != "active" or facts["enabled"] not in ("enabled", "enabled-runtime"):
            service_on()
        facts = look()
        if not key and facts.get("state") not in ("Stopped", "Running"):
            out["failed"] = {"step": "connect", "code": 1, "text": "needs an auth key", "needs_key": True}
            raise SystemExit
        up(facts)
        if "ssh-key" in options:
            try:
                access_add()
            except OSError as exc:
                out["failed"] = {"step": "ssh-key", "code": 1, "text": str(exc)}
                raise SystemExit
            if not access_present():
                out["failed"] = {"step": "ssh-key", "code": 1, "text": "the key is not in ~/.ssh/authorized_keys after adding it"}
                raise SystemExit
            out["done"].append("ssh-key")
    elif action == "down":
        try:                                              # first: whatever happens next, the key's access is gone
            if access_remove():
                out["done"].append("ssh-key-removed")
        except OSError as exc:
            out["failed"] = {"step": "ssh-key", "code": 1, "text": str(exc)}
            raise SystemExit
        if access_present():
            out["failed"] = {"step": "ssh-key", "code": 1, "text": "the key is still in ~/.ssh/authorized_keys"}
            raise SystemExit
        facts = look()
        if facts["installed"] and facts["service"] == "active":
            as_root = facts.get("operator") != user
            if "logout" in options:
                step("logout", ["tailscale", "logout"], 60, as_root)
                out["done"].append("logout")
            else:
                step("disconnect", ["tailscale", "down"], 60, as_root)
                out["done"].append("disconnect")
        if "stop-service" in options and facts["installed"]:
            step("service", ["systemctl", "disable", "--now", "tailscaled"], 90, True)
            out["done"].append("service")
        after = look()                                    # say "disconnected" only when Tailscale itself says so
        if after["installed"] and after["service"] == "active" and after.get("state") == "Running":
            out["failed"] = {"step": "verify", "code": 1, "text": "Tailscale still says Running after the disconnect"}
            raise SystemExit
        if "stop-service" in options and after["installed"] and after["service"] == "active":
            out["failed"] = {"step": "verify", "code": 1, "text": "the Tailscale service is still running"}
            raise SystemExit
except SystemExit:
    pass
password = key = ""
out["facts"] = look()
print(json.dumps(out))
'''


def remote(t: sshlink.Target, action: str, options: Tuple[str, ...] = (), password: str = "", key: str = "",
           timeout: float = 1500, access: str = "") -> Tuple[Optional[Dict[str, Any]], str]:
    """Run SCRIPT on the Spark. `access` is the extra key (access_key), when there is one. Returns (its answer, or None, and the last line ssh said on failure)."""
    cmd = sshlink.base_args(t) + [t.address, "python3 -c " + shlex.quote(SCRIPT.replace("@SSH_ACCESS_KEY@", access)) + "".join(" " + shlex.quote(a) for a in (action,) + options)]
    try:
        done = subprocess.run(cmd, input=("" if action == "look" else (password or "") + "\n" + (key or "") + "\n"),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, "it did not answer in time"
    except OSError as exc:
        return None, str(exc)
    lines = done.stdout.strip().splitlines()
    try:
        answer = json.loads(lines[-1]) if lines else None
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        return None, ((done.stderr or "").strip().splitlines() or ["no answer"])[-1][:200]
    return answer, ""


def public(facts: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """What the page is given about Tailscale on the Spark: plain facts, nothing secret is in them."""
    f = facts or {}
    keep = ("ssh_access", "installed", "user", "version", "service", "enabled", "state", "ips", "name", "dns_name", "tailnet", "online",
            "operator", "health", "problem", "needs_password", "unfinished")
    return {k: f.get(k) for k in keep}
