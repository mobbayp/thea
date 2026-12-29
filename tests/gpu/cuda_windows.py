#!/usr/bin/env python3
"""Live Windows CUDA Device-Side & Multi-GPU Verification Suite.

Proves end-to-end on real NVIDIA CUDA hardware via Thea's unified LLVM 23 backend:
  Suite 1 - Same-file Thea CUDA Device Compilation (PTX 8.4/8.7 -> sm_80, sm_89, sm_120):
    Compiles pure Thea kernels via cuda.kernel / cuda.ptx / cuda.kernel_f32 /
    cuda.kernel_sm89 / cuda.kernel_sm120, validates PTX assembly via ptxas
    -arch=sm_89 AND -arch=sm_120 (0 errors), and executes FMA, F64, shared-memory
    + warp-shuffle + atomic_add_f32 reduction, and U32/I64 warp-ballot/popc kernels
    live on all detected NVIDIA CUDA GPUs.
  Suite 2 - Typed GPU Buffers (GpuF32, GpuF64, GpuU32, GpuI64), Async Streams & Events:
    Verifies from_list/zeros/to_list/copy_to/free + nonblocking streams & timing.
  Suite 3 - All Built-in High-Performance CUDA Primitives on Detected GPUs:
    vec_add, saxpy, scale, dot, reduce_sum, softmax, rmsnorm, cuBLAS gemm,
    32x32 shared-memory tiled_gemm, and 4-bit dequant_unpack — verified numerically
    against independent references.
  Suite 4 - Simultaneous Dual-GPU Dispatch (when >= 2 GPUs) & Hardware Benchmarks:
    Dispatches concurrent async workloads across GPU 0 and GPU 1 in the same
    process when multiple GPUs are present and measures live GB/s & TFLOP/s.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
THEA_CMD = ROOT / "bin" / "thea.cmd"


def run_cmd(cmd: list[str], *, cwd: Path = ROOT, timeout: int = 180) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout)
    if res.returncode != 0:
        raise AssertionError(
            f"Command failed (rc={res.returncode}): {' '.join(cmd)}\n"
            f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        )
    return res


def compile_thea(src: Path, exe: Path) -> None:
    run_cmd([str(THEA_CMD), "compile", str(src), str(exe), "--release"])


def suite1_and_2_thea_kernels(work: Path) -> None:
    print("[Suite 1-2/4] Same-file Thea CUDA PTX 8.4/8.7 Kernels + Typed Buffers + Streams/Events...", flush=True)
    src = work / "cuda_device_kernels.th"
    exe = work / "cuda_device_kernels.exe"
    ptx_dir = work / "ptx_dump"
    ptx_dir.mkdir(exist_ok=True)

    src.write_text(r'''import cuda
from option import Result, Ok, Err

// 1. F32 FMA kernel (compiled to PTX 8.4 / sm_80, sm_89, sm_120)
k_axpby_f32(t: cuda.Thread) -> Unit
  i = t.x
  n = cuda.int_arg(0)
  if i < n
    a = cuda.float_arg(0)
    b = cuda.float_arg(1)
    x = cuda.load_ro_f32(0, i)
    y = cuda.load_ro_f32(1, i)
    cuda.store_f32(2, i, cuda.fma(a, x, b * y))

// 2. Binary64 F64 polynomial kernel
k_poly_f64(t: cuda.Thread) -> Unit
  i = t.x
  n = cuda.int_arg(0)
  if i < n
    x = cuda.load_f64(0, i)
    c0 = cuda.float_arg(0)
    c1 = cuda.float_arg(1)
    c2 = cuda.float_arg(2)
    cuda.store_f64(1, i, c0 + x * (c1 + x * c2))

// 3. Shared memory + warp_shfl_down_f32 + atomic_add_f32 block reduction
k_warp_sum_f32(t: cuda.Thread) -> Unit
  i = t.x
  n = cuda.int_arg(0)
  mut v = if i < n then cuda.load_f32(0, i) else 0.0
  v = v + cuda.warp_shfl_down_f32(v, 16)
  v = v + cuda.warp_shfl_down_f32(v, 8)
  v = v + cuda.warp_shfl_down_f32(v, 4)
  v = v + cuda.warp_shfl_down_f32(v, 2)
  v = v + cuda.warp_shfl_down_f32(v, 1)
  lane = cuda.lane_id()
  warp = t.local_x / 32
  if lane == 0
    cuda.shared_store_real(8, warp, v)
  cuda.barrier()
  if t.local_x == 0
    mut tot = 0.0
    mut w = 0
    nwarps = (t.threads_x + 31) / 32
    while w < nwarps
      tot = tot + cuda.shared_load_real(8, w)
      w = w + 1
    ignored = cuda.atomic_add_f32(1, 0, tot)
    unit

// 4. U32 + I64 + warp_ballot + popc_u32 bit kernel
k_u32_i64_ops(t: cuda.Thread) -> Unit
  i = t.x
  n = cuda.int_arg(0)
  if i < n
    u = cuda.load_u32(0, i)
    mask = cuda.warp_ballot((u & 1) == 1)
    odd_in_warp = cuda.popc_u32(mask)
    cuda.store_u32(1, i, (u * 3) ^ odd_in_warp)
    cuda.store_i64(2, i, cuda.load_i64(3, i) + i * 1000000)

must_ok[T](r: Result[T, String]) -> T
  match r
    Ok(v)
      v
    Err(e)
      abort("CUDA error: " + e)

args = arguments()
ptx_out_dir = args[0]
p_f32 = cuda.ptx_f32(k_axpby_f32)
p_f64 = cuda.ptx(k_poly_f64)
p_red = cuda.ptx_f32(k_warp_sum_f32)
p_bit = cuda.ptx(k_u32_i64_ops)
p_89 = cuda.ptx_sm89(k_axpby_f32)
p_120 = cuda.ptx_sm120(k_axpby_f32)

write_file(ptx_out_dir + "/k_axpby_f32.ptx", p_f32)
write_file(ptx_out_dir + "/k_poly_f64.ptx", p_f64)
write_file(ptx_out_dir + "/k_warp_sum_f32.ptx", p_red)
write_file(ptx_out_dir + "/k_u32_i64_ops.ptx", p_bit)
write_file(ptx_out_dir + "/k_axpby_sm89.ptx", p_89)
write_file(ptx_out_dir + "/k_axpby_sm120.ptx", p_120)

test_gpu(id: Int) -> Unit
  dev = must_ok(cuda.open(id))
  cc = dev.cc()
  print("TEST_GPU " + number_text(id) + " " + cc + " " + dev.name() + " (" + number_text(dev.sm_count()) + " SMs, " + number_text(dev.vram_mb()) + " MiB)")

  // Test 1: k_axpby_f32 + async stream + event timing
  k1 = must_ok(cuda.load_kernel(dev, cuda.kernel_f32(k_axpby_f32)))
  n = 1024
  mut xs: List[Float] = []
  mut ys: List[Float] = []
  mut i = n - 1
  while i >= 0
    xs = [Float(i) * 0.25] + xs
    ys = [Float(i % 17) - 5.0] + ys
    i = i - 1
  gx = must_ok(cuda.f32_from_list(dev, xs))
  gy = must_ok(cuda.f32_from_list(dev, ys))
  gout = must_ok(cuda.f32_zeros(dev, n))
  gcopy = must_ok(cuda.f32_zeros(dev, n))
  st = must_ok(cuda.open_stream(dev))
  ev0 = must_ok(cuda.record_event(st))
  must_ok(cuda.launch_1d_stream(st, k1, n, [gx.raw(), gy.raw(), gout.raw()], [n], [2.5, -0.75]))
  ev1 = must_ok(cuda.record_event(st))
  must_ok(cuda.wait(ev1))
  ms = must_ok(cuda.elapsed_ms(ev0, ev1))
  must_ok(gout.copy_to(gcopy))
  out_arr = must_ok(gcopy.to_array())
  mut max_err = 0.0
  mut j = 0
  while j < n
    want = 2.5 * (Float(j) * 0.25) + (-0.75) * (Float(j % 17) - 5.0)
    err = abs_float(out_arr[j] - want)
    if err > max_err
      max_err = err
    j = j + 1
  if max_err > 0.0001
    abort("k_axpby_f32 err too large: " + float_text(max_err))
  print("  axpby_f32 OK max_err=" + float_text(max_err) + " ms=" + float_text(ms))
  must_ok(cuda.close_event(ev0))
  must_ok(cuda.close_event(ev1))
  must_ok(cuda.close_stream(st))

  // Verify explicit sm_89 PTX on sm_89+ GPUs and explicit sm_120 PTX 8.7 on sm_120 GPUs
  if cc == "sm_89" or cc == "sm_90" or cc == "sm_120"
    k89 = must_ok(cuda.load_kernel(dev, cuda.kernel_sm89(k_axpby_f32)))
    must_ok(cuda.launch_1d(dev, k89, n, [gx.raw(), gy.raw(), gout.raw()], [n], [2.5, -0.75]))
    arr89 = must_ok(gout.to_array())
    if abs_float(arr89[123] - out_arr[123]) > 0.0001
      abort("k_axpby_sm89 mismatch")
    cuda.close_kernel(dev, k89)
  if cc == "sm_120"
    k120 = must_ok(cuda.load_kernel(dev, cuda.kernel_sm120(k_axpby_f32)))
    must_ok(cuda.launch_1d(dev, k120, n, [gx.raw(), gy.raw(), gout.raw()], [n], [2.5, -0.75]))
    arr120 = must_ok(gout.to_array())
    if abs_float(arr120[123] - out_arr[123]) > 0.0001
      abort("k_axpby_sm120 mismatch")
    cuda.close_kernel(dev, k120)
    print("  native_sm_120_ptx87 OK")

  // Test 2: GpuF64 + k_poly_f64
  k2 = must_ok(cuda.load_kernel(dev, cuda.kernel(k_poly_f64)))
  gf_in = must_ok(cuda.f64_from_list(dev, [0.5, 1.5, -2.25, 3.125]))
  gf_out = must_ok(cuda.f64_zeros(dev, 4))
  must_ok(cuda.launch_1d(dev, k2, 4, [gf_in.raw(), gf_out.raw()], [4], [1.25, -2.0, 3.5]))
  f64_res = must_ok(gf_out.to_list())
  if abs_float(f64_res[3] - 29.1796875) > 0.0000000001
    abort("k_poly_f64 mismatch: " + float_text(f64_res[3]))
  print("  poly_f64 OK val3=" + float_text(f64_res[3]))

  // Test 3: k_warp_sum_f32 (shared mem + warp_shfl_down_f32 + atomic_add_f32)
  k3 = must_ok(cuda.load_kernel(dev, cuda.kernel_f32(k_warp_sum_f32)))
  gsum = must_ok(cuda.f32_zeros(dev, 1))
  must_ok(cuda.launch_1d(dev, k3, n, [gx.raw(), gsum.raw()], [n], [], 256))
  sum_res = must_ok(gsum.to_list())
  if abs_float(sum_res[0] - 130944.0) > 0.5
    abort("k_warp_sum_f32 mismatch: " + float_text(sum_res[0]))
  print("  warp_sum_f32 OK sum=" + float_text(sum_res[0]))

  // Test 4: GpuU32 + GpuI64 + warp_ballot + popc_u32
  k4 = must_ok(cuda.load_kernel(dev, cuda.kernel(k_u32_i64_ops)))
  mut us: List[Int] = []
  mut i64s: List[Int] = []
  mut u = 31
  while u >= 0
    us = [u] + us
    i64s = [1000000000000 + u] + i64s
    u = u - 1
  gu_in = must_ok(cuda.u32_from_list(dev, us))
  gu_out = must_ok(cuda.u32_zeros(dev, 32))
  gi_in = must_ok(cuda.i64_from_list(dev, i64s))
  gi_out = must_ok(cuda.i64_zeros(dev, 32))
  must_ok(cuda.launch_1d(dev, k4, 32, [gu_in.raw(), gu_out.raw(), gi_out.raw(), gi_in.raw()], [32], [], 32))
  u_res = must_ok(gu_out.to_list())
  i_res = must_ok(gi_out.to_list())
  if u_res[7] != 5 or i_res[7] != 1000007000007
    abort("k_u32_i64_ops mismatch")
  print("  u32_i64_warp_ballot OK u7=" + number_text(u_res[7]) + " i7=" + number_text(i_res[7]))

  gx.free()
  gy.free()
  gout.free()
  gcopy.free()
  gf_in.free()
  gf_out.free()
  gsum.free()
  gu_in.free()
  gu_out.free()
  gi_in.free()
  gi_out.free()
  cuda.close_kernel(dev, k1)
  cuda.close_kernel(dev, k2)
  cuda.close_kernel(dev, k3)
  cuda.close_kernel(dev, k4)
  dev.close()

cnt = cuda.device_count()
if cnt < 1
  print("SKIP_NO_CUDA_GPU")
else
  print("GPU_COUNT=" + number_text(cnt))
  mut gid = 0
  while gid < cnt
    test_gpu(gid)
    gid = gid + 1
  print("SUITE12_PASS")
''', encoding="utf-8")

    compile_thea(src, exe)
    res = run_cmd([str(exe), str(ptx_dir)])
    print(res.stdout.strip(), flush=True)
    if "SKIP_NO_CUDA_GPU" in res.stdout:
        return 0
    assert "SUITE12_PASS" in res.stdout
    gpu_count = 1
    for line in res.stdout.splitlines():
        if line.startswith("GPU_COUNT="):
            gpu_count = int(line.split("=", 1)[1].strip())

    # Validate emitted PTX with NVIDIA ptxas for BOTH sm_89 and sm_120!
    ptxas = shutil.which("ptxas")
    assert ptxas is not None, "ptxas not found on PATH"
    for ptx_file in sorted(ptx_dir.glob("*.ptx")):
        txt = ptx_file.read_text(encoding="utf-8")
        if ptx_file.name == "k_axpby_sm120.ptx":
            assert ".version 8.7" in txt and ".target sm_120" in txt
            arches = ["sm_120"]
        elif ptx_file.name == "k_axpby_sm89.ptx":
            assert ".version 8.4" in txt and ".target sm_89" in txt
            arches = ["sm_89", "sm_120"]
        else:
            assert ".version 8.4" in txt and ".target sm_80" in txt
            arches = ["sm_89", "sm_120"]
        for arch in arches:
            cubin = ptx_dir / f"{ptx_file.stem}_{arch}.cubin"
            run_cmd([ptxas, f"-arch={arch}", str(ptx_file), "-o", str(cubin)])
    print("  [PASS] ptxas verified all 6 emitted PTX 8.4/8.7 modules on sm_89 & sm_120 (0 errors)", flush=True)
    return gpu_count


def suite3_and_4_primitives_dualgpu_bench(work: Path, gpu_count: int) -> None:
    print("\n[Suite 3-4/4] Built-in CUDA Primitives + Optional Dual-GPU Concurrent Dispatch + Benchmarks...", flush=True)
    src = work / "cuda_primitives_bench.th"
    exe = work / "cuda_primitives_bench.exe"

    src.write_text(r'''import cuda
from option import Result, Ok, Err

must_ok[T](r: Result[T, String]) -> T
  match r
    Ok(v)
      v
    Err(e)
      abort("CUDA error: " + e)

verify_primitives_on_gpu(id: Int) -> Unit
  dev = must_ok(cuda.open(id))
  print("PRIMITIVES GPU " + number_text(id) + ": " + dev.name() + " (" + dev.cc() + ")")

  // 1. vec_add, saxpy, scale, dot, reduce_sum on N=65536
  n = 65536
  mut ax = array_filled(n, 0.0)
  mut ay = array_filled(n, 0.0)
  mut i = 0
  mut ref_sum = 0.0
  mut ref_dot = 0.0
  while i < n
    vx = Float((i % 97) - 48) * 0.05
    vy = Float((i % 53) - 26) * 0.03
    array_write(ax, i, vx)
    array_write(ay, i, vy)
    ref_sum = ref_sum + vx
    ref_dot = ref_dot + vx * vy
    i = i + 1
  gx = must_ok(cuda.f32_from_array(dev, ax))
  gy = must_ok(cuda.f32_from_array(dev, ay))
  gout = must_ok(cuda.f32_zeros(dev, n))

  must_ok(cuda.vec_add(dev, gx, gy, gout))
  r_add = must_ok(gout.to_array())
  must_ok(cuda.saxpy(dev, 2.25, gx, gy, gout))
  r_sax = must_ok(gout.to_array())
  must_ok(cuda.scale(dev, gx, -3.5, gout))
  r_scl = must_ok(gout.to_array())
  mut err_vec = 0.0
  mut k = 0
  while k < n
    e1 = abs_float(r_add[k] - (ax[k] + ay[k]))
    e2 = abs_float(r_sax[k] - (2.25 * ax[k] + ay[k]))
    e3 = abs_float(r_scl[k] - (ax[k] * (-3.5)))
    if e1 > err_vec
      err_vec = e1
    if e2 > err_vec
      err_vec = e2
    if e3 > err_vec
      err_vec = e3
    k = k + 1
  if err_vec > 0.0001
    abort("vec_add/saxpy/scale error too large: " + float_text(err_vec))

  gpu_sum = must_ok(cuda.reduce_sum(dev, gx))
  gpu_dot = must_ok(cuda.dot(dev, gx, gy))
  if abs_float(gpu_sum - ref_sum) > 0.05 or abs_float(gpu_dot - ref_dot) > 0.05
    abort("reduce_sum/dot mismatch")

  // 2. softmax + rmsnorm (32 x 256)
  rows = 32
  cols = 256
  mut xmat = array_filled(rows * cols, 0.0)
  mut wvec = array_filled(cols, 1.0)
  mut r = 0
  while r < rows
    mut c = 0
    while c < cols
      array_write(xmat, r * cols + c, Float(((r * 13 + c * 7) % 41) - 20) * 0.1)
      c = c + 1
    r = r + 1
  mut c2 = 0
  while c2 < cols
    array_write(wvec, c2, 0.5 + Float(c2 % 11) * 0.1)
    c2 = c2 + 1
  gmx = must_ok(cuda.f32_from_array(dev, xmat))
  gmw = must_ok(cuda.f32_from_array(dev, wvec))
  gmo = must_ok(cuda.f32_zeros(dev, rows * cols))

  must_ok(cuda.softmax(dev, gmx, gmo, rows, cols))
  sm_out = must_ok(gmo.to_array())
  mut sm_err = 0.0
  mut r0_max = -1000000.0
  mut j0 = 0
  while j0 < cols
    if xmat[j0] > r0_max
      r0_max = xmat[j0]
    j0 = j0 + 1
  mut r0_esum = 0.0
  j0 = 0
  while j0 < cols
    r0_esum = r0_esum + exp(xmat[j0] - r0_max)
    j0 = j0 + 1
  j0 = 0
  while j0 < cols
    want = exp(xmat[j0] - r0_max) / r0_esum
    e = abs_float(sm_out[j0] - want)
    if e > sm_err
      sm_err = e
    j0 = j0 + 1
  mut rr = 0
  while rr < rows
    mut rsum = 0.0
    mut cc = 0
    while cc < cols
      rsum = rsum + sm_out[rr * cols + cc]
      cc = cc + 1
    if abs_float(rsum - 1.0) > 0.0001
      abort("softmax row sum != 1")
    rr = rr + 1
  if sm_err > 0.00005
    abort("softmax err too large")

  must_ok(cuda.rmsnorm(dev, gmx, gmw, gmo, rows, cols, 0.00001))
  rn_out = must_ok(gmo.to_array())
  mut ss0 = 0.0
  j0 = 0
  while j0 < cols
    ss0 = ss0 + xmat[j0] * xmat[j0]
    j0 = j0 + 1
  inv_rms0 = 1.0 / sqrt(ss0 / Float(cols) + 0.00001)
  mut rn_err = 0.0
  j0 = 0
  while j0 < cols
    want = xmat[j0] * inv_rms0 * wvec[j0]
    e = abs_float(rn_out[j0] - want)
    if e > rn_err
      rn_err = e
    j0 = j0 + 1
  if rn_err > 0.0001
    abort("rmsnorm err too large")

  // 3. cuBLAS GEMM vs tiled_gemm vs CPU reference (M=128, N=96, K=64)
  m = 128
  nn = 96
  kk = 64
  mut ha = array_filled(m * kk, 0.0)
  mut hb = array_filled(kk * nn, 0.0)
  mut idx = 0
  while idx < m * kk
    array_write(ha, idx, Float(((idx * 17) % 29) - 14) * 0.05)
    idx = idx + 1
  idx = 0
  while idx < kk * nn
    array_write(hb, idx, Float(((idx * 13) % 23) - 11) * 0.05)
    idx = idx + 1
  ga = must_ok(cuda.f32_from_array(dev, ha))
  gb = must_ok(cuda.f32_from_array(dev, hb))
  gc_cublas = must_ok(cuda.f32_zeros(dev, m * nn))
  gc_tiled = must_ok(cuda.f32_zeros(dev, m * nn))
  must_ok(cuda.gemm(dev, ga, gb, gc_cublas, m, nn, kk))
  must_ok(cuda.tiled_gemm(dev, ga, gb, gc_tiled, m, nn, kk))
  c_cb = must_ok(gc_cublas.to_array())
  c_tl = must_ok(gc_tiled.to_array())
  mut gemm_err = 0.0
  mut r_i = 0
  while r_i < m
    mut c_j = 0
    while c_j < nn
      mut acc = 0.0
      mut p = 0
      while p < kk
        acc = acc + ha[r_i * kk + p] * hb[p * nn + c_j]
        p = p + 1
      e_cb = abs_float(c_cb[r_i * nn + c_j] - acc)
      e_tl = abs_float(c_tl[r_i * nn + c_j] - acc)
      if e_cb > gemm_err
        gemm_err = e_cb
      if e_tl > gemm_err
        gemm_err = e_tl
      c_j = c_j + 1
    r_i = r_i + 1
  if gemm_err > 0.001
    abort("gemm/tiled_gemm err too large")

  // 4. 4-bit dequant_unpack (1024 words = 8192 weights, group_size=32)
  n_words = 1024
  mut pwords: List[Int] = []
  mut wi = n_words - 1
  while wi >= 0
    pwords = [0xBA987654] + pwords
    wi = wi - 1
  n_groups = (n_words * 8) / 32
  mut sc_arr = array_filled(n_groups, 0.0)
  mut gi = 0
  while gi < n_groups
    array_write(sc_arr, gi, 0.25 + Float(gi % 5) * 0.125)
    gi = gi + 1
  gpk = must_ok(cuda.u32_from_list(dev, pwords))
  gsc = must_ok(cuda.f32_from_array(dev, sc_arr))
  gdq = must_ok(cuda.f32_zeros(dev, n_words * 8))
  must_ok(cuda.dequant_unpack(dev, gpk, gsc, gdq, 32))
  dq_out = must_ok(gdq.to_array())
  mut dq_err = 0.0
  mut di = 0
  while di < n_words * 8
    q = Float((di % 8) - 4)
    want = q * sc_arr[di / 32]
    e = abs_float(dq_out[di] - want)
    if e > dq_err
      dq_err = e
    di = di + 1
  if dq_err > 0.00001
    abort("dequant_unpack err")

  print("  [PASS] vec_add/saxpy/scale(err=" + float_text(err_vec) + ") dot/sum OK softmax(err=" + float_text(sm_err) + ") rmsnorm(err=" + float_text(rn_err) + ") gemm/tiled(err=" + float_text(gemm_err) + ") dequant4(err=" + float_text(dq_err) + ")")

  gx.free()
  gy.free()
  gout.free()
  gmx.free()
  gmw.free()
  gmo.free()
  ga.free()
  gb.free()
  gc_cublas.free()
  gc_tiled.free()
  gpk.free()
  gsc.free()
  gdq.free()
  dev.close()

bench_gpu(id: Int) -> Unit
  dev = must_ok(cuda.open(id))
  st = must_ok(cuda.open_stream(dev))

  // Non-zero, non-compressible GPU initializers (defeats zero-compression & zero-FPU shortcuts!)
  init_f32_src = "extern \"C\" __global__ void thea_init_f32(float *out, long long n, long long seed) {\n  long long i = (long long)blockIdx.x * blockDim.x + threadIdx.x;\n  if (i < n) {\n    unsigned int h = (unsigned int)i * 1664525u + (unsigned int)seed * 1013904223u;\n    out[i] = 0.001f * (float)(h & 255u) + 0.1f;\n  }\n}\n"
  init_u32_src = "extern \"C\" __global__ void thea_init_u32(unsigned int *out, long long n, long long seed) {\n  long long i = (long long)blockIdx.x * blockDim.x + threadIdx.x;\n  if (i < n) out[i] = 0x13579bdfu ^ ((unsigned int)i * 2654435761u + (unsigned int)seed);\n}\n"
  k_init_f32 = must_ok(cuda.compile_cuda_c(dev, "thea_init_f32", init_f32_src))
  k_init_u32 = must_ok(cuda.compile_cuda_c(dev, "thea_init_u32", init_u32_src))

  // Benchmark 1: SAXPY bandwidth on NON-ZERO data (16M floats = 201.3 MB traffic)
  bn = 16777216
  bx = must_ok(cuda.f32_zeros(dev, bn))
  by = must_ok(cuda.f32_zeros(dev, bn))
  bo = must_ok(cuda.f32_zeros(dev, bn))
  must_ok(cuda.launch_1d_stream(st, k_init_f32, bn, [bx.raw()], [bn, 1]))
  must_ok(cuda.launch_1d_stream(st, k_init_f32, bn, [by.raw()], [bn, 2]))
  must_ok(cuda.saxpy_stream(st, 2.0, bx, by, bo))
  must_ok(cuda.stream_sync(st))
  reps = 20
  ev0 = must_ok(cuda.record_event(st))
  mut it = 0
  while it < reps
    must_ok(cuda.saxpy_stream(st, 2.0, bx, by, bo))
    it = it + 1
  ev1 = must_ok(cuda.record_event(st))
  must_ok(cuda.wait(ev1))
  sax_ms = must_ok(cuda.elapsed_ms(ev0, ev1)) / Float(reps)
  sax_gbs = (Float(bn) * 12.0) / (sax_ms * 1000000.0)
  sax_chk = must_ok(cuda.reduce_sum(dev, bo))
  if not (sax_chk > 1000000.0)
    abort("SAXPY non-zero benchmark sanity check failed")
  must_ok(cuda.close_event(ev0))
  must_ok(cuda.close_event(ev1))
  bx.free()
  by.free()
  bo.free()

  // Benchmark 1b: dequant_unpack on NON-ZERO high-entropy packed data (4M words -> 32M float32)
  uw = 4194304
  n_sc = (uw * 8) / 32
  bpk = must_ok(cuda.u32_zeros(dev, uw))
  bsc = must_ok(cuda.f32_zeros(dev, n_sc))
  buo = must_ok(cuda.f32_zeros(dev, uw * 8))
  must_ok(cuda.launch_1d(dev, k_init_u32, uw, [bpk.raw()], [uw, 7]))
  must_ok(cuda.launch_1d(dev, k_init_f32, n_sc, [bsc.raw()], [n_sc, 9]))
  must_ok(cuda.dequant_unpack(dev, bpk, bsc, buo, 32))
  must_ok(cuda.sync(dev))
  evd0 = must_ok(cuda.record_event(cuda.default_stream(dev)))
  mut di_b = 0
  while di_b < 20
    must_ok(cuda.dequant_unpack(dev, bpk, bsc, buo, 32))
    di_b = di_b + 1
  evd1 = must_ok(cuda.record_event(cuda.default_stream(dev)))
  must_ok(cuda.wait(evd1))
  deq_ms = must_ok(cuda.elapsed_ms(evd0, evd1)) / 20.0
  deq_gbs = (Float(uw) * 37.0) / (deq_ms * 1000000.0)
  deq_chk = must_ok(cuda.dot(dev, buo, buo))
  if not (deq_chk > 100000.0)
    abort("dequant_unpack non-zero benchmark sanity check failed")
  must_ok(cuda.close_event(evd0))
  must_ok(cuda.close_event(evd1))
  bpk.free()
  bsc.free()
  buo.free()

  // Benchmark 2: Tiled GEMM on NON-ZERO matrices (2048 x 2048 x 2048 = 17.18 GFLOP)
  tm = 2048
  ta = must_ok(cuda.f32_zeros(dev, tm * tm))
  tb = must_ok(cuda.f32_zeros(dev, tm * tm))
  tc = must_ok(cuda.f32_zeros(dev, tm * tm))
  must_ok(cuda.launch_1d_stream(st, k_init_f32, tm * tm, [ta.raw()], [tm * tm, 3]))
  must_ok(cuda.launch_1d_stream(st, k_init_f32, tm * tm, [tb.raw()], [tm * tm, 4]))
  must_ok(cuda.tiled_gemm_stream(st, ta, tb, tc, tm, tm, tm))
  must_ok(cuda.stream_sync(st))
  ev2 = must_ok(cuda.record_event(st))
  mut ti = 0
  while ti < 5
    must_ok(cuda.tiled_gemm_stream(st, ta, tb, tc, tm, tm, tm))
    ti = ti + 1
  ev3 = must_ok(cuda.record_event(st))
  must_ok(cuda.wait(ev3))
  tiled_ms = must_ok(cuda.elapsed_ms(ev2, ev3)) / 5.0
  tiled_tflops = (2.0 * Float(tm) * Float(tm) * Float(tm)) / (tiled_ms * 1000000000.0)
  tiled_chk = must_ok(cuda.reduce_sum(dev, tc))
  if not (tiled_chk > 1000000.0)
    abort("tiled_gemm non-zero benchmark sanity check failed")
  must_ok(cuda.close_event(ev2))
  must_ok(cuda.close_event(ev3))
  ta.free()
  tb.free()
  tc.free()

  // Benchmark 3: cuBLAS SGEMM on NON-ZERO matrices (4096 x 4096 x 4096 = 137.44 GFLOP)
  cm = 4096
  ca = must_ok(cuda.f32_zeros(dev, cm * cm))
  cb = must_ok(cuda.f32_zeros(dev, cm * cm))
  cc_buf = must_ok(cuda.f32_zeros(dev, cm * cm))
  must_ok(cuda.launch_1d_stream(st, k_init_f32, cm * cm, [ca.raw()], [cm * cm, 5]))
  must_ok(cuda.launch_1d_stream(st, k_init_f32, cm * cm, [cb.raw()], [cm * cm, 6]))
  must_ok(cuda.gemm_stream(st, ca, cb, cc_buf, cm, cm, cm))
  must_ok(cuda.stream_sync(st))
  ev4 = must_ok(cuda.record_event(st))
  mut ci = 0
  while ci < 10
    must_ok(cuda.gemm_stream(st, ca, cb, cc_buf, cm, cm, cm))
    ci = ci + 1
  ev5 = must_ok(cuda.record_event(st))
  must_ok(cuda.wait(ev5))
  cublas_ms = must_ok(cuda.elapsed_ms(ev4, ev5)) / 10.0
  cublas_tflops = (2.0 * Float(cm) * Float(cm) * Float(cm)) / (cublas_ms * 1000000000.0)
  cublas_chk = must_ok(cuda.reduce_sum(dev, cc_buf))
  if not (cublas_chk > 10000000.0)
    abort("cuBLAS gemm non-zero benchmark sanity check failed")
  must_ok(cuda.close_event(ev4))
  must_ok(cuda.close_event(ev5))
  ca.free()
  cb.free()
  cc_buf.free()

  print("BENCH GPU " + number_text(id) + " [" + dev.name() + " " + dev.cc() + " NON-ZERO]: SAXPY(16M)=" + float_text(sax_gbs) + " GB/s (" + float_text(sax_ms) + " ms) | dequant4(32M)=" + float_text(deq_gbs) + " GB/s (" + float_text(deq_ms) + " ms) | tiled_gemm(2048)=" + float_text(tiled_tflops) + " TFLOP/s (" + float_text(tiled_ms) + " ms) | cuBLAS_gemm(4096)=" + float_text(cublas_tflops) + " TFLOP/s (" + float_text(cublas_ms) + " ms)")

  must_ok(cuda.close_stream(st))
  dev.close()

test_simultaneous_dual_gpu() -> Unit
  d0 = must_ok(cuda.open(0))
  d1 = must_ok(cuda.open(1))
  s0 = must_ok(cuda.open_stream(d0))
  s1 = must_ok(cuda.open_stream(d1))

  a0 = must_ok(cuda.f32_from_list(d0, [1.0, 2.0, 3.0, 4.0]))
  b0 = must_ok(cuda.f32_from_list(d0, [10.0, 20.0, 30.0, 40.0]))
  c0 = must_ok(cuda.f32_zeros(d0, 4))

  a1 = must_ok(cuda.f32_from_list(d1, [2.0, 0.0, 1.0, 3.0]))
  b1 = must_ok(cuda.f32_from_list(d1, [4.0, 5.0, 6.0, 7.0]))
  c1 = must_ok(cuda.f32_zeros(d1, 4))

  e0_start = must_ok(cuda.record_event(s0))
  e1_start = must_ok(cuda.record_event(s1))
  must_ok(cuda.saxpy_stream(s0, 3.0, a0, b0, c0))
  must_ok(cuda.gemm_stream(s1, a1, b1, c1, 2, 2, 2))
  e0_stop = must_ok(cuda.record_event(s0))
  e1_stop = must_ok(cuda.record_event(s1))

  must_ok(cuda.wait(e0_stop))
  must_ok(cuda.wait(e1_stop))
  t0 = must_ok(cuda.elapsed_ms(e0_start, e0_stop))
  t1 = must_ok(cuda.elapsed_ms(e1_start, e1_stop))

  r0 = must_ok(c0.to_list())
  r1 = must_ok(c1.to_list())
  if abs_float(r0[0] - 13.0) > 0.0001 or abs_float(r0[3] - 52.0) > 0.0001
    abort("Dual-GPU GPU 0 saxpy mismatch")
  if abs_float(r1[0] - 8.0) > 0.0001 or abs_float(r1[2] - 22.0) > 0.0001 or abs_float(r1[3] - 26.0) > 0.0001
    abort("Dual-GPU GPU 1 gemm mismatch")
  print("DUAL_GPU_CONCURRENT PASS: GPU0(" + d0.name() + ")=" + float_text(t0) + "ms [13,26,39,52] + GPU1(" + d1.name() + ")=" + float_text(t1) + "ms [[8,10],[22,26]]")

  must_ok(cuda.close_event(e0_start))
  must_ok(cuda.close_event(e0_stop))
  must_ok(cuda.close_event(e1_start))
  must_ok(cuda.close_event(e1_stop))
  must_ok(cuda.close_stream(s0))
  must_ok(cuda.close_stream(s1))
  a0.free()
  b0.free()
  c0.free()
  a1.free()
  b1.free()
  c1.free()
  d0.close()
  d1.close()

cnt = cuda.device_count()
if cnt < 1
  print("SKIP_NO_CUDA_GPU")
else
  mut gid = 0
  while gid < cnt
    verify_primitives_on_gpu(gid)
    gid = gid + 1
  if cnt >= 2
    test_simultaneous_dual_gpu()
  else
    print("SKIP_DUAL_GPU (only 1 CUDA GPU detected)")
  gid = 0
  while gid < cnt
    bench_gpu(gid)
    gid = gid + 1
  print("SUITE34_PASS")
''', encoding="utf-8")

    compile_thea(src, exe)
    res = run_cmd([str(exe)])
    print(res.stdout.strip(), flush=True)
    if gpu_count >= 2:
        assert "DUAL_GPU_CONCURRENT PASS" in res.stdout
    assert "SUITE34_PASS" in res.stdout


def detect_cuda_hardware() -> tuple[bool, str]:
    if sys.platform != "win32":
        return False, "cuda_windows.py targets native Windows x86-64"
    if shutil.which("ptxas") is None:
        return False, "ptxas not found on PATH"
    nvidia_smi = shutil.which("nvidia-smi")
    if nvidia_smi is None:
        return False, "nvidia-smi not found on PATH (no NVIDIA CUDA GPU detected)"
    probe = subprocess.run([nvidia_smi, "-L"], capture_output=True, text=True, timeout=15)
    if probe.returncode != 0 or not probe.stdout.strip():
        return False, "no NVIDIA CUDA GPU detected"
    return True, ""


def main() -> int:
    ok, reason = detect_cuda_hardware()
    if not ok:
        print(f"SKIP: {reason}; skipping live Windows CUDA suite.", flush=True)
        return 0
    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="thea-cuda-device-suite-") as td:
        work = Path(td)
        gpu_count = suite1_and_2_thea_kernels(work)
        if gpu_count < 1:
            print("SKIP: CUDA runtime reported 0 GPUs; skipping live Windows CUDA suite.", flush=True)
            return 0
        suite3_and_4_primitives_dualgpu_bench(work, gpu_count)
    dt = time.perf_counter() - t0
    mode = f"{gpu_count} CUDA GPU{'s' if gpu_count != 1 else ''}"
    print(f"\nALL LIVE CUDA DEVICE SUITES PASSED ON {mode} ({dt:.2f}s)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
