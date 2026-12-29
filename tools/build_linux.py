#!/usr/bin/env python3
"""Native Linux (x86_64-unknown-linux-gnu & aarch64-unknown-linux-gnu) LLVM bootstrapper & self-host verifier for Thea.

Builds `build/linux/thea-compiler`, ThinLTO runtime bitcode (`thea_llvm_runtime.bc`),
and `build/linux/thea-tooling` from current `src/compiler/main.th` using Thea's
unified unboxed LLVM native backend (`codegen/llvm/`) + Clang (preferring LLVM 23
+ `ld.lld` with graceful fallback to system linker), linked with the Linux LLVM
runtime and FFI shims (`thea_llvm_runtime.c`, `sys.c`, `threads.c`,
`callback_scope.c`, `owned_buffer.c`, `arena.c`), then proves 3-stage
self-hosting fixed-point byte equality:
  Stage 1 (Python recovery host) -> stage1.ll -> thea-compiler-stage1 (-O1/-O2)
  Stage 2 (stage1)               -> stage2.ll -> thea-compiler-stage2 (-O3 [+ ThinLTO])
  Stage 3 (stage2)               -> stage3.ll
  Assert: stage1.ll == stage2.ll == stage3.ll byte-for-byte
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
import hashlib
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LINUX_BUILD = ROOT / "build" / "linux"
OBJ_DIR = LINUX_BUILD / "obj"


def detect_host_triple(machine: str | None = None) -> str:
    arch = (platform.machine() if machine is None else machine).lower()
    if arch in ("aarch64", "arm64"):
        return "aarch64-unknown-linux-gnu"
    if arch in ("x86_64", "amd64"):
        return "x86_64-unknown-linux-gnu"
    return f"{arch}-unknown-linux-gnu"


HOST_TRIPLE = detect_host_triple()

LLVM_RUNTIME_DIR = ROOT / "src" / "compiler" / "codegen" / "llvm" / "runtime"
FFI_DIR = ROOT / "src" / "bridge" / "ffi"
OWNED_C = ROOT / "library" / "memory" / "owned_buffer.c"
ARENA_C = ROOT / "library" / "memory" / "arena.c"
METAL_STUB_C = ROOT / "library" / "metal" / "thea_metal_stub.c"
CUDA_BRIDGE_C = FFI_DIR / "cuda_bridge.c"
SQLITE_ADAPTER_C = ROOT / "library" / "data" / "sqlite_adapter.c"
HTTP_ADAPTER_C = ROOT / "library" / "net" / "http_adapter.c"

LLVM_RUNTIME_SOURCES: list[tuple[str, Path, list[Path]]] = [
    ("thea_llvm_runtime", LLVM_RUNTIME_DIR / "thea_llvm_runtime.c", []),
    ("callback_scope", FFI_DIR / "callback_scope.c", [FFI_DIR / "callback_scope.h"]),
    ("threads", FFI_DIR / "threads.c", [FFI_DIR / "threads.h", FFI_DIR / "callback_scope.h"]),
    ("sys", FFI_DIR / "sys.c", []),
    ("owned_buffer", OWNED_C, []),
    ("arena", ARENA_C, []),
]

LLVM_STRICT_FP_FLAGS = ["-ffp-contract=off", "-fno-fast-math", "-Wno-override-module"]
LLVM_FAST_FP_FLAGS = ["-ffp-contract=fast", "-Wno-override-module"]
LINUX_LIBS = ["-lm", "-lpthread", "-ldl"]
# Request 32 MiB PT_GNU_STACK metadata for deep recursive compiler passes.
LINUX_STACK_FLAGS = ["-Wl,-z,stack-size=33554432"]


def llvm_fp_flags(*, fast_math: bool = False, fma: bool = False) -> list[str]:
    if fast_math:
        return ["-ffast-math", "-ffp-contract=fast", "-Wno-override-module"]
    if fma:
        return list(LLVM_FAST_FP_FLAGS)
    return list(LLVM_STRICT_FP_FLAGS)


def is_linux_triple(target_triple: str) -> bool:
    t = target_triple.lower()
    return "linux" in t


def is_aarch64_triple(target_triple: str) -> bool:
    t = target_triple.lower()
    return "aarch64" in t or "arm64" in t


@lru_cache(maxsize=1)
def _host_cpu_flags() -> frozenset[str]:
    """Parse CPU feature flags from `/proc/cpuinfo`, failing closed on unknown/unreadable hosts."""
    if platform.machine().lower() not in ("x86_64", "amd64"):
        return frozenset()
    cpuinfo = Path("/proc/cpuinfo")
    if not cpuinfo.is_file():
        return frozenset()
    try:
        text = cpuinfo.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return frozenset()
    for line in text.splitlines():
        if line.startswith("flags") and ":" in line:
            return frozenset(line.split(":", 1)[1].split())
    return frozenset()


def _host_has_avx2() -> bool:
    return "avx2" in _host_cpu_flags()


def _host_has_fma() -> bool:
    return "fma" in _host_cpu_flags()


def _effective_cpu(cpu: str | None) -> str | None:
    if cpu is not None:
        return cpu
    env_cpu = os.environ.get("THEA_LINUX_CPU", "").strip()
    return env_cpu or None


def llvm_target_simd_flags(
    target_triple: str | None = None,
    cpu: str | None = None,
    *,
    fma: bool = False,
) -> list[str]:
    host_triple = detect_host_triple().lower()
    t = (target_triple or host_triple).lower()
    eff_cpu = _effective_cpu(cpu)
    if eff_cpu:
        if eff_cpu.lower() in ("portable", "generic"):
            if is_aarch64_triple(t):
                return ["-march=armv8-a"]
            if "x86_64" in t or "amd64" in t:
                return ["-march=x86-64"]
            return []
        if is_aarch64_triple(t):
            if eff_cpu.lower().startswith("armv"):
                return [f"-march={eff_cpu}"]
            return [f"-mcpu={eff_cpu}"]
        flags = [f"-march={eff_cpu}"]
        if fma and eff_cpu != "native":
            flags.append("-mfma")
        return flags
    if is_aarch64_triple(t):
        if platform.system() == "Linux" and t == host_triple:
            return ["-mcpu=native"]
        return ["-march=armv8-a"]
    if "x86_64" in t or "amd64" in t:
        # Only enable host AVX2/FMA when compiling for the native Linux host and
        # `/proc/cpuinfo` explicitly advertises those flags; otherwise emit portable x86-64.
        if t == host_triple and _host_has_avx2():
            return ["-mavx2", "-mfma"] if (fma and _host_has_fma()) else ["-mavx2"]
        return []
    return []


def find_clang() -> str:
    env_cc = os.environ.get("THEA_LINUX_CC", "").strip()
    if env_cc:
        if Path(env_cc).is_file():
            return env_cc
        found_env = shutil.which(env_cc)
        if found_env:
            return found_env
        raise RuntimeError(f"THEA_LINUX_CC={env_cc!r} not found")
    candidates = [
        Path.home() / ".local" / "llvm-23" / "bin" / "clang",
        Path("/usr/local/opt/llvm/bin/clang"),
        Path("/usr/lib/llvm-23/bin/clang"),
    ]
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    for name in ("clang-23", "clang-22", "clang-21", "clang-20", "clang-19", "clang-18", "clang"):
        found = shutil.which(name)
        if found:
            return found
    raise RuntimeError(
        "clang not found; install LLVM 23 into ~/.local/llvm-23, install clang-18..23 "
        "via apt/distro packages, or set THEA_LINUX_CC"
    )


@lru_cache(maxsize=8)
def _tool_llvm_major(tool: str) -> int | None:
    try:
        out = subprocess.check_output([tool, "--version"], text=True, stderr=subprocess.STDOUT)
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"\b(?:clang|LLD)\s+(?:version\s+)?(\d+)\.", out)
    return int(m.group(1)) if m else None


def find_lld(clang: str) -> Path | None:
    """Return path to `ld.lld` matching `clang` (sibling, version-matched, or PATH), else None."""
    clang_p = Path(clang)
    for d in (clang_p.parent, clang_p.resolve().parent):
        cand = d / "ld.lld"
        if cand.is_file():
            return cand
    major = _tool_llvm_major(clang)
    if major is not None:
        versioned = shutil.which(f"ld.lld-{major}")
        if versioned:
            return Path(versioned)
    found = shutil.which("ld.lld")
    return Path(found) if found else None


def lld_compatible_for_lto(clang: str, lld: Path | None = None) -> bool:
    """Return True iff `ld.lld` exists and matches `clang`'s LLVM major version for ThinLTO."""
    resolved = lld if lld is not None else find_lld(clang)
    if resolved is None:
        return False
    clang_p = Path(clang)
    if resolved.parent in (clang_p.parent, clang_p.resolve().parent):
        return True
    cc_maj = _tool_llvm_major(clang)
    lld_maj = _tool_llvm_major(str(resolved))
    return cc_maj is not None and lld_maj is not None and cc_maj == lld_maj


