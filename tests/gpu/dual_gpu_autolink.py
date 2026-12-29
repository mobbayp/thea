#!/usr/bin/env python3
"""Dual-GPU Toolchain Auto-Linking Suite (`import metal`, `import cuda`, & Dual Dispatchers).

Verifies out-of-the-box zero-flag GPU auto-linking via native `build/mac/thea` (live on Apple
Silicon macOS) and static/cross-compile/unit parity for Windows (`tools/build_windows.py`,
`library/metal/thea_metal_stub.c`):

  1. Pure CPU `.th` program via `thea run` & `compile` (zero Metal framework bloat)
  2. Pure `import metal` live Metal GPU `vec_add` under `MTL_DEBUG_LAYER=1 MTL_SHADER_VALIDATION=1`
     (+ legacy manual `-- library/metal/thea_metal_runtime.m ...` duplicate-symbol safety)
  3. Pure `import cuda` on macOS (`cuda.available() == false`, clean exit 0, zero Metal bloat)
  4. Dual `import metal` + `import cuda` portable dispatcher executing live Metal GPU compute
     via `thea run` & `.dylib` build under Metal validation
  5. `thea_metal_stub.c` 100% symbol-completeness audit (`metal.th` + `thea_metal_runtime.m`),
     `-Wall -Wextra -Werror -pedantic` native + Windows x86_64 COFF compile check, and
     end-to-end link/run of `test_dual_gpu.ll` against `thea_metal_stub.o` + `cuda_bridge.o`
  6. Non-swallowed error propagation in `thea run` + Windows `build_windows.py`
     `py_compile` & GPU linker-resolution unit checks
"""

from __future__ import annotations

import json
import os
import platform
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
TOOLS_DIR = ROOT / "tools"
THEA_BIN = ROOT / "build" / "mac" / "thea"
METAL_TH = ROOT / "library" / "metal" / "metal.th"
METAL_RT_M = ROOT / "library" / "metal" / "thea_metal_runtime.m"
METAL_STUB_C = ROOT / "library" / "metal" / "thea_metal_stub.c"
CUDA_BRIDGE_C = ROOT / "src" / "bridge" / "ffi" / "cuda_bridge.c"

if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

PURE_CPU_SRC = """sum_sq(n: Int) -> Int
  mut acc = 0
  mut i = 1
  while i <= n
    acc = acc + i * i
    i = i + 1
  acc

print("CPU_OK=" + number_text(sum_sq(100)))
print("LIT=@thea_metal_foo @thea_cuda_bar @MTLCreateSystemDefaultDevice")
"""

PURE_METAL_SRC = """import metal

n = 4096
print("METAL_AVAIL=" + if metal.available() then "true" else "false")
if not metal.available()
  abort("expected Metal GPU on Apple Silicon")

dev = match metal.open()
  Ok(d) => d
  Err(e) => abort("metal.open failed: " + e)

a_host = array_filled(n, 0.0)
b_host = array_filled(n, 0.0)
mut i = 0
while i < n
  array_write(a_host, i, Float(i) * 0.5)
  array_write(b_host, i, Float(i) * 1.5 + 1.0)
  i = i + 1

ma = match metal.f32_from_array(dev, a_host)
  Ok(b) => b
  Err(e) => abort("f32_from_array a: " + e)
mb = match metal.f32_from_array(dev, b_host)
  Ok(b) => b
  Err(e) => abort("f32_from_array b: " + e)
mo = match metal.f32_zeros(dev, n)
  Ok(b) => b
  Err(e) => abort("f32_zeros out: " + e)

match metal.vec_add(dev, ma, mb, mo)
  Ok(_) => unit
  Err(e) => abort("metal.vec_add: " + e)

res = mo.to_array()
mut total = 0.0
mut j = 0
while j < n
  total = total + res[j]
  j = j + 1

mo.free()
mb.free()
ma.free()
dname = dev.name()
dev.close()

print("DEVICE_NONEMPTY=" + if len(dname) > 0 then "true" else "false")
print("SUM=" + number_text(trunc_to_int(total + 0.5)))
"""

