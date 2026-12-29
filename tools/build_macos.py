#!/usr/bin/env python3
"""Bootstrap the macOS arm64 compiler and verify three identical LLVM IR stages.

The Python recovery host emits stage 1. Each linked compiler emits the
next stage from the same source before stage 2 is installed.
"""

from __future__ import annotations

import argparse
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

MAC_BUILD = ROOT / "build" / "mac"
OBJ_DIR = MAC_BUILD / "obj"

HOST_TRIPLE = "aarch64-apple-darwin"

LLVM_RUNTIME_DIR = ROOT / "src" / "compiler" / "codegen" / "llvm" / "runtime"
FFI_DIR = ROOT / "src" / "bridge" / "ffi"
OWNED_C = ROOT / "library" / "memory" / "owned_buffer.c"
ARENA_C = ROOT / "library" / "memory" / "arena.c"
METAL_RUNTIME_M = ROOT / "library" / "metal" / "thea_metal_runtime.m"
METAL_STUB_C = ROOT / "library" / "metal" / "thea_metal_stub.c"
CUDA_BRIDGE_C = FFI_DIR / "cuda_bridge.c"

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
MAC_LIBS = ["-lm", "-lpthread"]
# 32 MiB for the compiler, AOT programs and the main thread executing JIT code.
MAC_STACK_FLAGS = ["-Wl,-stack_size,0x2000000"]


def llvm_fp_flags(*, fast_math: bool = False, fma: bool = False) -> list[str]:
    if fast_math:
        return ["-ffast-math", "-ffp-contract=fast", "-Wno-override-module"]
    if fma:
        return list(LLVM_FAST_FP_FLAGS)
    return list(LLVM_STRICT_FP_FLAGS)


def is_darwin_triple(target_triple: str) -> bool:
    t = target_triple.lower()
    return "darwin" in t or "apple" in t or "macosx" in t


def is_aarch64_triple(target_triple: str) -> bool:
    t = target_triple.lower()
    return "aarch64" in t or "arm64" in t


def llvm_target_simd_flags(target_triple: str = HOST_TRIPLE, cpu: str | None = None) -> list[str]:
    t = target_triple.lower()
    if cpu:
        if cpu.lower() in ("portable", "generic"):
            if is_aarch64_triple(t):
                return ["-march=armv8-a"]
            if "x86_64" in t or "amd64" in t:
                return ["-march=x86-64"]
            return []
        if is_aarch64_triple(t):
            if cpu.lower().startswith("armv"):
                return [f"-march={cpu}"]
            return [f"-mcpu={cpu}"]
        return [f"-march={cpu}"]
    if is_darwin_triple(t) and is_aarch64_triple(t):
        return ["-mcpu=native"]
    if "x86_64" in t or "amd64" in t:
        return ["-mavx2"]
    return []


def find_clang() -> str:
    env_cc = os.environ.get("THEA_MAC_CC")
    if env_cc and Path(env_cc).is_file():
        return env_cc
    for candidate in (
        Path("/opt/homebrew/opt/llvm/bin/clang"),
        Path("/usr/local/opt/llvm/bin/clang"),
        Path("/usr/bin/clang"),
    ):
        if candidate.is_file():
            return str(candidate)
    found = shutil.which("clang")
    if found:
        return found
    raise RuntimeError(
        "clang not found; install Homebrew LLVM (`brew install llvm`), "
        "Xcode Command Line Tools, or set THEA_MAC_CC"
    )


def find_lto_linker_flags(clang: str) -> list[str]:
    """Return explicit libLTO flags if Homebrew LLVM provides libLTO.dylib."""
    clang_path = Path(clang).resolve()
    # e.g. /opt/homebrew/Cellar/llvm/23.1.2/bin/clang-23 -> ../lib/libLTO.dylib
    lib_lto = clang_path.parent.parent / "lib" / "libLTO.dylib"
    if lib_lto.is_file():
        return ["-Xlinker", "-lto_library", "-Xlinker", str(lib_lto)]
    return []


def build_llvm_runtime_bitcode(
    clang: str, *, force: bool = False, cpu: str | None = "native", quiet: bool = False
) -> Path:
    OBJ_DIR.mkdir(parents=True, exist_ok=True)
    src = LLVM_RUNTIME_DIR / "thea_llvm_runtime.c"
    bc = OBJ_DIR / "thea_llvm_runtime.bc"
    flags = [
        "-std=c11",
        "-O3",
        *llvm_target_simd_flags(HOST_TRIPLE, cpu=cpu),
        "-ffp-contract=off",
        "-fno-fast-math",
        "-Wall",
        "-Wextra",
        "-Werror",
        "-flto=thin",
        "-emit-llvm",
        f"-I{FFI_DIR}",
    ]
    key = _content_hash_key(clang, flags, src, [])
    if force or not _is_cache_valid(bc, key):
        cmd = [clang, *flags, "-c", str(src), "-o", str(bc)]
        run_step(cmd, label="" if quiet else f"bitcode {src.relative_to(ROOT)}")
        _write_cache_stamp(bc, key)
    return bc


