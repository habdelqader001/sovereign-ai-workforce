"""The local gateway: what it stores, what it lets through, and how a password reaches ssh.

Written with unittest so that it runs where the gateway runs, on a plain Python 3.9+ without any
package installed:

    PYTHONPATH=src python3 -m unittest tests.unit.test_gateway

pytest collects the same classes on the Spark. No test here touches a network, a real keychain or
a real Spark: the upstream API and the ssh program are stand-ins that record what they were given.
"""
from __future__ import annotations

import errno
import http.client
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from asaw.gateway import __main__ as program                    # noqa: E402
from asaw.gateway import core, install, netscan, server, sshlink, store, windows  # noqa: E402
from asaw.gateway.server import COOKIE, GatewayServer           # noqa: E402

POSIX = os.name == "posix"                                     # Windows has access rules instead of modes: test_gateway_windows.py looks at those

API_KEY = "api-key-that-must-stay-in-the-gateway"
APPROVER_KEY = "approver-key-that-must-stay-in-the-gateway"


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="gw-test-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)

    def assert_private(self, name):
        if POSIX:
            self.assertEqual(stat.S_IMODE(os.stat(str(self.root / name)).st_mode), 0o600)

    def test_files_are_private_and_sessions_keep_only_digests(self):
        sessions = store.Sessions(self.root)
        value = sessions.create()
        self.assert_private("sessions.json")
        self.assertNotIn(value, (self.root / "sessions.json").read_text())
        self.assertTrue(sessions.check(value))
        self.assertIsNone(sessions.check(value + "x"))
        self.assertIsNone(sessions.check(None))
        self.assertTrue(store.Sessions(self.root).check(value), "a session survives a restart of the gateway")
        sessions.revoke(value)
        self.assertIsNone(sessions.check(value))
        self.assertIsNone(store.Sessions(self.root).check(value))

    def test_sessions_end_after_a_week_unused_and_after_thirty_days_at_most(self):
        clock = [1_000_000.0]
        sessions = store.Sessions(self.root, now=lambda: clock[0])
        idle, busy = sessions.create(), sessions.create()
        clock[0] += store.SESSION_IDLE - 60
        self.assertTrue(sessions.check(busy))
        clock[0] += 120
        self.assertIsNone(sessions.check(idle), "unused for a week")
        self.assertTrue(sessions.check(busy))
        for _ in range(40):                                        # used every day, it still ends after thirty days
            clock[0] += 24 * 3600
            alive = sessions.check(busy)
        self.assertIsNone(alive)

    def test_registry_and_control_key(self):
        reg = store.Registry(self.root)
        reg.put({"id": "sp-1", "name": "spark-1a2b", "addresses": {}})
        reg.set_last("sp-1")
        again = store.Registry(self.root)
        self.assertEqual(again.get("sp-1")["name"], "spark-1a2b")
        self.assertEqual(again.last, "sp-1")
        again.update("sp-1", addresses={"10.0.0": "10.0.0.7"})
        again.remove("sp-1")
        self.assertIsNone(store.Registry(self.root).last)
        key = store.control_key(self.root)
        self.assertEqual(key, store.control_key(self.root))
        self.assert_private("control.key")

    def test_file_store_is_private(self):
        box = store.FileStore(self.root)
        box.put("sp-1/api", API_KEY)
        self.assertEqual(box.get("sp-1/api"), API_KEY)
        self.assert_private("secrets.json")
        box.delete("sp-1/api")
        self.assertIsNone(box.get("sp-1/api"))

    def test_keychain_gets_the_key_on_standard_input_never_on_a_command_line(self):
        calls, kept = [], {}

        def fake_run(cmd, **kw):
            calls.append((list(cmd), kw.get("input")))
            done = subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[1] == "-i":
                words = kw["input"].split()
                kept[words[words.index("-a") + 1]] = words[words.index("-w") + 1]
            elif cmd[1] == "find-generic-password":
                account = cmd[cmd.index("-a") + 1]
                if account not in kept:
                    return subprocess.CompletedProcess(cmd, 44, "", "not found")
                done.stdout = kept[account] + "\n"
            return done

        box = store.KeychainStore("test.service", run=fake_run)
        secret = "a key with spaces, \"quotes\" and $(shell) bits"
        box.put("sp-1/api", secret)
        self.assertEqual(box.get("sp-1/api"), secret)
        self.assertIsNone(box.get("sp-1/approver"))
        for cmd, _ in calls:
            self.assertNotIn(secret, " ".join(cmd))
            self.assertFalse(any(word.startswith("v1.") for word in cmd), "not even the packed form is an argument")
        with self.assertRaises(ValueError):
            box.put("sp-1/api; rm -rf /", "x")


class NetscanTests(unittest.TestCase):
    def test_network_parsers(self):
        mac = """lo0: flags=8049<UP,LOOPBACK,RUNNING,MULTICAST> mtu 16384
\tinet 127.0.0.1 netmask 0xff000000
en0: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
\tinet6 fe80::1c2b%en0 prefixlen 64 secured scopeid 0xe
\tinet 10.20.30.1 netmask 0xffffff00 broadcast 10.20.30.255
utun4: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 1400
\tinet 10.9.8.7 --> 10.9.8.7 netmask 0xffffffff
"""
        self.assertEqual(netscan.parse_ifconfig(mac), [{"iface": "en0", "address": "10.20.30.1", "prefix": 24}])
        linux = "2: wlan0    inet 192.168.1.23/24 brd 192.168.1.255 scope global dynamic wlan0\\       valid_lft 80000sec\n1: lo    inet 127.0.0.1/8 scope host lo\n"
        self.assertEqual(netscan.parse_ip_addr(linux), [{"iface": "wlan0", "address": "192.168.1.23", "prefix": 24}])
        hosts = netscan.scan_range({"address": "10.20.30.1", "prefix": 16})
        self.assertEqual(len(hosts), 253)                           # the /24 around this computer, without itself
        self.assertNotIn("10.20.30.1", hosts)
        self.assertEqual(netscan.net_key("10.20.30.178"), "10.20.30")

    def test_neighbours_and_announcements(self):
        arp = "? (10.20.30.178) at 02:1a:2b:3c:4d:5e on en0 ifscope [ethernet]\n? (10.20.30.9) at 0:8:a:b:c:d on en0 ifscope [ethernet]\n? (10.20.30.5) at (incomplete) on en0 ifscope [ethernet]\n"
        self.assertEqual(netscan.parse_arp(arp), {"10.20.30.178": "02:1a:2b:3c:4d:5e", "10.20.30.9": "00:08:0a:0b:0c:0d"})
        browse = ("Browsing for _ssh._tcp.local.\nDATE: ---Tue 08 Dec 2026---\nTimestamp     A/R    Flags  if Domain               Service Type         Instance Name\n"
                  "17:43:27.858  Add        3   1 local.               _workstation._tcp.   spark-1a2b [02:1a:2b:3c:4d:5e]\n"
                  "17:43:27.858  Add        2  14 local.               _ssh._tcp.           spark-1a2b\n")
        self.assertEqual(netscan.parse_dns_sd_browse(browse), [("_workstation._tcp", "spark-1a2b [02:1a:2b:3c:4d:5e]"), ("_ssh._tcp", "spark-1a2b")])
        self.assertTrue(netscan.looks_like_spark("spark-9c3e"))
        self.assertTrue(netscan.looks_like_spark("laptop", "DGX-Spark-2"))
        self.assertTrue(netscan.looks_like_spark("lab-spark-2"))
        self.assertFalse(netscan.looks_like_spark("isaac-launchable-044bf7", "sparkling-water.example", "sparky"))

    def test_host_keys_identify_a_spark(self):
        text = "# 10.0.0.7:22 SSH-2.0-OpenSSH_9.6p1\n10.0.0.7 ssh-ed25519 QUJD\n10.0.0.7 ssh-rsa REVG\n[10.0.0.8]:2222 ssh-ed25519 R0hJ\nnoise line\n"
        seen = netscan.parse_keyscan(text)
        self.assertEqual(seen, {"10.0.0.7": {"ssh-ed25519": "QUJD", "ssh-rsa": "REVG"}, "10.0.0.8": {"ssh-ed25519": "R0hJ"}})
        pinned = {"ssh-ed25519": "QUJD", "ecdsa-sha2-nistp256": "SktM"}
        self.assertTrue(netscan.same_host(pinned, seen["10.0.0.7"]))
        self.assertFalse(netscan.same_host(pinned, seen["10.0.0.8"]), "another key of the same type is another machine")
        self.assertFalse(netscan.same_host(pinned, {"ssh-rsa": "REVG"}), "no key type in common proves nothing")
        self.assertEqual(netscan.spark_id(pinned), netscan.spark_id({"ssh-ed25519": "QUJD"}))
        self.assertTrue(netscan.spark_id(pinned).startswith("sp-"))

    @unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
    def test_fingerprint_is_the_one_openssh_prints(self):
        folder = tempfile.mkdtemp(prefix="gw-key-")
        self.addCleanup(shutil.rmtree, folder, True)
        public = sshlink.generate_key(os.path.join(folder, "k"), "test")
        if POSIX:
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(folder, "k")).st_mode), 0o600)
        shown = subprocess.run(["ssh-keygen", "-lf", os.path.join(folder, "k.pub")], stdout=subprocess.PIPE, text=True).stdout.split()[1]
        self.assertEqual(netscan.fingerprint(public.split()[1]), shown)

    def test_names_that_could_be_read_as_options_or_commands_are_refused(self):
        for bad in ("-oProxyCommand=x", "a b", "a;b", "$(x)", "", "a..b", "x" * 300, "host:22", "h/../x"):
            self.assertFalse(netscan.valid_host(bad), bad)
        for good in ("spark-9c3e.local", "10.20.30.178", "lab-spark-2"):
            self.assertTrue(netscan.valid_host(good), good)
        for bad in ("root;id", "-l", "A", "a b", "", "x" * 40):
            self.assertFalse(netscan.valid_user(bad), bad)
        self.assertTrue(netscan.valid_user("sparkadmin"))

    def test_ssh_configuration_is_followed_through_includes(self):
        folder = Path(tempfile.mkdtemp(prefix="gw-ssh-"))
        self.addCleanup(shutil.rmtree, str(folder), True)
        inner = folder / "NVIDIA" / "Sync" / "config"
        inner.mkdir(parents=True)
        (inner / "ssh_config").write_text("Host spark-one\n  Hostname spark-1a2b.local\n  User me\nHost *.example bad;name\n  User x\n")
        (folder / "config").write_text('Include "%s"\nHost plain other\n  Port 2222\n' % (inner / "ssh_config"))
        hosts = netscan.ssh_config_hosts(str(folder / "config"))
        self.assertEqual([h["alias"] for h in hosts], ["spark-one", "plain", "other"])
        self.assertIn("/NVIDIA/Sync/", hosts[0]["file"].replace(os.sep, "/"))
        got = netscan.parse_ssh_g('user me\nhostname spark-1a2b.local\nport 22\nidentityfile ~/.ssh/a key\nuserknownhostsfile ~/.ssh/known_hosts ~/.ssh/known_hosts2\n')
        self.assertEqual((got["user"], got["hostname"], got["port"]), ("me", "spark-1a2b.local", "22"))
        self.assertEqual(len(got["userknownhostsfile"]), 2)
        self.assertTrue(got["identityfile"][0].endswith("/.ssh/a key"))


class SshCommandTests(unittest.TestCase):
    def test_every_call_pins_the_host_key_and_ignores_the_users_configuration(self):
        target = sshlink.Target("10.0.0.7", "me", 22, "/keys/with space/id", ["/home/me/.ssh/known hosts"], "spark-1a2b.local")
        args = sshlink.base_args(target)
        joined = " ".join(args)
        self.assertEqual(args[:3], ["ssh", "-F", "/dev/null"])
        self.assertIn("StrictHostKeyChecking=yes", joined)
        self.assertIn('UserKnownHostsFile="/home/me/.ssh/known hosts"', args)
        self.assertIn("HostKeyAlias=spark-1a2b.local", joined)
        self.assertIn("BatchMode=yes", joined)
        self.assertIn("IdentitiesOnly=yes", joined)
        self.assertNotIn("BatchMode=yes", " ".join(sshlink.base_args(target, batch=False)))
        self.assertIn("UserKnownHostsFile=/dev/null", sshlink.base_args(sshlink.Target("10.0.0.7", "me")), "nothing pinned: nothing is trusted")

    def test_failures_are_told_apart(self):
        self.assertEqual(sshlink.classify(255, "me@10.0.0.7: Permission denied (publickey,password)."), "auth")
        self.assertEqual(sshlink.classify(255, "Host key verification failed."), "hostkey")
        self.assertEqual(sshlink.classify(255, "@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @"), "hostkey")
        self.assertEqual(sshlink.classify(255, "ssh: connect to host 10.0.0.7 port 22: Connection refused"), "unreachable")
        self.assertEqual(sshlink.classify(255, "ssh: connect to host 10.0.0.7 port 22: Operation timed out"), "unreachable")
        self.assertEqual(sshlink.classify(1, "boom"), "remote")
        self.assertEqual(sshlink.start_session_name("~/adaptive-sovereign-ai-workforce"), "asaw-start")
        self.assertNotEqual(sshlink.start_session_name("~/elsewhere"), "asaw-start")


@unittest.skipIf(os.name != "posix", "needs a POSIX shell")
class PasswordHandOverTests(unittest.TestCase):
    """A stand-in for ssh that asks for the password the way OpenSSH does and records what it was given."""

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="gw-ssh-stub-"))
        self.addCleanup(shutil.rmtree, str(self.folder), True)
        self.path_before = os.environ.get("PATH", "")
        os.environ["PATH"] = str(self.folder) + os.pathsep + self.path_before
        self.addCleanup(os.environ.__setitem__, "PATH", self.path_before)
        os.environ["GW_TEST_CANARY"] = "must-not-reach-ssh"
        self.addCleanup(os.environ.pop, "GW_TEST_CANARY", None)

    def stub(self, body: str) -> None:
        script = self.folder / "ssh"
        script.write_text("#!/bin/bash\nOUT=%s\nprintf '%%s\\n' \"$@\" > \"$OUT/argv\"\nenv > \"$OUT/env\"\ncat > \"$OUT/stdin\"\n%s\n" % (self.folder, body))
        script.chmod(0o755)

    def test_the_password_reaches_ssh_through_the_helper_only(self):
        secret = "correct horse; $(battery) 'staple'"
        self.stub('answer=$("$SSH_ASKPASS" "password:")\nif [ "$answer" = "%s" ]; then echo key-installed; exit 0; fi\necho "Permission denied (publickey,password)." >&2\nexit 255'
                  % secret.replace('"', '\\"').replace("$", "\\$"))
        target = sshlink.Target("10.0.0.7", "me", 22, None, ["/tmp/known"], "gw-test")
        code, out, err, asked = sshlink.password_run(target, secret, sshlink.INSTALL_KEY, ["ssh-ed25519 AAAA test@gateway"])
        self.assertEqual((code, asked), (0, 1), err)
        self.assertIn("key-installed", out)
        argv = (self.folder / "argv").read_text()
        env = (self.folder / "env").read_text()
        self.assertNotIn(secret, argv)
        self.assertNotIn(secret, env)
        self.assertNotIn("must-not-reach-ssh", env, "ssh gets a small, known environment")
        self.assertIn("SSH_ASKPASS_REQUIRE=force", env)
        self.assertIn("PubkeyAuthentication=no", argv)
        self.assertIn("StrictHostKeyChecking=yes", argv)
        self.assertIn("ssh-ed25519 AAAA test@gateway", argv.replace("'", ""), "the public key travels as a quoted argument")
        self.assertEqual((self.folder / "stdin").read_text(), sshlink.INSTALL_KEY)
        helper_dir = [line.split("=", 1)[1] for line in env.splitlines() if line.startswith("ASAW_GATEWAY_ANSWER=")][0]
        self.assertFalse(os.path.exists(os.path.dirname(helper_dir)), "the helper and its pipe are removed afterwards")

    def test_a_wrong_password_and_a_spark_without_password_sign_in_are_told_apart(self):
        self.stub('answer=$("$SSH_ASKPASS" "password:")\necho "Permission denied (publickey,password)." >&2\nexit 255')
        target = sshlink.Target("10.0.0.7", "me", 22, None, ["/tmp/known"], "gw-test")
        code, out, err, asked = sshlink.password_run(target, "wrong", sshlink.INSTALL_KEY, ["key"])
        self.assertEqual((sshlink.classify(code, err), asked), ("auth", 1))
        self.stub('echo "me@10.0.0.7: Permission denied (publickey)." >&2\nexit 255')
        code, out, err, asked = sshlink.password_run(target, "any", sshlink.INSTALL_KEY, ["key"])
        self.assertEqual((sshlink.classify(code, err), asked), ("auth", 0))


