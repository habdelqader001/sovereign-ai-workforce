"""Putting the Sovereign AI Workforce on a Spark that does not have it yet.

Nothing here runs by itself. An installation starts when the person at the dashboard asks for it:
either by signing in to a new Spark with "set it up if the app is missing" ticked, or with the
"Set up this Spark" button of the not-installed screen. The plan says what would be copied, where to,
what scripts/bootstrap.sh then does there, and what was found on the Spark that could stand in the
way. The gateway then

  1. makes the few system changes the app needs and the account cannot make itself (Docker access,
     Docker running, python3-venv and tmux), through sudo with the password the person typed, once;
  2. copies the app's files from this computer into the chosen folder on the Spark;
  3. runs scripts/bootstrap.sh there, as the account that is signed in, without sudo (and with the
     baseline model's download only when the person ticked it);
  4. connects.

What is copied is a fixed list of the project's own files (ITEMS). Things that belong to one
machine stay behind: its keys (.env), its database and logs (var/, logs/), its Python environment
(.venv/), reports about another Spark, and uploaded documents.
"""
from __future__ import annotations

import io
import json
import os
import platform
import re
import shlex
import tarfile
import time
from pathlib import Path
from typing import IO, Any, Dict, List, Optional, Tuple

from . import __version__, sshlink, windows

ITEMS = (".env.example", ".gitignore", "README.md", "pyproject.toml", "requirements.lock", "config", "data/synthetic", "scripts", "src/asaw", "tests")
SKIP_DIRS = frozenset({"__pycache__", ".pytest_cache", ".git", ".venv", "node_modules", ".mypy_cache", ".ruff_cache"})
SKIP_FILES = frozenset({".DS_Store", "Thumbs.db"})
SKIP_SUFFIXES = (".pyc", ".pyo", ".egg-info")
MARKER = ".asaw-install.json"
MIN_FREE_BYTES = 2 * 1024 ** 3
MODEL_FREE_BYTES = 45 * 1024 ** 3                   # the baseline model, its draft model and the inference image: about 37 GB, with room
MODEL_SIZE = "about 37 GB"
API_PORT = 8700                                     # where an app that already runs on the Spark would answer (config/settings.yaml)
INDEX_URL = "https://pypi.org/simple/pip/"          # asked from the Spark before an installation: can it reach the package index?

# What each step of scripts/bootstrap.sh does, in plain words, by the title the script itself prints
# ("[1/6] Python environment"). A unit test fails when the script gets a step that is not described here.
STEP_TEXT = {
    "Python environment": "Creates a Python environment in {dir}/.venv and downloads the Python packages the app needs into it "
                          "from pypi.org ({packages} and what they depend on).",
    "Local secrets (.env)": "Writes {dir}/.env, readable by {user} only, with three new random keys. They are made on the Spark and "
                            "stay there; when the dashboard connects, the two API keys are also kept in {keys_place}.",
    "Folders, database and synthetic data": "Creates var/, logs/ and the app's database inside the folder, and the built-in example documents if they are missing.",
    "Sandbox image (small, official Docker library image)": "Pulls the Docker image python:3.12-slim from Docker Hub (about 50 MB) if the Spark does not have it yet. "
                                                              "Agents' code and the document parsers run inside it. Then adds two tools to a copy of it: ffmpeg from Debian, to open videos, and "
                                                              "python-docx, openpyxl, python-pptx and Pillow from pypi.org, to make Word, Excel and PowerPoint files (about 700 MB on the disk).",
    "Baseline inference artifacts": "Looks whether the baseline model and the inference image are on the Spark, and prints how to get them if not. "
                                    "Nothing is downloaded: that is about 37 GB and stays a separate decision.",
    "Registry": "Reads the baseline model's public documentation from the internet and records the model in the app's registry (not approved, not loaded).",
    "Desktop shortcut": "Puts \"Disconnect VPN\" on the Desktop of {user}: a double-click disconnects the Spark from Tailscale and any other VPN "
                        "it is connected to (it asks for the password only when that needs it).",
}


def source_root() -> Optional[Path]:
    """The folder on this computer that holds the app: the one the gateway runs from, or the one named
    in ASAW_GATEWAY_SOURCE when the gateway was put somewhere else."""
    named = os.environ.get("ASAW_GATEWAY_SOURCE")
    root = Path(named).expanduser().resolve() if named else Path(__file__).resolve().parents[3]
    wanted = ("pyproject.toml", "scripts/bootstrap.sh", "scripts/start.sh", "src/asaw/api/app.py", "config/settings.yaml")
    return root if all((root / name).is_file() for name in wanted) else None


