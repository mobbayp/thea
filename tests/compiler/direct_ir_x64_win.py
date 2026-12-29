#!/usr/bin/env python3
"""Permanent Windows Regression, Parity & Speed Suite for `build/win/thea-direct-x64.exe` (v3).

Zero-LLVM direct native x86-64 PE32+, AVX2+FMA3, VSQRT, Rotate/BSWAP & VirtualAlloc JIT backend suite:
  Suite 1 - Zero-Warning Build & Zero-LLVM PE Import Verification:
    - Rebuilds `build/win/thea-direct-x64.exe` via `tools/direct_ir_x64/build.bat`
      and `tools/direct_ir_x64/build.py` (`-Wall -Wextra -Werror`, 0 warnings).
    - Verifies BOTH `llvm-readobj --coff-imports` AND MSVC `dumpbin /dependents`
      show `KERNEL32.dll` ONLY (100% zero LLVM DLLs).
    - Builds sibling `build/win/thea_runtime_win.dll` for full multi-module stdlib programs.
  Suite 2 - 10 Real Language v2 Programs (Bit-Exact Parity vs AOT -O3 + Cold Median-of-15 Benchmarks):
    1.  `hello`                (Language v2 println + visibility)
    2.  `fib35`                (deep recursion fib(35) = 9227465, shrink-wrapping + checked arith)
    3.  `sieve`                (prime sieve to 200,000 = 17984)
    4.  `saxpy_f64`            (N=32768 x 512 FP64 SAXPY; strict AVX2 + `--fma` `vfmadd231pd`)
    5.  `nbody`                (50,000-step 5-body N-body; strict `vsqrtsd` + `--fma` `vfmadd231sd`/`vfnmadd231sd`)
    6.  `matmul_f64`           (128x128 FP64 matmul; strict AVX2 + `--fma` `vfmadd231pd`)
    7.  `sha256`               (real `library/data/crypto.th` SHA-256 + HMAC-SHA256 + streaming `Sha256`; hardware `ror`)
    8.  `closures_hof`         (escaping closures + fn ptrs + match + defer + indirect call r64)
    9.  `struct_mut_self`      (class + mut self + match + LIFO defer)
    10. `stdlib_json_strings`  (real ~308 KB `import json` + `import strings`, UTF-8 `λ` round-trip)
    Measures real Windows cold compile+run (median of 15 runs by default, `--runs N`) vs
    `thea-fast-win` (`--dev` & `-O3`) and `AOT -O3`, plus emitted hardware instruction counts.
  Suite 3 - 11 Permanent Soundness Regressions + OOB Trap + Diagnostics:
    - 6 core soundness regressions (`audit_merge_br_true`, `audit_cond_store_invload`,
      `audit_param_4cycle`, `audit_phi_70`, `audit_avx2_load_store_order`,
      `audit_indirect_struct_call`)
    - 2 AVX2 tail & alias guard tests (`avx2_tail_and_ops`, `avx2_alias_guard`)
    - 3 v3 hardware/ABI soundness tests:
      * `audit_fma_sqrt_avx2.ll` (FP64/FP32 `vfmadd231pd`/`vfmadd231ps`/`vsqrtpd`/`vsqrtps`/`vsqrtsd`
        + IEEE-754 non-contraction cancellation proof!)
      * `audit_rotate_bswap_udiv.ll` (`ror`/`rol`/`bswap`/`shrd`/`shld`/`lzcnt`/`tzcnt`/`popcnt`/`div`
        across i8/i16/i32/i64!)
      * `audit_win64_abi_xmm_nested.ll` (12 live XMM6..XMM15 + >8KB stack probe + recursive nested structs!)
    - Real Language v2 out-of-bounds array trap (non-zero exit in AOT & JIT)
    - Clean syntax-error non-zero exit & `thea-compiler.exe` diagnostic preservation
"""
from __future__ import annotations

import argparse
import glob
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

if sys.platform != "win32":
    print("SKIP: direct_ir_x64_win.py targets native Windows x86-64.")
    raise SystemExit(0)

sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tools" / "direct_ir_x64"))

from build_windows import (  # noqa: E402
    WIN_BUILD,
    build_llvm_runtime_objects,
    build_thea_fast_win,
    compile_llvm_executable,
    find_clang,
)
from build import build_thea_direct_x64, build_thea_runtime_win_dll  # noqa: E402

DIRECT_TOOL_DIR = ROOT / "tools" / "direct_ir_x64"
DIRECT_TESTS_DIR = DIRECT_TOOL_DIR / "tests"

DIRECT_TIMING_RE = re.compile(
    r"\[thea-direct-x64\]\s+mode=(?P<mode>\w+)\s+"
    r"ir=(?P<ir>[0-9.]+)ms\s+parse=(?P<parse>[0-9.]+)ms\s+opt=(?P<opt>[0-9.]+)ms\s+codegen=(?P<codegen>[0-9.]+)ms\s+"
    r"(?:jit_load|pe_write)=(?P<load>[0-9.]+)ms\s+backend_total=(?P<backend>[0-9.]+)ms\s+"
    r"(?:exec=(?P<exec>[0-9.]+)ms\s+)?total=(?P<total>[0-9.]+)ms"
)
FAST_TIMING_RE = re.compile(
    r"\[thea-fast-win:[^\]]+\]\s+compile=(?P<compile>[0-9.]+)ms\s+.*?"
    r"exec=(?P<exec>[0-9.]+)ms\s+total=(?P<total>[0-9.]+)ms"
)

HW_MNEMS = (
    "vfmadd231pd",
    "vfmadd231ps",
    "vfmadd231sd",
    "vfmadd231ss",
    "vfnmadd231sd",
    "vsqrtpd",
    "vsqrtps",
    "vsqrtsd",
    "vsqrtss",
    "vbroadcastsd",
    "vmovupd",
    "vmulpd",
    "vaddpd",
    "vsubpd",
    "vdivpd",
    "vxorpd",
    "vzeroupper",
    "ror",
    "rol",
    "bswap",
    "shrd",
    "shld",
    "lzcnt",
    "tzcnt",
    "popcnt",
    "div",
)

