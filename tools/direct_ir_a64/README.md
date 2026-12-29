# Direct AArch64 backend for Thea (macOS Apple Silicon)

This C23 driver reads Thea's textual LLVM IR and emits AArch64 machine code
directly for macOS Apple Silicon (`arm64-apple-macosx`). It links no LLVM
libraries and requires no external assembler, linker, or `codesign` tool.

| Mode | Output / Execution | Runtime linkage |
| --- | --- | --- |
| `-o <out>` | Standalone PIE Mach-O arm64 executable with chained fixups and embedded ad-hoc SHA-256 `LC_CODE_SIGNATURE` | `libSystem.B.dylib` and sibling `libthea_runtime_mac.dylib` (when imported) |
| `--jit` | In-process `MAP_JIT` (`pthread_jit_write_protect_np`) execution with `dlopen`/`dlsym` | Resolves runtime symbols from `libthea_runtime_mac.dylib` and `libSystem` |

## Build and usage

Run these commands from the repository root (or inside `tools/direct_ir_a64`):

```sh
make -C tools/direct_ir_a64
build/mac/thea-compiler llvm examples/direct_functions.th build/mac/sample.ll library aarch64-apple-darwin speed none
build/mac/thea-direct-a64 --jit --time build/mac/sample.ll
build/mac/thea-direct-a64 --jit --compiler build/mac/thea-compiler --library library examples/direct_functions.th
build/mac/thea-direct-a64 build/mac/sample.ll -o build/mac/sample
build/mac/sample
```

The build produces:
- `build/mac/thea-direct-a64` — standalone direct IR-to-AArch64 compiler & JIT driver
- `build/mac/libthea_runtime_mac.dylib` — shared Thea LLVM runtime (`@rpath/libthea_runtime_mac.dylib`)

At runtime, `thea-direct-a64` searches `<exe_dir>/libthea_runtime_mac.dylib` and
`<exe_dir>/build/libthea_runtime_mac.dylib`, or accepts an explicit path via
`--runtime <path>`.

## CLI flags

```text
usage: thea-direct-a64 [--time|--timing] [--scalar] [--fma] [--runtime PATH]
                       [--compiler PATH] [--library DIR] [--fallback PATH]
                       [-o FILE | --jit | --run] INPUT.(ll|th) [-- ARGS...]
```

- `--jit` / `--run`: Map generated code into `MAP_JIT` memory and invoke `@main(argc, argv)` in-process. Arguments after `--` follow the input file in `argv`.
- `-o FILE`: Emit a standalone signed Mach-O arm64 executable (default `a.out` when neither `-o` nor `--jit`/`--run` is given).
- `--compiler PATH` / `--library DIR`: Compile a `.th` / `.thea` file directly via pipe without writing a temporary `.ll` file.
- `--fallback PATH`: Fallback LLVM LLJIT executable (e.g. `thea-fast-m6`) used transparently if an input uses an unsupported IR feature.
- `--time` / `--timing`: Print JSON stage timings (`read_ns`, `parse_ns`, `emit_ns`, `publish_ns`, `ready_ns`, `entry_ns`, `exec_ns`, `total_ns`) and codegen counters to stderr.
- `--scalar`: Disable NEON loop vectorization while keeping scalar lowering.
- `--fma`: Enable floating-point contraction (`fmadd`/`fmsub`/`fnmadd`/`fnmsub`). Contraction is disabled by default for strict IEEE-754 parity.
- `--runtime PATH`: Override the path to `libthea_runtime_mac.dylib`.

## Optimization & codegen

The backend implements SSA promotion (`mem2reg`), loop analysis, bounds-check
hoisting, strength reduction, NEON 128-bit FP32/FP64 loop vectorization, jump
tables for dense `switch` statements, scalar `fsqrt`/`ror`/bit-count lowering,
and strict AAPCS64 (Apple Darwin ABI) calling conventions.

## Verification

Build the AddressSanitizer + UndefinedBehaviorSanitizer driver and run the
macOS AArch64 oracle:

```sh
make -C tools/direct_ir_a64 sanitize
make -C tools/direct_ir_a64 test
```
