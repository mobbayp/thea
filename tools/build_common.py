"""Build commands and content-based artifact stamps shared by the LLVM hosts."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run_step(cmd: list[str], *, cwd: Path = ROOT, label: str = "") -> float:
    t0 = time.perf_counter()
    res = subprocess.run(cmd, cwd=str(cwd))
    dt = time.perf_counter() - t0
    if res.returncode != 0:
        raise RuntimeError(f"Command failed (exit {res.returncode}): {' '.join(cmd)}")
    if label:
        print(f"  [ok] {label} ({dt:.2f}s)", flush=True)
    return dt


def _content_hash_key(clang: str, flags: list[str], src: Path, deps: list[Path]) -> str:
    h = hashlib.sha256()
    resolved_cc = str(Path(clang).resolve()) if Path(clang).exists() else (shutil.which(clang) or clang)
    h.update(resolved_cc.encode("utf-8"))
    h.update(b"\0")
    for fl in flags:
        h.update(fl.encode("utf-8"))
        h.update(b"\0")
    for p in (src, *deps):
        h.update(str(p.resolve()).encode("utf-8"))
        h.update(b"\0")
        h.update(p.read_bytes())
        h.update(b"\0")
    return h.hexdigest()


def _is_cache_valid(artifact: Path, key: str) -> bool:
    stamp = artifact.with_suffix(artifact.suffix + ".sha256")
    return artifact.is_file() and stamp.is_file() and stamp.read_text(encoding="utf-8").strip() == key


def _write_cache_stamp(artifact: Path, key: str) -> None:
    stamp = artifact.with_suffix(artifact.suffix + ".sha256")
    stamp.write_text(key + "\n", encoding="utf-8")


def default_library_root() -> str:
    return os.environ.get("THEA_LIBRARY_ROOT") or str(ROOT / "library")


def run_capture(cmd: list[str], *, cwd: Path = ROOT) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True)
    if res.returncode != 0:
        raise AssertionError(
            f"Command failed (rc={res.returncode}): {' '.join(cmd)}\n"
            f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        )
    return res