# (name, source, strict_req_mnems, fma_req_mnems, fma_exact_parity)
PROGRAMS: list[tuple[str, str, tuple[str, ...], tuple[str, ...], bool]] = [
    (
        "hello",
        """\
public
println(message: String) -> Unit
  print(message)

private
println("Hello, Thea v2!")
""",
        (),
        (),
        True,
    ),
    (
        "fib35",
        """\
fib(n: Int) -> Int
  if n <= 1
    n
  else
    fib(n - 1) + fib(n - 2)

print(fib(35))
""",
        (),
        (),
        True,
    ),
    (
        "sieve",
        """\
sieve(limit: Int) -> Int
  is_prime = array_filled(limit + 1, 1)
  array_write(is_prime, 0, 0)
  array_write(is_prime, 1, 0)
  mut p = 2
  while p * p <= limit
    if is_prime[p] == 1
      mut m = p * p
      while m <= limit
        array_write(is_prime, m, 0)
        m = m + p
    p = p + 1
  mut cnt = 0
  mut i = 2
  while i <= limit
    if is_prime[i] == 1
      cnt = cnt + 1
    i = i + 1
  return cnt

print(sieve(200000))
""",
        (),
        (),
        True,
    ),
    (
        "saxpy_f64",
        """\
saxpy(n: Int, reps: Int, alpha: Float) -> Unit
  x = array_filled(n, 0.0)
  y = array_filled(n, 0.0)
  mut i = 0
  while i < n
    array_write(x, i, Float(i % 251 - 125) * 0.03125)
    array_write(y, i, Float(i % 199 - 99) * 0.0625)
    i = i + 1
  mut rep = 0
  while rep < reps
    i = 0
    while i < n
      array_write(y, i, alpha * x[i] + y[i])
      i = i + 1
    rep = rep + 1
  mut sum = 0.0
  mut weighted = 0.0
  i = 0
  while i < n
    sum = sum + y[i]
    weighted = weighted + y[i] * Float(i + 1)
    i = i + 1
  print(sum)
  print(weighted)

saxpy(32768, 512, 1.75)
""",
        ("vmulpd", "vaddpd", "vzeroupper"),
        ("vfmadd231pd", "vzeroupper"),
        True,
    ),
    (
        "nbody",
        """\
nbody(steps: Int) -> Unit
  pi = 3.141592653589793
  solar_mass = 4.0 * pi * pi
  days_per_year = 365.24
  n = 5
  x = array_filled(n, 0.0)
  y = array_filled(n, 0.0)
  z = array_filled(n, 0.0)
  vx = array_filled(n, 0.0)
  vy = array_filled(n, 0.0)
  vz = array_filled(n, 0.0)
  mass = array_filled(n, 0.0)
  array_write(mass, 0, solar_mass)
  array_write(x, 1, 4.84143144246472090)
  array_write(y, 1, -1.16032004402742839)
  array_write(z, 1, -0.103622044471123109)
  array_write(vx, 1, 0.00166007664274403694 * days_per_year)
  array_write(vy, 1, 0.00769901118419740425 * days_per_year)
  array_write(vz, 1, -0.0000690460016972063023 * days_per_year)
  array_write(mass, 1, 0.000954791938424326609 * solar_mass)
  array_write(x, 2, 8.34336671824457987)
  array_write(y, 2, 4.12479856412430479)
  array_write(z, 2, -0.403523417114321381)
  array_write(vx, 2, -0.00276742510726862411 * days_per_year)
  array_write(vy, 2, 0.00499852801234917238 * days_per_year)
  array_write(vz, 2, 0.0000230417297573763929 * days_per_year)
  array_write(mass, 2, 0.000285885980666130812 * solar_mass)
  array_write(x, 3, 12.8943695621391310)
  array_write(y, 3, -15.1111514016986312)
  array_write(z, 3, -0.223307578892655734)
  array_write(vx, 3, 0.00296460137564761618 * days_per_year)
  array_write(vy, 3, 0.00237847173959480950 * days_per_year)
  array_write(vz, 3, -0.0000296589568540237556 * days_per_year)
  array_write(mass, 3, 0.0000436624404335156298 * solar_mass)
  array_write(x, 4, 15.3796971148509165)
  array_write(y, 4, -25.9193146099879641)
  array_write(z, 4, 0.179258772950371181)
  array_write(vx, 4, 0.00268067772490389322 * days_per_year)
  array_write(vy, 4, 0.00162824170038242295 * days_per_year)
  array_write(vz, 4, -0.0000951592254519715870 * days_per_year)
  array_write(mass, 4, 0.0000515138902046611451 * solar_mass)
  mut px = 0.0
  mut py = 0.0
  mut pz = 0.0
  mut i = 0
  while i < n
    px = px + vx[i] * mass[i]
    py = py + vy[i] * mass[i]
    pz = pz + vz[i] * mass[i]
    i = i + 1
  array_write(vx, 0, -px / solar_mass)
  array_write(vy, 0, -py / solar_mass)
  array_write(vz, 0, -pz / solar_mass)
  dt = 0.01
  mut s = 0
  while s < steps
    i = 0
    while i < n
      mut j = i + 1
      while j < n
        dx = x[i] - x[j]
        dy = y[i] - y[j]
        dz = z[i] - z[j]
        dsq = dx * dx + dy * dy + dz * dz
        dist = sqrt(dsq)
        mag = dt / (dsq * dist)
        mi = mass[i] * mag
        mj = mass[j] * mag
        array_write(vx, i, vx[i] - dx * mj)
        array_write(vy, i, vy[i] - dy * mj)
        array_write(vz, i, vz[i] - dz * mj)
        array_write(vx, j, vx[j] + dx * mi)
        array_write(vy, j, vy[j] + dy * mi)
        array_write(vz, j, vz[j] + dz * mi)
        j = j + 1
      i = i + 1
    i = 0
    while i < n
      array_write(x, i, x[i] + dt * vx[i])
      array_write(y, i, y[i] + dt * vy[i])
      array_write(z, i, z[i] + dt * vz[i])
      i = i + 1
    s = s + 1
  mut e = 0.0
  i = 0
  while i < n
    e = e + 0.5 * mass[i] * (vx[i] * vx[i] + vy[i] * vy[i] + vz[i] * vz[i])
    mut j = i + 1
    while j < n
      dx = x[i] - x[j]
      dy = y[i] - y[j]
      dz = z[i] - z[j]
      e = e - (mass[i] * mass[j]) / sqrt(dx * dx + dy * dy + dz * dz)
      j = j + 1
    i = i + 1
  print(e)

nbody(50000)
""",
        ("vsqrtsd",),
        ("vfmadd231sd", "vfnmadd231sd", "vsqrtsd"),
        False,  # --fma contracts 19 orbital FMAs (~1-2 ULP vs strict IEEE-754)
    ),
    (
        "matmul_f64",
        """\
matmul(n: Int) -> Unit
  nn = n * n
  a = array_filled(nn, 0.0)
  b = array_filled(nn, 0.0)
  c = array_filled(nn, 0.0)
  mut i = 0
  while i < nn
    array_write(a, i, Float((i * 17) % 97 - 48) * 0.0625)
    array_write(b, i, Float((i * 31) % 89 - 44) * 0.0625)
    i = i + 1
  i = 0
  while i < n
    ci = i * n
    mut k = 0
    while k < n
      aik = a[ci + k]
      bk = k * n
      mut j = 0
      while j < n
        array_write(c, ci + j, c[ci + j] + aik * b[bk + j])
        j = j + 1
      k = k + 1
    i = i + 1
  mut s = 0.0
  i = 0
  while i < nn
    s = s + c[i]
    i = i + 1
  print(s)

matmul(128)
""",
        ("vmulpd", "vaddpd", "vzeroupper"),
        ("vfmadd231pd", "vzeroupper"),
        True,
    ),
    (
        "sha256",
        """\
import crypto

print(crypto.sha256(""))
print(crypto.sha256("abc"))
print(crypto.sha256("abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq"))
print(crypto.hmac_sha256("key", "The quick brown fox jumps over the lazy dog"))
mut st = crypto.sha256_new()
st.update("The quick brown fox ")
st.update("jumps over the lazy dog")
print(st.finalize())
""",
        ("ror",),
        (),
        True,
    ),
    (
        "closures_hof",
        """\
type Action
  Apply(value: Int)
  Twice(value: Int)
  Stop()

affine(scale: Int, offset: Int) -> (Int) -> Int
  transform(value: Int) -> Int = scale * value + offset
  transform

square(value: Int) -> Int = value * value

dispatch(op: (Int) -> Int, action: Action) -> Int
  defer print("leaving dispatch")
  match action
    Apply(value)
      op(value)
    Twice(value)
      op(op(value))
    Stop()
      -1

first = affine(3, 4)
second = affine(-2, 7)
print(dispatch(first, Apply(12)))
print(dispatch(second, Twice(8)))
print(dispatch(square, Twice(3)))
print(dispatch(first, Stop()))
""",
        (),
        (),
        True,
    ),
    (
        "struct_mut_self",
        """\
class Counter
  value: Int
  updates: Int

  advance(mut self, step: Int) -> Unit
    self.value = self.value + step
    self.updates = self.updates + 1

run(step: Int) -> Int
  defer print("outer cleanup")
  defer print("inner cleanup")
  mut c = Counter(10, 0)
  c.advance(step)
  c.advance(2)
  result = match c.value
    42
      100
    12
      200
    _
      -1
  print(c.value)
  print(c.updates)
  result

print(run(30))
print(run(0))
print(run(1))
""",
        (),
        (),
        True,
    ),
    (
        "stdlib_json_strings",
        """\
import strings
import json
from option import Ok, Err

round_trip(source: String) -> Unit
  cleaned = strings.trim(source)
  match json.parse(cleaned)
    Err(problem)
      print("error at byte " + number_text(problem.offset))
    Ok(value)
      match json.stringify(value)
        Err(problem)
          print(problem.message)
        Ok(encoded)
          print(strings.replace(encoded, "pending", "ready"))

round_trip("  {\\"state\\": \\"pending\\", \\"values\\": [9007199254740993, -2.5e4, true, null], \\"name\\": \\"\\\\u03bb\\"}  ")
round_trip(" [1,] ")
round_trip("{\\"dup\\":1,\\"dup\\":2}")
""",
        (),
        (),
        True,
    ),
]


