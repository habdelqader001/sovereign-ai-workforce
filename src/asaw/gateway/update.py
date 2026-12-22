"""Bringing the app on a Spark up to date with this computer's copy.

This computer's project folder is the source of truth: it is the folder the gateway runs from. An
update copies what differs to the Spark, restarts the app's API there and checks that it answers
again. The model stays loaded. Nothing starts by itself: the person at the dashboard is shown what
would change and confirms it.

What an update never touches: the Spark's keys (.env), its database, logs, runs and documents
(var/, logs/, data/ apart from the built-in examples), its Python environment's own files, the model
and its container, and any file outside the app's own list (install.ITEMS).

The work on the Spark is done by a small script (APPLY below) that travels with the files and runs
there in a session of its own, so a dropped connection cannot leave the app half updated:

  1. look that nothing is running: a run, a benchmark, an evaluation, a model that is loading
     (unless the person chose to stop it);
  2. keep the files that are about to change in var/updates/<id>/before.tgz;
  3. put the new files in place and remove the app's own files that no longer exist here;
  4. install the Python packages again, only when pyproject.toml changed;
  5. load the new code once, to see that it starts;
  6. restart the API and ask it a question with the Spark's own key.

When step 4, 5 or 6 fails, the files from step 2 are put back and the API is started again, so a
bad update leaves the Spark as it was.
"""
from __future__ import annotations

import hashlib
import io
import json
import platform
import tarfile
import time
from pathlib import Path
from typing import IO, Any, Dict, List, Optional, Tuple

from . import __version__, install, sshlink

MARKER = install.MARKER
PIP_FILES = ("pyproject.toml", "requirements.lock")
CONFIG_PREFIX = "config/"
MIN_FREE_BYTES = 200 * 1024 ** 2
LISTED = 400                                        # the most file names a plan carries to the page
STEPS = (("check", "Look that nothing is running"), ("backup", "Keep a copy of the files that change"), ("copy", "Put the new files in place"),
         ("packages", "Install the Python packages again"), ("load", "Check that the new code starts"),
         ("restart", "Restart the API"), ("verify", "Check that it answers"))

_hash_cache: Dict[str, Tuple[int, int, str]] = {}   # path -> (mtime_ns, size, sha256): unchanged files are not read twice


def _sha(path: Path) -> str:
    info = path.stat()
    known = _hash_cache.get(str(path))
    if known and known[0] == info.st_mtime_ns and known[1] == info.st_size:
        return known[2]
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    value = digest.hexdigest()
    _hash_cache[str(path)] = (info.st_mtime_ns, info.st_size, value)
    return value


def build_id(shas: Dict[str, str]) -> str:
    """One short name for a set of files: the same files give the same name on every machine."""
    digest = hashlib.sha256()
    for name in sorted(shas):
        digest.update(("%s\0%s\n" % (name, shas[name])).encode("utf-8"))
    return digest.hexdigest()[:12]


def local_files(root: Path) -> Dict[str, Dict[str, Any]]:
    """The app's files on this computer: name -> {sha, size, mode, path}."""
    return {name: {"sha": _sha(path), "size": size, "mode": mode, "path": path} for name, path, size, mode in install.manifest(root)}


def local_stamp(root: Path) -> str:
    """Changes when a file of the app on this computer changes. Cheap: no file is read."""
    digest = hashlib.sha256()
    for name, path, size, _mode in install.manifest(root):
        try:
            digest.update(("%s\0%d\0%d\n" % (name, size, path.stat().st_mtime_ns)).encode("utf-8"))
        except OSError:
            digest.update(name.encode("utf-8"))
    return digest.hexdigest()[:16]


def record_of(files: Dict[str, Dict[str, Any]]) -> Dict[str, str]:
    return {name: item["sha"] for name, item in files.items()}


def look_args(remote_dir: str) -> List[str]:
    rules = {"items": list(install.ITEMS), "skip_dirs": sorted(install.SKIP_DIRS), "skip_files": sorted(install.SKIP_FILES),
             "skip_suffixes": list(install.SKIP_SUFFIXES)}
    return [remote_dir, json.dumps(rules), str(install.API_PORT)]


def compare(local: Dict[str, Dict[str, Any]], seen: Dict[str, Any]) -> Dict[str, Any]:
    """What an update would do, from this computer's files and what LOOK found on the Spark.

    put: files to copy (changed there, or new). remove: files an earlier copy put there, unchanged
    since, that no longer exist here. left: other files inside the app's folders that are only on the
    Spark; they are not this computer's to remove. A file counts as edited on the Spark when it is
    not what the last copy left there."""
    there: Dict[str, str] = dict(seen.get("files") or {})
    recorded: Dict[str, str] = dict(seen.get("recorded") or {})
    put, remove, left = [], [], []
    same = 0
    for name in sorted(local):
        item = local[name]
        if there.get(name) == item["sha"]:
            same += 1
            continue
        entry = {"name": name, "sha": item["sha"], "size": item["size"], "mode": item["mode"],
                 "why": "changed" if name in there else "new",
                 "edited": bool(name in there and name in recorded and there[name] != recorded[name])}
        put.append(entry)
    for name in sorted(there):
        if name in local:
            continue
        if recorded.get(name) == there[name]:
            remove.append(name)
        else:
            left.append(name)
    return {"put": put, "remove": remove, "left": left, "same": same,
            "build_here": build_id(record_of(local)), "build_spark": build_id(there) if there else None}