@unittest.skipUnless(POSIX, "these run on a Spark, never on Windows")
class RemoteScriptTests(unittest.TestCase):
    """The scripts that run on a Spark, run here against a folder that looks like a deployment."""

    def setUp(self):
        self.dep = Path(tempfile.mkdtemp(prefix="gw-deploy-"))
        self.addCleanup(shutil.rmtree, str(self.dep), True)
        (self.dep / "scripts").mkdir()
        (self.dep / "scripts" / "start.sh").write_text("#!/bin/sh\n")
        (self.dep / "config").mkdir()
        (self.dep / "config" / "settings.yaml").write_text("inference:\n  port: 9999\napi:\n  host: 127.0.0.1\n  port: 59871   # unused\nother:\n  port: 1\n")

    def inspect(self, mode):
        done = subprocess.run([sys.executable, "-", str(self.dep), mode], input=sshlink.INSPECT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout.strip().splitlines()[-1])

    def test_facts_never_include_a_key_and_change_nothing(self):
        (self.dep / ".env").write_text("ASAW_API_TOKEN=%s\nASAW_APPROVER_TOKEN=%s\n" % (API_KEY, APPROVER_KEY))
        before = (self.dep / ".env").read_text()
        facts = self.inspect("facts")
        self.assertTrue(facts["deployment"] and facts["keys_present"])
        self.assertEqual(facts["api_port"], 59871)
        self.assertFalse(facts["api_running"])
        self.assertNotIn("keys", facts)
        self.assertNotIn(API_KEY, json.dumps(facts))
        self.assertEqual((self.dep / ".env").read_text(), before)

    def test_missing_keys_are_created_the_way_bootstrap_creates_them(self):
        self.assertFalse(self.inspect("facts")["keys_present"])
        self.assertFalse((self.dep / ".env").exists(), "looking does not create anything")
        got = self.inspect("keys")
        env = (self.dep / ".env").read_text().splitlines()
        self.assertEqual([line.split("=")[0] for line in env], ["ASAW_API_TOKEN", "ASAW_APPROVER_TOKEN", "ASAW_VLLM_API_KEY", "HF_TOKEN"])
        self.assertEqual(stat.S_IMODE(os.stat(str(self.dep / ".env")).st_mode), 0o600)
        self.assertEqual(sorted(got["generated"]), ["ASAW_API_TOKEN", "ASAW_APPROVER_TOKEN"])
        self.assertGreaterEqual(len(got["keys"]["api"]), 40)
        self.assertNotEqual(got["keys"]["api"], got["keys"]["approver"])
        self.assertEqual(self.inspect("keys")["keys"], got["keys"], "a second look reads the same keys and creates nothing")

    def test_placeholders_are_replaced_and_other_lines_kept(self):
        (self.dep / ".env").write_text("# local secrets\nASAW_API_TOKEN=change-me\nASAW_APPROVER_TOKEN=%s\nASAW_VLLM_API_KEY=keep-this\nHF_TOKEN=\n" % APPROVER_KEY)
        got = self.inspect("keys")
        text = (self.dep / ".env").read_text()
        self.assertEqual(got["generated"], ["ASAW_API_TOKEN"])
        self.assertEqual(got["keys"]["approver"], APPROVER_KEY)
        self.assertNotIn("change-me", text)
        for kept in ("# local secrets", "ASAW_VLLM_API_KEY=keep-this", "HF_TOKEN="):
            self.assertIn(kept, text)

    def test_no_deployment_no_keys(self):
        empty = tempfile.mkdtemp(prefix="gw-empty-")
        self.addCleanup(shutil.rmtree, empty, True)
        done = subprocess.run([sys.executable, "-", empty, "keys"], input=sshlink.INSPECT, stdout=subprocess.PIPE, text=True, timeout=60)
        facts = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertFalse(facts["deployment"])
        self.assertNotIn("keys", facts)
        self.assertFalse(os.path.exists(os.path.join(empty, ".env")))

    def test_progress_leaves_out_lines_about_keys(self):
        (self.dep / "var").mkdir()
        (self.dep / "var" / "start-latest.log").write_text("API started on 127.0.0.1:8700 (pid 1)\nmodel ready\nAPI token:  grep ASAW_API_TOKEN .env\n")
        done = subprocess.run([sys.executable, "-", str(self.dep), "59871"], input=sshlink.PROGRESS, stdout=subprocess.PIPE, text=True, timeout=60)
        info = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertEqual(info["last"], "model ready")
        self.assertTrue(info["finished"])
        self.assertFalse(info["api_running"] or info["failed"])


class ConfirmationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="gw-test-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        self.gw = core.Gateway(self.root, store.MemoryStore(), sleep=lambda s: None)

    def test_only_the_approver_requests_of_the_api_take_a_confirmation(self):
        for path in ("/api/models/stage", "/api/models/approve", "/api/models/activate", "/api/models/reject", "/api/rollback", "/api/approvals/12/decide",
                     "/api/assistant/commands/a0123456789ab/run", "/api/jobs/job-20261222-101010-abc123/delete", "/api/jobs/job-20261222-101010-abc123/desktop/allow",
                     "/api/assistant/conversations/c0123456789ab/full-control", "/api/assistant/screen/setup"):
            self.assertTrue(core.is_approver_route(path), path)
        for path in ("/api/models/check", "/api/jobs", "/api/approvals", "/api/approvals/12/decide/", "/api//rollback", "/api/models/activate/../x", "/api/approvals/x/decide",
                     "/api/assistant/commands/a0123456789ab/decline", "/api/assistant/messages", "/api/assistant/commands/a0123456789ab/run/x", "/api/jobs/job-20261222-101010-abc123", "/api/jobs/x/delete", "/api/deleted-jobs", "/api/jobs/job-20261222-101010-abc123/desktop/refuse", "/api/jobs/job-20261222-101010-abc123/desktop",
                     "/api/assistant/conversations/c0123456789ab/screen", "/api/assistant/conversations"):
            self.assertFalse(core.is_approver_route(path), path)
        self.assertIsNone(self.gw.issue_ticket("s", "POST", "/api/jobs", b"{}"))
        self.assertIsNone(self.gw.issue_ticket("s", "GET", "/api/rollback", b""))

    def test_a_confirmation_is_for_one_request_from_one_browser_once(self):
        body = b'{"model": "a/b"}'
        ticket = self.gw.issue_ticket("session-1", "POST", "/api/models/activate", body)
        self.assertFalse(self.gw.redeem_ticket(ticket, "session-2", "POST", "/api/models/activate", body), "another browser")
        self.assertFalse(self.gw.redeem_ticket(ticket, "session-1", "POST", "/api/models/activate", body), "spent by the failed try")
        for change in ({"path": "/api/models/approve"}, {"body": b'{"model": "c/d"}'}, {"session": "x"}):
            fresh = self.gw.issue_ticket("session-1", "POST", "/api/models/activate", body)
            args = {"session": "session-1", "path": "/api/models/activate", "body": body, **change}
            self.assertFalse(self.gw.redeem_ticket(fresh, args["session"], "POST", args["path"], args["body"]), change)
        good = self.gw.issue_ticket("session-1", "POST", "/api/models/activate", body)
        self.assertTrue(self.gw.redeem_ticket(good, "session-1", "POST", "/api/models/activate", body))
        self.assertFalse(self.gw.redeem_ticket(good, "session-1", "POST", "/api/models/activate", body), "once")
        self.assertFalse(self.gw.redeem_ticket("", "session-1", "POST", "/api/models/activate", body))

    def test_confirmations_and_launch_codes_expire(self):
        ticket = self.gw.issue_ticket("s", "POST", "/api/rollback", b"{}")
        code = self.gw.mint_launch_code()
        real = time.time
        try:
            core.time.time = lambda: real() + max(core.TICKET_TTL, core.LAUNCH_TTL) + 5
            self.assertFalse(self.gw.redeem_ticket(ticket, "s", "POST", "/api/rollback", b"{}"))
            self.assertFalse(self.gw.redeem_launch_code(code))
        finally:
            core.time.time = real
        code = self.gw.mint_launch_code()
        self.assertTrue(self.gw.redeem_launch_code(code))
        self.assertFalse(self.gw.redeem_launch_code(code), "a launcher link works once")
        self.assertFalse(self.gw.redeem_launch_code("guess"))

    def test_rate_limit(self):
        self.assertEqual([self.gw.allow("login", 3, 60) for _ in range(5)], [True, True, True, False, False])


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _FakeTunnel:
    made: list = []

    def __init__(self, target, remote_port):
        self.target, self.remote_port, self.local_port, self.error, self.up = target, remote_port, 45678, "", False
        type(self).made.append(self)

    def start(self, wait=10):
        self.up = True
        return True

    def alive(self):
        return self.up

    def connect(self, timeout):
        return http.client.HTTPConnection("127.0.0.1", self.local_port, timeout=timeout)

    def stop(self):
        self.up = False


