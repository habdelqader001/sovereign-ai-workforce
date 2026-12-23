"""Tailscale on the connected Spark, from Spark health: look, connect with an auth key, disconnect.

    PYTHONPATH=src python3 -m unittest tests.unit.test_gateway_tailscale

The Spark is the stand-in of test_gateway (an `ssh` that runs the gateway's real remote script in a
scratch home) with made-up `tailscale`, `systemctl`, `curl` and `sudo` programs. Nothing here
installs anything or touches a network.
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path

try:
    import pwd
except ImportError:                                               # Windows: the stand-in Spark needs a POSIX system
    pwd = None                                                    # type: ignore[assignment]

ROOT = Path(__file__).resolve().parents[2]
for path in (str(ROOT / "src"), str(ROOT)):
    if path not in sys.path:
        sys.path.insert(0, path)

from asaw.gateway import tailnet                                 # noqa: E402
from tests.unit import test_gateway as base                       # noqa: E402  (as a module: its tests are not collected again here)

TEAM_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITeamKeyForTestsOnlyxxxxxxxxxxxxxxxxxxx sim-team"
GOOD_KEY = "tskey-auth-kGood1CNTRL-secretPartThatMustNotLeak"
PASSWORD = "spark pass; $(no) 'quotes'"
ME = pwd.getpwuid(os.getuid()).pw_name if pwd else ""          # the stand-in Spark runs as whoever runs the tests

FAKE_TAILSCALE = r"""#!/bin/bash
s="$ASAW_TEST_SPARK"
state=$(cat "$s/ts-state" 2>/dev/null || echo NeedsLogin)
op=$(cat "$s/ts-operator" 2>/dev/null)
service=$(cat "$s/ts-service" 2>/dev/null || echo inactive)
may_write() { [ "$TS_ROOT" = 1 ] || [ "$op" = "$(id -un)" ]; }
case "$1" in
  version) echo "1.90.6"; echo "  tailscale commit: abc" ;;
  status)
    if [ "$service" != active ]; then echo "failed to connect to local tailscaled; it doesn't appear to be running" >&2; exit 1; fi
    if [ "$state" = Running ]; then
      printf '{"BackendState":"Running","Self":{"HostName":"spark-new","DNSName":"spark-new.tail1234.ts.net.","TailscaleIPs":["100.101.102.103","fd7a:115c:a1e0::1"],"Online":true},"CurrentTailnet":{"Name":"example.org"},"Health":[]}\n'
    else
      printf '{"BackendState":"%s","Self":{"HostName":"spark-new","TailscaleIPs":[]},"CurrentTailnet":null,"Health":null}\n' "$state"
    fi ;;
  debug) [ "$service" = active ] || exit 1; printf '{"OperatorUser":"%s"}\n' "$op" ;;
  up)
    may_write || { echo "Access denied: prefs write access denied" >&2; exit 1; }
    printf '%s\n' "$*" >> "$s/ts-up-log"
    key=""
    for a in "$@"; do
      case "$a" in
        --auth-key=file:*) f="${a#--auth-key=file:}"; key=$(cat "$f"); echo "$f" > "$s/ts-key-file" ;;
        --operator=*) newop="${a#--operator=}" ;;
      esac
    done
    if [ -f "$s/ts-non-default" ] && [[ " $* " != *" --reset "* ]]; then
      echo "Error: changing settings via 'tailscale up' requires mentioning all non-default flags." >&2; exit 1
    fi
    if [ -n "$key" ]; then
      [ "$key" = "$GOOD" ] || { echo "backend error: invalid key: API key does not exist" >&2; exit 1; }
    elif [ "$state" != Stopped ] && [ "$state" != Running ]; then
      echo "To authenticate, visit: https://login.tailscale.com/a/xyz" >&2; exit 1
    fi
    echo Running > "$s/ts-state"; echo "$newop" > "$s/ts-operator" ;;
  down) may_write || { echo "Access denied" >&2; exit 1; }; [ -f "$s/ts-down-ignored" ] || echo Stopped > "$s/ts-state" ;;
  logout) may_write || { echo "Access denied" >&2; exit 1; }; echo NeedsLogin > "$s/ts-state" ;;
  *) exit 2 ;;
esac
"""

FAKE_SYSTEMCTL = r"""#!/bin/bash
s="$ASAW_TEST_SPARK"
case "$1" in
  is-active) v=$(cat "$s/ts-service" 2>/dev/null || echo inactive); echo "$v"; [ "$v" = active ] ;;
  is-enabled) v=$(cat "$s/ts-enabled" 2>/dev/null || echo disabled); echo "$v"; [ "$v" = enabled ] ;;
  *) echo "Failed: Access denied" >&2; exit 1 ;;