_programs: Dict[Tuple[str, int, int], bool] = {}    # (path, mtime_ns, size) -> does it name its interpreter? An unchanged file is not read twice


def _mode(path: Path, info: os.stat_result) -> int:
    """May it be run on the Spark? Windows keeps no such mark; there, a file that names its interpreter ("#!...") may."""
    if not windows.NT:
        return 0o755 if info.st_mode & 0o111 else 0o644
    key = (str(path), info.st_mtime_ns, info.st_size)
    if key not in _programs:
        with open(path, "rb") as handle:
            _programs[key] = handle.read(2) == b"#!"
    return 0o755 if _programs[key] else 0o644


def manifest(root: Path) -> List[Tuple[str, Path, int, int]]:
    """Every file that is copied: (name in the archive, where it is here, bytes, mode). Regular files only."""
    out: List[Tuple[str, Path, int, int]] = []

    def take(path: Path, name: str) -> None:
        if path.is_symlink():
            return
        if path.is_dir():
            if path.name in SKIP_DIRS or path.name.endswith(SKIP_SUFFIXES):
                return
            for child in sorted(path.iterdir(), key=lambda p: p.name):
                take(child, name + "/" + child.name)
        elif path.is_file() and path.name not in SKIP_FILES and not path.name.endswith(SKIP_SUFFIXES):
            info = path.stat()
            out.append((name, path, info.st_size, _mode(path, info)))

    for item in ITEMS:
        if (root / item).exists():
            take(root / item, item)
    return out


def bootstrap_facts(root: Path) -> Dict[str, Any]:
    """What scripts/bootstrap.sh and pyproject.toml of this copy say: the steps the script announces, the
    baseline model it names, the Python it needs and the packages it installs."""
    script = (root / "scripts" / "bootstrap.sh").read_text(encoding="utf-8", errors="replace")
    steps = [{"n": int(n), "of": int(of), "title": title.strip()} for n, of, title in re.findall(r'^[ \t]*echo "\[(\d+)/(\d+)\]\s+([^"]+)"', script, re.M)]
    baseline = re.search(r'^BASELINE="([A-Za-z0-9._/-]+)"', script, re.M)
    project = (root / "pyproject.toml").read_text(encoding="utf-8", errors="replace")
    needs = re.search(r'requires-python\s*=\s*">=\s*(\d+)\.(\d+)', project)
    wanted = "".join(found.group(1) for found in (re.search(r"^dependencies\s*=\s*\[(.*?)\]", project, re.S | re.M),
                                                  re.search(r"^dev\s*=\s*\[(.*?)\]", project, re.S | re.M)) if found)   # bootstrap installs ".[dev]"
    packages = [re.split(r"[<>=!~\[ ]", name, maxsplit=1)[0] for name in re.findall(r'"([^"]+)"', wanted)]
    return {"steps": steps, "baseline": baseline.group(1) if baseline else "",
            "python": (int(needs.group(1)), int(needs.group(2))) if needs else (3, 12), "packages": packages,
            "sudo": bool(re.search(r"^\s*sudo\s", script, re.M))}


# The system changes an automatic setup may make, each as the command a person would type for it.
ADMIN_TEXT = {
    "docker-start": ("Start Docker", "sudo systemctl start docker"),
    "docker-group": ("Give {user} access to Docker", "sudo usermod -aG docker {user}"),
    "pkg-python3-venv": ("Install python3-venv", "sudo apt-get install python3-venv"),
    "pkg-tmux": ("Install tmux", "sudo apt-get install tmux"),
}


def admin_commands(actions: List[str], user: str) -> List[str]:
    """The commands of these actions as a person would type them on the Spark. Packages go into one apt-get line."""
    out = [ADMIN_TEXT[a][1].format(user=user or "<account>") for a in actions if a in ADMIN_TEXT and not a.startswith("pkg-")]
    packages = [a[4:] for a in actions if a.startswith("pkg-")]
    if packages:
        out.append("sudo apt-get install " + " ".join(packages))
    return out


def model_cache_name(model_id: str) -> str:
    """The folder name the Hugging Face cache gives a model."""
    return "models--" + model_id.replace("/", "--") if model_id else ""