def require(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


def find_llvm_tool(clang: str, exe_name: str) -> Path:
    cand = Path(clang).resolve().parent / exe_name
    if cand.is_file():
        return cand
    found = shutil.which(exe_name)
    if found:
        return Path(found)
    raise RuntimeError(f"Required LLVM inspection tool '{exe_name}' not found next to {clang} or on PATH")


def find_dumpbin() -> Path | None:
    found = shutil.which("dumpbin.exe")
    if found:
        return Path(found)
    patterns = [
        r"C:\BuildTools\VC\Tools\MSVC\*\bin\Hostx64\x64\dumpbin.exe",
        r"C:\Program Files\Microsoft Visual Studio\*\*\VC\Tools\MSVC\*\bin\Hostx64\x64\dumpbin.exe",
        r"C:\Program Files (x86)\Microsoft Visual Studio\*\*\VC\Tools\MSVC\*\bin\Hostx64\x64\dumpbin.exe",
    ]
    for pat in patterns:
        matches = sorted(glob.glob(pat))
        if matches:
            return Path(matches[-1])
    return None


def run_proc(
    cmd: list[str],
    *,
    cwd: Path = ROOT,
    env: dict[str, str] | None = None,
    timeout: int = 90,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def inspect_pe_imports(readobj: Path, pe_path: Path) -> list[str]:
    r = run_proc([str(readobj), "--coff-imports", str(pe_path)])
    require(r.returncode == 0, f"llvm-readobj --coff-imports failed on {pe_path}:\n{r.stderr}")
    return re.findall(r"^\s*Name:\s+(\S+)\s*$", r.stdout, flags=re.MULTILINE)


def inspect_dumpbin_dependents(dumpbin: Path, pe_path: Path) -> list[str]:
    r = run_proc([str(dumpbin), "/dependents", str(pe_path)])
    require(r.returncode == 0, f"dumpbin /dependents failed on {pe_path}:\n{r.stderr}")
    deps: list[str] = []
    in_deps = False
    for line in r.stdout.splitlines():
        s = line.strip()
        if "Image has the following dependencies:" in s:
            in_deps = True
            continue
        if in_deps:
            if s.startswith("Summary") or s.startswith("Image has"):
                break
            if s.lower().endswith(".dll"):
                deps.append(s)
    return deps


def validate_pe32_plus(readobj: Path, pe_path: Path) -> dict[str, object]:
    r = run_proc(
        [
            str(readobj),
            "--file-headers",
            "--sections",
            "--coff-imports",
            "--unwind",
            "--coff-basereloc",
            str(pe_path),
        ]
    )
    require(r.returncode == 0, f"llvm-readobj failed on {pe_path}:\n{r.stderr}")
    out = r.stdout
    require("IMAGE_FILE_MACHINE_AMD64" in out, f"{pe_path.name}: missing AMD64 machine header")
    require("Magic: 0x20B" in out, f"{pe_path.name}: not PE32+ (Magic 0x20B)")
    for flag in ("DYNAMIC_BASE", "HIGH_ENTROPY_VA", "NX_COMPAT"):
        require(flag in out, f"{pe_path.name}: missing DllCharacteristics {flag}")
    m_stack = re.search(r"SizeOfStackReserve:\s+(\d+)", out)
    require(
        m_stack is not None and int(m_stack.group(1)) == 33554432,
        f"{pe_path.name}: expected 32 MiB SizeOfStackReserve (33554432), got {m_stack.group(1) if m_stack else None}",
    )
    m_img = re.search(r"SizeOfImage:\s+(\d+)", out)
    require(m_img is not None, f"{pe_path.name}: missing SizeOfImage")
    size_of_image = int(m_img.group(1))
    sections = [
        (int(vsz, 16), int(va, 16))
        for vsz, va in re.findall(r"VirtualSize:\s+0x([0-9A-Fa-f]+)\s+VirtualAddress:\s+0x([0-9A-Fa-f]+)", out)
    ]
    require(len(sections) >= 3, f"{pe_path.name}: expected >=3 PE32+ sections, got {sections}")
    for i in range(len(sections) - 1):
        vsz, va = sections[i]
        exp_next = (va + vsz + 0xFFF) & ~0xFFF
        require(
            sections[i + 1][1] == exp_next,
            f"{pe_path.name}: non-contiguous PE32+ sections {i}->{i+1}: 0x{sections[i+1][1]:x} != 0x{exp_next:x}",
        )
    last_end = (sections[-1][1] + sections[-1][0] + 0xFFF) & ~0xFFF
    require(
        last_end == size_of_image,
        f"{pe_path.name}: SizeOfImage mismatch: 0x{size_of_image:x} != 0x{last_end:x}",
    )
    unwind_cnt = len(re.findall(r"RuntimeFunction\s*\{", out))
    require(unwind_cnt > 0, f"{pe_path.name}: missing Win64 .pdata unwind entries")
    dlls = re.findall(r"^\s*Name:\s+(\S+\.dll)\s*$", out, flags=re.MULTILINE | re.IGNORECASE)
    return {
        "file_bytes": pe_path.stat().st_size,
        "unwind_entries": unwind_cnt,
        "dlls": dlls,
        "sections": sections,
    }


def count_hw_instructions(objdump: Path, pe_path: Path) -> dict[str, int]:
    r = run_proc([str(objdump), "-d", "--x86-asm-syntax=intel", str(pe_path)])
    require(r.returncode == 0, f"llvm-objdump failed on {pe_path}:\n{r.stderr}")
    counts: dict[str, int] = {}
    for mnem in HW_MNEMS:
        n = len(re.findall(rf"\b{mnem}\b", r.stdout))
        if n > 0:
            counts[mnem] = n
    return counts


def compile_aot_o3(
    compiler_exe: Path,
    clang: str,
    rt_objs: list[Path],
    src: Path,
    ll: Path,
    exe: Path,
) -> float:
    t0 = time.perf_counter()
    r = run_proc(
        [
            str(compiler_exe),
            "llvm",
            str(src),
            str(ll),
            str(ROOT / "library"),
            "x86_64-pc-windows-msvc",
            "speed",
            "none",
        ]
    )
    require(r.returncode == 0, f"AOT IR emit failed for {src.name}:\n{r.stderr}")
    compile_llvm_executable(clang, ll, exe, rt_objs, opt="-O3")
    return (time.perf_counter() - t0) * 1000.0


# =============================================================================
# Suite 1: Zero-Warning Build + Zero-LLVM Import Verification
# =============================================================================
def suite1_build_and_zero_llvm(clang: str, readobj: Path) -> tuple[Path, Path, list[Path]]:
    print("[Suite 1/3] Zero-Warning Build & Zero-LLVM PE Import Verification...", flush=True)

    # 1. Verify standalone tools/direct_ir_x64/build.bat builds cleanly with zero warnings
    bat = DIRECT_TOOL_DIR / "build.bat"
    require(bat.is_file(), f"Missing {bat}")
    rb = run_proc(["cmd", "/c", str(bat)])
    require(rb.returncode == 0, f"build.bat failed (rc={rb.returncode}):\n{rb.stdout}\n{rb.stderr}")
    require(rb.stderr.strip() == "", f"build.bat emitted warnings:\n{rb.stderr}")

    # 2. Verify Python build helper builds cleanly with zero warnings
    direct_exe = build_thea_direct_x64(clang, force=True)
    require(direct_exe == WIN_BUILD / "thea-direct-x64.exe" and direct_exe.is_file(), f"Missing {direct_exe}")

    # 3. Verify 100% zero-LLVM PE import table via llvm-readobj AND dumpbin /dependents: KERNEL32.dll ONLY!
    dlls = inspect_pe_imports(readobj, direct_exe)
    require(
        len(dlls) == 1 and dlls[0].lower() == "kernel32.dll",
        f"thea-direct-x64.exe MUST import KERNEL32.dll only, got: {dlls}",
    )
    dumpbin = find_dumpbin()
    dumpbin_tag = "dumpbin=n/a"
    if dumpbin is not None:
        db_deps = inspect_dumpbin_dependents(dumpbin, direct_exe)
        require(
            len(db_deps) == 1 and db_deps[0].lower() == "kernel32.dll",
            f"dumpbin /dependents expected KERNEL32.dll only, got: {db_deps}",
        )
        dumpbin_tag = f"dumpbin={db_deps}"

    # 4. Build sibling runtime sidecar DLL for full multi-module stdlib programs
    rt_objs = build_llvm_runtime_objects(clang, force=False)
    rt_dll = build_thea_runtime_win_dll(clang, rt_objs=rt_objs, force=False)
    require(rt_dll == WIN_BUILD / "thea_runtime_win.dll" and rt_dll.is_file(), f"Missing {rt_dll}")

    print(
        f"  [PASS] {direct_exe.relative_to(ROOT)} ({direct_exe.stat().st_size:,} B) | "
        f"readobj={dlls} | {dumpbin_tag} (ZERO LLVM!) | runtime={rt_dll.name} ({rt_dll.stat().st_size:,} B)",
        flush=True,
    )
    return direct_exe, rt_dll, rt_objs


# =============================================================================
# Suite 2: 10 Real Language v2 Programs — Parity + PE32+ + AVX2/FMA/ROR + Cold Speeds
# =============================================================================
def suite2_real_v2_programs(
    work: Path,
    direct_exe: Path,
    compiler_exe: Path,
    fast_exe: Path | None,
    clang: str,
    rt_objs: list[Path],
    readobj: Path,
    objdump: Path,
    run_env: dict[str, str],
    runs: int,
) -> None:
    print(
        f"\n[Suite 2/3] 10 Real Language v2 Programs (Bit-Exact Parity vs AOT -O3 | Median of {runs} Cold Runs)...",
        flush=True,
    )
    d = work / "suite2"
    d.mkdir(parents=True, exist_ok=True)

    print(
        f"  {'Program':20s} {'PE32+':>8s} {'DirBe':>7s} {'DirEx':>7s} {'DirJIT':>8s} {'FmaJIT':>8s} "
        f"{'FastDev':>8s} {'FastO3':>8s} {'AOT-O3':>8s}  Hardware / Checks",
        flush=True,
    )

    for name, source, strict_req, fma_req, fma_exact in PROGRAMS:
        src = d / f"{name}.th"
        src.write_text(source, encoding="utf-8")
        ll_aot = d / f"{name}_aot.ll"
        exe_aot = d / f"{name}_aot.exe"
        exe_dir = d / f"{name}_direct.exe"

        # Reference: real AOT -O3 via thea-compiler.exe + clang -O3 (median of `runs` cold runs)
        aot_total_times: list[float] = []
        want_out = ""
        want_rc = 0
        aot_runs = min(runs, 5)  # clang+lld cold compile is slow (~200-450ms); 5 runs gives stable median
        for idx in range(aot_runs):
            aot_compile_ms = compile_aot_o3(compiler_exe, clang, rt_objs, src, ll_aot, exe_aot)
            t_run = time.perf_counter()
            ref = run_proc([str(exe_aot)], cwd=d)
            aot_exec_ms = (time.perf_counter() - t_run) * 1000.0
            require(ref.returncode == 0, f"{name}: AOT -O3 exited {ref.returncode}: {ref.stderr}")
            if idx == 0:
                want_out = ref.stdout
                want_rc = ref.returncode
            else:
                require(ref.stdout == want_out, f"{name}: non-deterministic AOT output")
            aot_total_times.append(aot_compile_ms + aot_exec_ms)
        aot_med_ms = statistics.median(aot_total_times)

        # Direct PE32+ AOT (strict IEEE-754) + PE validation + hardware instruction verification
        rc_c = run_proc([str(direct_exe), str(src), "-o", str(exe_dir), "--timing"], cwd=d)
        require(rc_c.returncode == 0, f"{name}: direct AOT failed:\n{rc_c.stderr}")
        pe_info = validate_pe32_plus(readobj, exe_dir)
        strict_hw = count_hw_instructions(objdump, exe_dir)
        for req_m in strict_req:
            require(
                strict_hw.get(req_m, 0) > 0,
                f"{name}: expected hardware '{req_m}' in strict PE32+, got {strict_hw}",
            )
        if name == "sha256":
            require(
                strict_hw.get("ror", 0) >= 10,
                f"sha256: expected >= 10 hardware 'ror' instructions from library/data/crypto.th, got {strict_hw}",
            )

        r_pe = run_proc([str(exe_dir)], cwd=d, env=run_env)
        require(
            r_pe.returncode == want_rc and r_pe.stdout == want_out,
            f"{name}: direct PE32+ mismatch!\nGOT rc={r_pe.returncode} out={r_pe.stdout!r}\nWANT rc={want_rc} out={want_out!r}",
        )

        # Direct VirtualAlloc JIT (strict, median of `runs` cold runs; executed from temp `d`!)
        dir_jit_totals: list[float] = []
        dir_jit_bes: list[float] = []
        dir_jit_execs: list[float] = []
        for _ in range(runs):
            r_j = run_proc([str(direct_exe), "--jit", str(src), "--timing"], cwd=d)
            require(
                r_j.returncode == want_rc and r_j.stdout == want_out,
                f"{name}: direct JIT mismatch!\nGOT rc={r_j.returncode} out={r_j.stdout!r} err={r_j.stderr!r}\nWANT rc={want_rc} out={want_out!r}",
            )
            m = DIRECT_TIMING_RE.search(r_j.stderr)
            require(m is not None, f"{name}: missing [thea-direct-x64] timing line: {r_j.stderr!r}")
            dir_jit_bes.append(float(m.group("backend")))
            dir_jit_execs.append(float(m.group("exec")))
            dir_jit_totals.append(float(m.group("total")))
        dir_be_ms = statistics.median(dir_jit_bes)
        dir_exec_ms = statistics.median(dir_jit_execs)
        dir_jit_ms = statistics.median(dir_jit_totals)

        # Direct --no-opt parity
        r_no = run_proc([str(direct_exe), "--jit", "--no-opt", str(src)], cwd=d)
        require(
            r_no.returncode == want_rc and r_no.stdout == want_out,
            f"{name}: direct --no-opt mismatch!\nGOT rc={r_no.returncode} out={r_no.stdout!r}\nWANT rc={want_rc} out={want_out!r}",
        )

        # Direct --fma mode (for FP kernels: saxpy_f64, nbody, matmul_f64)
        fma_jit_str = "   n/a  "
        fma_hw: dict[str, int] = {}
        if fma_req:
            exe_fma = d / f"{name}_direct_fma.exe"
            rc_f = run_proc([str(direct_exe), "--fma", str(src), "-o", str(exe_fma)], cwd=d)
            require(rc_f.returncode == 0, f"{name}: direct --fma AOT failed:\n{rc_f.stderr}")
            validate_pe32_plus(readobj, exe_fma)
            fma_hw = count_hw_instructions(objdump, exe_fma)
            for req_m in fma_req:
                require(
                    fma_hw.get(req_m, 0) > 0,
                    f"{name}: expected hardware '{req_m}' in --fma PE32+, got {fma_hw}",
                )
            r_fpe = run_proc([str(exe_fma)], cwd=d, env=run_env)
            require(r_fpe.returncode == want_rc, f"{name}: direct --fma PE32+ rc={r_fpe.returncode}")
            if fma_exact:
                require(
                    r_fpe.stdout == want_out,
                    f"{name}: --fma PE32+ mismatch!\nGOT {r_fpe.stdout!r}\nWANT {want_out!r}",
                )
            else:
                got_f = float(r_fpe.stdout.strip())
                ref_f = float(want_out.strip())
                require(
                    abs(got_f - ref_f) < 1e-13,
                    f"{name}: --fma numeric drift too large: got={got_f} ref={ref_f}",
                )
            fma_totals: list[float] = []
            for _ in range(runs):
                r_fj = run_proc([str(direct_exe), "--jit", "--fma", str(src), "--timing"], cwd=d)
                require(
                    r_fj.returncode == want_rc and r_fj.stdout == r_fpe.stdout,
                    f"{name}: --fma JIT != --fma PE32+!",
                )
                mf = DIRECT_TIMING_RE.search(r_fj.stderr)
                require(mf is not None, f"{name}: missing --fma timing line")
                fma_totals.append(float(mf.group("total")))
            fma_jit_str = f"{statistics.median(fma_totals):6.1f}ms"

        # Live comparison against thea-fast-win.exe --dev and -O3 (median of `runs` cold runs!)
        fast_dev_str = "   n/a  "
        fast_o3_str = "   n/a  "
        if fast_exe is not None and fast_exe.is_file():
            dev_t: list[float] = []
            o3_t: list[float] = []
            for _ in range(runs):
                rd = run_proc([str(fast_exe), "--dev", "--timing", str(src)], cwd=ROOT)
                require(rd.returncode == want_rc and rd.stdout == want_out, f"{name}: fast-win --dev mismatch")
                md = FAST_TIMING_RE.search(rd.stderr)
                if md:
                    dev_t.append(float(md.group("total")))
                ro = run_proc([str(fast_exe), "-O3", "--timing", str(src)], cwd=ROOT)
                require(ro.returncode == want_rc and ro.stdout == want_out, f"{name}: fast-win -O3 mismatch")
                mo = FAST_TIMING_RE.search(ro.stderr)
                if mo:
                    o3_t.append(float(mo.group("total")))
            if dev_t:
                fast_dev_str = f"{statistics.median(dev_t):6.1f}ms"
            if o3_t:
                fast_o3_str = f"{statistics.median(o3_t):6.1f}ms"

        tags = [f"PE({pe_info['unwind_entries']}pd)"]
        if fma_hw:
            keys = [k for k in ("vfmadd231pd", "vfmadd231sd", "vfnmadd231sd", "vsqrtsd", "vzeroupper") if fma_hw.get(k)]
            tags.append("FMA(" + ",".join(f"{k}={fma_hw[k]}" for k in keys) + ")")
        elif strict_req:
            keys = [k for k in ("vsqrtsd", "ror", "rol", "bswap", "vmulpd", "vaddpd") if strict_hw.get(k)]
            tags.append("HW(" + ",".join(f"{k}={strict_hw[k]}" for k in keys) + ")")
        if name == "stdlib_json_strings":
            tags.append(f"IR={ll_aot.stat().st_size // 1024}KB+UTF8")

        print(
            f"  {name:20s} {int(pe_info['file_bytes']):7,d}B {dir_be_ms:5.2f}ms {dir_exec_ms:5.2f}ms {dir_jit_ms:6.1f}ms "
            f"{fma_jit_str:>8s} {fast_dev_str:>8s} {fast_o3_str:>8s} {aot_med_ms:6.1f}ms  "
            + " ".join(tags),
            flush=True,
        )

    print(
        "  [PASS] Suite 2: All 10 real Language v2 programs achieved 100% bit-exact parity across PE32+ AOT, JIT, --no-opt, and LLVM AOT -O3!",
        flush=True,
    )


# =============================================================================
# Suite 3: 11 Permanent Soundness Regressions + OOB Trap + Diagnostics
# =============================================================================
def suite3_soundness_and_diagnostics(
    work: Path,
    direct_exe: Path,
    compiler_exe: Path,
    readobj: Path,
    objdump: Path,
    run_env: dict[str, str],
) -> None:
    print(
        "\n[Suite 3/3] 11 Soundness Regressions (6 Core + 2 AVX2 + 3 v3 Hardware/ABI) + OOB Trap + Errors...",
        flush=True,
    )
    d = work / "suite3"
    d.mkdir(parents=True, exist_ok=True)

    # (name, want_opt_stdout, want_noopt_stdout_or_None_if_same, req_hw_mnems)
    ll_cases: list[tuple[str, str, str | None, tuple[str, ...]]] = [
        ("audit_merge_br_true", "false\nfalse\ntrue\n-9223372036854775807\n", None, ()),
        ("audit_cond_store_invload", "222\n444\n", None, ()),
        ("audit_param_4cycle", "2341\n4123\n2341\n4123\n100\n", None, ()),
        ("audit_phi_70", "2485\n24850\n", None, ()),
        ("audit_avx2_load_store_order", "45\n459\n", None, ("vmovupd", "vzeroupper")),
        ("audit_indirect_struct_call", "42\n18\n50\n26\n1300\n6.5\n10\n", None, ()),
        ("avx2_tail_and_ops", "0\n-3\n-12.75\n-19.5\n-27.5\n-47.25\n-59\n-136.5\n-943.5\n", None, ("vmovupd", "vzeroupper")),
        ("avx2_alias_guard", "131071\n", None, ("vmovupd", "vzeroupper")),
        (
            "audit_fma_sqrt_avx2",
            "0\n4363988038922010624\n4363988038922010624\n3\n1\n15\n91\n703\n1\n28\n36\n45\n153\n561\n",
            "0\n4363988038922010624\n0\n3\n1\n15\n91\n703\n1\n28\n36\n45\n153\n561\n",
            ("vfmadd231pd", "vfmadd231ps", "vfmadd231sd", "vfmadd231ss", "vsqrtpd", "vsqrtps", "vsqrtsd", "vsqrtss", "vzeroupper"),
        ),
        (
            "audit_rotate_bswap_udiv",
            "4028917932\n2328822342\n3722304989\n-1803831762750290731\n2023406814\n1164413355\n"
            "-6066930334832433271\n13330\n2018915346\n4022250974\n-1167088121787636991\n"
            "64\n27\n64\n4\n64\n13\n2635249153387078801\n4\n858993458\n3\n255\n0\n19\n8\n",
            None,
            ("ror", "rol", "bswap", "shrd", "shld", "lzcnt", "tzcnt", "popcnt", "div"),
        ),
        (
            "audit_win64_abi_xmm_nested",
            "9999\n1278\n786\n460\n52\n5\n777\n17\n",
            None,
            (),
        ),
    ]

    for name, want, want_noopt, req_hw in ll_cases:
        ll = DIRECT_TESTS_DIR / f"{name}.ll"
        require(ll.is_file(), f"Missing regression test {ll}")
        exe = d / f"{name}.exe"

        c = run_proc([str(direct_exe), str(ll), "-o", str(exe)], cwd=d)
        require(c.returncode == 0, f"{name}: AOT compile failed:\n{c.stderr}")
        pe_info = validate_pe32_plus(readobj, exe)

        hw_tag = ""
        if req_hw:
            hw = count_hw_instructions(objdump, exe)
            for req_m in req_hw:
                require(hw.get(req_m, 0) > 0, f"{name}: expected hardware '{req_m}' in {exe}, got {hw}")
            hw_tag = " HW(" + ",".join(f"{k}={hw[k]}" for k in req_hw) + ")"

        ra = run_proc([str(exe)], cwd=d, env=run_env)
        rj = run_proc([str(direct_exe), "--jit", str(ll)], cwd=d)
        rno = run_proc([str(direct_exe), "--jit", "--no-opt", str(ll)], cwd=d)
        exp_no = want if want_noopt is None else want_noopt
        require(ra.returncode == 0 and ra.stdout == want, f"{name}: AOT got rc={ra.returncode} out={ra.stdout!r}, want {want!r}")
        require(rj.returncode == 0 and rj.stdout == want, f"{name}: JIT got rc={rj.returncode} out={rj.stdout!r}, want {want!r}")
        require(rno.returncode == 0 and rno.stdout == exp_no, f"{name}: --no-opt got rc={rno.returncode} out={rno.stdout!r}, want {exp_no!r}")

        eq_label = "AOT==JIT==no-opt"
        if name == "audit_fma_sqrt_avx2":
            # Also verify --fma contracts strict_unfused_bits -> 2^-54!
            rfma = run_proc([str(direct_exe), "--jit", "--fma", str(ll)], cwd=d)
            want_fma = "4363988038922010624\n" + "\n".join(want.splitlines()[1:]) + "\n"
            require(rfma.returncode == 0 and rfma.stdout == want_fma, f"{name}: --fma got {rfma.stdout!r}, want {want_fma!r}")
            eq_label = "AOT==JIT (+no-opt,+fma)"

        print(f"  [ok] {name:30s} PE={int(pe_info['file_bytes']):4d}B  {eq_label}{hw_tag}", flush=True)

    # Regression tests for PE32+ .rdata/.reloc 4KB virtual-address gap bug (caught by 250-case 4-way fuzzer
    # on `import compress` LZ4 Frame/Block: adv_41 & adv_42 — previously triggered WinError 193!).
    pe_reloc_gap_cases = [
        (
            "compress_lz4_frame_pe_reloc_gap",
            """\
import compress
from option import Ok, Err

mut msg = "ABCD1234-Thea-LZ4-Frame-Spec-v1.6.4-Cross-ISA-Parity-Payload!"
mut k = 0
while k < 7
  msg = msg + msg
  k = k + 1
frame = compress.lz4_compress_frame(msg)
print(len(frame))
match compress.lz4_decompress_frame(frame)
  Ok(out)
    print(out == msg)
    print(compress.xxh32(out, U32(42)))
  Err(e)
    print("ERR:" + e)
""",
            "129\ntrue\n2472765518\n",
        ),
        (
            "compress_lz4_short_pe_reloc_gap",
            """\
import compress
from option import Ok, Err

for s in ["", "a", "hello", "aaaaaaaaaaaaaaaabbbbbbbbbbbbbbbb"]
  c1 = compress.lz4_compress_block(s)
  c2 = compress.lz4_compress_frame(s)
  r1 = match compress.lz4_decompress_block(c1)
    Ok(v)
      v == s
    Err(_)
      false
  r2 = match compress.lz4_decompress_frame(c2)
    Ok(v)
      v == s
    Err(_)
      false
  print(r1)
  print(r2)
  print(compress.xxh32(s, U32(99)))
""",
            "true\ntrue\n3700717017\ntrue\ntrue\n464860914\ntrue\ntrue\n1311139757\ntrue\ntrue\n3062892198\n",
        ),
    ]
    for pname, psrc, pwant in pe_reloc_gap_cases:
        pth = d / f"{pname}.th"
        pexe = d / f"{pname}.exe"
        pth.write_text(psrc, encoding="utf-8")
        pc = run_proc([str(direct_exe), str(pth), "-o", str(pexe)], cwd=d)
        require(pc.returncode == 0, f"{pname}: AOT compile failed:\n{pc.stderr}")
        pe_info = validate_pe32_plus(readobj, pexe)
        pa = run_proc([str(pexe)], cwd=d, env=run_env)
        pj = run_proc([str(direct_exe), "--jit", str(pth)], cwd=d)
        require(
            pa.returncode == 0 and pa.stdout == pwant,
            f"{pname}: PE32+ AOT got rc={pa.returncode} out={pa.stdout!r} err={pa.stderr!r}, want {pwant!r}",
        )
        require(
            pj.returncode == 0 and pj.stdout == pwant,
            f"{pname}: JIT got rc={pj.returncode} out={pj.stdout!r} err={pj.stderr!r}, want {pwant!r}",
        )
        print(
            f"  [ok] {pname:32s} PE={int(pe_info['file_bytes']):5d}B  AOT==JIT (contiguous PE32+, 32MiB stack)",
            flush=True,
        )

    # Win64 `frem` double (fmod) & float (fmodf) regression (live values across call + XMM0<->XMM1 swap)
    frem_ll = d / "audit_win64_frem.ll"
    frem_ll.write_text(
        '''target triple = "x86_64-pc-windows-msvc"
declare void @thea_ll_print_f64(double)
declare void @thea_ll_print_f32(float)
define internal double @rem_f64_pair(double %a, double %b) {
entry:
  %r1 = frem double %a, %b
  %r2 = frem double %b, %a
  %sum = fadd double %r1, %r2
  ret double %sum
}
define internal float @rem_f32_pair(float %a, float %b) {
entry:
  %r1 = frem float %a, %b
  %r2 = frem float %b, %a
  %sum = fadd float %r1, %r2
  ret float %sum
}
define i32 @main() {
entry:
  %d1 = call double @rem_f64_pair(double 5.5, double 2.0)
  %d2 = frem double -7.25, 2.5
  %f1 = call float @rem_f32_pair(float 7.5, float 2.0)
  %f2 = frem float -5.25, 2.0
  call void @thea_ll_print_f64(double %d1)
  call void @thea_ll_print_f64(double %d2)
  call void @thea_ll_print_f32(float %f1)
  call void @thea_ll_print_f32(float %f2)
  ret i32 0
}
''',
        encoding="utf-8",
    )
    frem_exe = d / "audit_win64_frem.exe"
    fc = run_proc([str(direct_exe), str(frem_ll), "-o", str(frem_exe)], cwd=d)
    require(fc.returncode == 0, f"audit_win64_frem AOT compile failed:\n{fc.stderr}")
    fpe_info = validate_pe32_plus(readobj, frem_exe)
    fa = run_proc([str(frem_exe)], cwd=d, env=run_env)
    fj = run_proc([str(direct_exe), "--jit", str(frem_ll)], cwd=d)
    fno = run_proc([str(direct_exe), "--jit", "--no-opt", str(frem_ll)], cwd=d)
    fwant = "3.5\n-2.25\n3.5\n-1.25\n"
    require(fa.returncode == 0 and fa.stdout == fwant, f"audit_win64_frem AOT got {fa.stdout!r}, want {fwant!r}")
    require(fj.returncode == 0 and fj.stdout == fwant, f"audit_win64_frem JIT got {fj.stdout!r}, want {fwant!r}")
    require(fno.returncode == 0 and fno.stdout == fwant, f"audit_win64_frem no-opt got {fno.stdout!r}, want {fwant!r}")
    print(f"  [ok] {'audit_win64_frem':30s} PE={int(fpe_info['file_bytes']):4d}B  AOT==JIT==no-opt (fmod+fmodf)", flush=True)

    # Real Language v2 out-of-bounds array access must cleanly trap (non-zero exit in AOT & JIT)
    oob_th = d / "oob_trap.th"
    oob_th.write_text(
        """\
main() -> Int
  a = array_filled(4, 1)
  a[9]

print(main())
""",
        encoding="utf-8",
    )
    oob_exe = d / "oob_trap.exe"
    rc_oob = run_proc([str(direct_exe), str(oob_th), "-o", str(oob_exe)], cwd=d)
    require(rc_oob.returncode == 0, f"oob_trap compile failed:\n{rc_oob.stderr}")
    ra_oob = run_proc([str(oob_exe)], cwd=d, env=run_env)
    rj_oob = run_proc([str(direct_exe), "--jit", str(oob_th)], cwd=d)
    require(
        ra_oob.returncode == 1 and rj_oob.returncode == 1,
        f"oob_trap expected rc=1 in AOT & JIT, got AOT rc={ra_oob.returncode} ({ra_oob.stderr!r}) JIT rc={rj_oob.returncode} ({rj_oob.stderr!r})",
    )
    require(
        ra_oob.stderr.strip() != "" and ra_oob.stderr == rj_oob.stderr,
        f"oob_trap stderr mismatch: AOT={ra_oob.stderr!r} JIT={rj_oob.stderr!r}",
    )
    print(f"  [ok] {'oob_trap_v2':30s} AOT rc={ra_oob.returncode}, JIT rc={rj_oob.returncode} ({ra_oob.stderr.strip()})", flush=True)

    # Syntax error in real .th must return clean non-zero exit & preserve thea-compiler.exe diagnostic
    bad_th = d / "bad_syntax.th"
    bad_th.write_text("bad_fn(x: Int -> Int\n  x + 1\n", encoding="utf-8")
    r_bad = run_proc([str(direct_exe), "--jit", str(bad_th)], cwd=d)
    require(r_bad.returncode != 0 and len(r_bad.stderr.strip()) > 0, f"Expected non-zero error for bad_syntax.th, got rc={r_bad.returncode}")
    print(f"  [ok] {'syntax_error_preservation':30s} rc={r_bad.returncode} ({r_bad.stderr.strip().splitlines()[0]})", flush=True)

    # Unsupported SIMD IR in .th triggers transparent --fallback / --fallback-dev with exact prog_args
    simd_th = d / "simd_fallback.th"
    simd_th.write_text(
        "v = f32x4_splat(F32(1.5))\n"
        "print(Int(f32x4_reduce_add(v)))\n"
        "for a in arguments()\n"
        "  print(a)\n",
        encoding="utf-8",
    )
    r_nofb = run_proc([str(direct_exe), "--jit", "--compiler", str(compiler_exe), "--library", str(ROOT / "library"), str(simd_th)], cwd=d)
    require(r_nofb.returncode != 0 and "unsupported vector/wide type" in r_nofb.stderr, f"Expected SIMD rejection without fallback, got rc={r_nofb.returncode} err={r_nofb.stderr!r}")
    fast_win_exe = WIN_BUILD / "thea-fast-win.exe"
    thea_win_exe = WIN_BUILD / "thea.exe"
    if fast_win_exe.is_file():
        r_fb = run_proc(
            [str(direct_exe), "--jit", "--compiler", str(compiler_exe), "--library", str(ROOT / "library"),
             "--fallback", str(fast_win_exe), str(simd_th), "--", "--alpha", "-b", "val 1"],
            cwd=d,
            env=run_env,
        )
        require(
            r_fb.returncode == 0 and r_fb.stdout == "6\n--alpha\n-b\nval 1\n" and r_fb.stderr == "",
            f"direct-x64 -> fast-win fallback failed: rc={r_fb.returncode} out={r_fb.stdout!r} err={r_fb.stderr!r}",
        )
        print(f"  [ok] {'fallback_to_fast_win':30s} SIMD IR -> thea-fast-win.exe exact stdout & args", flush=True)
    if thea_win_exe.is_file():
        r_cli = run_proc([str(thea_win_exe), "run", str(simd_th), "--", "--alpha", "-b", "val 1"], cwd=d, env=run_env)
        require(
            r_cli.returncode == 0 and r_cli.stdout == "6\n--alpha\n-b\nval 1\n" and r_cli.stderr == "",
            f"thea.exe run SIMD fallback failed: rc={r_cli.returncode} out={r_cli.stdout!r} err={r_cli.stderr!r}",
        )
        print(f"  [ok] {'thea_exe_run_fallback':30s} thea.exe run SIMD IR transparent fallback", flush=True)

    print("  [PASS] Suite 3: All 11 .ll regressions, 2 compress PE32+ reloc-gap regressions, OOB trap, fallback, and diagnostics passed!", flush=True)


def main() -> int:
    ap = argparse.ArgumentParser(description="Windows Zero-LLVM Direct-IR x64 v3 Verification & Benchmark Suite")
    ap.add_argument("--runs", type=int, default=15, help="Cold runs per program for median timing (default: 15)")
    args = ap.parse_args()

    t0 = time.perf_counter()
    clang = find_clang()
    readobj = find_llvm_tool(clang, "llvm-readobj.exe")
    objdump = find_llvm_tool(clang, "llvm-objdump.exe")
    compiler_exe = WIN_BUILD / "thea-compiler.exe"
    require(compiler_exe.is_file(), f"Missing {compiler_exe}. Run python tools/build_windows.py --self-host first.")

    direct_exe, _rt_dll, rt_objs = suite1_build_and_zero_llvm(clang, readobj)

    fast_exe: Path | None = None
    try:
        fast_exe = build_thea_fast_win(clang, rt_objs, force=False)
    except Exception:
        fast_exe = None

    run_env = os.environ.copy()
    run_env["PATH"] = str(WIN_BUILD) + os.pathsep + run_env.get("PATH", "")

    with tempfile.TemporaryDirectory(prefix="thea-direct-ir-x64-suite-") as td:
        work = Path(td)
        suite2_real_v2_programs(
            work,
            direct_exe,
            compiler_exe,
            fast_exe,
            clang,
            rt_objs,
            readobj,
            objdump,
            run_env,
            runs=max(1, args.runs),
        )
        suite3_soundness_and_diagnostics(
            work,
            direct_exe,
            compiler_exe,
            readobj,
            objdump,
            run_env,
        )

    dt = time.perf_counter() - t0
    print(f"\nALL 3 WINDOWS ZERO-LLVM DIRECT-X64 v3 SUITES PASSED ({dt:.2f}s)!", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