def build_llvm_runtime_objects(
    clang: str, *, force: bool = False, cpu: str | None = "native", quiet: bool = False
) -> list[Path]:
    OBJ_DIR.mkdir(parents=True, exist_ok=True)
    objs: list[Path] = []
    for name, src, deps in LLVM_RUNTIME_SOURCES:
        obj = OBJ_DIR / f"{name}.o"
        objs.append(obj)
        flags = [
            "-std=c11",
            "-O3",
            *llvm_target_simd_flags(HOST_TRIPLE, cpu=cpu),
            "-ffp-contract=off",
            "-fno-fast-math",
            "-Wall",
            "-Wextra",
            "-Werror",
            f"-I{FFI_DIR}",
        ]
        key = _content_hash_key(clang, flags, src, deps)
        if force or not _is_cache_valid(obj, key):
            cmd = [clang, *flags, "-c", str(src), "-o", str(obj)]
            run_step(cmd, label="" if quiet else f"compile {src.relative_to(ROOT)}")
            _write_cache_stamp(obj, key)
    build_llvm_runtime_bitcode(clang, force=force, cpu=cpu, quiet=quiet)
    return objs


def build_metal_runtime_object(
    clang: str, *, force: bool = False, cpu: str | None = "native", quiet: bool = False
) -> Path:
    """Compile and cache `build/mac/obj/thea_metal_runtime.o` (Objective-C ARC)."""
    OBJ_DIR.mkdir(parents=True, exist_ok=True)
    obj = OBJ_DIR / "thea_metal_runtime.o"
    flags = [
        "-fobjc-arc",
        "-O3",
        *llvm_target_simd_flags(HOST_TRIPLE, cpu=cpu),
        "-ffp-contract=off",
        "-fno-fast-math",
        "-Wall",
        "-Wextra",
        "-Werror",
    ]
    key = _content_hash_key(clang, flags, METAL_RUNTIME_M, [])
    if force or not _is_cache_valid(obj, key):
        cmd = [clang, *flags, "-c", str(METAL_RUNTIME_M), "-o", str(obj)]
        run_step(cmd, label="" if quiet else f"compile {METAL_RUNTIME_M.relative_to(ROOT)}")
        _write_cache_stamp(obj, key)
    return obj


def build_metal_stub_object(
    clang: str, *, force: bool = False, cpu: str | None = "native", quiet: bool = False
) -> Path:
    """Compile and cache `build/mac/obj/thea_metal_stub.o` (non-Apple Metal stub)."""
    OBJ_DIR.mkdir(parents=True, exist_ok=True)
    obj = OBJ_DIR / "thea_metal_stub.o"
    flags = [
        "-std=c11",
        "-O2",
        *llvm_target_simd_flags(HOST_TRIPLE, cpu=cpu),
        "-ffp-contract=off",
        "-fno-fast-math",
        "-Wall",
        "-Wextra",
        "-Werror",
    ]
    key = _content_hash_key(clang, flags, METAL_STUB_C, [])
    if force or not _is_cache_valid(obj, key):
        cmd = [clang, *flags, "-c", str(METAL_STUB_C), "-o", str(obj)]
        run_step(cmd, label="" if quiet else f"compile {METAL_STUB_C.relative_to(ROOT)}")
        _write_cache_stamp(obj, key)
    return obj


def build_cuda_bridge_object(
    clang: str, *, force: bool = False, cpu: str | None = "native", quiet: bool = False
) -> Path:
    """Compile and cache `build/mac/obj/cuda_bridge.o` (pure C11 dlopen CUDA bridge)."""
    OBJ_DIR.mkdir(parents=True, exist_ok=True)
    obj = OBJ_DIR / "cuda_bridge.o"
    flags = [
        "-std=c11",
        "-O3",
        *llvm_target_simd_flags(HOST_TRIPLE, cpu=cpu),
        "-ffp-contract=off",
        "-fno-fast-math",
        "-Wall",
        "-Wextra",
        "-Werror",
        f"-I{FFI_DIR}",
    ]
    key = _content_hash_key(clang, flags, CUDA_BRIDGE_C, [])
    if force or not _is_cache_valid(obj, key):
        cmd = [clang, *flags, "-c", str(CUDA_BRIDGE_C), "-o", str(obj)]
        run_step(cmd, label="" if quiet else f"compile {CUDA_BRIDGE_C.relative_to(ROOT)}")
        _write_cache_stamp(obj, key)
    return obj


