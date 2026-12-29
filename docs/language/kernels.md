# GPU Kernels

Thea keeps GPU vendor selection explicit in source imports: `import metal`, `import cuda`, and `import hip`. There is no generic `import gpu` abstraction — device memory, precision, synchronization, and target architectures remain visible in code while host logic and kernels live in the same `.th` file.

## How Same-File Kernels Work

[`src/compiler/codegen/device/device_lower.th`](../../src/compiler/codegen/device/device_lower.th) intercepts compile-time kernel entry calls after type checking, lowers the statically named Thea function to vendor device source, and embeds it into the host binary:

| Package | Compile-time entries | Target output | Runtime compilation |
| --- | --- | --- | --- |
| `import metal` | `metal.kernel(fn)`, `metal.msl(fn)` | Metal Shading Language (MSL) | Live via `[MTLDevice newLibraryWithSource:options:error:]` (Apple Silicon); links portable `thea_metal_stub.c` on non-macOS |
| `import cuda` | `cuda.kernel(fn)` / `ptx(fn)` (FP64 `sm_80`), `kernel_f32` / `ptx_f32`, `kernel_f32_fast` / `ptx_f32_fast`, `kernel_sm89` / `ptx_sm89` (PTX 8.4), `kernel_sm120` / `ptx_sm120` (PTX 8.7) | NVIDIA PTX 8.4 / 8.7 | Loaded dynamically via `libcuda.so` / `nvcuda.dll` (plus optional NVRTC for CUDA C and cuBLAS) |
| `import hip` | `hip.kernel(fn)`, `hip.hip_source(fn)` | HIP C++ source | Compiled dynamically via HIPRTC (`libamdhip64` / `libhiprtc`) |

All `*.kernel(...)` / `*.msl(...)` / `*.ptx(...)` / `*.hip_source(...)` calls require a statically named function (not a variable or closure). You can inspect emitted MSL/PTX/HIP source on any host without GPU hardware.

## Metal Compute Kernels (`import metal`)

Metal kernels return `Unit` and accept either **typed buffer parameters** or the low-level `(metal.Thread, metal.Bindings) -> Unit` signature:

```thea
import metal

add_one(t: metal.Thread, values: metal.U32Buf, count: Int) -> Unit
  if t.x < count
    values.set(t.x, values[t.x] + U32(1))
```

- **Typed buffer params:** `metal.F32Buf`, `F16Buf`, `I32Buf`, `U32Buf`, `I64Buf`, `U64Buf`, `U8Buf` (with `buf[i]`, `buf.get(i)`, `buf.set(i, v)`, `buf.len()`). Up to **16 buffer slots** (`0..15`), plus scalar parameters packed into `constant TheaMetalParams &thea_params [[buffer(16)]]`.
- **Bindings style:** `metal.load_f32(slot, idx)`, `metal.store_f32(slot, idx, v)`, `metal.int_arg(i)`, `metal.float_arg(i)`, `metal.buffer_length(slot)`.
- **Threadgroup memory & sync:** Dynamic `threadgroup(0)` shared memory (`metal.shared_load_f32`, `metal.shared_store_f32`, etc.), `metal.barrier()` (0 arguments), and `metal.atomic_add_u32` / `metal.shared_atomic_add_u32`.
- **Supported kernel math:** `abs_float`, `ln`, `sqrt`, `exp`, `exp2`, `log2`, `log10`, `sin`, `cos`, `tan`, `tanh`, `floor`, `ceil`, `round`, `trunc`, `pow`, `fmod`, `atan2`, `fma`, `rsqrt`.
- **Not supported inside MSL kernels:** Heap allocation, `String`, `List`, `FixedArray`, custom record/class construction, checked integer overflow traps, or automatic buffer bounds checks. Graphics/render/window stages are not part of `import metal`.
- For host lifecycle, batching, deferred blit, residency, `tiled_gemm`, and C/MSL ABI details, see [libraries/metal.md](../libraries/metal.md).

## CUDA Kernels (`import cuda`)

```thea
import cuda

scale_f32(t: cuda.Thread) -> Unit
  n = cuda.int_arg(0)
  alpha = cuda.float_arg(0)
  if t.x < n
    v = cuda.load_f32(0, t.x)
    cuda.store_f32(1, t.x, v * alpha)
  unit
```

- **Thread coordinates:** `t.x`, `t.y`, `t.z`, `t.bx`, `t.by`, `t.bz`, `t.tx`, `t.ty`, `t.tz`, `t.dx`, `t.dy`, `t.dz`.
- **Precision selection:** `cuda.kernel(fn)` emits FP64 (`f64`) PTX for `sm_80`; `cuda.kernel_f32(fn)` lowers `Float` arithmetic to IEEE FP32; `cuda.kernel_f32_fast(fn)` enables fast FP32 approximations (`fast_exp`, `fast_log`, `fast_sin`, `fast_cos`, `fast_rcp`, `fast_div`, `fma`); `kernel_sm89` and `kernel_sm120` target Ada Lovelace and Blackwell (`PTX 8.4` / `8.7`).
- **Memory & synchronization:** `cuda.load_{f32,f64,bf16,u32,i64}` / `cuda.store_*`, `cuda.load_ro_*` (read-only cache), shared memory (`shared_load_*`, `shared_store_*`, `shared_store_f64(cap, idx, val)`), `cuda.barrier()`, warp intrinsics (`lane_id`, `warp_ballot`, `warp_shfl_down_f32`, `warp_broadcast_u32`, `popc_u32`, `ctz_u32`), and `atomic_add_{u32,f32}`.
- For host APIs, streams, events, NVRTC, cuBLAS, `cuda_fft`, `cuda_scan`, `cuda_ode`, and `import hip`, see [libraries/cuda.md](../libraries/cuda.md).
