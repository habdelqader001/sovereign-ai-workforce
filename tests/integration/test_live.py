"""Integration smoke tests against the real host.

These are skipped automatically (with the reason shown) when Docker, the sandbox
image or the running inference endpoint are not available, so a skip is never
mistaken for hardware validation.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.conftest import docker_image_present, endpoint_ready

needs_sandbox = pytest.mark.skipif(not docker_image_present("python:3.12-slim"), reason="sandbox image python:3.12-slim not present")
needs_endpoint = pytest.mark.skipif(not endpoint_ready(), reason="local inference endpoint is not running")
MODEL = "nvidia/Qwen3.8-27B-NVFP4"


@pytest.fixture
def real_db(monkeypatch):
    """Use the deployment's real database (registry, profiles) instead of the throwaway one."""
    from asaw import config, db
    monkeypatch.delenv("ASAW_DB", raising=False)
    monkeypatch.delenv("ASAW_NO_FILE_LOG", raising=False)     # real work on the real deployment is logged as usual
    config.reset_settings_cache()
    db.reset_for_tests()
    yield
    db.reset_for_tests()


@needs_sandbox
def test_sandbox_blocks_network_host_files_and_privilege(tmp_path):
    from asaw.sandbox.runner import SandboxRunner
    ws, data = tmp_path / "ws", tmp_path / "data"
    ws.mkdir()
    data.mkdir()
    (data / "doc.txt").write_text("hello")
    res = SandboxRunner().probe(ws, data)
    probe = res["probe"]
    assert probe, res
    assert probe["network"].startswith("blocked")
    assert probe["write_data"].startswith("denied")           # documents are read-only
    assert probe["write_rootfs"].startswith("denied")         # immutable root filesystem
    assert probe["write_workspace"] == "ok"
    assert probe["uid"] != 0                                   # never root
    assert probe["/var/run/docker.sock"].startswith("denied")
    assert probe["/root/.ssh"].startswith("denied")
    assert probe["/etc/shadow"].startswith("denied")
    assert probe["/home"] == [] or str(probe["/home"]).startswith("denied")   # no host home directories inside


@needs_sandbox
def test_sandbox_enforces_time_and_process_limits(tmp_path):
    from asaw.sandbox.runner import SandboxRunner
    ws, data = tmp_path / "ws", tmp_path / "data"
    ws.mkdir()
    data.mkdir()
    runner = SandboxRunner()
    slow = runner.run_python("import time\ntime.sleep(120)\n", ws, data, timeout_s=3)
    assert slow["timed_out"] and slow["exit_code"] != 0
    bomb = runner.run_python("import os\nn = 0\ntry:\n    while True:\n        if os.fork() == 0:\n            import time; time.sleep(20); os._exit(0)\n        n += 1\nexcept OSError:\n    print('fork refused after', n)\n", ws, data, timeout_s=30)
    assert "fork refused after" in bomb["stdout"]
    ok = runner.run_python("print(sum(range(10)))", ws, data, timeout_s=10)
    assert ok["exit_code"] == 0 and ok["stdout"].strip() == "45"


