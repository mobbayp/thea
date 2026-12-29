#!/usr/bin/env python3
"""Reproducible, zero-leak public release archive packager & standalone verifier for Thea.

Builds a standalone, relocatable prebuilt binary release archive:
  - macOS / Linux: `thea-v<ver>-<os>-<arch>.tar.gz` + `.sha256`
  - Windows:       `thea-v<ver>-<os>-<arch>.zip`    + `.sha256`

Design guarantees:
  1. STRICT ALLOWLIST ONLY — only public binaries, cached runtime objects,
     clean launchers, public CLI/build helpers, stdlib modules & shims,
     runtime C/H rebuild sources, examples, editors, README.md, and optional LICENSE.
  2. HARD DENYLIST ASSERTION — fails loudly if any private/internal/intermediate
     path or developer home path ever appears.
  3. BIT-FOR-BIT REPRODUCIBILITY — sorted POSIX paths, normalized permissions
     (`0755` / `0644`), zeroed uid/gid/uname/gname, and deterministic timestamps
     (`SOURCE_DATE_EPOCH`, defaulting to 0 for tar/gzip and DOS epoch 1980-01-01 for zip).
  4. BUILT-IN `--verify` MODE — unpacks the archive into a fresh temp directory
     outside the repository, installs via `tools/install.sh` (Unix), and proves
     `thea --version`, `thea doctor --json`, `thea check --json`, `thea run`, and
     `thea build --release` work 100% standalone.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import datetime as _dt
import fnmatch
import gzip
import hashlib
import io
import json
import os
import platform
from pathlib import Path, PurePosixPath
import re
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]

DEFAULT_VERSION = "0.1.0"
DOS_EPOCH_TIMESTAMP = 315532800  # 1980-01-01 00:00:00 UTC (minimum valid ZIP DOS timestamp)

# Target OS -> repository build subdirectory
OS_BUILD_SUBDIR: dict[str, str] = {
    "darwin": "mac",
    "linux": "linux",
    "windows": "win",
}

# Required native binaries per OS (packaged directly under `bin/`)
REQUIRED_BINARIES: dict[str, tuple[str, ...]] = {
    "darwin": ("thea", "thea-compiler", "thea-tooling"),
    "linux": ("thea", "thea-compiler", "thea-tooling"),
    "windows": ("thea.exe", "thea-compiler.exe", "thea-tooling.exe"),
}

# Optional native binaries per OS (packaged directly under `bin/` when present)
OPTIONAL_BINARIES: dict[str, tuple[str, ...]] = {
    "darwin": ("thea-fast-m6", "thea-direct-x64", "thea-direct-a64", "libthea_runtime_mac.dylib"),
    "linux": ("thea-fast-linux", "thea-direct-x64", "thea-direct-a64"),
    "windows": ("thea-fast-win.exe", "thea-direct-x64.exe", "thea_runtime_win.dll"),
}

# Allowlisted cached runtime object / bitcode stems under `build/<os>/obj/`
ALLOWLISTED_RUNTIME_OBJ_STEMS: frozenset[str] = frozenset(
    {
        "thea_llvm_runtime",
        "callback_scope",
        "threads",
        "sys",
        "sys_tls",
        "cuda_bridge",
        "owned_buffer",
        "arena",
        "thea_metal_runtime",
        "thea_metal_stub",
        "sqlite_adapter",
        "http_adapter",
    }
)

ALLOWLISTED_OBJ_SUFFIXES: dict[str, tuple[str, ...]] = {
    "darwin": (".o", ".bc", ".o.sha256", ".bc.sha256"),
    "linux": (".o", ".bc", ".o.sha256", ".bc.sha256"),
    "windows": (".obj", ".bc", ".obj.sha256", ".bc.sha256"),
}

# Public non-Python runtime support & install files under `tools/`
PUBLIC_TOOL_FILES: tuple[str, ...] = (
    "tools/install.sh",
    "tools/windows_utf8.manifest",
)

# Optional public tool files packaged gracefully when present (zero Python CLI wrappers)
OPTIONAL_PUBLIC_TOOL_FILES: tuple[str, ...] = ()

OPTIONAL_PUBLIC_TOOL_DIRS: dict[str, frozenset[str]] = {
    "tools/debug": frozenset(
        {".py", ".gdb", ".lldb", ".md", ".txt", ".json", ".natvis", ".sh", ".th"}
    ),
}

# Runtime C/H sources needed ONLY for cross/runtime rebuilds
RUNTIME_C_SOURCES: tuple[str, ...] = (
    "src/compiler/codegen/llvm/runtime/thea_llvm_runtime.c",
    "src/bridge/ffi/sys.c",
    "src/bridge/ffi/threads.c",
    "src/bridge/ffi/threads.h",
    "src/bridge/ffi/callback_scope.c",
    "src/bridge/ffi/callback_scope.h",
    "src/bridge/ffi/cuda_bridge.c",
)

ALLOWLISTED_SRC_DIRS: frozenset[str] = frozenset(
    parent.as_posix()
    for rel in RUNTIME_C_SOURCES
    for parent in PurePosixPath(rel).parents
    if parent.as_posix() not in ("", ".")
)

STDLIB_MODULE_COUNT = 125

# Required C/ObjC runtime shims inside `library/`
REQUIRED_LIBRARY_SHIMS: tuple[str, ...] = (
    "library/metal/thea_metal_runtime.m",
    "library/metal/thea_metal_stub.c",
    "library/memory/arena.c",
    "library/memory/owned_buffer.c",
    "library/data/sqlite_adapter.c",
    "library/net/http_adapter.c",
)

LIBRARY_ALLOWED_EXTS: frozenset[str] = frozenset({".th", ".c", ".h", ".m"})
EXAMPLES_ALLOWED_EXTS: frozenset[str] = frozenset(
    {".th", ".thea", ".theaproj", ".md", ".txt", ".py", ".json", ".dl", ".mica", ".bmc", ".toml"}
)
EDITORS_ALLOWED_EXTS: frozenset[str] = frozenset(
    {".js", ".json", ".md", ".py", ".snippet", ".th", ".ts", ".css", ".html", ".svg", ".png"}
)

EXECUTABLE_REL_PATHS: frozenset[str] = frozenset(
    {
        "bin/thea",
        "tools/install.sh",
    }
)

# Hard denylist rules checked against every candidate & archived member path.
DENYLIST_PREFIXES: tuple[str, ...] = (
    "src/self/",
    "src/mind/",
    "archive/",
    "docs/research/",
    "bootstrap/",
    "tests/",
    "benchmarks/",
    ".git/",
    ".github/",
)

DENYLIST_EXACT_REL: frozenset[str] = frozenset(
    {
        "development.md",
        "AGENTS.md",
        "CLAUDE.md",
        "build/mac/thea-self-m6",
        "build/mac/thea-self-pure-m6",
        "build/mac/thea-self",
        "build/linux/thea-self",
        "build/win/thea-self.exe",
        "build/mac/libthea_llvm_m6.dylib",
        "tools/thea_mac.py",
        "tools/thea_linux.py",
        "tools/thea_win.py",
        "tools/thea_project.py",
        "tools/compiler_diagnostics.py",
        "tools/build_macos.py",
        "tools/build_linux.py",
        "tools/build_windows.py",
        "tools/build_common.py",
    }
)

DENYLIST_SEGMENT_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        "__pycache__",
        ".DS_Store",
        ".mcp-jobs",
        "node_modules",
        ".env",
    }
)

DENYLIST_BASENAME_GLOBS: tuple[str, ...] = (
    "*.lora",
    "stage*.ll",
    "thea-compiler-stage*",
    "thea-self*",
    "thea-tooling.ll",
    "*.pyc",
    "*.pyo",
    "*.dSYM",
    "*.pdb",
    "*.stat",
)

# Case-folded denylist tables so macOS APFS / Windows NTFS case variants cannot bypass checks.
_DENYLIST_PREFIXES_LOWER: tuple[str, ...] = tuple(p.lower() for p in DENYLIST_PREFIXES)
_DENYLIST_EXACT_REL_LOWER: frozenset[str] = frozenset(p.lower() for p in DENYLIST_EXACT_REL)
_DENYLIST_SEGMENT_NAMES_LOWER: frozenset[str] = frozenset(s.lower() for s in DENYLIST_SEGMENT_NAMES)
_DENYLIST_BASENAME_GLOBS_LOWER: tuple[str, ...] = tuple(g.lower() for g in DENYLIST_BASENAME_GLOBS)

# Generic path/content markers that must NEVER appear in archive paths or file payloads.
# Host-specific paths (home dir, repo root, current username/hostname) are added dynamically.
FORBIDDEN_PATH_SUBSTRINGS_LOWER: tuple[str, ...] = (
    "thea-wt-",
)

FORBIDDEN_CONTENT_MARKERS_LOWER: tuple[bytes, ...] = (
    b"thea-wt-",
)

# Generic developer home directory path patterns (macOS /Users/<name>/, Linux /home/<name>/,
# Windows C:\Users\<name>\ or C:/Users/<name>/, case-insensitive across all path components).
FORBIDDEN_HOME_PATH_STR_RE = re.compile(
    r"(?i)(?:^|[^a-z0-9_])(?:[/\\]?users[/\\]|[/\\]?home[/\\]|[a-z]:[/\\]users[/\\])[a-z_][a-z0-9._-]*(?:[/\\]|$)"
)
FORBIDDEN_HOME_PATH_BYTES_RE = re.compile(
    rb"(?i)(?:^|[^a-z0-9_])(?:/users/|/home/|[a-z]:[/\\]users[/\\]|\\users\\|\\home\\)[a-z_][a-z0-9._-]*(?:[/\\\x00\"'\s,;)\]]|$)"
)

_GENERIC_HOST_OR_USER_NAMES: frozenset[str] = frozenset(
    {
        "root",
        "user",
        "admin",
        "administrator",
        "runner",
        "builder",
        "build",
        "ci",
        "github",
        "actions",
        "localhost",
        "ubuntu",
        "linux",
        "darwin",
        "macos",
        "windows",
        "thea",
        "test",
        "default",
        "guest",
        "nobody",
    }
)


def build_dynamic_path_markers(repo_root: Path = ROOT) -> tuple[str, ...]:
    """Collect lowercase host/developer path markers for the current build environment."""
    markers: list[str] = list(FORBIDDEN_PATH_SUBSTRINGS_LOWER)
    for base_path in (repo_root.resolve(), Path.home().resolve()):
        for cand in (base_path.as_posix(), str(base_path)):
            low = cand.lower().replace("\\", "/")
            if len(low) > 4:
                markers.append(low)
    for env_key in ("USER", "USERNAME"):
        raw_u = os.environ.get(env_key, "").strip().lower()
        if raw_u:
            markers.extend(
                (
                    f"/users/{raw_u}",
                    f"users/{raw_u}",
                    f"/home/{raw_u}",
                    f"home/{raw_u}",
                )
            )
    raw_host = socket.gethostname().strip().lower()
    for host_cand in {raw_host, raw_host.split(".")[0]}:
        if len(host_cand) >= 4 and host_cand not in _GENERIC_HOST_OR_USER_NAMES:
            markers.append(host_cand)
    return tuple(dict.fromkeys(markers))


def build_dynamic_content_markers(repo_root: Path = ROOT) -> tuple[bytes, ...]:
    """Collect lowercase byte leak markers for the current build environment."""
    markers: list[bytes] = list(FORBIDDEN_CONTENT_MARKERS_LOWER)
    for base_path in (repo_root.resolve(), Path.home().resolve()):
        for cand in (base_path.as_posix(), str(base_path), str(base_path).replace("/", "\\")):
            if len(cand) > 4:
                markers.append(cand.lower().encode("utf-8"))
    for env_key in ("USER", "USERNAME"):
        raw_u = os.environ.get(env_key, "").strip().lower()
        if raw_u:
            u_b = raw_u.encode("utf-8")
            markers.extend(
                (
                    b"/users/" + u_b,
                    b"\\users\\" + u_b,
                    b"/home/" + u_b,
                    b"\\home\\" + u_b,
                )
            )
    raw_host = socket.gethostname().strip().lower()
    for host_cand in {raw_host, raw_host.split(".")[0]}:
        if len(host_cand) >= 4 and host_cand not in _GENERIC_HOST_OR_USER_NAMES:
            markers.append(host_cand.encode("utf-8"))
    return tuple(dict.fromkeys(markers))


class ReleasePackagingError(RuntimeError):
    """Raised on any allowlist/denylist, packaging, or verification violation."""


@dataclass(frozen=True)
class ArchiveEntry:
    rel_path: str  # POSIX path relative to package root (e.g. "bin/thea")
    src_path: Path | None  # Disk source path, or None when raw_bytes is provided
    mode: int  # Normalized POSIX mode: 0o755 or 0o644
    raw_bytes: bytes | None = None

    def read_bytes(self) -> bytes:
        if self.raw_bytes is not None:
            return self.raw_bytes
        assert self.src_path is not None
        return self.src_path.read_bytes()


def detect_host_os() -> str:
    sys_name = platform.system().lower()
    if sys_name == "darwin":
        return "darwin"
    if sys_name == "linux":
        return "linux"
    if sys_name == "windows" or sys.platform == "win32":
        return "windows"
    raise ReleasePackagingError(f"Unsupported host OS: {platform.system()!r}")


def detect_host_arch() -> str:
    machine = platform.machine().lower()
    if machine in ("arm64", "aarch64"):
        return "arm64"
    if machine in ("x86_64", "amd64"):
        return "x86_64"
    raise ReleasePackagingError(f"Unsupported host architecture: {platform.machine()!r}")


def detect_default_version(repo_root: Path = ROOT) -> str:
    cli_main = repo_root / "tools" / "cli" / "main.th"
    if cli_main.is_file():
        text = cli_main.read_text(encoding="utf-8", errors="ignore")
        m = re.search(r'THEA_VERSION\s*=\s*"thea\s+([0-9]+\.[0-9]+\.[0-9]+[^"\s]*)', text)
        if m:
            return m.group(1)
    return DEFAULT_VERSION


def normalize_version(raw: str) -> str:
    ver = raw.strip()
    if ver.startswith(("v", "V")):
        ver = ver[1:]
    if not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z._-]*", ver):
        raise ReleasePackagingError(f"Invalid release version string: {raw!r}")
    return ver


def normalize_rel_posix(path_str: str) -> str:
    return path_str.replace("\\", "/")


def check_member_denylist(
    member_path: str,
    *,
    top_prefix: str | None = None,
    is_dir: bool = False,
    repo_root: Path = ROOT,
) -> None:
    """Fail loudly if a path violates any hard denylist or path-safety rule."""
    if not member_path or any(ch in member_path for ch in ("\x00", "\r", "\n")):
        raise ReleasePackagingError(f"DENYLIST VIOLATION: control/empty archive path forbidden: {member_path!r}")

    norm = normalize_rel_posix(member_path)
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        raise ReleasePackagingError(f"DENYLIST VIOLATION: absolute/drive archive path forbidden: {member_path!r}")
    if not is_dir and norm.endswith("/"):
        raise ReleasePackagingError(f"DENYLIST VIOLATION: trailing slash on non-directory member: {member_path!r}")

    stripped = norm.rstrip("/")
    raw_segments = stripped.split("/") if stripped else []
    if not raw_segments or any(seg in ("", ".", "..") for seg in raw_segments):
        raise ReleasePackagingError(
            f"DENYLIST VIOLATION: path traversal or non-canonical segment forbidden: {member_path!r}"
        )

    # Check raw member path for leaked home/user/host/worktree paths (case-insensitive)
    lowered = stripped.lower()
    for bad_sub in build_dynamic_path_markers(repo_root):
        if bad_sub in lowered:
            raise ReleasePackagingError(
                f"DENYLIST VIOLATION: private path marker {bad_sub!r} leaked: {member_path!r}"
            )
    home_match = FORBIDDEN_HOME_PATH_STR_RE.search(stripped)
    if home_match:
        raise ReleasePackagingError(
            f"DENYLIST VIOLATION: developer home path pattern {home_match.group(0)!r} leaked: {member_path!r}"
        )

    # Strip archive top-level directory prefix if provided
    rel = stripped
    if top_prefix is not None:
        clean_prefix = top_prefix.rstrip("/")
        prefix_slash = clean_prefix + "/"
        if rel == clean_prefix:
            if not is_dir:
                raise ReleasePackagingError(
                    f"DENYLIST VIOLATION: non-directory member collides with top-level prefix {top_prefix!r}"
                )
            return
        if not rel.startswith(prefix_slash):
            raise ReleasePackagingError(
                f"DENYLIST VIOLATION: archive member {member_path!r} escapes top-level prefix {top_prefix!r}"
            )
        rel = rel[len(prefix_slash) :]

    rel_parts = rel.split("/") if rel else []
    if not rel_parts:
        return
    rel_lower = rel.lower()

    for seg in rel_parts:
        seg_l = seg.lower()
        if seg_l in _DENYLIST_SEGMENT_NAMES_LOWER:
            raise ReleasePackagingError(
                f"DENYLIST VIOLATION: forbidden path segment {seg!r} in {member_path!r}"
            )
        for pat_l in _DENYLIST_BASENAME_GLOBS_LOWER:
            if fnmatch.fnmatchcase(seg_l, pat_l):
                raise ReleasePackagingError(
                    f"DENYLIST VIOLATION: forbidden filename pattern {pat_l!r} matched {member_path!r}"
                )

    for bad_prefix_l in _DENYLIST_PREFIXES_LOWER:
        if rel_lower.startswith(bad_prefix_l) or rel_lower == bad_prefix_l.rstrip("/"):
            raise ReleasePackagingError(
                f"DENYLIST VIOLATION: forbidden directory prefix {bad_prefix_l!r} in {member_path!r}"
            )

    if rel_lower in _DENYLIST_EXACT_REL_LOWER:
        raise ReleasePackagingError(f"DENYLIST VIOLATION: forbidden file {rel!r} in {member_path!r}")

    # Extra guard: only allow the exact 7 C/H runtime files (and their ancestor dirs) inside `src/`
    if rel_lower.startswith("src/") or rel_lower == "src":
        if is_dir:
            if rel not in ALLOWLISTED_SRC_DIRS:
                raise ReleasePackagingError(
                    f"DENYLIST VIOLATION: non-allowlisted directory under src/: {rel!r}"
                )
        elif rel not in RUNTIME_C_SOURCES:
            raise ReleasePackagingError(
                f"DENYLIST VIOLATION: non-allowlisted file under src/: {rel!r}"
            )


def validate_archive_members(members: list[str], *, top_prefix: str | None = None) -> None:
    """Validate an entire archive member list against the hard denylist."""
    for m in members:
        check_member_denylist(m, top_prefix=top_prefix)


def _find_host_clang(target_os: str) -> str | None:
    tools_dir = str(ROOT / "tools")
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    try:
        if target_os == "darwin":
            import build_macos

            return build_macos.find_clang()
        if target_os == "linux":
            import build_linux

            return build_linux.find_clang()
        if target_os == "windows":
            import build_windows

            return build_windows.find_clang()
    except Exception:
        return None
    return None


def _sanitize_runtime_bitcode(
    bc_path: Path,
    *,
    repo_root: Path,
    target_os: str,
) -> bytes:
    """Ensure `thea_llvm_runtime.bc` never leaks absolute builder paths (e.g. `<home>`).

    `build_{macos,linux,windows}.py` passes an absolute source path to `clang -emit-llvm`,
    which LLVM records in the bitcode `source_filename` metadata. If we detect the
    repository or home path inside the bitcode and we are packaging on the matching host OS,
    re-emit `thea_llvm_runtime.bc` cleanly using relative `src/...` paths in a temp file
    (without mutating the repo's `build/` tree).
    """
    raw = bc_path.read_bytes()
    leaked_markers_lower = build_dynamic_content_markers(repo_root)

    raw_lower = raw.lower()
    if not any(marker in raw_lower for marker in leaked_markers_lower) and not FORBIDDEN_HOME_PATH_BYTES_RE.search(raw):
        return raw

    if target_os != detect_host_os():
        raise ReleasePackagingError(
            f"Bitcode {bc_path} embeds a host-specific path and cannot be re-emitted for cross-OS {target_os}"
        )

    clang = _find_host_clang(target_os)
    if clang is None:
        raise ReleasePackagingError(
            f"Bitcode {bc_path} embeds a host-specific path and clang was not found to sanitize it"
        )

    rel_src = "src/compiler/codegen/llvm/runtime/thea_llvm_runtime.c"
    rel_ffi = "src/bridge/ffi"
    if target_os == "darwin":
        flags = [
            "-std=c11",
            "-O3",
            "-mcpu=native",
            "-ffp-contract=off",
            "-fno-fast-math",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-flto=thin",
            "-emit-llvm",
            "-ffile-compilation-dir=.",
            f"-I{rel_ffi}",
        ]
    elif target_os == "linux":
        import build_linux

        flags = [
            "-std=c11",
            "-O3",
            "-fPIC",
            *build_linux.llvm_target_simd_flags(build_linux.HOST_TRIPLE),
            "-ffp-contract=off",
            "-fno-fast-math",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-flto=thin",
            "-emit-llvm",
            "-ffile-compilation-dir=.",
            f"-I{rel_ffi}",
        ]
    else:
        flags = [
            "-std=c11",
            "-O3",
            "-mavx2",
            "-ffp-contract=off",
            "-fno-fast-math",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-flto=thin",
            "-emit-llvm",
            "-ffile-compilation-dir=.",
            f"-I{rel_ffi}",
        ]

    with tempfile.TemporaryDirectory(prefix="thea-clean-bc-") as td:
        out_bc = Path(td) / "thea_llvm_runtime.bc"
        res = subprocess.run(
            [clang, *flags, "-c", rel_src, "-o", str(out_bc)],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
        )
        if res.returncode != 0:
            raise ReleasePackagingError(
                f"Failed to emit path-sanitized runtime bitcode (rc={res.returncode}):\n{res.stderr}"
            )
        clean_bytes = out_bc.read_bytes()

    clean_lower = clean_bytes.lower()
    if any(marker in clean_lower for marker in leaked_markers_lower) or FORBIDDEN_HOME_PATH_BYTES_RE.search(clean_bytes):
        raise ReleasePackagingError("Sanitized thea_llvm_runtime.bc still contains a host path")
    return clean_bytes


def _assert_regular_no_symlink(path: Path, *, boundary: Path | None = None) -> None:
    """Reject symlinks and any path escaping its allowed root boundary."""
    if path.is_symlink():
        raise ReleasePackagingError(f"Symlink forbidden in release input: {path}")
    if boundary is not None:
        resolved_boundary = boundary.resolve()
        cur = path
        while cur != boundary and cur.parent != cur:
            if cur.is_symlink():
                raise ReleasePackagingError(f"Symlink component forbidden in release input: {cur}")
            cur = cur.parent
        resolved = path.resolve()
        try:
            resolved.relative_to(resolved_boundary)
        except ValueError as exc:
            raise ReleasePackagingError(
                f"Release input escapes allowed root {resolved_boundary}: {path} -> {resolved}"
            ) from exc


def _is_allowlisted_obj_file(filename: str, target_os: str) -> bool:
    for suffix in ALLOWLISTED_OBJ_SUFFIXES[target_os]:
        if filename.endswith(suffix):
            stem = filename[: -len(suffix)]
            if stem in ALLOWLISTED_RUNTIME_OBJ_STEMS:
                return True
    return False


def _collect_tree(
    repo_root: Path,
    subdir: str,
    allowed_exts: frozenset[str],
    entries: list[ArchiveEntry],
    *,
    executable_exts: frozenset[str] = frozenset(),
) -> None:
    base = repo_root / subdir
    if base.is_symlink():
        raise ReleasePackagingError(f"Symlink directory forbidden in release input: {base}")
    if not base.is_dir():
        raise ReleasePackagingError(f"Required directory missing: {base}")
    for path in sorted(base.rglob("*"), key=lambda p: p.as_posix()):
        rel = path.relative_to(repo_root).as_posix()
        rel_parts = PurePosixPath(rel).parts
        if any(seg.lower() in _DENYLIST_SEGMENT_NAMES_LOWER for seg in rel_parts):
            continue
        if path.is_symlink():
            raise ReleasePackagingError(f"Symlink forbidden in release tree {subdir}/: {path}")
        if not path.is_file():
            continue
        if path.suffix.lower() not in allowed_exts:
            continue
        _assert_regular_no_symlink(path, boundary=base)
        mode = 0o755 if path.suffix.lower() in executable_exts else 0o644
        entries.append(ArchiveEntry(rel_path=rel, src_path=path, mode=mode))


def collect_allowlisted_entries(
    *,
    repo_root: Path = ROOT,
    target_os: str,
    build_dir: Path | None = None,
) -> list[ArchiveEntry]:
    """Collect the strict allowlist of release files and assert zero denylist leaks."""
    if target_os not in OS_BUILD_SUBDIR:
        raise ReleasePackagingError(f"Unsupported target OS: {target_os!r} (expected darwin, linux, or windows)")

    build_sub = OS_BUILD_SUBDIR[target_os]
    resolved_build_dir = build_dir.resolve() if build_dir is not None else (repo_root / "build" / build_sub)
    if not resolved_build_dir.is_dir():
        raise ReleasePackagingError(
            f"Build directory not found: {resolved_build_dir} "
            f"(build the compiler first via tools/build_*.py --self-host)"
        )

    entries: list[ArchiveEntry] = []

    # 1. Built native binaries directly under `bin/` (required + optional)
    for bin_name in REQUIRED_BINARIES[target_os]:
        src = resolved_build_dir / bin_name
        if src.is_symlink():
            raise ReleasePackagingError(f"Symlink binary forbidden: {src}")
        if not src.is_file():
            raise ReleasePackagingError(f"Required native binary missing: {src}")
        _assert_regular_no_symlink(src, boundary=resolved_build_dir)
        entries.append(
            ArchiveEntry(
                rel_path=f"bin/{bin_name}",
                src_path=src,
                mode=0o755,
            )
        )

    for bin_name in OPTIONAL_BINARIES[target_os]:
        src = resolved_build_dir / bin_name
        if src.is_symlink():
            raise ReleasePackagingError(f"Symlink optional binary forbidden: {src}")
        if src.is_file():
            _assert_regular_no_symlink(src, boundary=resolved_build_dir)
            entries.append(
                ArchiveEntry(
                    rel_path=f"bin/{bin_name}",
                    src_path=src,
                    mode=0o755,
                )
            )

    # 2. Cached runtime objects + `thea_llvm_runtime.bc`
    obj_dir = resolved_build_dir / "obj"
    if obj_dir.is_symlink():
        raise ReleasePackagingError(f"Symlink obj directory forbidden: {obj_dir}")
    if not obj_dir.is_dir():
        raise ReleasePackagingError(f"Cached runtime object directory missing: {obj_dir}")
    bc_found = False
    obj_count = 0
    for child in sorted(obj_dir.iterdir(), key=lambda p: p.name):
        if not _is_allowlisted_obj_file(child.name, target_os):
            continue
        if child.is_symlink():
            raise ReleasePackagingError(f"Symlink runtime object forbidden: {child}")
        if not child.is_file():
            continue
        _assert_regular_no_symlink(child, boundary=obj_dir)
        rel = f"build/{build_sub}/obj/{child.name}"
        if child.name == "thea_llvm_runtime.bc":
            bc_found = True
            clean_bc = _sanitize_runtime_bitcode(child, repo_root=repo_root, target_os=target_os)
            entries.append(ArchiveEntry(rel_path=rel, src_path=None, mode=0o644, raw_bytes=clean_bc))
        else:
            if child.suffix in (".o", ".obj"):
                obj_count += 1
            entries.append(ArchiveEntry(rel_path=rel, src_path=child, mode=0o644))

    if not bc_found:
        raise ReleasePackagingError(f"Required ThinLTO runtime bitcode missing: {obj_dir / 'thea_llvm_runtime.bc'}")
    if obj_count == 0:
        raise ReleasePackagingError(f"No allowlisted runtime object files found in: {obj_dir}")

    # 3. Optional Windows `bin/thea.cmd` shim alongside native `bin/thea.exe`
    #    (On Unix, `bin/thea` is already the native Mach-O/ELF binary!)
    if target_os == "windows":
        launcher_rel = "bin/thea.cmd"
        launcher_src = repo_root / launcher_rel
        if not launcher_src.is_file() or launcher_src.is_symlink():
            raise ReleasePackagingError(f"Windows launcher missing or symlink: {launcher_src}")
        _assert_regular_no_symlink(launcher_src, boundary=repo_root)
        entries.append(ArchiveEntry(rel_path=launcher_rel, src_path=launcher_src, mode=0o644))

    # 4. Public runtime/driver Python helpers & install script (required + optional)
    for rel in PUBLIC_TOOL_FILES:
        src = repo_root / rel
        if not src.is_file() or src.is_symlink():
            raise ReleasePackagingError(f"Required public tool helper missing or symlink: {src}")
        _assert_regular_no_symlink(src, boundary=repo_root)
        mode = 0o755 if rel in EXECUTABLE_REL_PATHS else 0o644
        entries.append(ArchiveEntry(rel_path=rel, src_path=src, mode=mode))

    for rel in OPTIONAL_PUBLIC_TOOL_FILES:
        src = repo_root / rel
        if src.is_symlink():
            raise ReleasePackagingError(f"Symlink optional tool helper forbidden: {src}")
        if src.is_file():
            _assert_regular_no_symlink(src, boundary=repo_root)
            mode = 0o755 if rel in EXECUTABLE_REL_PATHS else 0o644
            entries.append(ArchiveEntry(rel_path=rel, src_path=src, mode=mode))

    for opt_subdir, opt_exts in OPTIONAL_PUBLIC_TOOL_DIRS.items():
        opt_base = repo_root / opt_subdir
        if opt_base.is_symlink():
            raise ReleasePackagingError(f"Symlink optional tool directory forbidden: {opt_base}")
        if opt_base.is_dir():
            _collect_tree(
                repo_root,
                opt_subdir,
                opt_exts,
                entries,
                executable_exts=frozenset({".sh"}),
            )

    # 5. Stdlib `library/**` (.th modules + C/ObjC shims)
    lib_start = len(entries)
    _collect_tree(repo_root, "library", LIBRARY_ALLOWED_EXTS, entries)
    lib_rels = {e.rel_path for e in entries[lib_start:]}
    th_count = sum(1 for r in lib_rels if r.endswith(".th"))
    if any(r.count("/") == 1 for r in lib_rels):
        raise ReleasePackagingError("All shipped library files must be inside domain directories")
    if th_count != STDLIB_MODULE_COUNT:
        raise ReleasePackagingError(f"Expected {STDLIB_MODULE_COUNT} stdlib .th modules in library/, found {th_count}")
    for shim in REQUIRED_LIBRARY_SHIMS:
        if shim not in lib_rels:
            raise ReleasePackagingError(f"Required library runtime shim missing: {shim}")

    # 6. Runtime C/H sources needed for cross/runtime rebuilds ONLY
    for rel in RUNTIME_C_SOURCES:
        src = repo_root / rel
        if not src.is_file() or src.is_symlink():
            raise ReleasePackagingError(f"Required runtime C/H source missing or symlink: {src}")
        _assert_regular_no_symlink(src, boundary=repo_root)
        entries.append(ArchiveEntry(rel_path=rel, src_path=src, mode=0o644))

    # 7. Examples, editors, README.md, optional LICENSE
    _collect_tree(repo_root, "examples", EXAMPLES_ALLOWED_EXTS, entries)
    _collect_tree(repo_root, "editors", EDITORS_ALLOWED_EXTS, entries)

    # The repository README links to compiler sources, docs and benchmarks
    # outside the binary archive. Ship a guide for the extracted tree.
    readme_src = repo_root / "tools" / "release-readme.md"
    if not readme_src.is_file() or readme_src.is_symlink():
        raise ReleasePackagingError(f"Required release guide missing or symlink: {readme_src}")
    _assert_regular_no_symlink(readme_src, boundary=repo_root)
    entries.append(ArchiveEntry(rel_path="README.md", src_path=readme_src, mode=0o644))

    for lic_name in ("LICENSE", "LICENSE.md", "LICENSE.txt"):
        lic_src = repo_root / lic_name
        if lic_src.is_symlink():
            raise ReleasePackagingError(f"Symlink LICENSE file forbidden: {lic_src}")
        if lic_src.is_file():
            _assert_regular_no_symlink(lic_src, boundary=repo_root)
            entries.append(ArchiveEntry(rel_path=lic_name, src_path=lic_src, mode=0o644))
            break

    # Deduplicate check + deterministic sort
    seen: set[str] = set()
    for e in entries:
        if e.rel_path in seen:
            raise ReleasePackagingError(f"Duplicate archive entry: {e.rel_path}")
        seen.add(e.rel_path)

    entries.sort(key=lambda e: e.rel_path)
    validate_archive_members([e.rel_path for e in entries])
    return entries


def _dos_date_time(epoch: int) -> tuple[int, int, int, int, int, int]:
    clamped = max(epoch, DOS_EPOCH_TIMESTAMP)
    dt = _dt.datetime.fromtimestamp(clamped, tz=_dt.timezone.utc)
    # DOS timestamps store even seconds only
    sec = dt.second - (dt.second % 2)
    return (dt.year, dt.month, dt.day, dt.hour, dt.minute, sec)


def _check_entry_content_leaks(entry: ArchiveEntry, data: bytes, *, repo_root: Path = ROOT) -> None:
    """Assert zero private developer/host path leaks inside packaged file contents."""
    data_lower = data.lower()
    for marker in build_dynamic_content_markers(repo_root):
        if marker in data_lower:
            raise ReleasePackagingError(
                f"CONTENT LEAK VIOLATION: private marker {marker.decode('ascii', 'replace')!r} "
                f"found inside {entry.rel_path}"
            )
    home_match = FORBIDDEN_HOME_PATH_BYTES_RE.search(data)
    if home_match:
        raise ReleasePackagingError(
            f"CONTENT LEAK VIOLATION: developer home path pattern "
            f"{home_match.group(0).decode('ascii', 'replace')!r} found inside {entry.rel_path}"
        )


def write_tar_gz(
    entries: list[ArchiveEntry],
    *,
    top_dir: str,
    out_path: Path,
    source_date_epoch: int,
) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(f".{out_path.name}.tmp.{os.getpid()}")
    try:
        with tmp_path.open("wb") as raw_f:
            with gzip.GzipFile(
                filename="",
                mode="wb",
                fileobj=raw_f,
                compresslevel=9,
                mtime=source_date_epoch,
            ) as gz_f:
                with tarfile.open(fileobj=gz_f, mode="w", format=tarfile.GNU_FORMAT) as tf:
                    # Emit deterministic directory entries so permissions & mtimes are normalized
                    dirs: set[str] = {top_dir}
                    for entry in entries:
                        full = f"{top_dir}/{entry.rel_path}"
                        cur = PurePosixPath(full).parent
                        while str(cur) not in ("", "."):
                            dirs.add(cur.as_posix())
                            cur = cur.parent

                    for d in sorted(dirs):
                        ti = tarfile.TarInfo(name=d)
                        ti.type = tarfile.DIRTYPE
                        ti.mode = 0o755
                        ti.uid = 0
                        ti.gid = 0
                        ti.uname = ""
                        ti.gname = ""
                        ti.mtime = source_date_epoch
                        tf.addfile(ti)

                    for entry in entries:
                        arcname = f"{top_dir}/{entry.rel_path}"
                        check_member_denylist(arcname, top_prefix=top_dir)
                        data = entry.read_bytes()
                        _check_entry_content_leaks(entry, data)
                        ti = tarfile.TarInfo(name=arcname)
                        ti.type = tarfile.REGTYPE
                        ti.size = len(data)
                        ti.mode = entry.mode
                        ti.uid = 0
                        ti.gid = 0
                        ti.uname = ""
                        ti.gname = ""
                        ti.mtime = source_date_epoch
                        tf.addfile(ti, io.BytesIO(data))
        os.replace(tmp_path, out_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


def write_zip(
    entries: list[ArchiveEntry],
    *,
    top_dir: str,
    out_path: Path,
    source_date_epoch: int,
) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(f".{out_path.name}.tmp.{os.getpid()}")
    dos_dt = _dos_date_time(source_date_epoch)
    try:
        with zipfile.ZipFile(
            tmp_path,
            mode="w",
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=9,
        ) as zf:
            for entry in entries:
                arcname = f"{top_dir}/{entry.rel_path}"
                check_member_denylist(arcname, top_prefix=top_dir)
                data = entry.read_bytes()
                _check_entry_content_leaks(entry, data)
                zi = zipfile.ZipInfo(filename=arcname, date_time=dos_dt)
                zi.compress_type = zipfile.ZIP_DEFLATED
                zi.create_system = 3  # Unix external_attr convention
                zi.external_attr = (0o100000 | (entry.mode & 0o7777)) << 16
                zf.writestr(zi, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
        os.replace(tmp_path, out_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def write_sha256_sidecar(archive_path: Path) -> tuple[str, Path]:
    digest = sha256_file(archive_path)
    sidecar = archive_path.with_name(archive_path.name + ".sha256")
    sidecar.write_text(f"{digest}  {archive_path.name}\n", encoding="utf-8", newline="\n")
    return digest, sidecar


def _check_zip_member_type(zi: zipfile.ZipInfo) -> None:
    unix_mode = zi.external_attr >> 16
    if stat.S_ISLNK(unix_mode):
        raise ReleasePackagingError(f"Symlink forbidden in release zip archive: {zi.filename!r}")
    file_type = stat.S_IFMT(unix_mode)
    if file_type not in (0, stat.S_IFREG, stat.S_IFDIR):
        raise ReleasePackagingError(
            f"Special file type ({oct(file_type)}) forbidden in release zip archive: {zi.filename!r}"
        )


def audit_written_archive(archive_path: Path, *, top_dir: str) -> list[str]:
    """Re-open the written archive on disk and verify every member against the hard denylist."""
    members: list[str] = []
    if archive_path.name.endswith(".tar.gz"):
        with tarfile.open(archive_path, mode="r:gz") as tf:
            for ti in tf.getmembers():
                members.append(ti.name)
                if ti.issym() or ti.islnk():
                    raise ReleasePackagingError(f"Symlink/hardlink forbidden in release archive: {ti.name!r}")
                if not (ti.isfile() or ti.isdir()):
                    raise ReleasePackagingError(f"Special file entry forbidden in release archive: {ti.name!r}")
                check_member_denylist(ti.name, top_prefix=top_dir, is_dir=ti.isdir())
    elif archive_path.name.endswith(".zip"):
        with zipfile.ZipFile(archive_path, mode="r") as zf:
            for zi in zf.infolist():
                members.append(zi.filename)
                _check_zip_member_type(zi)
                check_member_denylist(zi.filename, top_prefix=top_dir, is_dir=zi.is_dir())
    else:
        raise ReleasePackagingError(f"Unknown archive extension: {archive_path}")
    return members


def _assert_safe_extract_member(member_name: str, dest_root: Path, *, is_dir: bool) -> None:
    if not member_name or any(ch in member_name for ch in ("\x00", "\r", "\n")):
        raise ReleasePackagingError(f"Unsafe archive member path: {member_name!r}")
    norm = normalize_rel_posix(member_name)
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        raise ReleasePackagingError(f"Unsafe absolute/drive archive member path: {member_name!r}")
    stripped = norm.rstrip("/")
    segs = stripped.split("/") if stripped else []
    if not segs or any(seg in ("", ".", "..") for seg in segs):
        raise ReleasePackagingError(f"Unsafe traversal/non-canonical archive member path: {member_name!r}")
    if not is_dir and norm.endswith("/"):
        raise ReleasePackagingError(f"Unsafe trailing slash on file member: {member_name!r}")
    target = (dest_root / stripped).resolve()
    try:
        target.relative_to(dest_root)
    except ValueError as exc:
        raise ReleasePackagingError(
            f"Archive member escapes extraction root {dest_root}: {member_name!r}"
        ) from exc


def _safe_extract_archive(archive_path: Path, dest_dir: Path) -> None:
    dest_root = dest_dir.resolve()
    if archive_path.name.endswith(".tar.gz"):
        with tarfile.open(archive_path, mode="r:gz") as tf:
            for ti in tf.getmembers():
                if ti.issym() or ti.islnk() or not (ti.isfile() or ti.isdir()):
                    raise ReleasePackagingError(f"Unsafe tar entry type: {ti.name!r}")
                _assert_safe_extract_member(ti.name, dest_root, is_dir=ti.isdir())
            try:
                tf.extractall(path=dest_dir, filter="data")
            except TypeError:
                tf.extractall(path=dest_dir)
    elif archive_path.name.endswith(".zip"):
        with zipfile.ZipFile(archive_path, mode="r") as zf:
            for zi in zf.infolist():
                _check_zip_member_type(zi)
                _assert_safe_extract_member(zi.filename, dest_root, is_dir=zi.is_dir())
            zf.extractall(path=dest_dir)
    else:
        raise ReleasePackagingError(f"Unsupported archive format for extraction: {archive_path}")


def _run_checked(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    label: str,
    timeout: float = 180.0,
) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if res.returncode != 0:
        raise ReleasePackagingError(
            f"[verify] {label} failed (rc={res.returncode}): {' '.join(cmd)}\n"
            f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        )
    return res


_PYTHON_EXE_RE = re.compile(r"^python(\d+(\.\d+)*)?(\.exe|\.cmd|\.bat)?$", re.IGNORECASE)


def build_pythonless_path(
    orig_path: str,
    *,
    prepend_dirs: list[Path],
    shim_root: Path,
    is_windows: bool,
) -> str:
    """Return a PATH string with python/python3 completely excluded while keeping system tools working."""
    shim_root.mkdir(parents=True, exist_ok=True)
    result_dirs: list[str] = [str(d) for d in prepend_dirs]
    seen: set[str] = {str(d) for d in prepend_dirs}
    for idx, raw in enumerate(orig_path.split(os.pathsep)):
        if not raw or raw in seen:
            continue
        seen.add(raw)
        p = Path(raw)
        if not p.is_dir():
            continue
        try:
            dir_entries = list(p.iterdir())
        except OSError:
            continue
        has_python = any(_PYTHON_EXE_RE.match(e.name) for e in dir_entries)
        if not has_python:
            result_dirs.append(raw)
            continue
        if is_windows:
            # Windows Python installations live in dedicated dirs; drop them cleanly.
            continue
        shadow = shim_root / f"path_{idx}"
        shadow.mkdir(parents=True, exist_ok=True)
        for entry in dir_entries:
            if _PYTHON_EXE_RE.match(entry.name):
                continue
            try:
                (shadow / entry.name).symlink_to(entry)
            except OSError:
                pass
        result_dirs.append(str(shadow))

    new_path = os.pathsep.join(result_dirs)
    for py_name in ("python3", "python"):
        found = shutil.which(py_name, path=new_path)
        if found is not None:
            raise ReleasePackagingError(
                f"Failed constructing zero-Python PATH: {py_name!r} still resolved to {found!r}"
            )
    return new_path


def _verify_standalone_thea(
    *,
    thea_cmd: list[str],
    unpacked_dir: Path,
    work_dir: Path,
    out_dir: Path,
    proj_parent: Path,
    env: dict[str, str],
    target_os: str,
) -> tuple[str, dict[str, object]]:
    is_win = target_os == "windows"
    exe_ext = ".exe" if is_win else ""
    add_example = unpacked_dir / "examples" / "add.th"

    # 1. `thea --version`
    ver_res = _run_checked([*thea_cmd, "--version"], cwd=work_dir, env=env, label="thea --version")
    version_out = ver_res.stdout.strip()
    if not version_out.startswith("thea "):
        raise ReleasePackagingError(f"Unexpected `thea --version` output: {version_out!r}")

    # 2. `thea doctor --json`
    doc_res = _run_checked([*thea_cmd, "doctor", "--json"], cwd=work_dir, env=env, label="thea doctor --json")
    doctor = json.loads(doc_res.stdout)
    if doctor.get("healthy") is not True:
        raise ReleasePackagingError(f"`thea doctor --json` reported unhealthy: {doctor}")
    if doctor.get("library", {}).get("moduleCount", 0) != STDLIB_MODULE_COUNT:
        raise ReleasePackagingError(f"Expected {STDLIB_MODULE_COUNT} stdlib modules in doctor output: {doctor}")
    for key in ("theaLauncher", "compiler", "toolingBinary"):
        reported_path = Path(doctor[key]["path"]).resolve()
        try:
            reported_path.relative_to(unpacked_dir)
        except ValueError as exc:
            raise ReleasePackagingError(
                f"doctor {key}.path ({reported_path}) is outside unpacked release dir ({unpacked_dir})"
            ) from exc
    lib_path = Path(doctor["library"]["root"]).resolve()
    try:
        lib_path.relative_to(unpacked_dir)
    except ValueError as exc:
        raise ReleasePackagingError(
            f"doctor library.root ({lib_path}) is outside unpacked release dir ({unpacked_dir})"
        ) from exc

    # 3. `thea check examples/add.th --json`
    chk_res = _run_checked(
        [*thea_cmd, "check", str(add_example), "--json"],
        cwd=work_dir,
        env=env,
        label="thea check --json",
    )
    if json.loads(chk_res.stdout) != []:
        raise ReleasePackagingError(f"`thea check --json` returned diagnostics: {chk_res.stdout}")

    # Run the guide's first command from the actual unpacked root.
    hello = _run_checked(
        [str(unpacked_dir / "bin" / f"thea{exe_ext}"), "run", "examples/hello.th"],
        cwd=unpacked_dir,
        env=env,
        label="README hello example",
    )
    if hello.stdout.strip() != "Hello from Thea!":
        raise ReleasePackagingError(f"Unexpected README example output: {hello.stdout!r}")

    # 4. `thea run examples/add.th` & `examples/direct_lists.th` (exercises runtime DLL / direct-x64 JIT)
    run_res = _run_checked(
        [*thea_cmd, "run", str(add_example)],
        cwd=work_dir,
        env=env,
        label="thea run examples/add.th",
    )
    if run_res.stdout.strip() != "2":
        raise ReleasePackagingError(f"`thea run examples/add.th` expected '2', got {run_res.stdout!r}")

    lists_example = unpacked_dir / "examples" / "direct_lists.th"
    if lists_example.is_file():
        lists_res = _run_checked(
            [*thea_cmd, "run", str(lists_example)],
            cwd=work_dir,
            env=env,
            label="thea run examples/direct_lists.th",
        )
        if not lists_res.stdout.strip():
            raise ReleasePackagingError(f"`thea run examples/direct_lists.th` returned empty output")

    # 5. `thea build examples/add.th --release -o ...`
    built_bin = out_dir / f"add{exe_ext}"
    _run_checked(
        [*thea_cmd, "build", str(add_example), "--release", "-o", str(built_bin)],
        cwd=work_dir,
        env=env,
        label="thea build --release",
    )
    exec_res = _run_checked([str(built_bin)], cwd=work_dir, env=env, label="run built add binary")
    if exec_res.stdout.strip() != "2":
        raise ReleasePackagingError(f"Built add binary expected '2', got {exec_res.stdout!r}")

    # 6. Standalone ThinLTO (`--release --lto` linking `thea_llvm_runtime.bc`)
    #    + zero-flag `import http` & `import json` compilation & execution
    lto_prog = work_dir / "lto_http_json.th"
    lto_prog.write_text(
        'import http\n'
        'import net.http\n'
        'import json\n'
        'import data.json\n'
        'from option import Ok, Err\n'
        'resp = http.Response(200, "{\\"ok\\":true,\\"items\\":[1,2,3]}")\n'
        'print(resp.success())\n'
        'match http.request_plain("GET", "not-a-url", [], "", 50)\n'
        '  Ok(_)\n'
        '    abort("expected invalid url error")\n'
        '  Err(_)\n'
        '    print("http-ok")\n'
        'match json.parse(resp.body)\n'
        '  Ok(_)\n'
        '    print("json-ok")\n'
        '  Err(e)\n'
        '    abort(e.message)\n',
        encoding="utf-8",
    )
    lto_chk = _run_checked(
        [*thea_cmd, "check", str(lto_prog), "--json"],
        cwd=work_dir,
        env=env,
        label="thea check lto_http_json.th --json",
    )
    if json.loads(lto_chk.stdout) != []:
        raise ReleasePackagingError(f"`thea check lto_http_json.th` returned diagnostics: {lto_chk.stdout}")
    lto_bin = out_dir / f"lto_http_json{exe_ext}"
    _run_checked(
        [*thea_cmd, "build", str(lto_prog), "--release", "--lto", "-o", str(lto_bin)],
        cwd=work_dir,
        env=env,
        label="thea build --release --lto (http+json)",
    )
    lto_exec = _run_checked(
        [str(lto_bin)], cwd=work_dir, env=env, label="run built ThinLTO http+json binary"
    )
    if lto_exec.stdout != "true\nhttp-ok\njson-ok\n":
        raise ReleasePackagingError(
            f"Built ThinLTO http+json binary expected 'true\\nhttp-ok\\njson-ok\\n', got {lto_exec.stdout!r}"
        )

    # 7. Native zero-Python project workflow: `thea init` + `--plan --json` + `build --json` + `test --json`
    proj_parent.mkdir(parents=True, exist_ok=True)
    _run_checked(
        [*thea_cmd, "init", "rel_demo"],
        cwd=proj_parent,
        env=env,
        label="thea init rel_demo",
    )
    proj_dir = proj_parent / "rel_demo"
    plan_res = _run_checked(
        [*thea_cmd, "build", "--plan", "--json"],
        cwd=proj_dir,
        env=env,
        label="thea build --plan --json",
    )
    plan_json = json.loads(plan_res.stdout)
    if plan_json.get("ok") is not True or not plan_json.get("targets"):
        raise ReleasePackagingError(f"`thea build --plan --json` unexpected output: {plan_json}")

    bld_res = _run_checked(
        [*thea_cmd, "build", "--json"],
        cwd=proj_dir,
        env=env,
        label="thea build --json",
    )
    bld_json = json.loads(bld_res.stdout)
    if bld_json.get("ok") is not True:
        raise ReleasePackagingError(f"`thea build --json` failed: {bld_json}")
    proj_exe = proj_dir / "target" / "debug" / f"rel_demo{exe_ext}"
    if not proj_exe.is_file():
        raise ReleasePackagingError(f"Expected built project executable at {proj_exe}")
    proj_exec = _run_checked([str(proj_exe)], cwd=proj_dir, env=env, label="run built project binary")
    if proj_exec.stdout.strip() != "hello from rel_demo":
        raise ReleasePackagingError(f"Unexpected project binary output: {proj_exec.stdout!r}")

    test_res = _run_checked(
        [*thea_cmd, "test", "--json"],
        cwd=proj_dir,
        env=env,
        label="thea test --json",
    )
    test_json = json.loads(test_res.stdout)
    if test_json.get("ok") is not True or test_json.get("passed", 0) < 1 or test_json.get("failed", 1) != 0:
        raise ReleasePackagingError(f"`thea test --json` unexpected result: {test_json}")

    # A clean installation must resolve and verify a dependency without any
    # development checkout, global package cache or Python on PATH.
    _verify_locked_dependency(thea_cmd, proj_parent / "path with spaces", env, exe_ext)
    return version_out, doctor


def _verify_locked_dependency(thea_cmd: list[str], parent: Path, env: dict[str, str], ext: str) -> None:
    app, dep = parent / "app", parent / "helper"
    for path in (app, dep):
        (path / "src").mkdir(parents=True)
    (dep / "thea.toml").write_text('[package]\nname = "helper"\nversion = "1.0.0"\n', encoding="utf-8")
    (app / "thea.toml").write_text(
        '[package]\nname = "consumer"\nversion = "0.1.0"\n\n'
        '[dependencies]\nhelper = { path = "../helper", version = "1.0.0" }\n',
        encoding="utf-8",
    )
    (app / "src" / "main.th").write_bytes(b"import helper\nprint(helper.answer())\n")
    leaf = dep / "src" / "lib.th"
    leaf.write_bytes(b"public\nanswer() -> Int = 42\n")
    lock = app / "thea.lock"
    _run_checked([*thea_cmd, "build"], cwd=app, env=env, label="resolve path dependency")
    original = lock.read_bytes()
    build = [*thea_cmd, "build", "--release", "--locked"]
    binary = app / "target" / "release" / ("consumer" + ext)
    for answer in ("42", "73"):
        _run_checked(build, cwd=app, env=env, label="locked release build")
        run = _run_checked([str(binary)], cwd=app, env=env, label="run dependent project")
        if run.stdout.strip() != answer or lock.read_bytes() != original:
            raise ReleasePackagingError(f"Expected {answer} and a stable lockfile, got {run.stdout!r}")
        if answer == "42":
            leaf.write_bytes(b"public\nanswer() -> Int = 73\n")
            drift = subprocess.run(build, cwd=app, env=env, capture_output=True, text=True, timeout=180)
            message = drift.stdout + drift.stderr
            if drift.returncode != 1 or "out of date" not in message or "helper" not in message:
                raise ReleasePackagingError(f"Expected locked dependency drift rejection, got {message!r}")
            if lock.read_bytes() != original:
                raise ReleasePackagingError("A rejected locked build changed the lockfile")
            _run_checked([*thea_cmd, "build"], cwd=app, env=env, label="refresh local dependency")
            if lock.read_bytes() == original:
                raise ReleasePackagingError("Rebuilding did not update the dependency checksum")
            original = lock.read_bytes()


def verify_release_archive(
    archive_path: Path,
    *,
    sidecar_path: Path,
    top_dir: str,
    target_os: str,
    repo_root: Path = ROOT,
) -> dict[str, object]:
    """Unpack the archive into an isolated temp directory outside the repo and prove it works standalone with ZERO Python."""
    host_os = detect_host_os()
    if target_os != host_os:
        raise ReleasePackagingError(
            f"Cannot execute --verify for target_os={target_os!r} on host_os={host_os!r}"
        )

    # Verify SHA-256 sidecar format (`sha256sum -c` LF-only compatible) and digest match
    actual_sha = sha256_file(archive_path)
    sidecar_raw = sidecar_path.read_bytes()
    if b"\r" in sidecar_raw:
        raise ReleasePackagingError(f"SHA-256 sidecar contains CRLF line endings: {sidecar_path}")
    expected_text = sidecar_raw.decode("utf-8")
    expected_full = f"{actual_sha}  {archive_path.name}\n"
    if expected_text != expected_full:
        raise ReleasePackagingError(
            f"SHA-256 sidecar mismatch or bad format: expected {expected_full!r}, got {expected_text!r}"
        )

    # Re-audit archive members on disk
    members = audit_written_archive(archive_path, top_dir=top_dir)

    tmp_base = "/tmp" if (os.name != "nt" and os.path.isdir("/tmp") and os.access("/tmp", os.W_OK)) else None
    with tempfile.TemporaryDirectory(prefix="thea-release-verify-", dir=tmp_base) as tmp_str:
        verify_root = Path(tmp_str).resolve()
        try:
            verify_root.relative_to(repo_root.resolve())
            raise ReleasePackagingError(
                f"Verification directory {verify_root} must be completely outside repo {repo_root}"
            )
        except ValueError:
            pass

        unpack_parent = verify_root / "unpacked"
        unpack_parent.mkdir(parents=True, exist_ok=True)
        _safe_extract_archive(archive_path, unpack_parent)

        unpacked_dir = unpack_parent / top_dir
        if not unpacked_dir.is_dir():
            raise ReleasePackagingError(f"Expected unpacked package directory missing: {unpacked_dir}")

        work_dir = verify_root / "workdir"
        out_dir = verify_root / "out"
        cache_dir = verify_root / "cache"
        proj_parent = verify_root / "proj_work"
        shim_dir = verify_root / "pyless_path"
        work_dir.mkdir(parents=True, exist_ok=True)
        out_dir.mkdir(parents=True, exist_ok=True)
        cache_dir.mkdir(parents=True, exist_ok=True)

        env = dict(os.environ)
        env.pop("THEA_LIBRARY_ROOT", None)
        env["THEA_CACHE_DIR"] = str(cache_dir)

        add_example = unpacked_dir / "examples" / "add.th"
        if not add_example.is_file():
            raise ReleasePackagingError(f"Missing examples/add.th in unpacked archive: {add_example}")

        if target_os != "windows":
            install_prefix = verify_root / "prefix"
            pyless_path = build_pythonless_path(
                env.get("PATH", ""),
                prepend_dirs=[install_prefix / "bin"],
                shim_root=shim_dir,
                is_windows=False,
            )
            env["PATH"] = pyless_path
            install_env = dict(env)
            install_env["PREFIX"] = str(install_prefix)
            _run_checked(
                ["./tools/install.sh"],
                cwd=unpacked_dir,
                env=install_env,
                label="install.sh",
            )
            installed_thea = install_prefix / "bin" / "thea"
            if not installed_thea.is_symlink():
                raise ReleasePackagingError(f"install.sh did not create symlink at {installed_thea}")
            if installed_thea.resolve() != (unpacked_dir / "bin" / "thea").resolve():
                raise ReleasePackagingError(
                    f"install.sh symlink target mismatch: {installed_thea.resolve()} != {(unpacked_dir / 'bin' / 'thea').resolve()}"
                )

            version_out, doctor = _verify_standalone_thea(
                thea_cmd=["thea"],
                unpacked_dir=unpacked_dir,
                work_dir=work_dir,
                out_dir=out_dir,
                proj_parent=proj_parent,
                env=env,
                target_os=target_os,
            )

            # Clean uninstall check
            _run_checked(
                ["./tools/install.sh", "--uninstall"],
                cwd=unpacked_dir,
                env=install_env,
                label="install.sh --uninstall",
            )
            if installed_thea.exists() or installed_thea.is_symlink():
                raise ReleasePackagingError(f"install.sh --uninstall did not remove {installed_thea}")
        else:
            pyless_path = build_pythonless_path(
                env.get("PATH", ""),
                prepend_dirs=[unpacked_dir / "bin"],
                shim_root=shim_dir,
                is_windows=True,
            )
            env["PATH"] = pyless_path
            thea_exe = unpacked_dir / "bin" / "thea.exe"
            if not thea_exe.is_file():
                raise ReleasePackagingError(f"Missing native Windows CLI binary: {thea_exe}")
            version_out, doctor = _verify_standalone_thea(
                thea_cmd=[str(thea_exe)],
                unpacked_dir=unpacked_dir,
                work_dir=work_dir,
                out_dir=out_dir,
                proj_parent=proj_parent,
                env=env,
                target_os=target_os,
            )
            # Also confirm `bin\thea.cmd` shim works with zero Python in PATH
            cmd_ver = _run_checked(
                ["cmd", "/d", "/c", str(unpacked_dir / "bin" / "thea.cmd"), "--version"],
                cwd=work_dir,
                env=env,
                label="bin/thea.cmd --version",
            )
            if cmd_ver.stdout.strip() != version_out:
                raise ReleasePackagingError(
                    f"`bin/thea.cmd --version` mismatch: {cmd_ver.stdout!r} vs {version_out!r}"
                )

    return {
        "verified": True,
        "zeroPython": True,
        "version": version_out,
        "memberCount": len(members),
        "moduleCount": doctor["library"]["moduleCount"],
        "healthy": doctor["healthy"],
        "ltoHttpJsonVerified": True,
        "projectWorkflowVerified": True,
        "lockedDependencyVerified": True,
    }


def package_release(
    *,
    version: str,
    target_os: str,
    target_arch: str,
    output_dir: Path,
    archive_format: str = "auto",
    source_date_epoch: int = 0,
    build_dir: Path | None = None,
    repo_root: Path = ROOT,
    verify: bool = False,
    dry_run: bool = False,
) -> dict[str, object]:
    ver = normalize_version(version)
    if target_os not in OS_BUILD_SUBDIR:
        raise ReleasePackagingError(f"Unsupported --os {target_os!r} (expected darwin, linux, windows)")
    if target_arch not in ("arm64", "x86_64"):
        raise ReleasePackagingError(f"Unsupported --arch {target_arch!r} (expected arm64, x86_64)")

    if archive_format == "auto":
        ext = "zip" if target_os == "windows" else "tar.gz"
    elif archive_format in ("tar.gz", "zip"):
        ext = archive_format
    else:
        raise ReleasePackagingError(f"Unsupported --format {archive_format!r}")

    top_dir = f"thea-v{ver}-{target_os}-{target_arch}"
    archive_path = output_dir / f"{top_dir}.{ext}"

    entries = collect_allowlisted_entries(
        repo_root=repo_root,
        target_os=target_os,
        build_dir=build_dir,
    )

    if dry_run:
        return {
            "dryRun": True,
            "topDir": top_dir,
            "archivePath": str(archive_path),
            "entryCount": len(entries),
            "entries": [e.rel_path for e in entries],
        }

    if ext == "tar.gz":
        write_tar_gz(entries, top_dir=top_dir, out_path=archive_path, source_date_epoch=source_date_epoch)
    else:
        write_zip(entries, top_dir=top_dir, out_path=archive_path, source_date_epoch=source_date_epoch)

    audit_written_archive(archive_path, top_dir=top_dir)
    digest, sidecar = write_sha256_sidecar(archive_path)
    size_bytes = archive_path.stat().st_size

    result: dict[str, object] = {
        "topDir": top_dir,
        "archivePath": str(archive_path),
        "sha256Path": str(sidecar),
        "sha256": digest,
        "sizeBytes": size_bytes,
        "entryCount": len(entries),
        "targetOs": target_os,
        "targetArch": target_arch,
        "sourceDateEpoch": source_date_epoch,
    }

    if verify:
        verify_info = verify_release_archive(
            archive_path,
            sidecar_path=sidecar,
            top_dir=top_dir,
            target_os=target_os,
            repo_root=repo_root,
        )
        result["verify"] = verify_info

    return result


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build a reproducible, zero-leak standalone Thea release archive."
    )
    parser.add_argument(
        "--version",
        default=detect_default_version(ROOT),
        help="Release version without or with leading 'v' (default: auto-detected).",
    )
    parser.add_argument(
        "--os",
        dest="target_os",
        choices=("darwin", "linux", "windows"),
        default=detect_host_os(),
        help="Target OS for the archive (default: host OS).",
    )
    parser.add_argument(
        "--arch",
        dest="target_arch",
        choices=("arm64", "x86_64"),
        default=detect_host_arch(),
        help="Target architecture for the archive (default: host arch).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=ROOT / "build" / "release",
        help="Output directory for the archive and .sha256 file (default: build/release).",
    )
    parser.add_argument(
        "--format",
        dest="archive_format",
        choices=("auto", "tar.gz", "zip"),
        default="auto",
        help="Archive format (default: tar.gz on macOS/Linux, zip on Windows).",
    )
    parser.add_argument(
        "--source-date-epoch",
        type=int,
        default=int(os.environ.get("SOURCE_DATE_EPOCH", "0")),
        help="Unix timestamp for reproducible archives (default: $SOURCE_DATE_EPOCH or 0).",
    )
    parser.add_argument(
        "--build-dir",
        type=Path,
        default=None,
        help="Optional override for build/<os> directory (for testing).",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="Unpack into a fresh isolated temp directory, install, and verify standalone execution.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate allowlist & denylist and print summary without writing archive.",
    )
    parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Emit machine-readable JSON result summary.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        info = package_release(
            version=args.version,
            target_os=args.target_os,
            target_arch=args.target_arch,
            output_dir=args.output_dir.resolve(),
            archive_format=args.archive_format,
            source_date_epoch=args.source_date_epoch,
            build_dir=args.build_dir,
            repo_root=ROOT,
            verify=args.verify,
            dry_run=args.dry_run,
        )
    except ReleasePackagingError as exc:
        print(f"package_release: ERROR: {exc}", file=sys.stderr)
        return 1

    if args.json_output:
        print(json.dumps(info, indent=2, sort_keys=True))
    elif info.get("dryRun"):
        print(
            f"[dry-run] {info['topDir']}: {info['entryCount']} allowlisted files "
            f"(0 denylist violations)"
        )
    else:
        print(f"Archive:  {info['archivePath']} ({info['sizeBytes']:,} bytes)")
        print(f"SHA-256:  {info['sha256']}  ({info['sha256Path']})")
        print(f"Entries:  {info['entryCount']} allowlisted files (zero denylist leaks)")
        if "verify" in info:
            v = info["verify"]
            assert isinstance(v, dict)
            print(
                f"Verify:   PASS ({v['version']}, healthy={v['healthy']}, "
                f"stdlib={v['moduleCount']} modules, standalone run + build --release OK)"
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
