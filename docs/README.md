# Thea Documentation

[Get started](getting-started.md) · [Tokenizer benchmark](benchmarks/tokenizer.md)

## Language

- [Grammar & Language Reference](language/grammar.md) — syntax, types, traits, generics, modules, and builtins
- [Memory & Scoped Resources](language/memory.md) — TLAB allocation, scoped rewind, arenas, `owned_buffer`, `typed_buffer`, and `ByteQueue`
- [FFI & Native Libraries](language/ffi.md) — `extern "C"`, `export extern "C"`, C headers, raw memory intrinsics, callbacks, and `thea bind-c`
- [GPU Kernels](language/kernels.md) — same-file `import metal`, `import cuda`, and `import hip` kernels
- [Freestanding & `no_alloc`](language/freestanding.md) — `no_alloc`, `no_block`, `StaticBytes`, `layout_assert`, bounded spans, and MMIO

## Compiler & Tooling

- [Compiler Architecture](compiler/architecture.md) — pipeline, LLVM 23 backend and runtime, Direct-IR vs. LLJIT, IR/LLVM optimizations, and 3-stage self-hosting
- [Projects & Caching](compiler/projects.md) — `thea.toml` v2, workspaces, `thea.lock`, C sources, JSON diagnostics, and `THEA_CACHE_DIR`
- [Testing](compiler/testing.md) — `tests/run.py`, Makefile targets, release verification, and upstream interop tests

## Standard Library (`library/`)

- [Library Overview](libraries/overview.md) — complete index of all 125 modules plus core, collections, data, sys, net, math/BLAS, and gfx/UI guides
- [Concurrency](libraries/concurrency.md) — `threads` (atomics, mutexes, condvars, channels, `spawn_typed`), `tasks` (`ThreadPool` parallelism), and `async_io`
- [Metal Compute (`import metal`)](libraries/metal.md) — Apple Silicon live MSL runtime, C/MSL ABI, batching, `tiled_gemm`, and `metal_*` packages
- [CUDA & HIP (`import cuda`, `import hip`)](libraries/cuda.md) — NVIDIA PTX 8.4/8.7, NVRTC, cuBLAS, `cuda_fft`, `cuda_scan`, `cuda_ode`, `cuda_*` packages, and HIP
- [NumThea & Thorch](libraries/ml.md) — `numthea` ND arrays, linalg, FFT, optimization, DataFrames, and `thorch` tensors, autograd, layers, Metal & CUDA training

## Benchmarks

- [Tokenizer Benchmark](benchmarks/tokenizer.md) — Thea vs. C++20 BPE results and [raw samples](benchmarks/tokenizer-samples.csv)
- [Reproducing CPU Benchmarks](benchmarks/cpu.md) — cross-language CPU suites, shared-library kernels, workers, compiler scaling, and light-path integration