_LLVM_DECL_METAL_RT_RE = re.compile(rb'(?m)^\s*declare\b[^\n]*@"?thea_metal_')
_LLVM_DECL_METAL_OBJC_RE = re.compile(rb'(?m)^\s*declare\b[^\n]*@"?MTLCreateSystemDefaultDevice\b')
_LLVM_DECL_CUDA_RE = re.compile(rb'(?m)^\s*declare\b[^\n]*@"?thea_cuda_')


def detect_gpu_ir_deps(ll_path: Path) -> tuple[bool, bool, bool]:
    """Inspect emitted LLVM IR declarations for Metal runtime, raw Metal ObjC, and CUDA bridge refs."""
    raw = ll_path.read_bytes()
    uses_metal_rt = _LLVM_DECL_METAL_RT_RE.search(raw) is not None
    uses_metal_objc = _LLVM_DECL_METAL_OBJC_RE.search(raw) is not None
    uses_cuda = _LLVM_DECL_CUDA_RE.search(raw) is not None
    return uses_metal_rt, uses_metal_objc, uses_cuda


def _has_framework_flag(flags: list[str], framework: str) -> bool:
    for idx in range(len(flags) - 1):
        if flags[idx] == "-framework" and flags[idx + 1] == framework:
            return True
    return False


def _has_input_stem(args: list[str], stems: set[str]) -> bool:
    for arg in args:
        if not arg or arg.startswith("-"):
            continue
        if Path(arg).stem in stems:
            return True
    return False


def resolve_gpu_linker_flags(
    clang: str,
    ll_path: Path,
    *,
    target_triple: str = HOST_TRIPLE,
    cpu: str | None = None,
    existing_linker_flags: list[str] | None = None,
    quiet: bool = False,
) -> tuple[list[str], list[str]]:
    """Return `(gpu_obj_inputs, gpu_framework_flags)` required by `ll_path` without duplicates."""
    uses_metal_rt, uses_metal_objc, uses_cuda = detect_gpu_ir_deps(ll_path)
    existing = list(existing_linker_flags or [])
    gpu_objs: list[str] = []
    gpu_flags: list[str] = []

    has_metal_stub = _has_input_stem(existing, {"thea_metal_stub"})
    has_metal_rt_obj = _has_input_stem(existing, {"thea_metal_runtime"})
    has_cuda_obj = _has_input_stem(existing, {"cuda_bridge"})

    if uses_metal_rt and not has_metal_stub and is_darwin_triple(target_triple):
        if not has_metal_rt_obj:
            gpu_objs.append(str(build_metal_runtime_object(clang, cpu=cpu or "native", quiet=quiet)))
        if not _has_framework_flag(existing, "Metal"):
            gpu_flags.extend(["-framework", "Metal"])
        if not _has_framework_flag(existing, "Foundation"):
            gpu_flags.extend(["-framework", "Foundation"])
    elif uses_metal_objc and not has_metal_stub and is_darwin_triple(target_triple):
        if not _has_framework_flag(existing, "Metal"):
            gpu_flags.extend(["-framework", "Metal"])
        if not _has_framework_flag(existing, "Foundation"):
            gpu_flags.extend(["-framework", "Foundation"])

    if uses_cuda and not has_cuda_obj:
        gpu_objs.append(str(build_cuda_bridge_object(clang, cpu=cpu or "native", quiet=quiet)))

    return gpu_objs, gpu_flags


def _resolve_runtime_inputs(
    clang: str, llvm_runtime_objs: list[Path], *, lto: bool, cpu: str | None = "native", quiet: bool = False
) -> list[str]:
    if not lto:
        return [str(o) for o in llvm_runtime_objs]
    rt_bc = build_llvm_runtime_bitcode(clang, cpu=cpu, quiet=quiet)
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


