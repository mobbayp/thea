#!/usr/bin/env python3
"""Bootstrap the Windows x64 compiler and verify three identical LLVM IR stages.

The Python recovery host emits stage 1. Each linked compiler emits the
next stage from the same source before stage 2 is installed.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

if __package__:
    from .build_common import ROOT, _content_hash_key, _is_cache_valid, _write_cache_stamp, run_step
else:
    from build_common import ROOT, _content_hash_key, _is_cache_valid, _write_cache_stamp, run_step

WIN_BUILD = ROOT / "build" / "win"
OBJ_DIR = WIN_BUILD / "obj"

LLVM_RUNTIME_DIR = ROOT / "src" / "compiler" / "codegen" / "llvm" / "runtime"
FFI_DIR = ROOT / "src" / "bridge" / "ffi"
OWNED_C = ROOT / "library" / "memory" / "owned_buffer.c"
ARENA_C = ROOT / "library" / "memory" / "arena.c"
METAL_STUB_C = ROOT / "library" / "metal" / "thea_metal_stub.c"
CUDA_BRIDGE_C = FFI_DIR / "cuda_bridge.c"

LLVM_RUNTIME_SOURCES: list[tuple[str, Path, list[Path]]] = [
    ("thea_llvm_runtime", LLVM_RUNTIME_DIR / "thea_llvm_runtime.c", []),
    ("callback_scope", FFI_DIR / "callback_scope.c", [FFI_DIR / "callback_scope.h"]),
    ("threads", FFI_DIR / "threads.c", [FFI_DIR / "threads.h", FFI_DIR / "callback_scope.h"]),
    ("sys", FFI_DIR / "sys.c", []),
    ("cuda_bridge", FFI_DIR / "cuda_bridge.c", []),
    ("owned_buffer", OWNED_C, []),
    ("arena", ARENA_C, []),
]

LLVM_STRICT_FP_FLAGS = ["-ffp-contract=off", "-fno-fast-math", "-Wno-override-module"]
LLVM_FAST_FP_FLAGS = ["-ffp-contract=fast", "-Wno-override-module"]


def llvm_fp_flags(*, fast_math: bool = False, fma: bool = False) -> list[str]:
    if fast_math:
        return ["-ffast-math", "-ffp-contract=fast", "-Wno-override-module"]
    if fma:
        return list(LLVM_FAST_FP_FLAGS)
    return list(LLVM_STRICT_FP_FLAGS)


def llvm_target_simd_flags(
    target_triple: str = "x86_64-pc-windows-msvc",
    cpu: str | None = None,
    *,
    fma: bool = False,
) -> list[str]:
    t = target_triple.lower()
    if cpu:
        if "aarch64" in t or "arm64" in t:
            return [f"-mcpu={cpu}"]
        flags = [f"-march={cpu}"]
        if fma and cpu != "native":
            flags.append("-mfma")
        return flags
    if "aarch64" in t or "arm64" in t:
        return []
    if "x86_64" in t or "amd64" in t:
        return ["-mavx2", "-mfma"] if fma else ["-mavx2"]
    return []


def is_windows_triple(target_triple: str) -> bool:
    t = target_triple.lower()
    return "windows" in t or "win32" in t or "mingw" in t


WIN_LIBS = ["-lws2_32", "-ladvapi32", "-lbcrypt", "-lkernel32"]
# Let the CRT and Win32 A APIs receive Thea's UTF-8 paths and arguments intact.
UTF8_MANIFEST = ROOT / "tools" / "windows_utf8.manifest"
EXE_FLAGS = [
    "-Wl,/STACK:33554432",
    "-Wl,/MANIFEST:EMBED",
    "-Xlinker", f"/MANIFESTINPUT:{UTF8_MANIFEST}",
]


def find_clang() -> str:
    env_cc = os.environ.get("THEA_WIN_CC")
    if env_cc and Path(env_cc).is_file():
        return env_cc
    default_llvm = Path(r"C:\Program Files\LLVM\bin\clang.exe")
    if default_llvm.is_file():
        return str(default_llvm)
    found = shutil.which("clang")
    if found:
        return found
    raise RuntimeError(
        "clang.exe not found; install LLVM at C:\\Program Files\\LLVM\\bin\\clang.exe "
        "or set THEA_WIN_CC"
    )


def has_lld(clang: str) -> bool:
    clang_dir = Path(clang).resolve().parent
    return (clang_dir / "lld-link.exe").is_file() or shutil.which("lld-link") is not None


def _runtime_c_flags(name: str, *, bitcode: bool) -> list[str]:
    opt = "-O3" if name == "thea_llvm_runtime" else "-O2"
    flags = [
        "-std=c11",
        opt,
        "-ffp-contract=off",
        "-fno-fast-math",
        "-Wall",
        "-Wextra",
        "-Werror",
    ]
    if name == "thea_llvm_runtime":
        flags.append("-mavx2")
    if bitcode:
        flags.extend(["-flto=thin", "-emit-llvm"])
    flags.append(f"-I{FFI_DIR}")
    return flags


def build_llvm_runtime_bitcode(clang: str, *, force: bool = False, quiet: bool = False) -> Path:
    OBJ_DIR.mkdir(parents=True, exist_ok=True)
    src = LLVM_RUNTIME_DIR / "thea_llvm_runtime.c"
    bc = OBJ_DIR / "thea_llvm_runtime.bc"
    flags = _runtime_c_flags("thea_llvm_runtime", bitcode=True)
    key = _content_hash_key(clang, flags, src, [])
    if force or not _is_cache_valid(bc, key):
        cmd = [clang, *flags, "-c", str(src), "-o", str(bc)]
        run_step(cmd, label="" if quiet else f"bitcode {src.relative_to(ROOT)}")
        _write_cache_stamp(bc, key)
    return bc


def build_llvm_runtime_objects(clang: str, *, force: bool = False, quiet: bool = False) -> list[Path]:
    OBJ_DIR.mkdir(parents=True, exist_ok=True)
    stale_c_rt = OBJ_DIR / "thea_runtime.obj"
    if stale_c_rt.is_file():
        stale_c_rt.unlink()

    objs: list[Path] = []
    tasks: list[tuple[list[str], Path, str, str]] = []
    for name, src, deps in LLVM_RUNTIME_SOURCES:
        obj = OBJ_DIR / f"{name}.obj"
        objs.append(obj)
        flags = _runtime_c_flags(name, bitcode=False)
        key = _content_hash_key(clang, flags, src, deps)
        if force or not _is_cache_valid(obj, key):
            cmd = [clang, *flags, "-c", str(src), "-o", str(obj)]
            tasks.append((cmd, obj, key, "" if quiet else f"compile {src.relative_to(ROOT)}"))

    rt_src = LLVM_RUNTIME_DIR / "thea_llvm_runtime.c"
    rt_bc = OBJ_DIR / "thea_llvm_runtime.bc"
    bc_flags = _runtime_c_flags("thea_llvm_runtime", bitcode=True)
    bc_key = _content_hash_key(clang, bc_flags, rt_src, [])
    if force or not _is_cache_valid(rt_bc, bc_key):
        bc_cmd = [clang, *bc_flags, "-c", str(rt_src), "-o", str(rt_bc)]
        tasks.append((bc_cmd, rt_bc, bc_key, "" if quiet else f"bitcode {rt_src.relative_to(ROOT)}"))

    if len(tasks) == 1:
        cmd, art, key, label = tasks[0]
        run_step(cmd, label=label)
        _write_cache_stamp(art, key)
    elif len(tasks) > 1:
        def _compile_one(item: tuple[list[str], Path, str, str]) -> None:
            cmd, art, key, label = item
            run_step(cmd, label=label)
            _write_cache_stamp(art, key)

        with ThreadPoolExecutor(max_workers=min(len(tasks), os.cpu_count() or 4)) as ex:
            list(ex.map(_compile_one, tasks))
    return objs


def build_metal_stub_object(clang: str, *, force: bool = False, quiet: bool = False) -> Path:
    """Compile and content-hash-cache `build/win/obj/thea_metal_stub.obj`."""
    OBJ_DIR.mkdir(parents=True, exist_ok=True)
    obj = OBJ_DIR / "thea_metal_stub.obj"
    flags = _runtime_c_flags("thea_metal_stub", bitcode=False)
    key = _content_hash_key(clang, flags, METAL_STUB_C, [])
    if force or not _is_cache_valid(obj, key):
        cmd = [clang, *flags, "-c", str(METAL_STUB_C), "-o", str(obj)]
        run_step(cmd, label="" if quiet else f"compile {METAL_STUB_C.relative_to(ROOT)}")
        _write_cache_stamp(obj, key)
    return obj


def build_cuda_bridge_object(clang: str, *, force: bool = False, quiet: bool = False) -> Path:
    """Compile and content-hash-cache `build/win/obj/cuda_bridge.obj`."""
    OBJ_DIR.mkdir(parents=True, exist_ok=True)
    obj = OBJ_DIR / "cuda_bridge.obj"
    flags = _runtime_c_flags("cuda_bridge", bitcode=False)
    key = _content_hash_key(clang, flags, CUDA_BRIDGE_C, [])
    if force or not _is_cache_valid(obj, key):
        cmd = [clang, *flags, "-c", str(CUDA_BRIDGE_C), "-o", str(obj)]
        run_step(cmd, label="" if quiet else f"compile {CUDA_BRIDGE_C.relative_to(ROOT)}")
        _write_cache_stamp(obj, key)
    return obj


_LLVM_DECL_METAL_RT_RE = re.compile(rb'(?m)^\s*declare\b[^\n]*@"?thea_metal_')
_LLVM_DECL_CUDA_RE = re.compile(rb'(?m)^\s*declare\b[^\n]*@"?thea_cuda_')


def detect_gpu_ir_deps(ll_path: Path) -> tuple[bool, bool]:
    """Inspect emitted LLVM IR declarations for `@thea_metal_` and `@thea_cuda_` symbols."""
    raw = ll_path.read_bytes()
    return (
        _LLVM_DECL_METAL_RT_RE.search(raw) is not None,
        _LLVM_DECL_CUDA_RE.search(raw) is not None,
    )


def _has_input_stem_ci(args: list[str], stems: set[str]) -> bool:
    targets = {s.lower() for s in stems}
    for arg in args:
        if not arg or arg.startswith("-"):
            continue
        # Normalize Windows backslashes so stem matching works identically on POSIX & Win32.
        stem = Path(arg.replace("\\", "/")).stem.lower()
        if stem in targets:
            return True
    return False


def resolve_gpu_linker_flags(
    clang: str,
    ll_path: Path,
    *,
    llvm_runtime_objs: list[Path] | None = None,
    existing_linker_flags: list[str] | None = None,
    quiet: bool = False,
) -> list[str]:
    """Return optional GPU stub/bridge `.obj` inputs required by `ll_path` without duplicates."""
    uses_metal, uses_cuda = detect_gpu_ir_deps(ll_path)
    existing = [str(o) for o in (llvm_runtime_objs or [])] + list(existing_linker_flags or [])
    gpu_objs: list[str] = []

    if uses_metal and not _has_input_stem_ci(existing, {"thea_metal_stub", "thea_metal_runtime"}):
        gpu_objs.append(str(build_metal_stub_object(clang, quiet=quiet)))

    if uses_cuda and not _has_input_stem_ci(existing, {"cuda_bridge"}):
        gpu_objs.append(str(build_cuda_bridge_object(clang, quiet=quiet)))

    return gpu_objs


def _resolve_runtime_inputs(
    clang: str, llvm_runtime_objs: list[Path], *, lto: bool, quiet: bool = False
) -> list[str]:
    if not lto:
        return [str(o) for o in llvm_runtime_objs]
    rt_bc = build_llvm_runtime_bitcode(clang, quiet=quiet)
    out: list[str] = []
    replaced = False
    for o in llvm_runtime_objs:
        if o.stem == "thea_llvm_runtime":
            out.append(str(rt_bc))
            replaced = True
        else:
            out.append(str(o))
    if not replaced:
        out.insert(0, str(rt_bc))
    return out


def _link_output(cmd: list[str], output: Path, label: str) -> float:
    # LLD treats '%' in a parent directory as part of its temporary-file
    # pattern. Use a relative output name there, including for DLL sidecars.
    if "%" in str(output.parent):
        return run_step([*cmd, "-o", output.name], cwd=output.parent.resolve(), label=label)
    return run_step([*cmd, "-o", str(output)], label=label)


def compile_llvm_executable(
    clang: str,
    ll_path: Path,
    out_exe: Path,
    llvm_runtime_objs: list[Path],
    *,
    opt: str = "-O3",
    target_triple: str = "x86_64-pc-windows-msvc",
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
    out_exe.parent.mkdir(parents=True, exist_ok=True)
    rt_inputs = _resolve_runtime_inputs(clang, llvm_runtime_objs, lto=lto, quiet=quiet)
    gpu_objs = resolve_gpu_linker_flags(
        clang,
        ll_path,
        llvm_runtime_objs=llvm_runtime_objs,
        existing_linker_flags=extra_linker_flags,
        quiet=quiet,
    )
    cmd = [
        clang,
        opt,
        *llvm_fp_flags(fast_math=fast_math, fma=fma),
        *llvm_target_simd_flags(target_triple, cpu=cpu, fma=fma),
    ]
    if debug:
        cmd.append("-g")
    if lto:
        cmd.extend(["-flto=thin", "-fuse-ld=lld"])
    elif is_windows_triple(target_triple) and has_lld(clang):
        cmd.append("-fuse-ld=lld")
    if remarks:
        cmd.append("-Rpass=loop-vectorize")
    cmd.extend([str(ll_path), *rt_inputs, *gpu_objs, *EXE_FLAGS])
    if debug and is_windows_triple(target_triple):
        cmd.append("-Wl,/DEBUG")
    cmd.extend([*WIN_LIBS, *(extra_linker_flags or [])])
    return _link_output(cmd, out_exe, label)


def compile_llvm_dll(
    clang: str,
    ll_path: Path,
    out_dll: Path,
    llvm_runtime_objs: list[Path],
    *,
    opt: str = "-O3",
    target_triple: str = "x86_64-pc-windows-msvc",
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
    out_dll.parent.mkdir(parents=True, exist_ok=True)
    rt_inputs = _resolve_runtime_inputs(clang, llvm_runtime_objs, lto=lto, quiet=quiet)
    gpu_objs = resolve_gpu_linker_flags(
        clang,
        ll_path,
        llvm_runtime_objs=llvm_runtime_objs,
        existing_linker_flags=extra_linker_flags,
        quiet=quiet,
    )
    cmd = [
        clang,
        opt,
        *llvm_fp_flags(fast_math=fast_math, fma=fma),
        *llvm_target_simd_flags(target_triple, cpu=cpu, fma=fma),
        "-shared",
    ]
    if debug:
        cmd.append("-g")
    if lto:
        cmd.extend(["-flto=thin", "-fuse-ld=lld"])
    elif is_windows_triple(target_triple) and has_lld(clang):
        cmd.append("-fuse-ld=lld")
    if remarks:
        cmd.append("-Rpass=loop-vectorize")
    cmd.extend([str(ll_path), *rt_inputs, *gpu_objs])
    if debug and is_windows_triple(target_triple):
        cmd.append("-Wl,/DEBUG")
    cmd.extend([*WIN_LIBS, *(extra_linker_flags or [])])
    return _link_output(cmd, out_dll, label)


def find_llvm_dll(clang: str) -> Path | None:
    """Return path to LLVM-C.dll alongside clang.exe if installed."""
    candidates = [
        Path(clang).resolve().parent / "LLVM-C.dll",
        Path(r"C:\Program Files\LLVM\bin\LLVM-C.dll"),
    ]
    for p in candidates:
        if p.is_file():
            return p
    return None


def find_llvm_nm(clang: str) -> Path | None:
    candidates = [
        Path(clang).resolve().parent / "llvm-nm.exe",
        Path(r"C:\Program Files\LLVM\bin\llvm-nm.exe"),
    ]
    for p in candidates:
        if p.is_file():
            return p
    found = shutil.which("llvm-nm")
    return Path(found) if found else None


def _generate_fast_win_exports_def(llvm_nm: Path, llvm_runtime_objs: list[Path], def_path: Path) -> Path:
    """Extract all defined `thea_*` global function symbols from runtime .obj files."""
    res = subprocess.run(
        [str(llvm_nm), "--defined-only", "--extern-only", *[str(o) for o in llvm_runtime_objs]],
        capture_output=True,
        text=True,
        check=True,
    )
    syms: set[str] = set()
    for line in res.stdout.splitlines():
        parts = line.strip().split()
        if len(parts) >= 3 and parts[1] == "T":
            sym = parts[2]
            if sym.startswith("thea_"):
                syms.add(sym)
    lines = ["EXPORTS", *[f"  {s}" for s in sorted(syms)]]
    content = "\n".join(lines) + "\n"
    if not def_path.is_file() or def_path.read_text(encoding="utf-8") != content:
        def_path.write_text(content, encoding="utf-8")
    return def_path


def build_thea_fast_win(clang: str, llvm_runtime_objs: list[Path], *, force: bool = False) -> Path | None:
    """Build native in-process OrcV2 LLJIT fast-run binary `build/win/thea-fast-win.exe`."""
    dll_path = find_llvm_dll(clang)
    llvm_nm = find_llvm_nm(clang)
    src = ROOT / "tools" / "thea_fast_win.c"
    if dll_path is None or llvm_nm is None or not src.is_file():
        return None
    OBJ_DIR.mkdir(parents=True, exist_ok=True)
    out = WIN_BUILD / "thea-fast-win.exe"
    def_path = _generate_fast_win_exports_def(llvm_nm, llvm_runtime_objs, OBJ_DIR / "thea_fast_win_exports.def")

    dll_c_lit = str(dll_path).replace("\\", "\\\\")
    flags = [
        "-std=c11",
        "-O3",
        "-mavx2",
        "-ffp-contract=off",
        "-fno-fast-math",
        "-Wall",
        "-Wextra",
        "-Werror",
        f'-DTHEA_LLVM_DLL_PATH="{dll_c_lit}"',
    ]
    key = _content_hash_key(clang, [*flags, *EXE_FLAGS], src, [def_path, UTF8_MANIFEST, *llvm_runtime_objs])
    if force or not _is_cache_valid(out, key):
        cmd = [
            clang,
            *flags,
            str(src),
            *[str(o) for o in llvm_runtime_objs],
            *(["-fuse-ld=lld"] if has_lld(clang) else []),
            f"-Wl,/DEF:{def_path}",
            *EXE_FLAGS,
            *WIN_LIBS,
            "-o",
            str(out),
        ]
        run_step(cmd, label=f"link {out.relative_to(ROOT)} (OrcV2 LLJIT fast path)")
        _write_cache_stamp(out, key)
    return out


def build_thea_direct_x64_win(
    clang: str, llvm_runtime_objs: list[Path], *, force: bool = False
) -> tuple[Path | None, Path | None]:
    """Build zero-LLVM x86-64 direct IR JIT `thea-direct-x64.exe` + `thea_runtime_win.dll`."""
    build_script = ROOT / "tools" / "direct_ir_x64" / "build.py"
    if not build_script.is_file() or find_llvm_nm(clang) is None:
        return None, None
    import importlib.util

    spec = importlib.util.spec_from_file_location("_thea_direct_ir_x64_build", build_script)
    if spec is None or spec.loader is None:
        return None, None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    direct_exe = mod.build_thea_direct_x64(clang, force=force)
    rt_dll = mod.build_thea_runtime_win_dll(clang, rt_objs=llvm_runtime_objs, force=force)
    return direct_exe, rt_dll


def build_thea_tooling(
    clang: str | None = None,
    llvm_runtime_objs: list[Path] | None = None,
    *,
    compiler: Path | None = None,
    force: bool = False,
    cpu: str | None = None,
    quiet: bool = False,
) -> Path | None:
    """Build native self-hosted developer tooling & LSP binary `build/win/thea-tooling.exe`."""
    src = ROOT / "tools" / "tooling.th"
    comp = compiler or (WIN_BUILD / "thea-compiler.exe")
    out = WIN_BUILD / "thea-tooling.exe"
    if not src.is_file():
        return out if (out.is_file() and not force) else None
    if not comp.is_file():
        return None
    cc = clang or find_clang()
    rt_objs = (
        llvm_runtime_objs
        if llvm_runtime_objs is not None
        else build_llvm_runtime_objects(cc, force=force, quiet=quiet)
    )
    WIN_BUILD.mkdir(parents=True, exist_ok=True)
    OBJ_DIR.mkdir(parents=True, exist_ok=True)
    out = WIN_BUILD / "thea-tooling.exe"
    ll_path = OBJ_DIR / "thea-tooling.ll"
    deps = [src, comp, *rt_objs]
    need = force or not out.is_file() or any(d.stat().st_mtime > out.stat().st_mtime for d in deps if d.is_file())
    if need:
        run_step(
            [str(comp), "llvm", str(src), str(ll_path), str(ROOT / "library"), "x86_64-pc-windows-msvc", "speed"],
            label="" if quiet else f"emit {ll_path.relative_to(ROOT)} (native LSP & tooling)",
        )
        compile_llvm_executable(
            cc,
            ll_path,
            out,
            rt_objs,
            opt="-O2",
            target_triple="x86_64-pc-windows-msvc",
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
    """Build native pure-Thea CLI binary `build/win/thea.exe`."""
    cli_dir = ROOT / "tools" / "cli"
    src = cli_dir / "main.th"
    comp = compiler or (WIN_BUILD / "thea-compiler.exe")
    out = WIN_BUILD / "thea.exe"
    if not src.is_file():
        return out if (out.is_file() and not force) else None
    if not comp.is_file():
        return None
    cc = clang or find_clang()
    rt_objs = (
        llvm_runtime_objs
        if llvm_runtime_objs is not None
        else build_llvm_runtime_objects(cc, force=force, quiet=quiet)
    )
    WIN_BUILD.mkdir(parents=True, exist_ok=True)
    OBJ_DIR.mkdir(parents=True, exist_ok=True)
    ll_path = OBJ_DIR / "thea-cli.ll"
    cli_sources = sorted(p for p in cli_dir.glob("*.th") if p != src)
    deps = [*cli_sources, comp, *rt_objs]
    key = _content_hash_key(cc, ["thea-cli", "x86_64-pc-windows-msvc", "-O2", cpu or ""], src, deps)
    if force or not _is_cache_valid(out, key):
        run_step(
            [str(comp), "llvm", str(src), str(ll_path), str(ROOT / "library"), "x86_64-pc-windows-msvc", "speed"],
            label="" if quiet else f"emit {ll_path.relative_to(ROOT)} (pure-Thea native CLI)",
        )
        compile_llvm_executable(
            cc,
            ll_path,
            out,
            rt_objs,
            opt="-O2",
            target_triple="x86_64-pc-windows-msvc",
            cpu=cpu,
            lto=False,
            label="" if quiet else f"link {out.relative_to(ROOT)} (-O2)",
            quiet=quiet,
        )
        _write_cache_stamp(out, key)
    return out


def bootstrap_and_self_host(
    *,
    force_runtime: bool = False,
    dev: bool = False,
    lto: bool = False,
    cpu: str | None = None,
) -> int:
    total_t0 = time.perf_counter()
    clang = find_clang()
    WIN_BUILD.mkdir(parents=True, exist_ok=True)
    host_triple = "x86_64-pc-windows-msvc"
    s1_opt = "-O0" if dev else "-O1"
    s2_opt = "-O0" if dev else "-O3"

    print(f"Thea Windows x64 Unified LLVM Bootstrapper (compiler: {clang})", flush=True)
    print("Phase 1: Parallel content-hashed Windows LLVM runtime (.obj + ThinLTO .bc), GPU stubs & FFI shims...", flush=True)
    t_rt0 = time.perf_counter()
    llvm_runtime_objs = build_llvm_runtime_objects(clang, force=force_runtime)
    build_metal_stub_object(clang, force=force_runtime)
    t_rt = time.perf_counter() - t_rt0

    stage1_ll = WIN_BUILD / "stage1.ll"
    stage1_exe = WIN_BUILD / "thea-compiler-stage1.exe"
    stage2_ll = WIN_BUILD / "stage2.ll"
    stage2_exe = WIN_BUILD / "thea-compiler-stage2.exe"
    stage3_ll = WIN_BUILD / "stage3.ll"
    final_exe = WIN_BUILD / "thea-compiler.exe"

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
        opt=s1_opt,
        target_triple=host_triple,
        cpu=cpu,
        label=f"link {stage1_exe.relative_to(ROOT)} ({s1_opt})",
    )

    print(f"Phase 3: Stage 2 LLVM self-host compile (stage1.exe -> stage2.ll -> stage2.exe {s2_opt}{'+ThinLTO' if lto else ''})...", flush=True)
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
        lto=lto,
        label=f"link {stage2_exe.relative_to(ROOT)} ({s2_opt}{'+ThinLTO' if lto else ''})",
    )

    print("Phase 4: Stage 3 LLVM fixed-point verification (stage2.exe -> stage3.ll)...", flush=True)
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

    shutil.copy2(stage2_exe, final_exe)
    exe_size = final_exe.stat().st_size
    direct_x64_exe, rt_dll = build_thea_direct_x64_win(clang, llvm_runtime_objs, force=force_runtime)
    fast_exe = build_thea_fast_win(clang, llvm_runtime_objs, force=force_runtime)
    tooling_exe = build_thea_tooling(clang, llvm_runtime_objs, compiler=final_exe, force=force_runtime, cpu=cpu)
    cli_exe = build_thea_cli(clang, llvm_runtime_objs, compiler=final_exe, force=force_runtime, cpu=cpu)
    total_dt = time.perf_counter() - total_t0

    print("\n=== Thea Windows Unified LLVM Bootstrap & Self-Host Summary ===", flush=True)
    print(f"  Runtime/FFI objs:  {t_rt:.2f}s", flush=True)
    print(f"  Stage 1 emit/link: {t_s1_emit:.2f}s / {t_s1_cc:.2f}s ({len(b1):,} bytes, sha256={h1[:16]}...)", flush=True)
    print(f"  Stage 2 emit/link: {t_s2_emit:.2f}s / {t_s2_cc:.2f}s ({len(b2):,} bytes, sha256={h2})", flush=True)
    print(f"  Stage 3 emit:      {t_s3_emit:.2f}s ({len(b3):,} bytes, sha256={h3})", flush=True)
    print(f"  stage1 == stage2:  PASS (exact match)", flush=True)
    print(f"  stage2 == stage3:  PASS (exact byte-for-byte LLVM IR fixed point, {len(b2):,} bytes)", flush=True)
    print(f"  Final compiler:    {final_exe} ({exe_size:,} bytes, native LLVM {s2_opt}{'+ThinLTO' if lto else ''})", flush=True)
    if direct_x64_exe is not None:
        rt_note = f", runtime {rt_dll.stat().st_size:,} bytes" if rt_dll is not None and rt_dll.is_file() else ""
        print(f"  Direct x86-64 JIT: {direct_x64_exe} ({direct_x64_exe.stat().st_size:,} bytes, zero-LLVM direct-x64{rt_note})", flush=True)
    if fast_exe is not None:
        print(f"  Fast-run LLJIT:    {fast_exe} ({fast_exe.stat().st_size:,} bytes, in-process LLVM 23 OrcLLJIT)", flush=True)
    if tooling_exe is not None:
        print(f"  Tooling / LSP CLI: {tooling_exe} ({tooling_exe.stat().st_size:,} bytes, native fmt/lint/doc/repl/lsp/doctor)", flush=True)
    if cli_exe is not None:
        print(f"  Native Thea CLI:   {cli_exe} ({cli_exe.stat().st_size:,} bytes, pure-Thea native CLI binary)", flush=True)
    print(f"  Total elapsed:     {total_dt:.2f}s", flush=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Build and self-host Thea on Windows (x64).")
    parser.add_argument("--self-host", action="store_true", help="Run 3-stage self-host build and verification (default).")
    parser.add_argument("--force-runtime", action="store_true", help="Recompile runtime and FFI objects.")
    parser.add_argument("--dev", action="store_true", help="Fast -O0 build.")
    parser.add_argument("--lto", action="store_true", help="Enable ThinLTO on Stage 2.")
    parser.add_argument("--cpu", default=None, help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        return bootstrap_and_self_host(force_runtime=args.force_runtime, dev=args.dev, lto=args.lto, cpu=args.cpu)
    except Exception as exc:
        print(f"thea-build-windows: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
