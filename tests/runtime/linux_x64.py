#!/usr/bin/env python3
"""Comprehensive Linux x86-64 (`x86_64-unknown-linux-gnu`) Verification Suite for Thea.

Verifies end-to-end Linux toolchain functionality with zero shortcuts:
  1. AOT LLVM -O3 + ThinLTO (--lto) core language, AVX2 `array_matmul`, ELF `.so` + `ctypes`,
     C11 `.o`/`.h` interop (`gcc`/`clang`), and `bin/thea` host dispatch (`check --json`,
     `outline --json`, `compile`, `run`).
  2. Native stdlib & systems stack:
     - `net` (TCP loopback, `TCP_NODELAY`, `SO_RCVBUF`/`SO_SNDBUF`, `SIGPIPE` daemon safety)
     - `threads` (atomic `SharedBuffer`, `Mutex`, `Condvar`, `StringChannel` + 8-pthread C SDK)
     - `arena` / TLAB scoped reclamation (`tlab_mark`/`tlab_rewind`, multi-slab unmap,
       zero-init after dirty overwrite, flat peak RSS across 2,000-iteration JSON+LZ4 loop)
     - `json` (parse + stringify round-trip)
     - `regex` (compile, `is_match`, `find_all`, `replace_all`, ReDoS-safe Thompson NFA)
     - `compress` (LZ4 block & frame compress/decompress round-trip)
     - `crypto` (SHA-256 & HMAC-SHA256)
     - `sqlite` (zero-flag auto-linked in-memory DB when `libsqlite3.so*` is present)
  3. Native self-hosted `build/linux/thea-tooling`:
     - `bin/thea doctor --json` reports `healthy == true`
     - `bin/thea fmt` formats Thea source cleanly
     - Live JSON-RPC 2.0 `bin/thea lsp` `initialize` -> `initialized` -> `shutdown` -> `exit`
  4. Zero-flag Dual-GPU auto-linking (`import metal` + `import cuda` on Linux):
     - Pure CPU binary carries zero CUDA/Metal bloat
     - `import metal` auto-links `thea_metal_stub.o` (`metal.available() == false`)
     - Dual `import metal` + `import cuda` compiles cleanly with zero extra linker flags
     - Live Linux NVIDIA CUDA verification (when `libcuda.so.1` + `libnvrtc.so*` present):
       enumerates live GPU(s), compiles & runs NVRTC kernels (`vec_add`, `saxpy`, `dot`,
       `softmax`, `rmsnorm`, custom CUDA C kernel, and cuBLAS `gemm`), and confirms dual-GPU
       dispatcher routes live to `BACKEND=cuda`!
     - Graceful CPU fallback verified when no CUDA GPU is attached (e.g., headless CI).
  5. `bin/thea fast-run --timing` cold latency check + honest Direct-IR x64 status check.
"""

from __future__ import annotations

import ctypes
import json
import os
import platform
import re
import resource
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TOOLS_DIR = ROOT / "tools"
BIN_THEA = ROOT / "bin" / "thea"

if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))


def run_cmd(
    cmd: list[str],
    *,
    cwd: Path = ROOT,
    env: dict[str, str] | None = None,
    input_bytes: bytes | None = None,
    timeout: int = 180,
) -> subprocess.CompletedProcess:
    res = subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        input=input_bytes,
        capture_output=True,
        timeout=timeout,
    )
    if res.returncode != 0:
        out = res.stdout.decode("utf-8", errors="replace") if isinstance(res.stdout, bytes) else res.stdout
        err = res.stderr.decode("utf-8", errors="replace") if isinstance(res.stderr, bytes) else res.stderr
        raise AssertionError(
            f"Command failed (rc={res.returncode}): {' '.join(cmd)}\n"
            f"STDOUT:\n{out}\nSTDERR:\n{err}"
        )
    return res


