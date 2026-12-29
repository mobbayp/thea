# Numerical Computing and Deep Learning (`numthea` & `thorch`)

## NumThea (`import numthea`)

Native numerical computing, linear algebra, FFT, optimization, and tabular data library ([`library/numthea/`](../../library/numthea/)).

| Module | Highlights |
| --- | --- |
| `numthea.ndarray` | Strided N-D `NDArray` over `Array[Float]` with zero-copy views (`reshape`, `transpose`, `slice_axis`, `broadcast_to`), broadcasting, `+ - * /`, comparisons/masks, axis reductions (`cumsum_axis`, `cumprod_axis`), `einsum`, sorting (`sort_1d`, `argsort_1d`, `unique_1d`), and `array_matmul` |
| `numthea.linalg` | `matmul`, `matvec`, `dot`, `trace`, `det`, `solve` (LU), `inv`, `cholesky`, `qr`, `eig_symmetric`, `svd`, `lstsq`, `pinv`, `norm_fro`, `cond` |
| `numthea.fft` | Arbitrary-length O(N log N) `fft` / `ifft` (Radix-2 + Bluestein), `rfft` / `irfft`, `fftshift`, `convolve1d`, `correlate1d`, Hann/Hamming/Blackman windows |
| `numthea.stats` | `median`, `quantile`, `percentile`, `cov`, `corrcoef`, `histogram`, `zscore`, `softmax`, `logsumexp` |
| `numthea.optimize` | `polyfit`, `poly_roots_*`, `bisect`, `brentq`, `newton`, `minimize_bfgs`, `minimize_gd`, `simpson`, `gauss_legendre` |
| `numthea.random` | Deterministic SplitMix64 + Xoshiro256** PRNG (`uniform`, `normal`, `randint`, `permutation`, `kaiming_uniform`, `xavier_uniform`) |
| `numthea.io_npy` | Pure-Thea NumPy `.npy` (v1/v2, `<f8`/`<f4`/`<i8`/`<i4`) and `.npz` serialization |
| `numthea.dataframe` | Columnar `DataFrame` (`FloatCol`, `IntCol`, `StrCol`), CSV & JSON I/O, filtering, sorting, `group_agg`, hash joins (`join_inner`, `join_left`), `to_ndarray` |
| `numthea.backend_cuda` | Resident FP64 CUDA arrays (`open`, `upload`, `download`, `empty`, `borrow_buffer`, `affine`, `axpy`, `matmul`, `sum`, plus enqueue-only `*_into` variants and `sum_workspace_size`, `free`, `close`). See also `numthea.cuda_fft` and `numthea.cuda_scan` in [cuda.md](cuda.md). |

*(Scalar math names like `sqrt`, `exp`, `sin` are language builtins; on `NDArray` call them as methods `a.sqrt()` or prefixed functions `nd_sqrt(a)`.)*

## Thorch (`import thorch`)

Native deep learning library ([`library/thorch/`](../../library/thorch/)) with CPU autograd, explicit Apple Silicon Metal and NVIDIA CUDA backends, and cross-device `.safetensors` checkpoint exchange.

| Module(s) | Purpose |
| --- | --- |
| `thorch.device` | `Device` (`Cpu()`, `Metal(i)`, `Cuda(i)`, `Hip(i)`), `cuda_available()`, `hip_available()` |
| `thorch.tensor` | `Tensor` over `Array[Float]` and `GradTape` reverse autograd (`conv1d/2d`, `avg/max_pool2d`, `batch/layer/rms_norm`, `swiglu`, `rope`, `dropout`, `cross_entropy_loss`, `huber_loss`, `kl_div_loss`) |
| `thorch.nn` | `Linear`, `LayerNorm`, `RMSNorm`, `BatchNorm1d`, `Embedding`, `Conv1d`, `Conv2d`, `SwiGLU`, `GRUCell`, `GRU`, `MultiHeadAttention`, `TransformerBlock`, `MiniGPT` |
| `thorch.optim` | `SGDState`, `RMSpropState`, `AdamState`, `AdamWState`, gradient accumulation/scaling, cosine/warmup/one-cycle LR schedules |
| `thorch.data`, `thorch.safetensors` | Zero-copy `from_numthea`/`to_numthea`, `TensorDataset`, `DataLoader`, pure-Thea `.safetensors` (`F32`, `F64`, `F16`, `BF16`, `I64`) |
| `thorch.backend_metal` | GPU-resident `MetalTensor`, `MetalMLP`, and RoPE + GQA + SwiGLU `MetalMiniGPT` (`metal_gpt_init`, `metal_gpt_train_step`, `metal_gpt_forward`, `metal_gpt_generate`, `metal_gpt_state_dict`, `metal_gpt_load_state_dict`, `metal_gpt_close`) |
| `thorch.backend_cuda`, `cuda_ops`, `cuda_gpt` | `CudaContext`, `CudaTensor`, 25 base kernels, 32×32 tiled matmul, `CudaMLP`, `CudaMiniGPT`. `tc.cuda_open(0, true)` enables BF16 Tensor Core matmul (`sm_80+`) with FP32 accumulation (`thorch.cuda_mma`). |
| `thorch.cuda_attention`, `cuda_train_ops`, `cuda_reductions`, `cuda_argmax` | Causal GQA + RoPE with KV cache (`cuda_attention_with_cache`), SwiGLU/RMSNorm backward kernels, FP64-accumulated axis reductions (`cuda_sum/mean/min/max/var_axis` + `*_into`), and `cuda_argmax_final_row` / `cuda_sample_final_row` |
| `thorch.cuda_transformer`, `cuda_train`, `cuda_growth` | Shared dense transformer, training loop, and continual-growth updates |

### Checkpoint Exchange & Verification

`thorch.backend_metal` and `thorch.backend_cuda` use the same named `.safetensors` tensor layout (loading resets optimizer state on either backend).

```sh
# Apple Silicon Metal training & tensor suite
thea run --release tests/stdlib/thorch_metal_test.th

# Type-check CUDA Thorch suites on any host
thea check tests/thorch/cuda_mlp.th
thea check tests/thorch/cuda_attention.th
```