PURE_CUDA_SRC = """import cuda

avail = cuda.available()
print("CUDA_AVAIL=" + if avail then "true" else "false")
if avail
  abort("unexpected CUDA device on macOS")

open_msg = match cuda.open(0)
  Ok(d)
    d.close()
    "unexpected_ok"
  Err(e)
    e

print("CUDA_OPEN_ERR_NONEMPTY=" + if len(open_msg) > 0 then "true" else "false")
print("PURE_CUDA_MAC_OK=true")
"""

DUAL_DISPATCH_SRC = """import metal
import cuda

n = 4096
m_avail = metal.available()
c_avail = cuda.available()
print("METAL_AVAIL=" + if m_avail then "true" else "false")
print("CUDA_AVAIL=" + if c_avail then "true" else "false")

a_host = array_filled(n, 0.0)
b_host = array_filled(n, 0.0)
mut i = 0
while i < n
  array_write(a_host, i, Float(i) * 0.5)
  array_write(b_host, i, Float(i) * 1.5 + 1.0)
  i = i + 1

mut backend = "none"
mut out_arr = array_filled(n, 0.0)

if m_avail
  dev = match metal.open()
    Ok(d) => d
    Err(e) => abort("metal.open: " + e)
  ma = match metal.f32_from_array(dev, a_host)
    Ok(b) => b
    Err(e) => abort("metal a: " + e)
  mb = match metal.f32_from_array(dev, b_host)
    Ok(b) => b
    Err(e) => abort("metal b: " + e)
  mo = match metal.f32_zeros(dev, n)
    Ok(b) => b
    Err(e) => abort("metal out: " + e)
  match metal.vec_add(dev, ma, mb, mo)
    Ok(_) => unit
    Err(e) => abort("metal vec_add: " + e)
  out_arr = mo.to_array()
  mo.free()
  mb.free()
  ma.free()
  dev.close()
  backend = "metal"
elif c_avail
  cdev = match cuda.open(0)
    Ok(d) => d
    Err(e) => abort("cuda.open: " + e)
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
  co.free()
  cb.free()
  ca.free()
  cdev.close()
  backend = "cuda"
else
  m_err = match metal.open()
    Ok(d)
      d.close()
      "unexpected_ok"
    Err(e)
      e
  print("METAL_OPEN_ERR=" + m_err)
  mut k = 0
  while k < n
    array_write(out_arr, k, a_host[k] + b_host[k])
    k = k + 1
  backend = "cpu_fallback"

mut total = 0.0
mut j = 0
while j < n
  total = total + out_arr[j]
  j = j + 1

print("BACKEND=" + backend)
print("SUM=" + number_text(trunc_to_int(total + 0.5)))
"""

DUAL_DYLIB_SRC = """import metal
import cuda

export extern "C" thea_dual_probe

thea_dual_probe() -> Int
  mut mask = 0
  if metal.available()
    mask = mask + 1
  if cuda.available()
    mask = mask + 2
  mask
"""


