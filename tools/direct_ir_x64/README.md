# Direct x86-64 backend for Thea

This C11 driver reads Thea's textual LLVM IR and emits x86-64 instructions
directly. It links no LLVM libraries. For `.th` and `.thea` inputs it runs
the sibling `thea-compiler llvm` with the selected target triple. Use
`--compiler` and `--library` to override the default paths.

| Target | Object or executable via `-o` | Native `--jit` or `--run` |
| --- | --- | --- |
| `linux` | ELF64 relocatable object for Clang or LLD | Linux x86-64, mmap and dlsym |
| `win64` | PE32+ executable with imports, unwind tables and base relocations | Windows x64, VirtualAlloc and RtlAddFunctionTable |

Windows defaults to `win64`. Linux and macOS default to `linux`. Both
`--target linux` and `--target=win64` work on all three hosts for file output.
For existing `.ll` inputs, use IR generated for the selected triple. The driver
does not rewrite target-specific declarations. JIT execution requires a
matching host and runs the program inside the driver process.

## Linux build and usage

Run these commands at the repository root. The build uses Clang for the
cached Linux runtime objects in `build/linux/obj`. Select GCC for the driver
with `--cc gcc`. The driver links libm, pthread and libdl. It uses `-rdynamic`
to expose the runtime to `dlsym(RTLD_DEFAULT, name)`.

```sh
python3 tools/direct_ir_x64/build.py
driver=build/linux/thea-direct-x64
"$driver" --jit --timing examples/direct_arguments.th -- alpha "two words"
"$driver" --run tools/direct_ir_x64/tests/linux/sysv.ll
"$driver" --target linux examples/closures.th -o build/linux/closures.o

obj=build/linux/obj
clang -fuse-ld=lld build/linux/closures.o "$obj/thea_llvm_runtime.o" \
  "$obj/callback_scope.o" "$obj/threads.o" "$obj/sys.o" \
  "$obj/owned_buffer.o" "$obj/arena.o" -lm -lpthread -ldl -o build/linux/closures
build/linux/closures
```

Omit `-fuse-ld=lld` to use the system linker. The ELF writer and loader
use the same symbol and relocation tables. AOT uses PC32 for local calls and
RIP-relative addresses, PLT32 for external calls and 64-bit relocations for
pointer initializers in writable data. The ELF stack marker requests a
non-executable stack. The JIT maps writable memory, resolves symbols and
applies relocations, then protects code and nearby import stubs as RX,
constants as read-only and mutable data as RW. It calls `main(argc, argv)`
without invoking a linker. Arguments after `--` follow the input path in
`argv`. Timing is printed to stderr.

The SysV emitter assigns integer and floating-point arguments independently,
spills excess arguments in source order and counts XMM arguments in AL for
variadic calls. Thea's Linux IR uses pointers for runtime strings and lists
(e.g. `thea_ll_print_str(ptr)` and `thea_ll_list_new(i64) -> ptr`). The backend
flattens nested Thea records into scalar arguments and returns small records
in registers, using a hidden result pointer for larger records. It also
recognizes an explicit LLVM `sret` pointer. The Linux backend diagnoses
unsupported `byval` copies, which Thea's runtime declarations do not use.

## Cross emission on macOS

```sh
python3 tools/direct_ir_x64/build.py
build/mac/thea-direct-x64 --target=linux examples/direct_functions.th -o build/mac/sample.o
build/mac/thea-direct-x64 --target win64 examples/direct_functions.th -o build/mac/sample.exe
```

## Instruction selection and fallback

In `--jit` / `--run` mode, the driver inspects host CPUID / XGETBV at runtime
so AVX, AVX2, FMA3, SSE4.1, POPCNT, BMI1, and LZCNT instructions are emitted
only when supported by the host CPU (falling back to SSE2 `sqrtsd`/`sqrtss`,
libm `fma`/`floor`/`ceil`/`trunc`, scalar loops, or `--fallback`). In AOT `-o`
mode, full x86-64 AVX2/FMA3 lowering remains enabled.

For `.th` / `.thea` JIT runs, `--fallback <path>` delegates unsupported IR
constructs (such as SIMD vectors) to an LLJIT driver (e.g. `thea-fast-win.exe`)
and `--fallback-dev <path>` delegates to `<thea> run --dev`. Both
`tools/build_linux.py` (on x86-64) and `tools/build_windows.py` build
`thea-direct-x64` automatically during `--self-host`.

The default keeps floating-point contraction disabled. Use `--fma` or
`-ffp-contract=fast` to enable contraction. Optimizations include loop
versioning for FP32 and FP64 vector operations, scalar and vector square root,
variable and immediate rotates, byte swaps, bit counts and exact-width
unsigned division and remainder. Use `--no-opt` to skip optional passes.

Both targets align the stack to 16 bytes before calls. Windows uses four
positional argument slots, 32 bytes of shadow space and callee-saved
XMM6 through XMM15. On Linux all XMM registers are caller-saved.

## Windows build

```cmd
REM Build the driver with Clang/lld or MSVC
tools\direct_ir_x64\build.bat

REM Build the driver and optional runtime DLL
python tools\direct_ir_x64\build.py --with-runtime
```

The driver is `build\win\thea-direct-x64.exe`. Programs that import
runtime modules such as `json`, `strings` or `crypto` need
`thea_runtime_win.dll` beside the executable.

## Windows usage

The default compiler is `<exe_dir>\thea-compiler.exe` and the default library
is `<exe_dir>\..\..\library`.

```cmd
build\win\thea-direct-x64.exe --jit --timing path\to\app.th
build\win\thea-direct-x64.exe --jit --fma --timing path\to\nbody.th
build\win\thea-direct-x64.exe path\to\app.th -o app.exe --timing
build\win\thea-direct-x64.exe --jit path\to\module.ll --no-opt
```

## Verification

On native Linux x86-64 the oracle builds the driver, emits real Thea LLVM IR,
checks the ELF headers, symbols and RELA records with Python and GNU readelf,
and links both the direct object and a Clang `-O3` reference. It compares raw
stdout, stderr and exit status against the JIT and the linked program. A
separate C caller and callback check mixed register and stack arguments,
external data and aggregate returns across object boundaries. The oracle
reports fresh-process wall time including execution for each JIT case and
checks that the median of the case medians is below 10 ms. This measurement
depends on the host and excludes Thea source compilation.

```sh
python3 tests/compiler/direct_ir_x64_linux.py --runs 5
```

The Linux oracle skips other hosts by default. Use `--cross` with a host
Thea compiler, `llvm-readobj` and `llvm-objdump` to inspect the same objects
without executing them. Use `--artifacts` to keep the IR, objects, header dumps
and disassembly.

```sh
python3 tests/compiler/direct_ir_x64_linux.py --cross --artifacts build/tmp/x64-elf
```

Run the Windows oracle on Windows x64.

```cmd
python tests\compiler\direct_ir_x64_win.py
```