class ConnectionTests(unittest.TestCase):
    """The connection state machine, with the network and ssh replaced by scripted stand-ins."""

    KEYS = {"ssh-ed25519": "QUJD"}

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="gw-test-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        self.secrets = store.MemoryStore()
        self.gw = core.Gateway(self.root, self.secrets, sleep=lambda s: None)
        self.gw.registry.put({"id": "sp-1", "name": "spark-test", "user": "me", "port": 22, "identity": "/keys/id", "known_hosts": ["/kh"],
                              "host_key_alias": "spark-test.local", "host_keys": self.KEYS, "hostnames": [], "addresses": {"10.0.0": "10.0.0.7"}, "origin": "gateway"})
        self.gw.sessions.create()
        self.net = [{"iface": "en0", "address": "10.0.0.2", "prefix": 24}]
        self.sweeps = []
        self.present = {"10.0.0.7"}                                # where the Spark answers
        self.facts = {"hostname": "spark-test", "user": "me", "dir": "/home/me/d", "deployment": True, "api_port": 8700,
                      "api_running": True, "keys_present": True, "product": "NVIDIA_DGX_Spark", "dgx": {}}
        self.remote_keys = {"api": API_KEY, "approver": APPROVER_KEY}
        self.auth_ok = True
        self.calls = []
        self.probe = [200]
        _FakeTunnel.made = []
        saved = {name: getattr(netscan, name) for name in ("local_networks", "arp_table", "mdns_names", "resolve", "keyscan", "open_ssh_hosts", "ssh_config_hosts", "ssh_banner")}
        saved_ssh = {name: getattr(sshlink, name) for name in ("run_remote", "Tunnel", "key_auth")}
        self.addCleanup(lambda: [setattr(netscan, k, v) for k, v in saved.items()])
        self.addCleanup(lambda: [setattr(sshlink, k, v) for k, v in saved_ssh.items()])
        netscan.local_networks = lambda: list(self.net)
        netscan.arp_table = lambda: {}
        netscan.mdns_names = lambda seconds=1.6: []
        netscan.resolve = lambda host, timeout=1.5: None
        netscan.ssh_config_hosts = lambda path=None, _depth=0: []
        netscan.ssh_banner = lambda host, port=22, timeout=1.5: "SSH-2.0-OpenSSH_9.6p1 Ubuntu-3ubuntu13"
        netscan.keyscan = lambda hosts, port=22, timeout=3: {h: dict(self.KEYS) for h in hosts if h in self.present}
        netscan.open_ssh_hosts = self._sweep
        sshlink.run_remote = self._remote
        sshlink.Tunnel = _FakeTunnel
        self.gw._probe_api = lambda: self.probe.pop(0) if len(self.probe) > 1 else self.probe[0]
        self.gw._legacy_hints = lambda nets: []

    def _sweep(self, hosts, port=22, timeout=1.0):
        hosts = list(hosts)
        self.sweeps.append(len(hosts))
        return [h for h in hosts if h in self.present]

    def _remote(self, target, script, argv=(), interpreter="python3 -", timeout=30):
        self.calls.append((target.address, list(argv), interpreter))
        if not self.auth_ok:
            return 255, "", "me@host: Permission denied (publickey,password)."
        if script is sshlink.INSPECT:
            out = dict(self.facts)
            if argv[1] == "keys":
                out["keys"] = dict(self.remote_keys)
                out["generated"] = []
            return 0, json.dumps(out) + "\n", ""
        if script is sshlink.START:
            self.facts["api_running"] = True
            return 0, "started\n", ""
        return 0, json.dumps({"api_running": self.facts["api_running"], "last": "API started", "finished": True, "failed": False}) + "\n", ""

    def wait(self, *states):
        for _ in range(400):
            if self.gw.conn["state"] in states:
                return self.gw.conn
            time.sleep(0.01)
        self.fail("state stayed %s" % self.gw.conn["state"])

    def test_a_known_spark_connects_without_any_question_and_its_keys_go_to_the_key_store(self):
        self.gw.connect("sp-1")
        conn = self.wait("connected", "error", "needs_login")
        self.assertEqual(conn["state"], "connected", conn)
        self.assertEqual(conn["spark"]["product"], "NVIDIA DGX Spark")
        self.assertEqual((self.secrets.get("sp-1/api"), self.secrets.get("sp-1/approver")), (API_KEY, APPROVER_KEY))
        self.assertEqual(self.gw.registry.last, "sp-1")
        self.assertEqual(_FakeTunnel.made[-1].remote_port, 8700)
        self.assertEqual(_FakeTunnel.made[-1].target.host_key_alias, "spark-test.local")
        self.assertNotIn(API_KEY, json.dumps(self.gw.public_state(True)))
        self.assertEqual(self.sweeps, [], "found where it was last seen: no address was probed")
        self.gw.disconnect()
        self.assertFalse(_FakeTunnel.made[-1].up)
        self.assertEqual(self.gw._tokens, {})
        # the next connection uses the stored keys: nothing is read from the Spark's key file again
        self.calls.clear()
        self.gw.connect("sp-1")
        self.wait("connected")
        self.assertEqual([c[1][1] for c in self.calls if c[2] == "python3 -"], ["facts"])

    def test_a_key_the_spark_no_longer_accepts_is_fetched_again_once(self):
        self.secrets.put("sp-1/api", "stale")
        self.secrets.put("sp-1/approver", "stale")
        self.probe = [401, 200]
        self.gw.connect("sp-1")
        self.assertEqual(self.wait("connected", "error")["state"], "connected")
        self.assertEqual(self.secrets.get("sp-1/api"), API_KEY)
        self.probe = [401]
        self.gw.connect("sp-1")
        conn = self.wait("error", "connected")
        self.assertEqual((conn["state"], conn["error"]["code"]), ("error", "key"))

    def test_a_refused_key_asks_for_a_sign_in_and_a_missing_deployment_is_an_error(self):
        self.auth_ok = False
        self.gw.connect("sp-1")
        conn = self.wait("needs_login", "error", "connected")
        self.assertEqual(conn["state"], "needs_login")
        self.assertEqual((conn["needs_login"]["username"], conn["needs_login"]["reason"]), ("me", "rejected"))
        self.assertTrue(conn["needs_login"]["fingerprint"].startswith("SHA256:"))
        with self.assertRaises(ValueError):
            self.gw.login("sp-1", "root; id", "x")
        self.auth_ok = True
        self.facts["deployment"] = False
        self.gw.connect("sp-1")
        conn = self.wait("error", "connected")
        self.assertEqual(conn["error"]["code"], "no_deployment")
        self.assertEqual(_FakeTunnel.made, [])

    def test_a_stopped_system_is_started_on_connect_but_not_behind_the_operators_back(self):
        self.facts["api_running"] = False
        self.gw.connect("sp-1")
        conn = self.wait("connected", "error")
        self.assertEqual((conn["state"], conn["started_system"]), ("connected", True))
        self.assertTrue(any(c[2].startswith("bash") for c in self.calls))
        # the link drops and the Spark comes back without its system: say so, do not start it
        self.facts["api_running"] = False
        self.calls.clear()
        gen = self.gw._gen
        self.gw._connect("sp-1", gen, True)
        self.assertEqual((self.gw.conn["state"], self.gw.conn["error"]["code"]), ("error", "stopped"))
        self.assertFalse(any(c[2].startswith("bash") for c in self.calls))

    def test_the_network_is_not_probed_unless_asked_or_the_spark_has_lived_there(self):
        self.present = set()                                        # the Spark is away
        self.gw.discover(wait=True)
        self.assertEqual(self.sweeps, [253], "a network it has been on: one look at every address")
        self.assertIn("not found", self.gw.scan["note"])
        self.gw.discover(wait=True)
        self.gw.discover(wait=True)
        self.assertEqual(self.sweeps, [253], "and not again for a while")
        self.net = [{"iface": "en0", "address": "172.20.5.9", "prefix": 16}]   # a network it has never been on
        self.gw.discover(wait=True)
        self.assertEqual(self.sweeps, [253], "nothing is probed there by itself")
        self.assertIn("Search again tries every address", self.gw.scan["note"])
        self.gw.discover(sweep=True, wait=True)
        self.assertEqual(self.sweeps, [253, 253], "only when the operator asks")
        self.assertEqual(self.gw.conn["state"], "idle")

    def test_a_spark_added_by_its_address_is_shown_by_its_own_name(self):
        self.gw.registry.update("sp-1", name="10.0.0.7")
        self.facts["hostname"] = "spark-1a2b"
        self.gw.connect("sp-1")
        conn = self.wait("connected", "error")
        self.assertEqual(conn["spark"]["name"], "spark-1a2b", "named by itself from the first connection on")
        sp = self.gw.registry.get("sp-1")
        self.assertEqual((sp["name"], sp["hostnames"]), ("spark-1a2b", ["spark-1a2b.local"]), "and looked for by that name too")
        self.assertEqual([c["name"] for c in self.gw.candidates()], ["spark-1a2b"])
        # one met before this version: renamed at the next search, without connecting
        self.gw.disconnect()
        self.gw.registry.update("sp-1", name="10.0.0.7", hostnames=[], hostname="spark-1a2b.lan")
        self.gw.discover(wait=True)
        self.assertEqual(self.gw.registry.get("sp-1")["name"], "spark-1a2b")
        # a name of its own, a useless host name or none: left as it is
        for name, hostname, shown in (("lab-spark", "spark-1a2b", "lab-spark"), ("10.0.0.7", "localhost", "10.0.0.7"),
                                      ("10.0.0.7", "10.0.0.7", "10.0.0.7"), ("10.0.0.7", "", "10.0.0.7")):
            self.gw.registry.update("sp-1", name=name, hostname=hostname)
            self.gw.discover(wait=True)
            self.assertEqual(self.gw.registry.get("sp-1")["name"], shown, (name, hostname))

    def test_a_lost_connection_is_not_chased_while_no_dashboard_is_open(self):
        self.present = set()
        slept = []
        self.gw._sleep = lambda s: (slept.append(s), setattr(self.gw, "_closing", len(slept) > 6))
        self.gw._page_seen = 0.0                                    # no page has asked for a long time
        with self.gw._lock:
            self.gw._gen += 1
            gen = self.gw._gen
        self.calls.clear()
        self.gw._connect("sp-1", gen, True)
        self.assertEqual(self.gw.conn["state"], "reconnecting")
        self.assertLessEqual(len(self.sweeps), 1, "one look when the link dropped, then it waits for a page")


class _Upstream(BaseHTTPRequestHandler):
    """Stands in for the Spark's API: checks the keys like the real one and records every request."""

    protocol_version = "HTTP/1.1"
    seen: list = []

    def log_message(self, *a):
        return

    def _answer(self, status, payload, extra=()):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Set-Cookie", "upstream=1")
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _handle(self):
        size = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(size).decode() if size else ""
        heads = {k.lower(): v for k, v in self.headers.items()}
        type(self).seen.append({"method": self.command, "path": self.path, "headers": heads, "body": body})
        if heads.get("authorization") != "Bearer " + API_KEY:
            return self._answer(401, {"detail": "missing or invalid API token"})
        if core.is_approver_route(self.path.split("?")[0]) and heads.get("x-approver-token") != APPROVER_KEY:
            return self._answer(403, {"detail": "this action needs the approver token (X-Approver-Token)"})
        return self._answer(200, {"ok": True, "path": self.path, "echo": body})

    do_GET = do_POST = _handle


class _Link:
    def __init__(self, port):
        self.local_port = port

    def alive(self):
        return True

    def connect(self, timeout):
        return http.client.HTTPConnection("127.0.0.1", self.local_port, timeout=timeout)

    def stop(self):
        pass


