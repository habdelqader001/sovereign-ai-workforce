"""The "Disconnect VPN" shortcut on the Spark's Desktop and the script it starts.

    PYTHONPATH=src python3 -m unittest tests.unit.test_disconnect_vpn

Runs scripts/disconnect_vpn.sh and scripts/desktop_shortcut.sh for real, in a scratch home, with made-up
tailscale, nmcli, ip, systemctl, wg-quick and sudo programs that only write down what they were asked.
Nothing here touches a network or this computer's own settings.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from asaw.gateway import tailnet                                 # noqa: E402

FAKES = {
    "tailscale": r"""#!/bin/bash
s="$FAKE"
case "$1" in
  status) printf '{"BackendState":"%s"}\n' "$(cat "$s/ts-state" 2>/dev/null || echo NeedsLogin)" ;;
  down) if [ "$AS_ROOT" = 1 ] || [ -f "$s/ts-operator" ]; then echo Stopped > "$s/ts-state"; echo "tailscale down root=${AS_ROOT:-0}" >> "$s/log"
        else echo "Access denied: prefs write access denied" >&2; exit 1; fi ;;
esac
""",
    "nmcli": r"""#!/bin/bash
s="$FAKE"
if [[ " $* " == *" show --active "* ]]; then cat "$s/nm-active" 2>/dev/null; exit 0; fi
if [ "$2" = down ]; then echo "nmcli down $4" >> "$s/log"; grep -v ":$4:" "$s/nm-active" > "$s/nm-x"; mv "$s/nm-x" "$s/nm-active"; fi
""",
    "ip": r"""#!/bin/bash
cat "$FAKE/wg-links" 2>/dev/null
""",
    "systemctl": r"""#!/bin/bash
s="$FAKE"
case "$1" in
  list-units) cat "$s/units" 2>/dev/null ;;
  stop) [ "$AS_ROOT" = 1 ] || exit 1; echo "systemctl stop $2" >> "$s/log" ;;
esac
""",
    "wg-quick": r"""#!/bin/bash
[ "$AS_ROOT" = 1 ] || exit 1
echo "wg-quick $*" >> "$FAKE/log"
""",
    "sudo": r"""#!/bin/bash
