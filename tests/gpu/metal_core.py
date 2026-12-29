#!/usr/bin/env python3
"""Core GPU Library & Runtime Suite (Apple Silicon Metal Live + CUDA Dual-Target Static + C11 Strict).

Verifies all hardening and zero-alloc smoothness upgrades across:
  - `library/metal/metal.th` + `library/metal/thea_metal_runtime.m` (LIVE on Apple Silicon!)
  - `library/cuda/cuda.th` + `src/bridge/ffi/cuda_bridge.c` (Dual-target LLVM compile + C11 -Werror!)

Suites:
  Suite 1 - Built-in Metal Compute Ops Accuracy vs CPU FP64 Golden Reference:
    vec_add, saxpy, scale, reduce_sum, dot, softmax (wide + narrow WAR-race stress + extreme negatives),
    rmsnorm, tiled_gemm & gemm alias (8 KiB aliased-As simdgroup MMA, non-multiple-of-32 37x41x53),
    unpack_4bit / dequant_4bit / dequant_unpack (group_size=32, 12, and small group_size=4!).
  Suite 2 - General Zero-Alloc Fixed-Arity Launchers & Core Parity Helpers:
    dispatch_4b/6b/8b_4i_2f, launch_4b/6b/8b_4i_2f, batch_encode_4b/6b/8b_4i_2f,
    launch_1d_1buf/2buf/3buf_1i, compile_kernel_fast, cached compile_kernel+free reuse,
    zeros, from_f32_array, to_f32_array, fill_zero, zero_buffer, copy_d2d,
    copy_buffer (overlapping forward & backward self-copy via memmove!),
    read_f32, write_f32, CommandBatch, device_info, vram_info, vram_used_bytes.
  Suite 3 - 500-Iteration Hot Dispatch Zero-Alloc & Zero-Leak Proof + Timings:
    Verifies literal `heap_alloc_count() == 0`, `vram_delta == 0`, `batch_depth == 0`
    over 500 iterations of ALL built-in ops (3,500 dispatches) AND 500 iterations
    of ALL general fixed-arity launchers (3,500 dispatches)!
  Suite 4 - Error-Path, Overflow, Bounds & Cross-Device Hardening (`leak_bytes == 0`):
    Negative/overflow buffer sizes, overflowing matrix shapes, bad eps/NaN, bad group_size,
    read/write/copy OOB, batch_encode_* outside batch, invalid grid/block/shared_bytes,
    and cross-device buffer & kernel ownership checks!
  Suite 5 - CUDA Dual-Target LLVM Compile, C11/Obj-C -Werror, API Parity & 5-Guard Audit:
    Compiles full pure-Thea CUDA test exercising every new & existing `cuda.th` API for BOTH
    `aarch64-apple-darwin` AND `x86_64-pc-windows-msvc`, compiles `cuda_bridge.c` and
    `thea_metal_runtime.m` under `-Wall -Wextra -Werror`, checks API symmetry, C FFI arity,
    and static 5-guard invariants (`0` import gpu, `0` export, `0` ? after defer, `0` mem_none,
    static Metal TG SRAM <= 16 KiB).
"""
from __future__ import annotations

import argparse
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def find_clang() -> str:
    env_cc = os.environ.get("THEA_MAC_CC")
    if env_cc and Path(env_cc).is_file():
        return env_cc
    hb = Path("/opt/homebrew/opt/llvm/bin/clang")
    if hb.is_file():
        return str(hb)
    found = shutil.which("clang")
    if found:
        return found
    raise RuntimeError("clang not found on macOS")


def find_compiler() -> Path:
    env_bin = os.environ.get("THEA_COMPILER")
    if env_bin and Path(env_bin).is_file():
        return Path(env_bin)
    for cand in [
        ROOT / "build" / "mac" / "thea-compiler",
        ROOT / "build" / "macos" / "thea-compiler",
    ]:
        if cand.is_file():
            return cand
    raise FileNotFoundError(f"thea-compiler binary not found under {ROOT / 'build'}")


def run_cmd(
    cmd: list[str],
    *,
    cwd: Path = ROOT,
    timeout: int = 240,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout, env=env)
    if res.returncode != 0:
        raise AssertionError(
            f"Command failed (rc={res.returncode}): {' '.join(cmd)}\n"
            f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        )
    return res