def digest_of(diff: Dict[str, Any], seen: Dict[str, Any]) -> str:
    """Names what a plan would change and what it would replace. A start is refused when this no longer
    matches, so what is applied is what was shown."""
    there = seen.get("files") or {}
    body = {"put": [[e["name"], e["sha"], there.get(e["name"])] for e in diff["put"]], "remove": [[n, there.get(n)] for n in diff["remove"]]}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()


def build_plan(root: Path, spark: Dict[str, Any], address: str, remote_dir: str, seen: Dict[str, Any],
               local: Optional[Dict[str, Dict[str, Any]]] = None, release: Optional[str] = None, older: bool = False,
               follows: bool = False) -> Dict[str, Any]:
    """Everything the person is shown before they confirm an update. `seen` is what LOOK found (reading only).
    `release`: the files are those of this published version (releases.py), not this computer's own copy;
    `older`: it comes before the version that runs on the Spark now; `follows`: the dashboard moves to it as well."""
    local = local if local is not None else local_files(root)
    diff = compare(local, seen)
    name = spark.get("name") or address
    user = seen.get("user") or spark.get("user") or ""
    resolved = str(seen.get("dir") or remote_dir)
    api = seen.get("api") or {}
    put, remove = diff["put"], diff["remove"]
    nothing = not put and not remove
    pip = any(e["name"] in PIP_FILES for e in put)

    blockers: List[str] = []
    if not seen.get("deployment"):
        blockers.append("The app is not in %s on %s. Install it from the connect screen first." % (resolved, name))
    elif not seen.get("set_up"):
        blockers.append("The app's files are in %s, but its setup has not finished there. Finish the installation from the connect screen first." % resolved)
    if seen.get("update_running"):
        blockers.append("An update is already running on %s. Wait until it has finished." % name)
    if seen.get("install_running"):
        blockers.append("An installation is running on %s. Wait until it has finished." % name)
    if seen.get("deployment") and seen.get("writable") is False:
        blockers.append("%s may not write into %s." % (user or "The account", resolved))
    free = seen.get("free_bytes")
    if isinstance(free, (int, float)) and free < MIN_FREE_BYTES:
        blockers.append("Only %s are free on that disk; the update keeps a copy of what it replaces and needs about 200 MB." % install._size(free))

    notes: List[Dict[str, str]] = []
    edited = [e["name"] for e in put if e["edited"]]
    config = [e["name"] for e in put if e["name"].startswith(CONFIG_PREFIX) and e["why"] == "changed"]
    if edited:
        notes.append({"kind": "warn", "text": "%s changed on the Spark since the last copy and %s replaced by %s: %s. The Spark's version is kept in the copy made before the update."
                      % (_count(len(edited), "file was", "files were"), "is" if len(edited) == 1 else "are",
                         "the one of version %s" % release if release else "this computer's version", _some(edited))})
    if config:
        notes.append({"kind": "info" if not set(config) & set(edited) else "warn",
                      "text": "The configuration changes: %s. The Spark gets %s settings; anything set differently on the Spark is replaced." % (_some(config), "version %s's" % release if release else "this computer's")})
    if older:
        notes.append({"kind": "info", "text": "Version %s is older than the one on the Spark now. What newer features stored stays in the database, but the older version may not show it." % release})
    if pip:
        notes.append({"kind": "info", "text": "The list of Python packages changed, so they are installed again on the Spark (pip, from pypi.org). That needs its internet connection and can take a few minutes."})
    if any(e["name"] == "scripts/bootstrap.sh" for e in put):
        notes.append({"kind": "info", "text": "scripts/bootstrap.sh changed. An update does not run the setup again; if the new setup does something this Spark needs, run it from the connect screen (Install again)."})
    if diff["left"]:
        notes.append({"kind": "info", "text": "%s inside the app's folders only on the Spark and stay as they are: %s."
                      % (_count(len(diff["left"]), "file is", "files are"), _some(diff["left"]))})

    words = {"check": "Asks the app on %s whether a run, a benchmark, an evaluation or a model load is under way. If one is, nothing is changed%s."
                      % (name, "" if not api.get("busy") else " unless you choose to stop it"),
             "backup": "The %s that will be replaced or removed are kept in %s/var/updates on the Spark. The last five updates are kept."
                       % (_count(len([e for e in put if e["why"] == "changed"]) + len(remove), "file", "files"), resolved),
             "copy": "%s from %s%s." % (_count(len(put), "file is copied", "files are copied"),
                                        "version %s, whose signature was checked on this computer" % release if release else "%s on this computer" % root,
                                        ("; %s" % _count(len(remove), "file that is not part of it is removed", "files that are not part of it are removed")) if remove else ""),
             "packages": "Runs pip install in the app's own Python environment on the Spark.",
             "load": "Loads the new code once on the Spark, without starting it. If it does not load, the previous files are put back and the running app is not interrupted.",
             "restart": "Stops the app's API on %s (the one that runs from this folder, no other) and starts it again with scripts/start.sh. The model stays loaded." % name,
             "verify": "Asks the restarted API for its status with the Spark's own key. If it does not answer, the previous files are put back and it is started again."}
    steps = [{"id": sid, "title": title, "detail": words[sid]} for sid, title in STEPS if sid != "packages" or pip]
    steps.append({"id": "connect", "title": "Reconnect", "detail": "The dashboard opens again on %s by itself." % name})

    return {"spark": {"id": spark.get("id"), "name": name, "address": address, "user": user}, "path": remote_dir, "resolved": resolved,
            "source": str(root), "release": release, "older": bool(older), "computer": platform.node().split(".")[0],
            "build": {"here": diff["build_here"], "spark": diff["build_spark"], "recorded": seen.get("build") or None},
            "last": seen.get("last") or None, "last_update": seen.get("last_update") or None, "same": diff["same"], "nothing": nothing, "pip": pip,
            "put": [{k: e[k] for k in ("name", "why", "size", "edited")} for e in put[:LISTED]], "put_count": len(put),
            "remove": remove[:LISTED], "remove_count": len(remove), "left": diff["left"][:LISTED], "left_count": len(diff["left"]),
            "bytes": sum(e["size"] for e in put), "size": install._size(sum(e["size"] for e in put)),
            "notes": notes, "steps": steps, "blockers": blockers,
            "busy": list(api.get("busy") or []), "answered": bool(api.get("answered")), "api_running": bool(api.get("running")),
            "keeps": ["The Spark's keys, its database, runs, approvals, uploaded documents and agent memory stay as they are.",
                      "The model stays loaded, and no model is downloaded, approved or activated.",
                      "No other Spark is touched. The dashboard on this computer moves to version %s as well, and this page reloads." % release if follows
                      else "Nothing on this computer changes, and no other Spark is touched."],
            "digest": digest_of(diff, seen)}


