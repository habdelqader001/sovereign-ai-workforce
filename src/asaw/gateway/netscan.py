"""Finding DGX Sparks: what this computer can learn about the local network without signing in.

A Spark is recognised by its SSH host key, never by its name or address: names are not always
announced and addresses change from one network to the next. So every lookup here ends in a
host-key scan, and only a key that is already pinned identifies a known Spark.

The parsers are separate functions so that they can be tested with recorded command output.
"""
from __future__ import annotations

import base64
import glob
import hashlib
import ipaddress
import os
import re
import secrets
import selectors
import shlex
import shutil
import socket
import struct
import subprocess
import threading
import time
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from . import proc, windows

HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,251}[A-Za-z0-9])?$")
USER_RE = re.compile(r"^[a-z_][a-z0-9_.-]{0,31}$")
SPARK_NAME_RE = re.compile(r"(?:^|[-_.])spark(?:$|[-_.]|\d)", re.I)      # "spark" as a word of the name: spark-1a2b, dgx-spark-2
KEY_TYPES = ("ssh-ed25519", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521", "ssh-rsa")


def run(cmd: List[str], timeout: float = 10, stdin: Optional[str] = None) -> Tuple[int, str, str]:
    """Run a local command and return (exit code, stdout, stderr). Never raises."""
    try:
        return proc.run(cmd, stdin, timeout)
    except subprocess.TimeoutExpired as exc:
        return 124, proc.readable(exc.stdout), "timed out"
    except OSError as exc:
        return 127, "", str(exc)


def valid_host(text: str) -> bool:
    """A host name or an IPv4 address. Nothing that could be read as a command-line option."""
    if not isinstance(text, str) or not HOST_RE.match(text):
        return False
    return ".." not in text


def valid_user(text: str) -> bool:
    return isinstance(text, str) and bool(USER_RE.match(text))


def looks_like_spark(*names: str) -> bool:
    """DGX Sparks ship with host names like spark-1a2b."""
    return any(bool(n) and bool(SPARK_NAME_RE.search(n)) for n in names)


# ---------------------------------------------------------------------------- this computer's networks
def parse_ifconfig(text: str) -> List[dict]:
    """IPv4 addresses of broadcast interfaces from `ifconfig` output (macOS, BSD, Linux)."""
    found, iface = [], None
    for line in text.splitlines():
        head = re.match(r"^([A-Za-z0-9_.:-]+?):? flags=", line) or re.match(r"^([A-Za-z0-9_.-]+)\s+Link ", line)
        if head:
            iface = head.group(1)
            continue
        m = re.match(r"^\s+inet (?:addr:)?(\d+\.\d+\.\d+\.\d+)\s+.*?(?:netmask|Mask:)\s*(0x[0-9a-fA-F]{8}|\d+\.\d+\.\d+\.\d+)", line)
        if not m or not iface or "broadcast" not in line.lower() and "bcast" not in line.lower():
            continue
        mask = m.group(2)
        bits = int(mask, 16) if mask.startswith("0x") else int(ipaddress.ip_address(mask))
        found.append({"iface": iface, "address": m.group(1), "prefix": bin(bits).count("1")})
    return found


def parse_ip_addr(text: str) -> List[dict]:
    """The same from `ip -o -4 addr show` (Linux)."""
    found = []
    for line in text.splitlines():
        m = re.match(r"^\d+:\s+(\S+)\s+inet (\d+\.\d+\.\d+\.\d+)/(\d+)\s.*\bbrd\b", line)
        if m:
            found.append({"iface": m.group(1), "address": m.group(2), "prefix": int(m.group(3))})
    return found


def local_networks() -> List[dict]:
    """Private IPv4 networks this computer is attached to, most likely the Wi-Fi first."""
    nets: List[dict] = []
    if windows.NT:
        nets = windows.networks()
    elif shutil.which("ifconfig"):
        nets = parse_ifconfig(run(["ifconfig"], 5)[1])
    if not nets and not windows.NT and shutil.which("ip"):
        nets = parse_ip_addr(run(["ip", "-o", "-4", "addr", "show"], 5)[1])
    keep = []
    for net in nets:
        try:
            addr = ipaddress.ip_address(net["address"])
        except ValueError:
            continue
        if not addr.is_private or addr.is_loopback or addr.is_link_local:
            continue
        if re.match(r"^(bridge|vmnet|docker|veth|utun|awdl|llw|virbr)", net["iface"]):
            continue                                              # virtual switches and tunnels, not a LAN
        keep.append(net)
    return keep


def net_key(address: str) -> str:
    """The first three octets: the name under which an address is remembered per network."""
    return ".".join(address.split(".")[:3])


def scan_range(net: dict) -> List[str]:
    """Every other address in this network, limited to the /24 around this computer's own address."""
    prefix = max(int(net["prefix"]), 24)
    network = ipaddress.ip_network("%s/%d" % (net["address"], prefix), strict=False)
    return [str(host) for host in network.hosts() if str(host) != net["address"]]


def describe_network(net: dict) -> str:
    return str(ipaddress.ip_network("%s/%d" % (net["address"], max(int(net["prefix"]), 24)), strict=False))


# ---------------------------------------------------------------------------- neighbours
def normalize_mac(mac: str) -> str:
    """macOS prints f0:8:e3 for f0:08:e3."""
    parts = mac.strip().lower().replace("-", ":").split(":")
    if len(parts) != 6:
        return ""
    try:
        return ":".join("%02x" % int(p, 16) for p in parts)
    except ValueError:
        return ""


def parse_arp(text: str) -> Dict[str, str]:
    """address -> MAC from `arp -an` (macOS and Linux) or `arp -a` (Windows, whose words depend on its language: only numbers are read)."""
    table: Dict[str, str] = {}
    for line in text.splitlines():
        m = (re.match(r"^\S+ \((\d+\.\d+\.\d+\.\d+)\) at ([0-9A-Fa-f:]{11,17})\b", line)
             or re.match(r"^\s+(\d+\.\d+\.\d+\.\d+)\s+((?:[0-9A-Fa-f]{2}-){5}[0-9A-Fa-f]{2})\s", line + " "))
        if m:
            mac = normalize_mac(m.group(2))
            if mac and mac != "ff:ff:ff:ff:ff:ff":
                table[m.group(1)] = mac
    return table


def arp_table() -> Dict[str, str]:
    if not shutil.which("arp"):
        return {}
    return parse_arp(run(["arp", "-a" if windows.NT else "-an"], 5)[1])


# ---------------------------------------------------------------------------- announced names (mDNS)
def parse_dns_sd_browse(text: str) -> List[Tuple[str, str]]:
    """(service type, instance name) pairs from `dns-sd -B`."""
    found = []
    for line in text.splitlines():
        m = re.match(r"^\s*\d+:\d+:\d+\.\d+\s+Add\s+\d+\s+\d+\s+\S+\s+(_[A-Za-z0-9-]+\._tcp)\.\s+(.+?)\s*$", line)
        if m and (m.group(1), m.group(2)) not in found:
            found.append((m.group(1), m.group(2)))
    return found


def mdns_names(seconds: float = 1.6) -> List[dict]:
    """Hosts that announce SSH or a workstation record: [{"name", "host", "mac"}]. Empty when nothing answers.
    On Windows the gateway asks the network itself and learns the address with it ("address")."""
    if windows.NT:
        return announced_hosts(mdns_ask([net["address"] for net in local_networks()], seconds))
    if not shutil.which("dns-sd"):
        return []
    procs = []
    for kind in ("_ssh._tcp", "_workstation._tcp"):
        try:
            procs.append(subprocess.Popen(["dns-sd", "-B", kind, "local."], stdin=subprocess.DEVNULL,
                                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True))
        except OSError:
            pass
    time.sleep(seconds)
    found: List[Tuple[str, str]] = []
    for browser in procs:
        browser.terminate()
        try:
            out = browser.communicate(timeout=2)[0]
        except subprocess.TimeoutExpired:
            browser.kill()
            out = ""
        found += [(instance, "") for _kind, instance in parse_dns_sd_browse(out or "")]
    return announced_hosts(found)


def announced_hosts(found: Iterable[Tuple[str, str]]) -> List[dict]:
    """The hosts behind announced (instance name, address or "") pairs, each once."""
    names: Dict[str, dict] = {}
    for instance, address in found:
        mac = ""
        label = instance
        m = re.match(r"^(.*?)\s*\[([0-9a-fA-F:]{11,17})\]$", instance)      # workstation records carry "name [mac]"
        if m:
            label, mac = m.group(1), normalize_mac(m.group(2))
        label = label.strip()
        if not valid_host(label):
            continue
        entry = names.setdefault(label.lower(), {"name": label, "host": label + ".local", "mac": ""})
        entry["mac"] = entry["mac"] or mac
        if address:
            entry.setdefault("address", address)
    return list(names.values())


# ---- asking the network itself, where the system has no program for it (RFC 6762: one question, answered to whoever asked)
MDNS = ("224.0.0.251", 5353)
_PTR = 12


def _dns_name(name: str) -> bytes:
    return b"".join(bytes([len(part)]) + part.encode("ascii") for part in name.split(".")) + b"\0"


def mdns_question(kinds: Sequence[str], number: int) -> bytes:
    """One packet that asks who offers these services on the local network."""
    return struct.pack(">6H", number, 0, len(kinds), 0, 0, 0) + b"".join(_dns_name(kind + ".local") + struct.pack(">2H", _PTR, 1) for kind in kinds)


def _read_name(data: bytes, at: int) -> Tuple[List[str], int]:
    """A name in a DNS packet as its parts, and where the next field starts. Names may point back to earlier ones."""
    parts: List[str] = []
    end = -1
    for _ in range(64):                                          # a packet that points in circles ends here
        size = data[at]
        if size == 0:
            return parts, at + 1 if end < 0 else end
        if size & 0xC0 == 0xC0:
            end = at + 2 if end < 0 else end
            at = struct.unpack(">H", data[at:at + 2])[0] & 0x3FFF
            continue
        if size & 0xC0 or at + 1 + size > len(data):
            break
        parts.append(data[at + 1:at + 1 + size].decode("utf-8", "replace"))
        at += 1 + size
    raise ValueError("a name that cannot be read")


def mdns_instances(data: bytes, number: int, kinds: Sequence[str]) -> List[str]:
    """The names of what offers one of these services, from an answer. Anything odd is no answer."""
    found: List[str] = []
    try:
        ident, flags, questions, answers, authority, extra = struct.unpack(">6H", data[:12])
        if not flags & 0x8000 or ident not in (0, number):
            return []
        at = 12
        for _ in range(min(questions, 16)):
            at = _read_name(data, at)[1] + 4
        for _ in range(min(answers + authority + extra, 64)):
            owner, at = _read_name(data, at)
            kind, _class, _ttl, size = struct.unpack(">2HIH", data[at:at + 10])
            at += 10
            if kind == _PTR and ".".join(owner).lower() in {k.lower() + ".local" for k in kinds}:
                name = _read_name(data, at)[0]
                if len(name) == 4 and name[0] not in found:      # <instance>._ssh._tcp.local
                    found.append(name[0])
            at += size
    except (ValueError, IndexError, struct.error):
        pass
    return found


def mdns_ask(addresses: Sequence[str], seconds: float = 1.6, kinds: Sequence[str] = ("_ssh._tcp", "_workstation._tcp"),
             where: Tuple[str, int] = MDNS) -> List[Tuple[str, str]]:
    """Ask on each of this computer's networks who offers SSH: (instance name, the address that answered). The question goes
    to the local network only (it is never passed on by a router) and is sent twice, since nobody confirms it."""
    number = secrets.randbelow(65535) + 1
    socks, found = [], []
    sel = selectors.DefaultSelector()
    try:
        for address in addresses:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            socks.append(sock)
            try:
                sock.setblocking(False)
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(address))
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
                sock.bind((address, 0))
                sel.register(sock, selectors.EVENT_READ)
            except OSError:
                continue
        start = time.monotonic()
        send_at = [start, start + 0.35]
        while sel.get_map() and time.monotonic() < start + seconds:
            if send_at and time.monotonic() >= send_at[0]:
                send_at.pop(0)
                for key in list(sel.get_map().values()):
                    try:
                        key.fileobj.sendto(mdns_question(kinds, number), where)       # type: ignore[union-attr]
                    except OSError:
                        pass
            for key, _ in sel.select(min(0.1, max(0.0, start + seconds - time.monotonic()))):
                try:
                    data, sender = key.fileobj.recvfrom(9000)                      # type: ignore[union-attr]
                except OSError:                                  # Windows reports an answer of "nobody there" to an earlier question this way
                    continue
                found += [(name, sender[0]) for name in mdns_instances(data, number, kinds) if (name, sender[0]) not in found]
    finally:
        sel.close()
        for sock in socks:
            sock.close()
    return found