METAL_TEST_SRC = r'''import metal
import os
from option import Result, Ok, Err

exp_f64(x: Float) -> Float = c_call_f64("exp", "d", x)
sqrt_f64(x: Float) -> Float = c_call_f64("sqrt", "d", x)

must_ok[T](r: Result[T, String]) -> T
  match r
    Ok(v)
      v
    Err(e)
      abort("Metal error: " + e)

assert_true(cond: Bool, msg: String) -> Unit
  if not cond
    abort("ASSERT FAILED: " + msg)
  unit

assert_err[T](r: Result[T, String], label: String) -> Unit
  match r
    Ok(_)
      abort("EXPECTED ERR BUT GOT OK: " + label)
    Err(_)
      unit

abs_f(x: Float) -> Float
  if x < 0.0 then -x else x

max_f(a: Float, b: Float) -> Float
  if a > b then a else b

MSL_HDR = "#include <metal_stdlib>\nusing namespace metal;\nstruct TheaMetalParams { long ints[32]; float floats[32]; ulong int_count; ulong float_count; ulong buf_lens[16]; };\n"

// 4-buffer kernel: out[i] = f0*a[i] + f1*b[i] + c[i] + float(i0 + i1 + i2 + i3) + float(p.buf_lens[0]) * 1e-4f
MSL_TEST_4B = MSL_HDR + "kernel void k_test_4b(device const float *a [[buffer(0)]], device const float *b [[buffer(1)]], device const float *c [[buffer(2)]], device float *out [[buffer(3)]], constant TheaMetalParams &p [[buffer(16)]], uint gid [[thread_position_in_grid]]) {\n  long n = p.ints[0];\n  if ((long)gid < n) {\n    float bias = float(p.ints[1] + p.ints[2] + p.ints[3]) + float(p.buf_lens[0]) * 0.0001f;\n    out[gid] = p.floats[0] * a[gid] + p.floats[1] * b[gid] + c[gid] + bias;\n  }\n}\n"

// 6-buffer kernel: out[i] = f0*(a+b+c) + f1*(d+e) + float(i1 - i2 + i3)
MSL_TEST_6B = MSL_HDR + "kernel void k_test_6b(device const float *a [[buffer(0)]], device const float *b [[buffer(1)]], device const float *c [[buffer(2)]], device const float *d [[buffer(3)]], device const float *e [[buffer(4)]], device float *out [[buffer(5)]], constant TheaMetalParams &p [[buffer(16)]], uint gid [[thread_position_in_grid]]) {\n  long n = p.ints[0];\n  if ((long)gid < n) {\n    out[gid] = p.floats[0] * (a[gid] + b[gid] + c[gid]) + p.floats[1] * (d[gid] + e[gid]) + float(p.ints[1] - p.ints[2] + p.ints[3]);\n  }\n}\n"

// 8-buffer kernel: out[i] = f0*(b0+b1+b2+b3) + f1*(b4+b5+b6) + float(i1 + i2 + i3)
MSL_TEST_8B = MSL_HDR + "kernel void k_test_8b(device const float *b0 [[buffer(0)]], device const float *b1 [[buffer(1)]], device const float *b2 [[buffer(2)]], device const float *b3 [[buffer(3)]], device const float *b4 [[buffer(4)]], device const float *b5 [[buffer(5)]], device const float *b6 [[buffer(6)]], device float *out [[buffer(7)]], constant TheaMetalParams &p [[buffer(16)]], uint gid [[thread_position_in_grid]]) {\n  long n = p.ints[0];\n  if ((long)gid < n) {\n    out[gid] = p.floats[0] * (b0[gid] + b1[gid] + b2[gid] + b3[gid]) + p.floats[1] * (b4[gid] + b5[gid] + b6[gid]) + float(p.ints[1] + p.ints[2] + p.ints[3]);\n  }\n}\n"

// 3-buf 1D kernel for launch_1d_3buf_1i
MSL_TEST_3B_1D = MSL_HDR + "kernel void k_test_3b_1d(device const float *a [[buffer(0)]], device const float *b [[buffer(1)]], device float *out [[buffer(2)]], constant TheaMetalParams &p [[buffer(16)]], uint gid [[thread_position_in_grid]]) {\n  long n = p.ints[0];\n  if ((long)gid < n) out[gid] = a[gid] * b[gid] + 1.0f;\n}\n"

suite1_builtin_accuracy(dev: metal.Device) -> Unit
  // 1a. vec_add, saxpy, scale, reduce_sum, dot (n = 4099 non-power-of-2)
  n = 4099
  mut ha: List[Float] = []
  mut hb: List[Float] = []
  mut ref_sum = 0.0
  mut ref_dot = 0.0
  mut i = n - 1
  while i >= 0
    va = Float((i * 17 + 5) % 97 - 48) * 0.03125
    vb = Float((i * 31 + 11) % 89 - 44) * 0.025
    ha = [va] + ha
    hb = [vb] + hb
    ref_sum = ref_sum + va
    ref_dot = ref_dot + va * vb
    i = i - 1
  ga = must_ok(metal.from_f32_array(dev, Array(ha)))
  defer ga.free()
  gb = must_ok(metal.from_f32_array(dev, Array(hb)))
  defer gb.free()
  gout = must_ok(metal.zeros(dev, n))
  defer gout.free()

  must_ok(metal.vec_add(dev, ga, gb, gout))
  arr_add = must_ok(metal.to_f32_array(gout))
  mut max_add = 0.0
  arr_ha = Array(ha)
  arr_hb = Array(hb)
  mut k = 0
  while k < n
    max_add = max_f(max_add, abs_f(arr_add[k] - (arr_ha[k] + arr_hb[k])))
    k = k + 1
  assert_true(max_add < 1.0e-5, "vec_add max_err=" + float_text(max_add))

  must_ok(metal.saxpy(dev, 2.75, ga, gb, gout))
  arr_sax = must_ok(metal.to_f32_array(gout))
  mut max_sax = 0.0
  k = 0
  while k < n
    max_sax = max_f(max_sax, abs_f(arr_sax[k] - (2.75 * arr_ha[k] + arr_hb[k])))
    k = k + 1
  assert_true(max_sax < 1.0e-5, "saxpy max_err=" + float_text(max_sax))

  must_ok(metal.scale(dev, ga, -1.5, gout))
  arr_sc = must_ok(metal.to_f32_array(gout))
  mut max_sc = 0.0
  k = 0
  while k < n
    max_sc = max_f(max_sc, abs_f(arr_sc[k] - (arr_ha[k] * -1.5)))
    k = k + 1
  assert_true(max_sc < 1.0e-5, "scale max_err=" + float_text(max_sc))

  gpu_sum = must_ok(metal.reduce_sum(dev, ga))
  err_sum = abs_f(gpu_sum - ref_sum)
  assert_true(err_sum < 1.0e-3, "reduce_sum err=" + float_text(err_sum))

  gpu_dot = must_ok(metal.dot(dev, ga, gb))
  err_dot = abs_f(gpu_dot - ref_dot)
  assert_true(err_dot < 1.0e-3, "dot err=" + float_text(err_dot))

  // 1b. softmax: BOTH narrow rows (cols=19, stresses fixed inter-simdgroup WAR race!)
  //     AND wide rows (cols=517) + extreme negative shift
  mut sm_max_err = 0.0
  mut sm_case = 0
  while sm_case < 2
    rows = if sm_case == 0 then 32 else 8
    cols = if sm_case == 0 then 19 else 517
    mut hx: List[Float] = []
    mut idx = rows * cols - 1
    while idx >= 0
      r = idx / cols
      c = idx - r * cols
      base_v = if sm_case == 0 and r == 0 then -80.0 else 0.0
      v = base_v + Float(((r * 29 + c * 13) % 41) - 20) * 0.25
      hx = [v] + hx
      idx = idx - 1
    arr_hx = Array(hx)
    gx = must_ok(metal.from_f32_array(dev, arr_hx))
    defer gx.free()
    gy = must_ok(metal.zeros(dev, rows * cols))
    defer gy.free()
    must_ok(metal.softmax(dev, gx, gy, rows, cols))
    arr_gy = must_ok(metal.to_f32_array(gy))
    mut r = 0
    while r < rows
      mut rmax = -1.0e30
      mut c = 0
      while c < cols
        v = arr_hx[r * cols + c]
        if v > rmax
          rmax = v
        c = c + 1
      mut rsum = 0.0
      c = 0
      while c < cols
        rsum = rsum + exp_f64(arr_hx[r * cols + c] - rmax)
        c = c + 1
      mut gpu_rsum = 0.0
      c = 0
      while c < cols
        ref_p = exp_f64(arr_hx[r * cols + c] - rmax) / rsum
        gp = arr_gy[r * cols + c]
        gpu_rsum = gpu_rsum + gp
        sm_max_err = max_f(sm_max_err, abs_f(gp - ref_p))
        c = c + 1
      assert_true(abs_f(gpu_rsum - 1.0) < 1.0e-5, "softmax row sum=" + float_text(gpu_rsum))
      r = r + 1
    sm_case = sm_case + 1
  assert_true(sm_max_err < 1.0e-5, "softmax max_err=" + float_text(sm_max_err))

  // 1c. rmsnorm (rows=13, cols=277, eps=1e-6)
  rn_rows = 13
  rn_cols = 277
  eps = 1.0e-6
  mut hrx: List[Float] = []
  mut idx2 = rn_rows * rn_cols - 1
  while idx2 >= 0
    hrx = [Float(((idx2 * 23 + 7) % 67) - 33) * 0.1] + hrx
    idx2 = idx2 - 1
  mut hrw: List[Float] = []
  idx2 = rn_cols - 1
  while idx2 >= 0
    hrw = [0.5 + Float(idx2 % 17) * 0.07] + hrw
    idx2 = idx2 - 1
  arr_hrx = Array(hrx)
  arr_hrw = Array(hrw)
  grx = must_ok(metal.from_f32_array(dev, arr_hrx))
  defer grx.free()
  grw = must_ok(metal.from_f32_array(dev, arr_hrw))
  defer grw.free()
  gry = must_ok(metal.zeros(dev, rn_rows * rn_cols))
  defer gry.free()
  must_ok(metal.rmsnorm(dev, grx, grw, gry, rn_rows, rn_cols, eps))
  arr_gry = must_ok(metal.to_f32_array(gry))
  mut max_rn = 0.0
  mut rr = 0
  while rr < rn_rows
    mut ss = 0.0
    mut cc = 0
    while cc < rn_cols
      v = arr_hrx[rr * rn_cols + cc]
      ss = ss + v * v
      cc = cc + 1
    inv_rms = 1.0 / sqrt_f64(ss / Float(rn_cols) + eps)
    cc = 0
    while cc < rn_cols
      ref_v = arr_hrx[rr * rn_cols + cc] * inv_rms * arr_hrw[cc]
      max_rn = max_f(max_rn, abs_f(arr_gry[rr * rn_cols + cc] - ref_v))
      cc = cc + 1
    rr = rr + 1
  assert_true(max_rn < 1.0e-5, "rmsnorm max_err=" + float_text(max_rn))

  // 1d. tiled_gemm & gemm alias across arbitrary non-multiple-of-4/64 shapes (fast 64x64 + K-tail + edge + rectangular + grid_x%4!=0 + NaN-prefilled C!)
  mut max_gemm = 0.0
  nan_sentinel = 0.0 / 0.0
  gemm_ms = [1, 3, 17, 37, 63, 63, 64, 64, 65, 64, 128, 33, 129, 192]
  gemm_ns = [1, 5, 33, 41, 63, 65, 64, 64, 65, 128, 64, 130, 131, 192]
  gemm_ks = [1, 7, 19, 53, 63, 64, 7, 65, 65, 32, 32, 70, 127, 33]
  mut gsi = 0
  while gsi < len(gemm_ms)
    gm = gemm_ms[gsi]
    gn = gemm_ns[gsi]
    gk = gemm_ks[gsi]
    arr_ma = array_filled(gm * gk, 0.0)
    mut i3 = 0
    while i3 < gm * gk
      // Non-dyadic values to verify numerical accuracy across simdgroup MMA + K-tail + edge paths
      array_write(arr_ma, i3, Float(((i3 * 13 + 3) % 31) - 15) * 0.073)
      i3 = i3 + 1
    arr_mb = array_filled(gk * gn, 0.0)
    i3 = 0
    while i3 < gk * gn
      array_write(arr_mb, i3, Float(((i3 * 19 + 5) % 29) - 14) * 0.067)
      i3 = i3 + 1
    // Pre-fill C with NaN to prove full overwrite (zero NaN leakage) on fast+K-tail and edge paths
    arr_init = array_filled(gm * gn, nan_sentinel)
    gma = must_ok(metal.from_f32_array(dev, arr_ma))
    defer gma.free()
    gmb = must_ok(metal.from_f32_array(dev, arr_mb))
    defer gmb.free()
    gmc = must_ok(metal.from_f32_array(dev, arr_init))
    defer gmc.free()
    must_ok(metal.gemm(dev, gma, gmb, gmc, gm, gn, gk))
    arr_mc = must_ok(metal.to_f32_array(gmc))
    mut r2 = 0
    while r2 < gm
      mut c2 = 0
      while c2 < gn
        gv = arr_mc[r2 * gn + c2]
        assert_true(gv == gv, "tiled_gemm NaN leaked at shape " + number_text(gm) + "x" + number_text(gn) + "x" + number_text(gk))
        mut acc = 0.0
        mut kk = 0
        while kk < gk
          acc = acc + arr_ma[r2 * gk + kk] * arr_mb[kk * gn + c2]
          kk = kk + 1
        max_gemm = max_f(max_gemm, abs_f(gv - acc))
        c2 = c2 + 1
      r2 = r2 + 1
    gsi = gsi + 1
  assert_true(max_gemm < 1.0e-4, "tiled_gemm edge-shapes max_err=" + float_text(max_gemm))

  // 1d2. saxpy, vec_add, scale across edge lengths (0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 15, 16, 17, 1025) with NaN-prefilled out
  edge_lens = [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 15, 16, 17, 1025]
  mut eli = 0
  while eli < len(edge_lens)
    en = edge_lens[eli]
    ex_arr = array_filled(en, 0.0)
    ey_arr = array_filled(en, 0.0)
    enan_arr = array_filled(en, nan_sentinel)
    mut ei = 0
    while ei < en
      array_write(ex_arr, ei, Float(((ei * 17 + 5) % 97) - 48) * 0.0625)
      array_write(ey_arr, ei, Float(((ei * 31 + 11) % 89) - 44) * 0.0625)
      ei = ei + 1
    gex = must_ok(metal.from_f32_array(dev, ex_arr))
    defer gex.free()
    gey = must_ok(metal.from_f32_array(dev, ey_arr))
    defer gey.free()
    geo = must_ok(metal.from_f32_array(dev, enan_arr))
    defer geo.free()
    must_ok(metal.saxpy(dev, 2.25, gex, gey, geo))
    er_sax = must_ok(metal.to_f32_array(geo))
    assert_true(len(er_sax) == en, "saxpy edge length mismatch")
    ei = 0
    while ei < en
      ref_s = 2.25 * ex_arr[ei] + ey_arr[ei]
      assert_true(er_sax[ei] == er_sax[ei] and abs_f(er_sax[ei] - ref_s) < 1.0e-6, "saxpy edge err at n=" + number_text(en))
      ei = ei + 1
    must_ok(metal.vec_add(dev, gex, gey, geo))
    er_add = must_ok(metal.to_f32_array(geo))
    ei = 0
    while ei < en
      assert_true(abs_f(er_add[ei] - (ex_arr[ei] + ey_arr[ei])) < 1.0e-6, "vec_add edge err at n=" + number_text(en))
      ei = ei + 1
    must_ok(metal.scale(dev, gex, -1.25, geo))
    er_sc = must_ok(metal.to_f32_array(geo))
    ei = 0
    while ei < en
      assert_true(abs_f(er_sc[ei] - (ex_arr[ei] * -1.25)) < 1.0e-6, "scale edge err at n=" + number_text(en))
      ei = ei + 1
    eli = eli + 1

  // 1d3. Large-buffer (>= 512 KiB) deferred GPU blit zero-fill coherence across CPU R/W, copy, sync/batch/async kernels
  big_n = 262144 // 1 MiB -> exercises GPU blit fill path
  big_z = must_ok(metal.f32_zeros(dev, big_n))
  defer big_z.free()
  // Immediate CPU write right after deferred f32_zeros -> sync must NOT clobber CPU write!
  must_ok(metal.write_f32(big_z, 0, 42.5))
  must_ok(metal.write_f32(big_z, big_n - 1, -13.25))
  must_ok(metal.sync(dev))
  assert_true(abs_f(must_ok(metal.read_f32(big_z, 0)) - 42.5) < 1.0e-6, "deferred blit overwrote write_f32[0]")
  assert_true(abs_f(must_ok(metal.read_f32(big_z, big_n - 1)) - (-13.25)) < 1.0e-6, "deferred blit overwrote write_f32[last]")
  assert_true(abs_f(must_ok(metal.read_f32(big_z, 12345))) == 0.0, "large f32_zeros middle != 0")
  // Immediate copy_d2d INTO freshly GPU-zeroed dst -> sync must NOT clobber copied bytes!
  big_dst = must_ok(metal.f32_zeros(dev, big_n))
  defer big_dst.free()
  must_ok(metal.copy_d2d(dev, big_z, big_dst))
  must_ok(metal.sync(dev))
  assert_true(abs_f(must_ok(metal.read_f32(big_dst, 0)) - 42.5) < 1.0e-6, "deferred blit overwrote copy_d2d dst")
  // Immediate fill_zero -> sync saxpy reading zeroed buffer -> must observe exact zeros!
  must_ok(metal.fill_zero(big_z))
  must_ok(metal.saxpy(dev, 3.0, big_z, big_dst, big_dst))
  assert_true(abs_f(must_ok(metal.read_f32(big_dst, 0)) - 42.5) < 1.0e-6, "sync saxpy saw non-zero big_z")
  // Immediate fill_zero -> batched compute -> fill_zero INSIDE batch -> compute -> end_batch!
  must_ok(metal.write_f32(big_z, 0, 10.0))
  must_ok(metal.fill_zero(big_z))
  must_ok(metal.begin_batch_unit(dev))
  must_ok(metal.vec_add(dev, big_z, big_dst, big_z))
  must_ok(metal.fill_zero(big_z))
  must_ok(metal.vec_add(dev, big_z, big_dst, big_z))
  must_ok(metal.end_batch_unit(dev))
  assert_true(abs_f(must_ok(metal.read_f32(big_z, 0)) - 42.5) < 1.0e-6, "batched fill_zero ordering mismatch")
  // Immediate fill_zero -> launch_1d_async reading/writing zeroed buffer!
  k_async_z = must_ok(metal.compile_kernel(dev, "k_test_3b_1d", MSL_TEST_3B_1D))
  defer k_async_z.free()
  must_ok(metal.write_f32(big_z, 0, 999.0))
  must_ok(metal.fill_zero(big_z))
  acmd = must_ok(metal.launch_1d_async(dev, k_async_z, big_n, [big_z.raw(), big_dst.raw(), big_z.raw()], [big_n]))
  defer acmd.close()
  must_ok(acmd.wait())
  // k_test_3b_1d computes a*b + 1.0 -> with big_z zeroed, 0.0*42.5 + 1.0 == 1.0!
  assert_true(abs_f(must_ok(metal.read_f32(big_z, 0)) - 1.0) < 1.0e-6, "launch_1d_async ran before deferred fill_zero")

  // 1e. unpack_4bit / dequant_4bit / dequant_unpack with group_size=32, 12, AND 4 (small < 8!)
  n_words = 16
  mut hpack: List[Int] = []
  mut wi = n_words - 1
  while wi >= 0
    // Pack 8 nibbles cleanly in [0..15]
    word = ((wi * 3 + 1) % 16) + (((wi * 5 + 2) % 16) * 16) + (((wi * 7 + 3) % 16) * 256) + (((wi * 11 + 4) % 16) * 4096) + (((wi * 13 + 5) % 16) * 65536) + (((wi * 17 + 6) % 16) * 1048576) + (((wi * 19 + 7) % 16) * 16777216) + (((wi * 23 + 8) % 16) * 268435456)
    hpack = [word] + hpack
    wi = wi - 1
  gpack = must_ok(metal.u32_from_list(dev, hpack))
  defer gpack.free()
  gunp = must_ok(metal.zeros(dev, n_words * 8))
  defer gunp.free()
  arr_pack = Array(hpack)
  mut gs_idx = 0
  mut max_unp = 0.0
  while gs_idx < 3
    gs = if gs_idx == 0 then 32 else (if gs_idx == 1 then 12 else 4)
    n_grps = (n_words * 8 + gs - 1) / gs
    mut hsc: List[Float] = []
    mut gi = n_grps - 1
    while gi >= 0
      hsc = [0.25 + Float(gi % 7) * 0.125] + hsc
      gi = gi - 1
    arr_scales = Array(hsc)
    gsc = must_ok(metal.from_f32_array(dev, arr_scales))
    defer gsc.free()
    if gs_idx == 0
      must_ok(metal.unpack_4bit(dev, gpack, gsc, gunp, gs))
    elif gs_idx == 1
      must_ok(metal.dequant_4bit(dev, gpack, gsc, gunp, gs))
    else
      must_ok(metal.dequant_unpack(dev, gpack, gsc, gunp, gs))
    arr_unp = must_ok(metal.to_f32_array(gunp))
    mut wj = 0
    while wj < n_words
      mut wval = arr_pack[wj]
      mut nib = 0
      while nib < 8
        q = (wval % 16) - 8
        wval = wval / 16
        eidx = wj * 8 + nib
        ref_u = Float(q) * arr_scales[eidx / gs]
        max_unp = max_f(max_unp, abs_f(arr_unp[eidx] - ref_u))
        nib = nib + 1
      wj = wj + 1
    gs_idx = gs_idx + 1
  assert_true(max_unp < 1.0e-6, "unpack_4bit max_err=" + float_text(max_unp))

  print("SUITE1_OK vec_add=" + float_text(max_add) + " saxpy=" + float_text(max_sax) + " scale=" + float_text(max_sc) + " sum_err=" + float_text(err_sum) + " dot_err=" + float_text(err_dot) + " softmax=" + float_text(sm_max_err) + " rmsnorm=" + float_text(max_rn) + " gemm=" + float_text(max_gemm) + " unpack4=" + float_text(max_unp))
  unit

suite2_launchers_and_ergonomics(dev: metal.Device) -> Unit
  // Check device_info & vram_info
  info = metal.device_info(dev)
  assert_true(len(info) > 5, "device_info empty")
  v0 = must_ok(metal.vram_info(dev))
  assert_true(v0.total_bytes > 0, "vram_info total_bytes <= 0")

  n = 512
  mut h0: List[Float] = []
  mut h1: List[Float] = []
  mut i = n - 1
  while i >= 0
    h0 = [Float(i + 1) * 0.01] + h0
    h1 = [Float(n - i) * 0.005] + h1
    i = i - 1
  a0 = Array(h0)
  a1 = Array(h1)

  b0 = must_ok(metal.from_f32_array(dev, a0))
  defer b0.free()
  b1 = must_ok(metal.from_f32_array(dev, a1))
  defer b1.free()
  b2 = must_ok(metal.zeros(dev, n))
  defer b2.free()
  b3 = must_ok(metal.zeros(dev, n))
  defer b3.free()
  b4 = must_ok(metal.zeros(dev, n))
  defer b4.free()
  b5 = must_ok(metal.zeros(dev, n))
  defer b5.free()
  b6 = must_ok(metal.zeros(dev, n))
  defer b6.free()
  b7 = must_ok(metal.zeros(dev, n))
  defer b7.free()

  // copy_d2d, fill_zero, zero_buffer, read_f32, write_f32
  must_ok(metal.copy_d2d(dev, b0, b2))
  v_read = must_ok(metal.read_f32(b2, 17))
  assert_true(abs_f(v_read - a0[17]) < 1.0e-6, "copy_d2d/read_f32 mismatch")
  must_ok(metal.write_f32(b2, 17, 42.25))
  v_read2 = must_ok(metal.read_f32(b2, 17))
  assert_true(abs_f(v_read2 - 42.25) < 1.0e-6, "write_f32 mismatch")
  must_ok(metal.fill_zero(b2))
  assert_true(abs_f(must_ok(metal.read_f32(b2, 17))) < 1.0e-9, "fill_zero failed")
  must_ok(metal.copy_d2d(dev, b1, b2))
  must_ok(metal.zero_buffer(dev, b2.raw()))
  assert_true(abs_f(must_ok(metal.read_f32(b2, 0))) < 1.0e-9, "zero_buffer failed")

  // Overlapping self-copy (forward & backward memmove check!)
  self_b = must_ok(metal.from_f32_array(dev, Array([1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0])))
  defer self_b.free()
  // Copy [0..6) -> [2..8): expected [1, 2, 1, 2, 3, 4, 5, 6]
  must_ok(metal.copy_buffer(dev, self_b.raw(), 0, self_b.raw(), 8, 24))
  arr_ov1 = must_ok(metal.to_f32_array(self_b))
  assert_true(abs_f(arr_ov1[0] - 1.0) < 1e-6 and abs_f(arr_ov1[2] - 1.0) < 1e-6 and abs_f(arr_ov1[7] - 6.0) < 1e-6, "overlapping forward copy_buffer failed")
  // Copy [2..8) -> [0..6): expected [1, 2, 3, 4, 5, 6, 5, 6]
  must_ok(metal.copy_buffer(dev, self_b.raw(), 8, self_b.raw(), 0, 24))
  arr_ov2 = must_ok(metal.to_f32_array(self_b))
  assert_true(abs_f(arr_ov2[0] - 1.0) < 1e-6 and abs_f(arr_ov2[4] - 5.0) < 1e-6 and abs_f(arr_ov2[5] - 6.0) < 1e-6, "overlapping backward copy_buffer failed")

  // Compile 4b, 6b, 8b, 3b_1d kernels (also verify compile_kernel_fast + 200x cached compile+free)
  k4 = must_ok(metal.compile_kernel(dev, "k_test_4b", MSL_TEST_4B))
  defer k4.free()
  k6 = must_ok(metal.compile_kernel_fast(dev, "k_test_6b", MSL_TEST_6B))
  defer k6.free()
  k8 = must_ok(metal.compile_kernel_fast(dev, "k_test_8b", MSL_TEST_8B))
  defer k8.free()
  k3 = must_ok(metal.compile_kernel_fast(dev, "k_test_3b_1d", MSL_TEST_3B_1D))
  defer k3.free()

  mut ci = 0
  while ci < 200
    kt = must_ok(metal.compile_kernel(dev, "k_test_4b", MSL_TEST_4B))
    kt.free()
    ci = ci + 1

  // Fill b2..b6 with known values
  must_ok(metal.copy_d2d(dev, b0, b2))
  must_ok(metal.copy_d2d(dev, b1, b3))
  must_ok(metal.copy_d2d(dev, b0, b4))
  must_ok(metal.copy_d2d(dev, b1, b5))
  must_ok(metal.copy_d2d(dev, b0, b6))

  // Test dispatch_4b_4i_2f + p.buf_lens[0] == 512!
  must_ok(metal.dispatch_4b_4i_2f(dev, k4, 2, 1, 1, 256, 1, 1, b0.raw(), b1.raw(), b2.raw(), b7.raw(), 4, n, 2, 3, 5, 4, 1.5, -0.5, 2))
  r4 = must_ok(metal.to_f32_array(b7))
  mut max_4b = 0.0
  mut j = 0
  while j < n
    ref4 = 1.5 * a0[j] - 0.5 * a1[j] + a0[j] + 10.0 + Float(n) * 0.0001
    max_4b = max_f(max_4b, abs_f(r4[j] - ref4))
    j = j + 1
  assert_true(max_4b < 1.0e-4, "dispatch_4b_4i_2f max_err=" + float_text(max_4b))

  // Test CommandBatch + batch_encode_6b_4i_2f + batch_encode_8b_4i_2f + launch_1d_3buf_1i
  cb = must_ok(metal.command_batch(dev))
  assert_true(cb.depth() == 1, "CommandBatch depth != 1")
  must_ok(metal.batch_encode_6b_4i_2f(dev, k6, 2, 1, 1, 256, 1, 1, b0.raw(), b1.raw(), b2.raw(), b3.raw(), b4.raw(), b7.raw(), 6, n, 7, 2, 1, 4, 0.5, 2.0, 2))
  must_ok(cb.commit())
  assert_true(metal.batch_depth(dev) == 0, "batch_depth != 0 after commit")
  r6 = must_ok(metal.to_f32_array(b7))
  mut max_6b = 0.0
  j = 0
  while j < n
    ref6 = 0.5 * (a0[j] + a1[j] + a0[j]) + 2.0 * (a1[j] + a0[j]) + 6.0
    max_6b = max_f(max_6b, abs_f(r6[j] - ref6))
    j = j + 1
  assert_true(max_6b < 1.0e-4, "batch_encode_6b_4i_2f max_err=" + float_text(max_6b))

  cb2 = must_ok(metal.command_batch(dev))
  must_ok(metal.batch_encode_8b_4i_2f(dev, k8, 2, 1, 1, 256, 1, 1, b0.raw(), b1.raw(), b2.raw(), b3.raw(), b4.raw(), b5.raw(), b6.raw(), b7.raw(), 8, n, 1, 2, 4, 4, 0.25, 0.75, 2))
  must_ok(cb2.end())
  r8 = must_ok(metal.to_f32_array(b7))
  mut max_8b = 0.0
  j = 0
  while j < n
    ref8 = 0.25 * (a0[j] + a1[j] + a0[j] + a1[j]) + 0.75 * (a0[j] + a1[j] + a0[j]) + 7.0
    max_8b = max_f(max_8b, abs_f(r8[j] - ref8))
    j = j + 1
  assert_true(max_8b < 1.0e-4, "batch_encode_8b_4i_2f max_err=" + float_text(max_8b))

  must_ok(metal.launch_1d_3buf_1i(dev, k3, n, b0.raw(), b1.raw(), b7.raw(), n))
  r3 = must_ok(metal.to_f32_array(b7))
  mut max_3b = 0.0
  j = 0
  while j < n
    max_3b = max_f(max_3b, abs_f(r3[j] - (a0[j] * a1[j] + 1.0)))
    j = j + 1
  assert_true(max_3b < 1.0e-5, "launch_1d_3buf_1i max_err=" + float_text(max_3b))

  print("SUITE2_OK 4b=" + float_text(max_4b) + " 6b=" + float_text(max_6b) + " 8b=" + float_text(max_8b) + " 3b1d=" + float_text(max_3b) + " memmove=OK cached_compile_200=OK")
  unit

suite3_zero_alloc_500_loop(dev: metal.Device) -> Unit
  // Preallocate all buffers & kernels ONCE outside the hot loop
  n = 1024
  m = 32
  kdim = 32
  n_words = 128
  a = must_ok(metal.zeros(dev, n))
  defer a.free()
  b = must_ok(metal.zeros(dev, n))
  defer b.free()
  c = must_ok(metal.zeros(dev, n))
  defer c.free()
  d = must_ok(metal.zeros(dev, n))
  defer d.free()
  e = must_ok(metal.zeros(dev, n))
  defer e.free()
  f = must_ok(metal.zeros(dev, n))
  defer f.free()
  g = must_ok(metal.zeros(dev, n))
  defer g.free()
  out = must_ok(metal.zeros(dev, n))
  defer out.free()
  w = must_ok(metal.zeros(dev, 32))
  defer w.free()
  packed = must_ok(metal.u32_zeros(dev, n_words))
  defer packed.free()
  scales = must_ok(metal.zeros(dev, 32))
  defer scales.free()
  mut ii = 0
  while ii < 32
    must_ok(metal.write_f32(w, ii, 1.0))
    must_ok(metal.write_f32(scales, ii, 0.25))
    ii = ii + 1

  k4 = must_ok(metal.compile_kernel_fast(dev, "k_test_4b", MSL_TEST_4B))
  defer k4.free()
  k6 = must_ok(metal.compile_kernel_fast(dev, "k_test_6b", MSL_TEST_6B))
  defer k6.free()
  k8 = must_ok(metal.compile_kernel_fast(dev, "k_test_8b", MSL_TEST_8B))
  defer k8.free()
  k3 = must_ok(metal.compile_kernel_fast(dev, "k_test_3b_1d", MSL_TEST_3B_1D))
  defer k3.free()

  // Warmup ALL built-in PSOs + custom PSOs + Metal CB encoder pool BEFORE measuring allocs & VRAM
  iters = 500
  must_ok(metal.begin_batch_unit(dev))
  mut wit = 0
  while wit < iters
    must_ok(metal.vec_add(dev, a, b, out))
    must_ok(metal.saxpy(dev, 1.5, a, b, out))
    must_ok(metal.scale(dev, a, 0.5, out))
    must_ok(metal.softmax(dev, a, out, 32, 32))
    must_ok(metal.rmsnorm(dev, a, w, out, 32, 32, 1.0e-5))
    must_ok(metal.tiled_gemm(dev, a, b, out, m, m, kdim))
    must_ok(metal.unpack_4bit(dev, packed, scales, out, 32))
    wit = wit + 1
  must_ok(metal.end_batch_unit(dev))
  must_ok(metal.begin_batch_unit(dev))
  wit = 0
  while wit < iters
    must_ok(metal.dispatch_4b_4i_2f(dev, k4, 4, 1, 1, 256, 1, 1, a.raw(), b.raw(), c.raw(), out.raw(), 4, n, 1, 2, 3, 4, 1.0, 2.0, 2))
    must_ok(metal.dispatch_6b_4i_2f(dev, k6, 4, 1, 1, 256, 1, 1, a.raw(), b.raw(), c.raw(), d.raw(), e.raw(), out.raw(), 6, n, 1, 2, 3, 4, 1.0, 2.0, 2))
    must_ok(metal.dispatch_8b_4i_2f(dev, k8, 4, 1, 1, 256, 1, 1, a.raw(), b.raw(), c.raw(), d.raw(), e.raw(), f.raw(), g.raw(), out.raw(), 8, n, 1, 2, 3, 4, 1.0, 2.0, 2))
    must_ok(metal.batch_encode_4b_4i_2f(dev, k4, 4, 1, 1, 256, 1, 1, a.raw(), b.raw(), c.raw(), out.raw(), 4, n, 1, 2, 3, 4, 1.0, 2.0, 2))
    must_ok(metal.batch_encode_6b_4i_2f(dev, k6, 4, 1, 1, 256, 1, 1, a.raw(), b.raw(), c.raw(), d.raw(), e.raw(), out.raw(), 6, n, 1, 2, 3, 4, 1.0, 2.0, 2))
    must_ok(metal.batch_encode_8b_4i_2f(dev, k8, 4, 1, 1, 256, 1, 1, a.raw(), b.raw(), c.raw(), d.raw(), e.raw(), f.raw(), g.raw(), out.raw(), 8, n, 1, 2, 3, 4, 1.0, 2.0, 2))
    must_ok(metal.launch_1d_3buf_1i(dev, k3, n, a.raw(), b.raw(), out.raw(), n))
    wit = wit + 1
  must_ok(metal.end_batch_unit(dev))
  must_ok(metal.sync(dev))

  vram_before = metal.vram_used_bytes(dev)

  // Loop A: 500 iterations x 7 built-in ops = 3,500 dispatches in 1 CommandBatch!
  heap_alloc_count_reset()
  t0 = os.monotonic_ns()
  must_ok(metal.begin_batch_unit(dev))
  mut it = 0
  while it < iters
    must_ok(metal.vec_add(dev, a, b, out))
    must_ok(metal.saxpy(dev, 1.5, a, b, out))
    must_ok(metal.scale(dev, a, 0.5, out))
    must_ok(metal.softmax(dev, a, out, 32, 32))
    must_ok(metal.rmsnorm(dev, a, w, out, 32, 32, 1.0e-5))
    must_ok(metal.tiled_gemm(dev, a, b, out, m, m, kdim))
    must_ok(metal.unpack_4bit(dev, packed, scales, out, 32))
    it = it + 1
  must_ok(metal.end_batch_unit(dev))
  t1 = os.monotonic_ns()
  allocs_builtins = heap_alloc_count()
  ms_builtins = Float(t1 - t0) / 1000000.0
  gpu_ms_builtins = metal.last_gpu_ms(dev)

  // Loop B: 500 iterations x 7 fixed-arity direct launchers = 3,500 dispatches in 1 CommandBatch!
  heap_alloc_count_reset()
  t2 = os.monotonic_ns()
  must_ok(metal.begin_batch_unit(dev))
  it = 0
  while it < iters
    must_ok(metal.dispatch_4b_4i_2f(dev, k4, 4, 1, 1, 256, 1, 1, a.raw(), b.raw(), c.raw(), out.raw(), 4, n, 1, 2, 3, 4, 1.0, 2.0, 2))
    must_ok(metal.dispatch_6b_4i_2f(dev, k6, 4, 1, 1, 256, 1, 1, a.raw(), b.raw(), c.raw(), d.raw(), e.raw(), out.raw(), 6, n, 1, 2, 3, 4, 1.0, 2.0, 2))
    must_ok(metal.dispatch_8b_4i_2f(dev, k8, 4, 1, 1, 256, 1, 1, a.raw(), b.raw(), c.raw(), d.raw(), e.raw(), f.raw(), g.raw(), out.raw(), 8, n, 1, 2, 3, 4, 1.0, 2.0, 2))
    must_ok(metal.batch_encode_4b_4i_2f(dev, k4, 4, 1, 1, 256, 1, 1, a.raw(), b.raw(), c.raw(), out.raw(), 4, n, 1, 2, 3, 4, 1.0, 2.0, 2))
    must_ok(metal.batch_encode_6b_4i_2f(dev, k6, 4, 1, 1, 256, 1, 1, a.raw(), b.raw(), c.raw(), d.raw(), e.raw(), out.raw(), 6, n, 1, 2, 3, 4, 1.0, 2.0, 2))
    must_ok(metal.batch_encode_8b_4i_2f(dev, k8, 4, 1, 1, 256, 1, 1, a.raw(), b.raw(), c.raw(), d.raw(), e.raw(), f.raw(), g.raw(), out.raw(), 8, n, 1, 2, 3, 4, 1.0, 2.0, 2))
    must_ok(metal.launch_1d_3buf_1i(dev, k3, n, a.raw(), b.raw(), out.raw(), n))
    it = it + 1
  must_ok(metal.end_batch_unit(dev))
  t3 = os.monotonic_ns()
  allocs_direct = heap_alloc_count()
  ms_direct = Float(t3 - t2) / 1000000.0
  gpu_ms_direct = metal.last_gpu_ms(dev)

  must_ok(metal.sync(dev))
  vram_after = metal.vram_used_bytes(dev)
  vram_delta = vram_after - vram_before
  depth_now = metal.batch_depth(dev)

  assert_true(allocs_builtins == 0, "built-in loop allocated: " + number_text(allocs_builtins))
  assert_true(allocs_direct == 0, "direct launcher loop allocated: " + number_text(allocs_direct))
  assert_true(vram_delta == 0, "vram_delta != 0: " + number_text(vram_delta))
  assert_true(depth_now == 0, "batch_depth != 0: " + number_text(depth_now))

  print("SUITE3_ZEROALLOC_OK builtins_allocs=0 direct_allocs=0 dispatches=7000 builtins_ms=" + float_text(ms_builtins) + " builtins_gpu_ms=" + float_text(gpu_ms_builtins) + " direct_ms=" + float_text(ms_direct) + " direct_gpu_ms=" + float_text(gpu_ms_direct) + " vram_delta=0 batch_depth=0")
  unit

suite4_error_hardening_once(dev: metal.Device) -> Unit
  b1 = must_ok(metal.zeros(dev, 64))
  defer b1.free()
  b2 = must_ok(metal.zeros(dev, 64))
  defer b2.free()
  p1 = must_ok(metal.u32_zeros(dev, 8))
  defer p1.free()
  k4 = must_ok(metal.compile_kernel(dev, "k_test_4b", MSL_TEST_4B))
  defer k4.free()

  // 1. Negative & overflowing buffer counts
  assert_err(metal.f32_zeros(dev, -1), "f32_zeros(-1)")
  assert_err(metal.f32_zeros(dev, 4611686018427387904), "f32_zeros(2^62)")
  assert_err(metal.u32_zeros(dev, -5), "u32_zeros(-5)")
  assert_err(metal.u32_zeros(dev, 4611686018427387904), "u32_zeros(2^62)")

  // 2. Overflowing matrix shapes (2 * 2^62)
  huge = 4611686018427387904
  assert_err(metal.softmax(dev, b1, b2, 2, huge), "softmax overflow")
  assert_err(metal.rmsnorm(dev, b1, b1, b2, 2, huge, 1.0e-5), "rmsnorm overflow")
  assert_err(metal.tiled_gemm(dev, b1, b1, b2, 2, huge, 1), "tiled_gemm overflow")

  // 3. Invalid rmsnorm eps (0, negative, NaN)
  assert_err(metal.rmsnorm(dev, b1, b1, b2, 8, 8, 0.0), "rmsnorm eps=0")
  assert_err(metal.rmsnorm(dev, b1, b1, b2, 8, 8, -1.0e-5), "rmsnorm eps<0")
  nan_val = 0.0 / 0.0
  assert_err(metal.rmsnorm(dev, b1, b1, b2, 8, 8, nan_val), "rmsnorm eps=NaN")

  // 4. Invalid unpack_4bit group_size & undersized buffers
  assert_err(metal.unpack_4bit(dev, p1, b1, b2, 0), "unpack_4bit gs=0")
  assert_err(metal.unpack_4bit(dev, p1, b1, b2, -8), "unpack_4bit gs<0")
  tiny_sc = must_ok(metal.zeros(dev, 1))
  defer tiny_sc.free()
  assert_err(metal.unpack_4bit(dev, p1, tiny_sc, b2, 4), "unpack_4bit scales too small")

  // 5. read_f32 / write_f32 / copy_buffer OOB
  assert_err(metal.read_f32(b1, -1), "read_f32(-1)")
  assert_err(metal.read_f32(b1, 64), "read_f32(64)")
  assert_err(metal.write_f32(b1, -1, 1.0), "write_f32(-1)")
  assert_err(metal.write_f32(b1, 64, 1.0), "write_f32(64)")
  assert_err(metal.copy_buffer(dev, b1.raw(), -4, b2.raw(), 0, 16), "copy_buffer neg offset")
  assert_err(metal.copy_buffer(dev, b1.raw(), 240, b2.raw(), 0, 32), "copy_buffer OOB")

  // 6. batch_encode_* outside begin_batch MUST fail cleanly
  assert_err(metal.batch_encode_4b_4i_2f(dev, k4, 1, 1, 1, 64, 1, 1, b1.raw(), b1.raw(), b1.raw(), b2.raw(), 4, 64, 0, 0, 0, 4, 1.0, 1.0, 2), "batch_encode_4b outside batch")
  assert_err(metal.batch_encode_6b_4i_2f(dev, k4, 1, 1, 1, 64, 1, 1, b1.raw(), b1.raw(), b1.raw(), b1.raw(), b1.raw(), b2.raw(), 6, 64, 0, 0, 0, 4, 1.0, 1.0, 2), "batch_encode_6b outside batch")
  assert_err(metal.batch_encode_8b_4i_2f(dev, k4, 1, 1, 1, 64, 1, 1, b1.raw(), b1.raw(), b1.raw(), b1.raw(), b1.raw(), b1.raw(), b1.raw(), b2.raw(), 8, 64, 0, 0, 0, 4, 1.0, 1.0, 2), "batch_encode_8b outside batch")
  assert_true(metal.batch_depth(dev) == 0, "batch_depth after rejected batch_encode")

  // 7. Invalid dispatch dims / max_threads / shared_bytes
  assert_err(metal.dispatch_4b_4i_2f(dev, k4, 0, 1, 1, 64, 1, 1, b1.raw(), b1.raw(), b1.raw(), b2.raw(), 4, 64, 0, 0, 0, 4, 1.0, 1.0, 2), "gx=0")
  assert_err(metal.dispatch_4b_4i_2f(dev, k4, 1, 1, 1, 0, 1, 1, b1.raw(), b1.raw(), b1.raw(), b2.raw(), 4, 64, 0, 0, 0, 4, 1.0, 1.0, 2), "bx=0")
  assert_err(metal.dispatch_4b_4i_2f(dev, k4, 1, 1, 1, 2048, 1, 1, b1.raw(), b1.raw(), b1.raw(), b2.raw(), 4, 64, 0, 0, 0, 4, 1.0, 1.0, 2), "bx > max_threads")
  assert_err(metal.dispatch_4b_4i_2f(dev, k4, 1, 1, 1, 64, 1, 1, b1.raw(), b1.raw(), b1.raw(), b2.raw(), 4, 64, 0, 0, 0, 4, 1.0, 1.0, 2, -16), "shared_bytes < 0")
  assert_err(metal.dispatch_4b_4i_2f(dev, k4, 1, 1, 1, 64, 1, 1, b1.raw(), b1.raw(), b1.raw(), b2.raw(), 4, 64, 0, 0, 0, 4, 1.0, 1.0, 2, 1048576), "shared_bytes > max_tg")

  // 8. Cross-device buffer & kernel ownership guards
  dev2 = must_ok(metal.open())
  defer dev2.close()
  b_dev2 = must_ok(metal.zeros(dev2, 64))
  defer b_dev2.free()
  k_dev2 = must_ok(metal.compile_kernel(dev2, "k_test_4b", MSL_TEST_4B))
  defer k_dev2.free()
  assert_err(metal.dispatch_4b_4i_2f(dev, k4, 1, 1, 1, 64, 1, 1, b_dev2.raw(), b1.raw(), b1.raw(), b2.raw(), 4, 64, 0, 0, 0, 4, 1.0, 1.0, 2), "cross-device buffer")
  assert_err(metal.dispatch_4b_4i_2f(dev, k_dev2, 1, 1, 1, 64, 1, 1, b1.raw(), b1.raw(), b1.raw(), b2.raw(), 4, 64, 0, 0, 0, 4, 1.0, 1.0, 2), "cross-device kernel")
  assert_true(metal.batch_depth(dev) == 0, "batch_depth != 0")
  unit

suite4_error_hardening(dev: metal.Device) -> Unit
  // Warmup once so dev2's Metal driver pool is initialized, then verify 0 bytes leaked across two 20-pass windows.
  // Note: Metal's GPU validation layer may asynchronously reclaim a warmup slab during the first window (leak1 <= 0);
  // neither window may ever grow allocated VRAM (leak1 <= 0 and leak2 <= 0).
  suite4_error_hardening_once(dev)
  must_ok(metal.sync(dev))
  vram_before = metal.vram_used_bytes(dev)
  mut r = 0
  while r < 20
    suite4_error_hardening_once(dev)
    r = r + 1
  must_ok(metal.sync(dev))
  vram_mid = metal.vram_used_bytes(dev)
  leak1 = vram_mid - vram_before
  assert_true(leak1 <= 0, "Suite 4 error-path window1 leak_bytes=" + number_text(leak1))
  r = 0
  while r < 20
    suite4_error_hardening_once(dev)
    r = r + 1
  must_ok(metal.sync(dev))
  vram_after = metal.vram_used_bytes(dev)
  leak2 = vram_after - vram_mid
  assert_true(leak2 <= 0, "Suite 4 error-path window2 leak_bytes=" + number_text(leak2))
  print("SUITE4_HARDENING_OK checks=26 repeats=40 leak_bytes=0 batch_depth=0")
  unit

run_all() -> Unit
  assert_true(metal.available(), "Metal not available")
  dev = must_ok(metal.open())
  defer dev.close()
  print("DEVICE=" + metal.device_info(dev))
  suite1_builtin_accuracy(dev)
  suite2_launchers_and_ergonomics(dev)
  suite3_zero_alloc_500_loop(dev)
  suite4_error_hardening(dev)
  // Verify steady-state alloc/free cycle leak == 0
  must_ok(metal.sync(dev))
  v_before = must_ok(metal.vram_info(dev))
  mut cyc = 0
  while cyc < 50
    tmp = must_ok(metal.zeros(dev, 65536))
    must_ok(metal.fill_zero(tmp))
    tmp.free()
    cyc = cyc + 1
  v_after = must_ok(metal.vram_info(dev))
  leak = v_after.used_bytes - v_before.used_bytes
  print("FINAL_LEAK_CHECK before_bytes=" + number_text(v_before.used_bytes) + " after_bytes=" + number_text(v_after.used_bytes) + " leak_bytes=" + number_text(leak))
  assert_true(leak == 0, "Metal heap leak detected: " + number_text(leak))
  print("ALL_METAL_CORE_POLISH_SUITES_PASS")
  unit

run_all()
'''