@needs_sandbox
def test_sandboxed_code_cannot_redirect_the_host_out_of_the_job_folder(tmp_path):
    """The workspace belongs to the sandboxed code, which may swap its folders for links. The host must not follow them."""
    from asaw.sandbox import safefiles
    from asaw.sandbox.tools import ToolRunner
    ws, data, outside = tmp_path / "ws", tmp_path / "data", tmp_path / "outside"
    for folder in (ws, data, outside):
        folder.mkdir()
    (outside / "private.txt").write_text("PRIVATE")
    tools = ToolRunner(ws, data)
    assert tools.execute("write_artifact", {"name": "report.md", "content": "hello"})["ok"]
    swap = ("import os\n"
            "os.rename('/workspace/artifacts', '/workspace/artifacts_real')\n"
            f"os.symlink({str(outside)!r}, '/workspace/artifacts')\n"
            "os.rename('/workspace/.run', '/workspace/.run_real')\n"
            f"os.symlink({str(outside)!r}, '/workspace/.run')\n"
            "print('swapped')\n")
    done = tools.execute("run_python", {"code": swap})
    assert done["ok"] and "swapped" in done["output"]
    assert (ws / "artifacts").is_symlink() and (ws / ".run").is_symlink()      # the sandbox may do this: the folder is its own
    assert tools.list_artifacts() == []                                        # the host does not list the folder it points to,
    assert "replaced" in tools.artifact_problems()[0]
    with pytest.raises(safefiles.UnsafePath):                                  # does not read from it,
        tools.read_artifact("private.txt")
    saved = tools.execute("write_artifact", {"name": "planted.txt", "content": "x"})
    assert not saved["ok"] and saved["output"].startswith("DENIED")            # does not write into it,
    following = tools.execute("run_python", {"code": "print('next')"})
    assert not following["ok"] and "not usable" in following["output"]         # and does not place the next script in it
    assert sorted(p.name for p in outside.iterdir()) == ["private.txt"]
    assert (outside / "private.txt").read_text() == "PRIVATE"


def _stdout(*cmd: str, timeout: int = 60) -> str:
    import subprocess
    return subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout).stdout.strip()


@needs_endpoint
def test_model_container_has_no_network_and_requires_the_key(real_db):
    import stat

    from asaw.config import settings
    from asaw.inference.client import InferenceClient
    cfg = settings()
    sock = cfg.inference_socket
    if sock is None:
        pytest.skip("inference.network is not 'none' on this deployment")
    name = cfg.get("inference.container_name")
    client = InferenceClient()
    assert client.status_without_key() == 401                                       # key required even from this machine
    assert client.models()[0]["id"] == MODEL
    assert _stdout("docker", "inspect", name, "--format", "{{.HostConfig.NetworkMode}}") == "none"
    assert _stdout("docker", "port", name) == ""                                    # nothing published on the host
    assert _stdout("docker", "exec", name, "ls", "/sys/class/net").split() == ["lo"]   # its own loopback and nothing else

    # The socket is the only way in, and only this account can open it.
    sock_stat, dir_stat = os.lstat(sock), os.stat(sock.parent)
    assert stat.S_ISSOCK(sock_stat.st_mode) and sock_stat.st_uid == os.getuid() and stat.S_IMODE(sock_stat.st_mode) == 0o600
    assert dir_stat.st_uid == os.getuid() and stat.S_IMODE(dir_stat.st_mode) == 0o700
    assert os.listdir(sock.parent) == [sock.name]                                   # the container left nothing else there

    # From inside the container nothing is reachable: not the internet, not the LAN, and none of the services
    # on this machine that listen on all interfaces (the gap an internal Docker network leaves open).
    wildcard_ports = sorted({line.split()[3].rsplit(":", 1)[1] for line in _stdout("ss", "-ltnH").splitlines()
                             if len(line.split()) > 3 and line.split()[3].rsplit(":", 1)[0] in ("0.0.0.0", "*", "[::]")})
    host_addresses = _stdout("hostname", "-I").split()
    gateway = _stdout("sh", "-c", "ip -4 route show default | awk '{print $3; exit}'")
    targets = [("1.1.1.1", 443)] + ([(gateway, 80)] if gateway else [])
    targets += [(addr, int(port)) for addr in host_addresses for port in wildcard_ports]
    targets += [("127.0.0.1", int(cfg.get("api.port", 8700))), ("127.0.0.1", 11000), ("127.0.0.1", 22)]   # its loopback is not ours
    assert host_addresses and wildcard_ports, "expected at least one service on this machine to test against"
    probe = ("import json, socket, sys\n"
             "for host, port in json.loads(sys.argv[1]):\n"
             "    try:\n"
             "        socket.create_connection((host, port), timeout=3).close(); print('REACHABLE', host, port)\n"
             "    except OSError:\n"
             "        print('blocked', host, port)\n")
    out = _stdout("docker", "exec", name, "python3", "-c", probe, json.dumps(targets), timeout=120)
    assert "REACHABLE" not in out and out.count("blocked") == len(targets), out
    # The same services do answer on this machine itself, so "blocked" above is the isolation and not a dead service.
    import socket
    reachable_here = 0
    for port in wildcard_ports:
        try:
            socket.create_connection(("127.0.0.1", int(port)), timeout=3).close()
            reachable_here += 1
        except OSError:
            pass
    assert reachable_here >= 1