def resolve(host: str, timeout: float = 1.5) -> Optional[str]:
    """An IPv4 address for a name, or None. The system resolver also answers .local names."""
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    box: List[str] = []

    def work() -> None:
        try:
            for info in socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM):
                box.append(info[4][0])
                return
        except (OSError, UnicodeError):
            pass

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(timeout)
    return box[0] if box else None


# ---------------------------------------------------------------------------- who answers on the SSH port
def open_ssh_hosts(hosts: Iterable[str], port: int = 22, timeout: float = 1.0) -> List[str]:
    """Which of these addresses accept a connection on the SSH port. All are tried at once."""
    pending = list(hosts)
    answered: List[str] = []
    while pending:
        batch, pending = pending[:96], pending[96:]              # stay well below the open-file limit
        sel = selectors.DefaultSelector()
        socks = []
        for host in batch:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setblocking(False)
            try:
                sock.connect_ex((host, port))
                sel.register(sock, selectors.EVENT_WRITE, host)
                socks.append(sock)
            except OSError:
                sock.close()
        deadline = time.monotonic() + timeout
        waiting = len(socks)
        while waiting and time.monotonic() < deadline:
            for key, _ in sel.select(max(0.0, deadline - time.monotonic())):
                sock = key.fileobj
                if sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) == 0:       # type: ignore[union-attr]
                    answered.append(key.data)
                sel.unregister(sock)
                waiting -= 1
        for sock in socks:
            sock.close()
        sel.close()
    return answered