CUDA_COMPILE_TEST_SRC = r'''import cuda
from option import Result, Ok, Err

exercise_cuda_api(dev: cuda.Device) -> Result[Unit, String]
  info = cuda.device_info(dev)?
  vi = cuda.vram_info(dev)?
  used_b = cuda.vram_used_bytes(dev)
  if len(info) < 0 or vi.total_bytes < 0 or used_b < 0
    return Err("unreachable")
  a = cuda.zeros(dev, 256)?
  defer a.free()
  b = match cuda.from_f32_array(dev, Array([1.0, 2.0, 3.0, 4.0]))
    Ok(v)
      v
    Err(e)
      return Err(e)
  defer b.free()
  c = match cuda.zeros(dev, 256)
    Ok(v)
      v
    Err(e)
      return Err(e)
  defer c.free()
  st = match cuda.open_stream(dev)
    Ok(s)
      s
    Err(e)
      return Err(e)
  defer
    ign_close = st.close()
  ign0 = cuda.fill_zero(a)
  ign1 = cuda.fill_zero_async(st, a)
  ign2 = cuda.zero_buffer_async(st, a.raw())
  ign3 = cuda.copy_d2d(dev, a, c)
  ign4 = cuda.copy_buffer_async(st, a.raw(), 0, c.raw(), 0, 1024)
  ign5 = cuda.write_f32(a, 0, 3.5)
  ign6 = cuda.read_f32(a, 0)
  ign7 = cuda.to_f32_array(b)
  ign8 = cuda.vec_add(dev, a, c, c)
  ign9 = cuda.saxpy(dev, 2.0, a, c, c)
  ign10 = cuda.scale(dev, a, 0.5, c)
  ign11 = cuda.reduce_sum(dev, a)
  ign12 = cuda.dot(dev, a, c)
  ign13 = cuda.softmax(dev, a, c, 16, 16)
  ign14 = cuda.rmsnorm(dev, a, b, c, 64, 4, 1.0e-5)
  ign15 = cuda.tiled_gemm(dev, a, c, c, 16, 16, 16)
  ign16 = cuda.gemm(dev, a, c, c, 16, 16, 16)
  pk = match cuda.u32_zeros(dev, 32)
    Ok(u)
      u
    Err(e)
      return Err(e)
  defer pk.free()
  ign17 = cuda.dequant_unpack(dev, pk, a, c, 32)
  ign18 = cuda.dequant_4bit(dev, pk, a, c, 32)
  ign19 = cuda.unpack_4bit(dev, pk, a, c, 32)
  k = match cuda.compile_cuda_c(dev, "k_noop", "extern \"C\" __global__ void k_noop(float *x, long long n) { if (threadIdx.x < n) x[threadIdx.x] = 0.0f; }")
    Ok(kn)
      kn
    Err(e)
      return Err(e)
  ign20 = cuda.launch_1d_1buf_1i(dev, k, 256, a.raw(), 256)
  ign21 = cuda.launch_1d_2buf_1i(dev, k, 256, a.raw(), c.raw(), 256)
  ign22 = cuda.launch_1d_3buf_1i(dev, k, 256, a.raw(), c.raw(), c.raw(), 256)
  ign23 = cuda.launch_4b_4i_2f(dev, k, 1, 1, 1, 256, 1, 1, a.raw(), c.raw(), a.raw(), c.raw(), 4, 256, 1, 2, 3, 4, 1.0, 2.0, 2)
  ign24 = cuda.launch_6b_4i_2f(dev, k, 1, 1, 1, 256, 1, 1, a.raw(), c.raw(), a.raw(), c.raw(), a.raw(), c.raw(), 6, 256, 1, 2, 3, 4, 1.0, 2.0, 2)
  ign25 = cuda.launch_8b_4i_2f(dev, k, 1, 1, 1, 256, 1, 1, a.raw(), c.raw(), a.raw(), c.raw(), a.raw(), c.raw(), a.raw(), c.raw(), 8, 256, 1, 2, 3, 4, 1.0, 2.0, 2)
  ign26 = cuda.launch_stream_4b_4i_2f(st, k, 1, 1, 1, 256, 1, 1, a.raw(), c.raw(), a.raw(), c.raw(), 4, 256, 1, 2, 3, 4, 1.0, 2.0, 2)
  ign27 = cuda.launch_stream_6b_4i_2f(st, k, 1, 1, 1, 256, 1, 1, a.raw(), c.raw(), a.raw(), c.raw(), a.raw(), c.raw(), 6, 256, 1, 2, 3, 4, 1.0, 2.0, 2)
  ign28 = cuda.launch_stream_8b_4i_2f(st, k, 1, 1, 1, 256, 1, 1, a.raw(), c.raw(), a.raw(), c.raw(), a.raw(), c.raw(), a.raw(), c.raw(), 8, 256, 1, 2, 3, 4, 1.0, 2.0, 2)
  ign29 = st.sync()
  Ok(unit)

if cuda.available()
  match cuda.open(0)
    Ok(dev)
      defer dev.close()
      ign_ex = exercise_cuda_api(dev)
    Err(_)
      unit
'''


