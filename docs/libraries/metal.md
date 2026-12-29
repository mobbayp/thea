# Apple Silicon Metal Compute (`import metal`)

Thea compiles same-file compute kernels to Metal Shading Language (MSL) and runs them on Apple Silicon through [`library/metal/metal.th`](../../library/metal/metal.th) and [`library/metal/thea_metal_runtime.m`](../../library/metal/thea_metal_runtime.m) (auto-linked with `-framework Metal -framework Foundation` on macOS). On Linux and Windows, [`library/metal/thea_metal_stub.c`](../../library/metal/thea_metal_stub.c) links automatically with `metal.available() == false`.

`import metal` is a **compute-only** package (there are no render/texture/window stages).

## Quick Example

```thea
import metal
from option import Result, Ok, Err

add_one(t: metal.Thread, values: metal.U32Buf, count: Int) -> Unit
  if t.x < count
    values.set(t.x, values[t.x] + U32(1))

main() -> Result[Unit, String]
  dev = metal.open()?
  defer dev.close()
  buf = metal.u32_zeros(dev, 1024)?
  defer buf.free()
  k = metal.load_kernel(dev, metal.kernel(add_one))?
  defer k.free()
  metal.launch_1d(dev, k, 1024, [buf.raw()], [1024])?
  print(buf.get_host(0))  // 1
  Ok(unit)
```

See [`examples/device/metal_compute.th`](../../examples/device/metal_compute.th), [`metal_profile.th`](../../examples/device/metal_profile.th), [`metal_tiled.th`](../../examples/device/metal_tiled.th), and [`metal_bytes.th`](../../examples/device/metal_bytes.th).

## Host API Highlights

- **Lifecycle & memory:** `metal.available()`, `metal.open()`, `dev.close()`, `metal.f32_from_array`, `metal.f32_zeros`, `metal.u32_zeros`, `metal.to_f32_array`, `MetalF32` / `MetalU32` (`get_host`, `set_host`, `read_f32`, `write_f32`, `to_array`, `to_list`, `fill_zero`, `copy_to`, `free`), `metal.zero_buffer`, `metal.copy_buffer`.
- **Kernels & dispatch:** `metal.kernel(fn)` / `metal.msl(fn)` (inspect generated MSL), `metal.load_kernel(dev, src)`, `launch_1d`, `launch_groups`, `launch_1d_async` (returns `Command` with `wait()`, `elapsed_ms()`, `close()`), and zero-malloc fixed-arity dispatchers (`dispatch_{4,6,8}b_4i_2f`, `launch_{4,6,8}b_4i_2f`, `launch_groups_9buf_4i_2f`).
- **Command batching:** `begin_batch` / `end_batch` / `batch_depth` / `command_batch` / `batch_encode_{4,6,8}b_4i_2f` coalesce dispatches into a single command buffer and transparently flush before host reads/writes.
- **Built-in GEMM:** `metal.tiled_gemm` / `metal.gemm` execute hardware `simdgroup_float8x8` 64×64 tiled matrix multiplication (128 threads/threadgroup, serpentine band swizzling, 0 bytes threadgroup SRAM).

## Runtime & MSL ABI

[`src/compiler/codegen/device/metal_msl.th`](../../src/compiler/codegen/device/metal_msl.th) lowers kernels directly to MSL compiled live via `[MTLDevice newLibraryWithSource:options:error:]`:

- **Entry & bindings:** Function name is the kernel's short Thea name. Buffer slots **`0..15`** hold typed `device T *bufN` pointers (max 16 buffers). Slot **`16`** holds `constant TheaMetalParams &thea_params` (`long ints[32]`, `float floats[32]`, `ulong int_count`, `ulong float_count`, `ulong buf_lens[16]`). Dynamic shared memory binds at `threadgroup(0)` (16-byte aligned).
- **PSO cache:** Flat C cache keyed by 64-bit hash + full source check under `os_unfair_lock` (`MTLMathModeSafe` default, `MTLMathModeFast` opt-in).
- **Deferred GPU blit zero-fill:** Buffers `>= 512 KiB` defer zero-fill to an async GPU blit encoder (batching up to 2 GiB, auto-flushing every 64 MiB freed, with FIFO backpressure capped at 4 in-flight command buffers / 256 MiB).
- **Residency (macOS 15+):** Automatic `MTLResidencySet` tracking, committed on dispatch or after 16 removals / 64 MiB freed.
- **C ABI:** 43 direct `thea_metal_*` C functions exported by `thea_metal_runtime.m` and mirrored by `thea_metal_stub.c` (verified by `tests/gpu/dual_gpu_autolink.py`).

## Higher-Level Metal Modules (`library/metal/`)

| Module | Purpose |
| --- | --- |
| `metal.profiling` | `trace_json(commands)` — Chrome Trace JSON export from `metal.elapsed_ms(cmd)` |
| `metal.linalg` | GPU linear algebra helpers |
| `metal.metal_tensor` | Resident FP32/FP16 Metal tensor operations |
| `metal.metal_nn` | Embedded-MSL neural ops (`MSL_SG_FP16_GEMM`, `MSL_SILU_FWD`, `MSL_ADAMW`, etc.) |
| `metal.metal_quant` | Quantized GPU storage and dequantization kernels |
| `metal.metal_raytrace` | Metal compute ray-tracing helpers |
| `metal.metal_continual` | Continual-learning GPU kernels |

Verify on Apple Silicon with `make test-gpu` or `python3 tests/gpu/metal_core.py` (runs under `MTL_DEBUG_LAYER=1` and `MTL_SHADER_VALIDATION=1`).
