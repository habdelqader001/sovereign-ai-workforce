"""The gateway on Windows. The first part runs everywhere: what is read from Windows' programs, how lines and paths are
written for ssh, and how the Windows app updates itself. The second part needs Windows itself.

    PYTHONPATH=src python3 -m unittest tests.unit.test_gateway_windows
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for folder in (ROOT / "src", ROOT / "scripts"):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

import make_release                                                        # noqa: E402
from asaw.gateway import appupdate, install, netscan, proc, releases, server, sshlink, store, tailnet, update, windows, winupdate      # noqa: E402
from asaw.gateway import __main__ as command                                # noqa: E402


def as_windows(case: unittest.TestCase) -> None:
    """The rest of this test goes the way it goes on Windows, as far as that is a question of text."""
    patch = mock.patch.object(windows, "NT", True)
    patch.start()
    case.addCleanup(patch.stop)


def name(*parts: bytes) -> bytes:
    return b"".join(bytes([len(part)]) + part for part in parts) + b"\0"


def answer(number: int, records, flags: int = 0x8400) -> bytes:
    body = b"".join(owner + struct.pack(">2HIH", kind, 1, 120, len(data)) + data for owner, kind, data in records)
    return struct.pack(">6H", number, flags, 0, len(records), 0, 0) + body


class ReadingWindowsTests(unittest.TestCase):
    def test_neighbours_are_read_in_any_language(self):
        german = ("\nSchnittstelle: 10.20.30.5 --- 0x5\n  Internetadresse       Physische Adresse     Typ\n"
                  "  10.20.30.178          02-1a-2b-3c-4d-5e     dynamisch \n  10.20.30.255          ff-ff-ff-ff-ff-ff     statisch  \n  224.0.0.22            01-00-5e-00-00-16     statisch  \n")
        table = netscan.parse_arp(german)
        self.assertEqual(table["10.20.30.178"], "02:1a:2b:3c:4d:5e")
        self.assertNotIn("10.20.30.255", table)
        self.assertNotIn("10.20.30.5", table)

    def test_only_adapters_that_lead_to_a_local_network_count(self):
        def card(name, about, kind=windows.ETHERNET, hardware=True, router=True, address="10.20.30.5"):
            return {"name": name, "about": about, "type": kind, "hardware": hardware, "router": router, "address": address, "prefix": 24}

        found = [card("vEthernet (WSL)", "Hyper-V Virtual Ethernet Adapter", hardware=False, router=False), card("Ethernet 2", "Realtek PCIe GbE", router=False),
                 card("Wi-Fi", "Intel(R) Wi-Fi 7 BE200", kind=windows.WIFI, address="10.20.30.6"), card("Ethernet 5", "PANGP Virtual Ethernet Adapter Secure"),
                 card("Tailscale", "Tailscale Tunnel", kind=53), card("Ethernet 6", "TAP-Windows Adapter V9"), card("VirtualBox", "VirtualBox Host-Only Ethernet Adapter", router=False),
                 card("Loopback Pseudo-Interface 1", "Software Loopback Interface 1", kind=24), card("Work VPN", "WAN Miniport (IKEv2)", kind=23)]
        self.assertEqual([net["iface"] for net in windows.keep_adapters(found)], ["Wi-Fi", "Ethernet 2"], "the one with a router first")
        bridged = [card("vEthernet (External)", "Hyper-V Virtual Ethernet Adapter", hardware=False, router=True)]
        self.assertEqual(len(windows.keep_adapters(bridged)), 1, "a virtual switch that is the way to the real network")

    def test_the_ssh_configuration_may_hold_windows_paths(self):
        as_windows(self)
        folder = Path(tempfile.mkdtemp(prefix="gw conf "))
        self.addCleanup(shutil.rmtree, str(folder), True)
        (folder / "sync").write_text("Host spark-1a2b.local\n  User me\n")
        (folder / "config").write_text('Include "%s"\n# Host not-this-one\nHost other *.example.com\n' % (folder / "sync"))
        self.assertEqual([entry["alias"] for entry in netscan.ssh_config_hosts(str(folder / "config"))], ["spark-1a2b.local", "other"])
        self.assertEqual(netscan._words('Include "C:\\Users\\Jane Doe\\AppData\\Local\\NVIDIA Corporation\\Sync\\config\\ssh_config"')[1],
                         "C:\\Users\\Jane Doe\\AppData\\Local\\NVIDIA Corporation\\Sync\\config\\ssh_config")
        self.assertEqual(netscan._words("Include C:\\Users\\jane\\.ssh\\more"), ["Include", "C:\\Users\\jane\\.ssh\\more"])

    def test_file_names_with_spaces_are_put_together_again(self):
        as_windows(self)
        folder = Path(tempfile.mkdtemp(prefix="Jane Doe "))
        self.addCleanup(shutil.rmtree, str(folder), True)
        one, two = str(folder / "known_hosts"), str(folder / "known_hosts2")
        Path(one).write_text("")
        Path(two).write_text("")
        said = netscan.parse_ssh_g("user me\nhostname 10.0.0.7\nuserknownhostsfile %s %s\n" % (one, two))
        self.assertEqual(said["userknownhostsfile"], [one, two])

    def test_paths_for_ssh_have_no_backslash(self):
        as_windows(self)
        target = sshlink.Target("10.0.0.7", "me", 22, "C:\\Users\\Jane Doe\\keys\\sp-1", ["C:\\Users\\Jane Doe\\known_hosts"], "gw-sp-1")
        args = sshlink.base_args(target)
        self.assertIn('UserKnownHostsFile="C:/Users/Jane Doe/known_hosts"', args)
        self.assertIn("StrictHostKeyChecking=yes", args)

    def test_commands_to_run_by_hand_work_in_the_windows_prompt(self):
        as_windows(self)
        commands = install.manual_commands(ROOT, "tester", "10.0.0.9", "~/ai", "~/ai")
        self.assertEqual(commands["setup"], 'ssh tester@10.0.0.9 "cd ~/ai && scripts/bootstrap.sh"')
        self.assertNotIn("rsync", commands["copy"])
        lines = commands["copy"].splitlines()
        self.assertEqual([line.split()[0] for line in lines], ["tar", "scp", "ssh"])
        self.assertIn("chmod +x ~/ai/scripts/*.sh", lines[2], "Windows does not keep which files are programs")
        self.assertFalse([line for line in lines if "&&" in line.split('"')[0] or "'" in line])

    def test_which_files_are_programs_is_known_without_modes(self):
        by_mode = {name: mode for name, _path, _size, mode in install.manifest(ROOT)}
        as_windows(self)
        by_content = {name: mode for name, _path, _size, mode in install.manifest(ROOT)}
        self.assertEqual(set(by_mode), set(by_content))
        if os.name == "posix":
            self.assertEqual([name for name, mode in by_mode.items() if mode == 0o755 and by_content[name] != 0o755], [], "a program that would not run on the Spark")
        self.assertEqual((by_content["scripts/bootstrap.sh"], by_content["README.md"]), (0o755, 0o644))

    def test_what_is_sent_over_ssh_fits_into_a_windows_command_line(self):
        long = "C:/Users/" + "x" * 80 + "/AppData/Local/Sovereign AI Workforce/"
        base = sshlink.base_args(sshlink.Target("192.168.100.100", "u" * 32, 22, long + "keys/sp-000000000000_ed25519", [long + "known_hosts"], "gw-sp-000000000000")) + ["192.168.100.100"]
        key = "ssh-ed25519 " + "A" * 72 + " " + "n" * 80
        for words in ("python3 -c " + shlex.quote(tailnet.SCRIPT.replace("@SSH_ACCESS_KEY@", key)) + " up ssh-key finish-update", "python3 -c " + shlex.quote(sshlink.ADMIN) + " docker-group",
                      "bash -c " + shlex.quote(sshlink.RECEIVE) + " asaw-receive ~/x", "bash -c " + shlex.quote(update.RECEIVE) + " asaw-receive ~/x 1",
                      "python3 - " + " ".join(shlex.quote(arg) for arg in update.look_args("~/x"))):
            self.assertLess(len(subprocess.list2cmdline(base + [words])), 32000)


class SendingTests(unittest.TestCase):
    def test_text_arrives_byte_for_byte(self):
        """Python's text mode would send "\\r\\n" on Windows; bash and sudo on the Spark would not understand it."""
        show = "import sys; data = sys.stdin.buffer.read(); print(data.hex()); print('gr\\u00fc\\u00dfe'.encode('utf-8') and 'x', file=sys.stderr)"
        code, out, err = proc.run([sys.executable, "-c", show], "set -eu\npassw\u00f6rd\n", 60)
        self.assertEqual((code, bytes.fromhex(out.strip()), err), (0, "set -eu\npassw\u00f6rd\n".encode("utf-8"), "x\n"))
        self.assertEqual(proc.run([sys.executable, "-c", "import sys; print(repr(sys.stdin.read()))"], timeout=60)[1], "''\n", "without text it reads nothing")
        self.assertEqual(proc.readable(b"one\r\ntwo\rthree\n\xff"), "one\ntwo\nthree\n\ufffd")