def _count(n: int, one: str, many: str) -> str:
    return "%d %s" % (n, one if n == 1 else many)


def _some(names: List[str], most: int = 6) -> str:
    return ", ".join(names[:most]) + (" and %d more" % (len(names) - most) if len(names) > most else "")


def new_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-" + hashlib.sha256(str(time.time_ns()).encode()).hexdigest()[:4]


def write_update(root: Path, local: Dict[str, Dict[str, Any]], diff: Dict[str, Any], out: IO[bytes], update_id: str) -> None:
    """The archive an update sends: what to do (plan.json), the script that does it, and the files."""
    plan = {"id": update_id, "items": list(install.ITEMS), "put": [{k: e[k] for k in ("name", "sha", "mode", "size")} for e in diff["put"]],
            "remove": list(diff["remove"]), "record": record_of(local), "build": diff["build_here"],
            "pip": any(e["name"] in PIP_FILES for e in diff["put"]), "api_port": install.API_PORT,
            "from_computer": platform.node().split(".")[0], "gateway_version": __version__, "marker": MARKER}
    with tarfile.open(fileobj=out, mode="w|gz", format=tarfile.PAX_FORMAT) as tar:
        for name, text in (("plan.json", json.dumps(plan, indent=1, sort_keys=True) + "\n"), ("apply.py", APPLY)):
            data = text.encode("utf-8")
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime = len(data), 0o600, int(time.time())
            tar.addfile(info, io.BytesIO(data))
        for entry in diff["put"]:
            path = local[entry["name"]]["path"]
            info = tarfile.TarInfo("files/" + entry["name"])
            stat = path.stat()
            info.size, info.mode, info.mtime = stat.st_size, entry["mode"], int(stat.st_mtime)
            with open(path, "rb") as handle:
                tar.addfile(info, handle)


def look(target: sshlink.Target, remote_dir: str, timeout: float = 60) -> Tuple[Optional[Dict[str, Any]], str]:
    """Run LOOK on the Spark. Returns (what it found, or None; why not)."""
    code, out, err = sshlink.run_remote(target, LOOK, look_args(remote_dir), timeout=timeout)
    if code != 0:
        return None, sshlink.classify(code, err)
    try:
        seen = json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return None, "remote"
    return (seen, "") if isinstance(seen, dict) else (None, "remote")


def send(target: sshlink.Target, root: Path, remote_dir: str, local: Dict[str, Dict[str, Any]], diff: Dict[str, Any],
         update_id: str, timeout: float = 600) -> Tuple[bool, str]:
    """Send the update's files into var/updates/<id>/stage on the Spark. Nothing of the app changes yet."""
    code, out, err = sshlink.send_stream(target, RECEIVE, [remote_dir, update_id], lambda pipe: write_update(root, local, diff, pipe, update_id), timeout)
    if code == 0 and "staged" in out:
        return True, ""
    if "not-installed" in out:
        return False, "The app is no longer in that folder on the Spark."
    if "exists" in out:
        return False, "An update with this name was already sent. Open the update again."
    kind = sshlink.classify(code, err)
    if kind in ("unreachable", "ssh") and not err.strip():
        return False, "The connection to the Spark dropped while the files were being copied. Nothing was changed there."
    detail = (err.strip().splitlines() or [""])[-1][:300]
    return False, detail or "The files could not be copied (exit code %s). Nothing was changed on the Spark." % code