def has_lld(clang: str) -> bool:
    return find_lld(clang) is not None


def linker_selection_flags(clang: str, *, require_lld: bool = False) -> list[str]:
    lld = find_lld(clang)
    if lld is not None:
        if require_lld and not lld_compatible_for_lto(clang, lld):
            raise RuntimeError(
                f"ThinLTO requires ld.lld matching clang's LLVM major version "
                f"(clang={_tool_llvm_major(clang)}, lld={_tool_llvm_major(str(lld))} at {lld}); "
                f"install matching lld or disable --lto"
            )
        # Use `--ld-path` so sibling `ld.lld` works even when `~/.local/llvm-23/bin` is not on PATH.
        return [f"--ld-path={lld}"]
    if require_lld:
        raise RuntimeError(
            "ld.lld not found; ThinLTO on Linux requires lld (install LLVM 23 or lld, or pass --no-lto)"
        )
    return []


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


def _unique_tmp_sibling(target: Path, suffix: str = "") -> Path:
    return target.parent / f".{target.name}.tmp.{os.getpid()}.{threading.get_ident()}{suffix}"


def _atomic_copy_file(src: Path, dst: Path) -> None:
    """Atomically install `src` at `dst` (avoids ETXTBSY when updating a running Linux binary)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = _unique_tmp_sibling(dst)
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _write_cache_stamp(artifact: Path, key: str) -> None:
    stamp = artifact.with_suffix(artifact.suffix + ".sha256")
    tmp = _unique_tmp_sibling(stamp)
    try:
        tmp.write_text(key + "\n", encoding="utf-8")
        os.replace(tmp, stamp)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _compile_cached_artifact(
    clang: str, flags: list[str], src: Path, artifact: Path, key: str, label: str
) -> None:
    """Compile `src` into a unique temp file and atomically replace `artifact` + `.sha256`."""
    tmp = _unique_tmp_sibling(artifact, suffix=artifact.suffix)
    try:
        cmd = [clang, *flags, "-c", str(src), "-o", str(tmp)]
        run_step(cmd, label=label)
        os.replace(tmp, artifact)
        _write_cache_stamp(artifact, key)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _runtime_c_flags(
    name: str,
    *,
    bitcode: bool = False,
    debug: bool = False,
    cpu: str | None = None,
    extra_defs: list[str] | None = None,
) -> list[str]:
    opt = "-O2" if debug else ("-O3" if name in ("thea_llvm_runtime", "cuda_bridge") else "-O2")
    flags = [
        "-std=c11",
        opt,
        "-fPIC",
        *llvm_target_simd_flags(detect_host_triple(), cpu=cpu),
        "-ffp-contract=off",
        "-fno-fast-math",
        "-Wall",
        "-Wextra",
        "-Werror",
    ]
    if debug:
        flags.append("-g")
    if bitcode:
        flags.extend(["-flto=thin", "-emit-llvm"])
    if extra_defs:
        flags.extend(extra_defs)
    flags.append(f"-I{FFI_DIR}")
    return flags


def build_llvm_runtime_debug_object(
    clang: str, *, force: bool = False, cpu: str | None = None, quiet: bool = False
) -> Path:
    """Compile and cache `build/linux/obj/thea_llvm_runtime_dbg.o` with DWARF type info."""
    OBJ_DIR.mkdir(parents=True, exist_ok=True)
    src = LLVM_RUNTIME_DIR / "thea_llvm_runtime.c"
    obj = OBJ_DIR / "thea_llvm_runtime_dbg.o"
    flags = _runtime_c_flags("thea_llvm_runtime", bitcode=False, debug=True, cpu=cpu)
    key = _content_hash_key(clang, flags, src, [])
    if force or not _is_cache_valid(obj, key):
        _compile_cached_artifact(clang, flags, src, obj, key, "" if quiet else f"compile {src.relative_to(ROOT)} (-g)")
    return obj


def build_llvm_runtime_bitcode(
    clang: str, *, force: bool = False, cpu: str | None = None, quiet: bool = False
) -> Path:
    OBJ_DIR.mkdir(parents=True, exist_ok=True)
    src = LLVM_RUNTIME_DIR / "thea_llvm_runtime.c"
    bc = OBJ_DIR / "thea_llvm_runtime.bc"
    flags = _runtime_c_flags("thea_llvm_runtime", bitcode=True, cpu=cpu)
    key = _content_hash_key(clang, flags, src, [])
    if force or not _is_cache_valid(bc, key):
        _compile_cached_artifact(clang, flags, src, bc, key, "" if quiet else f"bitcode {src.relative_to(ROOT)}")
    return bc


def build_llvm_runtime_objects(
    clang: str, *, force: bool = False, cpu: str | None = None, quiet: bool = False
) -> list[Path]:
    OBJ_DIR.mkdir(parents=True, exist_ok=True)
    objs: list[Path] = []
    tasks: list[tuple[list[str], Path, Path, str, str]] = []
    for name, src, deps in LLVM_RUNTIME_SOURCES:
        obj = OBJ_DIR / f"{name}.o"
        objs.append(obj)
        flags = _runtime_c_flags(name, bitcode=False, cpu=cpu)
        key = _content_hash_key(clang, flags, src, deps)
        if force or not _is_cache_valid(obj, key):
            tasks.append((flags, src, obj, key, "" if quiet else f"compile {src.relative_to(ROOT)}"))

    rt_src = LLVM_RUNTIME_DIR / "thea_llvm_runtime.c"
    rt_bc = OBJ_DIR / "thea_llvm_runtime.bc"
    bc_flags = _runtime_c_flags("thea_llvm_runtime", bitcode=True, cpu=cpu)
    bc_key = _content_hash_key(clang, bc_flags, rt_src, [])
    if force or not _is_cache_valid(rt_bc, bc_key):
        tasks.append((bc_flags, rt_src, rt_bc, bc_key, "" if quiet else f"bitcode {rt_src.relative_to(ROOT)}"))

    if len(tasks) == 1:
        flags, src, art, key, label = tasks[0]
        _compile_cached_artifact(clang, flags, src, art, key, label)
    elif len(tasks) > 1:
        def _compile_one(item: tuple[list[str], Path, Path, str, str]) -> None:
            flags, src, art, key, label = item
            _compile_cached_artifact(clang, flags, src, art, key, label)

        with ThreadPoolExecutor(max_workers=min(len(tasks), os.cpu_count() or 4)) as ex:
            list(ex.map(_compile_one, tasks))
    return objs


def build_metal_stub_object(
    clang: str, *, force: bool = False, cpu: str | None = None, quiet: bool = False
) -> Path:
    """Compile and cache `build/linux/obj/thea_metal_stub.o` (non-Apple Metal stub)."""
    OBJ_DIR.mkdir(parents=True, exist_ok=True)
    obj = OBJ_DIR / "thea_metal_stub.o"
    flags = _runtime_c_flags("thea_metal_stub", bitcode=False, cpu=cpu)
    key = _content_hash_key(clang, flags, METAL_STUB_C, [])
    if force or not _is_cache_valid(obj, key):
        _compile_cached_artifact(clang, flags, METAL_STUB_C, obj, key, "" if quiet else f"compile {METAL_STUB_C.relative_to(ROOT)}")
    return obj


def build_cuda_bridge_object(
    clang: str, *, force: bool = False, cpu: str | None = None, quiet: bool = False
) -> Path:
    """Compile and cache `build/linux/obj/cuda_bridge.o` (dynamic dlopen CUDA/NVRTC/cuBLAS bridge)."""
    OBJ_DIR.mkdir(parents=True, exist_ok=True)
    obj = OBJ_DIR / "cuda_bridge.o"
    flags = _runtime_c_flags("cuda_bridge", bitcode=False, cpu=cpu)
    key = _content_hash_key(clang, flags, CUDA_BRIDGE_C, [])
    if force or not _is_cache_valid(obj, key):
        _compile_cached_artifact(clang, flags, CUDA_BRIDGE_C, obj, key, "" if quiet else f"compile {CUDA_BRIDGE_C.relative_to(ROOT)}")
    return obj


def build_sqlite_adapter_object(
    clang: str, *, force: bool = False, cpu: str | None = None, quiet: bool = False
) -> Path:
    """Compile and cache `build/linux/obj/sqlite_adapter.o` (header-free C11 SQLite authorizer)."""
    OBJ_DIR.mkdir(parents=True, exist_ok=True)
    obj = OBJ_DIR / "sqlite_adapter.o"
    flags = _runtime_c_flags("sqlite_adapter", bitcode=False, cpu=cpu)
    key = _content_hash_key(clang, flags, SQLITE_ADAPTER_C, [])
    if force or not _is_cache_valid(obj, key):
        _compile_cached_artifact(clang, flags, SQLITE_ADAPTER_C, obj, key, "" if quiet else f"compile {SQLITE_ADAPTER_C.relative_to(ROOT)}")
    return obj


def build_http_adapter_object(
    clang: str, *, force: bool = False, cpu: str | None = None, quiet: bool = False
) -> Path:
    """Compile and cache `build/linux/obj/http_adapter.o` (libcurl write sink)."""
    OBJ_DIR.mkdir(parents=True, exist_ok=True)
    obj = OBJ_DIR / "http_adapter.o"
    flags = _runtime_c_flags("http_adapter", bitcode=False, cpu=cpu)
    key = _content_hash_key(clang, flags, HTTP_ADAPTER_C, [])
    if force or not _is_cache_valid(obj, key):
        _compile_cached_artifact(clang, flags, HTTP_ADAPTER_C, obj, key, "" if quiet else f"compile {HTTP_ADAPTER_C.relative_to(ROOT)}")
    return obj


def build_sys_tls_object(
    clang: str, *, force: bool = False, cpu: str | None = None, quiet: bool = False
) -> Path:
    """Compile and cache `build/linux/obj/sys_tls.o` (`sys.c` with OpenSSL `-DTHEA_ENABLE_TLS=1`)."""
    OBJ_DIR.mkdir(parents=True, exist_ok=True)
    src = FFI_DIR / "sys.c"
    obj = OBJ_DIR / "sys_tls.o"
    flags = _runtime_c_flags("sys", bitcode=False, cpu=cpu, extra_defs=["-DTHEA_ENABLE_TLS=1"])
    key = _content_hash_key(clang, flags, src, [])
    if force or not _is_cache_valid(obj, key):
        _compile_cached_artifact(clang, flags, src, obj, key, "" if quiet else f"compile {src.relative_to(ROOT)} (+TLS)")
    return obj


def _find_ldconfig() -> str | None:
    found = shutil.which("ldconfig")
    if found:
        return found
    for cand in ("/sbin/ldconfig", "/usr/sbin/ldconfig"):
        if Path(cand).is_file():
            return cand
    return None


def _find_shared_lib_fallback(
    sonames: tuple[str, ...],
    *,
    target_triple: str | None = None,
) -> str | None:
    """Locate a host-arch runtime `.so` via ldconfig or standard lib dirs when `-dev` `.so` is absent."""
    is_arm64 = is_aarch64_triple(target_triple or detect_host_triple())
    arch_tag = "AArch64" if is_arm64 else "x86-64"
    ldconfig = _find_ldconfig()
    if ldconfig is not None:
        try:
            out = subprocess.check_output([ldconfig, "-p"], text=True, stderr=subprocess.DEVNULL)
            for soname in sonames:
                for line in out.splitlines():
                    if f"\t{soname} " in line and "=>" in line:
                        meta, path = line.split("=>", 1)
                        if arch_tag.lower() not in meta.lower():
                            continue
                        p = path.strip()
                        if Path(p).is_file():
                            return p
        except (OSError, subprocess.SubprocessError):
            pass
    lib_dirs = (
        (Path("/usr/lib/aarch64-linux-gnu"), Path("/lib/aarch64-linux-gnu"), Path("/usr/lib64"), Path("/usr/lib"))
        if is_arm64
        else (Path("/usr/lib/x86_64-linux-gnu"), Path("/lib/x86_64-linux-gnu"), Path("/usr/lib64"), Path("/usr/lib"))
    )
    for base in lib_dirs:
        for soname in sonames:
            cand = base / soname
            if cand.is_file():
                return str(cand)
    return None


def _has_c_header(clang: str, header: str) -> bool:
    res = subprocess.run(
        [clang, "-E", "-x", "c", "-"],
        input=f"#include <{header}>\n",
        capture_output=True,
        text=True,
    )
    return res.returncode == 0


_LLVM_DECL_METAL_RT_RE = re.compile(rb'(?m)^\s*declare\b[^\n]*@"?thea_metal_')
_LLVM_DECL_CUDA_RE = re.compile(rb'(?m)^\s*declare\b[^\n]*@"?thea_cuda_')
_LLVM_DECL_SQLITE_RE = re.compile(rb'(?m)^\s*declare\b[^\n]*@"?(?:thea_sqlite_|sqlite3_)')
_LLVM_DECL_HTTP_RE = re.compile(rb'(?m)^\s*declare\b[^\n]*@"?(?:thea_http_buffer_|curl_)')
_LLVM_DECL_TLS_RE = re.compile(rb'(?m)^\s*declare\b[^\n]*@"?thea_sys_tls_')


def detect_optional_ir_deps(ll_path: Path) -> dict[str, bool]:
    """Inspect emitted LLVM IR declarations for GPU, SQLite, HTTP/curl, and TLS deps."""
    raw = ll_path.read_bytes()
    return {
        "metal": _LLVM_DECL_METAL_RT_RE.search(raw) is not None,
        "cuda": _LLVM_DECL_CUDA_RE.search(raw) is not None,
        "sqlite": _LLVM_DECL_SQLITE_RE.search(raw) is not None,
        "http": _LLVM_DECL_HTTP_RE.search(raw) is not None,
        "tls": _LLVM_DECL_TLS_RE.search(raw) is not None,
    }


def _has_input_stem(args: list[str], stems: set[str]) -> bool:
    for arg in args:
        if not arg or arg.startswith("-"):
            continue
        if Path(arg).stem in stems:
            return True
    return False


def _has_lib_flag(args: list[str], lib_flag: str, soname_prefix: str = "") -> bool:
    for arg in args:
        if arg == lib_flag:
            return True
        if soname_prefix and soname_prefix in arg:
            return True
    return False


def _has_adapter_input(args: list[str], named_stem: str, subdir: str) -> bool:
    for arg in args:
        if not arg or arg.startswith("-"):
            continue
        p = Path(arg)
        if p.stem == named_stem:
            return True
        if p.stem == "adapter" and p.parent.name == subdir:
            return True
    return False


def _has_custom_lib_dir(args: list[str]) -> bool:
    for arg in args:
        if arg == "-L" or arg.startswith("-L"):
            return True
    return False


def resolve_optional_linker_inputs(
    clang: str,
    ll_path: Path,
    *,
    llvm_runtime_objs: list[Path] | None = None,
    cpu: str | None = None,
    existing_linker_flags: list[str] | None = None,
    quiet: bool = False,
) -> tuple[list[str], list[str], bool]:
    """Return `(extra_objs, extra_libs, use_tls_sys)` required by `ll_path` without duplicates."""
    deps = detect_optional_ir_deps(ll_path)
    user_flags = list(existing_linker_flags or [])
    existing = [str(o) for o in (llvm_runtime_objs or [])] + user_flags
    extra_objs: list[str] = []
    extra_libs: list[str] = []
    use_tls_sys = False

    # Dual-GPU support: on Linux, link the portable C11 Metal stub so `import metal`
    # compiles and cleanly reports `metal.available() == false`, while `import cuda`
    # links the live dlopen CUDA/NVRTC/cuBLAS bridge.
    if deps["metal"] and not _has_input_stem(existing, {"thea_metal_stub", "thea_metal_runtime"}):
        extra_objs.append(str(build_metal_stub_object(clang, cpu=cpu, quiet=quiet)))

    if deps["cuda"] and not _has_input_stem(existing, {"cuda_bridge"}):
        extra_objs.append(str(build_cuda_bridge_object(clang, cpu=cpu, quiet=quiet)))

    if deps["sqlite"]:
        if SQLITE_ADAPTER_C.is_file() and not _has_adapter_input(existing, "sqlite_adapter", "sqlite"):
            extra_objs.append(str(build_sqlite_adapter_object(clang, cpu=cpu, quiet=quiet)))
        if not _has_lib_flag(existing, "-lsqlite3", "libsqlite3.so"):
            dev_so = _find_shared_lib_fallback(("libsqlite3.so",))
            if dev_so:
                extra_libs.append("-lsqlite3")
            else:
                rt_so = _find_shared_lib_fallback(("libsqlite3.so.0",))
                if rt_so:
                    extra_libs.append(rt_so)
                elif _has_custom_lib_dir(user_flags):
                    extra_libs.append("-lsqlite3")
                else:
                    raise RuntimeError(
                        "import sqlite requires SQLite3 (libsqlite3.so.0 or libsqlite3-dev); "
                        "install `libsqlite3-dev` or `libsqlite3-0` on Ubuntu/Debian"
                    )

    if deps["http"]:
        if HTTP_ADAPTER_C.is_file() and not _has_adapter_input(existing, "http_adapter", "http"):
            if not _has_c_header(clang, "curl/curl.h"):
                raise RuntimeError(
                    "import http requires libcurl development headers (<curl/curl.h>); "
                    "install `libcurl4-openssl-dev` on Ubuntu/Debian"
                )
            extra_objs.append(str(build_http_adapter_object(clang, cpu=cpu, quiet=quiet)))
        if not _has_lib_flag(existing, "-lcurl", "libcurl.so"):
            dev_so = _find_shared_lib_fallback(("libcurl.so",))
            if dev_so:
                extra_libs.append("-lcurl")
            else:
                rt_so = _find_shared_lib_fallback(("libcurl.so.4",))
                extra_libs.append(rt_so if rt_so else "-lcurl")

    if deps["tls"]:
        # `sys.c` dynamically loads system OpenSSL (`libssl.so.3` / `.1.1` / `.so`)
        # via `dlopen`, so TLS works out of the box with zero `-lssl` / `libssl-dev`
        # build dependencies (only `-ldl`, already in `LINUX_LIBS`).
        pass

    return extra_objs, extra_libs, use_tls_sys


def _resolve_runtime_inputs(
    clang: str,
    llvm_runtime_objs: list[Path],
    *,
    lto: bool,
    debug: bool = False,
    use_tls_sys: bool = False,
    cpu: str | None = None,
    quiet: bool = False,
) -> list[str]:
    rt_bc = build_llvm_runtime_bitcode(clang, cpu=cpu, quiet=quiet) if lto else None
    rt_dbg = build_llvm_runtime_debug_object(clang, cpu=cpu, quiet=quiet) if (debug and not lto) else None
    sys_tls = build_sys_tls_object(clang, cpu=cpu, quiet=quiet) if use_tls_sys else None
    out: list[str] = []
    replaced_rt = False
    for o in llvm_runtime_objs:
        if lto and o.stem in ("thea_llvm_runtime", "thea_llvm_runtime_dbg") and rt_bc is not None:
            out.append(str(rt_bc))
            replaced_rt = True
        elif rt_dbg is not None and o.stem in ("thea_llvm_runtime", "thea_llvm_runtime_dbg"):
            out.append(str(rt_dbg))
            replaced_rt = True
        elif use_tls_sys and o.stem == "sys" and sys_tls is not None:
            out.append(str(sys_tls))
        else:
            out.append(str(o))
    if lto and not replaced_rt and rt_bc is not None:
        out.insert(0, str(rt_bc))
    return out


def _link_output(cmd: list[str], output: Path, label: str) -> float:
    """Link into a sibling temp file and atomically replace `output`.

    Avoids ETXTBSY when updating a running ELF binary, prevents partial outputs
    on failed links, and works around LLD treating `%` in `-o` paths as a
    temporary-file template placeholder.
    """
    out_dir = output.parent.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp_name = f".thea-link-tmp.{os.getpid()}.{threading.get_ident()}"
    tmp_path = out_dir / tmp_name
    try:
        if "%" in str(out_dir):
            dt = run_step([*cmd, "-o", tmp_name], cwd=out_dir, label=label)
        else:
            dt = run_step([*cmd, "-o", str(tmp_path)], label=label)
        os.replace(tmp_path, output)
        return dt
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def compile_llvm_executable(
    clang: str,
    ll_path: Path,
    out_exe: Path,
    llvm_runtime_objs: list[Path],
    *,
    opt: str = "-O3",
    target_triple: str | None = None,
    cpu: str | None = None,
    debug: bool = False,
    lto: bool = False,
    fast_math: bool = False,
    fma: bool = False,
    remarks: bool = False,
    extra_linker_flags: list[str] | None = None,
    label: str = "",
    quiet: bool = False,
) -> float:
    eff_triple = target_triple or detect_host_triple()
    out_exe.parent.mkdir(parents=True, exist_ok=True)
    opt_objs, opt_libs, use_tls_sys = resolve_optional_linker_inputs(
        clang,
        ll_path,
        llvm_runtime_objs=llvm_runtime_objs,
        cpu=cpu,
        existing_linker_flags=extra_linker_flags,
        quiet=quiet,
    )
    rt_inputs = _resolve_runtime_inputs(
        clang, llvm_runtime_objs, lto=lto, debug=debug, use_tls_sys=use_tls_sys, cpu=cpu, quiet=quiet
    )
    cmd = [
        clang,
        opt,
        *llvm_fp_flags(fast_math=fast_math, fma=fma),
        *llvm_target_simd_flags(eff_triple, cpu=cpu, fma=fma),
    ]
    if debug:
        cmd.append("-g")
    if lto:
        cmd.append("-flto=thin")
        cmd.extend(linker_selection_flags(clang, require_lld=True))
    elif is_linux_triple(eff_triple):
        cmd.extend(linker_selection_flags(clang, require_lld=False))
    if remarks:
        cmd.append("-Rpass=loop-vectorize")
    cmd.extend([str(ll_path.resolve()), *rt_inputs, *opt_objs])
    if is_linux_triple(eff_triple):
        cmd.extend(LINUX_STACK_FLAGS)
    cmd.extend([*LINUX_LIBS, *opt_libs, *(extra_linker_flags or [])])
    return _link_output(cmd, out_exe, label)


def compile_llvm_shared(
    clang: str,
    ll_path: Path,
    out_so: Path,
    llvm_runtime_objs: list[Path],
    *,
    opt: str = "-O3",
    target_triple: str | None = None,
    cpu: str | None = None,
    debug: bool = False,
    lto: bool = False,
    fast_math: bool = False,
    fma: bool = False,
    remarks: bool = False,
    extra_linker_flags: list[str] | None = None,
    label: str = "",
    quiet: bool = False,
) -> float:
    eff_triple = target_triple or detect_host_triple()
    out_so.parent.mkdir(parents=True, exist_ok=True)
    opt_objs, opt_libs, use_tls_sys = resolve_optional_linker_inputs(
        clang,
        ll_path,
        llvm_runtime_objs=llvm_runtime_objs,
        cpu=cpu,
        existing_linker_flags=extra_linker_flags,
        quiet=quiet,
    )
    rt_inputs = _resolve_runtime_inputs(
        clang, llvm_runtime_objs, lto=lto, debug=debug, use_tls_sys=use_tls_sys, cpu=cpu, quiet=quiet
    )
    cmd = [
        clang,
        opt,
        "-fPIC",
        "-shared",
        "-Xlinker",
        "-soname",
        "-Xlinker",
        out_so.name,
        *llvm_fp_flags(fast_math=fast_math, fma=fma),
        *llvm_target_simd_flags(eff_triple, cpu=cpu, fma=fma),
    ]
    if debug:
        cmd.append("-g")
    if lto:
        cmd.append("-flto=thin")
        cmd.extend(linker_selection_flags(clang, require_lld=True))
    elif is_linux_triple(eff_triple):
        cmd.extend(linker_selection_flags(clang, require_lld=False))
    if remarks:
        cmd.append("-Rpass=loop-vectorize")
    cmd.extend([str(ll_path.resolve()), *rt_inputs, *opt_objs, *LINUX_LIBS, *opt_libs, *(extra_linker_flags or [])])
    return _link_output(cmd, out_so, label)


def build_thea_tooling(
    clang: str | None = None,
    llvm_runtime_objs: list[Path] | None = None,
    *,
    compiler: Path | None = None,
    force: bool = False,
    cpu: str | None = None,
    quiet: bool = False,
) -> Path | None:
    """Build native self-hosted developer tooling & LSP binary `build/linux/thea-tooling`."""
    src = ROOT / "tools" / "tooling.th"
    comp = compiler or (LINUX_BUILD / "thea-compiler")
    out = LINUX_BUILD / "thea-tooling"
    if not src.is_file():
        return out if (out.is_file() and not force) else None
    if not comp.is_file():
        return None
    cc = clang or find_clang()
    rt_objs = (
        llvm_runtime_objs
        if llvm_runtime_objs is not None
        else build_llvm_runtime_objects(cc, force=force, cpu=cpu, quiet=quiet)
    )
    LINUX_BUILD.mkdir(parents=True, exist_ok=True)
    OBJ_DIR.mkdir(parents=True, exist_ok=True)
    out = LINUX_BUILD / "thea-tooling"
    deps = [src, comp, *rt_objs]
    need = force or not out.is_file() or any(d.stat().st_mtime > out.stat().st_mtime for d in deps if d.is_file())
    if need:
        host_triple = detect_host_triple()
        with tempfile.TemporaryDirectory(prefix="thea-tooling-ll-") as td:
            ll_path = Path(td) / "thea-tooling.ll"
            run_step(
                [str(comp), "llvm", str(src), str(ll_path), str(ROOT / "library"), host_triple, "speed"],
                label="" if quiet else "emit build/linux/obj/thea-tooling.ll (native LSP & tooling)",
            )
            compile_llvm_executable(
                cc,
                ll_path,
                out,
                rt_objs,
                opt="-O2",
                target_triple=host_triple,
                cpu=cpu,
                lto=False,
                label="" if quiet else f"link {out.relative_to(ROOT)} (-O2)",
                quiet=quiet,
            )
    return out


def build_thea_cli(
    clang: str | None = None,
    llvm_runtime_objs: list[Path] | None = None,
    *,
    compiler: Path | None = None,
    force: bool = False,
    cpu: str | None = None,
    quiet: bool = False,
) -> Path | None:
    """Build native pure-Thea CLI binary `build/linux/thea`."""
    cli_dir = ROOT / "tools" / "cli"
    src = cli_dir / "main.th"
    comp = compiler or (LINUX_BUILD / "thea-compiler")
    out = LINUX_BUILD / "thea"
    if not src.is_file():
        return out if (out.is_file() and not force) else None
    if not comp.is_file():
        return None
    cc = clang or find_clang()
    rt_objs = (
        llvm_runtime_objs
        if llvm_runtime_objs is not None
        else build_llvm_runtime_objects(cc, force=force, cpu=cpu, quiet=quiet)
    )
    LINUX_BUILD.mkdir(parents=True, exist_ok=True)
    OBJ_DIR.mkdir(parents=True, exist_ok=True)
    host_triple = detect_host_triple()
    cli_sources = sorted(p for p in cli_dir.glob("*.th") if p != src)
    deps = [*cli_sources, comp, *rt_objs]
    key = _content_hash_key(cc, ["thea-cli", host_triple, "-O2", cpu or ""], src, deps)
    if force or not _is_cache_valid(out, key):
        with tempfile.TemporaryDirectory(prefix="thea-cli-ll-") as td:
            ll_path = Path(td) / "thea-cli.ll"
            run_step(
                [str(comp), "llvm", str(src), str(ll_path), str(ROOT / "library"), host_triple, "speed"],
                label="" if quiet else "emit build/linux/obj/thea-cli.ll (pure-Thea native CLI)",
            )
            compile_llvm_executable(
                cc,
                ll_path,
                out,
                rt_objs,
                opt="-O2",
                target_triple=host_triple,
                cpu=cpu,
                lto=False,
                label="" if quiet else f"link {out.relative_to(ROOT)} (-O2)",
                quiet=quiet,
            )
        _write_cache_stamp(out, key)
    return out


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def build_thea_direct_x64_linux(
    clang: str, llvm_runtime_objs: list[Path], *, force: bool = False
) -> Path | None:
    """Build zero-LLVM x86-64 direct IR compiler & JIT `build/linux/thea-direct-x64` on x86-64 Linux."""
    if platform.machine().lower() not in ("x86_64", "amd64"):
        return None
    build_script = ROOT / "tools" / "direct_ir_x64" / "build.py"
    if not build_script.is_file():
        return None
    import importlib.util

    spec = importlib.util.spec_from_file_location("_thea_direct_ir_x64_build", build_script)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.build_thea_direct_x64(clang, rt_objs=llvm_runtime_objs, force=force)


def bootstrap_and_self_host(
    *,
    force_runtime: bool = False,
    dev: bool = False,
    lto: bool | None = None,
    cpu: str | None = None,
    self_host: bool = True,
    skip_tooling: bool = False,
) -> int:
    total_t0 = time.perf_counter()
    clang = find_clang()
    lld = find_lld(clang)
    lto_ready = lld_compatible_for_lto(clang, lld)
    use_lto = (lto_ready and not dev) if lto is None else lto
    if use_lto and not lto_ready:
        raise RuntimeError(
            "ThinLTO requested (--lto) but no LLVM-version-matched ld.lld was found; "
            "install matching lld or pass --no-lto"
        )

    LINUX_BUILD.mkdir(parents=True, exist_ok=True)
    host_triple = detect_host_triple()
    s1_opt = "-O0" if dev else "-O1"
    s2_opt = "-O0" if dev else "-O3"

    cc_ver = subprocess.check_output([clang, "--version"], text=True).splitlines()[0]
    lld_desc = str(lld) if lld is not None else "system ld (fallback)"
    print(f"Thea Linux Unified LLVM Bootstrapper ({host_triple})", flush=True)
    print(f"  Compiler: {clang} [{cc_ver}]", flush=True)
    print(f"  Linker:   {lld_desc} | Stage 2 ThinLTO: {'ON' if use_lto else 'OFF'}", flush=True)

    print("Phase 1: Parallel content-hashed Linux LLVM runtime (.o + ThinLTO .bc), GPU bridges & FFI shims...", flush=True)
    t_rt0 = time.perf_counter()
    llvm_runtime_objs = build_llvm_runtime_objects(clang, force=force_runtime, cpu=cpu)
    build_cuda_bridge_object(clang, force=force_runtime, cpu=cpu)
    build_metal_stub_object(clang, force=force_runtime, cpu=cpu)
    t_rt = time.perf_counter() - t_rt0

    stage1_ll = LINUX_BUILD / "stage1.ll"
    stage1_exe = LINUX_BUILD / "thea-compiler-stage1"
    stage2_ll = LINUX_BUILD / "stage2.ll"
    stage2_exe = LINUX_BUILD / "thea-compiler-stage2"
    stage3_ll = LINUX_BUILD / "stage3.ll"
    final_exe = LINUX_BUILD / "thea-compiler"

    print("Phase 2: Stage 1 bootstrap via Python recovery host -> stage1.ll...", flush=True)
    t_s1_emit = run_step(
        [
            sys.executable,
            str(ROOT / "tools" / "linux_recovery_host.py"),
            "llvm",
            "src/compiler/main.th",
            str(stage1_ll),
            "library",
            host_triple,
            "speed",
        ],
        label=f"emit {stage1_ll.relative_to(ROOT)}",
    )
    t_s1_cc = compile_llvm_executable(
        clang,
        stage1_ll,
        stage1_exe,
        llvm_runtime_objs,
        opt=s1_opt if self_host else s2_opt,
        target_triple=host_triple,
        cpu=cpu,
        lto=(use_lto if not self_host else False),
        label=f"link {stage1_exe.relative_to(ROOT)} ({s1_opt if self_host else s2_opt})",
    )

    if not self_host:
        _atomic_copy_file(stage1_exe, final_exe)
        tooling_bin = (
            None
            if skip_tooling
            else build_thea_tooling(clang, llvm_runtime_objs, compiler=final_exe, force=force_runtime, cpu=cpu)
        )
        cli_bin = (
            None
            if skip_tooling
            else build_thea_cli(clang, llvm_runtime_objs, compiler=final_exe, force=force_runtime, cpu=cpu)
        )
        direct_x64_bin = (
            None
            if skip_tooling
            else build_thea_direct_x64_linux(clang, llvm_runtime_objs, force=force_runtime)
        )
        total_dt = time.perf_counter() - total_t0
        print(f"\nBuilt single-stage Linux compiler: {final_exe} ({final_exe.stat().st_size:,} bytes, {total_dt:.2f}s)", flush=True)
        if direct_x64_bin is not None:
            print(f"Built Linux Direct x86-64 JIT:    {direct_x64_bin} ({direct_x64_bin.stat().st_size:,} bytes)", flush=True)
        if tooling_bin is not None:
            print(f"Built Linux tooling / LSP CLI:    {tooling_bin} ({tooling_bin.stat().st_size:,} bytes)", flush=True)
        if cli_bin is not None:
            print(f"Built Linux native Thea CLI:      {cli_bin} ({cli_bin.stat().st_size:,} bytes)", flush=True)
        return 0

    lto_tag = "+ThinLTO" if use_lto else ""
    print(f"Phase 3: Stage 2 LLVM self-host compile (stage1 -> stage2.ll -> stage2 {s2_opt}{lto_tag})...", flush=True)
    t_s2_emit = run_step(
        [str(stage1_exe), "llvm", "src/compiler/main.th", str(stage2_ll), "library", host_triple, "speed"],
        label=f"emit {stage2_ll.relative_to(ROOT)}",
    )
    t_s2_cc = compile_llvm_executable(
        clang,
        stage2_ll,
        stage2_exe,
        llvm_runtime_objs,
        opt=s2_opt,
        target_triple=host_triple,
        cpu=cpu,
        lto=use_lto,
        label=f"link {stage2_exe.relative_to(ROOT)} ({s2_opt}{(' -flto=thin' if use_lto else '')})",
    )

    print("Phase 4: Stage 3 LLVM fixed-point verification (stage2 -> stage3.ll)...", flush=True)
    t_s3_emit = run_step(
        [str(stage2_exe), "llvm", "src/compiler/main.th", str(stage3_ll), "library", host_triple, "speed"],
        label=f"emit {stage3_ll.relative_to(ROOT)}",
    )

    b1 = stage1_ll.read_bytes()
    b2 = stage2_ll.read_bytes()
    b3 = stage3_ll.read_bytes()
    h1 = hashlib.sha256(b1).hexdigest()
    h2 = hashlib.sha256(b2).hexdigest()
    h3 = hashlib.sha256(b3).hexdigest()

    if b2 != b3:
        print(f"FAIL: stage2.ll ({len(b2)} bytes, sha256={h2}) != stage3.ll ({len(b3)} bytes, sha256={h3})", file=sys.stderr)
        return 1
    if b1 != b2:
        print(f"FAIL: stage1.ll ({len(b1)} bytes, sha256={h1}) != stage2.ll ({len(b2)} bytes, sha256={h2})", file=sys.stderr)
        return 1

    _atomic_copy_file(stage2_exe, final_exe)
    exe_size = final_exe.stat().st_size
    tooling_bin = (
        None
        if skip_tooling
        else build_thea_tooling(clang, llvm_runtime_objs, compiler=final_exe, force=force_runtime, cpu=cpu)
    )
    cli_bin = (
        None
        if skip_tooling
        else build_thea_cli(clang, llvm_runtime_objs, compiler=final_exe, force=force_runtime, cpu=cpu)
    )
    direct_x64_bin = (
        None
        if skip_tooling
        else build_thea_direct_x64_linux(clang, llvm_runtime_objs, force=force_runtime)
    )
    total_dt = time.perf_counter() - total_t0

    print("\n=== Thea Linux Unified LLVM Bootstrap & Self-Host Summary ===", flush=True)
    print(f"  Target triple:     {host_triple}", flush=True)
    print(f"  Runtime/FFI objs:  {t_rt:.2f}s", flush=True)
    print(f"  Stage 1 emit/link: {t_s1_emit:.2f}s / {t_s1_cc:.2f}s ({len(b1):,} bytes, sha256={h1[:16]}...)", flush=True)
    print(f"  Stage 2 emit/link: {t_s2_emit:.2f}s / {t_s2_cc:.2f}s ({len(b2):,} bytes, sha256={h2})", flush=True)
    print(f"  Stage 3 emit:      {t_s3_emit:.2f}s ({len(b3):,} bytes, sha256={h3})", flush=True)
    print("  stage1 == stage2:  PASS (exact match)", flush=True)
    print(f"  stage2 == stage3:  PASS (exact byte-for-byte LLVM IR fixed point, {len(b2):,} bytes)", flush=True)
    print(f"  Final compiler:    {final_exe} ({exe_size:,} bytes, native LLVM {s2_opt}{lto_tag})", flush=True)
    if direct_x64_bin is not None:
        print(f"  Direct x86-64 JIT: {direct_x64_bin} ({direct_x64_bin.stat().st_size:,} bytes, zero-LLVM direct-x64)", flush=True)
    if tooling_bin is not None:
        print(f"  Tooling / LSP CLI: {tooling_bin} ({tooling_bin.stat().st_size:,} bytes, native fmt/lint/doc/repl/lsp/doctor)", flush=True)
    if cli_bin is not None:
        print(f"  Native Thea CLI:   {cli_bin} ({cli_bin.stat().st_size:,} bytes, pure-Thea native CLI binary)", flush=True)
    print(f"  Total elapsed:     {total_dt:.2f}s", flush=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Build and self-host Thea on Linux.")
    parser.add_argument("--self-host", action="store_true", default=True, help="Run 3-stage self-host build and verification (default).")
    parser.add_argument("--no-self-host", dest="self_host", action="store_false", help=argparse.SUPPRESS)
    parser.add_argument("--force-runtime", action="store_true", help="Recompile runtime and FFI objects.")
    parser.add_argument("--dev", action="store_true", help="Fast -O0 build.")
    parser.add_argument("--lto", dest="lto", action="store_true", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--no-lto", dest="lto", action="store_false", help="Disable ThinLTO on Stage 2.")
    parser.add_argument("--cpu", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--skip-tooling", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        return bootstrap_and_self_host(
            force_runtime=args.force_runtime,
            dev=args.dev,
            lto=args.lto,
            cpu=args.cpu,
            self_host=args.self_host,
            skip_tooling=args.skip_tooling,
        )
    except Exception as exc:
        print(f"thea-build-linux: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