class OwnGatewayTests(unittest.TestCase):
    """Another person, or another program, can sit on the gateway's port. Neither gets the key, the browser or the port for good."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="gw-own-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        self.heard = []

    def serve(self, srv):
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv.server_address[1]

    def own(self, root=None):
        root = root or self.root
        gw = core.Gateway(root, store.MemoryStore(), sleep=lambda s: None)
        return self.serve(GatewayServer(0, gw, store.control_key(root)))

    def stranger(self, says, port=0, address="127.0.0.1"):
        heard = self.heard

        class Answers(BaseHTTPRequestHandler):
            def log_message(self, *a):
                return

            def do_GET(self):
                heard.append({k.lower(): v for k, v in self.headers.items()})
                data = json.dumps(says(self.headers)).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_POST = do_GET

        kind = type("Stranger", (ThreadingHTTPServer,), {"address_family": socket.AF_INET6 if ":" in address else socket.AF_INET})
        return self.serve(kind((address, port), Answers))

    def raw(self, port=0, says=b""):
        sock = socket.socket()
        self.addCleanup(sock.close)
        sock.bind(("127.0.0.1", port))
        sock.listen()

        def take():
            while True:
                try:
                    link = sock.accept()[0]
                except OSError:
                    return
                if says:
                    link.sendall(says)
                self.heard.append(link)                         # kept open: it is just silent then

        threading.Thread(target=take, daemon=True).start()
        self.addCleanup(lambda: [link.close() for link in self.heard if isinstance(link, socket.socket)])
        return sock.getsockname()[1]

    def test_only_ones_own_gateway_is_trusted(self):
        port, other = self.own(), self.root / "somebody else"
        other.mkdir()
        self.assertEqual(program._whose(self.root, port), "own")
        self.assertEqual(program._running(self.root, port), port)
        self.assertEqual(program._whose(other, port), "other", "the gateway of another person")
        self.assertIsNone(program._running(other, port))
        name = {"ok": True, "service": "asaw-gateway", "version": "9.9.9", "app": "9.9.9"}

        def relay(headers):
            return program._ask(port, "GET", "/healthz", {"X-ASAW-Ask": headers["X-ASAW-Ask"]}, 5)[1]

        for says in (lambda h: name, lambda h: dict(name, proof="x\u00fc"), lambda h: dict(name, proof=None), relay, lambda h: ["no", "gateway"]):
            sits = self.stranger(says)
            self.assertEqual(program._whose(self.root, sits), "other")
            self.assertIsNone(program._running(self.root, sits))
        self.assertGreaterEqual(len(self.heard), 10)
        self.assertFalse([h for h in self.heard if "x-asaw-control" in h or store.control_key(self.root) in str(h)], "the key was sent to none of them")
        self.assertEqual(program._whose(self.root, self.raw(says=b"SSH-2.0-OpenSSH_9.6\r\n")), "other")
        self.assertEqual(program._whose(self.root, free_port()), "")

    @unittest.skipIf(windows.NT, "there never was an older one on Windows")
    def test_an_older_gateway_is_known_by_its_process(self):
        port = self.stranger(lambda h: {"ok": True, "service": "asaw-gateway", "version": "1.1.0", "app": "1.1.0"})
        older = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "-m", "asaw.gateway", "serve"])
        self.addCleanup(older.wait)
        self.addCleanup(older.kill)
        for pid, at, who in ((older.pid, port, "own"), (older.pid, port + 1, "other"), (os.getpid(), port, "other"), (1, port, "other")):
            (self.root / "gateway.json").write_text(json.dumps({"pid": pid, "port": at}))
            self.assertEqual(program._whose(self.root, port), who, (pid, at))

    def test_a_port_that_is_somebody_elses_is_passed_over_for_good(self):
        usual = next(p for p in (free_port() for _ in range(50)) if not server.taken(p) and not server.taken(p + 1))
        with mock.patch.object(program, "DEFAULT_PORT", usual):
            self.assertEqual(program._port_for(self.root, None), usual)
            self.assertFalse((self.root / "port.json").exists())
            theirs = ThreadingHTTPServer(("127.0.0.1", usual), _Upstream)
            threading.Thread(target=theirs.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
            try:
                self.assertEqual(program._port_for(self.root, None), usual + 1)
                self.assertEqual(program._port_for(self.root, 1234), 1234, "a port that was asked for is not changed")
            finally:
                theirs.shutdown()
                theirs.server_close()
            self.assertEqual(program._port_for(self.root, None), usual + 1, "the browser keeps its address")
            self.assertEqual(program._port_for(self.root / "x", None), usual, "another person's choice is another one")

    def test_a_port_that_is_silent_is_not_passed_over(self):
        port = self.raw()
        with mock.patch.object(program, "DEFAULT_PORT", port):
            self.assertEqual(program._port_for(self.root, None), port, "it can be one's own gateway, very busy: a second one would do harm")

    @unittest.skipIf(server.taken(0) or not socket.has_ipv6, "no IPv6 here")
    def test_it_listens_on_both_addresses_or_on_none(self):
        gw = core.Gateway(self.root, store.MemoryStore(), sleep=lambda s: None)
        both = server.listen(0, gw, "x" * 40)
        self.assertEqual(len({one.port for one in both}), 1)
        for one in both:
            self.serve(one)
        port = both[0].port
        for address in ("127.0.0.1", "::1"):
            self.assertEqual(program._ask(port, "GET", "/healthz", {}, 5, address)[1]["service"], "asaw-gateway")
        self.assertTrue(server.taken(port))
        sits = self.stranger(lambda h: {}, address="::1")
        self.assertTrue(server.taken(sits))
        with self.assertRaises(OSError):
            server.listen(sits, gw, "x" * 40)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", sits))                      # it did not stay on the one that was free
        with mock.patch.object(program, "DEFAULT_PORT", sits):
            self.assertNotEqual(program._port_for(self.root, None), sits)
        real = GatewayServer.__init__

        def without(self, port, gw, control, address="127.0.0.1"):
            if address == "::1":
                raise OSError(errno.EADDRNOTAVAIL, "no IPv6 on this computer")
            real(self, port, gw, control, address)

        with mock.patch.object(GatewayServer, "__init__", without):
            alone = server.listen(0, gw, "x" * 40)
        self.assertEqual(len(alone), 1)
        alone[0].server_close()

    def test_keys_go_into_the_tunnel_itself_and_nowhere_else(self):
        port = self.raw()
        tunnel = sshlink.Tunnel(sshlink.Target("10.0.0.7", "me"), 8700)
        tunnel.local_port = port
        for process, good in ((mock.Mock(pid=os.getpid(), poll=lambda: None), True), (mock.Mock(pid=os.getpid(), poll=lambda: 255), False), (None, False),
                              (mock.Mock(pid=os.getppid(), poll=lambda: None), not windows.NT)):       # on Windows two programs can share a port
            tunnel.proc = process
            if good:
                tunnel.connect(5).close()
            else:
                with self.assertRaises(ConnectionError):
                    tunnel.connect(5)


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="gw-test-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        _Upstream.seen = []
        self.upstream = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
        self.gw = core.Gateway(self.root, store.MemoryStore(), sleep=lambda s: None)
        self.gw.scan["finished"] = time.time()                      # no look around the network from a unit test
        self.gw.releases.set_auto(False)                            # ...and no question to GitHub
        self.server = GatewayServer(0, self.gw, "control-secret")
        index = self.root / "index.html"
        index.write_text("<!doctype html><title>dashboard</title>")
        self.server.index = index
        for srv in (self.upstream, self.server):
            threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
        self.port = self.server.port
        self.connect()
        self.cookie = self.sign_in()

    def connect(self):
        with self.gw._lock:
            self.gw.conn.update(state="connected", spark={"id": "sp-1", "name": "spark-test"})
            self.gw._tunnel = _Link(self.upstream.server_address[1])
            self.gw._tokens = {"api": API_KEY, "approver": APPROVER_KEY}

    def call(self, method, path, body=None, headers=None, cookie=None, page=True, host=None):
        heads = {"Host": host or "localhost:%d" % self.port}
        if page:
            heads["X-ASAW-Gateway"] = "1"
        if cookie:
            heads["Cookie"] = "%s=%s" % (COOKIE, cookie)
        data = None
        if body is not None:
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            heads["Content-Type"] = "application/json"
        heads.update(headers or {})
        link = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        link.request(method, path, body=data, headers=heads)
        answer = link.getresponse()
        raw = answer.read()
        link.close()
        try:
            payload = json.loads(raw.decode())
        except ValueError:
            payload = raw.decode("utf-8", "replace")
        return answer.status, payload, dict(answer.getheaders())

    def sign_in(self):
        status, _, heads = self.call("POST", "/gateway/session/launch", {"code": self.gw.mint_launch_code()})
        self.assertEqual(status, 200)
        return heads["Set-Cookie"].split(";")[0].split("=", 1)[1]

    def test_sign_in_takes_a_one_time_code_and_gives_a_cookie_scripts_cannot_read(self):
        code = self.gw.mint_launch_code()
        status, _, heads = self.call("POST", "/gateway/session/launch", {"code": code})
        self.assertEqual(status, 200)
        cookie = heads["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertIn("Path=/", cookie)
        self.assertEqual(self.call("POST", "/gateway/session/launch", {"code": code})[0], 403, "the code works once")
        self.assertEqual(self.call("POST", "/gateway/session/launch", {"code": "guess"})[0], 403)
        self.assertEqual(self.call("POST", "/gateway/session/launch", b"not json")[0], 400)

    def test_without_a_session_nothing_is_shown_or_passed_on(self):
        status, state, _ = self.call("GET", "/gateway/state")
        self.assertEqual((status, state["session"]), (200, False))
        self.assertNotIn("sparks", state)
        self.assertNotIn("connection", state)
        self.assertEqual(self.call("GET", "/api/jobs")[0], 401)
        self.assertEqual(self.call("POST", "/gateway/connect", {"id": "sp-1"})[0], 401)
        self.assertEqual(self.call("POST", "/gateway/login", {"id": "sp-1", "username": "me", "password": "x"})[0], 401)
        self.assertEqual(self.call("GET", "/api/jobs", cookie="made-up")[0], 401)
        self.assertEqual(_Upstream.seen, [], "nothing reached the Spark")

    def test_requests_that_are_not_from_the_dashboard_page_are_refused(self):
        ok = self.call("GET", "/api/jobs", cookie=self.cookie)
        self.assertEqual(ok[0], 200)
        self.assertEqual(self.call("GET", "/api/jobs", cookie=self.cookie, page=False)[0], 403, "no dashboard header")
        self.assertEqual(self.call("GET", "/api/jobs", cookie=self.cookie, headers={"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.call("GET", "/api/jobs", cookie=self.cookie, headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.call("GET", "/api/jobs", cookie=self.cookie, headers={"Origin": "http://localhost:%d" % self.port, "Sec-Fetch-Site": "same-origin"})[0], 200)
        self.assertEqual(self.call("GET", "/api/jobs", cookie=self.cookie, host="evil.example:%d" % self.port)[0], 403, "a foreign name for this address")
        self.assertEqual(self.call("GET", "/", host="evil.example")[0], 403)
        self.assertEqual(self.call("PUT", "/api/jobs", cookie=self.cookie)[0], 405)
        # an oversized body is refused from its announced length, before any of it is read
        import socket
        with socket.create_connection(("127.0.0.1", self.port), 5) as sock:
            sock.sendall(("POST /gateway/discover HTTP/1.1\r\nHost: localhost:%d\r\nX-ASAW-Gateway: 1\r\nCookie: %s=%s\r\n"
                          "Content-Type: application/json\r\nContent-Length: 3000000\r\n\r\n" % (self.port, COOKIE, self.cookie)).encode())
            self.assertTrue(sock.recv(64).startswith(b"HTTP/1.1 413"))

    def test_an_uploaded_document_passes_whole_and_only_from_a_signed_in_page(self):
        import socket
        document = (b"line of an uploaded document\n" * 120000)[: 3 * 1024 * 1024]      # 3 MB: more than an ordinary request may carry
        path = "/api/uploads/up-20261209-101500-abc123/files?name=big%20ledger.csv"
        status, payload, _ = self.call("POST", path, document, cookie=self.cookie, headers={"Content-Type": "application/octet-stream"})
        self.assertEqual(status, 200)
        sent = _Upstream.seen[-1]
        self.assertEqual((sent["path"], len(sent["body"]), sent["headers"]["content-type"]), (path, len(document), "application/octet-stream"))
        self.assertEqual(sent["headers"]["authorization"], "Bearer " + API_KEY)
        self.assertNotIn("x-approver-token", sent["headers"])
        before = len(_Upstream.seen)

        def head_only(extra: str, length: int, where: str = path) -> bytes:
            # announce a body and send none of it: the answer has to come from the headers alone
            with socket.create_connection(("127.0.0.1", self.port), 5) as sock:
                sock.sendall(("POST %s HTTP/1.1\r\nHost: localhost:%d\r\n%sContent-Type: application/octet-stream\r\nContent-Length: %d\r\n\r\n"
                              % (where, self.port, extra, length)).encode())
                sock.settimeout(5)
                return sock.recv(64)

        page = "X-ASAW-Gateway: 1\r\n"
        self.assertTrue(head_only(page, 3000000).startswith(b"HTTP/1.1 401"), "not signed in: refused before the body is read")
        self.assertTrue(head_only("Cookie: %s=%s\r\n" % (COOKIE, self.cookie), 3000000).startswith(b"HTTP/1.1 403"), "not from the dashboard page")
        self.assertTrue(head_only(page + "Cookie: %s=%s\r\n" % (COOKIE, self.cookie), 70 * 1024 * 1024).startswith(b"HTTP/1.1 413"), "more than the gateway carries")
        # a part of a large file has the same allowance; its address is the file's with /parts
        from asaw.gateway import server as gateway_server
        for path, allowed in (("/api/uploads/up-20261209-101500-abc123/files/scan_1.pdf/parts", True), ("/api/uploads/up-20261209-101500-abc123/files", True),
                              ("/api/uploads/up-20261209-101500-abc123/files/scan_1.pdf", False), ("/api/uploads/up-20261209-101500-abc123/files/a/b/parts", False),
                              ("/api/uploads/up-20261209-101500-abc123/files/../parts", False), ("/api/jobs", False)):
            self.assertEqual(bool(gateway_server.UPLOAD_ROUTE.match(path)), allowed, path)
        # the larger allowance is for the upload address only
        signed_in = page + "Cookie: %s=%s\r\n" % (COOKIE, self.cookie)
        self.assertTrue(head_only(signed_in, 3000000, "/api/uploads/up-20261209-101500-abc123/discard").startswith(b"HTTP/1.1 413"))
        self.assertTrue(head_only(signed_in, 3000000, "/api/jobs").startswith(b"HTTP/1.1 413"))
        self.assertEqual(len(_Upstream.seen), before)

    def test_the_gateway_adds_the_keys_and_drops_what_the_browser_sent(self):
        status, payload, heads = self.call("POST", "/api/jobs?x=1", {"example": "demo"}, cookie=self.cookie,
                                           headers={"Authorization": "Bearer from-the-page", "X-Approver-Token": "from-the-page"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["path"], "/api/jobs?x=1")
        sent = _Upstream.seen[-1]["headers"]
        self.assertEqual(sent["authorization"], "Bearer " + API_KEY)
        self.assertNotIn("x-approver-token", sent, "an ordinary request never carries the approver key")
        self.assertNotIn("cookie", sent)
        self.assertNotIn("x-asaw-gateway", sent)
        self.assertNotIn("Set-Cookie", heads, "the Spark cannot set cookies on the gateway's origin")
        self.assertEqual(heads["Cache-Control"], "no-store")

    def test_an_approver_request_needs_a_confirmation_for_exactly_that_request(self):
        body = {"approve": True, "note": ""}
        raw = json.dumps(body)
        before = len(_Upstream.seen)
        status, payload, _ = self.call("POST", "/api/approvals/7/decide", body, cookie=self.cookie)
        self.assertEqual((status, payload["gateway"]), (403, "confirm"))
        self.assertEqual(len(_Upstream.seen), before, "an unconfirmed approver request never leaves this computer")

        def ticket(path="/api/approvals/7/decide", text=raw, cookie=None):
            st, got, _ = self.call("POST", "/gateway/confirm", {"method": "POST", "path": path, "body": text}, cookie=cookie or self.cookie)
            self.assertEqual(st, 200, got)
            return got["ticket"]

        status, payload, _ = self.call("POST", "/api/approvals/7/decide", raw.encode(), cookie=self.cookie, headers={"X-ASAW-Confirm": ticket()})
        self.assertEqual(status, 200)
        self.assertEqual(_Upstream.seen[-1]["headers"]["x-approver-token"], APPROVER_KEY)
        used = ticket()
        self.assertEqual(self.call("POST", "/api/approvals/7/decide", raw.encode(), cookie=self.cookie, headers={"X-ASAW-Confirm": used})[0], 200)
        self.assertEqual(self.call("POST", "/api/approvals/7/decide", raw.encode(), cookie=self.cookie, headers={"X-ASAW-Confirm": used})[0], 403, "once")
        self.assertEqual(self.call("POST", "/api/approvals/8/decide", raw.encode(), cookie=self.cookie, headers={"X-ASAW-Confirm": ticket()})[0], 403, "another approval")
        self.assertEqual(self.call("POST", "/api/approvals/7/decide", b'{"approve": false, "note": ""}', cookie=self.cookie, headers={"X-ASAW-Confirm": ticket()})[0], 403, "another decision")
        other = self.sign_in()
        self.assertEqual(self.call("POST", "/api/approvals/7/decide", raw.encode(), cookie=other, headers={"X-ASAW-Confirm": ticket()})[0], 403, "another browser")
        self.assertEqual(self.call("POST", "/gateway/confirm", {"method": "POST", "path": "/api/jobs", "body": "{}"}, cookie=self.cookie)[0], 400)

        # every approver request, passed on or refused, is on record with its browser and the answer
        mine = store.digest(self.cookie)[:8]
        events = [json.loads(line) for line in (self.root / "gateway.log").read_text().splitlines()]
        passed = [e for e in events if e["event"] == "approver_request"]
        refused = [e for e in events if e["event"] == "approver_refused"]
        self.assertEqual([(e["path"], e["browser"], e["answer"], e["approve"]) for e in passed],
                         [("/api/approvals/7/decide", mine, 200, True)] * 2)
        self.assertEqual(len(refused), 5)
        self.assertIn(store.digest(other)[:8], [e["browser"] for e in refused])
        self.assertTrue(any(e["event"] == "approver_confirmed" and e["browser"] == mine for e in events))
        listed = self.call("POST", "/gateway/control/status", None, headers={"X-ASAW-Control": "control-secret", "Content-Length": "0"}, page=False)[1]["browsers"]
        self.assertEqual(sorted(b["id"] for b in listed), sorted([mine, store.digest(other)[:8]]))
        text = (self.root / "gateway.log").read_text()
        for secret in (API_KEY, APPROVER_KEY, self.cookie, other):
            self.assertNotIn(secret, text)

    def test_no_answer_of_the_gateway_contains_a_key(self):
        self.gw.registry.put({"id": "sp-1", "name": "spark-test", "host_keys": {"ssh-ed25519": "QUJD"}, "addresses": {}})
        texts = []
        for method, path, body in (("GET", "/gateway/state", None), ("GET", "/healthz", None), ("GET", "/", None),
                                   ("POST", "/gateway/confirm", {"method": "POST", "path": "/api/rollback", "body": "{}"}),
                                   ("POST", "/gateway/discover", {}), ("GET", "/api/jobs", None)):
            status, payload, heads = self.call(method, path, body, cookie=self.cookie)
            texts.append(json.dumps(payload) + json.dumps(heads))
        status, payload, _ = self.call("POST", "/gateway/control/status", None, headers={"X-ASAW-Control": "control-secret", "Content-Length": "0"}, page=False)
        self.assertEqual(status, 200)
        texts.append(json.dumps(payload))
        log = (self.root / "gateway.log").read_text() if (self.root / "gateway.log").exists() else ""
        for text in texts + [log, (self.root / "registry.json").read_text(), (self.root / "sessions.json").read_text()]:
            self.assertNotIn(API_KEY, text)
            self.assertNotIn(APPROVER_KEY, text)
            self.assertNotIn(self.cookie, text if "Set-Cookie" not in text else "")

    def test_a_rejected_key_is_never_passed_on_as_a_sign_in_problem_of_the_browser(self):
        with self.gw._lock:
            self.gw._tokens = {"api": "stale", "approver": "stale"}
        status, payload, _ = self.call("GET", "/api/jobs", cookie=self.cookie)
        self.assertEqual((status, payload["gateway"]), (502, "key"), "the page stays signed in; the gateway says what is wrong")
        with self.gw._lock:
            self.gw.conn.update(state="reconnecting")
        status, payload, _ = self.call("GET", "/api/jobs", cookie=self.cookie)
        self.assertEqual((status, payload["gateway"]), (503, "reconnecting"))
        self.gw.disconnect()
        self.assertEqual(self.call("GET", "/api/jobs", cookie=self.cookie)[0], 503)

    def test_the_folder_and_the_installer_are_only_for_the_signed_in_page_and_refuse_in_plain_words(self):
        self.gw.registry.put({"id": "sp-2", "name": "spark-new", "user": "me", "port": 22, "host_keys": {"ssh-ed25519": "QUJD"}, "addresses": {}})
        for path, body in (("/gateway/install/plan", {"id": "sp-2"}), ("/gateway/install/start", {"id": "sp-2", "plan": "x"}), ("/gateway/install/stop", {})):
            self.assertEqual(self.call("POST", path, body)[0], 401, path)
            self.assertEqual(self.call("POST", path, body, cookie=self.cookie, page=False)[0], 403, path)
        status, state, _ = self.call("GET", "/gateway/state", cookie=self.cookie)
        self.assertEqual(state["gateway"]["features"], ["install", "remote_dir", "auto_setup", "restart", "update", "releases", "app_update", "tailscale"])
        self.assertIsNone(state["connection"]["install"])
        # a folder that is not a plain path is refused before anything is tried, in words a person can act on
        calls = []
        self.gw.connect = lambda spark_id: calls.append(spark_id)
        status, answer, _ = self.call("POST", "/gateway/connect", {"id": "sp-2", "path": "~/my folder; id"}, cookie=self.cookie)
        self.assertEqual(status, 400)
        self.assertIn("Enter a folder on the Spark such as ~/adaptive-sovereign-ai-workforce", answer["detail"])
        self.assertEqual(calls, [])
        self.assertEqual(self.call("POST", "/gateway/connect", {"id": "sp-2", "path": "/opt/ai-workforce"}, cookie=self.cookie)[0], 200)
        self.assertEqual((calls, self.gw.registry.get("sp-2")["remote_dir"]), (["sp-2"], "/opt/ai-workforce"))
        self.assertEqual(self.call("POST", "/gateway/connect", {"id": "sp-2", "path": ""}, cookie=self.cookie)[0], 200)
        self.assertIsNone(self.gw.registry.get("sp-2")["remote_dir"], "an empty folder means the default again")
        self.gw.registry.put({"id": "sp-1", "name": "spark-test", "user": "me", "port": 22, "host_keys": {}, "addresses": {}})
        status, answer, _ = self.call("POST", "/gateway/connect", {"id": "sp-1", "path": "~/elsewhere"}, cookie=self.cookie)
        self.assertEqual((status, answer["detail"]), (400, "The folder cannot be changed while the gateway is connected to this Spark or working on it."))
        self.assertIsNone(self.gw.registry.get("sp-1").get("remote_dir"))
        status, answer, _ = self.call("POST", "/gateway/install/plan", {"id": "sp-1"}, cookie=self.cookie)
        self.assertEqual((status, answer["detail"]), (400, "The gateway is connected to spark-test: the app is installed there."))
        status, answer, _ = self.call("POST", "/gateway/install/plan", {"id": "sp-unknown"}, cookie=self.cookie)
        self.assertEqual(status, 400)
        self.assertIn("not known to the gateway", answer["detail"])
        status, answer, _ = self.call("POST", "/gateway/install/start", {"id": "sp-2", "plan": "made-up"}, cookie=self.cookie)
        self.assertEqual((status, answer["detail"]), (400, "That list of steps is no longer current. Open the installation again to see it afresh."))
        self.assertEqual(self.call("POST", "/gateway/install/stop", {}, cookie=self.cookie)[1], {"ok": True, "stopped": False})
        self.assertEqual(self.gw.conn["state"], "connected", "none of this touched the connection that is up")

    def test_sign_out_and_the_launchers_side_door(self):
        self.assertEqual(self.call("POST", "/gateway/control/launch-code", None, headers={"Content-Length": "0"}, page=False)[0], 403)
        self.assertEqual(self.call("POST", "/gateway/control/launch-code", None, headers={"X-ASAW-Control": "guess", "Content-Length": "0"}, page=False)[0], 403)
        status, got, _ = self.call("POST", "/gateway/control/launch-code", None, headers={"X-ASAW-Control": "control-secret", "Content-Length": "0"}, page=False)
        self.assertEqual(status, 200)
        self.assertTrue(self.gw.redeem_launch_code(got["code"]))
        status, _, heads = self.call("POST", "/gateway/session/logout", {}, cookie=self.cookie)
        self.assertEqual(status, 200)
        self.assertIn("Max-Age=0", heads["Set-Cookie"])
        self.assertEqual(self.call("GET", "/api/jobs", cookie=self.cookie)[0], 401)
        self.assertFalse(self.call("GET", "/gateway/state", cookie=self.cookie)[1]["session"])

    def test_the_page_is_served_with_its_restrictions(self):
        status, text, heads = self.call("GET", "/", page=False)
        self.assertEqual(status, 200)
        self.assertIn("dashboard", text)
        self.assertIn("frame-ancestors 'none'", heads["Content-Security-Policy"])
        self.assertIn("connect-src 'self'", heads["Content-Security-Policy"])
        self.assertEqual(heads["X-Frame-Options"], "DENY")
        self.assertEqual(self.call("GET", "/anything-else", page=False)[0], 404)

    def test_sign_in_details_are_checked_before_anything_is_tried(self):
        with self.gw._lock:
            self.gw.conn.update(state="needs_login", needs_login={"id": "sp-1", "name": "spark-test", "address": "10.0.0.7"})
        for name in ("root; id", "-oProxyCommand=x", "", "A B"):
            status, payload, _ = self.call("POST", "/gateway/login", {"id": "sp-1", "username": name, "password": "x"}, cookie=self.cookie)
            self.assertEqual(status, 400, name)
        self.assertEqual(self.call("POST", "/gateway/login", {"id": "sp-9", "username": "me", "password": "x"}, cookie=self.cookie)[0], 400)
        self.assertEqual(self.call("POST", "/gateway/sparks/add", {"host": "-oProxyCommand=x"}, cookie=self.cookie)[0], 400)
        self.assertEqual(self.call("POST", "/gateway/connect", {"id": "nobody"}, cookie=self.cookie)[0], 404)


# ---------------------------------------------------------------------------- a Spark without the app
STUB_API_KEY = "api-key-made-by-the-stand-in-setup-0000000000"
STUB_APPROVER_KEY = "approver-key-made-by-the-stand-in-setup-00000"
STEP_TITLES = ["Python environment", "Local secrets (.env)", "Folders, database and synthetic data",
               "Sandbox image (small, official Docker library image)", "Baseline inference artifacts", "Registry", "Desktop shortcut"]

# A setup that prints the steps the real one prints and leaves what the real one leaves, without a
# network or Docker. Files in the home folder of the stand-in Spark make it fail or take its time.
STUB_BOOTSTRAP = """#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
printf '%s\n' "$*" > "$HOME/bootstrap-args"
echo "[1/7] Python environment"
mkdir -p .venv/bin
printf '#!/bin/sh\\n' > .venv/bin/ai-workforce
chmod +x .venv/bin/ai-workforce
echo "[2/7] Local secrets (.env)"
if [ ! -f .env ]; then
  umask 077
  printf 'ASAW_API_TOKEN=%s\\nASAW_APPROVER_TOKEN=%s\\nASAW_VLLM_API_KEY=not-shown\\nHF_TOKEN=\\n' '""" + STUB_API_KEY + """' '""" + STUB_APPROVER_KEY + """' > .env