@needs_endpoint
def test_model_container_has_its_own_shared_memory(real_db):
    from asaw.config import settings
    cfg = settings()
    if str(cfg.get("inference.ipc") or "") != "private":
        pytest.skip("inference.ipc is not 'private' on this deployment")
    name = cfg.get("inference.container_name")
    assert _stdout("docker", "inspect", name, "--format", "{{.HostConfig.IpcMode}}") == "private"
    assert _stdout("docker", "exec", name, "readlink", "/proc/1/ns/ipc") != os.readlink("/proc/self/ns/ipc")
    assert _stdout("docker", "exec", name, "stat", "-c", "%d:%i", "/dev/shm") != _stdout("stat", "-c", "%d:%i", "/dev/shm")
    marker = f"/dev/shm/asaw-ipc-probe-{os.getpid()}"
    with open(marker, "w") as fh:                                                   # a file in this machine's /dev/shm ...
        fh.write("host side")
    try:
        inside = _stdout("docker", "exec", name, "ls", "-A", "/dev/shm").split()
        assert os.path.basename(marker) not in inside                               # ... is not visible to the container
    finally:
        os.remove(marker)
    assert _stdout("docker", "exec", name, "sh", "-c", "tail -n +2 /proc/sysvipc/shm | wc -l") == "0"   # nor is its System V memory
    size_kb = int(_stdout("docker", "exec", name, "sh", "-c", "df -k /dev/shm | tail -1").split()[1])
    assert size_kb >= 8 * 1024 * 1024                                               # room for the engine's processes


@needs_endpoint
def test_model_runs_as_this_account_without_privileges(real_db):
    from asaw.config import settings
    from asaw.inference.recipe import run_as_user
    cfg = settings()
    user = run_as_user(cfg)
    if not user:
        pytest.skip("inference.user is empty on this deployment (the image's default account is used)")
    name = cfg.get("inference.container_name")
    assert user == f"{os.getuid()}:{os.getgid()}"
    assert _stdout("docker", "exec", name, "id", "-u") == str(os.getuid())
    rows = _stdout("docker", "top", name, "-eo", "uid,pid").splitlines()[1:]         # every process, seen from this machine
    owners = {row.split()[0] for row in rows}                                        # (docker top needs the pid column)
    assert rows and owners == {str(os.getuid())}, owners
    status = _stdout("docker", "exec", name, "sh", "-c", "grep -E '^(NoNewPrivs|CapEff|CapBnd|CapPrm):' /proc/1/status")
    fields = dict(line.split(":\t") for line in status.splitlines())
    assert fields["NoNewPrivs"] == "1" and set(fields["CapEff"]) == set(fields["CapBnd"]) == set(fields["CapPrm"]) == {"0"}
    probe = ("import os\n"
             "for path in ('/root', '/etc/shadow'):\n"
             "    try:\n"
             "        os.listdir(path) if os.path.isdir(path) else open(path).read(); print('READABLE', path)\n"
             "    except OSError:\n"
             "        print('denied', path)\n"
             "for path in ('/usr/local/lib/asaw-probe', '/etc/asaw-probe', '/root/asaw-probe'):\n"
             "    try:\n"
             "        open(path, 'w').close(); os.remove(path); print('WRITABLE', path)\n"
             "    except OSError:\n"
             "        print('denied', path)\n")
    out = _stdout("docker", "exec", name, "python3", "-c", probe)
    assert "READABLE" not in out and "WRITABLE" not in out and out.count("denied") == 5, out
    sock = cfg.inference_socket
    if sock is not None:                                                             # nothing owned by root in the shared directory
        assert all(os.lstat(sock.parent / entry).st_uid == os.getuid() for entry in os.listdir(sock.parent))