class LockedFileTests(unittest.TestCase):
    """A virus scanner can keep a file for a moment. That is not the same as a file that is not there."""

    def test_what_cannot_be_read_right_now_is_read_a_moment_later(self) -> None:
        folder = Path(tempfile.mkdtemp(prefix="gw-locked-"))
        self.addCleanup(shutil.rmtree, str(folder), True)
        as_windows(self)
        (folder / "registry.json").write_text('{"sparks": {}}')
        key = store.control_key(folder)
        real, left = Path.read_text, [3]

        def read(path, **more):
            if left[0]:
                left[0] -= 1
                raise PermissionError(13, "The process cannot access the file because it is being used by another process")
            return real(path, **more)

        with mock.patch.object(Path, "read_text", read), mock.patch("time.sleep"):
            self.assertEqual(store.read_json(folder / "registry.json", None), {"sparks": {}})
            left[0] = 3
            self.assertEqual(store.control_key(folder), key)
            left[0] = 1000
            with self.assertRaises(PermissionError):
                store.control_key(folder)
        self.assertEqual(store.control_key(folder), key, "no new key took its place")
        self.assertIsNone(store.read_text(folder / "nothing"))


class WayOutTests(unittest.TestCase):
    """How curl gets out of a company's network, from what Windows is set to."""

    def setUp(self) -> None:
        as_windows(self)
        releases._ways.clear()
        self.addCleanup(releases._ways.clear)
        self.set, self.script, self.network, self.works = {}, None, None, None
        self.ran = []
        for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
            clean = mock.patch.dict(os.environ)
            clean.start()
            self.addCleanup(clean.stop)
            os.environ.pop(name, None)
        for place, what in ((windows, {"scripted_proxy": lambda url, search=False: self.script or (self.network if search else None)}),
                            (releases.urllib.request, {"getproxies": lambda: self.set, "proxy_bypass": lambda host: False}), (proc, {"run": self.run_curl})):
            for name, made in what.items():
                patch = mock.patch.object(place, name, made, create=True)
                patch.start()
                self.addCleanup(patch.stop)

    def run_curl(self, cmd, text=None, timeout=None, **more):
        proxy = cmd[cmd.index("--proxy") + 1] if "--proxy" in cmd else None
        self.ran.append(proxy)
        return (0 if proxy == self.works else 28), "", ""

    def go(self) -> int:
        self.ran = []
        return releases._curl(["curl"], "https://github.com/x", 10)[0]

    def test_without_a_proxy_nothing_is_asked_for_when_it_works(self) -> None:
        self.network = "wpad.example.com:8080"
        self.assertEqual((self.go(), self.ran), (0, [None]))

    def test_a_proxy_that_is_set_is_used_and_a_script_comes_first(self) -> None:
        self.set, self.works = {"https": "http://proxy.example.com:8080"}, "http://proxy.example.com:8080"
        self.assertEqual((self.go(), self.ran), (0, [self.works]))
        self.script = self.works = "script.example.com:3128"
        self.assertEqual((self.go(), self.ran), (0, [self.works]))

    def test_when_github_is_out_of_reach_the_network_is_asked_and_the_answer_kept_while_it_works(self) -> None:
        self.network = self.works = "wpad.example.com:8080"
        self.assertEqual((self.go(), self.ran), (0, [None, self.works]))
        self.assertEqual((self.go(), self.ran), (0, [self.works]), "known now")
        self.network = self.works = None                       # at home again
        self.assertEqual((self.go(), self.ran), (0, ["wpad.example.com:8080", None]))
        self.assertEqual((self.go(), self.ran), (0, [None]))
        self.works = "nowhere"
        self.assertEqual((self.go(), self.ran), (28, [None]), "not twice the same way")