fi
echo "[3/7] Folders, database and synthetic data"
mkdir -p var logs
echo "[4/7] Sandbox image (small, official Docker library image)"
if [ -f "$HOME/fail-at-4" ]; then
  echo "permission denied while trying to connect to the Docker daemon socket at unix:///var/run/docker.sock" >&2
  exit 3
fi
if [ -f "$HOME/slow" ]; then sleep 60; fi
printf '{"image": "python:3.12-slim", "digest": "sha256:0"}\\n' > var/sandbox_image.json
echo "[5/7] Baseline inference artifacts"
echo "      NOT downloaded. These need an explicit operator decision (about 37 GB)"
echo "[6/7] Registry"
echo "[7/7] Desktop shortcut"
echo
echo "Bootstrap complete. Next: scripts/doctor.sh, then scripts/start.sh"
"""

# What stands in for sudo on the made-up Spark. Its password is in the file "sudo-password" (none: it
# asks for none). It records what it was asked to run in "sudo-log", and makes the change come true.
STAND_IN_SUDO = """#!/bin/bash
mode=""
while [ $# -gt 0 ]; do
  case "$1" in -S) mode=S; shift ;; -n) mode=n; shift ;; -k) shift ;; -p) shift 2 ;; --) shift; break ;; *) break ;; esac
done
spark="$ASAW_TEST_SPARK"
if [ -f "$spark/not-admin" ]; then echo "tester is not in the sudoers file.  This incident will be reported." >&2; exit 1; fi
if [ "$mode" = S ]; then
  IFS= read -r given
  if [ -f "$spark/sudo-password" ] && [ "$given" != "$(cat "$spark/sudo-password")" ]; then echo "sudo: 1 incorrect password attempt" >&2; exit 1; fi
elif [ -f "$spark/sudo-password" ]; then
  echo "sudo: a password is required" >&2; exit 1
fi
printf '%s\n' "$*" >> "$spark/sudo-log"
case "$*" in
  *usermod*|*systemctl*) printf '#!/bin/sh\necho 27.0\n' > "$spark/bin/docker"; chmod +x "$spark/bin/docker" ;;
esac
case "$*" in
  *systemd-run*systemctl\\ reboot*) touch "$spark/rebooting" ;;
esac
case "$*" in
  *apt-get*install*tmux*) printf '#!/bin/sh\n' > "$spark/bin/tmux"; chmod +x "$spark/bin/tmux"; echo "Setting up tmux (3.4-1) ..." ;;
esac
exit 0
"""

# What stands in for ssh: it leaves the options aside and runs the command on this machine, with the
# home folder and the programs of a made-up Spark. A file named "down" makes it unreachable.
STAND_IN_SSH = """#!/bin/bash
args=("$@"); i=0; n=${#args[@]}
while [ $i -lt $n ]; do
  case "${args[$i]}" in
    -F|-o|-p|-l|-i|-L|-E|-S|-b|-c|-e|-J|-m|-O|-R|-W) i=$((i+2)) ;;
    -*) i=$((i+1)) ;;
    *) break ;;
  esac