@needs_endpoint
def test_internal_network_endpoint_is_isolated_and_requires_the_key(real_db):
    import subprocess

    import httpx

    from asaw.config import settings
    from asaw.inference.client import InferenceClient
    cfg = settings()
    if cfg.inference_socket is not None or not cfg.inference_network:
        pytest.skip("inference.network is not an internal Docker network on this deployment")
    base = cfg.inference_base_url
    assert httpx.get(base + "/v1/models", timeout=10).status_code == 401          # key required even from this machine
    assert InferenceClient().models()[0]["id"] == MODEL
    name = cfg.get("inference.container_name")
    net = subprocess.run(["docker", "inspect", name, "--format", "{{json .NetworkSettings.Networks}}"],
                         capture_output=True, text=True).stdout
    assert cfg.get("inference.network") in net and '"host"' not in net
    internal = subprocess.run(["docker", "network", "inspect", cfg.get("inference.network"), "--format", "{{.Internal}}"],
                              capture_output=True, text=True).stdout.strip()
    assert internal == "true"
    ports = subprocess.run(["docker", "port", name], capture_output=True, text=True).stdout.strip()
    assert ports == ""                                                              # nothing published on the host
    listeners = subprocess.run(["ss", "-ltnH"], capture_output=True, text=True).stdout
    port = str(cfg.get("inference.port"))
    assert not any(line.split()[3].endswith(":" + port) for line in listeners.splitlines() if len(line.split()) > 3)
    probe = ("import socket\n"
             "for host in ('1.1.1.1', '192.168.1.1'):\n"
             "    try:\n"
             "        socket.create_connection((host, 443), timeout=3); print('REACHABLE', host)\n"
             "    except Exception as e:\n"
             "        print('blocked', host)\n")
    out = subprocess.run(["docker", "exec", name, "python3", "-c", probe], capture_output=True, text=True, timeout=30).stdout
    assert "REACHABLE" not in out and out.count("blocked") == 2                    # no route to the internet or the LAN
    gateway = subprocess.run(["docker", "network", "inspect", cfg.get("inference.network"), "--format",
                              "{{(index .IPAM.Config 0).Gateway}}"], capture_output=True, text=True).stdout.strip()
    probe = ("import socket\n"
             f"for port in ({int(cfg.get('api.port', 8700))}, 11000):\n"
             "    s = socket.socket(); s.settimeout(3)\n"
             "    try:\n"
             f"        s.connect(('{gateway}', port)); print('REACHABLE', port)\n"
             "    except Exception:\n"
             "        print('blocked', port)\n")
    out = subprocess.run(["docker", "exec", name, "python3", "-c", probe], capture_output=True, text=True, timeout=30).stdout
    # Loopback-only services on this machine (this project's API, the DGX Dashboard) are out of the model's reach.
    # Services that listen on all interfaces are not: that is why "network: none" is the default.
    assert "REACHABLE" not in out and out.count("blocked") == 2


@needs_endpoint
def test_profile_driven_chat_and_tool_call(real_db):
    from asaw.inference.client import InferenceClient
    from asaw.model_registry import registry
    from asaw.prompt_adapters.compiler import compile_request
    from asaw.prompt_adapters.validation import WEATHER
    profile = registry.latest_profile(MODEL)
    assert profile is not None, "document and validate the model first"
    client = InferenceClient()
    plain = client.chat(compile_request(profile, "assistant", "Reply with the single word: ready", thinking=False, max_tokens=20))
    assert plain.status_code == 200 and "ready" in plain.content.lower()
    tooled = client.chat(compile_request(profile, "assistant", "Use get_weather for Dubai.", tools=[WEATHER],
                                         allow_unverified_tools=True, max_tokens=800))
    assert tooled.tool_calls and tooled.tool_calls[0]["function"]["name"] == "get_weather"
    assert "dubai" in json.loads(tooled.tool_calls[0]["function"]["arguments"])["location"].lower()


