"""Unified-memory and disk accounting for a single DGX Spark.

On the Spark the GPU and CPU share one pool, so "GPU memory" is system memory.
The estimator is deliberately conservative: it refuses a runtime unless the
engine budget plus every reserve fits inside measured MemTotal.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from ..config import settings

GIB = 1024 ** 3


def meminfo() -> dict[str, float]:
    """Selected /proc/meminfo fields in GiB."""
    out: dict[str, float] = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, _, rest = line.partition(":")
            if key in ("MemTotal", "MemAvailable", "MemFree", "SwapTotal", "SwapFree", "Cached"):
                out[key] = int(rest.split()[0]) * 1024 / GIB
    except OSError:
        pass
    return out


def disk_free_gb(path: Path | None = None) -> float:
    target = path or settings().root
    try:
        return shutil.disk_usage(target).free / GIB
    except OSError:
        return 0.0


def repo_cache_dir(repo_id: str) -> Path:
    return settings().hf_cache / "hub" / ("models--" + repo_id.replace("/", "--"))


def needed_files(siblings: list[dict[str, Any]]) -> tuple[int, list[str]]:
    """(bytes that are needed to run a repository, patterns of what to leave out of the download).

    Some repositories hold the same weights more than once: safetensors files at the top and other
    formats in folders of their own. The engine reads the ones at the top."""
    files = [(str(s.get("rfilename") or ""), int(s.get("size") or 0)) for s in siblings]
    total = sum(size for _name, size in files)
    if not any(name.endswith(".safetensors") and "/" not in name and size > 50e6 for name, size in files):
        return total, []
    folders: dict[str, int] = {}
    for name, size in files:
        if "/" in name and size > 50e6 and name.endswith((".safetensors", ".bin", ".pt", ".pth", ".gguf", ".onnx", ".onnx_data")):
            folders[name.split("/")[0]] = folders.get(name.split("/")[0], 0) + size
    left_out = [f for f in sorted(folders) if folders[f] > 0.5 * sum(size for name, size in files if "/" not in name and name.endswith(".safetensors"))]
    return (sum(size for name, size in files if name.split("/")[0] not in left_out or "/" not in name),
            [f + "/*" for f in left_out if not any(c in f for c in "*?[]")])


def cached_revision(repo_id: str) -> str | None:
    ref = repo_cache_dir(repo_id) / "refs" / "main"
    try:
        return ref.read_text().strip()
    except OSError:
        return None


def snapshot_size_gb(repo_id: str, revision: str | None = None) -> float:
    """Bytes actually on disk for one cached snapshot (symlinks resolved)."""
    rev = revision or cached_revision(repo_id)
    if not rev:
        return 0.0
    snap = repo_cache_dir(repo_id) / "snapshots" / rev
    total = 0
    for root, _dirs, files in os.walk(snap):
        for name in files:
            try:
                total += os.stat(os.path.join(root, name)).st_size
            except OSError:
                continue
    return total / GIB


def snapshot_files(repo_id: str, revision: str | None = None) -> list[dict[str, Any]]:
    """File name, size and content hash (LFS blobs are named by their SHA-256)."""
    rev = revision or cached_revision(repo_id)
    if not rev:
        return []
    snap = repo_cache_dir(repo_id) / "snapshots" / rev
    rows: list[dict[str, Any]] = []
    for root, _dirs, files in os.walk(snap):
        for name in sorted(files):
            p = Path(root) / name
            try:
                blob = os.path.basename(os.readlink(p)) if p.is_symlink() else None
                rows.append({"file": str(p.relative_to(snap)), "bytes": p.stat().st_size, "blob": blob})
            except OSError:
                continue
    return rows


def gpu_power_watts() -> float | None:
    """Instantaneous GPU rail power, if nvidia-smi reports it."""
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=power.draw", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=5).stdout.strip().splitlines()
        return float(out[0]) if out else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def estimate_fit(weights_gb: float, gpu_memory_utilization: float | None = None,
                 mem: dict[str, float] | None = None, engine_currently_resident_gb: float = 0.0) -> dict[str, Any]:
    """Project the footprint of one model runtime and decide whether it is safe to load.

    engine_budget    = what the inference engine reserves (weights + KV cache + activations)
    required_total   = engine_budget + engine host overhead + control plane + sandbox + OS margin
    """
    cfg = settings()
    mem = mem or meminfo()
    total = mem.get("MemTotal", 0.0)
    available = mem.get("MemAvailable", 0.0) + engine_currently_resident_gb
    reserves = {
        "runtime_overhead_gb": float(cfg.get("memory.runtime_overhead_gb", 6)),
        "control_plane_gb": float(cfg.get("memory.control_plane_gb", 2)),
        "sandbox_reserve_gb": float(cfg.get("memory.sandbox_reserve_gb", 4)),
        "os_margin_gb": float(cfg.get("memory.os_margin_gb", 8)),
    }
    min_kv = float(cfg.get("memory.min_kv_cache_gb", 4))
    activation = 2.0
    if gpu_memory_utilization:
        engine_budget = gpu_memory_utilization * total
        basis = f"gpu_memory_utilization {gpu_memory_utilization} x MemTotal {total:.1f} GiB"
    else:
        engine_budget = weights_gb * 1.1 + min_kv + activation
        basis = "no engine fraction known: weights x 1.1 + minimum KV cache + activations"
    kv_available = engine_budget - weights_gb - activation
    required_total = engine_budget + sum(reserves.values())
    reasons: list[str] = []
    if total <= 0:
        reasons.append("cannot read MemTotal")
    if kv_available < min_kv:
        reasons.append(f"only {kv_available:.1f} GiB left for KV cache (minimum {min_kv:.0f} GiB)")
    if required_total > total:
        reasons.append(f"needs {required_total:.1f} GiB but the device has {total:.1f} GiB")
    need_now = engine_budget + reserves["runtime_overhead_gb"]
    if need_now > available:
        reasons.append(f"needs {need_now:.1f} GiB free now but only {available:.1f} GiB is available")
    return {
        "fits": not reasons,
        "reasons": reasons,
        "basis": basis,
        "mem_total_gb": round(total, 1),
        "mem_available_gb": round(mem.get("MemAvailable", 0.0), 1),
        "weights_gb": round(weights_gb, 1),
        "engine_budget_gb": round(engine_budget, 1),
        "kv_cache_budget_gb": round(kv_available, 1),
        "reserves_gb": reserves,
        "required_total_gb": round(required_total, 1),
        "headroom_gb": round(total - required_total, 1),
    }