def write_archive(root: Path, files: List[Tuple[str, Path, int, int]], out: IO[bytes], marker: Dict[str, Any]) -> None:
    """A gzipped tar of the files, with plain owners and modes, and the marker file first."""
    with tarfile.open(fileobj=out, mode="w|gz", format=tarfile.PAX_FORMAT) as tar:
        note = (json.dumps(marker, indent=1, sort_keys=True) + "\n").encode("utf-8")
        info = tarfile.TarInfo(MARKER)
        info.size, info.mode, info.mtime = len(note), 0o644, int(time.time())
        tar.addfile(info, io.BytesIO(note))
        for name, path, _size, mode in files:
            info = tarfile.TarInfo(name)
            stat = path.stat()
            info.size, info.mode, info.mtime = stat.st_size, mode, int(stat.st_mtime)
            with open(path, "rb") as handle:
                tar.addfile(info, handle)


def send(target: sshlink.Target, root: Path, remote_dir: str, timeout: float = 900) -> Tuple[bool, str]:
    """Copy the app into remote_dir on the Spark. Returns (ok, what went wrong in plain words)."""
    files = manifest(root)
    marker = {"copied_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "from_computer": platform.node().split(".")[0],
              "gateway_version": __version__, "files": len(files)}
    from . import update                                         # late: update builds on this module
    record = update.record_of(update.local_files(root))          # what was copied, file by file: a later update compares against it
    marker.update(manifest=record, build=update.build_id(record))
    code, out, err = sshlink.send_archive(target, remote_dir, lambda pipe: write_archive(root, files, pipe, marker), timeout)
    if code == 0 and "copied" in out:
        return True, ""
    if "not-empty" in out:
        return False, "The folder already holds other files, so nothing was copied into it."
    if "not-a-folder" in out:
        return False, "There is a file or a link of that name where the folder should be."
    kind = sshlink.classify(code, err)
    if kind in ("unreachable", "ssh") and not err.strip():
        return False, "The connection to the Spark dropped while the files were being copied."
    detail = (err.strip().splitlines() or [""])[-1][:300]
    return False, detail or "The files could not be copied (exit code %s)." % code


def _size(count: float) -> str:
    for unit, scale in (("GB", 1024 ** 3), ("MB", 1024 ** 2), ("kB", 1024)):
        if count >= scale:
            return ("%.1f" % (count / scale)).rstrip("0").rstrip(".") + " " + unit
    return "%d B" % count


def manual_commands(root: Optional[Path], user: str, address: str, remote_dir: str, resolved: str) -> Dict[str, str]:
    """The same two things as commands a person can run in a terminal on this computer. They sign in
    with the person's own account on the Spark (ssh asks for the password)."""
    where = "%s@%s" % (user, address)
    home_relative = remote_dir[2:] if remote_dir.startswith("~/") else None
    dest = where + ":" + ((home_relative + "/") if home_relative is not None else (remote_dir.rstrip("/") + "/"))
    on_spark = ("~/" + shlex.quote(home_relative)) if home_relative is not None else shlex.quote(remote_dir)
    mark = '"' if windows.NT else "'"                             # the Windows command prompt knows double quotes only
    out = {"setup": "ssh %s %scd %s && scripts/bootstrap.sh%s" % (where, mark, on_spark, mark),
           "log": "ssh %s %stail -n 60 %s/var/install-latest.log%s" % (where, mark, on_spark, mark)}
    if root is not None and windows.NT:                           # no rsync there: the files go as one archive, and get back what Windows does not keep
        items = " ".join(item for item in ITEMS if (root / item).exists())
        out["copy"] = "\n".join(('tar -czf asaw.tgz --exclude __pycache__ -C "%s" %s' % (root, items), "scp asaw.tgz %s:asaw.tgz" % where,
                                 'ssh %s "mkdir -p %s && tar -xzf asaw.tgz -C %s && rm asaw.tgz && chmod +x %s/scripts/*.sh"' % (where, on_spark, on_spark, on_spark)))
    elif root is not None:
        out["copy"] = ("cd %s && rsync -a --relative --exclude __pycache__ --exclude .DS_Store %s %s"
                       % (shlex.quote(str(root)), " ".join(item for item in ITEMS if (root / item).exists()), dest))
    return out