done
dest="${args[$i]}"; i=$((i+1))
cmd="${args[*]:$i}"
if [ -f "$ASAW_TEST_SPARK/down" ]; then echo "ssh: connect to host $dest port 22: Connection timed out" >&2; exit 255; fi
export HOME="$ASAW_TEST_SPARK/home" USER=tester PATH="$ASAW_TEST_SPARK/bin:/usr/bin:/bin:/usr/sbin:/sbin"
cd "$HOME" || exit 255
exec bash -c "$cmd"
"""


def make_app_folder(root: Path) -> Path:
    """A folder that has what install.source_root() looks for, with the stand-in setup."""
    for name, text in (("pyproject.toml", '[project]\nname = "asaw"\nrequires-python = ">=3.8"\ndependencies = [\n  "fastapi>=0.115",\n]\n'),
                       ("README.md", "stand-in app\n"), ("config/settings.yaml", "api:\n  host: 127.0.0.1\n  port: 59872\n"),
                       ("scripts/bootstrap.sh", STUB_BOOTSTRAP), ("scripts/start.sh", "#!/bin/sh\necho started\n"),
                       ("src/asaw/api/app.py", "# stand-in\n"), ("src/asaw/__pycache__/app.cpython-312.pyc", "compiled"),
                       ("data/synthetic/a.txt", "example\n"), ("data/uploads/up-1/private.txt", "a document of one machine\n"),
                       (".env", "ASAW_API_TOKEN=%s\n" % API_KEY), ("var/asaw.sqlite", "db"), (".venv/bin/python", "x"), ("reports/host_inventory.md", "another Spark\n")):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    for script in ("scripts/bootstrap.sh", "scripts/start.sh"):
        os.chmod(str(root / script), 0o755)
    return root


class StandInSpark:
    """A made-up Spark on this machine: a home folder, a few programs, and an `ssh` that leads to it."""

    def __init__(self, case: unittest.TestCase) -> None:
        if not POSIX:
            case.skipTest("the stand-in Spark needs a POSIX shell; packaging/windows/check_spark.py goes this way on Windows, with a real one")
        self.root = Path(tempfile.mkdtemp(prefix="gw-spark-"))
        case.addCleanup(shutil.rmtree, str(self.root), True)
        self.home = self.root / "home"
        self.home.mkdir()
        tools = self.root / "bin"
        tools.mkdir()
        os.symlink(sys.executable, str(tools / "python3"))
        for name in ("docker", "tmux"):
            (tools / name).write_text("#!/bin/sh\necho 27.0\n")
            os.chmod(str(tools / name), 0o755)
        (tools / "sudo").write_text(STAND_IN_SUDO)
        os.chmod(str(tools / "sudo"), 0o755)
        front = self.root / "front"
        front.mkdir()
        (front / "ssh").write_text(STAND_IN_SSH)
        os.chmod(str(front / "ssh"), 0o755)
        before = {key: os.environ.get(key) for key in ("PATH", "ASAW_TEST_SPARK", "PYTHONDONTWRITEBYTECODE")}
        os.environ["PATH"] = str(front) + os.pathsep + (before["PATH"] or "")
        os.environ["ASAW_TEST_SPARK"] = str(self.root)
        if sys.pycache_prefix:                                       # Apple's Python keeps compiled code in ~/Library, here the made-up Spark's home
            os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
        case.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v) for k, v in before.items()])
        self.target = sshlink.Target("10.0.0.9", "tester", 22, None, ["/dev/null"], "spark-new")

    def run(self, script, argv, interpreter="python3 -"):
        code, out, err = sshlink.run_remote(self.target, script, argv, interpreter=interpreter, timeout=60)
        return code, (json.loads(out.strip().splitlines()[-1]) if code == 0 and out.strip().startswith("{") else out), err


class InstallerPartsTests(unittest.TestCase):
    """What an installation is made of, each part on its own: the folder, the files, the scripts that run on the Spark."""

    def setUp(self):
        self.spark = StandInSpark(self)
        self.app = make_app_folder(Path(tempfile.mkdtemp(prefix="gw-app-")))
        self.addCleanup(shutil.rmtree, str(self.app), True)

    def preflight(self, folder="~/adaptive-sovereign-ai-workforce"):
        code, facts, err = self.spark.run(sshlink.PREFLIGHT, [folder, "models--nvidia--none", "", "9"])   # port 9: no app answers there, wherever this runs
        self.assertEqual(code, 0, err)
        return facts

    def test_the_folder_of_the_app_is_a_plain_path_and_nothing_else(self):
        for text, want in (("~/adaptive-sovereign-ai-workforce", "~/adaptive-sovereign-ai-workforce"), ("apps/ai", "~/apps/ai"),
                           ("/opt/ai-workforce", "/opt/ai-workforce"), (" ~/a.b/c_d/ ", "~/a.b/c_d"), ("~//x//y", "~/x/y"),
                           ("~", None), ("/", None), ("/opt", None), ("~/../x", None), ("~/a b", None), ("~other/x", None),
                           ("~/x;rm -rf /", None), ("$(id)", None), ("-rf", None), ("~/x/./y", None), ("x" * 201, None), ("", None), (None, None)):
            self.assertEqual(sshlink.clean_remote_dir(text), want, repr(text))

    def test_what_is_copied_is_the_app_and_nothing_that_belongs_to_one_machine(self):
        names = [name for name, _path, _size, _mode in install.manifest(self.app)]
        self.assertEqual(sorted(names), ["README.md", "config/settings.yaml", "data/synthetic/a.txt", "pyproject.toml", "scripts/bootstrap.sh",
                                         "scripts/start.sh", "src/asaw/api/app.py"])
        modes = {name: mode for name, _path, _size, mode in install.manifest(self.app)}
        self.assertEqual((modes["scripts/bootstrap.sh"], modes["README.md"]), (0o755, 0o644))
        real = install.source_root()
        if real is not None:                                       # the project itself: keys, data and another machine's reports stay behind
            listed = [name for name, _path, _size, _mode in install.manifest(real)]
            self.assertIn("scripts/bootstrap.sh", listed)
            self.assertIn("src/asaw/gateway/install.py", listed)
            for name in listed:
                self.assertFalse(name == ".env" or name.startswith((".venv/", "var/", "logs/", "reports/", "data/uploads/")) or "__pycache__" in name, name)

    def test_every_step_of_the_real_setup_script_is_described_and_it_does_not_ask_for_sudo(self):
        real = install.source_root()
        if real is None:
            self.skipTest("the project folder is not next to the gateway here")
        facts = install.bootstrap_facts(real)
        self.assertEqual([step["title"] for step in facts["steps"]], STEP_TITLES)
        self.assertEqual(sorted(install.STEP_TEXT), sorted(STEP_TITLES), "a step of scripts/bootstrap.sh has no description, or a description has no step")
        self.assertFalse(facts["sudo"])
        self.assertEqual((facts["baseline"], facts["python"]), ("nvidia/Qwen3.8-27B-NVFP4", (3, 12)))
        self.assertIn("fastapi", facts["packages"])
        self.assertIn("pytest", facts["packages"])
        script = (real / "scripts" / "bootstrap.sh").read_text()
        self.assertIn("--approve-baseline-download", script)        # the large download stays behind a flag...
        self.assertIn("' --approve-baseline-download' if with_model else ''", sshlink.INSTALL_START)   # ...passed only when the person chose it

    def test_looking_at_the_spark_changes_nothing_and_tells_the_cases_apart(self):
        facts = self.preflight()
        self.assertEqual((facts["exists"], facts["writable"], facts["venv"], facts["docker_ok"], facts["tmux"]), (False, True, True, True, True))
        self.assertEqual(facts["dir"], str(self.spark.home / "adaptive-sovereign-ai-workforce"))
        self.assertEqual(facts["home"], str(self.spark.home))
        self.assertIsNone(facts["index"], "no address was given, so no request was sent")
        self.assertEqual(os.listdir(str(self.spark.home)), [], "nothing was created by looking")
        (self.spark.home / "photos").mkdir()
        (self.spark.home / "photos" / "a.jpg").write_text("x")
        other = self.preflight("~/photos")
        self.assertEqual((other["exists"], other["entries"], other["app_files"], other["marker"], other["sample"]), (True, 1, False, False, ["a.jpg"]))
        self.assertFalse(self.preflight("/proc/asaw/x")["writable"])
        (self.spark.root / "bin" / "docker").write_text("#!/bin/sh\necho 'Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?' >&2\nexit 1\n")
        stopped = self.preflight()                                   # Docker is there but does not answer: said with its own words
        self.assertEqual((stopped["docker"], stopped["docker_ok"]), (True, False))
        self.assertIn("Cannot connect to the Docker daemon", stopped["docker_note"])

    def plan(self, facts, folder="~/adaptive-sovereign-ai-workforce"):
        return install.build_plan(self.app, {"id": "sp-9", "name": "spark-new", "user": "tester"}, "10.0.0.9", folder, facts, "this computer's keychain")

    def test_the_plan_names_every_step_and_what_stands_in_the_way(self):
        plan = self.plan(self.preflight())
        self.assertEqual([step["id"] for step in plan["steps"]], ["copy"] + ["setup-%d" % n for n in range(1, 8)] + ["connect"])
        self.assertIn("7 files", plan["steps"][0]["detail"])
        self.assertIn(str(self.spark.home / "adaptive-sovereign-ai-workforce"), plan["steps"][0]["detail"])
        self.assertIn("pypi.org", plan["steps"][1]["detail"])
        self.assertIn("three new random keys", plan["steps"][2]["detail"])
        self.assertIn("Nothing is downloaded", plan["steps"][5]["detail"])
        self.assertEqual(plan["blockers"], [])
        self.assertTrue(all(check["ok"] for check in plan["checks"]))
        self.assertTrue(any("No model is downloaded" in line for line in plan["not_done"]))
        self.assertTrue(any("sudo" in line for line in plan["not_done"]))
        self.assertIn("rsync -a --relative", plan["commands"][0])
        self.assertTrue(plan["commands"][1].endswith("'cd ~/adaptive-sovereign-ai-workforce && scripts/bootstrap.sh'"))
        self.assertNotIn(API_KEY, json.dumps(plan))
        # what can stand in the way, each with what to do about it
        (self.spark.home / "photos").mkdir()
        (self.spark.home / "photos" / "a.jpg").write_text("x")
        taken = self.plan(self.preflight("~/photos"), "~/photos")
        self.assertEqual(len(taken["blockers"]), 1)
        self.assertIn("already holds other files (a.jpg)", taken["blockers"][0])
        (self.spark.root / "bin" / "docker").write_text("#!/bin/sh\necho 'permission denied while trying to connect to the Docker daemon socket' >&2\nexit 1\n")
        denied_facts = self.preflight()
        denied_facts.update(in_docker_group=False, admin=False)           # an account that is neither (the Spark running this test may differ)
        denied = self.plan(denied_facts)
        self.assertIn("sudo usermod -aG docker tester", denied["blockers"][0])
        self.assertIn("not in its docker group", denied["blockers"][0])
        facts = self.preflight()
        facts.update(python=[3, 6, 9], venv=False, free_bytes=10_000_000, index=False, index_note="URLError", tmux=False, docker=False, docker_ok=False, admin=False)
        poor = self.plan(facts)
        text = " ".join(poor["blockers"])
        for part in ("the app needs 3.8 or newer", "sudo apt install python3-venv", "needs about 2 GB", "Docker was not found on the Spark"):
            self.assertIn(part, text)
        facts.update(docker=True, docker_note="Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?")
        self.assertIn("Docker is installed on the Spark, but it is not running", " ".join(self.plan(facts)["blockers"]))
        notes = [check for check in poor["checks"] if not check["ok"] and not check["blocks"]]
        self.assertEqual(sorted(check["id"] for check in notes), ["internet", "tmux"], "these are said, but they do not stop the installation")
        # a setup script whose steps cannot be read is still named in the plan, never left out of it
        (self.app / "scripts" / "bootstrap.sh").write_text("#!/bin/sh\npip install .\n")
        bare = self.plan(self.preflight())
        self.assertEqual([step["id"] for step in bare["steps"]], ["copy", "setup-1", "connect"])
        self.assertIn("scripts/bootstrap.sh", bare["steps"][1]["title"])
        self.assertEqual([step["id"] for step in install.progress_steps(self.app)], ["copy", "setup-1", "connect"])

    def test_the_files_arrive_whole_and_never_land_among_other_files(self):
        ok, why = install.send(self.spark.target, self.app, "~/apps/ai")
        self.assertTrue(ok, why)
        dest = self.spark.home / "apps" / "ai"
        self.assertEqual((dest / "scripts" / "bootstrap.sh").read_text(), STUB_BOOTSTRAP)
        self.assertTrue(os.access(str(dest / "scripts" / "start.sh"), os.X_OK))
        self.assertFalse((dest / ".env").exists() or (dest / "var").exists() or (dest / ".venv").exists() or (dest / "reports").exists()
                         or (dest / "data" / "uploads").exists() or (dest / "src" / "asaw" / "__pycache__").exists())
        note = json.loads((dest / install.MARKER).read_text())
        self.assertEqual(note["files"], 7)
        self.assertTrue(install.send(self.spark.target, self.app, "~/apps/ai")[0], "a second copy over the first is fine")
        (self.spark.home / "photos").mkdir()
        (self.spark.home / "photos" / "a.jpg").write_text("x")
        ok, why = install.send(self.spark.target, self.app, "~/photos")
        self.assertEqual((ok, why), (False, "The folder already holds other files, so nothing was copied into it."))
        self.assertEqual(os.listdir(str(self.spark.home / "photos")), ["a.jpg"])
        (self.spark.home / "plain").write_text("a file")
        self.assertEqual(install.send(self.spark.target, self.app, "~/plain"), (False, "There is a file or a link of that name where the folder should be."))
        (self.spark.root / "down").write_text("")
        ok, why = install.send(self.spark.target, self.app, "~/elsewhere")
        self.assertFalse(ok)
        self.assertIn("timed out", why.lower())

    def follow(self, folder, until):
        for _ in range(300):
            code, info, err = self.spark.run(sshlink.INSTALL_PROGRESS, [folder])
            self.assertEqual(code, 0, err)
            if until(info):
                return info
            time.sleep(0.05)
        self.fail("the setup did not get there: %s" % info)

    def test_the_setup_runs_apart_from_the_connection_and_tells_how_far_it_is(self):
        folder = "~/adaptive-sovereign-ai-workforce"
        dest = self.spark.home / "adaptive-sovereign-ai-workforce"
        self.assertEqual(self.spark.run(sshlink.INSTALL_START, [folder])[1], {"started": False, "why": "no-folder"})
        self.assertTrue(install.send(self.spark.target, self.app, folder)[0])
        code, facts, _ = self.spark.run(sshlink.INSPECT, [folder, "facts"])
        self.assertEqual((facts["deployment"], facts["set_up"], facts["install_running"], facts["home"]), (True, False, False, str(self.spark.home)))
        self.assertFalse((dest / ".env").exists(), "looking at a folder that is not set up creates no keys")
        self.assertTrue(self.spark.run(sshlink.INSTALL_START, [folder])[1]["started"])
        info = self.follow(folder, lambda i: i["exit"] is not None)
        self.assertEqual((info["exit"], info["running"], info["step"]), (0, False, {"n": 7, "of": 7, "title": "Desktop shortcut"}))
        self.assertIn("Bootstrap complete. Next: scripts/doctor.sh, then scripts/start.sh", info["tail"])
        self.assertTrue(self.spark.run(sshlink.INSPECT, [folder, "facts"])[1]["set_up"])
        self.assertEqual(stat.S_IMODE(os.stat(str(dest / ".env")).st_mode), 0o600)
        # a setup that stops says where, with what it printed, and leaves the folder "not set up"
        os.remove(str(dest / "var" / "sandbox_image.json"))
        (self.spark.home / "fail-at-4").write_text("")
        self.assertTrue(self.spark.run(sshlink.INSTALL_START, [folder])[1]["started"])
        info = self.follow(folder, lambda i: i["exit"] is not None)
        self.assertEqual((info["exit"], info["step"]["n"], info["step"]["title"]), (3, 4, STEP_TITLES[3]))
        self.assertIn("permission denied while trying to connect to the Docker daemon socket at unix:///var/run/docker.sock", info["tail"])
        self.assertFalse(self.spark.run(sshlink.INSPECT, [folder, "facts"])[1]["set_up"])
        # one that is running is not started twice, and can be stopped as a whole
        os.remove(str(self.spark.home / "fail-at-4"))
        (self.spark.home / "slow").write_text("")
        self.assertTrue(self.spark.run(sshlink.INSTALL_START, [folder])[1]["started"])
        info = self.follow(folder, lambda i: i["step"] and i["step"]["n"] == 4)
        self.assertEqual((info["running"], info["exit"]), (True, None))
        self.assertEqual(self.spark.run(sshlink.INSTALL_START, [folder])[1]["why"], "already-running")
        self.assertTrue(self.spark.run(sshlink.INSPECT, [folder, "facts"])[1]["install_running"])
        self.assertEqual(self.spark.run(sshlink.INSTALL_STOP, [folder])[1], {"stopped": True})
        info = self.follow(folder, lambda i: not i["running"])
        self.assertIsNone(info["exit"])
        self.assertEqual(self.spark.run(sshlink.INSTALL_STOP, [folder])[1], {"stopped": False})

    def test_keys_never_show_in_the_output_that_is_passed_on(self):
        folder = "~/adaptive-sovereign-ai-workforce"
        dest = self.spark.home / "adaptive-sovereign-ai-workforce" / "var"
        dest.mkdir(parents=True)
        (dest / "install-latest.log").write_text("[2/6] Local secrets (.env)\nASAW_API_TOKEN=%s\n\x1b[31mred\x1b[0m line\rsecond\nHF_TOKEN = hf_secret\n" % API_KEY)
        (dest / "install-latest.exit").write_text("1\n")
        info = self.spark.run(sshlink.INSTALL_PROGRESS, [folder])[1]
        self.assertNotIn(API_KEY, json.dumps(info))
        self.assertNotIn("hf_secret", json.dumps(info))
        self.assertEqual(info["tail"], ["[2/6] Local secrets (.env)", "ASAW_API_TOKEN=(hidden)", "red line", "second", "HF_TOKEN = (hidden)"])
        self.assertEqual((info["exit"], info["step"]["n"]), (1, 2))


class InstallFlowTests(unittest.TestCase):
    """From "not installed" to "connected", through the gateway, against the stand-in Spark."""

    KEYS = {"ssh-ed25519": "QUJD"}

    def setUp(self):
        self.spark = StandInSpark(self)
        self.app = make_app_folder(Path(tempfile.mkdtemp(prefix="gw-app-")))
        self.addCleanup(shutil.rmtree, str(self.app), True)
        self.root = Path(tempfile.mkdtemp(prefix="gw-test-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        self.secrets = store.MemoryStore()
        self.gw = core.Gateway(self.root, self.secrets, sleep=lambda s: time.sleep(0.02))
        self.gw.registry.put({"id": "sp-9", "name": "spark-new", "user": "tester", "port": 22, "identity": None, "known_hosts": ["/dev/null"],
                              "host_key_alias": "spark-new", "host_keys": self.KEYS, "hostnames": [], "addresses": {"10.0.0": "10.0.0.9"}, "origin": "gateway"})
        self.gw.sessions.create()
        saved = {name: getattr(netscan, name) for name in ("local_networks", "arp_table", "mdns_names", "resolve", "keyscan", "open_ssh_hosts", "ssh_config_hosts", "ssh_banner")}
        self.addCleanup(lambda: [setattr(netscan, k, v) for k, v in saved.items()])
        netscan.local_networks = lambda: [{"iface": "en0", "address": "10.0.0.2", "prefix": 24}]
        netscan.arp_table = lambda: {}
        netscan.mdns_names = lambda seconds=1.6: []
        netscan.resolve = lambda host, timeout=1.5: None
        netscan.ssh_config_hosts = lambda path=None, _depth=0: []
        netscan.ssh_banner = lambda host, port=22, timeout=1.5: "SSH-2.0-OpenSSH_9.6p1 Ubuntu-3ubuntu13"
        netscan.keyscan = lambda hosts, port=22, timeout=3: {h: dict(self.KEYS) for h in hosts if h == "10.0.0.9"}
        netscan.open_ssh_hosts = lambda hosts, port=22, timeout=1.0: []
        for owner, name, value in ((sshlink, "Tunnel", _FakeTunnel), (install, "source_root", lambda: self.app), (install, "INDEX_URL", ""), (install, "API_PORT", 9)):
            before = getattr(owner, name)
            self.addCleanup(setattr, owner, name, before)
            setattr(owner, name, value)
        _FakeTunnel.made = []
        self.gw._probe_api = lambda: 200
        self.gw._legacy_hints = lambda nets: []
        self.started = []
        real_remote = sshlink.run_remote
        self.addCleanup(setattr, sshlink, "run_remote", real_remote)

        def remote(target, script, argv=(), interpreter="python3 -", timeout=30):
            if script is sshlink.START:                              # the stand-in Spark has no system to start: say it runs
                self.started.append(list(argv))
                return 0, "started\n", ""
            if script is sshlink.PROGRESS:
                return 0, json.dumps({"api_running": True, "last": "API started", "finished": True, "failed": False}) + "\n", ""
            return real_remote(target, script, argv, interpreter=interpreter, timeout=timeout)

        sshlink.run_remote = remote

    def wait(self, *states, tries=1500):
        for _ in range(tries):
            if self.gw.conn["state"] in states:
                return json.loads(json.dumps(self.gw.conn))
            time.sleep(0.01)
        self.fail("state stayed %s: %s" % (self.gw.conn["state"], self.gw.conn))

    def test_the_page_knows_how_the_dashboard_was_opened(self):
        """So that its hints name the app's menu or the launcher, whichever this person has."""
        self.assertEqual(self.gw.public_state(False)["gateway"]["opened_by"], "folder")
        with mock.patch.dict(os.environ, {"ASAW_GATEWAY_APP": "0.4.0"}):
            self.assertEqual(self.gw.public_state(False)["gateway"]["opened_by"], "app")

    def test_a_spark_without_the_app_says_where_it_looked_and_how_to_go_on(self):
        self.gw.connect("sp-9")
        conn = self.wait("error", "connected")
        home = str(self.spark.home)
        self.assertEqual(conn["error"]["code"], "no_deployment")
        self.assertEqual(conn["error"]["install"], {"path": "~/adaptive-sovereign-ai-workforce", "resolved": home + "/adaptive-sovereign-ai-workforce", "home": home,
                                                    "user": "tester", "default": True, "default_path": "~/adaptive-sovereign-ai-workforce", "available": True})
        message = conn["error"]["message"]
        self.assertIn("is not installed on spark-new", message)
        self.assertIn("Signing in as tester worked", message)
        self.assertIn(home + "/adaptive-sovereign-ai-workforce, the default folder in the home of that account", message)
        self.assertEqual(os.listdir(home), [], "nothing was created on the Spark by finding that out")
        self.assertEqual(_FakeTunnel.made, [])
        self.assertIn("install", self.gw.public_state(True)["gateway"]["features"])
        # the folder can be another one: it is remembered for this Spark and looked in next time
        with self.assertRaises(ValueError):
            self.gw.set_remote_dir("sp-9", "~/has space")
        self.assertEqual(self.gw.set_remote_dir("sp-9", "apps/ai"), "~/apps/ai")
        self.gw.connect("sp-9")
        conn = self.wait("error", "connected")
        self.assertEqual((conn["error"]["install"]["path"], conn["error"]["install"]["resolved"], conn["error"]["install"]["default"]), ("~/apps/ai", home + "/apps/ai", False))
        self.assertNotIn("default folder", conn["error"]["message"])
        self.assertEqual(self.gw.set_remote_dir("sp-9", ""), "~/adaptive-sovereign-ai-workforce")
        self.assertIsNone(self.gw.registry.get("sp-9")["remote_dir"])

    def test_nothing_is_installed_without_the_plan_that_was_shown(self):
        self.gw.connect("sp-9")
        self.wait("error")
        plan = self.gw.install_plan("sp-9")
        self.assertEqual(os.listdir(str(self.spark.home)), [], "making the plan changes nothing on the Spark")
        self.assertEqual((plan["path"], plan["files"], plan["blockers"]), ("~/adaptive-sovereign-ai-workforce", 7, []))
        self.assertEqual(self.gw.conn["state"], "error", "and nothing has started")
        for wrong in ("", "not-the-plan", plan["plan"] + "x"):
            with self.assertRaises(ValueError):
                self.gw.install_start("sp-9", wrong)
        with self.assertRaises(ValueError):
            self.gw.install_start("sp-other", plan["plan"])            # ...which also uses it up
        with self.assertRaises(ValueError):
            self.gw.install_start("sp-9", plan["plan"])
        stale = self.gw.install_plan("sp-9")
        for item in self.gw._plans.values():
            item["expires"] = time.time() - 1
        with self.assertRaises(ValueError):
            self.gw.install_start("sp-9", stale["plan"])
        (self.spark.root / "bin" / "docker").write_text("#!/bin/sh\necho 'permission denied while trying to connect to the docker API at unix:///var/run/docker.sock' >&2\nexit 1\n")
        blocked = self.gw.install_plan("sp-9")                        # a plan with something in the way cannot be started
        self.assertEqual(len(blocked["blockers"]), 1)
        with self.assertRaises(ValueError):
            self.gw.install_start("sp-9", blocked["plan"])
        self.assertEqual(os.listdir(str(self.spark.home)), [])
        with self.assertRaises(ValueError):
            self.gw.install_plan("sp-9", "~/not a folder")
        with self.assertRaises(ValueError):
            self.gw.install_plan("sp-unknown")

    def test_installing_copies_sets_up_and_connects_by_itself(self):
        self.gw.connect("sp-9")
        self.wait("error")
        seen = []
        plan = self.gw.install_plan("sp-9", "~/apps/ai")
        self.gw.install_start("sp-9", plan["plan"])
        self.assertEqual(self.gw.conn["state"], "installing")
        for _ in range(3000):
            conn = json.loads(json.dumps(self.gw.conn))
            if conn["state"] == "installing" and conn["install"]["current"] not in seen:
                seen.append(conn["install"]["current"])
            if conn["state"] in ("connected", "error"):
                break
            time.sleep(0.005)
        self.assertEqual(conn["state"], "connected", conn)
        self.assertEqual(seen[:2], ["check", "copy"])               # it looks again first; nothing needs administrator rights here
        self.assertTrue(set(seen) <= {"check", "copy"} | {"setup-%d" % n for n in range(1, 8)}, seen)
        dest = self.spark.home / "apps" / "ai"
        self.assertTrue((dest / ".venv" / "bin" / "ai-workforce").exists() and (dest / "var" / "sandbox_image.json").exists())
        self.assertEqual(self.gw.registry.get("sp-9")["remote_dir"], "~/apps/ai")
        self.assertEqual((self.secrets.get("sp-9/api"), self.secrets.get("sp-9/approver")), (STUB_API_KEY, STUB_APPROVER_KEY))
        self.assertEqual(self.started, [["~/apps/ai", sshlink.start_session_name("~/apps/ai")]], "the system was started in the folder it was installed in")
        self.assertTrue(conn["started_system"])
        self.assertIsNone(conn["install"])
        state = json.dumps(self.gw.public_state(True))
        self.assertNotIn(STUB_API_KEY, state)
        self.assertNotIn(STUB_APPROVER_KEY, state)
        log = (self.root / "gateway.log").read_text()
        for event in ("install_planned", "install_started", "install_finished", "connected"):
            self.assertIn('"event": "%s"' % event, log)
        self.assertNotIn(STUB_API_KEY, log)

    def test_a_setup_that_stops_shows_the_step_the_real_output_and_a_way_to_do_it_by_hand(self):
        (self.spark.home / "fail-at-4").write_text("")
        self.gw.connect("sp-9")
        self.wait("error")
        self.gw.install_start("sp-9", self.gw.install_plan("sp-9")["plan"])
        conn = self.wait("error", "connected")
        self.assertEqual(conn["error"]["code"], "install_failed", conn)
        got = conn["error"]["install"]
        self.assertEqual(got["failed"], {"id": "setup-4", "title": STEP_TITLES[3]})
        self.assertIn("permission denied while trying to connect to the Docker daemon socket at unix:///var/run/docker.sock", got["output"])
        self.assertIn("[4/7] " + STEP_TITLES[3], got["output"])
        self.assertIn("sudo usermod -aG docker tester", got["help"])
        self.assertEqual(got["commands"], ["ssh tester@10.0.0.9 'cd ~/adaptive-sovereign-ai-workforce && scripts/bootstrap.sh'"])
        self.assertEqual(got["log"], "~/adaptive-sovereign-ai-workforce/var/install-latest.log")
        self.assertIn('stopped at "%s"' % STEP_TITLES[3], conn["error"]["message"])
        self.assertIn("exit code 3", conn["error"]["message"])
        self.assertEqual(_FakeTunnel.made, [], "it did not try to connect")
        # "Try again" finds the files without a finished setup and says so
        self.gw.connect("sp-9")
        conn = self.wait("error", "connected")
        self.assertEqual(conn["error"]["code"], "not_set_up")
        self.assertIn("has not been run there or did not finish", conn["error"]["message"])
        self.assertEqual(self.secrets.get("sp-9/api"), None)
        # once the cause is gone, installing again goes through
        os.remove(str(self.spark.home / "fail-at-4"))
        plan = self.gw.install_plan("sp-9")
        self.assertTrue(plan["refresh"])
        self.assertIn("already holds the app's files", " ".join(check["text"] for check in plan["checks"]))
        self.gw.install_start("sp-9", plan["plan"])
        self.assertEqual(self.wait("connected", "error")["state"], "connected")

    def test_a_copy_that_cannot_land_stops_before_anything_runs(self):
        self.gw.connect("sp-9")
        self.wait("error")
        plan = self.gw.install_plan("sp-9", "~/photos")
        (self.spark.home / "photos").mkdir()                       # the folder fills up between the plan and the start
        (self.spark.home / "photos" / "a.jpg").write_text("x")
        self.gw.install_start("sp-9", plan["plan"])
        conn = self.wait("error", "connected")
        got = conn["error"]["install"]
        self.assertEqual(conn["error"]["code"], "install_blocked")    # the setup looks again before it changes anything
        self.assertIn("already holds other files (a.jpg)", " ".join(got["blockers"]))
        self.assertEqual(os.listdir(str(self.spark.home / "photos")), ["a.jpg"])
        # and if the folder fills up after that look, the copy itself refuses to land there
        ok, why = install.send(self.spark.target, self.app, "~/photos")
        self.assertEqual((ok, why), (False, "The folder already holds other files, so nothing was copied into it."))
        self.assertEqual(os.listdir(str(self.spark.home / "photos")), ["a.jpg"])
        commands = install.manual_commands(self.app, "tester", "10.0.0.9", "~/photos", "~/photos")
        self.assertTrue(commands["copy"].startswith("cd ") and "rsync -a --relative" in commands["copy"] and commands["copy"].endswith("tester@10.0.0.9:photos/"))

    def test_an_installation_can_be_stopped_and_one_that_was_left_running_is_picked_up_again(self):
        (self.spark.home / "slow").write_text("")
        self.gw.connect("sp-9")
        self.wait("error")
        self.gw.install_start("sp-9", self.gw.install_plan("sp-9")["plan"])
        for _ in range(2000):
            if (self.gw.conn.get("install") or {}).get("current") == "setup-4":
                break
            time.sleep(0.005)
        self.assertEqual(self.gw.conn["install"]["current"], "setup-4")
        with self.assertRaises(ValueError):
            self.gw.set_remote_dir("sp-9", "~/elsewhere")              # not while it is being installed
        folder = "~/adaptive-sovereign-ai-workforce"
        # the gateway goes away (a restart): the setup goes on, and the next connection shows it again
        with self.gw._lock:
            self.gw._gen += 1
            self.gw.conn = self.gw._blank(auto=False)
        self.assertTrue(self.spark.run(sshlink.INSPECT, [folder, "facts"])[1]["install_running"])
        self.gw.connect("sp-9")
        conn = self.wait("installing", "error", "connected")
        self.assertEqual(conn["state"], "installing")
        for _ in range(2000):                                         # and it is followed from where it is, not started again
            if (self.gw.conn.get("install") or {}).get("tail"):
                break
            time.sleep(0.005)
        self.assertEqual(self.gw.conn["install"]["current"], "setup-4")
        self.assertIn("[4/7] " + STEP_TITLES[3], self.gw.conn["install"]["tail"])
        self.assertEqual((self.gw.root / "gateway.log").read_text().count('"install_started"'), 1)
        self.assertTrue(self.gw.install_stop())
        self.assertEqual(self.gw.conn["state"], "idle")
        for _ in range(200):
            if not self.spark.run(sshlink.INSPECT, [folder, "facts"])[1]["install_running"]:
                break
            time.sleep(0.02)
        self.assertFalse(self.spark.run(sshlink.INSPECT, [folder, "facts"])[1]["install_running"])
        self.assertFalse(self.gw.install_stop(), "nothing is running any more")