SHARED_CORE_SYMBOLS = [
    "available",
    "device_name",
    "device_info",
    "vram_info",
    "vram_used_bytes",
    "open",
    "close",
    "sync",
    "null_buffer",
    "close_buffer",
    "zero_buffer",
    "fill_zero",
    "copy_buffer",
    "copy_d2d",
    "zeros",
    "f32_zeros",
    "from_f32_array",
    "to_f32_array",
    "read_f32",
    "write_f32",
    "u32_zeros",
    "u32_from_list",
    "launch_4b_4i_2f",
    "launch_6b_4i_2f",
    "launch_8b_4i_2f",
    "launch_1d_1buf_1i",
    "launch_1d_2buf_1i",
    "launch_1d_3buf_1i",
    "launch_groups_2buf_2i_2f",
    "launch_groups_5buf_4i",
    "launch_groups_5buf_4i_2f",
    "launch_groups_6buf_4i",
    "launch_groups_8buf_4i_2f",
    "launch_groups_9buf_4i_2f",
    "vec_add",
    "saxpy",
    "scale",
    "reduce_sum",
    "dot",
    "softmax",
    "rmsnorm",
    "tiled_gemm",
    "gemm",
    "unpack_4bit",
    "dequant_4bit",
    "dequant_unpack",
]


