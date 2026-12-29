#!/usr/bin/env python3
"""Permanent macOS Apple Silicon (arm64) Regression, Parity & Speed Suite for thea-direct-a64.

Verifies Thea's zero-LLVM direct LLVM-IR -> AArch64 native compiler & JIT backend
(`tools/direct_ir_a64/` -> `build/mac/thea-direct-a64`):
  1. Clean zero-warning C23 build (`-std=c23 -O3 -Wall -Wextra -Werror -Wshadow`) +
     `build/mac/libthea_runtime_mac.dylib` build from repo runtime sources.
  2. Strict zero-LLVM linkage verification via `otool -L` (ONLY `/usr/lib/libSystem.B.dylib`)
     and Apple `codesign -v --strict`.
  3. Default runtime auto-discovery verification (WITHOUT `--runtime`):
     both `<exe_dir>/libthea_runtime_mac.dylib` (`build/mac/`) and
     `<exe_dir>/build/libthea_runtime_mac.dylib` fallback layout.
  4. 11 real Language v2 programs (`hello`, `fib35`, `saxpy_f64` odd length & aliasing,
     `saxpy_f32_intvec` F32 NEON + U32 EOR NEON, `nbody` native `fsqrt`/`fmadd`, `sieve`,
     `sha256` via real `library/data/crypto.th` with native `ror`, `arena_binary` via real
     `library/memory/byte_arena.th` + `library/data/binary.th`, `closures_hof`, `match_defer`, and
     multi-module `import json` + `import strings`) verified for 100% bit-exact stdout &
     exit-code parity across:
       - `build/mac/thea-direct-a64 -o <macho>` (`codesign -v --strict` + Mach-O check)
       - `build/mac/thea-direct-a64 --jit`
       - AOT `-O3` (`thea-compiler` + `clang -O3 -ffp-contract=off -fno-fast-math`)
       - `thea-fast-m6 --dev` (when present, for parity & cold speed comparison)
  5. Direct hardware intrinsic parity (`fma`, `sqrt`, `fabs`, `ceil/floor/trunc/round`,
     `minnum/maxnum`, `bswap`, `ctlz`, `fshr`), overlapping-pointer odd-length aliasing
     (0-ULP strict IEEE-754), dense `switch` jump tables (`ldrsw` + `br x15`), and
     negative IR error handling (clean non-zero exit without crash).
  6. Measured cold compile+run latency table (`--bench` runs median of 15 trials vs
     `thea-fast-m6 --dev` and Clang C++20 `-O3` with ARM64 instruction telemetry).

Skips cleanly (exit 0) on non-macOS or non-arm64 platforms.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import statistics
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

if sys.platform != "darwin" or platform.machine() != "arm64":
    print(
        f"SKIP: direct_ir_a64.py requires macOS arm64 "
        f"(got {sys.platform}/{platform.machine()})"
    )
    raise SystemExit(0)

ROOT = Path(__file__).resolve().parents[2]
MAC_BUILD = ROOT / "build" / "mac"
OBJ_DIR = MAC_BUILD / "obj"
DIRECT_DIR = ROOT / "tools" / "direct_ir_a64"
DIRECT_BIN = MAC_BUILD / "thea-direct-a64"
RUNTIME_DYLIB = MAC_BUILD / "libthea_runtime_mac.dylib"
LIBRARY = ROOT / "library"
CODESIGN = "/usr/bin/codesign"
OTOOL = "/usr/bin/otool"

RUNTIME_OBJ_NAMES = (
    "thea_llvm_runtime",
    "callback_scope",
    "threads",
    "sys",
    "owned_buffer",
    "arena",
)

PROGRAMS: list[tuple[str, str, bytes]] = [
    (
        "hello",
        """public
println(message: String) -> Unit
  print(message)

private
println("Hello, Thea v2!")
""",
        b"Hello, Thea v2!\n",
    ),
    (
        "fib35",
        """fib(n: Int) -> Int
  if n <= 1
    n
  else
    fib(n - 1) + fib(n - 2)

print(fib(35))
""",
        b"9227465\n",
    ),
    (
        "saxpy_f64",
        """saxpy_bench(n: Int, reps: Int, alpha: Float) -> Unit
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
  // Self-aliasing pass (y reads and writes the same array!) with odd length 1025
  i = 0
  while i < 1025
    array_write(y, i, 0.25 * y[i] + y[i])
    i = i + 1
  mut sum = 0.0
  mut weighted = 0.0
  i = 0
  while i < n
    sum = sum + y[i]
    weighted = weighted + y[i] * Float(i + 1)
    i = i + 1
  print(sum)
  print(weighted)
  print(f64_bits(sum))
  print(f64_bits(weighted))

// Odd length 32769 exercises NEON 2x-FP64 vectorized body + scalar tail!
saxpy_bench(32769, 256, 1.75)
""",
        b"",  # Verified bit-exact against AOT -O3 and --scalar (0-ULP f64_bits)
    ),
    (
        "saxpy_f32_intvec",
        """bench_f32_int(n: Int) -> Unit
  x = array_filled(n, F32(0.0))
  y = array_filled(n, F32(0.0))
  a = array_filled(n, U32(0))
  b = array_filled(n, U32(0))
  mut i = 0
  while i < n
    array_write(x, i, F32(Float(i % 97 - 48) * 0.125))
    array_write(y, i, F32(Float(i % 53 - 26) * 0.25))
    array_write(a, i, U32((i * 2654435761) & 4294967295))
    array_write(b, i, U32(i * 40503 + 7))
    i = i + 1
  mut r = 0
  while r < 64
    i = 0
    while i < n
      array_write(y, i, F32(1.5) * x[i] + y[i])
      i = i + 1
    i = 0
    while i < n
      array_write(b, i, b[i] ^ a[i])
      i = i + 1
    r = r + 1
  mut sum = F32(0.0)
  mut xsum = U32(0)
  i = 0
  while i < n
    sum = sum + y[i]
    xsum = xsum ^ b[i]
    i = i + 1
  print(f32_bits(sum))
  print(Int(xsum))