def compile_llvm_executable(
    clang: str,
    ll_path: Path,
    out_exe: Path,
    llvm_runtime_objs: list[Path],
    *,
    opt: str = "-O3",
    target_triple: str = HOST_TRIPLE,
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
    rt_inputs = _resolve_runtime_inputs(clang, llvm_runtime_objs, lto=lto, cpu=cpu or "native", quiet=quiet)
    gpu_objs, gpu_flags = resolve_gpu_linker_flags(
        clang,
        ll_path,
        target_triple=target_triple,
        cpu=cpu,
        existing_linker_flags=extra_linker_flags,
        quiet=quiet,
    )
    cmd = [
        clang,
        opt,
        *llvm_fp_flags(fast_math=fast_math, fma=fma),
        *llvm_target_simd_flags(target_triple, cpu=cpu),
    ]
    if debug:
        cmd.append("-g")
    if lto:
        cmd.append("-flto=thin")
        cmd.extend(find_lto_linker_flags(clang))
    if remarks:
        cmd.append("-Rpass=loop-vectorize")
    cmd.extend([str(ll_path), *rt_inputs, *gpu_objs])
    if is_darwin_triple(target_triple):
        cmd.extend(MAC_STACK_FLAGS)
    cmd.extend([*MAC_LIBS, *gpu_flags, *(extra_linker_flags or []), "-o", str(out_exe)])
    return run_step(cmd, label=label)


def compile_llvm_dylib(
    clang: str,
    ll_path: Path,
    out_dylib: Path,
    llvm_runtime_objs: list[Path],
    *,
    opt: str = "-O3",
    target_triple: str = HOST_TRIPLE,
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
    out_dylib.parent.mkdir(parents=True, exist_ok=True)
    rt_inputs = _resolve_runtime_inputs(clang, llvm_runtime_objs, lto=lto, cpu=cpu or "native", quiet=quiet)
    gpu_objs, gpu_flags = resolve_gpu_linker_flags(
        clang,
        ll_path,
        target_triple=target_triple,
        cpu=cpu,
        existing_linker_flags=extra_linker_flags,
        quiet=quiet,
    )
    cmd = [
        clang,
        opt,
        *llvm_fp_flags(fast_math=fast_math, fma=fma),
        *llvm_target_simd_flags(target_triple, cpu=cpu),
        "-dynamiclib",
        "-Xlinker",
        "-install_name",
        "-Xlinker",
        f"@rpath/{out_dylib.name}",
    ]
    if debug:
        cmd.append("-g")
    if lto:
        cmd.append("-flto=thin")
        cmd.extend(find_lto_linker_flags(clang))
    if remarks:
        cmd.append("-Rpass=loop-vectorize")
    cmd.extend([str(ll_path), *rt_inputs, *gpu_objs, *MAC_LIBS, *gpu_flags, *(extra_linker_flags or []), "-o", str(out_dylib)])
    return run_step(cmd, label=label)


def find_llvm_prefix(clang: str) -> Path | None:
    """Return Homebrew/LLVM prefix directory containing include/llvm-c and lib/libLLVM.dylib."""
    candidates = [
        Path(clang).resolve().parent.parent,
        Path("/opt/homebrew/opt/llvm"),
        Path("/usr/local/opt/llvm"),
    ]
    for p in candidates:
        if (p / "include" / "llvm-c" / "LLJIT.h").is_file() and (p / "lib" / "libLLVM.dylib").is_file():
            return p
    return None


LEAN_LLVM_EXPORTS = [
    "_LLVMInitializeAArch64TargetInfo",
    "_LLVMInitializeAArch64Target",
    "_LLVMInitializeAArch64TargetMC",
    "_LLVMInitializeAArch64AsmPrinter",
    "_LLVMGetDefaultTargetTriple",
    "_LLVMGetHostCPUName",
    "_LLVMGetHostCPUFeatures",
    "_LLVMDisposeMessage",
    "_LLVMGetTargetFromTriple",
    "_LLVMCreateTargetMachine",
    "_LLVMDisposeTargetMachine",
    "_LLVMCreateTargetDataLayout",
    "_LLVMDisposeTargetData",
    "_LLVMCreateMemoryBufferWithMemoryRange",
    "_LLVMParseIRInContext",
    "_LLVMSetTarget",
    "_LLVMSetModuleDataLayout",
    "_LLVMGetFirstFunction",
    "_LLVMGetNextFunction",
    "_LLVMGetLinkage",
    "_LLVMIsDeclaration",
    "_LLVMGetFirstUse",
    "_LLVMDeleteFunction",
    "_LLVMGetNamedFunction",
    "_LLVMSetValueName2",
    "_LLVMCreatePassBuilderOptions",
    "_LLVMDisposePassBuilderOptions",
    "_LLVMPassBuilderOptionsSetLoopVectorization",
    "_LLVMPassBuilderOptionsSetSLPVectorization",
    "_LLVMPassBuilderOptionsSetLoopUnrolling",
    "_LLVMPassBuilderOptionsSetLoopInterleaving",
    "_LLVMRunPasses",
    "_LLVMGetErrorMessage",
    "_LLVMDisposeErrorMessage",
    "_LLVMOrcJITTargetMachineBuilderCreateFromTargetMachine",
    "_LLVMOrcCreateLLJITBuilder",
    "_LLVMOrcLLJITBuilderSetJITTargetMachineBuilder",
    "_LLVMOrcCreateLLJIT",
    "_LLVMOrcDisposeLLJIT",
    "_LLVMOrcLLJITGetGlobalPrefix",
    "_LLVMOrcLLJITGetMainJITDylib",
    "_LLVMOrcLLJITGetExecutionSession",
    "_LLVMOrcExecutionSessionIntern",
    "_LLVMOrcAbsoluteSymbols",
    "_LLVMOrcJITDylibDefine",
    "_LLVMOrcCreateDynamicLibrarySearchGeneratorForProcess",
    "_LLVMOrcJITDylibAddGenerator",
    "_LLVMOrcDisposeThreadSafeContext",
    "_LLVMOrcCreateNewThreadSafeModule",
    "_LLVMOrcLLJITAddLLVMIRModule",
    "_LLVMOrcLLJITLookup",
]


def _lean_llvm_tsc_exports(prefix: Path) -> list[str]:
    """Detect whether the host LLVM exports LLVM 21+ or LLVM 20 ORC TSC symbols."""
    probe_lib = prefix / "lib" / "libLLVMOrcJIT.a"
    if not probe_lib.is_file():
        probe_lib = prefix / "lib" / "libLLVM.dylib"
    defined: set[str] = set()
    if probe_lib.is_file() and shutil.which("nm"):
        res = subprocess.run(["nm", "-gU", str(probe_lib)], capture_output=True, text=True, check=False)
        for line in res.stdout.splitlines():
            parts = line.split()
            if parts:
                defined.add(parts[-1])
    exports: list[str] = []
    if "_LLVMOrcCreateNewThreadSafeContextFromLLVMContext" in defined:
        exports.extend(["_LLVMContextCreate", "_LLVMOrcCreateNewThreadSafeContextFromLLVMContext"])
    if "_LLVMOrcThreadSafeContextGetContext" in defined:
        exports.extend(["_LLVMOrcCreateNewThreadSafeContext", "_LLVMOrcThreadSafeContextGetContext"])
    if not exports:
        exports.extend(["_LLVMContextCreate", "_LLVMOrcCreateNewThreadSafeContextFromLLVMContext"])
    return exports


def build_lean_llvm_m6_dylib(clang: str, prefix: Path, *, force: bool = False) -> Path | None:
    """Build dead-stripped AArch64-only `build/mac/libthea_llvm_m6.dylib` (~1.6 ms dlopen)."""
    llvm_config = prefix / "bin" / "llvm-config"
    clangxx = Path(clang).with_name("clang++")
    if not llvm_config.is_file() or not clangxx.is_file():
        return None
    if not (prefix / "lib" / "libLLVMAArch64CodeGen.a").is_file():
        return None
    out = MAC_BUILD / "libthea_llvm_m6.dylib"
    exp_file = OBJ_DIR / "thea_llvm_m6_exports.txt"
    exp_text = "\n".join(LEAN_LLVM_EXPORTS + _lean_llvm_tsc_exports(prefix)) + "\n"
    exp_changed = not exp_file.is_file() or exp_file.read_text(encoding="utf-8") != exp_text
    if exp_changed:
        OBJ_DIR.mkdir(parents=True, exist_ok=True)
        exp_file.write_text(exp_text, encoding="utf-8")
    need = force or exp_changed or not out.is_file()
    if not need:
        return out

    MAC_BUILD.mkdir(parents=True, exist_ok=True)
    static_libs = subprocess.check_output(
        [
            str(llvm_config),
            "--link-static",
            "--libs",
            "aarch64codegen",
            "aarch64desc",
            "aarch64info",
            "orcjit",
            "passes",
            "irreader",
        ],
        text=True,
    ).split()
    lib_dirs = [f"-L{prefix / 'lib'}"]
    for extra_lib in (Path("/opt/homebrew/lib"), Path("/usr/local/lib")):
        if extra_lib.is_dir():
            lib_dirs.append(f"-L{extra_lib}")
    sys_libs = ["-lm", "-lz"]
    if any((Path(d[2:]) / "libzstd.dylib").is_file() or (Path(d[2:]) / "libzstd.a").is_file() for d in lib_dirs):
        sys_libs.append("-lzstd")
    cmd = [
        str(clangxx),
        "-O3",
        "-mcpu=native",
        "-dynamiclib",
        "-Wl,-dead_strip",
        f"-Wl,-exported_symbols_list,{exp_file}",
        *lib_dirs,
        *static_libs,
        *sys_libs,
        "-o",
        str(out),
    ]
    run_step(cmd, label=f"link {out.relative_to(ROOT)} (dead-stripped AArch64-only LLVM)")
    if shutil.which("strip"):
        subprocess.run(["strip", "-x", str(out)], check=False)
    if shutil.which("codesign"):
        subprocess.run(["codesign", "--force", "--sign", "-", str(out)], capture_output=True, check=False)
    return out


def build_thea_runtime_dylib(
    clang: str, llvm_runtime_objs: list[Path], *, force: bool = False
) -> Path:
    """Build shared macOS runtime dylib `build/mac/libthea_runtime_mac.dylib` for direct-a64."""
    MAC_BUILD.mkdir(parents=True, exist_ok=True)
    out = MAC_BUILD / "libthea_runtime_mac.dylib"
    need = force or not out.is_file()
    if not need:
        out_mtime = out.stat().st_mtime
        if any(o.stat().st_mtime > out_mtime for o in llvm_runtime_objs):
            need = True
    if need:
        cmd = [
            clang,
            "-dynamiclib",
            *[str(o) for o in llvm_runtime_objs],
            "-Wl,-install_name,@rpath/libthea_runtime_mac.dylib",
            *MAC_LIBS,
            "-o",
            str(out),
        ]
        run_step(cmd, label=f"link {out.relative_to(ROOT)} (shared runtime for direct-a64)")
        if shutil.which("codesign"):
            subprocess.run(["codesign", "--force", "--sign", "-", str(out)], capture_output=True, check=False)
    return out


def build_thea_direct_a64(
    clang: str, llvm_runtime_objs: list[Path], *, force: bool = False
) -> Path | None:
    """Build zero-LLVM ARM64 direct IR compiler & JIT `build/mac/thea-direct-a64` + runtime dylib."""
    src_dir = ROOT / "tools" / "direct_ir_a64" / "src"
    if not src_dir.is_dir():
        return None
    build_thea_runtime_dylib(clang, llvm_runtime_objs, force=force)
    c_sources = sorted(src_dir.glob("*.c"))
    h_sources = sorted(src_dir.glob("*.h"))
    if not c_sources:
        return None
    out = MAC_BUILD / "thea-direct-a64"
    need = force or not out.is_file()
    if not need:
        out_mtime = out.stat().st_mtime
        if any(p.stat().st_mtime > out_mtime for p in (*c_sources, *h_sources)):
            need = True
    if need:
        rel_sources = [str(p.relative_to(ROOT)) for p in c_sources]
        cmd = [
            clang,
            "-std=c23",
            "-mcpu=native",
            "-O3",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-Wshadow",
            "-ffile-compilation-dir=.",
            *rel_sources,
            *MAC_STACK_FLAGS,
            "-o",
            str(out),
        ]
        run_step(cmd, cwd=ROOT, label=f"compile {out.relative_to(ROOT)} (zero-LLVM direct ARM64 JIT/AOT)")
    return out


def build_thea_fast_m6(clang: str, llvm_runtime_objs: list[Path], *, force: bool = False) -> Path | None:
    """Build native in-process OrcV2 LLJIT fast-run binary `build/mac/thea-fast-m6`."""
    prefix = find_llvm_prefix(clang)
    if prefix is None:
        return None
    build_lean_llvm_m6_dylib(clang, prefix, force=force)
    src = ROOT / "tools" / "thea_fast_m6.c"
    out = MAC_BUILD / "thea-fast-m6"
    need = force or not out.is_file()
    if not need:
        out_mtime = out.stat().st_mtime
        if src.stat().st_mtime > out_mtime or any(o.stat().st_mtime > out_mtime for o in llvm_runtime_objs):
            need = True
    if need:
        inc_dir = prefix / "include"
        dylib_path = prefix / "lib" / "libLLVM.dylib"
        cmd = [
            clang,
            "-std=c11",
            "-O3",
            "-mcpu=native",
            "-Wall",
            "-Wextra",
            "-Werror",
            f"-I{inc_dir}",
            f'-DTHEA_LLVM_DYLIB_PATH="{dylib_path}"',
            str(src),
            *[str(o) for o in llvm_runtime_objs],
            "-Wl,-export_dynamic",
            *MAC_STACK_FLAGS,
            *MAC_LIBS,
            "-o",
            str(out),
        ]
        run_step(cmd, label=f"link {out.relative_to(ROOT)} (OrcV2 LLJIT fast path)")
    return out


def build_thea_tooling(
    clang: str | None = None,
    llvm_runtime_objs: list[Path] | None = None,
    *,
    compiler: Path | None = None,
    force: bool = False,
    quiet: bool = False,
) -> Path | None:
    """Build native self-hosted developer tooling & LSP binary `build/mac/thea-tooling`."""
    src = ROOT / "tools" / "tooling.th"
    comp = compiler or (MAC_BUILD / "thea-compiler")
    out = MAC_BUILD / "thea-tooling"
    if not src.is_file():
        return out if (out.is_file() and not force) else None
    if not comp.is_file():
        return None
    cc = clang or find_clang()
    rt_objs = (
        llvm_runtime_objs
        if llvm_runtime_objs is not None
        else build_llvm_runtime_objects(cc, force=force, cpu="native", quiet=quiet)
    )
    MAC_BUILD.mkdir(parents=True, exist_ok=True)
    OBJ_DIR.mkdir(parents=True, exist_ok=True)
    out = MAC_BUILD / "thea-tooling"
    ll_path = OBJ_DIR / "thea-tooling.ll"
    deps = [src, comp, *rt_objs]
    need = force or not out.is_file() or any(d.stat().st_mtime > out.stat().st_mtime for d in deps if d.is_file())
    if need:
        run_step(
            [str(comp), "llvm", str(src), str(ll_path), str(ROOT / "library"), HOST_TRIPLE, "speed"],
            label="" if quiet else f"emit {ll_path.relative_to(ROOT)} (native LSP & tooling)",
        )
        compile_llvm_executable(
            cc,
            ll_path,
            out,
            rt_objs,
            opt="-O2",
            target_triple=HOST_TRIPLE,
            cpu="native",
            lto=False,
            extra_linker_flags=["-Wl,-dead_strip"],
            label="" if quiet else f"link {out.relative_to(ROOT)} (-O2 -mcpu=native -dead_strip)",
            quiet=quiet,
        )
    return out


def build_thea_cli(
    clang: str | None = None,
    llvm_runtime_objs: list[Path] | None = None,
    *,
    compiler: Path | None = None,
    force: bool = False,
    quiet: bool = False,
) -> Path | None:
    """Build native pure-Thea CLI binary `build/mac/thea`."""
    cli_dir = ROOT / "tools" / "cli"
    src = cli_dir / "main.th"
    comp = compiler or (MAC_BUILD / "thea-compiler")
    out = MAC_BUILD / "thea"
    if not src.is_file():
        return out if (out.is_file() and not force) else None
    if not comp.is_file():
        return None
    cc = clang or find_clang()
    rt_objs = (
        llvm_runtime_objs
        if llvm_runtime_objs is not None
        else build_llvm_runtime_objects(cc, force=force, cpu="native", quiet=quiet)
    )
    MAC_BUILD.mkdir(parents=True, exist_ok=True)
    OBJ_DIR.mkdir(parents=True, exist_ok=True)
    ll_path = OBJ_DIR / "thea-cli.ll"
    cli_sources = sorted(p for p in cli_dir.glob("*.th") if p != src)
    deps = [*cli_sources, comp, *rt_objs]
    key = _content_hash_key(cc, ["thea-cli", HOST_TRIPLE, "-O2", "native"], src, deps)
    if force or not _is_cache_valid(out, key):
        run_step(
            [str(comp), "llvm", str(src), str(ll_path), str(ROOT / "library"), HOST_TRIPLE, "speed"],
            label="" if quiet else f"emit {ll_path.relative_to(ROOT)} (pure-Thea native CLI)",
        )
        compile_llvm_executable(
            cc,
            ll_path,
            out,
            rt_objs,
            opt="-O2",
            target_triple=HOST_TRIPLE,
            cpu="native",
            lto=False,
            extra_linker_flags=["-Wl,-dead_strip"],
            label="" if quiet else f"link {out.relative_to(ROOT)} (-O2 -mcpu=native -dead_strip)",
            quiet=quiet,
        )
        _write_cache_stamp(out, key)
    return out


def bootstrap_and_self_host(*, force_runtime: bool = False, lto: bool = True) -> int:
    total_t0 = time.perf_counter()
    clang = find_clang()
    MAC_BUILD.mkdir(parents=True, exist_ok=True)
    host_triple = HOST_TRIPLE

    cc_ver = subprocess.check_output([clang, "--version"], text=True).splitlines()[0]
    print(f"Thea macOS ARM64 Unified LLVM Bootstrapper ({host_triple})", flush=True)
    print(f"  Compiler: {clang} [{cc_ver}]", flush=True)
    print(f"  CPU mode: -mcpu=native | Stage 2 ThinLTO: {'ON' if lto else 'OFF'}", flush=True)

    print("Phase 1: Compiling macOS ARM64 LLVM runtime (.o + ThinLTO .bc), GPU bridges & FFI shims...", flush=True)
    t_rt0 = time.perf_counter()
    llvm_runtime_objs = build_llvm_runtime_objects(clang, force=force_runtime, cpu="native")
    build_metal_runtime_object(clang, force=force_runtime, cpu="native")
    build_cuda_bridge_object(clang, force=force_runtime, cpu="native")
    t_rt = time.perf_counter() - t_rt0

    stage1_ll = MAC_BUILD / "stage1.ll"
    stage1_exe = MAC_BUILD / "thea-compiler-stage1"
    stage2_ll = MAC_BUILD / "stage2.ll"
    stage2_exe = MAC_BUILD / "thea-compiler-stage2"
    stage3_ll = MAC_BUILD / "stage3.ll"
    final_exe = MAC_BUILD / "thea-compiler"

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
        opt="-O2",
        target_triple=host_triple,
        cpu="native",
        lto=False,
        label=f"link {stage1_exe.relative_to(ROOT)} (-O2 -mcpu=native)",
    )

    lto_tag = "+ThinLTO" if lto else ""
    print(f"Phase 3: Stage 2 LLVM self-host compile (stage1 -> stage2.ll -> stage2 -O3{lto_tag})...", flush=True)
    t_s2_emit = run_step(
        [str(stage1_exe), "llvm", "src/compiler/main.th", str(stage2_ll), "library", host_triple, "speed"],
        label=f"emit {stage2_ll.relative_to(ROOT)}",
    )
    t_s2_cc = compile_llvm_executable(
        clang,
        stage2_ll,
        stage2_exe,
        llvm_runtime_objs,
        opt="-O3",
        target_triple=host_triple,
        cpu="native",
        lto=lto,
        label=f"link {stage2_exe.relative_to(ROOT)} (-O3 -mcpu=native{(' -flto=thin' if lto else '')})",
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

    shutil.copy2(stage2_exe, final_exe)
    exe_size = final_exe.stat().st_size
    direct_a64_bin = build_thea_direct_a64(clang, llvm_runtime_objs, force=force_runtime)
    fast_bin = build_thea_fast_m6(clang, llvm_runtime_objs, force=force_runtime)
    tooling_bin = build_thea_tooling(clang, llvm_runtime_objs, compiler=final_exe, force=force_runtime)
    cli_bin = build_thea_cli(clang, llvm_runtime_objs, compiler=final_exe, force=force_runtime)
    total_dt = time.perf_counter() - total_t0

    print("\n=== Thea macOS ARM64 Unified LLVM Bootstrap & Self-Host Summary ===", flush=True)
    print(f"  Target triple:     {host_triple}", flush=True)
    print(f"  Runtime/FFI objs:  {t_rt:.2f}s", flush=True)
    print(f"  Stage 1 emit/link: {t_s1_emit:.2f}s / {t_s1_cc:.2f}s ({len(b1):,} bytes, sha256={h1[:16]}...)", flush=True)
    print(f"  Stage 2 emit/link: {t_s2_emit:.2f}s / {t_s2_cc:.2f}s ({len(b2):,} bytes, sha256={h2})", flush=True)
    print(f"  Stage 3 emit:      {t_s3_emit:.2f}s ({len(b3):,} bytes, sha256={h3})", flush=True)
    print(f"  stage1 == stage2:  PASS (exact match)", flush=True)
    print(f"  stage2 == stage3:  PASS (exact byte-for-byte LLVM IR fixed point, {len(b2):,} bytes)", flush=True)
    print(f"  Final compiler:    {final_exe} ({exe_size:,} bytes, native LLVM -O3 -mcpu=native{(' + ThinLTO' if lto else '')})", flush=True)
    if direct_a64_bin is not None:
        rt_dylib = MAC_BUILD / "libthea_runtime_mac.dylib"
        rt_note = f", runtime {rt_dylib.stat().st_size:,} bytes" if rt_dylib.is_file() else ""
        print(f"  Direct ARM64 JIT:  {direct_a64_bin} ({direct_a64_bin.stat().st_size:,} bytes, zero-LLVM direct-a64{rt_note})", flush=True)
    if fast_bin is not None:
        print(f"  Fast-run LLJIT:    {fast_bin} ({fast_bin.stat().st_size:,} bytes, in-process LLVM OrcLLJIT)", flush=True)
    if tooling_bin is not None:
        print(f"  Tooling / LSP CLI: {tooling_bin} ({tooling_bin.stat().st_size:,} bytes, native fmt/lint/doc/repl/lsp/doctor)", flush=True)
    if cli_bin is not None:
        print(f"  Native Thea CLI:   {cli_bin} ({cli_bin.stat().st_size:,} bytes, pure-Thea native CLI binary)", flush=True)
    print(f"  Total elapsed:     {total_dt:.2f}s", flush=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Build and self-host Thea on macOS (arm64).")
    parser.add_argument("--self-host", action="store_true", help="Run 3-stage self-host build and verification (default).")
    parser.add_argument("--force-runtime", action="store_true", help="Recompile runtime and FFI objects.")
    parser.add_argument("--no-lto", action="store_true", help="Disable ThinLTO on Stage 2.")
    args = parser.parse_args()
    try:
        return bootstrap_and_self_host(force_runtime=args.force_runtime, lto=not args.no_lto)
    except Exception as exc:
        print(f"thea-build-macos: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