def parse_public_funcs(th_path: Path) -> set[str]:
    text = th_path.read_text(encoding="utf-8")
    idx = text.find("\npublic\n")
    pub = text[idx:] if idx >= 0 else text
    return set(re.findall(r"^([a-zA-Z_][a-zA-Z0-9_]*)\s*\(", pub, re.M))


def check_static_guards() -> None:
    metal_th = ROOT / "library" / "metal" / "metal.th"
    cuda_th = ROOT / "library" / "cuda/cuda.th"
    metal_m = ROOT / "library" / "metal" / "thea_metal_runtime.m"
    cuda_c = ROOT / "src" / "bridge" / "ffi" / "cuda_bridge.c"

    # 1. Zero `import gpu`, zero legacy `^export`, zero `mem_none`
    for p in (metal_th, cuda_th):
        src = p.read_text(encoding="utf-8")
        assert not re.search(r"^\s*import\s+gpu\b", src, re.M), f"Forbidden `import gpu` in {p}"
        assert not re.search(r"^\s*export\b", src, re.M), f"Forbidden legacy `export` in {p}"
        assert "mem_none" not in src, f"Forbidden `mem_none` barrier in {p}"

    # 2. Zero `?` after active `defer` in same function body
    for p in (metal_th, cuda_th):
        lines = p.read_text(encoding="utf-8").splitlines()
        in_fn_defer = False
        defer_indent = -1
        for lineno, line in enumerate(lines, 1):
            stripped = line.strip()
            if not stripped or stripped.startswith("//"):
                continue
            indent = len(line) - len(line.lstrip(" "))
            if indent == 0:
                in_fn_defer = False
                defer_indent = -1
            elif in_fn_defer and indent < defer_indent:
                in_fn_defer = False
                defer_indent = -1
            if re.match(r"defer\b", stripped):
                in_fn_defer = True
                defer_indent = indent
            elif in_fn_defer and indent >= defer_indent:
                code_part = stripped.split("//")[0]
                if re.search(r"\?\s*($|\)|,)", code_part):
                    raise AssertionError(f"Forbidden `?` after active `defer` at {p}:{lineno}: {line}")

    # 3. Verify static TG SRAM <= 16 KiB in metal.th embedded kernels
    msrc = metal_th.read_text(encoding="utf-8")
    for m in re.finditer(r"threadgroup\s+(float|half|uint|int)\s+\w+\[([^\]]+)\]", msrc):
        ty, expr = m.group(1), m.group(2)
        elem_b = 2 if ty == "half" else 4
        # Evaluate simple `A * B` or integer literal
        val = 1
        for part in expr.split("*"):
            val *= int(part.strip())
        assert val * elem_b <= 16384, f"TG SRAM array exceeds 16 KiB: {m.group(0)}"

    # 4. API parity table check
    m_pub = parse_public_funcs(metal_th)
    c_pub = parse_public_funcs(cuda_th)
    missing_m = [s for s in SHARED_CORE_SYMBOLS if s not in m_pub]
    missing_c = [s for s in SHARED_CORE_SYMBOLS if s not in c_pub]
    assert not missing_m, f"Missing core parity symbols in metal.th: {missing_m}"
    assert not missing_c, f"Missing core parity symbols in cuda.th: {missing_c}"

    # 5. Verify every c_call_* arg count matches format string and C export
    def parse_c_exports(c_path: Path) -> dict[str, int]:
        src = c_path.read_text(encoding="utf-8")
        out: dict[str, int] = {}
        for m in re.finditer(
            r"^\s*[\w\s\*]+?\b(thea_(?:metal|cuda)_\w+)\s*\(([^)]*)\)\s*\{",
            src,
            re.M,
        ):
            params = m.group(2).strip()
            out[m.group(1)] = 0 if (not params or params == "void") else len(params.split(","))
        return out

    def check_ccalls(th_path: Path, c_exp: dict[str, int]) -> int:
        src = th_path.read_text(encoding="utf-8")
        i = 0
        count = 0
        while True:
            m = re.search(r"\bc_call_(i32|i64|f64|ptr|void|u64)\s*\(", src[i:])
            if not m:
                break
            j = i + m.end()
            depth = 1
            in_str = False
            esc = False
            args: list[str] = []
            cur: list[str] = []
            while j < len(src) and depth > 0:
                ch = src[j]
                if in_str:
                    cur.append(ch)
                    if esc:
                        esc = False
                    elif ch == "\\":
                        esc = True
                    elif ch == '"':
                        in_str = False
                else:
                    if ch == '"':
                        in_str = True
                        cur.append(ch)
                    elif ch == "(":
                        depth += 1
                        cur.append(ch)
                    elif ch == ")":
                        depth -= 1
                        if depth == 0:
                            args.append("".join(cur).strip())
                        else:
                            cur.append(ch)
                    elif ch == "," and depth == 1:
                        args.append("".join(cur).strip())
                        cur = []
                    else:
                        cur.append(ch)
                j += 1
            fn = args[0].strip('"')
            sig = args[1].strip('"')
            n_call = len(args) - 2
            assert len(sig) == n_call, f"FFI sig/arg mismatch in {th_path}: {fn} sig={sig!r} vs {n_call}"
            assert len(sig) <= 24, f"FFI exceeds 24-arg limit in {th_path}: {fn} len={len(sig)}"
            if fn.startswith("thea_"):
                assert fn in c_exp, f"Missing C export {fn} referenced by {th_path}"
                assert c_exp[fn] == len(sig), f"C export arity mismatch for {fn}: C={c_exp[fn]} vs Thea={len(sig)}"
            count += 1
            i = j
        return count

    m_ccalls = check_ccalls(metal_th, parse_c_exports(metal_m))
    c_ccalls = check_ccalls(cuda_th, parse_c_exports(cuda_c))
    print(
        f"SUITE5_GUARDS_OK shared_parity={len(SHARED_CORE_SYMBOLS)} "
        f"metal_ccalls={m_ccalls} cuda_ccalls={c_ccalls} "
        f"import_gpu=0 legacy_export=0 q_after_defer=0 mem_none=0"
    )