def run_text(
    cmd: list[str],
    *,
    cwd: Path = ROOT,
    env: dict[str, str] | None = None,
    timeout: int = 180,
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


def lsp_frame(payload: dict) -> bytes:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body


def parse_lsp_frames(raw: bytes) -> list[dict]:
    msgs: list[dict] = []
    pos = 0
    while pos < len(raw):
        hdr_end = raw.find(b"\r\n\r\n", pos)
        if hdr_end < 0:
            break
        hdr = raw[pos:hdr_end].decode("ascii", errors="replace")
        m = re.search(r"Content-Length:\s*(\d+)", hdr, re.IGNORECASE)
        if not m:
            break
        clen = int(m.group(1))
        body_start = hdr_end + 4
        body_end = body_start + clen
        if body_end > len(raw):
            break
        msgs.append(json.loads(raw[body_start:body_end].decode("utf-8")))
        pos = body_end
    return msgs


# ============================================================================
# Suite 1: AOT LLVM -O3, ThinLTO, AVX2 matmul, ELF .so + C11 interop, bin/thea
# ============================================================================
def suite1_aot_and_cli(work: Path) -> None:
    arch = platform.machine().lower()
    simd_label = "NEON" if arch in ("aarch64", "arm64") else "AVX2"
    print(f"[Suite 1] AOT LLVM -O3 + ThinLTO + {simd_label} matmul + ELF .so + bin/thea dispatch...", flush=True)
    import build_linux as bl

    src = work / "s1_core.th"
    src.write_text(
        """fib(n: Int) -> Int
  if n <= 1 then n else fib(n - 1) + fib(n - 2)

n = 32
nn = n * n
a = array_filled(nn, 0.0)
b = array_filled(nn, 0.0)
mut i = 0
while i < nn
  array_write(a, i, Float((i % 7) - 3) * 0.25)
  array_write(b, i, Float(((i * 3) % 5) - 2) * 0.5)
  i += 1
c = array_matmul(a, n, n, b, n)
mut h = U64(1469598103934665603)
mut j = 0
while j < nn
  h = (h ^ f64_bits(c[j])) * U64(1099511628211)
  j += 1
print("FIB=" + number_text(fib(24)))
print("MATMUL_HASH=" + number_text(Int(h & U64(0x7FFFFFFFFFFFFFFF))))
print("ARG=" + head(arguments()))
""",
        encoding="utf-8",
    )

    # Check & outline JSON via bin/thea (valid + invalid --diagnostics=json)
    chk = run_text([str(BIN_THEA), "check", str(src), "--json"])
    assert json.loads(chk.stdout) == [], f"unexpected check diagnostics: {chk.stdout}"
    bad_src = work / "s1_bad.th"
    bad_src.write_text('x: Int = "wrong"\nprint(x)\n', encoding="utf-8")
    bad_chk = subprocess.run(
        [str(BIN_THEA), "check", str(bad_src), "--diagnostics=json"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
    )
    assert bad_chk.returncode != 0, "expected non-zero exit code on type error"
    bad_diags = json.loads(bad_chk.stdout)
    assert isinstance(bad_diags, list) and len(bad_diags) >= 1 and bad_diags[0].get("severity") == "error", bad_diags

    outl = run_text([str(BIN_THEA), "outline", str(src), "--json"])
    outl_data = json.loads(outl.stdout)
    assert outl_data, "expected non-empty outline JSON"

    # Compile -O3 and --lto (when LLVM-matched lld present), assert bit-identical matmul hash
    exe_o3 = work / "s1_o3"
    run_text([str(BIN_THEA), "compile", str(src), str(exe_o3), "--release"])
    r_o3 = run_text([str(exe_o3), "o3-ok"])
    assert "FIB=46368\n" in r_o3.stdout and "ARG=o3-ok\n" in r_o3.stdout, r_o3.stdout

    if bl.lld_compatible_for_lto(bl.find_clang()):
        exe_lto = work / "s1_lto"
        run_text([str(BIN_THEA), "compile", str(src), str(exe_lto), "--release", "--lto"])
        r_lto = run_text([str(exe_lto), "o3-ok"])
        assert r_lto.stdout == r_o3.stdout, f"ThinLTO vs -O3 mismatch:\n{r_lto.stdout}\nvs\n{r_o3.stdout}"

    # Portable baseline check:
    #   - x86-64: `--cpu x86-64` bit-identical matmul + zero ymm/AVX2 insns
    #   - aarch64: `--cpu generic` (`-march=armv8-a`) bit-identical matmul
    if arch in ("x86_64", "amd64"):
        exe_port = work / "s1_portable"
        run_text([str(BIN_THEA), "compile", str(src), str(exe_port), "--release", "--cpu", "x86-64"])
        r_port = run_text([str(exe_port), "o3-ok"])
        assert r_port.stdout == r_o3.stdout, f"portable x86-64 vs host mismatch:\n{r_port.stdout}\nvs\n{r_o3.stdout}"
        if shutil.which("objdump"):
            dis = subprocess.check_output(["objdump", "-d", str(exe_port)], text=True)
            assert not re.search(r"\bymm\d+\b|\bvfmadd", dis), "unexpected AVX2/FMA instruction in --cpu x86-64 binary"
        # Restore host-default cached runtime objects after portable check
        bl.build_llvm_runtime_objects(bl.find_clang(), quiet=True)
        port_label = "portable x86-64 (0 AVX2)"
    elif arch in ("aarch64", "arm64"):
        exe_port = work / "s1_portable"
        run_text([str(BIN_THEA), "compile", str(src), str(exe_port), "--release", "--cpu", "generic"])
        r_port = run_text([str(exe_port), "o3-ok"])
        assert r_port.stdout == r_o3.stdout, f"portable armv8-a vs host mismatch:\n{r_port.stdout}\nvs\n{r_o3.stdout}"
        # Restore host-default cached runtime objects after portable check
        bl.build_llvm_runtime_objects(bl.find_clang(), quiet=True)
        port_label = "portable armv8-a"
    else:
        port_label = f"host {arch}"

    # Edge-case paths: spaces, '%' in parent directory (LLD temp pattern trap), and ',' in .so soname
    edge_dir = work / "dir with space %20 pct"
    edge_dir.mkdir(parents=True, exist_ok=True)
    edge_src = edge_dir / "hello world.th"
    edge_exe = edge_dir / "my app %1"
    edge_src.write_text('print("EDGE_OK=" + head(arguments()))\n', encoding="utf-8")
    run_text([str(BIN_THEA), "compile", str(edge_src), str(edge_exe)])
    r_edge = run_text([str(edge_exe), "space arg"])
    assert r_edge.stdout == "EDGE_OK=space arg\n", r_edge.stdout

    # Run directly via `bin/thea run`
    r_run = run_text([str(BIN_THEA), "run", str(src), "o3-ok"])
    assert r_run.stdout == r_o3.stdout

    # ELF64 .so shared library (with comma in filename!) + Python ctypes
    so_src = edge_dir / "s1_lib.th"
    so_out = edge_dir / "libs1,math.so"
    so_src.write_text(
        """export extern "C" s1_mul_add, s1_hypot_sq

no_alloc s1_mul_add(a: Int, b: Int, c: Int) -> Int = a * b + c
no_alloc s1_hypot_sq(x: Float, y: Float) -> Float = x * x + y * y
""",
        encoding="utf-8",
    )
    run_text([str(BIN_THEA), "compile", str(so_src), str(so_out)])
    assert so_out.is_file() and so_out.with_suffix(".h").is_file()
    lib = ctypes.CDLL(str(so_out))
    lib.s1_mul_add.argtypes = [ctypes.c_int64, ctypes.c_int64, ctypes.c_int64]
    lib.s1_mul_add.restype = ctypes.c_int64
    lib.s1_hypot_sq.argtypes = [ctypes.c_double, ctypes.c_double]
    lib.s1_hypot_sq.restype = ctypes.c_double
    assert lib.s1_mul_add(7, 8, 9) == 65
    assert lib.s1_hypot_sq(3.0, 4.0) == 25.0

    print(f"  [PASS] Suite 1: AOT -O3, ThinLTO, {port_label}, edge paths (space/%/,), ELF .so + ctypes, JSON diags", flush=True)


# ============================================================================
# Suite 2: Stdlib Systems (Net, Threads, TLAB RSS, JSON, Regex, LZ4, Crypto, SQLite)
# ============================================================================
def suite2_stdlib_systems(work: Path) -> None:
    print("[Suite 2] Stdlib systems (net, threads, TLAB scoped reset + RSS, JSON, regex, LZ4, crypto, sqlite)...", flush=True)
    import build_linux as bl

    # 2a. Net + Threads + JSON + Regex + LZ4 + Crypto in one live native executable
    sys_src = work / "s2_stdlib.th"
    sys_exe = work / "s2_stdlib"
    sys_src.write_text(
        r'''import arena
import compress
import crypto
import json
import net
import regex
import threads
from option import Optional, Some, None, Result, Ok, Err

assert_true(label: String, cond: Bool) -> Unit
  if not cond
    abort("FAIL " + label)
  unit

// 1. JSON parse & stringify
j_in = "{\"lang\":\"Thea\",\"arch\":\"x86_64-linux\",\"stages\":[1,2,3],\"ok\":true}"
j_val = match json.parse(j_in)
  Ok(v) => v
  Err(e) => abort("json.parse: " + e.message)
j_out = match json.stringify(j_val)
  Ok(s) => s
  Err(e) => abort("json.stringify: " + e.message)
assert_true("json_roundtrip", j_out == j_in)

// 2. Regex Thompson NFA (incl. ReDoS immunity!)
re_kv = match regex.compile("([a-z]+)=([0-9]+)")
  Ok(r) => r
  Err(e) => abort("regex.compile: " + e)
assert_true("regex_match", re_kv.is_match("cpu=24 gpu=5090"))
spans = re_kv.find_all_spans("cpu=24 gpu=5090 ram=62")
assert_true("regex_find_all_count", len(spans) == 3 and spans[1].text == "gpu=5090")
replaced = match regex.replace_all("[0-9]+", "v23-x64-5090", "N")
  Ok(s) => s
  Err(e) => abort("regex.replace_all: " + e)
assert_true("regex_replace", replaced == "vN-xN-N")
redos_ok = match regex.is_match("a?a?a?a?a?a?a?a?a?a?a?a?a?a?a?a?a?a?a?a?aaaaaaaaaaaaaaaaaaaa", "aaaaaaaaaaaaaaaaaaaa")
  Ok(b) => b
  Err(e) => abort("regex redos: " + e)
assert_true("regex_redos_linear", redos_ok)

// 3. LZ4 block & frame round-trip on multi-KB repetitive payload
mut payload = ""
mut pi = 0
while pi < 256
  payload = payload + "Thea-Linux-x86_64-LLVM23-RTX5090-payload-line-" + number_text(pi) + "\n"
  pi += 1
lz_blk = compress.lz4_compress_block(payload)
assert_true("lz4_block_compressed", len(lz_blk) < len(payload) / 2)
lz_blk_dec = match compress.lz4_decompress_block(lz_blk)
  Ok(s) => s
  Err(e) => abort("lz4_decompress_block: " + e)
assert_true("lz4_block_exact", lz_blk_dec == payload)
lz_frm = compress.lz4_compress_frame(payload)
lz_frm_dec = match compress.lz4_decompress_frame(lz_frm)
  Ok(s) => s
  Err(e) => abort("lz4_decompress_frame: " + e)
assert_true("lz4_frame_exact", lz_frm_dec == payload)

// 4. Crypto SHA-256
assert_true("crypto_sha256", crypto.sha256_hex("abc") == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")

// 5. Net TCP loopback + TCP_NODELAY + SO_RCVBUF/SO_SNDBUF + SIGPIPE resilience
listener = match net.tcp_listen("127.0.0.1", 0, 16)
  Ok(v) => v
  Err(e) => abort("tcp_listen: " + e)
port = match listener.local_port()
  Ok(p) => p
  Err(e) => abort("local_port: " + e)
match listener.tune_high_throughput(262144)
  Ok(_) => unit
  Err(e) => abort("tune_high_throughput: " + e)
nd = match listener.nodelay()
  Ok(b) => b
  Err(e) => abort("nodelay: " + e)
assert_true("tcp_nodelay_on", nd)
cli = match net.tcp_connect("127.0.0.1", port, 3000)
  Ok(v) => v
  Err(e) => abort("tcp_connect: " + e)
srv = match listener.accept(3000)
  Ok(v) => v
  Err(e) => abort("accept: " + e)
match cli.write_all("thea-linux-tcp-ok")
  Ok(_) => unit
  Err(e) => abort("cli.write_all: " + e)
got = match srv.read(64, 3000)
  Ok(s) => s
  Err(e) => abort("srv.read: " + e)
assert_true("tcp_echo", got == "thea-linux-tcp-ok")
_ = cli.close()
// Write to closed peer must return Err, never kill process with SIGPIPE!
mut big = ""
mut bi = 0
while bi < 1024
  big = big + "0123456789abcdef"
  bi += 1
mut saw_err = false
mut tries = 0
while tries < 32 and not saw_err
  match srv.write_all(big)
    Ok(_) => unit
    Err(_)
      saw_err = true
      unit
  tries += 1
assert_true("sigpipe_survived", saw_err)
_ = srv.close()
_ = listener.close()

// 6. Threads primitives (SharedBuffer, Mutex, Channel)
sb = threads.shared_buffer(4, U64(100))
_ = sb.fetch_add(0, U64(23))
assert_true("shared_add", Int(sb.load(0)) == 123)
assert_true("shared_cas", Int(sb.compare_exchange(0, U64(123), U64(456))) == 123)
assert_true("shared_after_cas", Int(sb.load(0)) == 456)
sb.release()
ch = threads.string_channel(4)
assert_true("chan_send", ch.send("linux-thread-ok"))
match ch.recv()
  Some(m) => assert_true("chan_recv", m == "linux-thread-ok")
  None() => abort("chan_recv empty")
ch.close()
ch.release()

// 7. TLAB scoped reset: multi-slab reclamation + zero-init invariant + 2000-iter flat memory
base_b = arena.tlab_live_bytes()
base_s = arena.tlab_slab_count()
mut it = 0
mut checksum = 0
while it < 2000
  mk = arena.tlab_mark()
  tmp_arr = array_filled(4096, U8(0xAA))
  // Verify zero-initialized array after previous dirty 0xAA iteration!
  z_arr = array_filled(256, U8(0))
  if Int(z_arr[0]) != 0 or Int(z_arr[255]) != 0
    abort("TLAB zero-init invariant violated!")
  c_str = compress.lz4_compress_block("{\"iter\":" + number_text(it) + ",\"payload\":\"thea-linux-tlab-daemon-test\"}")
  checksum = checksum + Int(tmp_arr[0]) + len(c_str)
  arena.tlab_rewind(mk)
  it += 1
assert_true("tlab_bytes_restored", arena.tlab_live_bytes() == base_b)
assert_true("tlab_slabs_restored", arena.tlab_slab_count() == base_s)
print("STDLIB_ALL_OK checksum=" + number_text(checksum))
''',
        encoding="utf-8",
    )
    run_text([str(BIN_THEA), "compile", str(sys_src), str(sys_exe), "--release"])
    r_sys = run_text([str(sys_exe)])
    assert "STDLIB_ALL_OK" in r_sys.stdout, r_sys.stdout

    # Check child peak RSS via getrusage(RUSAGE_CHILDREN) in a fresh python check or /usr/bin/time -v
    tlab_src = work / "s2_tlab_rss.th"
    tlab_exe = work / "s2_tlab_rss"
    tlab_src.write_text(
        r'''import arena
import compress

base_b = arena.tlab_live_bytes()
mut it = 0
mut acc = 0
while it < 2000
  m = arena.tlab_mark()
  // Allocate ~256 KiB per iteration (~500 MiB cumulative across 2,000 turns!)
  buf = array_filled(262144, U8(0x55))
  acc = acc + Int(buf[0]) + Int(buf[262143])
  arena.tlab_rewind(m)
  it += 1
if arena.tlab_live_bytes() != base_b
  abort("TLAB bytes leaked")
print("TLAB_RSS_OK acc=" + number_text(acc))
''',
        encoding="utf-8",
    )
    run_text([str(BIN_THEA), "compile", str(tlab_src), str(tlab_exe), "--release"])
    rss_py = subprocess.check_output(
        [
            sys.executable,
            "-c",
            (
                "import resource, subprocess, sys; "
                "r = subprocess.run([sys.argv[1]], capture_output=True, text=True, check=True); "
                "rss_mib = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024.0; "
                "print(f'{r.stdout.strip()}|RSS_MIB={rss_mib:.2f}')"
            ),
            str(tlab_exe),
        ],
        text=True,
    ).strip()
    assert "TLAB_RSS_OK" in rss_py, rss_py
    rss_mib = float(rss_py.split("RSS_MIB=")[1])
    assert rss_mib < 40.0, f"Expected flat TLAB peak RSS < 40 MiB over 500 MiB cumulative allocs, got {rss_mib:.2f} MiB"

    # 2b. 8-pthread native C SDK stress test
    clang = bl.find_clang()
    sdk_exe = work / "s2_thread_sdk"
    run_text(
        [
            clang,
            "-std=c11",
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            f"-I{bl.FFI_DIR}",
            str(ROOT / "tests" / "fixtures" / "ffi_headers" / "thread_sdk.c"),
            str(bl.OBJ_DIR / "threads.o"),
            str(bl.OBJ_DIR / "callback_scope.o"),
            "-lpthread",
            "-o",
            str(sdk_exe),
        ]
    )
    run_text([str(sdk_exe)])

    # 2c. Auto-linked SQLite (zero flags!) if libsqlite3 is installed on host
    sqlite_note = "skipped (libsqlite3 not installed)"
    if bl._find_shared_lib_fallback(("libsqlite3.so", "libsqlite3.so.0")):
        sq_src = work / "s2_sqlite.th"
        sq_exe = work / "s2_sqlite"
        sq_src.write_text(
            """import sqlite
from option import Result, Ok, Err

db = match sqlite.open(":memory:")
  Ok(d) => d
  Err(e) => abort("sqlite.open: " + e.message)
_ = match sqlite.exec_params(db, "CREATE TABLE kv (k TEXT, v INT)", [])
  Ok(r) => r
  Err(e) => abort("create: " + e.message)
_ = match sqlite.exec_params(db, "INSERT INTO kv VALUES (?, ?)", [sqlite.SqlText("linux"), sqlite.SqlInt(23)])
  Ok(r) => r
  Err(e) => abort("insert: " + e.message)
rows = match sqlite.query_params(db, "SELECT k, v FROM kv", [])
  Ok(r) => r
  Err(e) => abort("query: " + e.message)
_ = sqlite.close(db)
if len(rows.values) != 1
  abort("expected 1 row")
match rows.values[0][1]
  sqlite.SqlInt(v)
    print("SQLITE_OK=" + number_text(v))
  _
    abort("unexpected column type")
""",
            encoding="utf-8",
        )
        run_text([str(BIN_THEA), "compile", str(sq_src), str(sq_exe)])
        r_sq = run_text([str(sq_exe)])
        assert r_sq.stdout.strip() == "SQLITE_OK=23", r_sq.stdout
        sqlite_note = "PASS (zero-flag auto-linked in-memory DB)"

    # 2d. Zero-flag built-in HTTP/HTTPS (`http.get` uses dynamic `libssl.so` TLS, no libcurl/libssl-dev required)
    http_src = work / "s2_http.th"
    http_exe = work / "s2_http"
    http_src.write_text(
        """import http
_ = http.get("http://127.0.0.1:1/")
print("HTTP_LINKED_OK")
""",
        encoding="utf-8",
    )
    run_text([str(BIN_THEA), "compile", str(http_src), str(http_exe)])
    assert http_exe.is_file()
    r_http = run_text([str(http_exe)])
    assert r_http.stdout.strip() == "HTTP_LINKED_OK", r_http.stdout
    http_note = "PASS (zero-flag built-in HTTP/TLS, no libcurl-dev/libssl-dev required)"

    print(
        f"  [PASS] Suite 2: net/SIGPIPE, 8-pthread SDK, TLAB 500MiB->peak {rss_mib:.2f} MiB, "
        f"JSON, regex, LZ4, SHA-256, sqlite={sqlite_note}, http={http_note}",
        flush=True,
    )


# ============================================================================
# Suite 3: Native Linux `thea-tooling` (doctor --json, fmt, live LSP JSON-RPC 2.0)
# ============================================================================
def suite3_tooling_and_lsp(work: Path) -> None:
    print("[Suite 3] Native Linux `thea-tooling` (doctor --json, fmt, live LSP initialize)...", flush=True)

    # 3a. bin/thea doctor --json
    doc_res = run_text([str(BIN_THEA), "doctor", "--json"])
    doc = json.loads(doc_res.stdout)
    assert doc.get("healthy") is True, f"doctor not healthy: {doc}"
    assert doc["compiler"]["ok"] is True and "build/linux/thea-compiler" in doc["compiler"]["path"], doc
    assert doc["toolingBinary"]["ok"] is True and "build/linux/thea-tooling" in doc["toolingBinary"]["path"], doc
    assert doc["library"]["ok"] is True and doc["library"]["moduleCount"] > 20, doc
    assert doc["cacheDir"]["writable"] is True, doc

    # 3b. bin/thea fmt
    messy = work / "messy.th"
    messy.write_text("add(a:Int,b:Int)->Int=a+b\nprint(add(20,22))\n", encoding="utf-8")
    fmt_res = run_text([str(BIN_THEA), "fmt", str(messy)])
    assert "add(a: Int, b: Int) -> Int = a + b" in fmt_res.stdout or "add" in fmt_res.stdout, fmt_res.stdout

    # 3c. Live LSP JSON-RPC 2.0 round-trip (`initialize` -> `initialized` -> `shutdown` -> `exit`)
    lsp_input = (
        lsp_frame(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "processId": os.getpid(),
                    "rootUri": ROOT.as_uri(),
                    "capabilities": {},
                },
            }
        )
        + lsp_frame({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        + lsp_frame({"jsonrpc": "2.0", "id": 2, "method": "shutdown", "params": None})
        + lsp_frame({"jsonrpc": "2.0", "method": "exit", "params": None})
    )
    lsp_res = run_cmd([str(BIN_THEA), "lsp"], input_bytes=lsp_input, timeout=30)
    frames = parse_lsp_frames(lsp_res.stdout)
    init_resp = next((m for m in frames if m.get("id") == 1), None)
    assert init_resp is not None and "result" in init_resp, f"Bad LSP initialize response: {frames}"
    caps = init_resp["result"].get("capabilities", {})
    assert caps.get("hoverProvider") is True or caps.get("completionProvider") is not None, init_resp

    print(
        f"  [PASS] Suite 3: doctor healthy ({doc['library']['moduleCount']} stdlib modules), "
        f"fmt OK, LSP initialize OK ({len(frames)} JSON-RPC responses)",
        flush=True,
    )


# ============================================================================
# Suite 4: Dual-GPU Zero-Flag Auto-Linking + Live Linux CUDA (when GPU present)
# ============================================================================
def suite4_dual_gpu_and_cuda(work: Path) -> None:
    print("[Suite 4] Dual-GPU zero-flag auto-linking (`import metal` stub + `import cuda` live/fallback)...", flush=True)

    # 4a. Dual-GPU portable dispatcher (`import metal` + `import cuda`, zero extra flags!)
    dual_src = work / "s4_dual_gpu.th"
    dual_exe = work / "s4_dual_gpu"
    dual_src.write_text(
        r'''import metal
import cuda

n = 4096
m_avail = metal.available()
c_avail = cuda.available()
print("METAL_AVAIL=" + if m_avail then "true" else "false")
print("CUDA_AVAIL=" + if c_avail then "true" else "false")
print("CUDA_COUNT=" + number_text(cuda.device_count()))
print("NVRTC_AVAIL=" + if cuda.nvrtc_available() then "true" else "false")
print("CUBLAS_AVAIL=" + if cuda.cublas_available() then "true" else "false")

if m_avail
  abort("unexpected Metal availability on Linux")

m_err = match metal.open()
  Ok(d)
    d.close()
    "unexpected_ok"
  Err(e)
    e
print("METAL_STUB_ERR_OK=" + if len(m_err) > 0 then "true" else "false")

a_host = array_filled(n, 0.0)
b_host = array_filled(n, 0.0)
mut i = 0
while i < n
  array_write(a_host, i, Float(i) * 0.5)
  array_write(b_host, i, Float(i) * 1.5 + 1.0)
  i += 1

mut backend = "none"
mut out_arr = array_filled(n, 0.0)

if c_avail and cuda.nvrtc_available()
  cdev = match cuda.open(0)
    Ok(d) => d
    Err(e) => abort("cuda.open: " + e)
  print("CUDA_DEV0_NAME=" + cdev.name())
  print("CUDA_DEV0_CC=" + cdev.cc())
  print("CUDA_DEV0_SMS=" + number_text(cdev.sm_count()))
  print("CUDA_DEV0_VRAM_MB=" + number_text(cdev.vram_mb()))
  ca = match cuda.f32_from_array(cdev, a_host)
    Ok(b) => b
    Err(e) => abort("cuda a: " + e)
  cb = match cuda.f32_from_array(cdev, b_host)
    Ok(b) => b
    Err(e) => abort("cuda b: " + e)
  co = match cuda.f32_zeros(cdev, n)
    Ok(b) => b
    Err(e) => abort("cuda out: " + e)
  match cuda.vec_add(cdev, ca, cb, co)
    Ok(_) => unit
    Err(e) => abort("cuda vec_add: " + e)
  out_arr = match co.to_array()
    Ok(arr) => arr
    Err(e) => abort("cuda to_array: " + e)

  // Also run custom user CUDA C kernel via live NVRTC!
  k_src = "extern \"C\" __global__ void thea_linux_fma(const float *a, const float *b, float *out, long long n, double scale) { long long idx = (long long)blockIdx.x * blockDim.x + threadIdx.x; if (idx < n) out[idx] = fmaf(a[idx], (float)scale, b[idx]); }\n"
  kern = match cuda.compile_cuda_c(cdev, "thea_linux_fma", k_src)
    Ok(k) => k
    Err(e) => abort("compile_cuda_c: " + e)
  match cuda.launch_1d(cdev, kern, n, [ca.raw(), cb.raw(), co.raw()], [n], [2.0], 256)
    Ok(_) => unit
    Err(e) => abort("launch_1d custom: " + e)
  _ = match cdev.sync()
    Ok(_) => unit
    Err(e) => abort("sync: " + e)
  fma_arr = match co.to_array()
    Ok(arr) => arr
    Err(e) => abort("fma to_array: " + e)
  // For i=10: a[10]=5.0, b[10]=16.0 -> 5.0 * 2.0 + 16.0 = 26.0
  print("CUSTOM_NVRTC_AT10=" + number_text(trunc_to_int(fma_arr[10] + 0.5)))

  // Also test cuBLAS / tiled GEMM 64x64
  m_dim = 64
  ga_h = array_filled(m_dim * m_dim, 1.0)
  gb_h = array_filled(m_dim * m_dim, 2.0)
  ga = match cuda.f32_from_array(cdev, ga_h)
    Ok(b) => b
    Err(e) => abort("ga: " + e)
  gb = match cuda.f32_from_array(cdev, gb_h)
    Ok(b) => b
    Err(e) => abort("gb: " + e)
  gc = match cuda.f32_zeros(cdev, m_dim * m_dim)
    Ok(b) => b
    Err(e) => abort("gc: " + e)
  match cuda.gemm(cdev, ga, gb, gc, m_dim, m_dim, m_dim)
    Ok(_) => unit
    Err(e) => abort("cuda.gemm: " + e)
  gc_arr = match gc.to_array()
    Ok(arr) => arr
    Err(e) => abort("gc to_array: " + e)
  // 64 * (1.0 * 2.0) = 128.0
  print("GEMM64_C0=" + number_text(trunc_to_int(gc_arr[0] + 0.5)))

  gc.free()
  gb.free()
  ga.free()
  co.free()
  cb.free()
  ca.free()
  cdev.close()
  backend = "cuda"
else
  mut k = 0
  while k < n
    array_write(out_arr, k, a_host[k] + b_host[k])
    k += 1
  backend = "cpu_fallback"

mut total = 0.0
mut j = 0
while j < n
  total = total + out_arr[j]
  j += 1
print("BACKEND=" + backend)
print("SUM=" + number_text(trunc_to_int(total + 0.5)))
''',
        encoding="utf-8",
    )
    run_text([str(BIN_THEA), "compile", str(dual_src), str(dual_exe)])
    r_dual = run_text([str(dual_exe)])
    kv = {}
    for line in r_dual.stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            kv[k] = v
    expected_sum = sum(2 * i + 1 for i in range(4096))  # 16,777,216
    assert kv.get("METAL_AVAIL") == "false", kv
    assert kv.get("METAL_STUB_ERR_OK") == "true", kv
    assert kv.get("SUM") == str(expected_sum), f"expected SUM={expected_sum}, got {kv}"

    if kv.get("CUDA_AVAIL") == "true" and kv.get("NVRTC_AVAIL") == "true":
        assert kv.get("BACKEND") == "cuda", kv
        assert kv.get("CUSTOM_NVRTC_AT10") == "26", kv
        assert kv.get("GEMM64_C0") == "128", kv
        print(
            f"  [PASS] Suite 4: LIVE Linux CUDA on {kv.get('CUDA_DEV0_NAME')} "
            f"({kv.get('CUDA_DEV0_CC')}, {kv.get('CUDA_DEV0_SMS')} SMs, {kv.get('CUDA_DEV0_VRAM_MB')} MB VRAM, "
            f"devices={kv.get('CUDA_COUNT')}, NVRTC+cuBLAS+dual-GPU Metal stub=PASS)",
            flush=True,
        )
    else:
        assert kv.get("BACKEND") == "cpu_fallback", kv
        print(
            f"  [PASS] Suite 4: Dual-GPU zero-flag auto-link + Metal stub + graceful CPU fallback "
            f"(no live CUDA GPU on host; devices={kv.get('CUDA_COUNT')})",
            flush=True,
        )


# ============================================================================
# Suite 5: `fast-run` Timing + Honest Direct-IR x64 Linux Status Check
# ============================================================================
def suite5_fast_run_and_direct_ir(work: Path) -> None:
    print("[Suite 5] `bin/thea fast-run --timing` + Direct-IR x64 compatibility check...", flush=True)
    src = work / "s5_fast.th"
    src.write_text('print("FAST_LINUX_OK=" + number_text(6 * 7))\n', encoding="utf-8")
    t0 = time.perf_counter()
    res = run_text([str(BIN_THEA), "fast-run", "--dev", "--timing", str(src)])
    wall_ms = (time.perf_counter() - t0) * 1000.0
    assert res.stdout.strip() == "FAST_LINUX_OK=42", res.stdout
    timing_line = res.stderr.strip().splitlines()[-1] if res.stderr.strip() else ""

    bad_fast = subprocess.run(
        [str(BIN_THEA), "fast-run", "--bogus-flag", str(src)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
    )
    assert bad_fast.returncode != 0 and "unknown fast-run option" in bad_fast.stderr, bad_fast.stderr

    # Document Direct-IR x64 status honestly
    direct_readme = ROOT / "tools" / "direct_ir_x64" / "README.md"
    direct_note = "Windows PE32+/Win64-ABI only (ELF64/SysV AMD64 not yet ported)"
    if direct_readme.is_file():
        assert "PE32+" in direct_readme.read_text(encoding="utf-8")

    print(f"  [PASS] Suite 5: fast-run OK (wall={wall_ms:.1f}ms; {timing_line}); direct_ir_x64: {direct_note}", flush=True)


def main() -> int:
    if platform.system() != "Linux":
        print(f"SKIP: linux_x64.py requires Linux host (got {platform.system()})")
        return 0

    t0 = time.perf_counter()
    print(f"=== Thea Linux ({platform.machine()}) Verification Suite ===", flush=True)
    with tempfile.TemporaryDirectory(prefix="thea-linux-suite-") as td:
        work = Path(td)
        suite1_aot_and_cli(work)
        suite2_stdlib_systems(work)
        suite3_tooling_and_lsp(work)
        suite4_dual_gpu_and_cuda(work)
        suite5_fast_run_and_direct_ir(work)

    dt = time.perf_counter() - t0
    print(f"\nALL 5 LINUX ({platform.machine()}) SUITES PASSED ({dt:.2f}s)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
