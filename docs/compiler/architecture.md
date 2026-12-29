# Compiler Architecture, Runtime, Optimization, and Bootstrap

Thea is self-hosted in Thea ([`src/compiler/`](../../src/compiler/)) and compiles through a unified **LLVM 23** backend with optional **Direct-IR** and **LLVM OrcV2 LLJIT** fast-run engines. The dependency direction between language definitions and compiler internals is strictly one-way (`compiler -> language`).

## Source Layout

```text
src/
├── language/           # Language-owned AST, tokens, builtins, layout, SIMD, kernel & scope definitions
├── compiler/
│   ├── main.th         # Entry point (check, outline, llvm, llvm-library, c-header)
│   ├── build_cache.th  # Opt-in disk cache (THEA_CACHE_DIR / compiler-v2)
│   ├── outline.th      # Symbol outline emitter
│   ├── parsing/        # Lexer, recursive-descent parser, module loader, AST cache
│   ├── analysis/       # Type/trait/generic inference, incremental leaf recheck, ownership,
│   │                   # resource scopes, no_alloc/no_block, kernel & layout assertions
│   ├── ir/             # Lowering, closures, specialization, tail calls, constant loops,
│   │                   # scalar/general inlining, optimizer (prop/DCE/LICM/CSE), dead strip
│   └── codegen/
│       ├── device/     # Same-file Metal MSL, CUDA PTX 8.4/8.7, and HIP C++ lowering
│       └── llvm/       # Unified LLVM 23 IR emitter, FFI, debug (DWARF v5 LineTablesOnly),
│                       # loop versioning, and native runtime (runtime/thea_llvm_runtime.c)
└── bridge/ffi/         # C/OS bridge (sys.c, threads.c, callback_scope.c, cuda_bridge.c, bind_c.py)

tools/
├── cli/                # Native pure-Thea `thea` CLI driver (zero Python at runtime)
├── tooling.th          # Native `thea-tooling` (fmt, lint, doc, repl, lsp, doctor)
├── direct_ir_a64/      # Zero-LLVM AArch64 Mach-O / MAP_JIT backend (macOS ARM64)
├── direct_ir_x64/      # Zero-LLVM x86-64 ELF64 / PE32+ backend (Linux & Windows x86-64)
├── thea_fast_m6.c      # In-process LLVM OrcV2 LLJIT (macOS ARM64)
├── thea_fast_win.c     # In-process LLVM OrcV2 LLJIT (Windows x86-64)
└── build_{macos,linux,windows}.py   # 3-stage self-hosting bootstrap drivers
```

*(Note: [`src/runtime/bytecode/`](../../src/runtime/bytecode/) is retained as a standalone TBC2 reader/VM reference; `thea-compiler` no longer emits `.tbc` bytecode or C source.)*

## Compilation Pipeline

```text
Source (.th / .thea)
  ├──▶ parsing/          Module graph + AST (+ optional syntax cache)
  ├──▶ analysis/         Types, traits, generics, ownership, resource scopes, no_alloc/no_block
  ├──▶ ir/               Typed IR, closure conversion, specialization, IR optimizer, dead strip
  ├──▶ codegen/device/   Same-file Metal MSL / CUDA PTX / HIP C++ embedded in IR
  └──▶ codegen/llvm/     Target LLVM 23 IR (.ll)
         ├──▶ AOT        Clang/LLD (-O0 dev or -O3 + optional ThinLTO) -> exe / .o / .a / .dylib / .so / .dll + .h
         ├──▶ Direct-IR  Zero-LLVM JIT (thea-direct-a64 on macOS ARM64; optional thea-direct-x64 on x86-64)
         └──▶ LLJIT      In-process LLVM OrcV2 (thea-fast-m6 on macOS; thea-fast-win.exe on Windows)
```

## LLVM 23 Backend and Native Runtime

[`src/compiler/codegen/llvm/`](../../src/compiler/codegen/llvm/) targets **macOS ARM64**, **Linux x86-64**, **Linux ARM64**, and **Windows x86-64**.

The runtime linked into native outputs consists of:

- **[`thea_llvm_runtime.c`](../../src/compiler/codegen/llvm/runtime/thea_llvm_runtime.c):** Strings, persistent lists, packed `Array[T]`, lock-free per-thread TLAB slab allocator (`256 KiB`–`4 MiB` slabs + large-node list) with LIFO `thea_ll_tlab_mark`/`rewind` reclamation (no tracing GC), ARM64 NEON / x86-64 AVX2 FP64 matmul kernels, portable tiled `thea_ll_host_accelerate_matmul`, file/process/math/time helpers, and panic/exit handling.
- **[`src/bridge/ffi/`](../../src/bridge/ffi/):** `sys.c` (OS/FS/sockets/TLS via dynamic OpenSSL `dlopen` on Linux), `threads.c` (POSIX/Win32 threads, atomics, mutexes, condvars, channels), `callback_scope.c` (64-slot closure trampoline table), and `cuda_bridge.c` (dynamic `libcuda`/`nvcuda`, NVRTC, cuBLAS).
- **Library adapters:** `library/memory/{arena,owned_buffer}.c`, `library/metal/{thea_metal_runtime.m,thea_metal_stub.c}`, plus Linux auto-linked `library/data/sqlite_adapter.c` and `library/net/http_adapter.c`.