def ssh_banner(host: str, port: int = 22, timeout: float = 1.5) -> str:
    try:
        with socket.create_connection((host, port), timeout) as sock:
            sock.settimeout(timeout)
            line = sock.recv(120).decode("ascii", "replace").splitlines()
            return line[0].strip() if line else ""
    except OSError:
        return ""


def parse_keyscan(text: str) -> Dict[str, Dict[str, str]]:
    """address -> {key type -> base64 key} from `ssh-keyscan` output."""
    keys: Dict[str, Dict[str, str]] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 3 or parts[0].startswith("#") or parts[1] not in KEY_TYPES:
            continue
        host = parts[0]
        m = re.match(r"^\[(.+)\]:\d+$", host)
        if m:
            host = m.group(1)
        keys.setdefault(host, {})[parts[1]] = parts[2]
    return keys


def keyscan(hosts: Iterable[str], port: int = 22, timeout: int = 3) -> Dict[str, Dict[str, str]]:
    """The SSH host keys the given addresses present. Needs no sign-in."""
    targets = [h for h in hosts if valid_host(h)]
    if not targets or not shutil.which("ssh-keyscan"):
        return {}
    out = run(["ssh-keyscan", "-T", str(timeout), "-p", str(port), "-t", "ed25519,ecdsa,rsa"] + targets,
              timeout=timeout + 6 + len(targets) // 10)[1]
    return parse_keyscan(out)


def fingerprint(key_b64: str) -> str:
    """The SHA256 fingerprint OpenSSH prints for a public key."""
    try:
        raw = base64.b64decode(key_b64.encode("ascii"), validate=True)
    except (ValueError, UnicodeEncodeError):
        return ""
    return "SHA256:" + base64.b64encode(hashlib.sha256(raw).digest()).decode("ascii").rstrip("=")


def spark_id(keys: Dict[str, str]) -> str:
    """A stable id for a Spark, from the first host key it has in a fixed order of key types."""
    for kind in KEY_TYPES:
        if keys.get(kind):
            try:
                raw = base64.b64decode(keys[kind].encode("ascii"), validate=True)
            except (ValueError, UnicodeEncodeError):
                continue
            return "sp-" + hashlib.sha256(raw).hexdigest()[:12]
    return ""


def best_fingerprint(keys: Dict[str, str]) -> Tuple[str, str]:
    for kind in KEY_TYPES:
        if keys.get(kind):
            return kind, fingerprint(keys[kind])
    return "", ""


def same_host(pinned: Dict[str, str], seen: Dict[str, str]) -> bool:
    """True when a scanned host presents a key that is pinned, and none that contradicts a pinned one."""
    common = [kind for kind in pinned if kind in seen]
    return bool(common) and all(pinned[kind] == seen[kind] for kind in common)


# ---------------------------------------------------------------------------- the user's own SSH setup
def _words(line: str) -> List[str]:
    """A line of an SSH configuration as words. On Windows a backslash is part of a path there, not a sign for the next character."""
    if not windows.NT:
        return shlex.split(line)
    lexer = shlex.shlex(line, posix=True, punctuation_chars=False)
    lexer.whitespace_split, lexer.escape, lexer.commenters = True, "", ""
    return list(lexer)


def _file_list(value: str) -> List[str]:
    """File names as `ssh -G` prints them: side by side, and without quotes also where a name holds a space
    ("C:\\Users\\Jane Doe/.ssh/known_hosts"). Pieces that make up a file that exists are put together again."""
    pieces, out = _words(value), []
    while pieces:
        size = next((n for n in range(len(pieces), 1, -1) if os.path.isfile(os.path.expanduser(" ".join(pieces[:n])))), 1)
        out.append(os.path.expanduser(" ".join(pieces[:size])))
        pieces = pieces[size:]
    return out


def ssh_config_hosts(path: Optional[str] = None, _depth: int = 0) -> List[dict]:
    """Host aliases in the user's SSH configuration (following Include), as [{"alias", "file"}]."""
    path = path or os.path.expanduser("~/.ssh/config")
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return []
    found: List[dict] = []
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            words = _words(line.replace("=", " ", 1) if re.match(r"^\w+\s*=", line) else line)
        except ValueError:
            continue
        if not words:
            continue
        keyword = words[0].lower()
        if keyword == "include" and _depth < 4:
            for pattern in words[1:]:
                pattern = os.path.expanduser(pattern)
                if not os.path.isabs(pattern):
                    pattern = os.path.join(os.path.expanduser("~/.ssh"), pattern)
                for match in sorted(glob.glob(pattern)):
                    found.extend(ssh_config_hosts(match, _depth + 1))
        elif keyword == "host":
            for alias in words[1:]:
                if not re.search(r"[*?!]", alias) and valid_host(alias):
                    found.append({"alias": alias, "file": path})
    return found


def parse_ssh_g(text: str) -> dict:
    """The settings `ssh -G <alias>` prints that matter here."""
    out: dict = {"identityfile": [], "userknownhostsfile": []}
    for line in text.splitlines():
        key, _, value = line.partition(" ")
        key, value = key.lower(), value.strip()
        if key == "identityfile":
            out["identityfile"].append(os.path.expanduser(value))
        elif key == "userknownhostsfile":
            try:
                out["userknownhostsfile"] = _file_list(value) if windows.NT else [os.path.expanduser(p) for p in shlex.split(value)]
            except ValueError:
                out["userknownhostsfile"] = [os.path.expanduser(value)]
        elif key in ("hostname", "user", "port", "hostkeyalias"):
            out[key] = value
    return out


def ssh_effective(alias: str) -> dict:
    if not valid_host(alias) or not shutil.which("ssh"):
        return {}
    code, out, _ = run(["ssh", "-G", alias], 8)
    return parse_ssh_g(out) if code == 0 else {}


def parse_known_hosts_lookup(text: str) -> Dict[str, str]:
    """{key type -> key} from `ssh-keygen -F <name>` output."""
    keys: Dict[str, str] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 3 and not parts[0].startswith("#") and parts[1] in KEY_TYPES:
            keys.setdefault(parts[1], parts[2])
    return keys


def pinned_keys(names: Iterable[str], files: Iterable[str]) -> Dict[str, str]:
    """Host keys already stored for any of these names in the given known_hosts files."""
    keys: Dict[str, str] = {}
    if not shutil.which("ssh-keygen"):
        return keys
    for path in files:
        if not os.path.isfile(path):
            continue
        for name in names:
            if not name or not valid_host(name):
                continue
            code, out, _ = run(["ssh-keygen", "-F", name, "-f", path], 8)
            if code == 0:
                for kind, key in parse_known_hosts_lookup(out).items():
                    keys.setdefault(kind, key)
    return keys