while [ $# -gt 0 ]; do case "$1" in -p) shift 2 ;; -*) shift ;; *) break ;; esac; done
echo "sudo $*" >> "$FAKE/sudo-log"
AS_ROOT=1 exec "$@"
""",
}
OWN_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOwnKeyOfThisPersonxxxxxxxxxxxxxxxxxxxxxxxx me@laptop"
TEAM_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITeamKeyForTestsOnlyxxxxxxxxxxxxxxxxxxx sim-team"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="asaw-vpn-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.home, self.fake, self.bin = self.tmp / "home", self.tmp / "fake", self.tmp / "bin"
        for d in (self.home, self.fake, self.bin):
            d.mkdir()
        for name, text in FAKES.items():
            (self.bin / name).write_text(text)
            os.chmod(str(self.bin / name), 0o755)
        python = shutil.which("python3", path="/usr/bin:/bin:/usr/local/bin") or sys.executable
        os.symlink(python, str(self.bin / "python3"))
        self.env = {"HOME": str(self.home), "FAKE": str(self.fake), "PATH": "%s:/usr/bin:/bin" % self.bin, "LANG": "C"}

    def put(self, name, text=""):
        (self.fake / name).write_text(text)

    def read(self, name):
        path = self.fake / name
        return path.read_text() if path.exists() else ""

    def disconnect(self):
        done = subprocess.run(["bash", str(ROOT / "scripts" / "disconnect_vpn.sh")], env=self.env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60)
        return done.returncode, done.stdout


class DisconnectTests(Base):
    def test_a_spark_without_a_vpn_is_left_alone(self):
        code, said = self.disconnect()
        self.assertEqual(code, 0, said)
        self.assertIn("not connected to any VPN. Nothing was changed.", said)
        self.assertEqual(self.read("sudo-log"), "")

    def test_every_kind_of_vpn_is_disconnected_and_said_so(self):
        self.put("ts-state", "Running")
        self.put("ts-operator")                                   # the dashboard made this account Tailscale's operator
        self.put("nm-active", "Office VPN:uuid-1:vpn:\nHome WG:uuid-2:wireguard:wg-home\nWi-Fi:uuid-3:802-11-wireless:wlan0\n")
        self.put("wg-links", "7: wg-home: <POINTOPOINT,NOARP,UP> mtu 1420\n8: wg0: <POINTOPOINT,NOARP,UP> mtu 1420\n")
        self.put("units", "openvpn-client@work.service loaded active running OpenVPN tunnel for work\n")
        (self.home / ".ssh").mkdir()
        (self.home / ".ssh" / "authorized_keys").write_text(OWN_KEY + "\n" + TEAM_KEY + "\n")
        note = self.home / ".config" / "sovereign-ai-workforce" / "temporary-ssh-keys"
        note.parent.mkdir(parents=True)
        note.write_text(TEAM_KEY.split()[1] + "\n")
        code, said = self.disconnect()
        self.assertEqual(code, 0, said)
        log = self.read("log")
        self.assertIn("tailscale down root=0", log, "the operator needs no password")
        self.assertIn("nmcli down uuid-1", log)
        self.assertIn("nmcli down uuid-2", log)
        self.assertNotIn("uuid-3", log, "the Wi-Fi stays")
        self.assertIn("wg-quick down wg0", log)
        self.assertNotIn("wg-quick down wg-home", log, "NetworkManager's own tunnel is not taken down twice")
        self.assertIn("systemctl stop openvpn-client@work.service", log)
        self.assertEqual((self.home / ".ssh" / "authorized_keys").read_text(), OWN_KEY + "\n", "only the noted key goes")
        for line in ("Done: removed the extra SSH key.", "Done: disconnected Tailscale.", "Done: disconnected Office VPN.",
                     "Done: disconnected the WireGuard tunnel wg0.", "Done: stopped openvpn-client@work.service.", "no new key is needed"):
            self.assertIn(line, said)
        self.assertNotIn("NOT done", said)

    def test_tailscale_asks_for_the_password_when_this_account_is_not_its_operator(self):
        self.put("ts-state", "Running")
        code, said = self.disconnect()
        self.assertEqual(code, 0, said)
        self.assertIn("sudo tailscale down", self.read("sudo-log"))
        self.assertIn("tailscale down root=1", self.read("log"))

    def test_what_could_not_be_done_is_named_and_the_script_fails(self):
        self.put("wg-links", "9: wg9: <POINTOPOINT,NOARP,UP> mtu 1420\n")
        (self.bin / "wg-quick").write_text("#!/bin/bash\nexit 1\n")
        code, said = self.disconnect()
        self.assertEqual(code, 1)
        self.assertIn("NOT done: the WireGuard tunnel wg9 is still up", said)

    def test_a_key_nobody_noted_and_a_note_that_is_no_key_change_nothing(self):
        (self.home / ".ssh").mkdir()
        keys = self.home / ".ssh" / "authorized_keys"
        keys.write_text(OWN_KEY + "\n" + TEAM_KEY + "\n")
        self.disconnect()
        self.assertEqual(keys.read_text(), OWN_KEY + "\n" + TEAM_KEY + "\n")
        note = self.home / ".config" / "sovereign-ai-workforce" / "temporary-ssh-keys"
        note.parent.mkdir(parents=True)
        note.write_text("ssh\n\n.*\n")
        self.disconnect()
        self.assertEqual(keys.read_text(), OWN_KEY + "\n" + TEAM_KEY + "\n")

    def test_the_script_and_the_dashboard_keep_the_note_in_the_same_place(self):
        script = (ROOT / "scripts" / "disconnect_vpn.sh").read_text()
        self.assertIn(".config/sovereign-ai-workforce/temporary-ssh-keys", script)
        self.assertIn('".config", "sovereign-ai-workforce", "temporary-ssh-keys"', tailnet.SCRIPT)


class ShortcutTests(Base):
    def make(self, *args, app=None):
        app = app or ROOT
        done = subprocess.run(["bash", str(app / "scripts" / "desktop_shortcut.sh")] + list(args), env=self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stdout)
        return done.stdout

    def copy_app(self, name):
        app = self.tmp / name
        (app / "scripts").mkdir(parents=True)
        for script in ("desktop_shortcut.sh", "disconnect_vpn.sh"):
            shutil.copy2(str(ROOT / "scripts" / script), str(app / "scripts" / script))
        return app

    def test_the_shortcut_starts_the_script_of_this_installation_in_a_terminal(self):
        app = self.copy_app("my app $dir")
        said = self.make(app=app)
        shortcut = self.home / "Desktop" / "disconnect-vpn.desktop"
        text = shortcut.read_text()
        self.assertIn("Name=Disconnect VPN\n", text)
        self.assertIn('Exec="%s/scripts/disconnect_vpn.sh"\n' % str(app).replace("$", "\\$"), text)
        self.assertIn("Terminal=true\n", text)
        self.assertTrue(os.access(str(shortcut), os.X_OK))
        self.assertIn("is on the Desktop", said)
        self.assertEqual([p.name for p in (self.home / "Desktop").iterdir()], ["disconnect-vpn.desktop"], "no leftovers")

    def test_once_means_once_and_a_file_of_the_persons_own_is_kept(self):
        app = self.copy_app("app")
        shortcut = self.home / "Desktop" / "disconnect-vpn.desktop"
        self.make("--once", app=app)
        shortcut.unlink()
        self.make("--once", app=app)
        self.assertFalse(shortcut.exists(), "deleted by the person: not put back at every start")
        self.make(app=app)
        self.assertTrue(shortcut.exists(), "installing again puts it back")
        shortcut.write_text("[Desktop Entry]\nName=Mine\n")
        said = self.make(app=app)
        self.assertEqual(shortcut.read_text(), "[Desktop Entry]\nName=Mine\n")
        self.assertIn("left unchanged", said)

    def test_installing_and_starting_make_it(self):
        bootstrap = (ROOT / "scripts" / "bootstrap.sh").read_text()
        self.assertIn('echo "[7/7] Desktop shortcut"\nscripts/desktop_shortcut.sh\n', bootstrap)
        self.assertIn("scripts/desktop_shortcut.sh --once", (ROOT / "scripts" / "start.sh").read_text())


if __name__ == "__main__":
    unittest.main()