def build_plan(root: Path, spark: Dict[str, Any], address: str, remote_dir: str, facts: Dict[str, Any], keys_place: str,
               model: bool = False) -> Dict[str, Any]:
    """Everything the person is shown before they confirm. `facts` is what PREFLIGHT found on the Spark.

    What the account cannot fix itself but sudo can (Docker access, Docker not running, two packages) is
    not a blocker: it becomes an action of the administrator step, listed in "admin". `model`: the
    baseline model is to be downloaded as part of the setup."""
    files = manifest(root)
    total = sum(size for _name, _path, size, _mode in files)
    boot = bootstrap_facts(root)
    user = facts.get("user") or spark.get("user") or ""
    resolved = str(facts.get("dir") or remote_dir)
    name = spark.get("name") or address
    words = {"dir": resolved, "user": user or "that account", "packages": ", ".join(boot["packages"]) or "its packages", "keys_place": keys_place}

    refresh = bool(facts.get("app_files"))
    steps: List[Dict[str, str]] = [{
        "id": "copy", "title": "Copy the app to the Spark",
        "detail": "%d files, %s, from %s on this computer to %s on %s.%s" % (
            len(files), _size(total), root, resolved, name,
            " The app's files that are already there are replaced by this computer's copies." if refresh else "")}]
    want_model = bool(model) and not facts.get("model_present")
    for step in boot["steps"]:
        text = STEP_TEXT.get(step["title"], "A step of scripts/bootstrap.sh that this dashboard has no description for. Read the script before you confirm.")
        if want_model and step["title"] == "Baseline inference artifacts":
            text = ("Downloads the inference image nvcr.io/nvidia/vllm (about 11 GB) from NVIDIA and the baseline model %s with its draft model "
                    "(about 26 GB) from Hugging Face: %s in all, which can take hours. The model is recorded, not approved or activated: "
                    "that stays a decision in the dashboard." % (boot["baseline"] or "", MODEL_SIZE))
        steps.append({"id": "setup-%d" % step["n"], "title": "Set up, step %d of %d: %s" % (step["n"], step["of"], step["title"]),
                      "detail": text.format(**words)})
    if not boot["steps"]:                                         # never a plan that leaves the setup out
        steps.append({"id": "setup-1", "title": "Set up: run scripts/bootstrap.sh in that folder",
                      "detail": "This copy of the script does not announce its steps, so they cannot be listed here. Read %s before you confirm."
                                % (root / "scripts" / "bootstrap.sh")})
    steps.append({"id": "connect", "title": "Connect",
                  "detail": "Starts the app on the Spark, where it listens on the Spark's own loopback address only, and opens this dashboard on it."})

    checks: List[Dict[str, Any]] = []
    blockers: List[str] = []

    def check(key: str, ok: bool, text: str, fix: str = "", blocks: bool = True) -> None:
        checks.append({"id": key, "ok": bool(ok), "text": text, "fix": fix, "blocks": bool(blocks and not ok)})
        if blocks and not ok:
            blockers.append(text + (" " + fix if fix else ""))

    admin: List[str] = []
    can_admin = bool(facts.get("admin")) and facts.get("sudo_tool") is not False

    def by_admin(action: str, needs: str = "") -> bool:
        """Can the administrator step take care of this? Then it is an action of that step, not a blocker."""
        if not can_admin or (needs and facts.get(needs) is False):
            return False
        if action not in admin:
            admin.append(action)
        return True

    def admin_check(key: str, action: str, text: str, manual: str, needs: str = "") -> None:
        if by_admin(action, needs):
            check(key, False, text, "The setup does this itself, with administrator rights: %s" % ADMIN_TEXT[action][1].format(user=user or "<account>"), blocks=False)
        else:
            why = ("" if facts.get("admin") is None else " %s is not an administrator on the Spark, so this cannot be done from here." % (user or "The account")) if not can_admin else ""
            check(key, False, text + why, manual)

    entries = facts.get("entries")
    if not facts.get("exists"):
        check("folder", bool(facts.get("writable")),
              ("%s does not exist yet and can be created." % resolved) if facts.get("writable")
              else "%s cannot be created: %s has no permission to write in %s." % (resolved, user or "the account", facts.get("parent") or "the folder above it"),
              "" if facts.get("writable") else "Choose a folder in the home of %s (~/...), or create it on the Spark and give it to that account." % (user or "the account"))
    elif not facts.get("is_dir"):
        check("folder", False, "%s exists, but it is a file or a link, not a folder." % resolved, "Choose another folder.")
    elif entries is None:
        check("folder", False, "%s exists, but %s may not look into it." % (resolved, user or "the account"), "Choose another folder.")
    elif entries == 0:
        check("folder", bool(facts.get("writable")), "%s exists and is empty." % resolved if facts.get("writable") else "%s exists, but %s may not write into it." % (resolved, user or "the account"),
              "" if facts.get("writable") else "Choose another folder.")
    elif facts.get("app_files") or facts.get("marker"):
        check("folder", bool(facts.get("writable")),
              "%s already holds the app's files%s. They are replaced by this computer's copies and the setup is run%s."
              % (resolved, " from an installation that did not finish" if facts.get("marker") and not facts.get("set_up") else "",
                 " again; its keys and data are kept" if facts.get("env_file") else ""))
    else:
        sample = ", ".join(facts.get("sample") or [])
        check("folder", False, "%s already holds other files (%s%s), so nothing is copied into it."
              % (resolved, sample, ", ..." if entries > len(facts.get("sample") or []) else ""), "Choose another folder, or empty that one on the Spark.")

    have = tuple(facts.get("python") or (0, 0, 0))
    need = boot["python"]
    check("python", tuple(have[:2]) >= need, "Python %s is on the Spark%s." % (".".join(str(n) for n in have), "" if tuple(have[:2]) >= need else "; the app needs %d.%d or newer" % need),
          "" if tuple(have[:2]) >= need else "Install a newer Python on the Spark first.")
    if facts.get("venv"):
        check("venv", True, "Python on the Spark can create environments.")
    else:
        admin_check("venv", "pkg-python3-venv", "Python on the Spark cannot create environments: its venv module is not installed.",
                    "On the Spark: sudo apt install python3-venv", "apt")
    if not facts.get("docker"):
        check("docker", False, "Docker was not found on the Spark.", "The setup needs it for the sandbox image. Install Docker on the Spark first.")
    elif not facts.get("docker_ok"):
        note = str(facts.get("docker_note") or "")
        if "permission denied" in note.lower() and facts.get("in_docker_group") and facts.get("docker_group") is not False:
            check("docker", False, "%s is in the docker group, but Docker still refuses it (%s)." % (user or "The account", note), "Check Docker's settings on the Spark.")
        elif "permission denied" in note.lower():
            admin_check("docker", "docker-group", "%s may not use Docker on the Spark: the account is not in its docker group. The setup needs Docker for the sandbox image." % (user or "The account"),
                        "In a terminal on the Spark, run: sudo usermod -aG docker %s   Then choose Check again here." % (user or "<account>"), "docker_group")
        elif "cannot connect to the docker daemon" in note.lower():
            admin_check("docker", "docker-start", "Docker is installed on the Spark, but it is not running.", "On the Spark: sudo systemctl start docker", "systemctl")
        else:
            check("docker", False, "Docker on the Spark did not answer%s." % ((" (" + note + ")") if note else ""), "Check Docker on the Spark.")
    else:
        check("docker", True, "Docker works for %s%s." % (user or "the account", "; the image python:3.12-slim is already there" if facts.get("sandbox_image") else ""))
    free = facts.get("free_bytes")
    if isinstance(free, (int, float)):
        check("disk", free >= MIN_FREE_BYTES, "%s are free on the disk of that folder%s." % (_size(free), "" if free >= MIN_FREE_BYTES else "; the installation needs about 2 GB"),
              "" if free >= MIN_FREE_BYTES else "Free some space on the Spark, or choose a folder on another disk.")
    if want_model and isinstance(free, (int, float)) and free < MODEL_FREE_BYTES:
        check("model-disk", False, "%s are free on that disk; the model download needs about 45 GB." % _size(free),
              "Free some space on the Spark, or set it up without the model.")
    if facts.get("other_api") and not facts.get("set_up"):
        check("other", False, "The AI Workforce is already running on this Spark, from another folder than %s." % resolved,
              "Enter the folder it is in, instead of installing a second copy.")
    if facts.get("index") is False:
        check("internet", False, "The Spark could not reach pypi.org just now (%s). The setup downloads Python packages from there, so it would probably stop at its first step."
              % (facts.get("index_note") or "no answer"), "Check the Spark's internet connection.", blocks=False)
    elif facts.get("index"):
        check("internet", True, "The Spark reaches pypi.org, where the Python packages come from.")
    if not facts.get("tmux"):
        if by_admin("pkg-tmux", "apt"):
            check("tmux", False, "tmux is not installed on the Spark; starting the app needs it.",
                  "The setup does this itself, with administrator rights: sudo apt-get install tmux", blocks=False)
        else:
            check("tmux", False, "tmux is not installed on the Spark. The installation works without it, but starting the app afterwards needs it.",
                  "On the Spark: sudo apt install tmux", blocks=False)

    admin.sort(key=list(ADMIN_TEXT).index)                    # always in the same order: Docker first, then the packages
    commands_admin = admin_commands(admin, user)
    if admin:
        steps.insert(0, {"id": "admin", "title": "Prepare the Spark (administrator rights)",
                         "detail": "Runs %s on %s through sudo, with the password of %s. The password is used for these commands only and is not stored."
                                   % ("; ".join(commands_admin), name, user or "the account")})
    model_line = ("The baseline model %s is downloaded (%s), but not approved or activated." % (boot["baseline"], MODEL_SIZE) if want_model else
                  "No model is downloaded. %s is %s on this Spark; until a model is there, approved and active, runs cannot start on it."
                  % (boot["baseline"] or "The baseline model", "already" if facts.get("model_present") else "not"))
    sudo_line = ("Apart from the administrator step, it does not use sudo, install system packages or change Docker's settings." if admin
                 else "It does not use sudo, install system packages or change Docker's settings.")
    not_done = [sudo_line if not boot["sudo"] else "", model_line,
                "Outside %s it writes only to Docker's own image store and to pip's download cache in the home folder of %s." % (resolved, user or "the account"),
                "Nothing on this computer changes, and no other Spark is touched."]
    commands = manual_commands(root, user or spark.get("user") or "", address, remote_dir, resolved)
    return {"spark": {"id": spark.get("id"), "name": name, "address": address, "user": user},
            "path": remote_dir, "resolved": resolved, "home": facts.get("home") or "", "source": str(root),
            "files": len(files), "bytes": total, "size": _size(total), "refresh": refresh, "set_up": bool(facts.get("set_up")),
            "steps": steps, "checks": checks, "blockers": blockers, "not_done": [line for line in not_done if line],
            "admin": admin, "admin_commands": commands_admin,
            "model": {"id": boot["baseline"], "present": bool(facts.get("model_present")), "size": MODEL_SIZE, "chosen": want_model},
            "commands": commands_admin + [commands[key] for key in ("copy", "setup") if key in commands]}