## Fast-Run Execution Engines (Direct-IR vs. OrcV2 LLJIT)

For single-file `thea run <file.th>` with no compile flags and no `import`/`from`/`extern`/`c_call_*`/`c_varargs_*`/`c_callback`/`c_thread_entry`/`host_accelerate_matmul`/`asm`, [`tools/cli/compile.th`](../../tools/cli/compile.th) selects a fast path when available:

| Host | Default fast-run engine (`release` / `build_*.py`) | Automatic fallback |
| --- | --- | --- |
| macOS ARM64 | `thea-direct-a64` (zero-LLVM Direct-IR `MAP_JIT`) | `thea-fast-m6` (LLVM OrcV2 LLJIT; `THEA_LLVM_DYLIB` forces LLJIT) |
| Linux x86-64 | `thea-direct-x64` (zero-LLVM Direct-IR `mmap` JIT, CPUID-guarded) | Native `thea run --dev` (Clang + LLD) |
| Windows x86-64 | `thea-direct-x64.exe` + `thea_runtime_win.dll` (zero-LLVM `VirtualAlloc` JIT, CPUID-guarded) | `thea-fast-win.exe` (LLVM OrcV2 LLJIT; `THEA_LLVM_DLL` forces LLJIT) / `thea.exe run --dev` |
| Linux ARM64 | Native `--dev` build (Clang + LLD) | None (Direct-IR A64 is Darwin-only) |

Pass `--dev` to bypass any JIT and compile with Clang `-O0`. See [`tools/direct_ir_a64/README.md`](../../tools/direct_ir_a64/README.md) and [`tools/direct_ir_x64/README.md`](../../tools/direct_ir_x64/README.md) for standalone Direct-IR usage.

## IR and LLVM Optimizations

1. **IR passes ([`src/compiler/ir/`](../../src/compiler/ir/)):**
   - `constant_loops.th`: Unrolls small bounded constant-trip loops (`0..8` trips, bounded node budgets) and collapses affine recurrences.
   - `optimizer.th` (`speed` mode): Constant folding and power-of-two unsigned remainder strength reduction → `scalar_inlining.th` (up to 128 functions, ≤8 params, ≤24 nodes) → `inline_general_ir_program` → `prop_program` (copy/constant propagation) → re-fold → `tail_calls.th` (`eliminate_self_tail_calls`) → `dce_cfg_program` (CFG dead-code elimination) → `licm_program` (loop-invariant code motion) → `cse_program` (common subexpression elimination) → `dead_bind_program` → final re-fold. (`debug` mode runs fold → scalar inline → fold only.)
   - `dead_strip.th`: Indexed reachability pass removing unreferenced imported functions and unused `@lang:` helpers.
2. **LLVM loop versioning ([`llvm_loop_opt.th`](../../src/compiler/codegen/llvm/llvm_loop_opt.th)):** Hoists provably sound bounds, overflow, accumulator, and output-cursor guards out of counted `Array` loops so LLVM 23 `-O3` can auto-vectorize cleanly while preserving exact trap semantics on failure.
3. **LLVM 23 `-O3` and ThinLTO (`--release`, `--lto`):** Target lowering, register allocation, SIMD vectorization, and cross-module inlining against runtime bitcode.

## Self-Hosting Bootstrap

Thea checks in **no** prebuilt compiler binaries and has no C++ Stage 0. Every host builds from source to a verified 3-stage fixed point (`stage2.ll == stage3.ll` byte-for-byte):

1. **Stage 1 (cold seed):** [`tools/linux_recovery_host.py`](../../tools/linux_recovery_host.py) interprets `src/compiler/main.th` once to emit `stage1.ll`, which LLVM 23 Clang links into `thea-compiler-stage1`.
2. **Stage 2 (native self-compile):** `thea-compiler-stage1` compiles `src/compiler/main.th` into `stage2.ll` and links `thea-compiler` (with `-O3`; ThinLTO defaults on for macOS, conditional on version-matched `ld.lld` for Linux, and opt-in `--lto` for Windows).
3. **Stage 3 (fixed-point proof):** Stage 2 compiles `src/compiler/main.th` into `stage3.ll` and asserts identical SHA-256 digests (`stage2.ll == stage3.ll`).
4. **Native CLI & tooling:** Stage 2 compiles `tools/cli/main.th` (`thea`), `tools/tooling.th` (`thea-tooling`), and host-specific JIT helpers (`thea-direct-a64` + `thea-fast-m6` on macOS; `thea-direct-x64` on Linux x86-64; `thea-direct-x64.exe` + `thea_runtime_win.dll` + `thea-fast-win.exe` on Windows).

Run `make self-host` (macOS/Linux) or `python tools\build_windows.py --self-host` (Windows). Release archives are built and verified with `python3 tools/package_release.py --version 0.1.0 --verify`, shipping zero Python at runtime alongside the compiled binaries, `library/`, runtime objects, debugger scripts (`tools/debug/`), and allowlisted runtime C rebuild sources.
