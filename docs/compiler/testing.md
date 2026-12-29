# Test Suites and Verification

Thea organizes its 29 automated verification suites across six categories under [`tests/`](../../tests/), orchestrated by [`tests/run.py`](../../tests/run.py) and the top-level [`Makefile`](../../Makefile).

## Quick Commands

```sh
make self-host               # 3-stage byte-identical LLVM IR self-host proof
make test                    # Check all examples + core example, stdlib & tooling suites
make test-launcher           # Zero-Python bin/thea launcher & Make dispatch suite
make test-gpu                # GPU verification suites supported on the current host

python3 tests/run.py --list  # List all 29 suites and host support
python3 tests/run.py         # Run all suites supported on the current host
python3 tests/run.py --suite compiler runtime stdlib cli gpu packaging --fail-fast
```

## Registered Suites (`tests/run.py`)

### `tests/compiler/`

| Suite | Hosts | Coverage |
| --- | --- | --- |
| [`release_matrix.py`](../../tests/compiler/release_matrix.py) | macOS, Linux, Windows | Four execution modes vs. Python answers, static errors, runtime traps, and compiler cache invalidation |
| [`soundness.py`](../../tests/compiler/soundness.py) | macOS, Linux, Windows | `stack_array`/`no_alloc` soundness, borrow/span aliasing, tail calls, SIMD div traps, `cpu_halt`, `export extern "C"` ABI, loop versioning, Metal MSL diagnostics |
| [`differential.py`](../../tests/compiler/differential.py) | macOS ARM64 | Multi-tier parity across LLVM `-O0`/`-O2`/`-O3`, ASan/UBSan, Direct-IR A64, LLJIT |
| [`diagnostics_fuzz.py`](../../tests/compiler/diagnostics_fuzz.py) | macOS ARM64 | Deterministic diagnostics, compiler fuzzing, LLVM/LLJIT parity, Metal regressions |
| [`direct_ir_a64.py`](../../tests/compiler/direct_ir_a64.py) | macOS ARM64 | Zero-LLVM Direct-IR A64 Mach-O, `MAP_JIT`, NEON vectorization, parity with LLVM `-O3` |
| [`direct_ir_x64_linux.py`](../../tests/compiler/direct_ir_x64_linux.py) | Linux x86-64 (`--cross` anywhere) | Zero-LLVM Direct-IR x64 ELF64 verification and cross-host inspection |
| [`direct_ir_x64_win.py`](../../tests/compiler/direct_ir_x64_win.py) | Windows x86-64 | Zero-LLVM Direct-IR x64 PE32+ / `VirtualAlloc` JIT, AVX2/FMA3, parity |
| [`arm64_debuggers.py`](../../tests/compiler/arm64_debuggers.py) | macOS, Linux | Linux ARM64 checks plus LLDB and GDB pretty-printers (`tools/debug/`) |

### `tests/runtime/`

| Suite | Hosts | Coverage |
| --- | --- | --- |
| [`direct_and_ffi.py`](../../tests/runtime/direct_and_ffi.py) | macOS, Linux | `bind_c.py` layouts, condvar timeouts, C runtime ABI, libz, multithreaded processes, Direct-IR x64 regressions |
| [`threads_and_sdk.py`](../../tests/runtime/threads_and_sdk.py) | macOS, Linux, Windows | Threads, atomics, mutex/condvar, channels, typed buffers, `memory.mmio`, `tasks` |
| [`async_reactor.py`](../../tests/runtime/async_reactor.py) | macOS, Linux, Windows | Non-blocking `async_io` reactor, concurrent sockets, multi-threaded `tasks` |
| [`tls_poll_fs.py`](../../tests/runtime/tls_poll_fs.py) | macOS, Linux | TLS networking, multi-FD polling, atomic/safe FS ops, HIP compile/API checks |
| [`linux_x64.py`](../../tests/runtime/linux_x64.py) | Linux x86-64 / ARM64 | Linux LLVM `-O3`/ThinLTO, shared libs, stdlib systems, CUDA PTX emission |

### `tests/stdlib/`