def progress_steps(root: Optional[Path], admin: bool = False, check: bool = False) -> List[Dict[str, str]]:
    """The steps the dashboard shows while an installation runs."""
    boot = bootstrap_facts(root)["steps"] if root is not None else []
    return ([{"id": "check", "title": "Look at the Spark"}] if check else []) + (
        [{"id": "admin", "title": "Prepare the Spark (administrator rights)"}] if admin else []) + (
        [{"id": "copy", "title": "Copy the app to the Spark"}]
            + ([{"id": "setup-%d" % step["n"], "title": step["title"]} for step in boot] or [{"id": "setup-1", "title": "Set up (scripts/bootstrap.sh)"}])
            + [{"id": "connect", "title": "Connect"}])


def failure_help(step_id: str, tail: List[str], user: str) -> str:
    """One more sentence for the failures that have a known cause. Empty when the output says it all."""
    text = "\n".join(tail).lower()
    if step_id == "admin":
        if "not in the sudoers" in text or "not allowed to execute" in text:
            return "%s is not an administrator on the Spark. Ask someone who is to run the commands below there, then set it up again." % (user or "The account")
        if "incorrect password" in text or "sorry, try again" in text or "password is required" in text or "a terminal is required" in text:
            return "sudo did not accept the password. Enter the password of %s on the Spark and set it up again." % (user or "the account")
        if "could not get lock" in text or "unable to acquire the dpkg frontend lock" in text:
            return "Another program on the Spark is installing updates right now. Wait a few minutes, then set it up again."
    if "ensurepip is not available" in text or "no module named venv" in text or "python3-venv" in text:
        return "Python on the Spark cannot create environments. On the Spark: sudo apt install python3-venv, then install again."
    if "permission denied" in text and "docker" in text:
        return ("The account may not use Docker on the Spark: it is not in the docker group. In a terminal on the Spark, run: sudo usermod -aG docker %s   "
                "Then install again; the steps that are done are not repeated from scratch." % (user or "<account>"))
    if "cannot connect to the docker daemon" in text:
        return "Docker is not running on the Spark. Start it there (sudo systemctl start docker), then install again."
    if any(mark in text for mark in ("temporary failure in name resolution", "connection timed out", "could not resolve", "network is unreachable",
                                     "no matching distribution found", "max retries exceeded", "tls handshake timeout", "i/o timeout")):
        return "The Spark could not download what it needs. Check its internet connection, then install again: what is already there is kept."
    if "no space left on device" in text:
        return "The disk of the Spark is full. Free some space there, then install again."
    return ""