METAL_CONCURRENCY_STRESS_M = r'''#import <Foundation/Foundation.h>
#import <Metal/Metal.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

extern void *thea_metal_open(void);
extern void thea_metal_close(void *dev_ptr);
extern int32_t thea_metal_sync(void *dev_ptr);
extern int64_t thea_metal_current_allocated_bytes(void *dev_ptr);
extern int32_t thea_metal_mem_info(void *dev_ptr, int64_t *allocated_out, int64_t *recommended_max_out);
extern int32_t thea_metal_vram_info(void *dev_ptr, int64_t *free_out, int64_t *total_out, int64_t *used_out);
extern void *thea_metal_alloc_typed(void *dev_ptr, int64_t nbytes, int64_t elem_count);
extern void thea_metal_free(void *buf_ptr);
extern int32_t thea_metal_buf_zero(void *buf_ptr);
extern int32_t thea_metal_set_f32(void *buf_ptr, int64_t index, double val);
extern double thea_metal_get_f32(void *buf_ptr, int64_t index);

typedef struct DrainRaceCtx {
    void *dev;
    void *buf;
    int64_t n;
    _Atomic int go;
    _Atomic int errs;
} DrainRaceCtx;

static void *drain_race_worker(void *arg) {
    DrainRaceCtx *ctx = (DrainRaceCtx *)arg;
    while (!atomic_load_explicit(&ctx->go, memory_order_acquire)) {}
    if (thea_metal_set_f32(ctx->buf, ctx->n - 1, 777.0) != 0) {
        atomic_fetch_add(&ctx->errs, 1);
        return NULL;
    }
    thea_metal_sync(ctx->dev);
    if (thea_metal_get_f32(ctx->buf, ctx->n - 1) != 777.0) {
        atomic_fetch_add(&ctx->errs, 1);
    }
    return NULL;
}

int main(void) {
    void *dev = thea_metal_open();
    if (!dev) return 2;

    // 1. Multi-threaded drain_blits serialization regression (3 concurrent threads x 20 rounds)
    const int64_t N = 4 * 1024 * 1024; // 16 MiB
    void *buf = thea_metal_alloc_typed(dev, N * 4, N);
    if (!buf) return 3;
    for (int r = 0; r < 20; r++) {
        thea_metal_set_f32(buf, N - 1, 555.0);
        for (int k = 0; k < 4; k++) {
            if (thea_metal_buf_zero(buf) != 0) return 4;
        }
        DrainRaceCtx ctx = { dev, buf, N, 0, 0 };
        pthread_t t1, t2;
        if (pthread_create(&t1, NULL, drain_race_worker, &ctx) != 0) return 5;
        if (pthread_create(&t2, NULL, drain_race_worker, &ctx) != 0) return 5;
        atomic_store_explicit(&ctx.go, 1, memory_order_release);
        (void)thea_metal_get_f32(buf, 0);
        pthread_join(t1, NULL);
        pthread_join(t2, NULL);
        if (atomic_load(&ctx.errs) != 0) {
            fprintf(stderr, "FAIL: multithreaded drain_blits race detected at round %d\n", r);
            return 6;
        }
    }
    thea_metal_free(buf);
    thea_metal_sync(dev);

    // 2. mem_info & vram_info reclaim pending blits + residency removals without prior sync
    int64_t a0 = 0, r0 = 0, f0 = 0, t0 = 0, u0 = 0;
    if (thea_metal_mem_info(dev, &a0, &r0) != 0 || thea_metal_vram_info(dev, &f0, &t0, &u0) != 0) return 7;
    for (int i = 0; i < 4; i++) {
        void *tmp = thea_metal_alloc_typed(dev, 4 * 1024 * 1024, 1024 * 1024);
        if (!tmp) return 8;
        thea_metal_free(tmp);
    }
    int64_t a1 = 0, r1 = 0, f1 = 0, t1 = 0, u1 = 0;
    if (thea_metal_mem_info(dev, &a1, &r1) != 0 || thea_metal_vram_info(dev, &f1, &t1, &u1) != 0) return 9;
    if (a1 > a0 || u1 > u0) {
        fprintf(stderr, "FAIL: mem_info/vram_info stale delta a=%lld u=%lld\n",
                (long long)(a1 - a0), (long long)(u1 - u0));
        return 10;
    }

    // 3. FIFO backpressure prevents unbounded VRAM spike on tight large alloc+free loops
    id<MTLDevice> raw = MTLCreateSystemDefaultDevice();
    uint64_t base_raw = raw.currentAllocatedSize;
    uint64_t peak_delta = 0;
    for (int i = 0; i < 24; i++) {
        void *tmp = thea_metal_alloc_typed(dev, 32 * 1024 * 1024, 8 * 1024 * 1024);
        if (!tmp) return 11;
        thea_metal_free(tmp);
        uint64_t cur = raw.currentAllocatedSize;
        if (cur > base_raw && cur - base_raw > peak_delta) peak_delta = cur - base_raw;
    }
    if (peak_delta > 384ULL * 1024ULL * 1024ULL) {
        fprintf(stderr, "FAIL: inflight_blits backpressure exceeded cap: %llu MiB\n",
                (unsigned long long)(peak_delta / (1024ULL * 1024ULL)));
        return 12;
    }

    thea_metal_close(dev);
    printf("SUITE6_CONCURRENCY_VRAM_OK rounds=20 peak_backpressure_mb=%llu\n",
           (unsigned long long)(peak_delta / (1024ULL * 1024ULL)));
    return 0;
}
'''


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-validation", action="store_true", help="Do not force MTL_DEBUG_LAYER/MTL_SHADER_VALIDATION")
    args = ap.parse_args()

    if platform.system() != "Darwin":
        raise SystemExit("metal_core.py requires macOS Apple Silicon for live Metal suites")

    t0 = time.monotonic()
    clang = find_clang()
    compiler = find_compiler()
    lib_root = ROOT / "library"
    rt_c = ROOT / "src" / "compiler" / "codegen" / "llvm" / "runtime" / "thea_llvm_runtime.c"
    sys_c = ROOT / "src" / "bridge" / "ffi" / "sys.c"
    metal_m = ROOT / "library" / "metal" / "thea_metal_runtime.m"
    metal_stub_c = ROOT / "library" / "metal" / "thea_metal_stub.c"
    cuda_c = ROOT / "src" / "bridge" / "ffi" / "cuda_bridge.c"

    with tempfile.TemporaryDirectory(prefix="thea_gpu_core_polish_") as td:
        work = Path(td)

        # 1. Strict C11 & Obj-C ARC bridge builds (-Wall -Wextra -Werror, incl. macOS 14 deploy check + C11 stub)
        rt_o = work / "thea_llvm_runtime.o"
        sys_o = work / "sys.o"
        mtl_o = work / "thea_metal_runtime.o"
        mtl_mac14_o = work / "thea_metal_runtime_mac14.o"
        mtl_stub_o = work / "thea_metal_stub.o"
        cu_o = work / "cuda_bridge.o"
        run_cmd([clang, "-std=c11", "-O2", "-ffp-contract=off", "-fno-fast-math", "-c", str(rt_c), "-o", str(rt_o)])
        run_cmd([clang, "-std=c11", "-O2", "-ffp-contract=off", "-fno-fast-math", f"-I{sys_c.parent}", "-c", str(sys_c), "-o", str(sys_o)])
        run_cmd([clang, "-O2", "-fobjc-arc", "-Wall", "-Wextra", "-Werror", "-c", str(metal_m), "-o", str(mtl_o)])
        run_cmd([clang, "-O2", "-fobjc-arc", "-Wall", "-Wextra", "-Werror", "-mmacosx-version-min=14.0", "-c", str(metal_m), "-o", str(mtl_mac14_o)])
        run_cmd([clang, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", "-c", str(metal_stub_c), "-o", str(mtl_stub_o)])
        run_cmd([clang, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", "-c", str(cuda_c), "-o", str(cu_o)])

        # 2. Suite 5a: Static guards, parity & FFI audit + CUDA dual-target LLVM compile
        check_static_guards()
        cuda_th_test = work / "cuda_api_check.th"
        cuda_th_test.write_text(CUDA_COMPILE_TEST_SRC, encoding="utf-8")
        run_cmd([str(compiler), "llvm", str(cuda_th_test), str(work / "cuda_mac.ll"), str(lib_root), "aarch64-apple-darwin", "speed"])
        run_cmd([str(compiler), "llvm", str(cuda_th_test), str(work / "cuda_win.ll"), str(lib_root), "x86_64-pc-windows-msvc", "speed"])
        print("SUITE5_CUDA_COMPILE_OK targets=aarch64-apple-darwin,x86_64-pc-windows-msvc c_bridge=-Wall,-Wextra,-Werror")

        # 3. Suites 1-4: Live Apple Silicon Metal compile, link & run under MTL_DEBUG_LAYER + MTL_SHADER_VALIDATION
        mtl_th_test = work / "metal_core_polish.th"
        mtl_th_test.write_text(METAL_TEST_SRC, encoding="utf-8")
        mtl_ll = work / "metal_core_polish.ll"
        mtl_exe = work / "metal_core_polish"
        run_cmd([str(compiler), "llvm", str(mtl_th_test), str(mtl_ll), str(lib_root), "aarch64-apple-darwin", "speed"])
        run_cmd([
            clang, "-O3", "-ffp-contract=off", "-fno-fast-math", "-Wno-override-module",
            str(mtl_ll), str(rt_o), str(sys_o), str(mtl_o),
            "-framework", "Metal", "-framework", "Foundation", "-lobjc", "-lm",
            "-o", str(mtl_exe),
        ])

        env = os.environ.copy()
        if not args.no_validation:
            env["MTL_DEBUG_LAYER"] = "1"
            env["MTL_SHADER_VALIDATION"] = "1"
        res = run_cmd([str(mtl_exe)], env=env)
        print(res.stdout.strip())
        if res.stderr.strip():
            bad_lines = [
                ln for ln in res.stderr.splitlines()
                if ln.strip()
                and "Metal API Validation Enabled" not in ln
                and "Metal GPU Validation Enabled" not in ln
            ]
            if bad_lines:
                raise AssertionError("Metal validation/debug stderr emitted:\n" + "\n".join(bad_lines))
        assert "ALL_METAL_CORE_POLISH_SUITES_PASS" in res.stdout

        # 4. Suite 6: Multi-threaded drain_blits race, mem_info/vram_info reclaim, and FIFO VRAM backpressure
        stress_m = work / "metal_concurrency_stress.m"
        stress_m.write_text(METAL_CONCURRENCY_STRESS_M, encoding="utf-8")
        stress_exe = work / "metal_concurrency_stress"
        run_cmd([
            clang, "-O2", "-fobjc-arc", "-Wall", "-Wextra", "-Werror",
            str(stress_m), str(mtl_o),
            "-framework", "Metal", "-framework", "Foundation", "-lpthread",
            "-o", str(stress_exe),
        ])
        sres = run_cmd([str(stress_exe)], env=env)
        print(sres.stdout.strip())
        if sres.stderr.strip():
            bad_lines = [
                ln for ln in sres.stderr.splitlines()
                if ln.strip()
                and "Metal API Validation Enabled" not in ln
                and "Metal GPU Validation Enabled" not in ln
            ]
            if bad_lines:
                raise AssertionError("Metal concurrency stress stderr emitted:\n" + "\n".join(bad_lines))
        assert "SUITE6_CONCURRENCY_VRAM_OK" in sres.stdout

    elapsed = time.monotonic() - t0
    print(f"[PASS] metal_core.py completed in {elapsed:.2f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