def start(target: sshlink.Target, remote_dir: str, update_id: str, force: bool) -> Dict[str, Any]:
    code, out, err = sshlink.run_remote(target, START, [remote_dir, update_id] + (["force"] if force else []), timeout=40)
    try:
        info = json.loads(out.strip().splitlines()[-1]) if code == 0 else {}
    except (ValueError, IndexError):
        info = {}
    return info if isinstance(info, dict) else {}


def progress(target: sshlink.Target, remote_dir: str, update_id: str) -> Optional[Dict[str, Any]]:
    code, out, _err = sshlink.run_remote(target, PROGRESS, [remote_dir, update_id], timeout=25)
    try:
        info = json.loads(out.strip().splitlines()[-1]) if code == 0 else None
    except (ValueError, IndexError):
        info = None
    return info if isinstance(info, dict) else None


# ---------------------------------------------------------------------------- scripts that run on the Spark
# What is on the Spark, for a comparison. It reads; the one request it sends goes to the app's own API
# on the Spark's loopback address, with the Spark's own key, to ask what is running.
# Arguments: the folder, the rules for which files belong to the app (JSON), the API port to assume.
LOOK = r'''
import hashlib, json, os, re, shutil, sys, urllib.request

d = os.path.expanduser(sys.argv[1])
rules = json.loads(sys.argv[2])
port = int(sys.argv[3]) if len(sys.argv) > 3 and sys.argv[3].isdigit() else 8700
skip_dirs, skip_files, skip_suffixes = set(rules["skip_dirs"]), set(rules["skip_files"]), tuple(rules["skip_suffixes"])
out = {"dir": d, "user": os.environ.get("USER") or "", "home": os.path.expanduser("~"), "files": {}, "python": list(sys.version_info[:3])}


def read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return ""


def sha(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def take(path, name):
    if os.path.islink(path):
        return
    if os.path.isdir(path):
        base = os.path.basename(path)
        if base in skip_dirs or base.endswith(skip_suffixes):
            return
        try:
            children = sorted(os.listdir(path))
        except OSError:
            return
        for child in children:
            take(os.path.join(path, child), name + "/" + child)
    elif os.path.isfile(path):
        base = os.path.basename(path)
        if base in skip_files or base.endswith(skip_suffixes):
            return
        try:
            out["files"][name] = sha(path)
        except OSError:
            pass


out["deployment"] = os.path.isfile(os.path.join(d, "scripts", "start.sh"))
out["set_up"] = (out["deployment"] and os.access(os.path.join(d, ".venv", "bin", "ai-workforce"), os.X_OK)
                 and os.path.isfile(os.path.join(d, "var", "sandbox_image.json")))
if out["deployment"]:
    for item in rules["items"]:
        take(os.path.join(d, item), item)
out["writable"] = os.access(d, os.W_OK | os.X_OK) if os.path.isdir(d) else False
try:
    out["free_bytes"] = shutil.disk_usage(d).free
except OSError:
    out["free_bytes"] = None
out["recorded"], out["build"], out["last"] = {}, None, None
# the version this copy of the app names for itself: it says what an unpublished build was made from
named = re.search(r'^VERSION\s*=\s*"(\d{1,5}\.\d{1,5}\.\d{1,5})"', read(os.path.join(d, "src", "asaw", "version.py")), re.M)
out["declared"] = named.group(1) if named else None
try:
    marker = json.loads(read(os.path.join(d, ".asaw-install.json")) or "{}")
    if isinstance(marker.get("manifest"), dict):
        out["recorded"] = {str(k): str(v) for k, v in marker["manifest"].items()}
    out["build"] = marker.get("build")
    out["last"] = {k: marker.get(k) for k in ("updated_at", "updated_from", "copied_at", "from_computer") if marker.get(k)}
except ValueError:
    pass


def alive(name):
    try:
        with open(os.path.join(d, "var", name), encoding="utf-8") as handle:
            os.kill(int(handle.read().strip()), 0)
        return True
    except (OSError, ValueError):
        return False


out["update_running"], out["install_running"] = alive("update.pid"), alive("install.pid")
out["last_update"] = None                       # how the newest update on this Spark ended, as it wrote it down itself
try:
    made = sorted(n for n in os.listdir(os.path.join(d, "var", "updates")) if re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{4}", n))
    if made:
        state = json.loads(read(os.path.join(d, "var", "updates", made[-1], "state.json")) or "{}")
        out["last_update"] = {"id": made[-1], "done": bool(state.get("done")), "ok": state.get("ok"), "error": str(state.get("error") or "")[:300],
                              "finished": state.get("finished"), "rolled_back": bool(state.get("rolled_back"))}
except (OSError, ValueError):
    pass
in_api = False
for line in read(os.path.join(d, "config", "settings.yaml")).splitlines():
    if re.match(r"^api:\s*(#.*)?$", line):
        in_api = True
        continue
    if in_api and re.match(r"^\S", line):
        break
    found = re.match(r"^\s+port:\s*(\d+)", line) if in_api else None
    if found:
        port = int(found.group(1))
        break
token = ""
for line in read(os.path.join(d, ".env")).splitlines():
    if line.strip().startswith("ASAW_API_TOKEN="):
        token = line.split("=", 1)[1].strip().strip('"').strip("'")
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def ask(path, timeout=10):
    try:
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
        with opener.open(req, timeout=timeout) as answer:
            return json.loads(answer.read().decode("utf-8"))
    except Exception:
        return None


api = {"port": port, "running": False, "answered": False, "busy": [], "features": []}
health = ask("/healthz", 3)
api["running"] = isinstance(health, dict) and health.get("service") == "asaw-api"
if api["running"] and token:
    system = ask("/api/system", 20)
    if isinstance(system, dict):
        api["answered"] = True
        jobs = system.get("jobs_running")
        if isinstance(jobs, int) and jobs > 0:
            api["busy"].append("%d run%s queued or running" % (jobs, "" if jobs == 1 else "s"))
        words = {"load": "%s is being loaded", "unload": "%s is being unloaded", "benchmark": "a benchmark of %s", "validate": "a profile validation of %s",
                 "document": "a documentation refresh of %s"}
        for key, task in sorted((system.get("background_tasks") or {}).items()):
            if (task or {}).get("status") != "running":
                continue
            kind, _, subject = str(key).partition(":")
            api["busy"].append((words[kind] % subject) if kind in words and subject else {"discovery": "a discovery scan", "discovery-by-name": "a model lookup"}.get(kind, 'the background task "%s"' % key))
        api["features"] = sorted((system.get("features") or {}).keys()) if isinstance(system.get("features"), dict) else []
        evaluations = ask("/api/evaluations", 10)
        for rec in evaluations if isinstance(evaluations, list) else []:
            if isinstance(rec, dict) and rec.get("phase") == "running":
                api["busy"].append("%s is being evaluated" % rec.get("model_id"))
out["api"] = api
print(json.dumps(out))
'''