DENIED_DOCKER = "#!/bin/sh\necho 'permission denied while trying to connect to the docker API at unix:///var/run/docker.sock' >&2\nexit 1\n"
LINUX_FACTS = {"docker_group": True, "in_docker_group": False, "admin": True, "sudo_tool": True, "apt": True, "systemctl": True}


class AutomaticSetupTests(unittest.TestCase):
    """Sign in, and everything else happens: the administrator step with the same password, the copy, the setup, the connection."""

    KEYS = {"ssh-ed25519": "QUJD"}
    PASSWORD = "spark pass; $(no) 'quotes'"

    def setUp(self):
        InstallFlowTests.setUp(self)                                   # the same stand-in Spark, gateway and network
        (self.spark.root / "sudo-password").write_text(self.PASSWORD)
        self.linux = dict(LINUX_FACTS)                                 # what this Mac cannot pretend to be: a Linux account and its groups
        real_preflight = self.gw._preflight

        def preflight(sp, address, remote_dir, root):
            facts = real_preflight(sp, address, remote_dir, root)
            facts.update(self.linux)
            facts["tmux"] = (self.spark.root / "bin" / "tmux").exists()   # a real tmux in /usr/bin (on a Spark) must not count
            return facts

        self.gw._preflight = preflight

    wait = InstallFlowTests.wait

    def follow(self):
        seen = []
        for _ in range(4000):
            conn = json.loads(json.dumps(self.gw.conn))
            current = (conn.get("install") or {}).get("current")
            if conn["state"] == "installing" and current not in seen:
                seen.append(current)
            if conn["state"] in ("connected", "error"):
                return conn, seen
            time.sleep(0.005)
        self.fail("still %s" % self.gw.conn["state"])

    def sudo_log(self):
        path = self.spark.root / "sudo-log"
        return path.read_text().splitlines() if path.exists() else []

    def assert_password_nowhere(self):
        self.assertNotIn(self.PASSWORD, (self.root / "gateway.log").read_text())
        self.assertNotIn(self.PASSWORD, json.dumps(self.gw.public_state(True)))
        self.assertNotIn(self.PASSWORD, json.dumps(self.gw.registry.get("sp-9")))
        for path in self.root.rglob("*"):
            if path.is_file():
                self.assertNotIn(self.PASSWORD.encode(), path.read_bytes(), path)

    def test_the_administrator_step_passes_the_password_to_sudo_on_its_input_only(self):
        (self.spark.root / "bin" / "tmux").unlink()
        code, out, err = sshlink.admin_run(self.spark.target, self.PASSWORD, ["docker-group", "pkg-tmux", "pkg-something-else"])
        info = json.loads(out.strip().splitlines()[-1])
        self.assertEqual((code, info["done"], info["failed"]), (0, ["docker-group", "packages"], None), err)
        self.assertEqual(self.sudo_log(), ["usermod -aG docker " + os.environ.get("USER", pwd_name()),
                                           "env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 -q -y install --no-install-recommends tmux"],
                         "only the fixed commands, and only the packages it knows")
        self.assertIn("Setting up tmux (3.4-1) ...", info["output"])
        self.assertNotIn(self.PASSWORD, out + err)
        self.assertNotIn(self.PASSWORD, sshlink.ADMIN)
        # a wrong password, and an account that is no administrator, are told apart
        code, out, err = sshlink.admin_run(self.spark.target, "wrong", ["docker-start"])
        info = json.loads(out.strip().splitlines()[-1])
        self.assertEqual(info["failed"]["action"], "docker-start")
        self.assertIn("sudo did not accept the password", install.failure_help("admin", info["output"], "tester"))
        code, out, err = sshlink.admin_run(self.spark.target, "", ["docker-start"])           # without a password sudo is not to ask
        self.assertIn("password is required", " ".join(json.loads(out.strip().splitlines()[-1])["output"]))
        (self.spark.root / "not-admin").write_text("")
        code, out, err = sshlink.admin_run(self.spark.target, self.PASSWORD, ["docker-start"])
        self.assertIn("is not an administrator", install.failure_help("admin", json.loads(out.strip().splitlines()[-1])["output"], "tester"))

    def test_what_sudo_can_fix_is_a_step_of_the_plan_and_not_a_blocker(self):
        facts = InstallerPartsTests.preflight(self)
        facts.update(self.linux, docker_ok=False, docker_note="permission denied while trying to connect to the Docker daemon socket", venv=False, tmux=False)
        plan = InstallerPartsTests.plan(self, facts)
        self.assertEqual(plan["blockers"], [])
        self.assertEqual(plan["admin"], ["docker-group", "pkg-python3-venv", "pkg-tmux"])
        self.assertEqual(plan["admin_commands"], ["sudo usermod -aG docker tester", "sudo apt-get install python3-venv tmux"])
        self.assertEqual(plan["steps"][0]["id"], "admin")
        self.assertIn("sudo usermod -aG docker tester", plan["steps"][0]["detail"])
        self.assertIn("not stored", plan["steps"][0]["detail"])
        self.assertTrue(any(line.startswith("Apart from the administrator step") for line in plan["not_done"]))
        # an account that is not an administrator: the same things are blockers, with the command for someone who is
        facts.update(admin=False)
        plan = InstallerPartsTests.plan(self, facts)
        self.assertEqual(plan["admin"], [])
        self.assertIn("not an administrator", " ".join(plan["blockers"]))
        self.assertIn("sudo usermod -aG docker tester", " ".join(plan["blockers"]))
        # Docker stopped: sudo starts it; an app already running from another folder: no second copy
        facts.update(admin=True, venv=True, tmux=True, docker_note="Cannot connect to the Docker daemon at unix:///var/run/docker.sock.", other_api=True)
        plan = InstallerPartsTests.plan(self, facts)
        self.assertEqual(plan["admin"], ["docker-start"])
        self.assertIn("already running on this Spark, from another folder", " ".join(plan["blockers"]))

    def test_the_model_is_downloaded_only_when_chosen_and_only_where_it_fits(self):
        facts = InstallerPartsTests.preflight(self)
        plain = InstallerPartsTests.plan(self, facts)
        self.assertFalse(plain["model"]["chosen"])
        self.assertIn("Nothing is downloaded", plain["steps"][5]["detail"])
        facts.update(free_bytes=100 * 1024 ** 3)
        chosen = install.build_plan(self.app, {"id": "sp-9", "name": "spark-new", "user": "tester"}, "10.0.0.9", "~/x", facts, "the keychain", model=True)
        self.assertTrue(chosen["model"]["chosen"])
        self.assertIn("about 37 GB", chosen["steps"][5]["detail"])
        self.assertIn("not approved or activated", chosen["steps"][5]["detail"])
        facts.update(free_bytes=20 * 1024 ** 3)
        small = install.build_plan(self.app, {"id": "sp-9", "name": "spark-new", "user": "tester"}, "10.0.0.9", "~/x", facts, "the keychain", model=True)
        self.assertIn("the model download needs about 45 GB", " ".join(small["blockers"]))
        facts.update(model_present=True)                                # already there: nothing to download, nothing to block
        there = install.build_plan(self.app, {"id": "sp-9", "name": "spark-new", "user": "tester"}, "10.0.0.9", "~/x", facts, "the keychain", model=True)
        self.assertEqual((there["model"]["chosen"], there["blockers"]), (False, []))

    def test_signing_in_to_a_spark_without_the_app_sets_it_up_and_connects(self):
        (self.spark.root / "bin" / "docker").write_text(DENIED_DOCKER)
        (self.spark.root / "bin" / "tmux").unlink()
        self.gw._ask_login(self.gw._gen, "sp-9", "spark-new", "10.0.0.9", self.KEYS, "tester", "first")
        self.gw.login("sp-9", "tester", self.PASSWORD, setup=True, model=True)
        conn, seen = self.follow()
        self.assertEqual(conn["state"], "connected", conn)
        self.assertEqual(seen[:4], ["check", "admin", "copy", "setup-1"], seen)
        self.assertEqual([line.split()[0] for line in self.sudo_log()], ["usermod", "env"])
        dest = self.spark.home / "adaptive-sovereign-ai-workforce"
        self.assertTrue((dest / ".venv" / "bin" / "ai-workforce").exists())
        self.assertEqual((self.spark.home / "bootstrap-args").read_text().strip(), "--approve-baseline-download")
        self.assertEqual(self.secrets.get("sp-9/api"), STUB_API_KEY)
        log = (self.root / "gateway.log").read_text()
        for event in ('"install_started"', '"after": "sign-in"', '"admin_done"', '"install_finished"', '"connected"'):
            self.assertIn(event, log)
        self.assert_password_nowhere()
        # signing in again to a Spark that has the app changes nothing there
        (self.spark.root / "sudo-log").unlink()
        self.gw._ask_login(self.gw._gen, "sp-9", "spark-new", "10.0.0.9", self.KEYS, "tester", "rejected")
        self.gw.login("sp-9", "tester", self.PASSWORD, setup=True)
        self.assertEqual(self.wait("connected", "error")["state"], "connected")
        self.assertEqual((self.root / "gateway.log").read_text().count('"install_started"'), 1, "not set up a second time")
        self.assertEqual(self.sudo_log(), [])
        self.assertEqual((self.spark.home / "bootstrap-args").read_text().strip(), "--approve-baseline-download", "and the setup did not run again")

    def test_without_the_choice_signing_in_only_says_the_app_is_missing(self):
        self.gw._ask_login(self.gw._gen, "sp-9", "spark-new", "10.0.0.9", self.KEYS, "tester", "first")
        self.gw.login("sp-9", "tester", self.PASSWORD)
        self.assertEqual(self.wait("error", "connected")["error"]["code"], "no_deployment")
        self.assertEqual(os.listdir(str(self.spark.home)), [])

    def test_the_set_up_button_of_a_known_spark_and_what_stops_it(self):
        (self.spark.root / "bin" / "docker").write_text(DENIED_DOCKER)
        self.gw.connect("sp-9")
        self.wait("error")
        with self.assertRaises(ValueError):
            self.gw.install_auto("sp-9", None, "two\nlines")
        # no password where one is needed: the administrator step stops with what sudo said and the commands to run by hand
        self.gw.install_auto("sp-9", None, "")
        conn, seen = self.follow()
        got = conn["error"]["install"]
        self.assertEqual((conn["error"]["code"], got["failed"]["id"]), ("install_failed", "admin"), conn)
        self.assertIn("sudo did not accept the password", got["help"])
        self.assertEqual(got["commands"][0], "ssh -t tester@10.0.0.9 'sudo usermod -aG docker tester'")
        self.assertEqual(os.listdir(str(self.spark.home)), [], "nothing was copied")
        # something sudo cannot fix: nothing is changed at all
        self.linux.update(admin=False)
        self.gw.install_auto("sp-9", None, self.PASSWORD)
        conn, seen = self.follow()
        self.assertEqual(conn["error"]["code"], "install_blocked")
        self.assertIn("not an administrator", " ".join(conn["error"]["install"]["blockers"]))
        self.assertEqual(self.sudo_log(), [])
        # with the password it goes all the way, into the folder typed on the screen
        self.linux.update(admin=True)
        self.gw.install_auto("sp-9", "~/apps/ai", self.PASSWORD)
        conn, seen = self.follow()
        self.assertEqual(conn["state"], "connected", conn)
        self.assertEqual(seen[:3], ["check", "admin", "copy"])
        self.assertTrue((self.spark.home / "apps" / "ai" / "var" / "sandbox_image.json").exists())
        self.assertEqual((self.spark.home / "bootstrap-args").read_text().strip(), "", "no model unless it was chosen")
        self.assertEqual(self.gw.registry.get("sp-9")["remote_dir"], "~/apps/ai")
        self.assert_password_nowhere()

    def test_a_plan_with_an_administrator_step_needs_the_password_to_start(self):
        (self.spark.root / "bin" / "docker").write_text(DENIED_DOCKER)
        self.gw.connect("sp-9")
        self.wait("error")
        plan = self.gw.install_plan("sp-9")
        self.assertEqual((plan["blockers"], plan["admin"]), ([], ["docker-group"]))
        with self.assertRaises(ValueError):
            self.gw.install_start("sp-9", plan["plan"])
        self.gw.install_start("sp-9", self.gw.install_plan("sp-9")["plan"], self.PASSWORD)
        conn, seen = self.follow()
        self.assertEqual(conn["state"], "connected", conn)
        self.assertIn("admin", seen)