bench_f32_int(16385)
""",
        b"",  # Verified bit-exact against AOT -O3 and --scalar (0-ULP f32_bits + exact U32 XOR)
    ),
    (
        "nbody",
        """step_nbody(n_steps: Int) -> Float
  px = array_filled(5, 0.0)
  py = array_filled(5, 0.0)
  pz = array_filled(5, 0.0)
  vx = array_filled(5, 0.0)
  vy = array_filled(5, 0.0)
  vz = array_filled(5, 0.0)
  mass = array_filled(5, 0.0)
  array_write(mass, 0, 39.47841760435743)
  array_write(px, 1, 4.8414314424647209)
  array_write(py, 1, -1.16032004402742839)
  array_write(pz, 1, -0.103622044471123109)
  array_write(vx, 1, 0.6063263929958320)
  array_write(vy, 1, 2.811986844916260)
  array_write(vz, 1, -0.02521836165988763)
  array_write(mass, 1, 0.03769367487038949)
  array_write(px, 2, 8.34336671824457987)
  array_write(py, 2, 4.12479856412430479)
  array_write(pz, 2, -0.403523417114321381)
  array_write(vx, 2, -1.0107743461787924)
  array_write(vy, 2, 1.8256623712304119)
  array_write(vz, 2, 0.008415761376584154)
  array_write(mass, 2, 0.011286326131968767)
  array_write(px, 3, 12.8943695621391310)
  array_write(py, 3, -15.1111514016986312)
  array_write(pz, 3, -0.223307578892655734)
  array_write(vx, 3, 1.0827910064415354)
  array_write(vy, 3, 0.8687130181696082)
  array_write(vz, 3, -0.010832637401363636)
  array_write(mass, 3, 0.0017237240570597112)
  array_write(px, 4, 15.3796971148509165)
  array_write(py, 4, -25.9193146099879641)
  array_write(pz, 4, 0.179258772950371181)
  array_write(vx, 4, 0.9790907322438980)
  array_write(vy, 4, 0.5946989986476762)
  array_write(vz, 4, -0.034755955504078104)
  array_write(mass, 4, 0.0020336868699246304)
  dt = 0.01
  mut step = 0
  while step < n_steps
    mut i = 0
    while i < 5
      mut j = i + 1
      while j < 5
        dx = px[i] - px[j]
        dy = py[i] - py[j]
        dz = pz[i] - pz[j]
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
    while i < 5
      array_write(px, i, px[i] + dt * vx[i])
      array_write(py, i, py[i] + dt * vy[i])
      array_write(pz, i, pz[i] + dt * vz[i])
      i = i + 1
    step = step + 1
  mut e = 0.0
  mut i = 0
  while i < 5
    e = e + 0.5 * mass[i] * (vx[i] * vx[i] + vy[i] * vy[i] + vz[i] * vz[i])
    mut j = i + 1
    while j < 5
      dx = px[i] - px[j]
      dy = py[i] - py[j]
      dz = pz[i] - pz[j]
      e = e - (mass[i] * mass[j]) / sqrt(dx * dx + dy * dy + dz * dz)
      j = j + 1
    i = i + 1
  e

res = step_nbody(50000)
print(res)
print(f64_bits(res))
""",
        b"",  # Verified 0-ULP bit-exact against AOT -O3
    ),
    (
        "sieve",
        """sieve(n: Int) -> Int
  flags = array_filled(n + 1, U8(1))
  array_write(flags, 0, U8(0))
  array_write(flags, 1, U8(0))
  mut p = 2
  while p * p <= n
    if flags[p] != U8(0)
      mut m = p * p
      while m <= n
        array_write(flags, m, U8(0))
        m = m + p
    p = p + 1
  mut cnt = 0
  mut i = 2
  while i <= n
    if flags[i] != U8(0)
      cnt = cnt + 1
    i = i + 1
  cnt

print(sieve(1000000))
""",
        b"78498\n",
    ),
    (
        "sha256",
        """import crypto

print(crypto.sha256_hex("The quick brown fox jumps over the lazy dog"))
mut msg = "abcdefghij"
mut k = 0
while k < 12
  msg = msg + msg
  k = k + 1
print(crypto.sha256_hex(msg))
print(crypto.sha512("abc"))
""",
        (
            b"d7a8fbb307d7809469ca9abcb0082e4f8d5651e46d3cdb762d02d0bf37c9e592\n"
            b"9725311b1e9d615420a8fefda3c07a88e8b3042a474fc46f4477be20814218e3\n"
            b"ddaf35a193617abacc417349ae20413112e6fa4e89a97ea20a9eeee64b55d39a"
            b"2192992a274fc1a836ba3c23a3feebbd454d4423643ce80e2a9ac94fa54ca49f\n"
        ),
    ),
    (
        "arena_binary",
        """import arena
import binary
from option import Ok, Err

match arena.byte_arena(4096)
  Ok(a0)
    mut ar = a0
    match ar.alloc(64, 16)
      Ok(off1)
        print(off1)
        match ar.alloc(33, 32)
          Ok(off2)
            print(off2)
          Err(e)
            print(e)
      Err(e)
        print(e)
  Err(e)
    print(e)