| Suite | Hosts | Coverage |
| --- | --- | --- |
| [`layout.py`](../../tests/stdlib/layout.py) | macOS, Linux, Windows | Verifies all 125 `library/` modules, bare module aliases, and layout hygiene |
| [`core_stdlib.py`](../../tests/stdlib/core_stdlib.py) | macOS, Linux, Windows | `core_stdlib_test.th`, `gpu_host_check.th`, differential/negative checks, HTTP loopback |
| [`deep_differential.py`](../../tests/stdlib/deep_differential.py) | macOS, Linux, Windows | Python-oracle differential checks for bigints, collections, JSON/CSV/TOML/binary, regex, numerics, compression |

### `tests/cli/`

| Suite | Hosts | Coverage |
| --- | --- | --- |
| [`cli_and_install.py`](../../tests/cli/cli_and_install.py) | macOS, Linux | CLI surface, zero-Python execution, `tools/install.sh`, cross-platform parity |
| [`launcher.py`](../../tests/cli/launcher.py) | macOS, Linux | Zero-Python `bin/thea` mock-host dispatch and `Makefile` goals |
| [`package_manager.py`](../../tests/cli/package_manager.py) | macOS, Linux | `thea init/build/run/test/check`, transitive deps, `thea.lock` pinning & tamper checks |
| [`project_toml.py`](../../tests/cli/project_toml.py) | macOS, Linux | `thea.toml` v2 multi-target graphs, workspaces, `c_sources`, `--plan --json` |
| [`lsp_and_tooling.py`](../../tests/cli/lsp_and_tooling.py) | macOS, Linux | Native `thea lsp`, `thea fmt`, `thea doctor --json`, IR portability |
| [`tooling_hardening.py`](../../tests/cli/tooling_hardening.py) | macOS ARM64 | Formatter idempotency & semantic preservation, adversarial LSP fuzzing |
| [`agent_dx.py`](../../tests/cli/agent_dx.py) | macOS, Windows | MCP JSON-RPC server (`tools/thea_agent_mcp.py`), sandboxing, diagnostics |
| [`agent_mcp_gpu.py`](../../tests/cli/agent_mcp_gpu.py) | macOS, Windows | Seatbelt ACL isolation and structured GPU diagnostics over MCP |

### `tests/gpu/` and `tests/packaging/`

| Suite | Hosts | Coverage |
| --- | --- | --- |
| [`metal_core.py`](../../tests/gpu/metal_core.py) | macOS ARM64 | Live Apple Silicon Metal compute validation (`MTL_DEBUG_LAYER=1`, `MTL_SHADER_VALIDATION=1`) + CUDA static compile |
| [`dual_gpu_autolink.py`](../../tests/gpu/dual_gpu_autolink.py) | macOS ARM64 | Zero-flag Metal/CUDA auto-linking, pure-CPU cleanliness, `.dylib` dispatch, `thea_metal_stub.c` symbol parity |
| [`cuda_windows.py`](../../tests/gpu/cuda_windows.py) | Windows x86-64 (NVIDIA) | Live Windows CUDA PTX 8.4/8.7, `ptxas`, typed GPU buffers, cuBLAS/tiled GEMM, multi-GPU dispatch |
| [`release.py`](../../tests/packaging/release.py) | macOS, Linux, Windows | Validates all 4 `.github/workflows/*.yml`, reproducible archives, denylists, zero-Python isolated install |
| [`editor_linguist.py`](../../tests/packaging/editor_linguist.py) | macOS, Linux, Windows | VS Code extension, TextMate grammar, `.gitattributes`, and GitHub Linguist kit |

## Standalone Verification and Fixtures

- **Metal Thorch training test (not registered in `run.py`):** `thea run --release tests/stdlib/thorch_metal_test.th`
- **Upstream SQLite 3.46.1 & LZ4 1.10.0 interop:** `python3 tests/interop/upstream.py --download` (see [`tests/interop/README.md`](../../tests/interop/README.md))
- **Workloads correctness:** `python3 benchmarks/check_workloads.py`
- **Additional fixture directories:** `tests/language/`, `tests/errors/`, `tests/modules/`, `tests/thorch/`, `tests/ui/`, `tests/tooling/`, `tests/fixtures/`, `tests/benchmarks/`, `tests/compiler/{analysis,codegen,ir,parsing}/`, `tests/runtime/*.th`.