esac
"""

# What a cut-off system update leaves: packages unpacked (iU) or waiting for triggers (it), next to installed ones.
FAKE_DPKG_QUERY = r"""#!/bin/bash
cat "$ASAW_TEST_SPARK/dpkg-status" 2>/dev/null || echo "ii |bash"
"""
UNFINISHED = "ii |bash\niU |containerd.io\niU |docker-ce\nit |initramfs-tools\niU |dbus\nrc |old-thing\n"

FAKE_CURL = r"""#!/bin/bash
out=""; url=""
while [ $# -gt 0 ]; do case "$1" in -o) out="$2"; shift 2 ;; --proto|--max-time) shift 2 ;; -*) shift ;; *) url="$1"; shift ;; esac; done
echo "$url" >> "$ASAW_TEST_SPARK/curl-log"
python3 -c 'import sys; open(sys.argv[1], "wb").write(b"\x99" + b"k" * 300)' "$out"
"""

# Checks the password like the stand-in of test_gateway, then does what the real command would do to the made-up Spark.
FAKE_SUDO = r"""#!/bin/bash
mode=""
while [ $# -gt 0 ]; do
  case "$1" in -S) mode=S; shift ;; -n) mode=n; shift ;; -k) shift ;; -p) shift 2 ;; --) shift; break ;; *) break ;; esac
done
s="$ASAW_TEST_SPARK"
if [ -f "$s/not-admin" ]; then echo "tester is not in the sudoers file.  This incident will be reported." >&2; exit 1; fi
if [ "$mode" = S ]; then
  IFS= read -r given
  if [ -f "$s/sudo-password" ] && [ "$given" != "$(cat "$s/sudo-password")" ]; then echo "sudo: 1 incorrect password attempt" >&2; exit 1; fi
elif [ -f "$s/sudo-password" ]; then
  echo "sudo: a password is required" >&2; exit 1
fi
printf '%s\n' "$*" >> "$s/sudo-log"
case "$1" in
  true) exit 0 ;;
  install) dest="${@: -1}"; cp "${@: -2:1}" "$s/root-$(basename "$dest")" ;;
  env) if [[ " $* " == *" dpkg "*" --configure -a "* ]]; then [ -f "$s/dpkg-stuck" ] || rm -f "$s/dpkg-status"; echo "Setting up docker-ce ..."; exit 0; fi
       [ -f "$s/dpkg-status" ] && { echo "E: dpkg was interrupted, you must manually run 'sudo dpkg --configure -a' to correct the problem."; exit 100; }
       [[ " $* " == *" install tailscale "* ]] && cp "$s/fake-tailscale" "$s/bin/tailscale" && chmod +x "$s/bin/tailscale" && echo "Setting up tailscale (1.90.6) ..." ;;
  apt-get) echo "Hit:1 https://pkgs.tailscale.com/stable/ubuntu noble InRelease" ;;
  systemctl)
    if [ "$2" = enable ]; then echo active > "$s/ts-service"; echo enabled > "$s/ts-enabled"; fi
    if [ "$2" = disable ]; then echo inactive > "$s/ts-service"; echo disabled > "$s/ts-enabled"; fi ;;
  tailscale) shift; TS_ROOT=1 exec "$s/bin/tailscale" "$@" ;;
