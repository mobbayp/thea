# NVIDIA CUDA & AMD HIP (`import cuda`, `import hip`)

Thea compiles same-file compute kernels to **NVIDIA PTX 8.4 / 8.7** (`import cuda`) and **HIP C++** (`import hip`), loading GPU drivers dynamically at runtime with no compile-time CUDA/ROCm SDK dependency.

## CUDA Runtime & Kernel Compilation (`import cuda`)

[`library/cuda/cuda.th`](../../library/cuda/cuda.th) and [`src/bridge/ffi/cuda_bridge.c`](../../src/bridge/ffi/cuda_bridge.c) load `libcuda.so` on **Linux x86-64** and `nvcuda.dll` on **Windows x86-64** (plus optional NVRTC `libnvrtc`/`nvrtc64_130_0.dll` and cuBLAS `libcublas`/`cublas64_13.dll`):

- **Compile-time entries:**
  - `cuda.kernel(fn)` / `cuda.ptx(fn)` — FP64 PTX 8.4 (`sm_80`)
  - `cuda.kernel_f32(fn)` / `cuda.ptx_f32(fn)` — IEEE FP32 PTX 8.4 (`sm_80`)
  - `cuda.kernel_f32_fast(fn)` / `cuda.ptx_f32_fast(fn)` — fast-math FP32 PTX
  - `cuda.kernel_sm89(fn)` / `cuda.ptx_sm89(fn)` — Ada Lovelace (`sm_89`, PTX 8.4)
  - `cuda.kernel_sm120(fn)` / `cuda.ptx_sm120(fn)` — Blackwell (`sm_120`, PTX 8.7)
- **Live CUDA C & cuBLAS:** `nvrtc_available`, `compile_cuda_c`, `nvrtc_ptx`, `cublas_available`, `gemm`, `gemm_stream`, `tiled_gemm`.
- **Buffers & streams:** Raw `cuda.alloc` (`"f32"`, `"f64"`, `"bf16"`, `"u32"`, `"i64"`), typed buffers (`GpuF32`, `GpuF64`, `GpuU32`, `GpuI64`), `upload_*` / `download_*`, `zero_buffer` / `zero_buffer_async` / `fill_zero` / `fill_zero_async`, `copy_buffer` / `copy_buffer_async`, `open_stream`, `stream_sync`, `stream_wait_event`, `wait`, `elapsed_ms`, `vram_info` / `vram_used_bytes` / `device_info`.
- **Dispatch & built-ins:** `submit`, zero-alloc fixed-arity launchers (`launch_{4,6,8}b_4i_2f`, `launch_stream_*`, `launch_1d_*`, `launch_groups_*`), and built-in kernels (`vec_add`, `saxpy`, `scale`, `reduce_sum`, `dot`, `softmax`, `rmsnorm`, `dequant_unpack`).
- *(Note: CUDA Graph capture (`cuda.Graph` / `cuda.capture`) and stream-ordered memory pools are not implemented in the current `cuda_bridge.c` runtime; `cuda.open_ordered` is an alias for `cuda.open`.)*

Inspect generated PTX on any host without a GPU:

```sh
thea build examples/cuda/shader.th -o build/cuda-shader --release
./build/cuda-shader --ptx
```

## CUDA Scientific & Higher-Level Modules

| Module | Bare import | Purpose |
| --- | --- | --- |
| `library/cuda/cuda_tensor.th` | `cuda_tensor` | Resident CUDA tensors and ops |
| `library/cuda/cuda_nn.th` | `cuda_nn` | CUDA neural-network kernels |
| `library/cuda/cuda_quant.th` | `cuda_quant` | Quantized storage & dequantization |
| `library/cuda/cuda_raytrace.th` | `cuda_raytrace` | CUDA ray-tracing kernels |
| `library/cuda/cuda_continual.th` | `cuda_continual` | Continual-learning CUDA kernels |
| `numthea.cuda_fft` | — | Power-of-two (`1..2^28`) 1D complex FP64 FFT (`open`, `upload`, `download`, `fft`, `ifft`, `fft_into`, `ifft_into`, `transform_buffers`, `free`, `close`). Forward uses negative exponential; inverse divides by `N`. |
| `numthea.cuda_scan` | — | FP64 inclusive/exclusive prefix sums via 512-tile shared-memory Blelloch scan (`open`, `workspace_size`, `cumsum`, `cumsum_into`, `close`). |
| `numerics.cuda_ode` | — | Fixed-step batched FP64 RK4 (`cuda_rk4_open`, `cuda_rk4_advance`, `cuda_rk4_reset_time`, `cuda_rk4_close`). Calls a user Thea derivative kernel with buffer 0 = state, buffer 1 = derivative, optional buffer 2 = stage clock (unless `autonomous = true`), int slots 0/1 = width/batch, float slots 0.. = constants; allocates `24 * batch * width + 16` bytes of workspace. |

## AMD ROCm / HIP (`import hip`)

[`library/cuda/hip.th`](../../library/cuda/hip.th) lowers same-file kernels via `hip.kernel(fn)` / `hip.hip_source(fn)` to HIP C++ source, compiles AMDGCN HSACO code objects dynamically via `libhiprtc` (`libhiprtc.so` / `hiprtc64.dll`), and launches them via `libamdhip64`. Device intrinsics (`load_f32/f64/i64/u32`, `store_*`, `hip.Thread`, `dim3`) mirror the explicit buffer-slot model.
