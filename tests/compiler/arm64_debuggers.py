#!/usr/bin/env python3
"""Verification Suite for Linux ARM64 (`aarch64-unknown-linux-gnu`) & LLDB/GDB Pretty-Printers.

Verifies:
  1. First-class Linux ARM64 (`aarch64-unknown-linux-gnu`) toolchain & CI:
     - `thea-compiler llvm ... aarch64-unknown-linux-gnu none lines` emits exact ARM64 data layout,
       target triple, and DWARF v5 metadata.
     - LLVM 23 `clang --target=aarch64-unknown-linux-gnu -c -O2` compiles BOTH emitted Thea LLVM IR
       and `thea_llvm_runtime.c` cleanly into valid ELF64 AArch64 (`EM_AARCH64`) objects verified
       with `llvm-readobj` / `readelf`.
     - Unit verification of `tools/build_linux.py` and pure-Thea `tools/cli/main.th` IR for both
       `x86_64` and `aarch64` (dynamic triple detection, `-mcpu=native` / `-march=armv8-a` vs
       fail-closed AVX2/FMA, `ldconfig -p` `AArch64` vs `x86-64` filtering).
     - Structural + YAML validation of `.github/workflows/linux.yml` verifying the `linux-x86_64`
       and `linux-arm64` (`ubuntu-24.04-arm`) matrix and pinned LLVM 23.1.8 SHA-256 digests.
  2. Live `lldb` batch session loading `tools/debug/thea_lldb.py`:
     - Against a real `--debug`-compiled Thea binary: asserts exact `thea-inspect` output for flat
       string, concatenated string with control chars, zero-copy slice string, lazy `+` rope
       `List[Int]`, and packed `Array[Float]` (plus unboxed `Point` registers).
     - Against a DWARF-typed binary: asserts automatic `frame variable` summaries & synthetic
       children (capped at 64) for `TheaLlvmString`, lazy-rope `TheaLlvmStr` + cycle guard,
       flat/rope/DAG/oversized `TheaLlvmList`, typed `TheaLlvmArray` (`F64`, `F32`, `I32`, `U32`,
       `U8`, `I64`, `Bool`), and `TheaLlvmObj`.
  3. Comprehensive verification of `tools/debug/thea_gdb.py` with a realistic mocked `gdb` API
     exercising flat/sliced/rope/cyclic strings, flat/rope/DAG/64-capped lists, all packed array
     element kinds, objects, and `thea-inspect` auto-detection & flags.
"""

from __future__ import annotations

import os
import platform
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
TOOLS_DIR = ROOT / "tools"
DEBUG_DIR = TOOLS_DIR / "debug"
BIN_THEA = ROOT / "bin" / "thea"
LINUX_WORKFLOW = ROOT / ".github" / "workflows" / "linux.yml"
LLDB_SCRIPT = DEBUG_DIR / "thea_lldb.py"
GDB_SCRIPT = DEBUG_DIR / "thea_gdb.py"
DEBUG_README = DEBUG_DIR / "README.md"
RUNTIME_C = ROOT / "src" / "compiler" / "codegen" / "llvm" / "runtime" / "thea_llvm_runtime.c"

EXPECTED_X64_SHA256 = "086f7f95f2273575072ad9adaabb5336eaa81ea3a9636543c08ef956de4e3d9e"
EXPECTED_ARM64_SHA256 = "958455419baa6365f0cf410432cc909787a39a23ad36a94b1feef65fef7f5b2b"
EXPECTED_ARM64_DATALAYOUT = (
    "e-m:e-p270:32:32-p271:32:32-p272:64:64-i8:8:32-i16:16:32-i64:64-i128:128-n32:64-S128-Fn32"
)

for p in (TOOLS_DIR, DEBUG_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))