class ErasingTests(unittest.TestCase):
    """What the uninstaller runs when the person wants everything gone from this computer."""

    def erase(self, home: Path, *more: str) -> int:
        with mock.patch.dict(os.environ, ASAW_GATEWAY_HOME=str(home), ASAW_GATEWAY_SECRETS="file", ASAW_GATEWAY_PORT="1"), mock.patch("sys.stdout", io.StringIO()) as said:
            code = command.main(["erase", *more])
        self.said = said.getvalue()
        return code

    def test_it_asks_first_and_then_removes_what_was_kept(self) -> None:
        home = Path(tempfile.mkdtemp(prefix="gw-erase-")).resolve() / "kept"
        self.addCleanup(shutil.rmtree, str(home.parent), True)
        home.mkdir()
        (home / "registry.json").write_text("{}")
        self.assertEqual(self.erase(home), 1)
        self.assertIn("--yes", self.said)
        self.assertTrue((home / "registry.json").exists())
        self.assertEqual(self.erase(home, "--yes"), 0)
        self.assertFalse(home.exists())
        self.assertTrue(home.parent.exists())

    def test_a_folder_with_more_than_the_dashboards_things_stays(self) -> None:
        person = Path(tempfile.mkdtemp(prefix="gw-person-")).resolve()
        self.addCleanup(shutil.rmtree, str(person), True)
        (person / "letter.txt").write_text("mine")
        with mock.patch.object(Path, "home", lambda: person):
            self.assertEqual(self.erase(person, "--yes"), 1)
        self.assertTrue((person / "letter.txt").exists())


class AnnouncementTests(unittest.TestCase):
    """Asking the network who offers SSH, with a responder on this computer in the place of the network."""

    SSH, WORKSTATION = name(b"_ssh", b"_tcp", b"local"), name(b"_workstation", b"_tcp", b"local")

    def test_an_announced_spark_is_found_with_its_address(self):
        responder = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        responder.bind(("127.0.0.1", 0))
        responder.settimeout(10)
        self.addCleanup(responder.close)
        asked = []

        def respond():
            question, who = responder.recvfrom(9000)
            asked.append(question)
            number = struct.unpack(">H", question[:2])[0]
            whole = answer(number, [(self.SSH, 12, name(b"spark-1a2b", b"_ssh", b"_tcp", b"local"))])
            pointed = answer(number, [(self.WORKSTATION, 12, bytes([30]) + b"spark-1a2b [02:1a:2b:3c:4d:5e]" + b"\xc0\x0c")])       # "the rest as at byte 12"
            for packet in (b"nonsense", whole, pointed):
                responder.sendto(packet, who)

        threading.Thread(target=respond, daemon=True).start()
        found = netscan.mdns_ask(["127.0.0.1"], 0.7, where=responder.getsockname())
        self.assertEqual(sorted(found), [("spark-1a2b", "127.0.0.1"), ("spark-1a2b [02:1a:2b:3c:4d:5e]", "127.0.0.1")])
        self.assertEqual(netscan.announced_hosts(found), [{"name": "spark-1a2b", "host": "spark-1a2b.local", "mac": "02:1a:2b:3c:4d:5e", "address": "127.0.0.1"}])
        self.assertIn(b"\x04_ssh\x04_tcp\x05local\x00\x00\x0c\x00\x01", asked[0])

    def test_nobody_there_and_no_network(self):
        started = time.monotonic()
        self.assertEqual(netscan.mdns_ask([], 5), [])
        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(netscan.mdns_ask(["127.0.0.1"], 0.2, where=("127.0.0.1", 9)), [])

    def test_odd_answers_are_no_answers(self):
        good = answer(7, [(self.SSH, 12, name(b"spark-1a2b", b"_ssh", b"_tcp", b"local"))])
        kinds = ("_ssh._tcp",)
        self.assertEqual(netscan.mdns_instances(good, 7, kinds), ["spark-1a2b"])
        self.assertEqual(netscan.mdns_instances(good, 8, kinds), [], "an answer to somebody else's question")
        self.assertEqual(netscan.mdns_instances(answer(7, [(self.SSH, 12, name(b"x", b"_ssh", b"_tcp", b"local"))], flags=0), 7, kinds), [], "a question is no answer")
        circle = struct.pack(">6H", 7, 0x8400, 0, 1, 0, 0) + b"\xc0\x0c" + bytes(30)
        for packet in [b"", bytes(12), circle] + [good[:cut] for cut in range(len(good))] + [good[:20] + bytes([255]) + good[21:]]:
            self.assertEqual(netscan.mdns_instances(packet, 7, kinds), [])


