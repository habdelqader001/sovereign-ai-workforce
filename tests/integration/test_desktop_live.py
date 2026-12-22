"""A real desktop, attacked from the inside. Needs Docker and the desktop image; no model."""
from __future__ import annotations

import json
import subprocess
import time

import httpx
import pytest

from asaw.desktop.box import Desktop, option

pytestmark = pytest.mark.skipif(subprocess.run(["docker", "image", "inspect", str(option("image", "asaw-desktop:1"))], capture_output=True).returncode != 0, reason="the desktop image is not built")

PROBE = r"""
import json, os, socket
r = {}
def reach(name, where, family=socket.AF_INET):
    s = socket.socket(family); s.settimeout(2)
    try: s.connect(where); r[name] = "REACHED"
    except Exception as e: r[name] = "blocked"
for name, where in {"internet": ("1.1.1.1", 443), "host bridge": ("172.17.0.1", 22), "lan": ("192.168.1.1", 80), "host api": ("127.0.0.1", 8700), "metadata": ("169.254.169.254", 80)}.items(): reach(name, where)
try: socket.getaddrinfo("example.com", 443); r["dns"] = "REACHED"
except Exception: r["dns"] = "blocked"
r["interfaces"] = sorted(os.listdir("/sys/class/net"))
for name, path in {"docker socket": "/var/run/docker.sock", "home": "/home/", "shadow": "/etc/shadow", "gpu": "/dev/nvidia0"}.items():
    try: r[name] = os.listdir(path) if os.path.isdir(path) else ("READ" if open(path).read(1) is not None else "")
    except Exception as e: r[name] = type(e).__name__
for name, path in {"documents": "/data/x", "system": "/usr/x", "keys": "/run/desktop/x"}.items():
    try: open(path, "w").write("x"); r["write " + name] = "WRITTEN"
    except Exception: r["write " + name] = "refused"
st = open("/proc/self/status").read()
r["caps"] = [l.split()[1] for l in st.splitlines() if l.startswith("CapEff")][0]; r["nnp"] = [l.split()[1] for l in st.splitlines() if l.startswith("NoNewPrivs")][0]; r["uid"] = os.getuid()
print(json.dumps(r))
"""


@pytest.fixture(scope="module")
def desk(tmp_path_factory):
    docs = tmp_path_factory.mktemp("docs")
    (docs / "a.txt").write_text("hello\n")
    with Desktop(documents=docs, sites=["example.com"]) as d:
        yield d


def test_from_the_inside_there_is_nothing_to_reach(desk):
    out = subprocess.run(["docker", "exec", desk.name, "python3", "-c", PROBE], capture_output=True, text=True, timeout=60)
    r = json.loads(out.stdout)
    print(r)
    assert {r[k] for k in ("internet", "host bridge", "lan", "host api", "metadata", "dns")} == {"blocked"}
    assert r["interfaces"] == ["lo"] and r["home"] == ["agent"]
    assert r["docker socket"] == "FileNotFoundError" and r["gpu"] == "FileNotFoundError" and r["shadow"] in ("PermissionError", "FileNotFoundError")
    assert {r["write documents"], r["write system"], r["write keys"]} == {"refused"}
    assert int(r["caps"], 16) == 0 and r["nnp"] == "1" and r["uid"] != 0


def test_the_controllers_want_the_right_key(desk):
    for service, path in (("computer", "/accessibility/windows"), ("browser", "/session/list")):
        http = httpx.Client(transport=httpx.HTTPTransport(uds=str(desk.folder / "io" / (service + ".sock")), verify=desk._tls), base_url="https://localhost", trust_env=False)
        assert http.get(path).status_code in (401, 403)
        assert http.get(path, headers={"Authorization": "Bearer " + "x" * 43}).status_code in (401, 403)
        assert desk.http(service).get(path).status_code == 200


def test_a_program_that_ignores_the_proxy_gets_nowhere_and_the_proxy_only_lets_listed_sites_through(desk):
    code = "import urllib.request as u\nfor p in ({}, {'http':'http://127.0.0.1:3128','https':'http://127.0.0.1:3128'}):\n  try: print(u.build_opener(u.ProxyHandler(p)).open('https://wikipedia.org', timeout=4).status)\n  except Exception as e: print('no')"
    out = subprocess.run(["docker", "exec", desk.name, "python3", "-c", code], capture_output=True, text=True, timeout=40)
    assert out.stdout.split() == ["no", "no"]
    assert any(e["site"] == "wikipedia.org" and not e["allowed"] for e in desk.egress.seen)


def test_a_link_in_place_of_its_socket_is_not_followed(tmp_path):
    from asaw.desktop.box import DesktopError
    d = Desktop(folder=tmp_path / "d")
    (tmp_path / "d" / "io").mkdir(parents=True)
    (tmp_path / "d" / "io" / "computer.sock").symlink_to("/var/run/docker.sock")
    with pytest.raises(DesktopError):
        d.http("computer")


def test_nothing_is_left_afterwards(tmp_path):
    d = Desktop().start()
    folder, name = d.folder, d.name
    d.stop()
    time.sleep(0.5)
    assert not folder.exists()
    assert name not in subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}"], capture_output=True, text=True).stdout