def run_cmd(
    cmd: list[str],
    *,
    cwd: Path = ROOT,
    env: dict[str, str] | None = None,
    timeout: float = 120.0,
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
        raise AssertionError(
            f"Command failed (rc={res.returncode}): {' '.join(cmd)}\n"
            f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        )
    return res


def find_thea_compiler() -> Path:
    candidates = [
        ROOT / "build" / "mac" / "thea-compiler",
        ROOT / "build" / "linux" / "thea-compiler",
    ]
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand
    raise RuntimeError(f"thea-compiler not found in {[str(c) for c in candidates]}")


def find_llvm23_clang() -> str:
    candidates = [
        Path("/opt/homebrew/opt/llvm/bin/clang"),
        Path.home() / ".local" / "llvm-23" / "bin" / "clang",
        Path("/usr/local/opt/llvm/bin/clang"),
        Path("/usr/lib/llvm-23/bin/clang"),
    ]
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    for name in ("clang-23", "clang"):
        found = shutil.which(name)
        if found:
            return found
    raise RuntimeError("LLVM clang not found")


def find_readobj() -> tuple[str, list[str], list[str]]:
    """Return `(tool, header_args, section_args)` for `llvm-readobj` or `readelf`."""
    for cand in (
        Path("/opt/homebrew/opt/llvm/bin/llvm-readobj"),
        Path.home() / ".local" / "llvm-23" / "bin" / "llvm-readobj",
        Path("/usr/local/opt/llvm/bin/llvm-readobj"),
    ):
        if cand.is_file():
            return str(cand), ["-h"], ["-S"]
    found = shutil.which("llvm-readobj")
    if found:
        return found, ["-h"], ["-S"]
    found_re = shutil.which("readelf")
    if found_re:
        return found_re, ["-h"], ["-S"]
    raise RuntimeError("Neither llvm-readobj nor readelf found")


def find_usable_lldb() -> str | None:
    candidates: list[str] = []
    if platform.system() == "Darwin":
        if Path("/usr/bin/lldb").is_file():
            candidates.append("/usr/bin/lldb")
    else:
        llvm_lldb = Path.home() / ".local" / "llvm-23" / "bin" / "lldb"
        if llvm_lldb.is_file():
            candidates.append(str(llvm_lldb))
    found = shutil.which("lldb")
    if found and found not in candidates:
        candidates.append(found)
    for cand in candidates:
        try:
            r = subprocess.run(
                [cand, "-b", "-o", "script print('THEA_LLDB_PY_OK')"],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if r.returncode == 0 and "THEA_LLDB_PY_OK" in r.stdout:
                return cand
        except (OSError, subprocess.SubprocessError):
            continue
    return None


# ============================================================================
# Suite 1: Linux ARM64 IR/ELF64 Emission, Driver Unit Tests, & CI YAML Check
# ============================================================================


def suite1_arm64_toolchain_and_ci(work: Path) -> None:
    print("[Suite 1] Linux ARM64 IR + ELF64 EM_AARCH64 + driver unit tests + CI YAML...", flush=True)

    # 1a. Syntax checks across all owned scripts
    run_cmd(["sh", "-n", str(BIN_THEA)])
    run_cmd(
        [
            sys.executable,
            "-m",
            "py_compile",
            str(TOOLS_DIR / "build_linux.py"),
            str(LLDB_SCRIPT),
            str(GDB_SCRIPT),
            str(ROOT / "tests" / "cli" / "launcher.py"),
            str(Path(__file__).resolve()),
        ]
    )
    assert DEBUG_README.is_file() and len(DEBUG_README.read_text(encoding="utf-8").splitlines()) <= 40

    # 1b. Emit aarch64-unknown-linux-gnu LLVM IR with DWARF v5 + compile to ELF64 EM_AARCH64
    compiler = find_thea_compiler()
    clang = find_llvm23_clang()
    readobj, hdr_args, sec_args = find_readobj()

    src = work / "arm64_probe.th"
    src.write_text(
        """class Point
  x: Int
  y: Int

sum_pair(p: Point, nums: List[Int], vals: Array[Float]) -> Float
  Float(p.x + p.y + len(nums)) + vals[0]

a = "hello"
b = " arm64\\n"
c = a + b
l = [10, 20] + [30, 40]
arr = array_filled(4, 2.5)
print(c)
print(sum_pair(Point(7, 9), l, arr))
""",
        encoding="utf-8",
    )

    ll_arm = work / "arm64_probe.ll"
    run_cmd(
        [
            str(compiler),
            "llvm",
            str(src),
            str(ll_arm),
            str(ROOT / "library"),
            "aarch64-unknown-linux-gnu",
            "none",
            "lines",
        ]
    )
    ir_text = ll_arm.read_text(encoding="utf-8")
    assert 'target triple = "aarch64-unknown-linux-gnu"' in ir_text, "missing aarch64 target triple"
    assert f'target datalayout = "{EXPECTED_ARM64_DATALAYOUT}"' in ir_text, "unexpected ARM64 datalayout"
    assert '!{i32 7, !"Dwarf Version", i32 5}' in ir_text, "missing DWARF v5 metadata"
    assert "!DICompileUnit(" in ir_text and "!DISubprogram(" in ir_text and "!DILocation(" in ir_text

    obj_arm = work / "arm64_probe.o"
    run_cmd(
        [
            clang,
            "--target=aarch64-unknown-linux-gnu",
            "-c",
            "-O2",
            "-Wno-override-module",
            str(ll_arm),
            "-o",
            str(obj_arm),
        ]
    )
    hdr_out = run_cmd([readobj, *hdr_args, str(obj_arm)]).stdout
    assert "EM_AARCH64" in hdr_out or "AArch64" in hdr_out, hdr_out
    assert "elf64-littleaarch64" in hdr_out or "ELF64" in hdr_out, hdr_out
    sec_out = run_cmd([readobj, *sec_args, str(obj_arm)]).stdout
    assert ".debug_info" in sec_out and ".debug_line" in sec_out, sec_out

    # Also verify runtime C codegen to ELF64 EM_AARCH64 object (directly on Linux ARM64 or
    # when arm64 cross headers exist; via AArch64 NEON bitcode on macOS ARM64; native check
    # on Linux x86-64 without arm64 cross headers).
    rt_obj = work / "thea_llvm_runtime_arm64.o"
    arm64_cross_inc = Path("/usr/aarch64-linux-gnu/include")
    host_is_arm64 = platform.machine().lower() in ("aarch64", "arm64")
    if platform.system() == "Linux" and (host_is_arm64 or arm64_cross_inc.is_dir()):
        rt_cmd = [
            clang,
            "--target=aarch64-unknown-linux-gnu",
            *(["-isystem", str(arm64_cross_inc)] if not host_is_arm64 else []),
            "-std=c11",
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            f"-I{ROOT / 'src' / 'bridge' / 'ffi'}",
            "-c",
            str(RUNTIME_C),
            "-o",
            str(rt_obj),
        ]
        run_cmd(rt_cmd)
        rt_hdr = run_cmd([readobj, *hdr_args, str(rt_obj)]).stdout
        assert "EM_AARCH64" in rt_hdr or "AArch64" in rt_hdr, rt_hdr
        assert "elf64-littleaarch64" in rt_hdr or "ELF64" in rt_hdr, rt_hdr
    elif host_is_arm64:
        rt_bc = work / "thea_llvm_runtime.bc"
        run_cmd(
            [
                clang,
                "-std=c11",
                "-O2",
                "-Wall",
                "-Wextra",
                "-Werror",
                f"-I{ROOT / 'src' / 'bridge' / 'ffi'}",
                "-emit-llvm",
                "-c",
                str(RUNTIME_C),
                "-o",
                str(rt_bc),
            ]
        )
        run_cmd(
            [
                clang,
                "--target=aarch64-unknown-linux-gnu",
                "-c",
                "-O2",
                "-Wno-override-module",
                str(rt_bc),
                "-o",
                str(rt_obj),
            ]
        )
        rt_hdr = run_cmd([readobj, *hdr_args, str(rt_obj)]).stdout
        assert "EM_AARCH64" in rt_hdr or "AArch64" in rt_hdr, rt_hdr
        assert "elf64-littleaarch64" in rt_hdr or "ELF64" in rt_hdr, rt_hdr
    else:
        rt_native = work / "thea_llvm_runtime_native.o"
        run_cmd(
            [
                clang,
                "-std=c11",
                "-O2",
                "-Wall",
                "-Wextra",
                "-Werror",
                f"-I{ROOT / 'src' / 'bridge' / 'ffi'}",
                "-c",
                str(RUNTIME_C),
                "-o",
                str(rt_native),
            ]
        )
        assert rt_native.is_file() and rt_native.stat().st_size > 0

    # 1c. Unit tests for tools/build_linux.py & pure-Thea CLI IR on both x86_64 and aarch64
    import build_linux as bl

    assert bl.detect_host_triple("x86_64") == "x86_64-unknown-linux-gnu"
    assert bl.detect_host_triple("AMD64") == "x86_64-unknown-linux-gnu"
    assert bl.detect_host_triple("aarch64") == "aarch64-unknown-linux-gnu"
    assert bl.detect_host_triple("arm64") == "aarch64-unknown-linux-gnu"
    assert bl.is_aarch64_triple("aarch64-unknown-linux-gnu") is True
    assert bl.is_aarch64_triple("x86_64-unknown-linux-gnu") is False

    clean_env = {k: v for k, v in os.environ.items() if k != "THEA_LINUX_CPU"}
    with mock.patch.dict(os.environ, clean_env, clear=True):
        # Native Linux aarch64 -> -mcpu=native; generic/portable -> -march=armv8-a; explicit -> -mcpu=...
        with (
            mock.patch.object(platform, "system", return_value="Linux"),
            mock.patch.object(platform, "machine", return_value="aarch64"),
        ):
            assert bl.llvm_target_simd_flags("aarch64-unknown-linux-gnu") == ["-mcpu=native"]
            assert bl.llvm_target_simd_flags("aarch64-unknown-linux-gnu", cpu="generic") == ["-march=armv8-a"]
            assert bl.llvm_target_simd_flags("aarch64-unknown-linux-gnu", cpu="portable") == ["-march=armv8-a"]
            assert bl.llvm_target_simd_flags("aarch64-unknown-linux-gnu", cpu="armv8-a") == ["-march=armv8-a"]
            assert bl.llvm_target_simd_flags("aarch64-unknown-linux-gnu", cpu="armv8.2-a") == ["-march=armv8.2-a"]
            assert bl.llvm_target_simd_flags("aarch64-unknown-linux-gnu", cpu="neoverse-n1") == ["-mcpu=neoverse-n1"]
            assert bl.llvm_target_simd_flags("x86_64-unknown-linux-gnu") == []

        # Native Linux x86_64 -> fail-closed AVX2/FMA detection + cross aarch64 -> -march=armv8-a
        with (
            mock.patch.object(platform, "system", return_value="Linux"),
            mock.patch.object(platform, "machine", return_value="x86_64"),
        ):
            assert bl.llvm_target_simd_flags("aarch64-unknown-linux-gnu") == ["-march=armv8-a"]
            assert bl.llvm_target_simd_flags("x86_64-unknown-linux-gnu", cpu="portable") == ["-march=x86-64"]
            assert bl.llvm_target_simd_flags("x86_64-unknown-linux-gnu", cpu="generic") == ["-march=x86-64"]

            with mock.patch.object(bl, "_host_cpu_flags", return_value=frozenset({"sse4_2", "avx2"})):
                assert bl.llvm_target_simd_flags("x86_64-unknown-linux-gnu") == ["-mavx2"]
                assert bl.llvm_target_simd_flags("x86_64-unknown-linux-gnu", fma=True) == ["-mavx2"]
            with mock.patch.object(bl, "_host_cpu_flags", return_value=frozenset({"avx2", "fma"})):
                assert bl.llvm_target_simd_flags("x86_64-unknown-linux-gnu", fma=True) == ["-mavx2", "-mfma"]
            with mock.patch.object(bl, "_host_cpu_flags", return_value=frozenset({"sse2"})):
                assert bl.llvm_target_simd_flags("x86_64-unknown-linux-gnu", fma=True) == []

    # ldconfig -p architecture filtering (`AArch64` vs `x86-64`)
    fake_x64_so = work / "x64_libsqlite3.so.0"
    fake_arm_so = work / "arm64_libsqlite3.so.0"
    fake_x64_so.write_bytes(b"")
    fake_arm_so.write_bytes(b"")
    fake_ldconfig_out = (
        f"2 libs found in cache `/etc/ld.so.cache'\n"
        f"\tlibsqlite3.so.0 (libc6,x86-64) => {fake_x64_so}\n"
        f"\tlibsqlite3.so.0 (libc6,AArch64) => {fake_arm_so}\n"
    )
    with (
        mock.patch.object(bl, "_find_ldconfig", return_value="/sbin/ldconfig"),
        mock.patch.object(subprocess, "check_output", return_value=fake_ldconfig_out),
    ):
        assert bl._find_shared_lib_fallback(("libsqlite3.so.0",), target_triple="aarch64-unknown-linux-gnu") == str(
            fake_arm_so
        )
        assert bl._find_shared_lib_fallback(("libsqlite3.so.0",), target_triple="x86_64-unknown-linux-gnu") == str(
            fake_x64_so
        )
    # Also handle lowercase `aarch64` tags from alternative glibc/distro ldconfig builds.
    fake_ldconfig_lower = f"\tlibsqlite3.so.0 (libc6,aarch64) => {fake_arm_so}\n"
    with (
        mock.patch.object(bl, "_find_ldconfig", return_value="/sbin/ldconfig"),
        mock.patch.object(subprocess, "check_output", return_value=fake_ldconfig_lower),
    ):
        assert bl._find_shared_lib_fallback(("libsqlite3.so.0",), target_triple="aarch64-unknown-linux-gnu") == str(
            fake_arm_so
        )

    # Verify `_resolve_runtime_inputs` never duplicates thea_llvm_runtime across all (debug, lto) combos.
    fake_objs = [
        work / "thea_llvm_runtime.o",
        work / "sys.o",
        work / "arena.o",
    ]
    fake_bc = work / "thea_llvm_runtime.bc"
    fake_dbg = work / "thea_llvm_runtime_dbg.o"
    with (
        mock.patch.object(bl, "build_llvm_runtime_bitcode", return_value=fake_bc),
        mock.patch.object(bl, "build_llvm_runtime_debug_object", return_value=fake_dbg),
    ):
        for debug_flag, lto_flag, expected_rt in (
            (False, False, str(work / "thea_llvm_runtime.o")),
            (True, False, str(fake_dbg)),
            (False, True, str(fake_bc)),
            (True, True, str(fake_bc)),
        ):
            resolved = bl._resolve_runtime_inputs("clang", fake_objs, lto=lto_flag, debug=debug_flag, quiet=True)
            rt_matches = [p for p in resolved if "thea_llvm_runtime" in Path(p).stem]
            assert rt_matches == [expected_rt], (debug_flag, lto_flag, resolved)
        # Even if caller passes thea_llvm_runtime_dbg.o with lto=True, no duplicate runtime is linked.
        resolved_dbg_lto = bl._resolve_runtime_inputs(
            "clang", [fake_dbg, work / "sys.o"], lto=True, debug=True, quiet=True
        )
        assert [p for p in resolved_dbg_lto if "thea_llvm_runtime" in Path(p).stem] == [str(fake_bc)]

    # Pure-Thea native CLI (`tools/cli/main.th`) cross-target IR verification for BOTH Linux arches
    cli_main = TOOLS_DIR / "cli" / "main.th"
    for expected_triple in ("aarch64-unknown-linux-gnu", "x86_64-unknown-linux-gnu"):
        cli_ll = work / f"cli_{expected_triple}.ll"
        run_cmd(
            [
                str(compiler),
                "llvm",
                str(cli_main),
                str(cli_ll),
                str(ROOT / "library"),
                expected_triple,
                "speed",
            ]
        )
        cli_ir = cli_ll.read_text(encoding="utf-8")
        assert f'target triple = "{expected_triple}"' in cli_ir, expected_triple

    # 1d. Validate .github/workflows/linux.yml matrix & pinned SHA-256 digests
    wf_text = LINUX_WORKFLOW.read_text(encoding="utf-8")
    for required in ("tests/cli/launcher.py", "tests/runtime/linux_x64.py",
                     "tests/compiler/arm64_debuggers.py", 'xml_pkg="libxml2"',
                     "apt-cache show libxml2-16", 'xml_pkg="libxml2-16"', '"${xml_pkg}"'):
        assert required in wf_text, f"linux.yml missing {required}"
    try:
        import yaml  # type: ignore

        wf = yaml.safe_load(wf_text)
        includes = wf["jobs"]["build-and-verify"]["strategy"]["matrix"]["include"]
        by_name = {entry["job_name"]: entry for entry in includes}
        assert set(by_name.keys()) == {"linux-x86_64", "linux-arm64"}, by_name.keys()
        assert by_name["linux-x86_64"]["runs_on"] == "ubuntu-latest"
        assert by_name["linux-x86_64"]["llvm_asset"] == "LLVM-23.1.8-Linux-X64.tar.xz"
        assert by_name["linux-x86_64"]["llvm_sha256"] == EXPECTED_X64_SHA256
        assert by_name["linux-arm64"]["runs_on"] == "ubuntu-24.04-arm"
        assert by_name["linux-arm64"]["llvm_asset"] == "LLVM-23.1.8-Linux-ARM64.tar.xz"
        assert by_name["linux-arm64"]["llvm_sha256"] == EXPECTED_ARM64_SHA256
    except ImportError:
        assert "ubuntu-latest" in wf_text and "ubuntu-24.04-arm" in wf_text
        assert "LLVM-23.1.8-Linux-X64.tar.xz" in wf_text and EXPECTED_X64_SHA256 in wf_text
        assert "LLVM-23.1.8-Linux-ARM64.tar.xz" in wf_text and EXPECTED_ARM64_SHA256 in wf_text
        assert "linux-x86_64" in wf_text and "linux-arm64" in wf_text

    print(
        "  [PASS] Suite 1: aarch64-unknown-linux-gnu IR + DWARF v5 + ELF64 EM_AARCH64 objects + driver unit tests + CI YAML",
        flush=True,
    )


# ============================================================================
# Suite 2: Live `lldb` Verification (`tools/debug/thea_lldb.py`)
# ============================================================================


def suite2_live_lldb(work: Path) -> None:
    lldb_bin = find_usable_lldb()
    if lldb_bin is None:
        if platform.system() == "Darwin":
            raise AssertionError("lldb is required on macOS for live debugger verification")
        print("  [SKIP] Suite 2: lldb not runnable on this Linux host", flush=True)
        return

    print(f"[Suite 2] Live LLDB ({lldb_bin}) pretty-printer & `thea-inspect` verification...", flush=True)
    clang = find_llvm23_clang()
    is_arm64 = platform.machine().lower() in ("aarch64", "arm64")

    # 2a. Real `--debug`-compiled Thea binary inspected live via `thea-inspect`
    thea_src = work / "live_dbg.th"
    thea_src.write_text(
        """class Point
  x: Int
  y: Int

inspect_me(s_flat: String, s_cat: String, s_slice: String, nums: List[Int], arr: Array[Float], pt: Point) -> Int
  print(s_flat)
  print(s_cat)
  print(s_slice)
  print(len(nums))
  print(arr[0])
  print(pt.x + pt.y)
  pt.x + pt.y

a = "hello"
b = " world\\n"
c = a + b
sl = "prefix_slice"[7:]
l1 = [10, 20]
l2 = [30, 40]
l3 = l1 + l2
arr = array_filled(4, 0.0)
array_write(arr, 0, 1.5)
array_write(arr, 1, 2.5)
array_write(arr, 2, 3.5)
array_write(arr, 3, 4.5)
p = Point(7, 9)
print(inspect_me(a, c, sl, l3, arr, p))
""",
        encoding="utf-8",
    )
    thea_exe = work / "live_dbg_bin"
    run_cmd([str(BIN_THEA), "build", str(thea_src), "-o", str(thea_exe), "--debug"])
    r_run = run_cmd([str(thea_exe)])
    assert r_run.stdout == "hello\nhello world\n\nslice\n4\n1.5\n16\n16\n", repr(r_run.stdout)

    regs = ("$x0", "$x1", "$x2", "$x3", "$x4") if is_arm64 else ("$rdi", "$rsi", "$rdx", "$rcx", "$r8")
    lldb_res = run_cmd(
        [
            lldb_bin,
            "-b",
            str(thea_exe),
            "-o",
            f"command script import {LLDB_SCRIPT}",
            "-o",
            "breakpoint set -n thea_fn_inspect__me --skip-prologue false",
            "-o",
            "run",
            "-o",
            f"thea-inspect {regs[0]}",
            "-o",
            f"thea-inspect {regs[1]}",
            "-o",
            f"thea-inspect {regs[2]}",
            "-o",
            f"thea-inspect {regs[3]}",
            "-o",
            f"thea-inspect {regs[4]}",
            "-o",
            "c",
        ],
        timeout=30.0,
    )
    out_thea = lldb_res.stdout
    assert 'TheaLlvmString(len=5) "hello"' in out_thea, out_thea
    assert r'TheaLlvmString(len=12) "hello world\n"' in out_thea, out_thea
    assert 'TheaLlvmString(len=5) "slice"' in out_thea, out_thea
    assert "TheaLlvmList(len=4, rope) [10, 20, 30, 40]" in out_thea, out_thea
    assert "TheaLlvmArray[F64](len=4) [1.5, 2.5, 3.5, 4.5]" in out_thea, out_thea

    # 2b. Live DWARF-typed binary verifying automatic summaries, synthetic children (<=64 cap),
    #     rope strings, cyclic-rope protection, shared DAG ropes, typed arrays, and objects.
    c_src = work / "lldb_typed_suite.c"
    c_src.write_text(
        r"""#include <stdint.h>
#include <stdio.h>

typedef struct TheaLlvmString {
  int64_t length;
  char *data;
} TheaLlvmString;

typedef struct TheaLlvmStr {
  int64_t length;
  char *data;
  struct TheaLlvmStr *left;
  struct TheaLlvmStr *right;
} TheaLlvmStr;

typedef struct TheaLlvmList {
  int64_t length;
  uint64_t *items;
  struct TheaLlvmList *left;
  struct TheaLlvmList *right;
} TheaLlvmList;

typedef struct TheaLlvmArray {
  int64_t length;
  void *data;
  int32_t elem_kind;
  int32_t elem_size;
} TheaLlvmArray;

typedef struct TheaLlvmObj {
  int64_t tag;
  int64_t field_count;
  uint64_t fields[2];
} TheaLlvmObj;

typedef struct TheaLlvmOptional {
  int64_t tag;
  uint64_t payload;
} TheaLlvmOptional;

typedef struct TheaLlvmResult {
  int64_t tag;
  uint64_t slot1;
  uint64_t slot2;
} TheaLlvmResult;

__attribute__((noinline))
void stop_here(
    TheaLlvmString *s_flat,
    TheaLlvmStr *s_rope,
    TheaLlvmStr *s_cyclic,
    TheaLlvmList *l_flat,
    TheaLlvmList *l_rope,
    TheaLlvmList *l_dag,
    TheaLlvmList *l_big,
    TheaLlvmArray *a_f64,
    TheaLlvmArray *a_f32,
    TheaLlvmArray *a_i32,
    TheaLlvmArray *a_u32,
    TheaLlvmArray *a_u8,
    TheaLlvmArray *a_bool,
    TheaLlvmArray *a_bad_sz,
    TheaLlvmObj *obj,
    TheaLlvmOptional *opt_some,
    TheaLlvmOptional *opt_none,
    TheaLlvmResult *res_ok,
    TheaLlvmResult *res_err,
    TheaLlvmString *di) {
  (void)s_flat; (void)s_rope; (void)s_cyclic; (void)l_flat; (void)l_rope;
  (void)l_dag; (void)l_big; (void)a_f64; (void)a_f32; (void)a_i32;
  (void)a_u32; (void)a_u8; (void)a_bool; (void)a_bad_sz; (void)obj;
  (void)opt_some; (void)opt_none; (void)res_ok; (void)res_err; (void)di;
  puts("typed_done");
}

int main(void) {
  char flat_buf[] = "hello\n\0tab\t";
  TheaLlvmString s_flat = { 11, flat_buf };

  char r1_buf[] = "lazy ";
  char r2_buf[] = "rope\n";
  TheaLlvmStr r1 = { 5, r1_buf, NULL, NULL };
  TheaLlvmStr r2 = { 5, r2_buf, NULL, NULL };
  TheaLlvmStr s_rope = { 10, NULL, &r1, &r2 };

  char empty_buf[] = "";
  TheaLlvmStr empty_s = { 0, empty_buf, NULL, NULL };
  TheaLlvmStr s_cyc = { 5, NULL, NULL, &empty_s };
  s_cyc.left = &s_cyc;

  uint64_t flat_items[] = { 100, 200, 300 };
  TheaLlvmList l_flat = { 3, flat_items, NULL, NULL };

  uint64_t p1[] = { 10, 20 };
  uint64_t p2[] = { 30, 40 };
  TheaLlvmList lp1 = { 2, p1, NULL, NULL };
  TheaLlvmList lp2 = { 2, p2, NULL, NULL };
  TheaLlvmList l_rope = { 4, NULL, &lp1, &lp2 };
  TheaLlvmList l_dag = { 4, NULL, &lp1, &lp1 };

  uint64_t big_items[80];
  for (int i = 0; i < 80; ++i) big_items[i] = (uint64_t)i;
  TheaLlvmList l_big = { 80, big_items, NULL, NULL };

  double f64_data[] = { 1.5, 2.5, 3.5, 4.5 };
  TheaLlvmArray a_f64 = { 4, f64_data, 0, 8 };

  float f32_data[] = { 0.5f, -1.25f };
  TheaLlvmArray a_f32 = { 2, f32_data, 1, 4 };

  int32_t i32_data[] = { -7, 42 };
  TheaLlvmArray a_i32 = { 2, i32_data, 7, 4 };

  uint32_t u32_data[] = { 1u, 4000000000u };
  TheaLlvmArray a_u32 = { 2, u32_data, 6, 4 };

  uint8_t u8_data[] = { 65, 66, 67 };
  TheaLlvmArray a_u8 = { 3, u8_data, 2, 1 };

  uint8_t bool_data[] = { 1, 0, 1 };
  TheaLlvmArray a_bool = { 3, bool_data, 11, 1 };

  /* Corrupted elem_size=3 for F64 (expected 8): must not raise struct.error! */
  TheaLlvmArray a_bad_sz = { 2, f64_data, 0, 3 };

  TheaLlvmObj obj = { 2, 2, { 7, 9 } };
  TheaLlvmOptional opt_some = { 0, 42 };
  TheaLlvmOptional opt_none = { 1, 0 };
  char boom_buf[] = "boom";
  TheaLlvmString s_boom = { 4, boom_buf };
  TheaLlvmResult res_ok = { 0, 7, 0 };
  TheaLlvmResult res_err = { 1, 0, (uint64_t)(uintptr_t)&s_boom };

  stop_here(&s_flat, &s_rope, &s_cyc, &l_flat, &l_rope, &l_dag, &l_big,
            &a_f64, &a_f32, &a_i32, &a_u32, &a_u8, &a_bool, &a_bad_sz, &obj,
            &opt_some, &opt_none, &res_ok, &res_err, &s_boom);
  return 0;
}
""",
        encoding="utf-8",
    )
    c_exe = work / "lldb_typed_suite"
    run_cmd([clang, "-g", "-O0", str(c_src), "-o", str(c_exe)])
    r_typed = run_cmd(
        [
            lldb_bin,
            "-b",
            str(c_exe),
            "-o",
            f"command script import {LLDB_SCRIPT}",
            "-o",
            "b stop_here",
            "-o",
            "run",
            "-o",
            "frame variable",
            "-o",
            "frame variable *l_rope",
            "-o",
            "frame variable *a_f64",
            "-o",
            "frame variable --show-all-children *l_big",
            "-o",
            "thea-inspect (uintptr_t)obj",
            "-o",
            "thea-inspect di",
            "-o",
            "thea-inspect 0",
            "-o",
            "c",
        ],
        timeout=30.0,
    )
    out_t = r_typed.stdout
    err_t = r_typed.stderr
    for expected in (
        r'"hello\n\0tab\t" (len=11)',
        r'"lazy rope\n" (len=10, rope)',
        "<cyclic TheaLlvmString rope",
        "(len=3) [100, 200, 300]",
        "(len=4, rope) [10, 20, 30, 40]",
        "(len=4, rope) [10, 20, 10, 20]",
        "Array[F64](len=4) [1.5, 2.5, 3.5, 4.5]",
        "Array[F32](len=2) [0.5, -1.25]",
        "Array[I32](len=2) [-7, 42]",
        "Array[U32](len=2) [1, 4000000000]",
        "Array[U8](len=3) [65, 66, 67]",
        "Array[Bool](len=3) [true, false, true]",
        "<invalid TheaLlvmArray[F64] elem_size=3 expected=8>",
        "TheaLlvmObj(tag=2, field_count=2) {field[0]=7, field[1]=9}",
        "Some(42)",
        "None()",
        "Ok(7)",
        'Err("boom")',
        'TheaLlvmString(len=4) "boom"',
        "NULL",
        "[0] = 10",
        "[3] = 40",
        "[0] = 1.5",
        "[3] = 4.5",
        "[63] = 63",
    ):
        assert expected in out_t, f"Missing {expected!r} in LLDB output:\n{out_t}"
    assert "[64] =" not in out_t, "List synthetic children exceeded 64-item safety cap!"
    assert "Traceback" not in out_t and "Traceback" not in err_t, (out_t, err_t)

    # Verify live LLDB `thea-inspect` error handling (clean error messages, zero Python tracebacks)
    for bad_cmd, expected_err in (
        ("thea-inspect nonexistent_symbol_xyz", "cannot evaluate"),
        ("thea-inspect --max -1 0x1000", "positive integer"),
        ("thea-inspect --bogus 0x1000", "unknown option"),
    ):
        r_err = subprocess.run(
            [
                lldb_bin,
                "-b",
                str(c_exe),
                "-o",
                f"command script import {LLDB_SCRIPT}",
                "-o",
                "b stop_here",
                "-o",
                "run",
                "-o",
                bad_cmd,
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=30.0,
        )
        combined = r_err.stdout + r_err.stderr
        assert r_err.returncode != 0, (bad_cmd, combined)
        assert expected_err in combined, (bad_cmd, expected_err, combined)
        assert "Traceback" not in combined, (bad_cmd, combined)

    print("  [PASS] Suite 2: Live LLDB verified on --debug Thea binary & DWARF-typed structs", flush=True)


# ============================================================================
# Suite 3: Mocked GDB API Unit Verification (`tools/debug/thea_gdb.py`)
# ============================================================================


class _FakeMem:
    def __init__(self, base: int = 0x100000) -> None:
        self._base = base
        self._buf = bytearray()

    def alloc(self, data: bytes, align: int = 16) -> int:
        rem = len(self._buf) % align
        if rem:
            self._buf.extend(b"\x00" * (align - rem))
        addr = self._base + len(self._buf)
        self._buf.extend(data)
        return addr

    def patch(self, addr: int, data: bytes) -> None:
        off = addr - self._base
        self._buf[off : off + len(data)] = data

    def read_memory(self, addr: int, size: int) -> bytes:
        off = addr - self._base
        if off < 0 or off + size > len(self._buf):
            raise MemoryError(f"out of bounds read at {addr:#x}+{size}")
        return bytes(self._buf[off : off + size])


class _FakeType:
    def __init__(self, name: str, code: int, target: _FakeType | None = None) -> None:
        self.name = name
        self.tag = name if target is None else None
        self.code = code
        self._target = target

    def strip_typedefs(self) -> _FakeType:
        return self

    def target(self) -> _FakeType:
        assert self._target is not None
        return self._target

    def __str__(self) -> str:
        return self.name


class _FakeValue:
    def __init__(self, raw_int: int, ty: _FakeType, *, address: int | None = None) -> None:
        self._val = raw_int
        self.type = ty
        self.address = address

    def __int__(self) -> int:
        return self._val


def suite3_gdb_pretty_printers() -> None:
    print("[Suite 3] `tools/debug/thea_gdb.py` pretty-printer & `thea-inspect` verification...", flush=True)
    import thea_gdb

    mem = _FakeMem()
    TYPE_CODE_PTR = 1
    TYPE_CODE_STRUCT = 3
    TYPE_CODE_INT = 8

    # 1. Flat string with NUL, control chars, and UTF-8
    raw_flat = "café\n\0\"\\\t".encode("utf-8")
    p_flat_bytes = mem.alloc(raw_flat + b"\x00")
    p_s_flat = mem.alloc(struct.pack("<qQ", len(raw_flat), p_flat_bytes))

    # 2. Zero-copy suffix slice string ("hello_slice"[6:] -> "slice")
    p_slice_backing = mem.alloc(b"hello_slice\x00")
    p_s_slice = mem.alloc(struct.pack("<qQ", 5, p_slice_backing + 6))

    # 3. Lazy concat rope string + cyclic rope string
    p_r1_bytes = mem.alloc(b"lazy ")
    p_r2_bytes = mem.alloc(b"rope\n")
    p_r1 = mem.alloc(struct.pack("<qQQQ", 5, p_r1_bytes, 0, 0))
    p_r2 = mem.alloc(struct.pack("<qQQQ", 5, p_r2_bytes, 0, 0))
    p_s_rope = mem.alloc(struct.pack("<qQQQ", 10, 0, p_r1, p_r2))

    p_empty_bytes = mem.alloc(b"\x00")
    p_s_empty = mem.alloc(struct.pack("<qQQQ", 0, p_empty_bytes, 0, 0))
    p_s_cyc = mem.alloc(struct.pack("<qQQQ", 5, 0, 0, p_s_empty))
    mem.patch(p_s_cyc + 16, struct.pack("<Q", p_s_cyc))

    # 4. Flat list, lazy `+` rope list, shared DAG `a + a`, cyclic list, & 100-item list
    p_lflat = mem.alloc(struct.pack("<qQQQ", 3, 0, 0, 0) + struct.pack("<3Q", 100, 200, 300))
    mem.patch(p_lflat + 8, struct.pack("<Q", p_lflat + 32))

    p_lp1 = mem.alloc(struct.pack("<qQQQ", 2, 0, 0, 0) + struct.pack("<2Q", 10, 20))
    mem.patch(p_lp1 + 8, struct.pack("<Q", p_lp1 + 32))
    p_lp2 = mem.alloc(struct.pack("<qQQQ", 2, 0, 0, 0) + struct.pack("<2Q", 30, 40))
    mem.patch(p_lp2 + 8, struct.pack("<Q", p_lp2 + 32))
    p_lrope = mem.alloc(struct.pack("<qQQQ", 4, 0, p_lp1, p_lp2))
    p_ldag = mem.alloc(struct.pack("<qQQQ", 4, 0, p_lp1, p_lp1))

    p_lcyc = mem.alloc(struct.pack("<qQQQ", 4, 0, 0, p_lp2))
    mem.patch(p_lcyc + 16, struct.pack("<Q", p_lcyc))

    p_lbig_items = mem.alloc(struct.pack("<100Q", *range(100)))
    p_lbig = mem.alloc(struct.pack("<qQQQ", 100, p_lbig_items, 0, 0))

    p_lstr_items = mem.alloc(struct.pack("<2Q", p_r1, p_r2))
    p_lstr = mem.alloc(struct.pack("<qQQQ", 2, p_lstr_items, 0, 0))

    # 5. Typed packed arrays (F64, F32, I32, U32, I64, U8, Bool, F32x4)
    p_af64_data = mem.alloc(struct.pack("<4d", 1.5, 2.5, 3.5, 4.5), align=64)
    p_af64 = mem.alloc(struct.pack("<qQii", 4, p_af64_data, 0, 8))

    p_af32_data = mem.alloc(struct.pack("<2f", 0.5, -1.25), align=64)
    p_af32 = mem.alloc(struct.pack("<qQii", 2, p_af32_data, 1, 4))

    p_ai32_data = mem.alloc(struct.pack("<2i", -7, 42), align=64)
    p_ai32 = mem.alloc(struct.pack("<qQii", 2, p_ai32_data, 7, 4))

    p_au32_data = mem.alloc(struct.pack("<2I", 1, 4_000_000_000), align=64)
    p_au32 = mem.alloc(struct.pack("<qQii", 2, p_au32_data, 6, 4))

    p_ai64_data = mem.alloc(struct.pack("<2q", -99, 1234567890123), align=64)
    p_ai64 = mem.alloc(struct.pack("<qQii", 2, p_ai64_data, 9, 8))

    p_au8_data = mem.alloc(bytes([65, 66, 67]), align=64)
    p_au8 = mem.alloc(struct.pack("<qQii", 3, p_au8_data, 2, 1))

    p_abool_data = mem.alloc(bytes([1, 0, 1]), align=64)
    p_abool = mem.alloc(struct.pack("<qQii", 3, p_abool_data, 11, 1))

    p_af32x4_data = mem.alloc(struct.pack("<4f", 1.0, 2.0, 3.0, 4.0), align=64)
    p_af32x4 = mem.alloc(struct.pack("<qQii", 1, p_af32x4_data, 13, 16))

    # 6. Heap object TheaLlvmObj
    p_obj = mem.alloc(struct.pack("<qq2Q", 3, 2, 7, 9))

    registered_printers: list[object] = []
    registered_cmds: list[str] = []

    class _FakeBasePrinter:
        def __init__(self, name: str) -> None:
            self.name = name

    class _FakeCommand:
        def __init__(self, name: str, _cls: int) -> None:
            registered_cmds.append(name)

    expr_map: dict[str, _FakeValue] = {
        "$rdi": _FakeValue(p_s_flat, _FakeType("void *", TYPE_CODE_PTR, _FakeType("void", TYPE_CODE_INT))),
        "$rsi": _FakeValue(p_lrope, _FakeType("void *", TYPE_CODE_PTR, _FakeType("void", TYPE_CODE_INT))),
        "$rdx": _FakeValue(p_af64, _FakeType("void *", TYPE_CODE_PTR, _FakeType("void", TYPE_CODE_INT))),
    }

    fake_gdb = SimpleNamespace(
        TYPE_CODE_PTR=TYPE_CODE_PTR,
        TYPE_CODE_INT=TYPE_CODE_INT,
        COMMAND_DATA=1,
        Command=_FakeCommand,
        printing=SimpleNamespace(
            PrettyPrinter=_FakeBasePrinter,
            register_pretty_printer=lambda _obj, printer, replace=True: registered_printers.append(printer),
        ),
        selected_inferior=lambda: mem,
        execute=lambda cmd, to_string=True: "The target endianness is currently little endian.\n",
        parse_and_eval=lambda expr: expr_map[expr],
    )

    printer = thea_gdb.register_printers(fake_gdb)
    assert printer in registered_printers and "thea-inspect" in registered_cmds

    def mk_val(type_name: str, addr: int, *, as_ptr: bool = True) -> _FakeValue:
        st = _FakeType(type_name, TYPE_CODE_STRUCT)
        if as_ptr:
            return _FakeValue(addr, _FakeType(f"{type_name} *", TYPE_CODE_PTR, st))
        return _FakeValue(0, st, address=addr)

    # Verify Strings (flat, slice, rope, cyclic, NULL)
    assert printer(mk_val("TheaLlvmString", p_s_flat)).to_string() == r'"café\n\0\"\\\t" (len=10)'
    assert printer(mk_val("TheaLlvmString", p_s_flat, as_ptr=False)).to_string() == r'"café\n\0\"\\\t" (len=10)'
    assert printer(mk_val("TheaLlvmString", p_s_slice)).to_string() == '"slice" (len=5)'
    assert printer(mk_val("TheaLlvmStr", p_s_rope)).to_string() == r'"lazy rope\n" (len=10, rope)'
    assert "<cyclic TheaLlvmString rope" in printer(mk_val("TheaLlvmStr", p_s_cyc)).to_string()
    assert printer(mk_val("TheaLlvmString", 0)).to_string() == "NULL"

    # Verify Lists (flat, rope, DAG, cyclic, 64-child cap)
    lp_flat = printer(mk_val("TheaLlvmList", p_lflat))
    assert lp_flat.to_string() == "TheaLlvmList(len=3) [100, 200, 300]"
    assert list(lp_flat.children()) == [("[0]", 100), ("[1]", 200), ("[2]", 300)]

    lp_rope = printer(mk_val("TheaLlvmList", p_lrope))
    assert lp_rope.to_string() == "TheaLlvmList(len=4, rope) [10, 20, 30, 40]"
    assert list(lp_rope.children()) == [("[0]", 10), ("[1]", 20), ("[2]", 30), ("[3]", 40)]

    lp_dag = printer(mk_val("TheaLlvmList", p_ldag))
    assert lp_dag.to_string() == "TheaLlvmList(len=4, rope) [10, 20, 10, 20]"

    assert "<cyclic TheaLlvmList rope" in printer(mk_val("TheaLlvmList", p_lcyc)).to_string()

    lp_big = printer(mk_val("TheaLlvmList", p_lbig))
    big_children = list(lp_big.children())
    assert len(big_children) == 64 and big_children[0] == ("[0]", 0) and big_children[-1] == ("[63]", 63)

    # Verify Typed Packed Arrays
    ap_f64 = printer(mk_val("TheaLlvmArray", p_af64))
    assert ap_f64.to_string() == "TheaLlvmArray[F64](len=4) [1.5, 2.5, 3.5, 4.5]"
    assert list(ap_f64.children()) == [("[0]", 1.5), ("[1]", 2.5), ("[2]", 3.5), ("[3]", 4.5)]
    assert printer(mk_val("TheaLlvmArray", p_af32)).to_string() == "TheaLlvmArray[F32](len=2) [0.5, -1.25]"
    assert printer(mk_val("TheaLlvmArray", p_ai32)).to_string() == "TheaLlvmArray[I32](len=2) [-7, 42]"
    assert printer(mk_val("TheaLlvmArray", p_au32)).to_string() == "TheaLlvmArray[U32](len=2) [1, 4000000000]"
    assert printer(mk_val("TheaLlvmArray", p_ai64)).to_string() == "TheaLlvmArray[I64](len=2) [-99, 1234567890123]"
    assert printer(mk_val("TheaLlvmArray", p_au8)).to_string() == "TheaLlvmArray[U8](len=3) [65, 66, 67]"
    assert printer(mk_val("TheaLlvmArray", p_abool)).to_string() == "TheaLlvmArray[Bool](len=3) [true, false, true]"
    assert printer(mk_val("TheaLlvmArray", p_af32x4)).to_string() == "TheaLlvmArray[F32x4](len=1) [(1, 2, 3, 4)]"

    # Verify TheaLlvmObj
    op = printer(mk_val("TheaLlvmObj", p_obj))
    assert op.to_string() == "TheaLlvmObj(tag=3, field_count=2) {field[0]=7, field[1]=9}"
    assert list(op.children()) == [("tag", 3), ("field_count", 2), ("field[0]", 7), ("field[1]", 9)]

    # Verify `thea-inspect` on opaque registers, hex addresses, and explicit flags
    assert thea_gdb.inspect_expression("$rdi", gdb_mod=fake_gdb) == r'TheaLlvmString(len=10) "café\n\0\"\\\t"'
    assert thea_gdb.inspect_expression("$rsi", gdb_mod=fake_gdb) == "TheaLlvmList(len=4, rope) [10, 20, 30, 40]"
    assert thea_gdb.inspect_expression("$rdx", gdb_mod=fake_gdb) == "TheaLlvmArray[F64](len=4) [1.5, 2.5, 3.5, 4.5]"
    assert (
        thea_gdb.inspect_expression(f"--str {p_s_rope:#x}", gdb_mod=fake_gdb)
        == r'TheaLlvmString(len=10, rope) "lazy rope\n"'
    )
    assert (
        thea_gdb.inspect_expression(f"--list-str {p_lstr:#x}", gdb_mod=fake_gdb)
        == r'TheaLlvmList(len=2) ["lazy ", "rope\n"]'
    )
    assert (
        thea_gdb.inspect_expression(f"--list --max 3 {p_lbig:#x}", gdb_mod=fake_gdb)
        == "TheaLlvmList(len=100) [0, 1, 2, ...]"
    )
    assert (
        thea_gdb.inspect_expression(f"--obj {p_obj:#x}", gdb_mod=fake_gdb)
        == "TheaLlvmObj(tag=3, field_count=2) {field[0]=7, field[1]=9}"
    )

    print("  [PASS] Suite 3: GDB pretty-printers & `thea-inspect` (flat/slice/rope/cyclic/DAG/arrays/obj)", flush=True)


# ============================================================================
# Suite 4: Hostile/Corrupted Memory, 10k Ropes, Optional/Result/ADT Regression
# ============================================================================


class _FakeLldbProcess:
    """Minimal SBProcess shim over `_FakeMem` to unit-test `thea_lldb` on hostile memory."""

    def __init__(self, mem: _FakeMem) -> None:
        self._mem = mem

    def IsValid(self) -> bool:
        return True

    def GetByteOrder(self) -> int:
        return 0

    def ReadMemory(self, addr: int, size: int, err: object) -> bytes | None:
        try:
            return self._mem.read_memory(addr, size)
        except Exception:
            if hasattr(err, "_fail"):
                err._fail = True  # type: ignore[attr-defined]
            return None


def suite4_hostile_memory_and_adt_regression() -> None:
    print("[Suite 4] Hostile/corrupted debuggee memory, 10k ropes, invalid UTF-8, Optional/Result...", flush=True)
    import thea_gdb
    import thea_lldb

    mem = _FakeMem()
    TYPE_CODE_PTR = 1
    TYPE_CODE_STRUCT = 3
    TYPE_CODE_INT = 8

    # 1. Invalid UTF-8 bytes (overlong, truncated multi-byte, surrogate half, raw high bytes)
    bad_utf8 = b"\xff\xfe\xc0\xaf\xed\xa0\x80\xe2\x82A"
    p_bad_utf8_bytes = mem.alloc(bad_utf8 + b"\x00")
    p_bad_utf8_str = mem.alloc(struct.pack("<qQ", len(bad_utf8), p_bad_utf8_bytes))

    # 2. Garbage huge length (10^15), negative length (-5), & NULL data with non-zero length
    p_huge_str = mem.alloc(struct.pack("<qQ", 10**15, p_bad_utf8_bytes))
    p_neg_str = mem.alloc(struct.pack("<qQ", -5, p_bad_utf8_bytes))
    p_null_str = mem.alloc(struct.pack("<qQQQ", 10, 0, 0, 0))
    p_huge_list = mem.alloc(struct.pack("<qQQQ", 10**15, p_bad_utf8_bytes, 0, 0))
    p_neg_list = mem.alloc(struct.pack("<qQQQ", -5, p_bad_utf8_bytes, 0, 0))
    p_null_list = mem.alloc(struct.pack("<qQQQ", 10, 0, 0, 0))

    # 3. 2-node rope cycles (`a.left = b; b.right = a`) for BOTH string and list!
    p_empty_cstr = mem.alloc(b"\x00")
    p_s_empty = mem.alloc(struct.pack("<qQQQ", 0, p_empty_cstr, 0, 0))
    p_s_a = mem.alloc(struct.pack("<qQQQ", 5, 0, 0, p_s_empty))
    p_s_b = mem.alloc(struct.pack("<qQQQ", 5, 0, p_s_empty, p_s_a))
    mem.patch(p_s_a + 16, struct.pack("<Q", p_s_b))

    p_l_empty = mem.alloc(struct.pack("<qQQQ", 0, 0, 0, 0))
    p_l_a = mem.alloc(struct.pack("<qQQQ", 4, 0, 0, p_l_empty))
    p_l_b = mem.alloc(struct.pack("<qQQQ", 4, 0, p_l_empty, p_l_a))
    mem.patch(p_l_a + 16, struct.pack("<Q", p_l_b))

    # 4. Shared internal DAG (`mid + mid` where `mid = lp1 + lp2`) must NOT false-positive as cycle!
    p_lp1 = mem.alloc(struct.pack("<qQQQ", 2, 0, 0, 0) + struct.pack("<2Q", 1, 2))
    mem.patch(p_lp1 + 8, struct.pack("<Q", p_lp1 + 32))
    p_lp2 = mem.alloc(struct.pack("<qQQQ", 2, 0, 0, 0) + struct.pack("<2Q", 3, 4))
    mem.patch(p_lp2 + 8, struct.pack("<Q", p_lp2 + 32))
    p_mid = mem.alloc(struct.pack("<qQQQ", 4, 0, p_lp1, p_lp2))
    p_dag2 = mem.alloc(struct.pack("<qQQQ", 8, 0, p_mid, p_mid))

    # 5. Normal 150-node left-skewed `xs = xs + [i]` rope (must render [0, 1, 2, ...]!)
    cur_left_150 = mem.alloc(struct.pack("<qQQQ", 1, 0, 0, 0) + struct.pack("<Q", 0))
    mem.patch(cur_left_150 + 8, struct.pack("<Q", cur_left_150 + 32))
    for i in range(1, 150):
        leaf = mem.alloc(struct.pack("<qQQQ", 1, 0, 0, 0) + struct.pack("<Q", i))
        mem.patch(leaf + 8, struct.pack("<Q", leaf + 32))
        cur_left_150 = mem.alloc(struct.pack("<qQQQ", i + 1, 0, cur_left_150, leaf))

    # 6. Hostile 10,000-node deep rope chains (left-skewed & right-skewed, list & string)!
    p_1byte = mem.alloc(b"x\x00")
    p_s_leaf = mem.alloc(struct.pack("<qQQQ", 1, p_1byte, 0, 0))
    cur_s_left = p_s_leaf
    cur_s_right = p_s_leaf
    for i in range(1, 10_000):
        cur_s_left = mem.alloc(struct.pack("<qQQQ", i + 1, 0, cur_s_left, p_s_leaf))
        cur_s_right = mem.alloc(struct.pack("<qQQQ", i + 1, 0, p_s_leaf, cur_s_right))

    p_l_leaf = mem.alloc(struct.pack("<qQQQ", 1, 0, 0, 0) + struct.pack("<Q", 7))
    mem.patch(p_l_leaf + 8, struct.pack("<Q", p_l_leaf + 32))
    cur_l_left = p_l_leaf
    cur_l_right = p_l_leaf
    for i in range(1, 10_000):
        cur_l_left = mem.alloc(struct.pack("<qQQQ", i + 1, 0, cur_l_left, p_l_leaf))
        cur_l_right = mem.alloc(struct.pack("<qQQQ", i + 1, 0, p_l_leaf, cur_l_right))

    # 7. Corrupted TheaLlvmArray (`elem_kind=0 (F64)`, corrupted `elem_size=3`) + huge/neg len
    p_arr_buf = mem.alloc(b"\x00" * 64)
    p_arr_bad_sz = mem.alloc(struct.pack("<qQii", 2, p_arr_buf, 0, 3))
    p_arr_huge = mem.alloc(struct.pack("<qQii", 10**15, p_arr_buf, 0, 8))
    p_arr_neg = mem.alloc(struct.pack("<qQii", -5, p_arr_buf, 0, 8))

    # 8. Optional, Result (2-slot & 3-slot), and auto-detected TheaLlvmObj
    p_boom_bytes = mem.alloc(b"boom\x00")
    p_boom_str = mem.alloc(struct.pack("<qQ", 4, p_boom_bytes))
    p_opt_some_int = mem.alloc(struct.pack("<qQ", 0, 42))
    p_opt_some_str = mem.alloc(struct.pack("<qQ", 0, p_boom_str))
    p_opt_none = mem.alloc(struct.pack("<qQ", 1, 0))
    p_opt_bad = mem.alloc(struct.pack("<qQ", 99, 0))
    p_res_ok = mem.alloc(struct.pack("<qQQ", 0, 7, 0))
    p_res_err_3slot = mem.alloc(struct.pack("<qQQ", 1, 0, p_boom_str))
    p_res_err_2slot = mem.alloc(struct.pack("<qQQ", 1, (1 << 64) - 1, 0))
    p_res_bad = mem.alloc(struct.pack("<qQQ", 5, 0, 0))
    p_obj_auto = mem.alloc(struct.pack("<qq2Q", 6, 2, 11, 22))

    # Build a fake SBError + fake LLDB process to test `thea_lldb` internals directly too!
    class _FakeSBError:
        def __init__(self) -> None:
            self._fail = False

        def Fail(self) -> bool:
            return self._fail

    fake_lldb_mod = SimpleNamespace(
        LLDB_INVALID_ADDRESS=0xFFFFFFFFFFFFFFFF,
        eByteOrderBig=1,
        SBError=_FakeSBError,
    )
    lldb_proc = _FakeLldbProcess(mem)

    def _raise_eval(expr: str) -> None:
        raise RuntimeError(f"No symbol {expr!r} in current context.")

    fake_gdb = SimpleNamespace(
        TYPE_CODE_PTR=TYPE_CODE_PTR,
        TYPE_CODE_INT=TYPE_CODE_INT,
        selected_inferior=lambda: mem,
        execute=lambda cmd, to_string=True: "The target endianness is currently little endian.\n",
        parse_and_eval=_raise_eval,
    )
    printer = thea_gdb.build_pretty_printer(fake_gdb)

    def mk_val(type_name: str, addr: int) -> _FakeValue:
        st = _FakeType(type_name, TYPE_CODE_STRUCT)
        return _FakeValue(addr, _FakeType(f"{type_name} *", TYPE_CODE_PTR, st))

    # Verify BOTH `thea_gdb` and `thea_lldb` handle all hostile memory inputs identically & safely!
    with mock.patch.object(thea_lldb, "lldb", fake_lldb_mod):
        # Invalid UTF-8 bytes
        g_utf8 = thea_gdb._format_string_info(thea_gdb._read_string_value(mem, p_bad_utf8_str))
        l_utf8 = thea_lldb._format_string_info(thea_lldb._read_string_value(lldb_proc, p_bad_utf8_str))
        assert g_utf8 == l_utf8 == r'"\xff\xfe\xc0\xaf\xed\xa0\x80\xe2\x82A" (len=10)', (g_utf8, l_utf8)

        # Garbage huge/negative/null lengths
        for bad_s in (p_huge_str, p_neg_str, p_null_str):
            assert "error" in thea_gdb._read_string_value(mem, bad_s)
            assert "error" in thea_lldb._read_string_value(lldb_proc, bad_s)
        for bad_l in (p_huge_list, p_neg_list, p_null_list):
            assert "error" in thea_gdb._read_list_value(mem, bad_l)
            assert "error" in thea_lldb._read_list_value(lldb_proc, bad_l)

        # Negative / overflow / zero addresses
        for bad_addr in (0, -5, 1 << 70):
            assert thea_gdb._read_bytes(mem, bad_addr, 8) is None
            assert thea_lldb._read_bytes(lldb_proc, bad_addr, 8) is None

        # 2-node cycles (a.left = b; b.right = a)
        assert "<cyclic TheaLlvmString rope" in thea_gdb._read_string_value(mem, p_s_a)["error"]
        assert "<cyclic TheaLlvmString rope" in thea_lldb._read_string_value(lldb_proc, p_s_a)["error"]
        assert "<cyclic TheaLlvmList rope" in thea_gdb._read_list_value(mem, p_l_a)["error"]
        assert "<cyclic TheaLlvmList rope" in thea_lldb._read_list_value(lldb_proc, p_l_a)["error"]

        # Shared internal DAG (`mid + mid`)
        assert thea_gdb._read_list_value(mem, p_dag2)["items"] == [1, 2, 3, 4, 1, 2, 3, 4]
        assert thea_lldb._read_list_value(lldb_proc, p_dag2)["items"] == [1, 2, 3, 4, 1, 2, 3, 4]

        # Normal 150-node left-skewed `xs = xs + [i]` rope renders [0..15] instead of empty []!
        g_150 = thea_gdb._read_list_value(mem, cur_left_150, max_items=16)
        l_150 = thea_lldb._read_list_value(lldb_proc, cur_left_150, max_items=16)
        assert g_150["items"] == list(range(16)) and g_150["truncated"] is True, g_150
        assert l_150["items"] == list(range(16)) and l_150["truncated"] is True, l_150

        # Hostile 10,000-node deep chains (must terminate quickly with zero RecursionError / OOM)
        t_deep0 = time.perf_counter()
        for s_deep in (cur_s_left, cur_s_right):
            gs = thea_gdb._read_string_value(mem, s_deep)
            ls = thea_lldb._read_string_value(lldb_proc, s_deep)
            assert gs["truncated"] is True and ls["truncated"] is True
        for l_deep in (cur_l_left, cur_l_right):
            gl = thea_gdb._read_list_value(mem, l_deep)
            ll = thea_lldb._read_list_value(lldb_proc, l_deep)
            assert gl["truncated"] is True and ll["truncated"] is True
        assert (time.perf_counter() - t_deep0) < 2.0, "10,000-node rope traversal took too long!"

        # Corrupted array elem_size & huge/neg lengths (must NEVER raise struct.error)
        for bad_a in (p_arr_bad_sz, p_arr_huge, p_arr_neg):
            assert "error" in thea_gdb._read_array_value(mem, bad_a)
            assert "error" in thea_lldb._read_array_value(lldb_proc, bad_a)
        assert "elem_size=3 expected=8" in thea_gdb._read_array_value(mem, p_arr_bad_sz)["error"]
        assert "elem_size=3 expected=8" in thea_lldb._read_array_value(lldb_proc, p_arr_bad_sz)["error"]

        # Optional, Result, and auto-detected TheaLlvmObj on BOTH GDB and LLDB helpers
        assert thea_gdb.inspect_expression(f"{p_obj_auto:#x}", gdb_mod=fake_gdb) == (
            "TheaLlvmObj(tag=6, field_count=2) {field[0]=11, field[1]=22}"
        )
        assert thea_lldb._detect_opaque_kind(lldb_proc, p_obj_auto) == "obj"

        assert printer(mk_val("TheaLlvmOptional", p_opt_some_int)).to_string() == "Some(42)"
        assert printer(mk_val("TheaLlvmOptional", p_opt_some_str)).to_string() == 'Some("boom")'
        assert printer(mk_val("TheaLlvmOptional", p_opt_none)).to_string() == "None()"
        assert "<invalid Optional tag=99>" in printer(mk_val("TheaLlvmOptional", p_opt_bad)).to_string()
        assert printer(mk_val("TheaLlvmOptional", 0)).to_string() == "NULL"

        assert printer(mk_val("TheaLlvmResult", p_res_ok)).to_string() == "Ok(7)"
        assert printer(mk_val("TheaLlvmResult", p_res_err_3slot)).to_string() == 'Err("boom")'
        assert printer(mk_val("TheaLlvmResult", p_res_err_2slot)).to_string() == "Err(-1)"
        assert "<invalid Result tag=5>" in printer(mk_val("TheaLlvmResult", p_res_bad)).to_string()
        assert printer(mk_val("TheaLlvmResult", 0)).to_string() == "NULL"

        assert thea_lldb._format_optional_info(lldb_proc, thea_lldb._read_optional_value(lldb_proc, p_opt_some_str), val_mode="auto") == 'Some("boom")'
        assert thea_lldb._format_optional_info(lldb_proc, thea_lldb._read_optional_value(lldb_proc, p_opt_none), val_mode="auto") == "None()"
        assert thea_lldb._format_result_info(lldb_proc, thea_lldb._read_result_value(lldb_proc, p_res_err_3slot), val_mode="auto") == 'Err("boom")'
        assert thea_lldb._format_result_info(lldb_proc, thea_lldb._read_result_value(lldb_proc, p_res_err_2slot), val_mode="auto") == "Err(-1)"

        # GDB `thea-inspect` error handling (must return crisp error strings, NEVER raise!)
        assert thea_gdb.inspect_expression("0", gdb_mod=fake_gdb) == "NULL"
        assert "unreadable" in thea_gdb.inspect_expression("0xdeadbeef0000", gdb_mod=fake_gdb)
        assert "cannot evaluate" in thea_gdb.inspect_expression("bogus_var_xyz", gdb_mod=fake_gdb)
        assert "thea-inspect:" in thea_gdb.inspect_expression('"unterminated', gdb_mod=fake_gdb)
        assert "invalid --max" in thea_gdb.inspect_expression("--max abc 0x1000", gdb_mod=fake_gdb)
        assert "positive integer" in thea_gdb.inspect_expression("--max 0 0x1000", gdb_mod=fake_gdb)
        assert "positive integer" in thea_gdb.inspect_expression("--max -5 0x1000", gdb_mod=fake_gdb)
        assert "unknown option" in thea_gdb.inspect_expression("--bogus 0x1000", gdb_mod=fake_gdb)
        assert thea_gdb.inspect_expression(f"--opt {p_opt_some_str:#x}", gdb_mod=fake_gdb) == 'Some("boom")'
        assert thea_gdb.inspect_expression(f"--res {p_res_err_3slot:#x}", gdb_mod=fake_gdb) == 'Err("boom")'

    print(
        "  [PASS] Suite 4: hostile memory (null/neg/10^15/bad-elem-size/2-cycles/10k ropes/bad UTF-8), "
        "Optional/Result/ADT & error handling",
        flush=True,
    )


def main() -> int:
    t0 = time.perf_counter()
    print("=== Thea Linux ARM64 & Debugger Pretty-Printer Suite ===", flush=True)
    with tempfile.TemporaryDirectory(prefix="thea-arm64-dbg-suite-") as td:
        work = Path(td)
        suite1_arm64_toolchain_and_ci(work)
        suite2_live_lldb(work)
        suite3_gdb_pretty_printers()
        suite4_hostile_memory_and_adt_regression()
    dt = time.perf_counter() - t0
    print(f"\nALL LINUX ARM64 & DEBUGGER SUITES PASSED ({dt:.2f}s)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