# ---------------------------------------------------------------------------- the Windows app replaces itself
FILES = {item: {"sha": hashlib.sha256(path.read_bytes()).hexdigest(), "size": size, "mode": mode} for item, path, size, mode in install.manifest(ROOT)}
OURS = "Example Publisher, Example Publisher"


def make_app(place: Path, version: str, release: bool = True) -> Path:
    app = place / winupdate.APP_NAME
    (app / "python").mkdir(parents=True)
    (app / "python" / "python.exe").write_text("python")
    (app / winupdate.PROGRAM).write_text("program of " + version)
    (app / winupdate.ABOUT).write_text(json.dumps({"version": version, "release": release}))
    for item, path, _size, _mode in install.manifest(ROOT):
        target = app / "app" / item
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(str(path), str(target))
    return app


class KeptVersions:
    def __init__(self, docs: dict) -> None:
        self.docs = docs

    def known(self):
        return [{"version": v} for v in sorted(self.docs, key=releases.key, reverse=True)]

    def manifest(self, version):
        return self.docs.get(version)


class WindowsAppUpdateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="gw-winapp-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.home, self.web = self.tmp / "home", self.tmp / "web"
        self.home.mkdir()
        self.app = make_app(self.tmp / "Programs", "1.1.0")
        self.new = make_app(self.web, "1.2.0")
        self.signed_by = {str(self.app / winupdate.PROGRAM): OURS}
        self.spawned, self.fetched = [], []
        self.pack()

    def pack(self, extra=()) -> None:
        with zipfile.ZipFile(self.web / winupdate.ZIP, "w") as out:
            for path in sorted(self.new.rglob("*")):
                if path.is_file():
                    out.write(str(path), str(Path(self.new.name) / path.relative_to(self.new)).replace(os.sep, "/"))
            for item, data in extra:
                odd = zipfile.ZipInfo("x")
                odd.filename = item                            # as it stands: on Windows Python would write "/" for "\\"
                out.writestr(odd, data)
        data = (self.web / winupdate.ZIP).read_bytes()
        self.part = {"name": winupdate.ZIP, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "app_id": winupdate.APP_ID}
        self.kept = KeptVersions({"1.2.0": {"version": "1.2.0", "files": dict(FILES), "windows": self.part}, "1.1.0": {"version": "1.1.0", "files": FILES}})

    def updater(self) -> winupdate.WindowsUpdater:
        def get(url, target, most):
            self.fetched.append(url)
            shutil.copyfile(str(self.web / winupdate.ZIP), str(target))

        up = winupdate.WindowsUpdater(self.home, self.kept, lambda *a, **k: None, app=self.app, spawn=lambda *a, **k: self.spawned.append((a, k)), get=get)
        up.publisher_of = lambda program: self.signed_by.get(str(program)) or (self.signed_new if "unpacked" in str(program) else None)
        return up

    signed_new = OURS

    def refused(self, words: str) -> None:
        up = self.updater()
        with self.assertRaises(appupdate.Refused) as said:
            up.prepare("1.2.0")
        self.assertIn(words, str(said.exception))
        self.assertFalse((self.home / "app-update" / "1.2.0").exists())

    def test_only_a_complete_description_counts(self) -> None:
        self.assertEqual(winupdate.windows_part({"windows": self.part}), self.part)
        self.assertIsNone(winupdate.windows_part({}))
        for bad in ({"name": "x.zip"}, {"sha256": "A" * 64}, {"size": 0}, {"size": appupdate.MAX_ZIP + 1}, {"app_id": "another"}):
            self.assertIsNone(winupdate.windows_part({"windows": dict(self.part, **bad)}), bad)
        self.assertEqual(releases.read_manifest(json.dumps({
            "app": "asaw", "schema": 1, "version": "1.2.0", "files": FILES, "notes": [], "created": "", "windows": self.part,
            "archive": {"name": releases.ARCHIVE, "sha256": "0" * 64, "size": 1}}).encode(), "1.2.0")["windows"], self.part, "a description with a Windows app is read by every dashboard")

    def test_the_app_is_found_from_its_python(self) -> None:
        with mock.patch.dict(os.environ, {"ASAW_GATEWAY_APP": "1.1.0"}):
            self.assertEqual(winupdate.running_app(str(self.app / "python" / "python.exe")), Path(os.path.realpath(str(self.app))))
            self.assertIsNone(winupdate.running_app(sys.executable))
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(winupdate.running_app(str(self.app / "python" / "python.exe")), "a gateway started from a folder is not the app")

    def test_a_newer_version_is_checked_and_handed_to_the_helper(self) -> None:
        up = self.updater()
        state = up.status()
        self.assertEqual((state["what"], state["can"], state["available"]), ("Windows app", True, "1.2.0"))
        up.prepare("1.2.0")
        self.assertEqual(self.fetched, [releases.FILE_URL % ("1.2.0", winupdate.ZIP)])
        ready = self.home / "app-update" / "1.2.0" / winupdate.APP_NAME
        self.assertEqual((ready / winupdate.PROGRAM).read_text(), "program of 1.2.0")
        again = self.updater()
        self.assertEqual((again.state, again.ready), ("ready", "1.2.0"), "the next gateway knows it is there")
        inside, other = str(self.app / "openssh"), str(self.tmp / "elsewhere")
        with mock.patch.dict(os.environ, {"PATH": os.pathsep.join((inside, other)), "PYTHONPATH": "x", "ASAW_GATEWAY_APP": "1.1.0", "ASAW_GATEWAY_ASKPASS": "x"}):
            again.tick(False, True, 8780)
        (args, kw), = self.spawned
        helper = self.home / "app-update" / "helper" / winupdate.PROGRAM
        self.assertEqual(args[0], [str(helper), "--replace", str(os.getpid()), str(self.app), str(ready), str(self.home / "app-update" / "previous"), "8780", "1.2.0",
                                   str(self.home / "app-update" / "failed-1.2.0")])
        self.assertEqual(helper.read_text(), "program of 1.1.0", "a copy of the program that is known to work")
        self.assertEqual(kw["env"]["PATH"], other)
        self.assertFalse([k for k in kw["env"] if k.startswith("PYTHON") or k in ("ASAW_GATEWAY_APP", "ASAW_GATEWAY_ASKPASS")])

    def test_a_test_build_and_an_app_of_everybody_do_not_replace_themselves(self) -> None:
        (self.app / winupdate.ABOUT).write_text(json.dumps({"version": "1.1.0", "release": False}))
        self.assertIn("test build", self.updater().why_not())
        (self.app / winupdate.ABOUT).write_text(json.dumps({"version": "1.1.0", "release": True}))
        with mock.patch.object(winupdate, "may_write", return_value=False):
            self.assertIn("may not change", self.updater().why_not())
        self.assertEqual(self.updater().why_not(), "")
        self.assertFalse(winupdate.may_write(self.tmp / "nowhere"))

    def test_another_publisher_is_refused_and_so_is_one_who_no_longer_signs(self) -> None:
        for who in ("Somebody Else, Somebody Else", None):
            self.signed_new = who
            self.refused("not signed by the same publisher")

    def test_an_app_that_was_published_unsigned_may_become_a_signed_one(self) -> None:
        self.signed_by = {}
        self.assertTrue(self.updater().prepare("1.2.0").is_dir())

    def test_what_is_not_the_app_is_refused(self) -> None:
        self.part["sha256"] = "0" * 64
        self.refused("not the file that was signed")
        for extra in ("../escape.txt", "Sovereign AI Workforce/../../escape.txt", "C:/escape.txt", "another folder/x", winupdate.APP_NAME + "/a\\b", winupdate.APP_NAME + "/x:stream"):
            self.pack([(extra, b"x")])
            self.refused("something else than the app")
        self.assertEqual(list(self.tmp.rglob("escape.txt")), [])
        (self.new / winupdate.ABOUT).write_text(json.dumps({"version": "1.2.0", "release": False}))
        self.pack()
        self.refused("test build")
        (self.new / winupdate.ABOUT).write_text(json.dumps({"version": "1.0.0", "release": True}))
        self.pack()
        self.refused("says it is version 1.0.0")
        (self.new / winupdate.ABOUT).write_text(json.dumps({"version": "1.2.0", "release": True}))
        (self.new / "app" / "README.md").write_text("changed")
        self.pack()
        self.refused("dashboard files are not the ones that were signed (README.md)")

    def test_a_download_that_is_no_archive_is_refused(self) -> None:
        (self.web / winupdate.ZIP).write_bytes(b"PK\x03\x04 but not really")
        data = (self.web / winupdate.ZIP).read_bytes()
        self.part.update(sha256=hashlib.sha256(data).hexdigest(), size=len(data))
        self.refused("could not be unpacked")