def metal_val_env() -> dict[str, str]:
    env = os.environ.copy()
    env["MTL_DEBUG_LAYER"] = "1"
    env["MTL_SHADER_VALIDATION"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def check_no_metal_validation_errors(stderr_text: str, label: str) -> None:
    bad = (
        "failed assertion",
        "Validation Error",
        "Execution of the command buffer was aborted",
        "FATAL Metal",
    )
    low = stderr_text.lower()
    for pat in bad:
        if pat.lower() in low:
            raise AssertionError(f"[{label}] Metal validation error ({pat!r}):\n{stderr_text}")


def run_cmd(
    cmd: list[str], *, env: dict[str, str] | None = None, check: bool = True
) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(cmd, cwd=str(ROOT), env=env, capture_output=True, text=True)
    if check and res.returncode != 0:
        raise AssertionError(
            f"Command failed (rc={res.returncode}): {' '.join(cmd)}\n"
            f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        )
    return res


def otool_libs(binary: Path) -> str:
    return run_cmd(["otool", "-L", str(binary)]).stdout


def exported_text_symbols(obj_path: Path, prefix: str) -> set[str]:
    out = run_cmd(["nm", "-g", "--defined-only", str(obj_path)]).stdout
    syms: set[str] = set()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[1] == "T":
            sym = parts[2].lstrip("_")
            if sym.startswith(prefix):
                syms.add(sym)
    return syms


def main() -> int:
    if platform.system() != "Darwin":
        print("SKIP: dual_gpu_autolink.py live macOS Metal checks require Darwin", flush=True)
        return 0

    import build_macos
    import build_windows

    clang = build_macos.find_clang()
    t0 = time.perf_counter()
    passed = 0
    total_cases = 6

    print("=== Dual-GPU Toolchain Auto-Linking Suite (Apple Silicon macOS + Windows Static/COFF) ===", flush=True)
    print(f"  Clang: {clang}", flush=True)

    with tempfile.TemporaryDirectory(prefix="thea-dual-gpu-autolink-") as td:
        work = Path(td)
        env = metal_val_env()

        # --- Case 1: Pure CPU `.th` via `thea run` & `compile` (zero Metal bloat) ---
        t_c = time.perf_counter()
        cpu_th = work / "pure_cpu.th"
        cpu_exe = work / "pure_cpu"
        cpu_th.write_text(PURE_CPU_SRC, encoding="utf-8")
        r_cpu = run_cmd([str(THEA_BIN), "run", str(cpu_th)], env=env)
        expected_cpu = "CPU_OK=338350\nLIT=@thea_metal_foo @thea_cuda_bar @MTLCreateSystemDefaultDevice\n"
        assert r_cpu.stdout == expected_cpu, f"Case 1 stdout mismatch: {r_cpu.stdout!r}"
        run_cmd([str(THEA_BIN), "compile", str(cpu_th), str(cpu_exe)], env=env)
        libs_cpu = otool_libs(cpu_exe)
        assert "Metal.framework" not in libs_cpu, f"Pure CPU binary unexpectedly linked Metal:\n{libs_cpu}"
        assert "Foundation.framework" not in libs_cpu, f"Pure CPU binary unexpectedly linked Foundation:\n{libs_cpu}"
        passed += 1
        print(f"  [PASS 1/{total_cases}] pure_cpu (incl. @thea_metal_/@thea_cuda_ string literals; zero Metal/Foundation linkage; {time.perf_counter()-t_c:.2f}s)", flush=True)

        # --- Case 2: Pure `import metal` live Metal GPU compute + legacy manual flag compatibility ---
        t_c = time.perf_counter()
        mtl_th = work / "pure_metal.th"
        mtl_exe = work / "pure_metal"
        mtl_legacy_exe = work / "pure_metal_legacy"
        mtl_th.write_text(PURE_METAL_SRC, encoding="utf-8")
        r_mtl = run_cmd([str(THEA_BIN), "run", str(mtl_th)], env=env)
        check_no_metal_validation_errors(r_mtl.stderr, "case_2_pure_metal_run")
        assert r_mtl.stdout == "METAL_AVAIL=true\nDEVICE_NONEMPTY=true\nSUM=16777216\n", (
            f"Case 2 stdout mismatch: {r_mtl.stdout!r}\nSTDERR:\n{r_mtl.stderr}"
        )
        run_cmd([str(THEA_BIN), "compile", str(mtl_th), str(mtl_exe)], env=env)
        libs_mtl = otool_libs(mtl_exe)
        assert "Metal.framework" in libs_mtl and "Foundation.framework" in libs_mtl, (
            f"Metal binary missing frameworks:\n{libs_mtl}"
        )
        r_mtl_exe = run_cmd([str(mtl_exe)], env=env)
        check_no_metal_validation_errors(r_mtl_exe.stderr, "case_2_pure_metal_exe")
        assert r_mtl_exe.stdout == r_mtl.stdout
        # Backward compatibility: explicit legacy `-- -fobjc-arc library/metal/thea_metal_runtime.m ...` must not cause duplicate symbols!
        run_cmd(
            [
                str(THEA_BIN),
                "compile",
                str(mtl_th),
                str(mtl_legacy_exe),
                "--",
                "-fobjc-arc",
                str(METAL_RT_M),
                "-framework",
                "Metal",
                "-framework",
                "Foundation",
            ],
            env=env,
        )
        r_mtl_leg = run_cmd([str(mtl_legacy_exe)], env=env)
        assert r_mtl_leg.stdout == r_mtl.stdout
        passed += 1
        print(f"  [PASS 2/{total_cases}] pure_metal (live Metal GPU vec_add N=4096, MTL_DEBUG_LAYER=1 clean, legacy compat OK; {time.perf_counter()-t_c:.2f}s)", flush=True)

        # --- Case 3: Pure `import cuda` on macOS (`cuda.available() == false`, zero Metal bloat) ---
        t_c = time.perf_counter()
        cuda_th = work / "pure_cuda.th"
        cuda_exe = work / "pure_cuda"
        cuda_th.write_text(PURE_CUDA_SRC, encoding="utf-8")
        r_cuda = run_cmd([str(THEA_BIN), "run", str(cuda_th)], env=env)
        assert r_cuda.stdout == "CUDA_AVAIL=false\nCUDA_OPEN_ERR_NONEMPTY=true\nPURE_CUDA_MAC_OK=true\n", (
            f"Case 3 stdout mismatch: {r_cuda.stdout!r}\nSTDERR:\n{r_cuda.stderr}"
        )
        run_cmd([str(THEA_BIN), "compile", str(cuda_th), str(cuda_exe)], env=env)
        libs_cuda = otool_libs(cuda_exe)
        assert "Metal.framework" not in libs_cuda, f"Pure CUDA macOS binary unexpectedly linked Metal:\n{libs_cuda}"
        passed += 1
        print(f"  [PASS 3/{total_cases}] pure_cuda_on_macos (cuda.available()==false, clean exit 0, zero Metal linkage; {time.perf_counter()-t_c:.2f}s)", flush=True)

        # --- Case 4: Dual `import metal` + `import cuda` portable dispatcher on macOS + `.dylib` ---
        t_c = time.perf_counter()
        dual_th = work / "test_dual_gpu.th"
        dual_dylib_th = work / "test_dual_dylib.th"
        dual_dylib = work / "libdual_probe.dylib"
        dual_th.write_text(DUAL_DISPATCH_SRC, encoding="utf-8")
        r_dual = run_cmd([str(THEA_BIN), "run", str(dual_th)], env=env)
        check_no_metal_validation_errors(r_dual.stderr, "case_4_dual_dispatch")
        assert r_dual.stdout == "METAL_AVAIL=true\nCUDA_AVAIL=false\nBACKEND=metal\nSUM=16777216\n", (
            f"Case 4 stdout mismatch: {r_dual.stdout!r}\nSTDERR:\n{r_dual.stderr}"
        )
        # Verify `.dylib` auto-linking with dual imports too!
        dual_dylib_th.write_text(DUAL_DYLIB_SRC, encoding="utf-8")
        run_cmd([str(THEA_BIN), "compile", str(dual_dylib_th), str(dual_dylib)], env=env)
        libs_dylib = otool_libs(dual_dylib)
        assert "Metal.framework" in libs_dylib, f"Dual GPU dylib missing Metal.framework:\n{libs_dylib}"
        import ctypes
        dl = ctypes.CDLL(str(dual_dylib))
        dl.thea_dual_probe.restype = ctypes.c_int64
        mask = dl.thea_dual_probe()
        assert mask == 1, f"Expected dual dylib probe mask=1 (Metal=1, CUDA=0), got {mask}"
        passed += 1
        print(f"  [PASS 4/{total_cases}] dual_metal_cuda_dispatcher (Metal GPU vec_add + .dylib auto-link mask=1, MTL_DEBUG_LAYER=1 clean; {time.perf_counter()-t_c:.2f}s)", flush=True)

        # --- Case 5: `thea_metal_stub.c` symbol completeness + Windows COFF + stub-linked dual-GPU run ---
        t_c = time.perf_counter()
        stub_o = work / "thea_metal_stub.o"
        real_o = build_macos.build_metal_runtime_object(clang, cpu="native", quiet=True)
        cuda_o = build_macos.build_cuda_bridge_object(clang, cpu="native", quiet=True)
        win_stub_obj = work / "thea_metal_stub_win.obj"

        run_cmd(
            [clang, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", "-pedantic", "-c", str(METAL_STUB_C), "-o", str(stub_o)],
            env=env,
        )
        # Cross-compile check for Windows x86_64 COFF `.obj` with zero warnings!
        run_cmd(
            [
                clang,
                "--target=x86_64-pc-windows-msvc",
                "-ffreestanding",
                "-std=c11",
                "-O2",
                "-Wall",
                "-Wextra",
                "-Werror",
                "-pedantic",
                "-c",
                str(METAL_STUB_C),
                "-o",
                str(win_stub_obj),
            ],
            env=env,
        )

        th_syms = set(re.findall(r'c_call_[a-z0-9_]+\(\s*"(thea_metal_[A-Za-z0-9_]+)"', METAL_TH.read_text(encoding="utf-8")))
        real_syms = exported_text_symbols(real_o, "thea_metal_")
        stub_syms = exported_text_symbols(stub_o, "thea_metal_")

        missing_from_stub_vs_th = sorted(th_syms - stub_syms)
        missing_from_stub_vs_rt = sorted(real_syms - stub_syms)
        assert not missing_from_stub_vs_th, f"Stub missing metal.th symbols: {missing_from_stub_vs_th}"
        assert not missing_from_stub_vs_rt, f"Stub missing thea_metal_runtime.m symbols: {missing_from_stub_vs_rt}"
        assert stub_syms == real_syms, f"Stub/runtime mismatch: extra={sorted(stub_syms - real_syms)}"

        # Emit test_dual_gpu.ll and link against thea_metal_stub.o + cuda_bridge.o (ZERO Metal framework!)
        dual_ll = work / "test_dual_gpu.ll"
        run_cmd([str(THEA_BIN), "compile", str(dual_th), str(dual_ll)], env=env)
        ll_bytes = dual_ll.read_bytes()
        assert b"@thea_metal_" in ll_bytes and b"@thea_cuda_" in ll_bytes, "Dual IR missing @thea_metal_ or @thea_cuda_"

        rt_objs = build_macos.build_llvm_runtime_objects(clang, cpu="native", quiet=True)
        stub_exe = work / "test_dual_gpu_stub"
        build_macos.compile_llvm_executable(
            clang,
            dual_ll,
            stub_exe,
            rt_objs,
            extra_linker_flags=[str(stub_o), str(cuda_o)],
            quiet=True,
        )
        libs_stub = otool_libs(stub_exe)
        assert "Metal.framework" not in libs_stub, f"Stub-linked binary unexpectedly linked Metal:\n{libs_stub}"
        r_stub = run_cmd([str(stub_exe)], env=env)
        expected_stub_out = (
            "METAL_AVAIL=false\n"
            "CUDA_AVAIL=false\n"
            "METAL_OPEN_ERR=Metal is only available on Apple Silicon / macOS\n"
            "BACKEND=cpu_fallback\n"
            "SUM=16777216\n"
        )
        assert r_stub.stdout == expected_stub_out, f"Stub-linked dual-GPU output mismatch:\n{r_stub.stdout!r}"
        passed += 1
        print(
            f"  [PASS 5/{total_cases}] metal_stub_completeness_and_cross_link "
            f"({len(stub_syms)}/{len(real_syms)} nm symbols, {len(th_syms)}/{len(th_syms)} metal.th syms, "
            f"Win x64 COFF OK, stub dual-GPU fallback OK; {time.perf_counter()-t_c:.2f}s)",
            flush=True,
        )

        # --- Case 6: Non-swallowed errors in `thea run` + Windows py_compile & autolink unit tests ---
        t_c = time.perf_counter()
        # 6a. Compile error must exit non-zero with clear output
        bad_th = work / "broken_syntax.th"
        bad_th.write_text("x: Int = \"not_an_int\"\nprint(x)\n", encoding="utf-8")
        r_bad = run_cmd([str(THEA_BIN), "run", str(bad_th)], env=env, check=False)
        assert r_bad.returncode != 0, "Expected non-zero exit for type error in thea run"
        assert (r_bad.stderr.strip() or r_bad.stdout.strip()), "Expected diagnostic text on compile failure"

        # 6b. Missing file in text mode & --diagnostics=json mode (must emit valid TH101 JSON!)
        missing_path = work / "does_not_exist.th"
        r_miss = run_cmd([str(THEA_BIN), "run", str(missing_path)], env=env, check=False)
        assert r_miss.returncode != 0 and ("open" in r_miss.stderr.lower() or "not found" in r_miss.stderr.lower()), (
            f"Expected clear missing-file error: rc={r_miss.returncode}, stderr={r_miss.stderr!r}"
        )
        r_miss_json = run_cmd(
            [str(THEA_BIN), "run", "--diagnostics=json", str(missing_path)],
            env=env,
            check=False,
        )
        assert r_miss_json.returncode != 0, "Expected non-zero exit for missing file under --diagnostics=json"
        miss_diags = json.loads(r_miss_json.stdout)
        assert isinstance(miss_diags, list) and len(miss_diags) >= 1 and miss_diags[0].get("code") in ("TH101", "TH400"), (
            f"Expected valid JSON diagnostic for missing file, got: {miss_diags!r}"
        )
        r_unk_json = run_cmd(
            [str(THEA_BIN), "run", "--diagnostics=json", "--bogus-flag", str(cpu_th)],
            env=env,
            check=False,
        )
        assert r_unk_json.returncode != 0, "Expected non-zero exit for unknown run flag under --diagnostics=json"
        unk_diags = json.loads(r_unk_json.stdout)
        assert isinstance(unk_diags, list) and len(unk_diags) == 1 and unk_diags[0].get("code") == "TH400", (
            f"Expected TH400 JSON diagnostic for unknown run option, got: {unk_diags!r}"
        )

        # 6c. Runtime abort must exit non-zero with clear stderr
        abort_th = work / "runtime_abort.th"
        abort_th.write_text('abort("intentional_autolink_abort")\n', encoding="utf-8")
        r_ab = run_cmd([str(THEA_BIN), "run", str(abort_th)], env=env, check=False)
        assert r_ab.returncode != 0 and "intentional_autolink_abort" in r_ab.stderr, (
            f"Expected non-zero exit + abort message: rc={r_ab.returncode}, stderr={r_ab.stderr!r}"
        )

        # 6d. Python syntax check across macOS + Windows build scripts
        run_cmd(
            [
                sys.executable,
                "-m",
                "py_compile",
                str(TOOLS_DIR / "build_macos.py"),
                str(TOOLS_DIR / "build_windows.py"),
            ],
            env=env,
        )

        # 6e. Exact declare-regex, quoted-symbol, stem-matching & symlink-hash unit checks (macOS + Windows)
        ll_cpu = work / "u_cpu.ll"
        ll_lit = work / "u_lit.ll"
        ll_mtl = work / "u_mtl.ll"
        ll_mtl_quoted = work / "u_mtl_quoted.ll"
        ll_cuda = work / "u_cuda.ll"
        ll_cuda_quoted = work / "u_cuda_quoted.ll"
        ll_both = work / "u_both.ll"
        ll_cpu.write_text("define i32 @main() { ret i32 0 }\n", encoding="utf-8")
        ll_lit.write_text(
            '@s = private constant [54 x i8] c"@thea_metal_foo @thea_cuda_bar @MTLCreateSystemDefault\\00"\n'
            "define i32 @main() { ret i32 0 }\n",
            encoding="utf-8",
        )
        ll_mtl.write_text("declare i32 @thea_metal_available()\n", encoding="utf-8")
        ll_mtl_quoted.write_text('declare i32 @"thea_metal_available"()\n', encoding="utf-8")
        ll_cuda.write_text("declare i32 @thea_cuda_available()\n", encoding="utf-8")
        ll_cuda_quoted.write_text('declare i32 @"thea_cuda_available"()\n', encoding="utf-8")
        ll_both.write_text("declare i32 @thea_metal_available()\ndeclare i32 @thea_cuda_available()\n", encoding="utf-8")

        assert build_macos.detect_gpu_ir_deps(ll_lit) == (False, False, False)
        assert build_macos.detect_gpu_ir_deps(ll_mtl_quoted) == (True, False, False)
        assert build_macos.detect_gpu_ir_deps(ll_cuda_quoted) == (False, False, True)
        assert build_windows.detect_gpu_ir_deps(ll_lit) == (False, False)
        assert build_windows.detect_gpu_ir_deps(ll_mtl_quoted) == (True, False)
        assert build_windows.detect_gpu_ir_deps(ll_cuda_quoted) == (False, True)

        fake_stub = Path("build/win/obj/thea_metal_stub.obj")
        fake_cuda = Path("build/win/obj/cuda_bridge.obj")
        with (
            mock.patch.object(build_windows, "build_metal_stub_object", return_value=fake_stub) as m_stub,
            mock.patch.object(build_windows, "build_cuda_bridge_object", return_value=fake_cuda) as m_cuda,
        ):
            assert build_windows.resolve_gpu_linker_flags("clang", ll_cpu, llvm_runtime_objs=[fake_cuda]) == []
            assert build_windows.resolve_gpu_linker_flags("clang", ll_lit, llvm_runtime_objs=[fake_cuda]) == []
            assert m_stub.call_count == 0 and m_cuda.call_count == 0

            assert build_windows.resolve_gpu_linker_flags("clang", ll_mtl, llvm_runtime_objs=[fake_cuda]) == [str(fake_stub)]
            assert build_windows.resolve_gpu_linker_flags("clang", ll_mtl_quoted, llvm_runtime_objs=[fake_cuda]) == [str(fake_stub)]
            # Flag containing substring must NOT suppress stub; case-insensitive Windows .OBJ path MUST suppress duplicate.
            assert build_windows.resolve_gpu_linker_flags(
                "clang", ll_mtl, llvm_runtime_objs=[fake_cuda], existing_linker_flags=["-L/tmp/thea_metal_stub_dir"]
            ) == [str(fake_stub)]
            assert build_windows.resolve_gpu_linker_flags(
                "clang", ll_mtl, llvm_runtime_objs=[fake_cuda], existing_linker_flags=[r"C:\tmp\THEA_METAL_STUB.OBJ"]
            ) == []
            assert build_windows.resolve_gpu_linker_flags("clang", ll_cuda, llvm_runtime_objs=[fake_cuda]) == []
            assert build_windows.resolve_gpu_linker_flags("clang", ll_cuda, llvm_runtime_objs=[]) == [str(fake_cuda)]
            assert build_windows.resolve_gpu_linker_flags("clang", ll_both, llvm_runtime_objs=[fake_cuda]) == [str(fake_stub)]
            assert build_windows.resolve_gpu_linker_flags("clang", ll_both, llvm_runtime_objs=[]) == [str(fake_stub), str(fake_cuda)]

        # Symlink-resolved compiler path in `_content_hash_key` invalidates cache across Homebrew upgrades!
        cc_a = work / "clang_v1"
        cc_b = work / "clang_v2"
        cc_link = work / "clang_symlink"
        cc_a.write_text("v1", encoding="utf-8")
        cc_b.write_text("v2", encoding="utf-8")
        cc_link.symlink_to(cc_a)
        k1 = build_macos._content_hash_key(str(cc_link), ["-O3"], METAL_STUB_C, [])
        cc_link.unlink()
        cc_link.symlink_to(cc_b)
        k2 = build_macos._content_hash_key(str(cc_link), ["-O3"], METAL_STUB_C, [])
        assert k1 != k2, "Expected _content_hash_key to change when clang symlink target upgrades"

        passed += 1
        print(f"  [PASS 6/{total_cases}] error_propagation_json_and_win_static_checks (TH101/TH400 JSON + declare-regex + stem/symlink + py_compile; {time.perf_counter()-t_c:.2f}s)", flush=True)

    dt = time.perf_counter() - t0
    print(f"\nALL DUAL-GPU AUTO-LINKING CHECKS PASSED: {passed}/{total_cases} ({dt:.2f}s)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