class RestartTests(unittest.TestCase):
    """Restarting the connected Spark: sudo with the typed password, waiting for a new boot, starting the app again."""

    KEYS = {"ssh-ed25519": "QUJD"}
    PASSWORD = "spark pass; $(no) 'quotes'"

    def setUp(self):
        InstallFlowTests.setUp(self)
        (self.spark.root / "sudo-password").write_text(self.PASSWORD)
        self.gw.install_auto("sp-9", None)                             # a Spark with the app, connected
        self.assertEqual(self.wait("connected", "error")["state"], "connected")
        self.started.clear()
        self.boots = {"now": "boot-a", "down_for": 3}
        real = sshlink.boot_id
        self.addCleanup(setattr, sshlink, "boot_id", real)

        def boot_id(target, timeout=12):                               # the stand-in's clock of starts: a new id after "systemctl reboot"
            if (self.spark.root / "rebooting").exists():
                if self.boots["down_for"] > 0:
                    self.boots["down_for"] -= 1
                    return None
                (self.spark.root / "rebooting").unlink()
                self.boots["now"] = "boot-b"
            return self.boots["now"]

        sshlink.boot_id = boot_id
        self.system = {"jobs_running": 0, "background_tasks": {"benchmark": {"status": "finished"}}}
        self.gw._api_get = lambda path: dict(self.system) if path == "/api/system" else None

    wait = InstallFlowTests.wait

    def sudo_log(self):
        path = self.spark.root / "sudo-log"
        return path.read_text().splitlines() if path.exists() else []

    def test_a_wrong_password_changes_nothing_and_says_so(self):
        with self.assertRaises(ValueError) as said:
            self.gw.restart_start("not it")
        self.assertIn("did not accept that password", str(said.exception))
        self.assertEqual(self.gw.conn["state"], "connected", "the connection stays as it was")
        self.assertEqual(self.sudo_log(), [])
        (self.spark.root / "not-admin").write_text("")
        with self.assertRaises(ValueError) as said:
            self.gw.restart_start(self.PASSWORD)
        self.assertIn("is not an administrator", str(said.exception))
        with self.assertRaises(ValueError):
            self.gw.restart_start("two\nlines")

    def test_what_is_running_is_named_and_only_stopped_when_confirmed(self):
        self.system = {"jobs_running": 2, "background_tasks": {"discovery-scan": {"status": "running"}, "benchmark": {"status": "finished"}}}
        check = self.gw.restart_check()
        self.assertEqual(check["busy"], ["2 runs queued or running", 'the background task "discovery-scan"'])
        self.assertEqual(check["spark"]["name"], "spark-new")
        with self.assertRaises(ValueError) as said:
            self.gw.restart_start(self.PASSWORD)
        self.assertIn("would stop 2 runs queued or running", str(said.exception))
        self.assertEqual(self.sudo_log(), [])
        self.gw.restart_start(self.PASSWORD, force=True)
        self.assertEqual(self.wait("connected", "error")["state"], "connected")
        self.assertIn('"forced": true', (self.root / "gateway.log").read_text())

    def test_the_spark_restarts_and_the_app_is_started_again(self):
        self.gw.restart_start(self.PASSWORD)
        self.assertEqual(self.gw.conn["state"], "restarting")
        self.assertIsNone(self.gw._tunnel, "the old connection is let go")
        seen = []
        for _ in range(3000):
            conn = json.loads(json.dumps(self.gw.conn))
            if conn["state"] == "restarting" and conn["step"] not in seen:
                seen.append(conn["step"])
            if conn["state"] in ("connected", "error"):
                break
            time.sleep(0.005)
        self.assertEqual(conn["state"], "connected", conn)
        self.assertEqual(seen, ["down", "up", "start"][:len(seen)])
        self.assertEqual(self.boots["now"], "boot-b")
        log = self.sudo_log()
        self.assertEqual(log[0], "true")                               # the password is checked first...
        self.assertTrue(log[1].startswith("systemd-run --on-active=3 --unit=asaw-gateway-reboot-") and log[1].endswith("/bin/systemctl reboot"), log)
        self.assertEqual(len(self.started), 1, "the app was started again after the restart")
        text = (self.root / "gateway.log").read_text()
        for event in ("restart_requested", "restart_down", "restart_up", "connected"):
            self.assertIn('"event": "%s"' % event, text)
        self.assertNotIn(self.PASSWORD, text)
        self.assertNotIn(self.PASSWORD, json.dumps(self.gw.public_state(True)))
        with self.gw._lock:                                            # not connected: nothing to restart
            self.gw.conn["state"] = "idle"
        with self.assertRaises(ValueError):
            self.gw.restart_check()

    def test_a_spark_that_does_not_restart_is_reported(self):
        saved = core.RESTART_DOWN
        self.addCleanup(setattr, core, "RESTART_DOWN", saved)
        core.RESTART_DOWN = 0.3
        sshlink.boot_id = lambda target, timeout=12: "boot-a"           # it never goes down
        self.gw.restart_start(self.PASSWORD)
        conn = self.wait("error", "connected")
        self.assertEqual(conn["error"]["code"], "restart")
        self.assertIn("still running", conn["error"]["message"])
        self.assertIsNone(conn["restart"])


def pwd_name():
    import pwd
    return pwd.getpwuid(os.getuid()).pw_name


class ApproverRoutesMatchTheApi(unittest.TestCase):
    def test_the_gateways_list_is_the_apis_list(self):
        try:
            from asaw.api import app as api
        except Exception as exc:                                   # the API's own packages are only on the Spark
            self.skipTest("the API cannot be imported here: %s" % type(exc).__name__)

        def needs_approver(route):
            stack = list(route.dependant.dependencies)
            while stack:
                dep = stack.pop()
                if dep.call is api.require_approver:
                    return True
                stack.extend(dep.dependencies)
            return False

        checked = 0
        for route in api.app.routes:
            methods = getattr(route, "methods", None) or set()
            if "POST" not in methods or not hasattr(route, "dependant"):
                continue
            path = route.path.replace("{approval_id}", "7").replace("{job_id}", "job-20261222-101010-abc123") \
                .replace("{action_id}", "a0123456789ab").replace("{cid}", "c0123456789ab") \
                .replace("{key}", "video").replace("{action}", "add")
            self.assertEqual(core.is_approver_route(path), needs_approver(route), route.path)
            checked += 1
        self.assertGreaterEqual(checked, 12)


if __name__ == "__main__":
    unittest.main()