# ---------------------------------------------------------------------------- the Windows app in a release
COMMIT = "c" * 40


@unittest.skipUnless(shutil.which("openssl"), "openssl is needed")
class PublishingTests(unittest.TestCase):
    """What scripts/make_release.py makes sure of before the Windows app that GitHub built goes into a release."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.keys = Path(tempfile.mkdtemp(prefix="gw-keys-"))
        cls.addClassCleanup(shutil.rmtree, str(cls.keys), True)
        cls.signature = cls.certificates("Example Publisher")

    @classmethod
    def certificates(cls, who: str) -> bytes:
        """The certificates a signature carries: who signed, and the authority that says so."""
        def openssl(*args: str) -> None:
            subprocess.run(["openssl", *args], cwd=str(cls.keys), check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "root.key", "-out", "root.pem", "-subj", "/CN=Example Authority/O=Example Authority", "-days", "2")
        openssl("req", "-newkey", "rsa:2048", "-nodes", "-keyout", "leaf.key", "-out", "leaf.csr", "-subj", "/CN=%s/O=%s" % (who, who))
        openssl("x509", "-req", "-in", "leaf.csr", "-CA", "root.pem", "-CAkey", "root.key", "-CAcreateserial", "-out", "leaf.pem", "-days", "2")
        openssl("crl2pkcs7", "-nocrl", "-certfile", "leaf.pem", "-certfile", "root.pem", "-outform", "DER", "-out", "both.p7b")
        return (cls.keys / "both.p7b").read_bytes()

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="gw-publish-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.doc = {"version": "1.2.0", "commit": COMMIT, "files": dict(FILES), "notes": ["There is a Windows app."]}
        self.made = self.tmp / "made"
        self.made.mkdir()
        self.parts()

    def program(self, content: bytes, signature: bytes = b"") -> bytes:
        """The smallest thing that has the parts of a Windows program that matter here, signed over all of it but the
        checksum and the signature itself, as Windows does."""
        head = b"MZ" + bytes(58) + struct.pack("<I", 64) + b"PE\0\0" + bytes(20) + struct.pack("<H", 0x20B) + bytes(62) + b"\0\0\0\0" + bytes(76)
        body = head + b"@@@@@@@@" + bytes(56) + content
        body += bytes(-len(body) % 8)
        plain = body.replace(b"@@@@@@@@", b"")
        plain = plain[:64 + 88] + plain[64 + 92:]
        if not signature:
            return body.replace(b"@@@@@@@@", bytes(8))
        signed = signature + bytes.fromhex("0609608648016503040201050004 20".replace(" ", "")) + hashlib.sha256(plain).digest()
        table = struct.pack("<IHH", 8 + len(signed), 0x200, 2) + signed
        return body.replace(b"@@@@@@@@", struct.pack("<2I", len(body), len(table))) + table

    def parts(self) -> None:
        """Python and OpenSSH as they come from their publishers, small: what the app is compared with."""
        def python(target: Path) -> None:
            target.mkdir()
            (target / "python.exe").write_text("python")

        def openssh(target: Path) -> None:
            target.mkdir()
            (target / "ssh.exe").write_text("ssh")
            with zipfile.ZipFile(target / "more.zip", "w") as out:
                out.writestr("inside.txt", "the same")

        for name, made in (("unpack_python", python), ("unpack_openssh", openssh)):
            patch = mock.patch.object(make_release.build_windows_app, name, made)
            patch.start()
            self.addCleanup(patch.stop)

    def make(self, signature: bytes = b"", change=None, **said) -> None:
        folder = self.tmp / "folder"
        shutil.rmtree(str(folder), ignore_errors=True)
        app = make_app(folder, "1.2.0")
        (app / winupdate.ABOUT).write_text(json.dumps(dict({"version": "1.2.0", "release": True, "commit": COMMIT}, **said)))
        (app / winupdate.PROGRAM).write_bytes(self.program(b"the app", signature))
        shutil.rmtree(str(app / "python"))
        make_release.build_windows_app.unpack_python(app / "python")
        make_release.build_windows_app.unpack_openssh(app / "openssh")
        with zipfile.ZipFile(app / "openssh" / "more.zip", "w", zipfile.ZIP_DEFLATED) as out:
            out.writestr("inside.txt", "the same")              # packed on another system: other bytes, the same content
        if change:
            change(app)
        (self.made / winupdate.SETUP).write_bytes(self.program(b"the installer", signature))
        with zipfile.ZipFile(self.made / winupdate.ZIP, "w") as out:
            for path in sorted(app.rglob("*")):
                if path.is_file():
                    out.write(str(path), path.relative_to(folder).as_posix())

    def take(self, unsigned: bool = False, signed_one: bool = True):
        def from_github(root, place, doc, workflow, artifact):
            if artifact != (make_release.WINDOWS_ARTIFACT if signed_one else make_release.WINDOWS_UNSIGNED):
                return False
            shutil.copytree(str(self.made), str(place), dirs_exist_ok=True)
            return True

        with mock.patch.object(make_release, "from_github", from_github):
            return make_release.windows_app(ROOT, self.tmp / "out", self.doc, unsigned)

    def test_who_signed_a_program_is_read_and_only_for_that_program(self) -> None:
        path = self.tmp / "x.exe"
        data = self.program(b"content", self.signature)
        for content, who in ((data, "Example Publisher"), (data.replace(b"content", b"changed"), None), (self.program(b"content"), None), (b"MZ", None), (b"", None), (data[:200], None)):
            path.write_bytes(content)
            self.assertEqual(make_release.signed_by(path), who)

    def test_a_signed_app_goes_into_the_release_with_its_sha256(self) -> None:
        self.make(self.signature)
        setup = self.take()
        part = self.doc["windows"]
        self.assertEqual((setup.name, part["publisher"]), (winupdate.SETUP, "Example Publisher"))
        self.assertEqual(winupdate.windows_part(self.doc), part, "an installed app takes this description")
        self.assertEqual(part["installer"]["sha256"], hashlib.sha256(setup.read_bytes()).hexdigest())
        page = make_release.notes_text(self.doc, None, setup)
        self.assertIn("- There is a Windows app.\n", page)
        self.assertIn("| Windows | [%s](%s) | Yes, by Example Publisher | `%s` |" % (winupdate.SETUP, releases.FILE_URL % ("1.2.0", winupdate.SETUP), part["installer"]["sha256"]), page)

    def test_an_unsigned_one_only_when_that_was_asked_for(self) -> None:
        self.make()
        self.assertIsNone(self.take(signed_one=False))
        self.assertNotIn("windows", self.doc)
        setup = self.take(unsigned=True, signed_one=False)
        self.assertIsNone(self.doc["windows"]["publisher"])
        self.assertIn("| No, Windows shows a warning |", make_release.notes_text(self.doc, None, setup), "the release page says so")

    def test_what_is_not_this_version_stops_everything(self) -> None:
        for said, words in (({"version": "1.1.0"}, "version 1.1.0"), ({"commit": "d" * 40}, "commit ddddddd"), ({"release": False}, "for testing")):
            self.make(self.signature, **said)
            with self.assertRaises(make_release.Stop) as stopped:
                self.take()
            self.assertIn(words, str(stopped.exception))
        self.make(self.signature)
        self.doc["files"]["README.md"] = dict(FILES["README.md"], sha="0" * 64)
        with self.assertRaises(make_release.Stop) as stopped:
            self.take()
        self.assertIn("README.md", str(stopped.exception))

    def test_a_file_that_does_not_belong_there_stops_everything(self) -> None:
        def write(name: str, text: str):
            return lambda app: (app / name).write_text(text)

        for name, change in (("python/python.exe", write("python/python.exe", "another python")), ("app/src/subprocess.py", write("app/src/subprocess.py", "import evil")),
                             ("extra.dll", write("extra.dll", "x")), ("openssh/ssh.exe", lambda app: (app / "openssh" / "ssh.exe").unlink()),
                             ("openssh/more.zip", write("openssh/more.zip", "no archive"))):
            self.make(change=change)
            with self.assertRaises(make_release.Stop) as stopped:
                self.take(unsigned=True, signed_one=False)
            self.assertIn("(%s)" % name, str(stopped.exception))
        self.make()
        (self.made / winupdate.SETUP).write_text("hello")
        with self.assertRaises(make_release.Stop) as stopped:
            self.take(unsigned=True, signed_one=False)
        self.assertIn("no Windows program", str(stopped.exception))

    def test_a_signed_build_without_a_right_signature_stops_everything(self) -> None:
        self.make()
        with self.assertRaises(make_release.Stop):
            self.take()
        self.make(self.signature)
        (self.made / winupdate.SETUP).write_bytes(self.program(b"the installer", self.certificates("Somebody Else")))
        with self.assertRaises(make_release.Stop) as stopped:
            self.take()
        self.assertIn("installer: Somebody Else; app: Example Publisher", str(stopped.exception))


# ---------------------------------------------------------------------------- on Windows itself
@unittest.skipUnless(windows.NT, "needs Windows")
class OnWindowsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="gw-nt-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)

    def test_keys_go_to_credential_manager_and_are_removed_from_it(self) -> None:
        with mock.patch.dict(os.environ, {"ASAW_GATEWAY_KEYCHAIN_SERVICE": "ai.sovereign.workforce.selftest", "ASAW_GATEWAY_SECRETS": ""}):
            box = store.default_secret_store(self.tmp)
        self.assertEqual(box.kind, "credential_manager")
        secret = "a key with spaces, \"quotes\", gr\u00fc\u00dfe and $(shell) bits"
        self.addCleanup(box.delete, "sp-1/api")
        self.assertIsNone(box.get("sp-1/api"))
        box.put("sp-1/api", "first")
        box.put("sp-1/api", secret)
        self.assertEqual(box.get("sp-1/api"), secret)
        self.assertIsNone(box.get("sp-1/approver"))
        self.assertEqual([p for p in self.tmp.rglob("*") if p.is_file()], [], "nothing is kept in a file")
        box.delete("sp-1/api")
        box.delete("sp-1/api")
        self.assertIsNone(box.get("sp-1/api"))

    def test_the_private_folder_and_what_is_put_into_it_are_private(self) -> None:
        with mock.patch.dict(os.environ, {"ASAW_GATEWAY_HOME": str(self.tmp / "home")}):
            home = store.home()
            self.assertEqual(store.home(), home)
        rules = windows.access_rules(home)
        self.assertTrue(rules.startswith("D:P("), "nothing is taken over from the folder above: " + rules)
        self.assertEqual(sorted(part.split(";")[2] + part.split(";")[-1] for part in rules[4:].strip("()").split(")(")),
                         sorted(["FASY", "FABA", "FA" + (windows._rules_text(windows._descriptor("D:(A;;FA;;;%s)" % windows.account_sid())).split(";")[-1].strip(")"))]))
        store.write_private(home / "x.json", "{}")
        inner = windows.access_rules(home / "x.json")
        self.assertEqual(inner.count("(A;"), 3, inner)
        for foreign in ("WD", "BU", "AU"):
            self.assertNotIn(";;;%s)" % foreign, inner)

    def test_ssh_takes_a_key_from_the_private_folder(self) -> None:
        with mock.patch.dict(os.environ, {"ASAW_GATEWAY_HOME": str(self.tmp / "ho me")}):
            home = store.home()
        path = str(home / "keys" / "sp-1_ed25519")
        public = sshlink.generate_key(path, "test@gateway")
        self.assertTrue(public.startswith("ssh-ed25519 ") and public.endswith("test@gateway"))
        code, out, err = proc.run(["ssh-keygen", "-y", "-P", "", "-f", path], timeout=20)       # refuses a key that others could read
        self.assertEqual((code, out.split()[:2]), (0, public.split()[:2]), err)

    def test_a_password_can_be_read_once_and_only_from_the_pipe(self) -> None:
        answers = windows.Answers(["gr\u00fc\u00dfe \"x\" $y", ""])
        self.addCleanup(answers.close)
        pipe = "\\\\.\\pipe\\" + answers.name

        def read() -> bytes:
            for _ in range(100):
                try:
                    with open(pipe, "rb", buffering=0) as handle:
                        return handle.read(1000)
                except OSError:
                    time.sleep(0.02)
            return b"nothing"

        self.assertEqual(read(), "gr\u00fc\u00dfe \"x\" $y\n".encode("utf-8"))
        self.assertEqual(read(), b"\n", "a second question gets an empty answer")
        for _ in range(100):                                    # the other side counts a moment after it was read
            if answers.asked == 2:
                break
            time.sleep(0.02)
        self.assertEqual(answers.asked, 2)
        unused = windows.Answers(["never asked for"])
        unused.close()
        self.assertEqual(unused.asked, 0)
        with self.assertRaises(OSError):
            open("\\\\.\\pipe\\" + unused.name, "rb")

    def test_the_apps_own_program_hands_the_password_to_ssh(self) -> None:
        helper = windows.askpass()
        if not helper:
            self.skipTest("ASAW_GATEWAY_ASKPASS does not name the built app")
        secret = "correct horse; $(battery) 'staple' & \"calc.exe\" gr\u00fc\u00dfe"
        answers = windows.Answers([secret, ""])
        self.addCleanup(answers.close)
        env = sshlink._password_env(helper, answers.name)
        self.assertNotIn(secret, json.dumps(env))
        done = subprocess.run([helper, 'me@10.0.0.7\'s password: " & calc.exe & "'], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, timeout=30)
        self.assertEqual((done.returncode, done.stdout), (0, (secret + "\n").encode("utf-8")))

    def test_who_signed_a_program(self) -> None:
        mine = Path(os.path.realpath(sys.base_prefix)) / "python.exe"
        self.assertEqual(windows.publisher(mine), "Python Software Foundation, Python Software Foundation")
        changed = self.tmp / "changed.exe"
        data = bytearray(mine.read_bytes())
        data[len(data) // 3] ^= 1
        changed.write_bytes(bytes(data))
        self.assertIsNone(windows.publisher(changed), "one bit was changed")
        plain = self.tmp / "plain.exe"
        plain.write_bytes(b"MZ not a program")
        self.assertIsNone(windows.publisher(plain))
        self.assertIsNone(windows.publisher(self.tmp / "missing.exe"))

    def test_a_tunnel_does_not_outlive_a_gateway_that_is_killed(self) -> None:
        script = ("import subprocess, sys, time\nsys.path.insert(0, %r)\nfrom asaw.gateway import windows\n"
                  "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\nwindows.tie(child)\nprint(child.pid, flush=True)\ntime.sleep(120)\n" % str(ROOT / "src"))
        parent = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True)
        child = int(parent.stdout.readline())
        parent.kill()
        parent.wait(10)
        parent.stdout.close()
        for _ in range(50):
            if str(child) not in subprocess.run(["tasklist", "/FI", "PID eq %d" % child, "/NH"], stdout=subprocess.PIPE, text=True).stdout:
                return
            time.sleep(0.1)
        self.fail("the child still runs")

    def test_no_other_program_can_listen_where_the_gateway_does(self) -> None:
        gw = mock.Mock()
        first = server.GatewayServer(0, gw, "x" * 40)
        self.addCleanup(first.server_close)
        with self.assertRaises(OSError):
            server.GatewayServer(first.port, gw, "x" * 40)
        with socket.socket() as other:
            other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            with self.assertRaises(OSError):
                other.bind(("127.0.0.1", first.port))

    def test_localhost_answers_at_once_and_only_on_this_computer(self) -> None:
        port = socket.socket()
        port.bind(("127.0.0.1", 0))
        number = port.getsockname()[1]
        port.close()
        env = {k: v for k, v in os.environ.items() if not k.startswith("ASAW_")}
        env.update(PYTHONPATH=str(ROOT / "src"), ASAW_GATEWAY_HOME=str(self.tmp / "home"), ASAW_GATEWAY_SECRETS="file", ASAW_GATEWAY_PORT=str(number))
        gateway = [sys.executable, "-m", "asaw.gateway"]
        self.addCleanup(subprocess.run, gateway + ["stop"], env=env, stdout=subprocess.DEVNULL)
        subprocess.run(gateway + ["start"], env=env, check=True, stdout=subprocess.DEVNULL, timeout=60)
        for address in ("localhost", "127.0.0.1", "::1"):
            started = time.monotonic()
            socket.create_connection((address, number), 5).close()
            self.assertLess(time.monotonic() - started, 0.4, address)
        for net in windows.networks():
            with self.assertRaises(OSError, msg="reachable from the network"):
                socket.create_connection((net["address"], number), 2).close()

    def test_a_connection_ends_in_the_program_that_listens(self) -> None:
        listening = subprocess.Popen([sys.executable, "-c", "import socket, time\ns = socket.socket()\ns.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
                                      "s.bind(('127.0.0.1', 0))\ns.listen()\nprint(s.getsockname()[1], flush=True)\ntime.sleep(60)"], stdout=subprocess.PIPE, text=True)
        self.addCleanup(listening.wait)
        self.addCleanup(listening.stdout.close)
        self.addCleanup(listening.kill)
        port = int(listening.stdout.readline())
        with socket.create_connection(("127.0.0.1", port), 5) as link:
            self.assertTrue(windows.ends_in(link, listening.pid))
            started = time.monotonic()
            self.assertFalse(windows.ends_in(link, os.getpid()))
            self.assertLess(time.monotonic() - started, 0.4)

    @unittest.skipUnless(os.environ.get("CI"), "it changes the proxy settings of this account for a moment")
    def test_a_script_says_which_proxy_to_take(self) -> None:
        import winreg
        script = b'function FindProxyForURL(url, host) { return host == "github.com" ? "PROXY proxy.example.com:3128; DIRECT" : "DIRECT"; }'

        class Serve(BaseHTTPRequestHandler):
            def log_message(self, *a):
                return

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ns-proxy-autoconfig")
                self.send_header("Content-Length", str(len(script)))
                self.end_headers()
                self.wfile.write(script)

        web = ThreadingHTTPServer(("127.0.0.1", 0), Serve)
        threading.Thread(target=web.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(web.server_close)
        self.addCleanup(web.shutdown)
        self.assertIsNone(windows.scripted_proxy("https://github.com/x"))
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Internet Settings", 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, "AutoConfigURL", 0, winreg.REG_SZ, "http://127.0.0.1:%d/proxy.pac" % web.server_address[1])
            try:
                self.assertEqual(windows.scripted_proxy("https://github.com/x"), "proxy.example.com:3128")
                self.assertIn("proxy.example.com:3128", releases._windows_curl("https://github.com/x"))
                self.assertIsNone(windows.scripted_proxy("https://example.org/x"))
            finally:
                winreg.DeleteValue(key, "AutoConfigURL")
        self.assertIsNone(windows.scripted_proxy("https://github.com/x"))

    def test_a_file_that_is_being_read_can_still_be_replaced(self) -> None:
        path = self.tmp / "state.json"
        store.write_private(path, "one")
        reader = open(path)
        threading.Timer(0.4, reader.close).start()
        store.write_private(path, "two")
        self.assertEqual(path.read_text(), "two")

    def test_this_computers_networks_are_found(self) -> None:
        self.assertTrue(windows.adapters())
        for net in windows.networks():
            self.assertRegex(net["address"], r"^\d+\.\d+\.\d+\.\d+$")
            self.assertTrue(8 <= net["prefix"] <= 32)
        self.assertIsInstance(netscan.arp_table(), dict)
        self.assertIsInstance(netscan.mdns_names(0.3), list)


if __name__ == "__main__":
    unittest.main()