esac
exit 0
"""


def furnish(spark: "base.StandInSpark", installed: bool) -> None:
    """Give the stand-in Spark the made-up programs; Tailscale itself only when `installed`."""
    root = spark.root
    for name, text in (("fake-tailscale", FAKE_TAILSCALE), ("bin/systemctl", FAKE_SYSTEMCTL), ("bin/curl", FAKE_CURL), ("bin/sudo", FAKE_SUDO), ("bin/dpkg-query", FAKE_DPKG_QUERY)):
        (root / name).write_text(text)
        os.chmod(str(root / name), 0o755)
    if installed:
        (root / "bin/tailscale").write_text(FAKE_TAILSCALE)
        os.chmod(str(root / "bin/tailscale"), 0o755)
    (root / "os-release").write_text('PRETTY_NAME="Ubuntu 24.04.3 LTS"\nID=ubuntu\nID_LIKE=debian\nVERSION_CODENAME=noble\nUBUNTU_CODENAME=noble\n')
    (root / "sudo-password").write_text(PASSWORD)
    os.environ["GOOD"] = GOOD_KEY


def point_at_stand_in(case: unittest.TestCase, spark: "base.StandInSpark") -> None:
    before = tailnet.SCRIPT
    case.addCleanup(setattr, tailnet, "SCRIPT", before)
    case.addCleanup(os.environ.pop, "GOOD", None)
    # only the stand-in's Tailscale counts: on a machine that has a real one, no test may reach it
    here = "os.access(%r, os.X_OK)" % str(spark.root / "bin" / "tailscale")
    tailnet.SCRIPT = before.replace('"/etc/os-release"', repr(str(spark.root / "os-release"))).replace('shutil.which("tailscale")', here)


@unittest.skipUnless(pwd, "the stand-in Spark needs a POSIX system")
class ScriptTests(unittest.TestCase):
    """The script that runs on the Spark, on its own."""

    def setUp(self):
        self.spark = base.StandInSpark(self)
        point_at_stand_in(self, self.spark)

    def file(self, name):
        path = self.spark.root / name
        return path.read_text() if path.exists() else ""

    def test_a_spark_without_tailscale_says_so_and_changes_nothing(self):
        furnish(self.spark, installed=False)
        answer, why = tailnet.remote(self.spark.target, "look", timeout=60)
        self.assertEqual(why, "")
        facts = tailnet.public(answer["facts"])
        self.assertEqual((facts["installed"], facts["state"], facts["needs_password"], facts["user"]), (False, None, True, ME))
        self.assertEqual(self.file("sudo-log"), "")

    def test_first_connect_installs_starts_and_joins_and_the_key_and_password_leave_no_trace(self):
        furnish(self.spark, installed=False)
        answer, why = tailnet.remote(self.spark.target, "up", password=PASSWORD, key=GOOD_KEY, timeout=120)
        self.assertIsNotNone(answer, why)
        self.assertIsNone(answer["failed"], answer)
        self.assertEqual(answer["done"], ["install", "service", "connect"])
        facts = answer["facts"]
        self.assertEqual((facts["state"], facts["tailnet"], facts["ips"][0], facts["operator"], facts["needs_password"]),
                         ("Running", "example.org", "100.101.102.103", ME, False))
        self.assertEqual(self.file("curl-log").strip(), "https://pkgs.tailscale.com/stable/ubuntu/noble.noarmor.gpg")
        self.assertEqual(self.file("root-tailscale.list"),
                         "deb [signed-by=/usr/share/keyrings/tailscale-archive-keyring.gpg] https://pkgs.tailscale.com/stable/ubuntu noble main\n")
        sudo = self.file("sudo-log")
        self.assertIn("systemctl enable --now tailscaled", sudo)
        self.assertIn("tailscale up --auth-key=file:", sudo)
        self.assertIn("--operator=" + ME, sudo)
        everything = json.dumps(answer) + sudo + self.file("ts-up-log") + self.file("curl-log")
        self.assertNotIn(GOOD_KEY, everything, "the key is in no command line and no answer")
        self.assertNotIn(PASSWORD, everything)
        self.assertFalse(Path(self.file("ts-key-file").strip()).exists(), "the key's file is gone after the command")
        leftovers = [p.name for p in Path(self.file("ts-key-file").strip()).parent.parent.glob("asaw-t*")]
        self.assertEqual(leftovers, [])

    def test_once_this_account_is_the_operator_connecting_and_disconnecting_need_no_password(self):
        furnish(self.spark, installed=True)
        for name, text in (("ts-service", "active"), ("ts-enabled", "enabled"), ("ts-operator", ME), ("ts-state", "NeedsLogin")):
            (self.spark.root / name).write_text(text)
        answer, _ = tailnet.remote(self.spark.target, "look", timeout=60)
        self.assertFalse(answer["facts"]["needs_password"])
        answer, _ = tailnet.remote(self.spark.target, "up", key=GOOD_KEY, timeout=60)
        self.assertEqual((answer["failed"], answer["done"], answer["facts"]["state"]), (None, ["connect"], "Running"))
        answer, _ = tailnet.remote(self.spark.target, "down", timeout=60)
        self.assertEqual((answer["done"], answer["facts"]["state"]), (["disconnect"], "Stopped"))
        answer, _ = tailnet.remote(self.spark.target, "up", timeout=60)              # reconnect: no key
        self.assertEqual((answer["failed"], answer["facts"]["state"]), (None, "Running"))
        answer, _ = tailnet.remote(self.spark.target, "down", ("logout",), timeout=60)
        self.assertEqual((answer["done"], answer["facts"]["state"]), (["logout"], "NeedsLogin"))
        self.assertEqual(self.file("sudo-log"), "", "sudo was never asked")

    def test_refusals_come_back_plainly(self):
        furnish(self.spark, installed=True)
        for name, text in (("ts-service", "active"), ("ts-enabled", "enabled"), ("ts-operator", ME)):
            (self.spark.root / name).write_text(text)
        answer, _ = tailnet.remote(self.spark.target, "up", key="tskey-auth-wrongWrongWrong", timeout=60)
        self.assertEqual(answer["failed"]["step"], "connect")
        self.assertIn("invalid key", answer["failed"]["text"])
        answer, _ = tailnet.remote(self.spark.target, "up", timeout=60)
        self.assertTrue(answer["failed"].get("needs_key"))
        (self.spark.root / "ts-operator").write_text("someone-else")
        answer, _ = tailnet.remote(self.spark.target, "up", key=GOOD_KEY, timeout=60)
        self.assertTrue(answer["failed"].get("needs_password"), answer)

    def test_settings_made_by_hand_are_reset_once_rather_than_failing(self):
        furnish(self.spark, installed=True)
        for name, text in (("ts-service", "active"), ("ts-enabled", "enabled"), ("ts-operator", ME), ("ts-non-default", "")):
            (self.spark.root / name).write_text(text)
        answer, _ = tailnet.remote(self.spark.target, "up", key=GOOD_KEY, timeout=60)
        self.assertIsNone(answer["failed"], answer)
        self.assertIn("--reset", self.file("ts-up-log").splitlines()[-1])

    def test_turning_it_off_stops_the_service_with_the_password(self):
        furnish(self.spark, installed=True)
        for name, text in (("ts-service", "active"), ("ts-enabled", "enabled"), ("ts-operator", ME), ("ts-state", "Running")):
            (self.spark.root / name).write_text(text)
        answer, _ = tailnet.remote(self.spark.target, "down", ("stop-service",), password=PASSWORD, timeout=60)
        self.assertEqual((answer["failed"], answer["done"]), (None, ["disconnect", "service"]))
        self.assertEqual((answer["facts"]["service"], answer["facts"]["enabled"]), ("inactive", "disabled"))
        self.assertIn("systemctl disable --now tailscaled", self.file("sudo-log"))


    def test_a_cut_off_system_update_is_named_and_finished_only_when_chosen(self):
        furnish(self.spark, installed=False)
        (self.spark.root / "dpkg-status").write_text(UNFINISHED)
        answer, _ = tailnet.remote(self.spark.target, "look", timeout=60)
        self.assertEqual(tailnet.public(answer["facts"])["unfinished"],
                         {"count": 4, "some": ["containerd.io", "docker-ce", "initramfs-tools", "dbus"], "docker": True, "kernel": False})
        answer, _ = tailnet.remote(self.spark.target, "up", password=PASSWORD, key=GOOD_KEY, timeout=60)
        self.assertEqual((answer["failed"]["step"], answer["failed"]["unfinished"], answer["done"]), ("unfinished", 4, []))
        self.assertEqual(self.file("sudo-log"), "", "not chosen: nothing was run as root")
        (self.spark.root / "dpkg-stuck").write_text("")
        answer, _ = tailnet.remote(self.spark.target, "up", ("finish-update",), password=PASSWORD, key=GOOD_KEY, timeout=60)
        self.assertEqual(answer["failed"]["step"], "finish", "said so when dpkg could not finish it")
        (self.spark.root / "dpkg-stuck").unlink()
        answer, _ = tailnet.remote(self.spark.target, "up", ("finish-update",), password=PASSWORD, key=GOOD_KEY, timeout=60)
        self.assertIsNone(answer["failed"], answer)
        self.assertEqual(answer["done"], ["update-finished", "install", "service", "connect"])
        self.assertIn("dpkg --force-confdef --force-confold --configure -a", self.file("sudo-log"))
        self.assertNotIn("unfinished", answer["facts"], "nothing is left unfinished, and Tailscale is installed")

    def test_a_half_installed_package_is_left_to_apt(self):
        # dpkg --configure -a cannot finish it; apt installs its newer version along with Tailscale
        furnish(self.spark, installed=False)
        (self.spark.root / "dpkg-status").write_text("ii |bash\niHR|firefox\n")
        answer, _ = tailnet.remote(self.spark.target, "look", timeout=60)
        self.assertIsNone(tailnet.public(answer["facts"])["unfinished"])
        (self.spark.root / "dpkg-status").unlink()
        answer, _ = tailnet.remote(self.spark.target, "up", password=PASSWORD, key=GOOD_KEY, timeout=60)
        self.assertEqual((answer["failed"], answer["done"]), (None, ["install", "service", "connect"]))

    def connected_with_operator(self):
        furnish(self.spark, installed=True)
        for name, text in (("ts-service", "active"), ("ts-enabled", "enabled"), ("ts-operator", ME), ("ts-state", "NeedsLogin")):
            (self.spark.root / name).write_text(text)

    def authorized(self):
        path = self.spark.home / ".ssh" / "authorized_keys"
        return path.read_text() if path.exists() else None

    def test_the_ssh_key_is_added_only_when_asked_once_and_every_disconnect_removes_only_it(self):
        self.connected_with_operator()
        (self.spark.home / ".ssh").mkdir(mode=0o700)
        own = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOwnKeyOfThisPersonxxxxxxxxxxxxxxxxxxxxxxxx me@laptop"
        (self.spark.home / ".ssh" / "authorized_keys").write_text(own)           # no newline at its end
        answer, _ = tailnet.remote(self.spark.target, "up", key=GOOD_KEY, timeout=60, access=TEAM_KEY)
        self.assertEqual((answer["done"], answer["facts"]["ssh_access"]), (["connect"], False))
        self.assertEqual(self.authorized(), own, "not asked for: not added")
        for _ in range(2):
            answer, _ = tailnet.remote(self.spark.target, "up", ("ssh-key",), timeout=60, access=TEAM_KEY)
            self.assertIsNone(answer["failed"], answer)
            self.assertTrue(answer["facts"]["ssh_access"])
        self.assertEqual(self.authorized(), own + "\n" + TEAM_KEY + "\n", "added once, on a line of its own")
        self.assertEqual(oct(os.stat(str(self.spark.home / ".ssh" / "authorized_keys")).st_mode & 0o777), "0o600")
        answer, _ = tailnet.remote(self.spark.target, "down", timeout=60, access=TEAM_KEY)
        self.assertEqual((answer["failed"], answer["done"], answer["facts"]["state"], answer["facts"]["ssh_access"]),
                         (None, ["ssh-key-removed", "disconnect"], "Stopped", False))
        self.assertEqual(self.authorized(), own + "\n", "the person's own key stays")
        tailnet.remote(self.spark.target, "up", ("ssh-key",), timeout=60, access=TEAM_KEY)
        answer, _ = tailnet.remote(self.spark.target, "down", ("logout", "stop-service"), password=PASSWORD, timeout=60, access=TEAM_KEY)
        self.assertEqual(answer["done"], ["ssh-key-removed", "logout", "service"])
        self.assertNotIn("sim-team", self.authorized())

    def test_the_key_is_not_added_when_joining_fails(self):
        self.connected_with_operator()
        answer, _ = tailnet.remote(self.spark.target, "up", ("ssh-key",), key="tskey-auth-wrongWrongWrong", timeout=60, access=TEAM_KEY)
        self.assertEqual(answer["failed"]["step"], "connect")
        self.assertIsNone(self.authorized())

    def test_a_disconnect_that_did_not_happen_is_not_reported_as_done_but_the_key_is_gone(self):
        self.connected_with_operator()
        tailnet.remote(self.spark.target, "up", ("ssh-key",), key=GOOD_KEY, timeout=60, access=TEAM_KEY)
        (self.spark.root / "ts-down-ignored").write_text("")
        answer, _ = tailnet.remote(self.spark.target, "down", timeout=60, access=TEAM_KEY)
        self.assertEqual(answer["failed"]["step"], "verify")
        self.assertEqual((answer["facts"]["state"], answer["facts"]["ssh_access"]), ("Running", False))


@unittest.skipUnless(pwd, "the stand-in Spark needs a POSIX system")
class GatewayTests(unittest.TestCase):
    """The gateway's side: checks before anything is sent, and words for what went wrong."""

    KEYS = base.InstallFlowTests.KEYS

    def setUp(self):
        base.InstallFlowTests.setUp(self)
        self.gw.install_auto("sp-9", None)                             # a Spark with the app, connected
        self.assertEqual(base.InstallFlowTests.wait(self, "connected", "error")["state"], "connected")
        point_at_stand_in(self, self.spark)
        furnish(self.spark, installed=False)

    wait = base.InstallFlowTests.wait

    def test_keys_that_are_not_tailscale_keys_are_refused_before_anything_runs(self):
        for bad in ("hello", "tskey-", "tskey-auth-a b c", "tskey-auth-x\n--reset", "tskey-auth-$(id)xxxxxx", "x" * 300):
            with self.assertRaises(ValueError):
                self.gw.tailscale_up(bad, PASSWORD)
        self.assertFalse((self.spark.root / "sudo-log").exists())
        self.assertEqual(tailnet.clean_key("  " + GOOD_KEY + "\n"), GOOD_KEY)

    def test_connect_then_status_then_a_wrong_password(self):
        self.assertEqual(self.gw.tailscale_status()["installed"], False)
        with self.assertRaises(ValueError) as said:
            self.gw.tailscale_up(GOOD_KEY, "not it")
        self.assertIn("did not accept that password", str(said.exception))
        with self.assertRaises(ValueError) as said:
            self.gw.tailscale_up(GOOD_KEY, "")
        self.assertIn("enter the password", str(said.exception))
        done = self.gw.tailscale_up(GOOD_KEY, PASSWORD)
        self.assertEqual((done["state"], done["done"], done["spark"]["name"]), ("Running", ["install", "service", "connect"], "spark-new"))
        self.assertEqual(self.gw.tailscale_status()["dns_name"], "spark-new.tail1234.ts.net")
        self.assertEqual((self.gw.tailscale_status()["ssh_access"], self.gw.tailscale_status()["ssh_key_name"]), (False, None))
        with self.assertRaises(ValueError) as said:
            self.gw.tailscale_up("", "", ssh_key=True)
        self.assertIn("No extra SSH key", str(said.exception))
        for bad in ("hello", TEAM_KEY + '"; import os', TEAM_KEY + "\n" + TEAM_KEY, 'command="x" ' + TEAM_KEY):
            (self.root / tailnet.ACCESS_FILE).write_text(bad)
            self.assertEqual(tailnet.access_key(self.root), "", bad)
        (self.root / tailnet.ACCESS_FILE).write_text(TEAM_KEY + "\n")
        self.assertEqual(self.gw.tailscale_status()["ssh_key_name"], "sim-team")
        self.assertTrue(self.gw.tailscale_up("", "", ssh_key=True)["ssh_access"], "a reconnect may add the key")
        left = self.gw.tailscale_down(logout=True)
        self.assertEqual((left["state"], left["ssh_access"], left["done"]), ("NeedsLogin", False, ["ssh-key-removed", "logout"]),
                         "leaving needs no password once this account is the operator, and takes the key away")
        log = (self.root / "gateway.log").read_text()
        self.assertNotIn(GOOD_KEY, log)
        self.assertNotIn(PASSWORD, log)
        self.assertIn("tailscale_up", log)

    def test_a_cut_off_system_update_is_explained_and_can_be_finished_from_here(self):
        (self.spark.root / "dpkg-status").write_text(UNFINISHED)
        self.assertEqual(self.gw.tailscale_status()["unfinished"]["count"], 4)
        with self.assertRaises(ValueError) as said:
            self.gw.tailscale_up(GOOD_KEY, PASSWORD)
        self.assertIn("system update that was cut off: 4 packages", str(said.exception))
        self.assertIn("sudo dpkg --configure -a", str(said.exception))
        done = self.gw.tailscale_up(GOOD_KEY, PASSWORD, finish_update=True)
        self.assertEqual((done["state"], done["done"][0]), ("Running", "update-finished"))
        self.assertIn("finish_update", (self.root / "gateway.log").read_text())

    def test_a_package_apt_cannot_reinstall_is_named_with_the_way_out(self):
        answer = {"failed": {"step": "install", "code": 100, "text": "E: The package firefox needs to be reinstalled, but I can't find an archive for it."}, "done": []}
        with self.assertRaises(ValueError) as said:
            self.gw._tailscale_answer("up", "sp-9", {"name": "spark-1a2b"}, answer, "", PASSWORD, GOOD_KEY)
        self.assertIn("left firefox half-installed", str(said.exception))
        self.assertIn("sudo dpkg --remove --force-remove-reinstreq firefox", str(said.exception))

    def test_a_refused_key_is_named_as_such(self):
        with self.assertRaises(ValueError) as said:
            self.gw.tailscale_up("tskey-auth-usedUpAlready123", PASSWORD)
        self.assertIn("refused the auth key", str(said.exception))
        self.assertNotIn("usedUpAlready", str(said.exception))


if __name__ == "__main__":
    unittest.main()