# Takes an update (a gzipped tar on standard input) into var/updates/<id>/stage. The app's own files
# are not touched here. Arguments: the folder, the update's id.
RECEIVE = r"""
set -eu
d="$1"; id="$2"
case "$d" in "~/"*) d="$HOME/${d#\~/}" ;; esac
case "$id" in ""|*[!A-Za-z0-9-]*) echo bad-id; exit 5 ;; esac
[ -f "$d/scripts/start.sh" ] || { echo not-installed; exit 3; }
umask 077
u="$d/var/updates/$id"
if [ -e "$u" ]; then echo exists; exit 4; fi
mkdir -p "$u/stage"
tar -xzf - -C "$u/stage" --no-same-owner
echo staged
"""

# Starts the update that was staged, in a session of its own so that it goes on when the connection
# drops. Arguments: the folder, the update's id, and "force" when running work may be stopped.
START = r'''
import json, os, subprocess, sys

d = os.path.expanduser(sys.argv[1])
uid = sys.argv[2]
force = len(sys.argv) > 3 and sys.argv[3] == "force"
work = os.path.join(d, "var", "updates", uid)
script = os.path.join(work, "stage", "apply.py")
if not os.path.isfile(script):
    print(json.dumps({"started": False, "why": "not-staged"}))
    sys.exit(0)
pid_file = os.path.join(d, "var", "update.pid")
try:
    with open(pid_file, encoding="utf-8") as handle:
        os.kill(int(handle.read().strip()), 0)
    print(json.dumps({"started": False, "why": "already-running"}))
    sys.exit(0)
except (OSError, ValueError):
    pass
with open(os.path.join(work, "apply.log"), "ab", buffering=0) as log:
    child = subprocess.Popen([sys.executable, "-I", script, d, uid] + (["force"] if force else []), stdin=subprocess.DEVNULL, stdout=log,
                             stderr=subprocess.STDOUT, start_new_session=True, close_fds=True, cwd=d)
with open(pid_file, "w", encoding="utf-8") as handle:
    handle.write(str(child.pid))
print(json.dumps({"started": True, "pid": child.pid}))
'''

# How far an update is. Arguments: the folder, the update's id.
PROGRESS = r'''
import json, os, sys

d = os.path.expanduser(sys.argv[1])
work = os.path.join(d, "var", "updates", sys.argv[2])
out = {"state": None, "running": False, "log": []}
try:
    with open(os.path.join(work, "state.json"), encoding="utf-8") as handle:
        out["state"] = json.load(handle)
except (OSError, ValueError):
    pass
try:
    with open(os.path.join(d, "var", "update.pid"), encoding="utf-8") as handle:
        os.kill(int(handle.read().strip()), 0)
    out["running"] = True
except (OSError, ValueError):
    pass
if not out["running"] and not (out["state"] or {}).get("done"):
    try:                                    # it ended without saying how: its own output is all there is
        with open(os.path.join(work, "apply.log"), "rb") as handle:
            handle.seek(0, 2)
            handle.seek(max(0, handle.tell() - 4000))
            out["log"] = [line[:300] for line in handle.read().decode("utf-8", "replace").splitlines()[-12:]]
    except OSError:
        pass
print(json.dumps(out))
'''