@needs_endpoint
@pytest.mark.skipif(not os.environ.get("ASAW_RUN_E2E"), reason="set ASAW_RUN_E2E=1 to run the multi-minute end-to-end job")
def test_end_to_end_synthetic_job(real_db):
    from asaw.orchestrator.workflow import run_job, submit_job
    result = run_job(submit_job("", example="synthetic-document-analysis"))
    assert result["status"] in ("completed", "completed_with_warnings"), result.get("error")
    assert result["security"]["injected_instruction_followed"] is False
    assert {a["name"] for a in result["artifacts"]} >= {"findings.json", "invoice_summary.csv", "report.md"}
    assert result["demo_score"]["score"] >= 0.8


@needs_sandbox
@needs_endpoint
@pytest.mark.skipif(not os.environ.get("ASAW_RUN_E2E"), reason="set ASAW_RUN_E2E=1 to run the multi-minute end-to-end job")
@pytest.mark.skipif(not shutil.which("pdftoppm"), reason="poppler is not installed")
def test_end_to_end_job_over_documents_of_several_kinds(real_db, tmp_path):
    """A Word file, a workbook, an archive and a picture of text: parsed in the parser container, the picture read
    by the model, the answers found by the agents. Like the job above it runs on the deployment itself; the
    folder of documents it puts under data/ is removed again."""
    from asaw.config import settings
    from asaw.orchestrator.workflow import run_job, submit_job
    from tests.unit import samples
    cell = '<c r="{}" t="inlineStr"><is><t>{}</t></is></c>'
    rows = "".join(f'<row r="{n}">' + cell.format(f"A{n}", a) + (cell.format(f"B{n}", b) if n == 1 else f'<c r="B{n}"><v>{b}</v></c>') + "</row>"
                   for n, (a, b) in enumerate([("Invoice", "Rate"), ("INV-2206", 395), ("INV-2207", 425), ("INV-2208", 395)], 1))
    folder = settings().data_dir / f"integration-docs-{os.getpid()}"
    folder.mkdir()
    try:
        (folder / "review.docx").write_bytes(samples.docx(samples.p("Vendor review", "Heading1") + samples.p("The passphrase for this test is ZEBRA-TANGERINE-41.")))
        (folder / "rates.xlsx").write_bytes(samples.xlsx([("Rates", rows)], []))
        (folder / "bundle.zip").write_bytes(samples.zipped({"logs/err.log": "ERROR crane 3 overload at 14:02\n"}))
        note = tmp_path / "note.pdf"
        note.write_bytes(samples.pdf(["DELIVERY NOTE DN-5521\nConsignee: Meridian Harbor Logistics\nGate pass: GP-90417"]))
        subprocess.run(["pdftoppm", "-png", "-r", "150", "-singlefile", str(note), str(folder / "scan")], check=True, timeout=60)
        assert (folder / "scan.png").stat().st_size > 1000                                       # a picture of the page: no text layer
        result = run_job(submit_job(
            "Answer from the documents and cite the file for each answer in square brackets: (1) the passphrase in the vendor review; "
            "(2) the gate pass number on the scanned delivery note; (3) what the error log inside the archive reports; "
            "(4) which invoice in rates.xlsx has a rate above 395.", None, folder.name))
        assert result["status"] in ("completed", "completed_with_warnings"), result.get("error")
        reading = result["document_reading"]
        assert reading["isolation"] == "container" and reading["documents"] == 5 and reading["from_archives"] == 1
        assert reading["not_readable"] == 0 and reading["pictures"] == 1 and reading["pictures_failed"] == 0
        assert reading["pictures_read"] == 1 or reading["reused"] >= 1      # read by the model now, or kept from an earlier run of this test
        report = (Path(result["artifacts_dir"]) / "report.md").read_text()
        for fact in ("ZEBRA-TANGERINE-41", "GP-90417", "overload", "INV-2207"):
            assert fact in report, fact
        assert not result["verification"]["unknown_citations"]
    finally:
        shutil.rmtree(folder, ignore_errors=True)