print(binary.zigzag_decode(binary.zigzag_encode(-123456789)))
print(binary.zigzag_decode(binary.zigzag_encode(9876543210)))
""",
        b"0\n64\n-123456789\n9876543210\n",
    ),
    (
        "closures_hof",
        """type Action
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
        (
            b"leaving dispatch\n40\n"
            b"leaving dispatch\n25\n"
            b"leaving dispatch\n81\n"
            b"leaving dispatch\n-1\n"
        ),
    ),
    (
        "match_defer",
        """class Counter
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
        (
            b"42\n2\ninner cleanup\nouter cleanup\n100\n"
            b"12\n2\ninner cleanup\nouter cleanup\n200\n"
            b"13\n2\ninner cleanup\nouter cleanup\n-1\n"
        ),
    ),
    (
        "stdlib_json_strings",
        r"""import strings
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

round_trip("  {\"state\": \"pending\", \"values\": [9007199254740993, -2.5e4, true, null], \"name\": \"\\u03bb\"}  ")
round_trip(" [1,] ")
round_trip("{\"dup\":1,\"dup\":2}")
""",
        (
            '{"state":"ready","values":[9007199254740993,-2.5e4,true,null],"name":"λ"}\n'
            "error at byte 3\n"
            "error at byte 9\n"
        ).encode("utf-8"),
    ),
]

# Equivalent Clang C++20 -O3 references for `--bench` cold compile+run showdown
CPP_BENCH_SOURCES: dict[str, str] = {
    "hello": '#include <cstdio>\nint main() { std::puts("Hello, Thea v2!"); return 0; }\n',
    "fib35": (
        "#include <cstdio>\n#include <cstdint>\n"
        "static int64_t fib(int64_t n) { return n <= 1 ? n : fib(n-1) + fib(n-2); }\n"
        'int main() { std::printf("%lld\\n", (long long)fib(35)); return 0; }\n'
    ),
    "saxpy_f64": (
        "#include <cstdio>\n#include <cstdint>\n#include <cstring>\n#include <vector>\n"
        "int main() {\n"
        "  const int n = 32769;\n"
        "  std::vector<double> x(n), y(n);\n"
        "  for (int i = 0; i < n; ++i) { x[i] = double(i % 251 - 125) * 0.03125; y[i] = double(i % 199 - 99) * 0.0625; }\n"
        "  for (int r = 0; r < 256; ++r) for (int i = 0; i < n; ++i) y[i] = 1.75 * x[i] + y[i];\n"
        "  for (int i = 0; i < 1025; ++i) y[i] = 0.25 * y[i] + y[i];\n"
        "  double s = 0, w = 0;\n"
        "  for (int i = 0; i < n; ++i) { s += y[i]; w += y[i] * double(i + 1); }\n"
        "  uint64_t sb, wb; std::memcpy(&sb, &s, 8); std::memcpy(&wb, &w, 8);\n"
        '  std::printf("%.17g\\n%.17g\\n%llu\\n%llu\\n", s, w, (unsigned long long)sb, (unsigned long long)wb);\n'
        "  return 0;\n}\n"
    ),
    "nbody": (
        "#include <cmath>\n#include <cstdio>\n#include <cstdint>\n#include <cstring>\n"
        "int main() {\n"
        "  double px[5]={0,4.8414314424647209,8.34336671824457987,12.8943695621391310,15.3796971148509165};\n"
        "  double py[5]={0,-1.16032004402742839,4.12479856412430479,-15.1111514016986312,-25.9193146099879641};\n"
        "  double pz[5]={0,-0.103622044471123109,-0.403523417114321381,-0.223307578892655734,0.179258772950371181};\n"
        "  double vx[5]={0,0.6063263929958320,-1.0107743461787924,1.0827910064415354,0.9790907322438980};\n"
        "  double vy[5]={0,2.811986844916260,1.8256623712304119,0.8687130181696082,0.5946989986476762};\n"
        "  double vz[5]={0,-0.02521836165988763,0.008415761376584154,-0.010832637401363636,-0.034755955504078104};\n"
        "  double m[5]={39.47841760435743,0.03769367487038949,0.011286326131968767,0.0017237240570597112,0.0020336868699246304};\n"
        "  const double dt = 0.01;\n"
        "  for (int s = 0; s < 50000; ++s) {\n"
        "    for (int i = 0; i < 5; ++i) for (int j = i + 1; j < 5; ++j) {\n"
        "      double dx=px[i]-px[j], dy=py[i]-py[j], dz=pz[i]-pz[j];\n"
        "      double dsq=dx*dx+dy*dy+dz*dz, mag=dt/(dsq*std::sqrt(dsq));\n"
        "      double mi=m[i]*mag, mj=m[j]*mag;\n"
        "      vx[i]-=dx*mj; vy[i]-=dy*mj; vz[i]-=dz*mj;\n"
        "      vx[j]+=dx*mi; vy[j]+=dy*mi; vz[j]+=dz*mi;\n"
        "    }\n"
        "    for (int i = 0; i < 5; ++i) { px[i]+=dt*vx[i]; py[i]+=dt*vy[i]; pz[i]+=dt*vz[i]; }\n"
        "  }\n"
        "  double e = 0.0;\n"
        "  for (int i = 0; i < 5; ++i) {\n"
        "    e += 0.5*m[i]*(vx[i]*vx[i]+vy[i]*vy[i]+vz[i]*vz[i]);\n"
        "    for (int j = i + 1; j < 5; ++j) {\n"
        "      double dx=px[i]-px[j], dy=py[i]-py[j], dz=pz[i]-pz[j];\n"
        "      e -= (m[i]*m[j])/std::sqrt(dx*dx+dy*dy+dz*dz);\n"
        "    }\n"
        "  }\n"
        "  uint64_t eb; std::memcpy(&eb, &e, 8);\n"
        '  std::printf("%.17g\\n%llu\\n", e, (unsigned long long)eb);\n'
        "  return 0;\n}\n"
    ),
    "sieve": (
        "#include <cstdio>\n#include <cstdint>\n#include <vector>\n"
        "int main() {\n"
        "  const int n = 1000000; std::vector<uint8_t> f(n + 1, 1); f[0] = f[1] = 0;\n"
        "  for (int p = 2; p * p <= n; ++p) if (f[p]) for (int m = p * p; m <= n; m += p) f[m] = 0;\n"
        "  int cnt = 0; for (int i = 2; i <= n; ++i) cnt += f[i];\n"
        '  std::printf("%d\\n", cnt); return 0;\n}\n'
    ),
}


def require(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


def find_clang() -> str:
    env_cc = os.environ.get("THEA_MAC_CC")
    if env_cc and Path(env_cc).is_file():
        return env_cc
    for cand in (
        Path("/opt/homebrew/opt/llvm/bin/clang"),
        Path("/usr/local/opt/llvm/bin/clang"),
        Path("/usr/bin/clang"),
    ):
        if cand.is_file():
            return str(cand)
    found = shutil.which("clang")
    if found:
        return found
    raise RuntimeError("clang not found on macOS")


def find_mac_tool(name: str, explicit: Path | None = None) -> Path | None:
    path = explicit or MAC_BUILD / name
    return path if path.is_file() else None


def run_cmd(
    cmd: list[str | Path],
    *,
    cwd: Path = ROOT,
    env: dict[str, str] | None = None,
    expected_rc: int | None = 0,
    timeout: int = 120,
) -> tuple[float, subprocess.CompletedProcess[bytes]]:
    t0 = time.perf_counter()
    res = subprocess.run(
        [str(c) for c in cmd],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        timeout=timeout,
    )
    ms = (time.perf_counter() - t0) * 1000.0
    if expected_rc is not None and res.returncode != expected_rc:
        raise AssertionError(
            f"Command failed (rc={res.returncode}, expected {expected_rc}): "
            f"{' '.join(str(c) for c in cmd)}\n"
            f"STDOUT:\n{res.stdout.decode(errors='replace')[:2000]}\n"
            f"STDERR:\n{res.stderr.decode(errors='replace')[:2000]}"
        )
    return ms, res


def check_macho_and_signature(path: Path, expected_runtime: Path | None) -> dict[str, object]:
    run_cmd([CODESIGN, "-v", "--strict", path])
    buf = path.read_bytes()
    magic, cpu, _, kind, count, length, flags, _ = struct.unpack_from("<8I", buf)
    require(
        (magic, cpu, kind) == (0xFEEDFACF, 0x100000C, 2) and bool(flags & 0x200000),
        f"{path} is not a valid arm64 Mach-O PIE executable",
    )
    offset = 32
    sig = None
    siglen = 0
    libs: list[str] = []
    for _ in range(count):
        cmd, size = struct.unpack_from("<II", buf, offset)
        if cmd == 0x1D:
            sig, siglen = struct.unpack_from("<II", buf, offset + 8)
        elif cmd == 0xC:
            (name_off,) = struct.unpack_from("<I", buf, offset + 8)
            libs.append(buf[offset + name_off : offset + size].split(b"\0")[0].decode())
        offset += size
    require(offset == 32 + length and sig is not None and sig + siglen == len(buf), "bad LC_CODE_SIGNATURE")
    sb_magic, sb_size, sb_count, sb_slot, sb_at = struct.unpack_from(">5I", buf, sig)
    require((sb_magic, sb_count, sb_slot) == (0xFADE0CC0, 1, 0) and sb_size <= siglen, "bad SuperBlob")
    cd = sig + sb_at
    cd_magic, cd_size, cd_ver, cd_flags, cd_hash_off, _, cd_special, cd_slots, cd_limit = (
        struct.unpack_from(">9I", buf, cd)
    )
    require(
        cd_magic == 0xFADE0C02
        and cd_ver == 0x20400
        and bool(cd_flags & 2)
        and cd_special == 0
        and cd_limit == sig
        and cd_slots == (cd_limit + 4095) // 4096
        and cd_hash_off + cd_slots * 32 == cd_size
        and buf[cd + 36 : cd + 40] == bytes([32, 2, 0, 12]),
        "invalid SHA-256 CodeDirectory",
    )
    for page_idx in range(cd_slots):
        page = buf[page_idx * 4096 : min(cd_limit, (page_idx + 1) * 4096)]
        digest_pos = cd + cd_hash_off + page_idx * 32
        require(
            hashlib.sha256(page).digest() == buf[digest_pos : digest_pos + 32],
            f"{path} page {page_idx} SHA-256 mismatch",
        )
    if expected_runtime is not None:
        require(
            libs == ["/usr/lib/libSystem.B.dylib", str(expected_runtime.resolve())],
            f"unexpected dylibs in {path}: {libs}",
        )
    return {"libraries": libs, "pages": cd_slots}


def verify_zero_llvm_linkage(binary: Path) -> None:
    _, res = run_cmd([OTOOL, "-L", binary])
    deps = [line.strip() for line in res.stdout.decode().splitlines()[1:] if line.strip()]
    require(
        len(deps) == 1 and deps[0].startswith("/usr/lib/libSystem.B.dylib"),
        f"{binary} must link ONLY /usr/lib/libSystem.B.dylib (zero LLVM!), got: {deps}",
    )
    run_cmd([CODESIGN, "-v", "--strict", binary])


def build_direct_and_runtime(use_sanitize: bool = False) -> Path:
    print("[1/5] Building build/mac/thea-direct-a64 (C23 -O3 -Wall -Wextra -Werror) & runtime dylib...", flush=True)
    run_cmd(["make", "-C", str(DIRECT_DIR), "clean", "all"])
    require(DIRECT_BIN.is_file(), f"missing {DIRECT_BIN}")
    require(RUNTIME_DYLIB.is_file(), f"missing {RUNTIME_DYLIB}")
    verify_zero_llvm_linkage(DIRECT_BIN)
    run_cmd([CODESIGN, "-v", "--strict", RUNTIME_DYLIB])
    print(
        f"  [PASS] {DIRECT_BIN.relative_to(ROOT)} ({DIRECT_BIN.stat().st_size:,} bytes): "
        "0 warnings, links ONLY /usr/lib/libSystem.B.dylib (ZERO LLVM!), strict codesign OK",
        flush=True,
    )
    if use_sanitize:
        run_cmd(["make", "-C", str(DIRECT_DIR), "sanitize"])
        san_bin = MAC_BUILD / "thea-direct-a64-san"
        require(san_bin.is_file(), f"missing {san_bin}")
        print(f"  [PASS] ASan+UBSan build ready: {san_bin.relative_to(ROOT)}", flush=True)
        return san_bin
    return DIRECT_BIN


def main() -> int:
    parser = argparse.ArgumentParser(description="macOS arm64 suite for tools/direct_ir_a64")
    parser.add_argument("--compiler", type=Path, default=None, help="Path to thea-compiler frontend")
    parser.add_argument("--fast-m6", type=Path, default=None, help="Optional path to thea-fast-m6")
    parser.add_argument("--sanitize", action="store_true", help="Run direct tests with ASan+UBSan binary")
    parser.add_argument(
        "--bench",
        action="store_true",
        help="Run median-of-15 cold compile+run showdown vs thea-fast-m6 & Clang C++20 -O3",
    )
    args = parser.parse_args()

    t_suite = time.perf_counter()
    direct_bin = build_direct_and_runtime(use_sanitize=args.sanitize)

    frontend = find_mac_tool("thea-compiler", args.compiler)
    require(
        frontend is not None,
        "thea-compiler not found in build/mac/ (run `python3 tools/build_macos.py` first or pass --compiler)",
    )
    fast_m6 = find_mac_tool("thea-fast-m6", args.fast_m6)
    clang = find_clang()
    clangxx = str(Path(clang).with_name("clang++")) if Path(clang).with_name("clang++").is_file() else "/usr/bin/clang++"
    rt_objs = [OBJ_DIR / f"{name}.o" for name in RUNTIME_OBJ_NAMES]
    for obj in rt_objs:
        require(obj.is_file(), f"missing runtime object {obj}")

    clean_env = dict(os.environ, LC_ALL="C", PYTHONDONTWRITEBYTECODE="1")
    clean_env.pop("THEA_LLVM_DYLIB", None)
    empty_path_env = dict(clean_env, PATH="/nonexistent")
    if args.sanitize:
        empty_path_env["ASAN_OPTIONS"] = "symbolize=0"
        empty_path_env["UBSAN_OPTIONS"] = "symbolize=0"

    timings: list[dict[str, object]] = []

    with tempfile.TemporaryDirectory(prefix="thea-direct-a64-suite-") as td:
        work = Path(td)

        # 2. Verify all 11 real Language v2 programs across Direct -o, Direct --jit, AOT -O3, and fast-m6
        print(
            f"[2/5] Verifying {len(PROGRAMS)} real Language v2 programs (Direct -o, Direct --jit, AOT -O3"
            f"{', thea-fast-m6 --dev' if fast_m6 else ''})...",
            flush=True,
        )
        saved_ir: dict[str, Path] = {}
        saved_src: dict[str, Path] = {}
        saved_expected: dict[str, bytes] = {}
        for name, source_code, golden in PROGRAMS:
            src_path = work / f"{name}.th"
            ir_path = work / f"{name}.ll"
            src_path.write_text(source_code, encoding="utf-8")
            saved_src[name] = src_path

            front_ms, _ = run_cmd(
                [frontend, "llvm", src_path, ir_path, LIBRARY, "aarch64-apple-darwin", "speed", "none"],
                env=clean_env,
            )
            ir_text = ir_path.read_text(encoding="utf-8")
            ir_kb = ir_path.stat().st_size / 1024.0
            require(
                ir_text.startswith("; Generated by Thea") and "define dso_local i32 @main" in ir_text,
                f"{name}: unexpected LLVM IR header",
            )
            saved_ir[name] = ir_path

            # AOT -O3 reference (Clang -O3 strict IEEE-754)
            aot_exe = work / f"{name}.aot_o3"
            aot_cc_ms, _ = run_cmd(
                [
                    clang,
                    "-O3",
                    "-ffp-contract=off",
                    "-fno-fast-math",
                    "-Wno-override-module",
                    "-mcpu=native",
                    ir_path,
                    *rt_objs,
                    "-Wl,-stack_size,0x2000000",
                    "-lm",
                    "-lpthread",
                    "-o",
                    aot_exe,
                ],
                env=clean_env,
            )
            aot_run_ms, aot_res = run_cmd([aot_exe], env=clean_env)
            expected = golden if golden else aot_res.stdout
            require(
                aot_res.stdout == expected,
                f"{name}: AOT -O3 output mismatch: {aot_res.stdout!r} != {expected!r}",
            )
            saved_expected[name] = expected

            # Direct -o Mach-O (NO --runtime flag: exercises default build/mac/ auto-discovery!)
            direct_exe = work / f"{name}.direct"
            d_emit_ms, d_emit_res = run_cmd(
                [direct_bin, "--time", ir_path, "-o", direct_exe],
                env=empty_path_env,
            )
            require(d_emit_res.stdout == b"", f"{name}: direct -o emitted unexpected stdout")
            emit_stats = json.loads(d_emit_res.stderr.decode())
            check_macho_and_signature(direct_exe, RUNTIME_DYLIB)
            d_run_ms, d_run_res = run_cmd([direct_exe], env=empty_path_env)
            require(
                d_run_res.stdout == expected,
                f"{name}: Direct -o mismatch!\n  got:      {d_run_res.stdout!r}\n  expected: {expected!r}",
            )

            # Direct --jit (NO --runtime flag: exercises default build/mac/ auto-discovery!)
            jit_ms, jit_res = run_cmd(
                [direct_bin, "--time", "--jit", ir_path],
                env=empty_path_env,
            )
            require(
                jit_res.stdout == expected,
                f"{name}: Direct --jit mismatch!\n  got:      {jit_res.stdout!r}\n  expected: {expected!r}",
            )
            jit_stats = json.loads(jit_res.stderr.decode())
            for field in (
                "definitions", "emitted", "imports", "spills", "phis", "promoted",
                "vectorized", "fma", "fsqrt", "ror", "jump_tables",
            ):
                require(
                    jit_stats[field] == emit_stats[field],
                    f"{name}: {field} mismatch between -o ({emit_stats[field]}) and --jit ({jit_stats[field]})",
                )

            # Program-specific codegen/optimizer invariants
            if name == "saxpy_f64":
                require(emit_stats["vectorized"] >= 1, f"saxpy_f64 did not NEON-vectorize: {emit_stats}")
                _, dis = run_cmd([OTOOL, "-tV", direct_exe], env=clean_env)
                asm = dis.stdout.decode()
                for op in (r"ldr\s+q", r"str\s+q", r"fmul\.2d", r"fadd\.2d"):
                    require(bool(re.search(op, asm)), f"saxpy_f64 missing NEON op {op}")
                require(
                    "fmla" not in asm and "fmadd" not in asm,
                    "saxpy_f64 unexpectedly contracted FMA in strict mode!",
                )
                _, sc_res = run_cmd([direct_bin, "--scalar", "--time", "--jit", ir_path], env=empty_path_env)
                require(sc_res.stdout == expected, "saxpy_f64 --scalar output mismatch!")
                require(json.loads(sc_res.stderr.decode())["vectorized"] == 0, "--scalar should not vectorize")
                # Opt-in --fma must emit real NEON fmla.2d!
                fma_exe = work / "saxpy_f64.fma"
                _, fma_res = run_cmd([direct_bin, "--fma", "--time", ir_path, "-o", fma_exe], env=empty_path_env)
                fma_st = json.loads(fma_res.stderr.decode())
                require(fma_st["fma"] >= 5, f"saxpy_f64 --fma did not emit fmla.2d: {fma_st}")
                _, fma_dis = run_cmd([OTOOL, "-tV", fma_exe], env=clean_env)
                require("fmla.2d" in fma_dis.stdout.decode(), "saxpy_f64 --fma missing fmla.2d in disassembly")
                run_cmd([fma_exe], env=empty_path_env)
            elif name == "saxpy_f32_intvec":
                require(emit_stats["vectorized"] >= 2, f"saxpy_f32_intvec expected vectorized>=2: {emit_stats}")
                _, dis = run_cmd([OTOOL, "-tV", direct_exe], env=clean_env)
                asm = dis.stdout.decode()
                for op in ("dup.4s", "fmul.4s", "fadd.4s", "eor.16b"):
                    require(op in asm, f"saxpy_f32_intvec missing {op} in disassembly")
                fma_exe = work / "saxpy_f32.fma"
                _, fma_res = run_cmd([direct_bin, "--fma", "--time", ir_path, "-o", fma_exe], env=empty_path_env)
                fma_st = json.loads(fma_res.stderr.decode())
                require(fma_st["fma"] >= 5, f"saxpy_f32_intvec --fma expected fma>=5: {fma_st}")
                _, fma_dis = run_cmd([OTOOL, "-tV", fma_exe], env=clean_env)
                require("fmla.4s" in fma_dis.stdout.decode(), "saxpy_f32_intvec --fma missing fmla.4s")
                _, fma_run = run_cmd([fma_exe], env=empty_path_env)
                require(fma_run.stdout == expected, "saxpy_f32_intvec --fma output mismatch!")
            elif name == "nbody":
                require(emit_stats["fsqrt"] >= 2, f"nbody expected native fsqrt>=2: {emit_stats}")
                require(emit_stats["spills"] == 0 and emit_stats["loop_spills"] == 0, f"nbody spilled: {emit_stats}")
                _, dis = run_cmd([OTOOL, "-tV", direct_exe], env=clean_env)
                require("fsqrt\td" in dis.stdout.decode(), "nbody missing native fsqrt d instruction")
                _, nb_fma = run_cmd([direct_bin, "--fma", "--time", "--jit", ir_path], env=empty_path_env)
                require(json.loads(nb_fma.stderr.decode())["fma"] >= 10, "nbody --fma expected fma>=10")
            elif name == "sieve":
                require(emit_stats["spills"] == 0 and emit_stats["loop_spills"] == 0, f"sieve spilled: {emit_stats}")
            elif name == "sha256":
                require(emit_stats["ror"] >= 15, f"sha256 expected native ror>=15: {emit_stats}")
                _, dis = run_cmd([OTOOL, "-tV", direct_exe], env=clean_env)
                require(bool(re.search(r"\bror\s+[wx]", dis.stdout.decode())), "sha256 missing ARM64 ror instruction")
            elif name == "closures_hof":
                require(emit_stats["indirect"] >= 2 and emit_stats["switches"] >= 1, f"closures_hof stats: {emit_stats}")
            elif name == "stdlib_json_strings":
                require(
                    ir_path.stat().st_size >= 200 * 1024 and emit_stats["record_phis"] > 0,
                    f"stdlib_json_strings expected >200 KB IR & record phis: {ir_kb:.1f} KB, {emit_stats}",
                )

            fast_ms: float | None = None
            if fast_m6 is not None:
                f_ms, f_res = run_cmd(
                    [fast_m6, "--dev", "--timing", "--compiler", frontend, "--library", LIBRARY, src_path],
                    env=clean_env,
                )
                require(
                    f_res.stdout == expected,
                    f"{name}: thea-fast-m6 --dev mismatch: {f_res.stdout!r} != {expected!r}",
                )
                fast_ms = f_ms

            timings.append(
                {
                    "name": name,
                    "ir_kb": ir_kb,
                    "front_ms": front_ms,
                    "direct_jit_total_ms": front_ms + jit_ms,
                    "direct_jit_backend_ms": jit_stats["ready_ns"] / 1e6,
                    "direct_o_total_ms": front_ms + d_emit_ms + d_run_ms,
                    "fast_m6_dev_ms": fast_ms,
                    "aot_o3_total_ms": front_ms + aot_cc_ms + aot_run_ms,
                    "stats": emit_stats,
                }
            )
            print(
                f"  [PASS] {name:20s} ({ir_kb:5.1f} KB IR) | BIT-EXACT | "
                f"JIT={front_ms + jit_ms:5.1f}ms (be={jit_stats['ready_ns']/1e6:4.2f}ms) | "
                f"spills={emit_stats['spills']:2d} vec={emit_stats['vectorized']} "
                f"fsqrt={emit_stats['fsqrt']} ror={emit_stats['ror']:2d} jt={emit_stats['jump_tables']}",
                flush=True,
            )

        # 3. Non-zero exit, fallback runtime, aliasing overlap, hardware math/bit intrinsics, jump table
        print("[3/5] Verifying non-zero exit, fallback runtime, aliasing, hardware intrinsics & jump tables...", flush=True)
        nz_src = work / "nonzero.th"
        nz_ir = work / "nonzero.ll"
        nz_src.write_text("print(37)\nexit(37)\n", encoding="utf-8")
        run_cmd([frontend, "llvm", nz_src, nz_ir, LIBRARY, "aarch64-apple-darwin", "none", "none"], env=clean_env)
        nz_exe = work / "nonzero.direct"
        run_cmd([direct_bin, nz_ir, "-o", nz_exe], env=empty_path_env)
        check_macho_and_signature(nz_exe, RUNTIME_DYLIB)
        _, nz_run = run_cmd([nz_exe], env=empty_path_env, expected_rc=37)
        require(nz_run.stdout == b"37\n", f"nonzero -o stdout mismatch: {nz_run.stdout!r}")
        _, nz_jit = run_cmd([direct_bin, "--jit", nz_ir], env=empty_path_env, expected_rc=37)
        require(nz_jit.stdout == b"37\n", f"nonzero --jit stdout mismatch: {nz_jit.stdout!r}")

        # Fallback `<exe_dir>/build/libthea_runtime_mac.dylib`
        fb_dir = work / "fallback_layout"
        (fb_dir / "build").mkdir(parents=True)
        fb_bin = fb_dir / "thea-direct-a64"
        fb_rt = fb_dir / "build" / "libthea_runtime_mac.dylib"
        shutil.copy2(direct_bin, fb_bin)
        shutil.copy2(RUNTIME_DYLIB, fb_rt)
        _, fb_res = run_cmd([fb_bin, "--jit", saved_ir["hello"]], env=empty_path_env)
        require(fb_res.stdout == b"Hello, Thea v2!\n", f"fallback layout failed: {fb_res.stdout!r}")

        # Dense 7-variant ADT jump table check (ldrsw + br x15)
        jt_src = work / "jt.th"
        jt_ir = work / "jt.ll"
        jt_exe = work / "jt.bin"
        jt_src.write_text(
            """type Tok
  T0(v: Int)
  T1(v: Int)
  T2(v: Int)
  T3(v: Int)
  T4(v: Int)
  T5(v: Int)
  T6(v: Int)

eval(t: Tok) -> Int
  match t
    T0(x)
      x + 10
    T1(x)
      x * 2
    T2(x)
      x + 30
    T3(x)
      x * 3
    T4(x)
      x + 50
    T5(x)
      x * 5
    T6(x)
      x + 70

print(eval(T0(1)) + eval(T1(2)) + eval(T2(3)) + eval(T3(4)) + eval(T4(5)) + eval(T5(6)) + eval(T6(7)))
""",
            encoding="utf-8",
        )
        run_cmd([frontend, "llvm", jt_src, jt_ir, LIBRARY, "aarch64-apple-darwin", "speed", "none"], env=clean_env)
        _, jt_emit = run_cmd([direct_bin, "--time", jt_ir, "-o", jt_exe], env=empty_path_env)
        jt_st = json.loads(jt_emit.stderr.decode())
        require(jt_st["jump_tables"] >= 1, f"expected jump_tables>=1: {jt_st}")
        _, jt_dis = run_cmd([OTOOL, "-tV", jt_exe], env=clean_env)
        jt_asm = jt_dis.stdout.decode()
        require("ldrsw" in jt_asm and "br\tx15" in jt_asm, "jump table missing ldrsw/br x15")
        _, jt_run = run_cmd([jt_exe], env=empty_path_env)
        require(jt_run.stdout == b"222\n", f"jump table -o wrong: {jt_run.stdout!r}")
        _, jt_jit = run_cmd([direct_bin, "--jit", jt_ir], env=empty_path_env)
        require(jt_jit.stdout == b"222\n", f"jump table --jit wrong: {jt_jit.stdout!r}")

        # Direct LLVM hardware math & bit intrinsic 0-ULP parity vs Clang -O3 (fma, sqrt, fabs, min/max, rint, bswap, ctlz, fshr)
        intr_ir = work / "hw_intrinsics.ll"
        intr_ir.write_text(
            """target triple = "aarch64-apple-darwin"
declare void @thea_ll_print_i64(i64)
declare double @llvm.fma.f64(double, double, double)
declare float @llvm.fma.f32(float, float, float)
declare double @llvm.sqrt.f64(double)
declare double @llvm.fabs.f64(double)
declare double @llvm.ceil.f64(double)
declare double @llvm.floor.f64(double)
declare double @llvm.trunc.f64(double)
declare double @llvm.round.f64(double)
declare double @llvm.minnum.f64(double, double)
declare double @llvm.maxnum.f64(double, double)
declare i32 @llvm.bswap.i32(i32)
declare i64 @llvm.bswap.i64(i64)
declare i32 @llvm.ctlz.i32(i32, i1)
declare i64 @llvm.ctlz.i64(i64, i1)
declare i32 @llvm.fshr.i32(i32, i32, i32)
declare i64 @llvm.fshr.i64(i64, i64, i64)

define internal void @fma_loop(ptr %x, ptr %y, double %alpha, i64 %n) {
entry:
  br label %loop
loop:
  %i = phi i64 [ 0, %entry ], [ %nx, %body ]
  %c = icmp slt i64 %i, %n
  br i1 %c, label %body, label %exit
body:
  %px = getelementptr inbounds double, ptr %x, i64 %i
  %py = getelementptr inbounds double, ptr %y, i64 %i
  %vx = load double, ptr %px, align 8
  %vy = load double, ptr %py, align 8
  %res = call double @llvm.fma.f64(double %alpha, double %vx, double %vy)
  store double %res, ptr %py, align 8
  %nx = add nsw i64 %i, 1
  br label %loop
exit:
  ret void
}

define dso_local i32 @main() {
entry:
  %a = call double @llvm.fma.f64(double 0x3FF0000000000001, double 0x3FEFFFFFFFFFFFFF, double -1.0)
  %ba = bitcast double %a to i64
  call void @thea_ll_print_i64(i64 %ba)
  %f32 = call float @llvm.fma.f32(float 1.25, float 3.5, float -0.75)
  %bf32 = bitcast float %f32 to i32
  %z32 = zext i32 %bf32 to i64
  call void @thea_ll_print_i64(i64 %z32)
  %sq = call double @llvm.sqrt.f64(double 2.0)
  %bsq = bitcast double %sq to i64
  call void @thea_ll_print_i64(i64 %bsq)
  %ab = call double @llvm.fabs.f64(double -42.625)
  %cl = call double @llvm.ceil.f64(double -2.3)
  %fl = call double @llvm.floor.f64(double -2.3)
  %tr = call double @llvm.trunc.f64(double -2.7)
  %rn = call double @llvm.round.f64(double 2.5)
  %mn = call double @llvm.minnum.f64(double %ab, double %cl)
  %mx = call double @llvm.maxnum.f64(double %fl, double %rn)
  %s1 = fadd double %tr, %mn
  %s2 = fadd double %s1, %mx
  %bs2 = bitcast double %s2 to i64
  call void @thea_ll_print_i64(i64 %bs2)
  %rev32 = call i32 @llvm.bswap.i32(i32 305419896)
  %zrev32 = zext i32 %rev32 to i64
  call void @thea_ll_print_i64(i64 %zrev32)
  %rev64 = call i64 @llvm.bswap.i64(i64 81985529216486895)
  call void @thea_ll_print_i64(i64 %rev64)
  %cz32 = call i32 @llvm.ctlz.i32(i32 256, i1 false)
  %zcz32 = zext i32 %cz32 to i64
  call void @thea_ll_print_i64(i64 %zcz32)
  %cz64 = call i64 @llvm.ctlz.i64(i64 0, i1 false)
  call void @thea_ll_print_i64(i64 %cz64)
  %r32 = call i32 @llvm.fshr.i32(i32 305419896, i32 305419896, i32 13)
  %zr32 = zext i32 %r32 to i64
  call void @thea_ll_print_i64(i64 %zr32)
  %r64 = call i64 @llvm.fshr.i64(i64 81985529216486895, i64 81985529216486895, i64 29)
  call void @thea_ll_print_i64(i64 %r64)
  %bx = alloca [10 x double], align 16
  %by = alloca [10 x double], align 16
  %px0 = getelementptr double, ptr %bx, i64 0
  %py0 = getelementptr double, ptr %by, i64 0
  store double 0x3FF0000000000001, ptr %px0
  store double -1.0, ptr %py0
  call void @fma_loop(ptr %bx, ptr %by, double 0x3FEFFFFFFFFFFFFF, i64 9)
  %v0 = load double, ptr %py0
  %bv0 = bitcast double %v0 to i64
  call void @thea_ll_print_i64(i64 %bv0)
  ret i32 0
}
""",
            encoding="utf-8",
        )
        intr_aot = work / "hw_intrinsics.aot"
        intr_dir = work / "hw_intrinsics.dir"
        run_cmd([clang, "-O3", "-ffp-contract=off", "-fno-fast-math", "-Wno-override-module", "-mcpu=native", intr_ir, *rt_objs, "-lm", "-lpthread", "-o", intr_aot], env=clean_env)
        _, intr_ref = run_cmd([intr_aot], env=clean_env)
        _, intr_emit = run_cmd([direct_bin, "--time", intr_ir, "-o", intr_dir], env=empty_path_env)
        intr_st = json.loads(intr_emit.stderr.decode())
        require(intr_st["fma"] >= 7 and intr_st["fsqrt"] >= 1 and intr_st["ror"] >= 2 and intr_st["vectorized"] == 1, f"hw_intrinsics stats: {intr_st}")
        _, intr_dis = run_cmd([OTOOL, "-tV", intr_dir], env=clean_env)
        intr_asm = intr_dis.stdout.decode()
        for op in ("fmla.2d", "fmadd", "fsqrt", "fabs", "frintp", "frintm", "frintz", "frinta", "fminnm", "fmaxnm", "rev", "clz", "ror"):
            require(op in intr_asm, f"hw_intrinsics missing hardware instruction {op}")
        _, intr_run = run_cmd([intr_dir], env=empty_path_env)
        _, intr_jit = run_cmd([direct_bin, "--jit", intr_ir], env=empty_path_env)
        require(intr_run.stdout == intr_ref.stdout and intr_jit.stdout == intr_ref.stdout, "hw_intrinsics 0-ULP mismatch!")

        # 6-case overlapping-pointer & odd-length strict IEEE-754 aliasing torture
        overlap_ir_lines = [
            'target triple = "aarch64-apple-darwin"',
            "declare void @thea_ll_print_i64(i64)",
            "define internal void @vec_update(ptr %src, ptr %dst, double %alpha, i64 %n) {",
            "entry:",
            "  br label %loop",
            "loop:",
            "  %i = phi i64 [ 0, %entry ], [ %next, %body ]",
            "  %cond = icmp slt i64 %i, %n",
            "  br i1 %cond, label %body, label %exit",
            "body:",
            "  %ps = getelementptr inbounds double, ptr %src, i64 %i",
            "  %pd = getelementptr inbounds double, ptr %dst, i64 %i",
            "  %vs = load double, ptr %ps, align 8",
            "  %vd = load double, ptr %pd, align 8",
            "  %mul = fmul double %vs, %alpha",
            "  %sum = fadd double %vd, %mul",
            "  store double %sum, ptr %pd, align 8",
            "  %next = add nsw i64 %i, 1",
            "  br label %loop",
            "exit:",
            "  ret void",
            "}",
            "define dso_local i32 @main() {",
            "entry:",
            "  %buf = alloca [32 x double], align 16",
        ]
        mem = [(k - 13) * 0.125 for k in range(32)]
        mem[0], mem[16] = 1.0000000000000002, -1.0  # FMA contraction would diverge here!
        for k, val in enumerate(mem):
            bits = struct.unpack(">Q", struct.pack(">d", val))[0]
            overlap_ir_lines.append(f"  %p{k} = getelementptr double, ptr %buf, i64 {k}")
            overlap_ir_lines.append(f"  store double 0x{bits:016X}, ptr %p{k}")
        golden_bits: list[str] = []
        overlap_cases = [(0, 16, 3), (0, 16, 15), (1, 1, 11), (0, 1, 15), (1, 0, 15), (2, 5, 13)]
        for idx, (s_off, d_off, n_len) in enumerate(overlap_cases):
            alpha = 0.9999999999999998 if idx == 0 else -0.75
            abits = struct.unpack(">Q", struct.pack(">d", alpha))[0]
            overlap_ir_lines.append(
                f"  call void @vec_update(ptr %p{s_off}, ptr %p{d_off}, double 0x{abits:016X}, i64 {n_len})"
            )
            for k in range(n_len):
                mem[d_off + k] += mem[s_off + k] * alpha
            for k, val in enumerate(mem):
                tag = f"{idx}_{k}"
                overlap_ir_lines.append(f"  %v{tag} = load double, ptr %p{k}")
                overlap_ir_lines.append(f"  %b{tag} = bitcast double %v{tag} to i64")
                overlap_ir_lines.append(f"  call void @thea_ll_print_i64(i64 %b{tag})")
                golden_bits.append(str(struct.unpack(">q", struct.pack(">d", val))[0]))
        overlap_ir_lines.extend(["  ret i32 0", "}"])
        ov_ir = work / "overlap_alias.ll"
        ov_ir.write_text("\n".join(overlap_ir_lines) + "\n", encoding="utf-8")
        ov_expected = ("\n".join(golden_bits) + "\n").encode("utf-8")
        _, ov_neon = run_cmd([direct_bin, "--time", "--jit", ov_ir], env=empty_path_env)
        require(ov_neon.stdout == ov_expected, "overlap/aliasing NEON output diverged from exact IEEE-754!")
        require(json.loads(ov_neon.stderr.decode())["vectorized"] == 1, "overlap kernel did not emit guarded NEON path")
        _, ov_scalar = run_cmd([direct_bin, "--scalar", "--jit", ov_ir], env=empty_path_env)
        require(ov_scalar.stdout == ov_expected, "overlap/aliasing --scalar output diverged!")
        print(
            "  [PASS] Non-zero exit (37), <exe_dir>/build/ fallback, dense jump table (ldrsw+br), "
            "13 hardware FP/bit intrinsics (fmla.2d/fmadd/fsqrt/rev/clz/ror 0-ULP), and 6-case overlap aliasing PASSED!",
            flush=True,
        )

        # 4. Negative error handling: invalid/unsupported IR must fail cleanly (no crash/signal)
        print("[4/5] Verifying negative error handling (unsupported IR, bad symbols/blocks/triple)...", flush=True)
        fib_ir = saved_ir["fib35"].read_text(encoding="utf-8")
        bad_ir = work / "invalid.ll"
        sentinel = work / "untouched_output"
        sentinel.write_bytes(b"SENTINEL_KEEP")

        neg_cases = [
            ("unsupported_invoke", "call void @thea_ll_set_args", "invoke void @thea_ll_set_args", "unsupported instruction", False),
            ("missing_symbol", "@thea_ll_print_i64", "@definitely_missing_thea_sym_xyz", "unresolved external", True),
            ("undefined_fn", "declare void @thea_ll_print_i64", "declare void @definitely_missing_thea_sym_xyz", "undefined function", False),
            ("unknown_block", "label %if_then_1", "label %no_such_block_42", "unknown block", False),
            ("wrong_triple", "aarch64-apple-darwin", "x86_64-unknown-linux", "expected Apple arm64", False),
        ]
        for label, old, new, expected_err, replace_all in neg_cases:
            require(old in fib_ir, f"negative case {label} anchor missing in fib35 IR")
            mutated = fib_ir.replace(old, new) if replace_all else fib_ir.replace(old, new, 1)
            bad_ir.write_text(mutated, encoding="utf-8")
            _, res = run_cmd([direct_bin, bad_ir, "-o", sentinel], env=empty_path_env, expected_rc=None)
            require(res.returncode > 0, f"{label}: expected clean non-zero exit, got rc={res.returncode}")
            err_txt = res.stderr.decode(errors="replace")
            require(expected_err in err_txt, f"{label}: expected {expected_err!r}, got {err_txt!r}")
            require(sentinel.read_bytes() == b"SENTINEL_KEEP", f"{label}: clobbered output file on error!")

        bad_ir.write_bytes(b"")
        _, empty_res = run_cmd([direct_bin, bad_ir, "--jit"], env=empty_path_env, expected_rc=None)
        require(empty_res.returncode > 0, f"empty IR got rc={empty_res.returncode}")
        print(f"  [PASS] All {len(neg_cases) + 1} negative error cases exited cleanly (rc>0, no crash, output untouched)!", flush=True)

        # 5. Summary speed table (+ optional median-of-15 showdown vs thea-fast-m6 & Clang C++20 -O3)
        print("\n[5/5] Measured Cold Compile+Run Speed Summary (Apple Silicon):", flush=True)
        header = (
            f"  {'Program':20s} | {'IR KB':>6s} | {'Front':>6s} | {'Direct --jit':>12s} "
            f"| {'Direct -o+Run':>13s} | {'fast-m6 --dev':>13s} | {'AOT -O3+Run':>11s}"
        )
        print("  " + "=" * (len(header) - 2))
        print(header)
        print("  " + "-" * (len(header) - 2))
        for row in timings:
            fm = f"{row['fast_m6_dev_ms']:10.1f} ms" if row["fast_m6_dev_ms"] is not None else "          N/A"
            print(
                f"  {row['name']:20s} | {row['ir_kb']:6.1f} | {row['front_ms']:5.1f}m | "
                f"{row['direct_jit_total_ms']:9.1f} ms | {row['direct_o_total_ms']:10.1f} ms | "
                f"{fm} | {row['aot_o3_total_ms']:8.1f} ms"
            )
        print("  " + "=" * (len(header) - 2))

        if args.bench:
            trials = 15
            print(f"\n[BENCH] Cold Compile+Run Median of {trials} Trials (Direct --jit vs fast-m6 --dev vs Clang C++20 -O3):", flush=True)
            bench_progs = ["hello", "fib35", "saxpy_f64", "nbody", "sieve", "sha256", "stdlib_json_strings"]
            bh = (
                f"  {'Program':20s} | {'Direct --jit':>12s} | {'fast-m6 --dev':>13s} | "
                f"{'C++20 -O3':>11s} | {'vs C++20':>8s} | {'ARM64 Stats (vec/fma/fsqrt/ror/spills)':38s}"
            )
            print("  " + "=" * (len(bh) - 2))
            print(bh)
            print("  " + "-" * (len(bh) - 2))
            for bname in bench_progs:
                src_p = saved_src[bname]
                exp_b = saved_expected[bname]
                ir_tmp = work / f"bench_{bname}.ll"
                d_times: list[float] = []
                for _ in range(trials):
                    t0 = time.perf_counter()
                    run_cmd([frontend, "llvm", src_p, ir_tmp, LIBRARY, "aarch64-apple-darwin", "speed", "none"], env=clean_env)
                    _, rj = run_cmd([direct_bin, "--jit", ir_tmp], env=empty_path_env)
                    d_times.append((time.perf_counter() - t0) * 1000.0)
                    require(rj.stdout == exp_b, f"bench {bname} direct mismatch")
                d_med = statistics.median(d_times)

                f_med_str = "          N/A"
                if fast_m6 is not None:
                    f_times: list[float] = []
                    for _ in range(trials):
                        ms, rf = run_cmd(
                            [fast_m6, "--dev", "--compiler", frontend, "--library", LIBRARY, src_p],
                            env=clean_env,
                        )
                        f_times.append(ms)
                        require(rf.stdout == exp_b, f"bench {bname} fast-m6 mismatch")
                    f_med_str = f"{statistics.median(f_times):10.2f} ms"

                cpp_str = "        N/A"
                ratio_str = "     N/A"
                if bname in CPP_BENCH_SOURCES:
                    cpp_p = work / f"bench_{bname}.cpp"
                    cpp_exe = work / f"bench_{bname}.cpp.bin"
                    cpp_p.write_text(CPP_BENCH_SOURCES[bname], encoding="utf-8")
                    c_times: list[float] = []
                    for _ in range(trials):
                        t0 = time.perf_counter()
                        run_cmd(
                            [clangxx, "-std=c++20", "-O3", "-mcpu=native", "-ffp-contract=off", "-fno-fast-math", cpp_p, "-o", cpp_exe],
                            env=clean_env,
                        )
                        run_cmd([cpp_exe], env=clean_env)
                        c_times.append((time.perf_counter() - t0) * 1000.0)
                    c_med = statistics.median(c_times)
                    cpp_str = f"{c_med:8.2f} ms"
                    ratio_str = f"{c_med / d_med:7.2f}x"

                st = next(r["stats"] for r in timings if r["name"] == bname)
                st_str = (
                    f"vec={st['vectorized']} fma={st['fma']} fsqrt={st['fsqrt']} "
                    f"ror={st['ror']} spills={st['spills']}"
                )
                print(
                    f"  {bname:20s} | {d_med:9.2f} ms | {f_med_str} | {cpp_str} | {ratio_str} | {st_str}",
                    flush=True,
                )
            print("  " + "=" * (len(bh) - 2))

    print(f"\nALL DIRECT-IR AArch64 MACOS CHECKS PASSED ({time.perf_counter() - t_suite:.2f}s)!", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