# The update itself. It runs on the Spark from var/updates/<id>/stage/apply.py, with the Python that
# is on the Spark and nothing but its standard library. It writes where it is to state.json, and it
# prints nothing that is a key. Arguments: the folder, the update's id, "force".
APPLY = r'''
import hashlib, json, os, re, shutil, signal, subprocess, sys, tarfile, time, urllib.request

ROOT = os.path.realpath(os.path.expanduser(sys.argv[1]))
UID = sys.argv[2]
FORCE = "force" in sys.argv[3:]
WORK = os.path.join(ROOT, "var", "updates", UID)
STAGE = os.path.join(WORK, "stage")
NEVER = (".env", ".venv", "var", "logs", ".git")              # no update writes here, whatever its plan says
KEEP = 5                                                       # updates whose copies are kept
with open(os.path.join(STAGE, "plan.json"), encoding="utf-8") as handle:
    PLAN = json.load(handle)
state = {"id": UID, "started": time.time(), "step": "check", "note": "", "done": False, "ok": None, "error": "", "output": [],
         "changed": False, "rolled_back": False, "busy": [], "files": len(PLAN["put"]), "removed": len(PLAN["remove"])}
secrets = []


def save(**fields):
    state.update(fields)
    tmp = os.path.join(WORK, "state.json.tmp")
    with open(tmp, "w", encoding="utf-8") as out:
        json.dump(state, out)
    os.replace(tmp, os.path.join(WORK, "state.json"))


def clean(text):
    """Lines of output, without anything that is a key."""
    lines = []
    for line in str(text).replace("\r", "\n").splitlines():
        line = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", line).rstrip()
        line = re.sub(r"((?:ASAW_[A-Z_]+|HF_TOKEN)\s*=\s*)\S+", r"\1(hidden)", line)
        for secret in secrets:
            line = line.replace(secret, "(hidden)")
        if line.strip():
            lines.append(line[:400])
    return lines


def finish(ok, error="", output=None, **more):
    save(done=True, ok=ok, error=error, output=(output or [])[-40:], finished=time.time(), **more)
    try:
        os.remove(os.path.join(ROOT, "var", "update.pid"))
    except OSError:
        pass
    sys.exit(0 if ok else 1)


def read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return ""


def sha(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def inside(name):
    """The place of an app file in the folder, or None for a name an update may not write."""
    if not isinstance(name, str) or not name or name.startswith("/") or "\\" in name or "\0" in name:
        return None
    parts = name.split("/")
    if any(part in ("", ".", "..") for part in parts) or parts[0] in NEVER:
        return None
    if not any(name == item or name.startswith(item + "/") for item in PLAN["items"]):
        return None
    path = ROOT
    for part in parts[:-1]:                                    # never through a link to somewhere else
        path = os.path.join(path, part)
        if os.path.islink(path):
            return None
    path = os.path.join(path, parts[-1])
    return None if os.path.islink(path) or os.path.isdir(path) else path


def forget_compiled(target):
    """Python keeps compiled code next to a source file and trusts it while the file's size and its time, to the
    second, are the same. A file that was just replaced must never be answered from what the old one compiled to."""
    if not target.endswith(".py"):
        return
    cache = os.path.join(os.path.dirname(target), "__pycache__")
    stem = os.path.basename(target)[:-3] + "."
    try:
        names = os.listdir(cache)
    except OSError:
        return
    for name in names:
        if name.startswith(stem) and name.endswith(".pyc"):
            try:
                os.remove(os.path.join(cache, name))
            except OSError:
                pass


def env_value(name):
    for line in read(os.path.join(ROOT, ".env")).splitlines():
        if line.strip().startswith(name + "="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def api_port():
    port, in_api = int(PLAN.get("api_port") or 8700), False
    for line in read(os.path.join(ROOT, "config", "settings.yaml")).splitlines():
        if re.match(r"^api:\s*(#.*)?$", line):
            in_api = True
            continue
        if in_api and re.match(r"^\S", line):
            break
        found = re.match(r"^\s+port:\s*(\d+)", line) if in_api else None
        if found:
            return int(found.group(1))
    return port


TOKEN = env_value("ASAW_API_TOKEN")
secrets = [value for value in (TOKEN, env_value("ASAW_APPROVER_TOKEN"), env_value("ASAW_VLLM_API_KEY"), env_value("HF_TOKEN")) if len(value) >= 8]
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def ask(path, timeout=10):
    try:
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (api_port(), path), headers={"Authorization": "Bearer " + TOKEN, "Accept": "application/json"})
        with OPENER.open(req, timeout=timeout) as answer:
            return json.loads(answer.read().decode("utf-8"))
    except Exception:
        return None


def healthy():
    answer = ask("/healthz", 3)
    return isinstance(answer, dict) and answer.get("service") == "asaw-api"


def what_runs():
    busy = []
    system = ask("/api/system", 25)
    if not isinstance(system, dict):
        return busy
    jobs = system.get("jobs_running")
    if isinstance(jobs, int) and jobs > 0:
        busy.append("%d run%s queued or running" % (jobs, "" if jobs == 1 else "s"))
    for key, task in sorted((system.get("background_tasks") or {}).items()):
        if (task or {}).get("status") == "running":
            busy.append('the background task "%s"' % key)
    evaluations = ask("/api/evaluations", 10)
    for rec in evaluations if isinstance(evaluations, list) else []:
        if isinstance(rec, dict) and rec.get("phase") == "running":
            busy.append("%s is being evaluated" % rec.get("model_id"))
    return busy


def run(cmd, timeout, env=None):
    try:
        done = subprocess.run(cmd, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=timeout, env=env)
        return done.returncode, clean(done.stdout)
    except subprocess.TimeoutExpired:
        return 124, ["it took longer than %d seconds" % timeout]
    except OSError as exc:
        return 127, [str(exc)]


def api_pids():
    """The API processes that were started from THIS folder. Another copy of the app on the same Spark is never touched."""
    found = []
    if not os.path.isdir("/proc/self"):                        # no /proc (not Linux): the pid the start script wrote is all there is to go by
        try:
            pid = int(read(os.path.join(ROOT, "var", "api.pid")).strip())
            os.kill(pid, 0)
            return [pid]
        except (OSError, ValueError):
            return []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            if os.path.realpath(os.readlink("/proc/%s/cwd" % entry)) != ROOT:
                continue
            with open("/proc/%s/cmdline" % entry, "rb") as handle:
                words = handle.read().decode("utf-8", "replace").split("\0")
        except OSError:
            continue
        if "serve-api" in words and "system" in words and int(entry) != os.getpid():
            found.append(int(entry))
    return sorted(found)


def stop_api():
    pids = api_pids()
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.time() + 15
    while time.time() < deadline and api_pids():
        time.sleep(0.3)
    for pid in api_pids():
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    try:
        os.remove(os.path.join(ROOT, "var", "api.pid"))
    except OSError:
        pass
    return pids


def start_api():
    code, lines = run(["bash", "scripts/start.sh"], 120)
    lines = [line for line in lines if "token" not in line.lower() and not line.lower().startswith(("dashboard:", "from a laptop:"))]
    return code == 0, lines


def answers(seconds=60):
    """The restarted API accepts the Spark's own key and reports its status."""
    deadline = time.time() + seconds
    while time.time() < deadline:
        if healthy():
            system = ask("/api/system", 30)
            if isinstance(system, dict):
                return system
        time.sleep(1.5)
    return None


def log_tail():
    return clean(read(os.path.join(ROOT, "logs", "api.log"))[-6000:])[-25:]


def packages(python):
    """The Python packages in the versions this version of the app was tested with, then the app itself."""
    pip = [python, "-m", "pip", "install", "-q"]
    if not os.path.isfile(os.path.join(ROOT, "requirements.lock")):
        return run(pip + ["-e", ".[dev]"], 900)
    code, lines = run(pip + ["-r", "requirements.lock"], 900)
    return (code, lines) if code else run(pip + ["--no-deps", "-e", "."], 900)


def put_back(pip):
    """Undo the file changes of this update from the copy made before it."""
    with open(os.path.join(WORK, "before.json"), encoding="utf-8") as handle:
        before = json.load(handle)
    with tarfile.open(os.path.join(WORK, "before.tgz"), "r:gz") as tar:
        for member in tar:
            target = inside(member.name) if member.isfile() else None
            if not target:
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            source = tar.extractfile(member)
            with open(target + ".asaw-old", "wb") as out:
                shutil.copyfileobj(source, out)
            os.chmod(target + ".asaw-old", member.mode & 0o777)
            os.replace(target + ".asaw-old", target)
            forget_compiled(target)
    for name in before["added"]:
        target = inside(name)
        if target:
            try:
                os.remove(target)
            except OSError:
                pass
            forget_compiled(target)
    if pip:
        packages(os.path.join(ROOT, ".venv", "bin", "python"))
    save(changed=False, rolled_back=True)


try:
    save()
    # ---- what arrived is what was sent, and every name is a file of the app
    targets = {}
    for item in PLAN["put"]:
        target = inside(item["name"])
        if not target:
            finish(False, "The update names a file it may not write: %s. Nothing was changed." % item["name"])
        if sha(os.path.join(STAGE, "files", item["name"])) != item["sha"]:
            finish(False, "The file %s did not arrive intact. Nothing was changed." % item["name"])
        targets[item["name"]] = target
    for name in PLAN["remove"]:
        target = inside(name)
        if not target:
            finish(False, "The update names a file it may not remove: %s. Nothing was changed." % name)
        targets[name] = target
    if not os.path.isfile(os.path.join(ROOT, "scripts", "start.sh")) or not os.access(os.path.join(ROOT, ".venv", "bin", "python"), os.X_OK):
        finish(False, "The app is not set up in this folder. Nothing was changed.")

    # ---- 1. nothing is running
    was_up = healthy()
    busy = what_runs() if was_up else []
    if busy and not FORCE:
        finish(False, "Something is running on the Spark: %s. Nothing was changed." % "; ".join(busy), busy=busy)
    save(busy=busy)

    # ---- 2. keep what is about to change
    save(step="backup", note="%d files" % len(targets))
    existing = [name for name, target in sorted(targets.items()) if os.path.isfile(target)]
    with tarfile.open(os.path.join(WORK, "before.tgz"), "w:gz") as tar:
        for name in existing:
            tar.add(targets[name], arcname=name, recursive=False)
    with open(os.path.join(WORK, "before.json"), "w", encoding="utf-8") as out:
        json.dump({"replaced": existing, "added": [item["name"] for item in PLAN["put"] if item["name"] not in existing],
                   "removed": [name for name in PLAN["remove"] if name in existing]}, out)

    # ---- 3. the new files
    save(step="copy", note="%d files" % len(PLAN["put"]), changed=True)
    try:
        for item in PLAN["put"]:
            target = targets[item["name"]]
            os.makedirs(os.path.dirname(target), exist_ok=True)
            shutil.copyfile(os.path.join(STAGE, "files", item["name"]), target + ".asaw-new")
            os.chmod(target + ".asaw-new", int(item.get("mode") or 0o644) & 0o777)
            os.replace(target + ".asaw-new", target)
            forget_compiled(target)
        for name in PLAN["remove"]:
            try:
                os.remove(targets[name])
            except FileNotFoundError:
                pass
            forget_compiled(targets[name])
    except OSError as exc:
        put_back(False)
        finish(False, "A file could not be written (%s). The files that were already replaced were put back; the app was not restarted." % exc)

    # ---- 4. the Python packages, when their list changed
    python = os.path.join(ROOT, ".venv", "bin", "python")
    if PLAN.get("pip"):
        save(step="packages", note="pip install")
        code, lines = packages(python)
        if code != 0:
            put_back(True)
            finish(False, "The Python packages could not be installed (pip ended with exit code %d). The previous files were put back; the app was not restarted." % code, lines)

    # ---- 5. the new code loads
    save(step="load", note="")
    quiet = {key: value for key, value in os.environ.items() if key in ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL")}
    quiet["ASAW_NO_FILE_LOG"] = "1"
    code, lines = run([python, "-c", "import asaw.api.app, asaw.cli"], 180, quiet)
    if code != 0:
        put_back(bool(PLAN.get("pip")))
        finish(False, "The new code does not load on the Spark, so the previous files were put back. The running app was not interrupted.", lines)

    # ---- 6. restart, and ask it
    save(step="restart", note="stopping the API")
    stopped = stop_api()
    save(note="starting the API")
    started, lines = start_api()
    save(step="verify", note="waiting for the API to answer")
    system = answers() if started else None
    if not system:
        said = lines + log_tail()
        put_back(bool(PLAN.get("pip")))
        save(step="restart", note="starting the previous version again")
        stop_api()
        again, more = start_api()
        back = bool(again and answers())
        finish(False, "The API did not start with the new files, so the previous files were put back" +
               (" and it is running again as before." if back else ". It did NOT start again either: start it on the Spark with scripts/start.sh and look at logs/api.log."),
               said + ([] if back else more), api_running=back)

    # ---- done: remember what is there now, and let old copies go
    marker_path = os.path.join(ROOT, PLAN.get("marker") or ".asaw-install.json")
    try:
        marker = json.loads(read(marker_path) or "{}")
        if not isinstance(marker, dict):
            marker = {}
    except ValueError:
        marker = {}
    marker.update(manifest=PLAN["record"], build=PLAN["build"], files=len(PLAN["record"]), updated_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
                  updated_from=PLAN.get("from_computer") or "", gateway_version=PLAN.get("gateway_version") or "")
    with open(marker_path + ".tmp", "w", encoding="utf-8") as out:
        json.dump(marker, out, indent=1, sort_keys=True)
        out.write("\n")
    os.replace(marker_path + ".tmp", marker_path)
    shutil.rmtree(STAGE, ignore_errors=True)                    # the files are in place; the copy from before stays
    kept = sorted(name for name in os.listdir(os.path.dirname(WORK)) if re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{4}", name))
    for name in kept[:-KEEP]:
        shutil.rmtree(os.path.join(os.path.dirname(WORK), name), ignore_errors=True)
    features = sorted((system.get("features") or {}).keys()) if isinstance(system.get("features"), dict) else []
    finish(True, "", lines, api_running=True, was_running=was_up, restarted=bool(stopped), features=features, build=PLAN["build"])
except SystemExit:
    raise
except BaseException as exc:                                    # reported, never swallowed
    try:
        if state.get("changed") and os.path.isfile(os.path.join(WORK, "before.tgz")):
            put_back(False)
        if not healthy():                                       # it may have been stopped already: bring the previous version back up
            stop_api()
            start_api()
            answers(40)
    except BaseException:
        pass
    finish(False, "The update stopped unexpectedly (%s: %s)." % (type(exc).__name__, exc) +
           (" The previous files were put back." if state.get("rolled_back") else ""), api_running=healthy())
'''
