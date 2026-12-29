# Freestanding Contracts, `no_alloc`, and `no_block`

Thea provides compile-time allocation and blocking contracts (`no_alloc`, `no_block`), stack-scalarized `layout class` records, compile-time layout assertions, bounded byte-span loans, and volatile MMIO intrinsics.

## `no_alloc` and `no_block` Modifiers

Mark any non-generic module function `no_alloc`, `no_block`, or both (in either order). Both `thea check` and `thea build` trace calls transitively across branches, loops, recursive cycles, default arguments, and `defer` statements before optimization:

```thea
from collections import byte_ring

export extern "C" no_block no_alloc take(p: U64, size: U64) -> Int
  byte_ring.byte_ring_pop(p, size)
```

- **`no_alloc` enforces zero heap allocation:**
  - **Allowed:** Scalars (`Int`, `Float`, `F32`, `Bool`, exact-width `I8..I64`/`U8..U64`, `Unit`), SIMD (`F32x4`, `F32x8`, `F64x4`, `I32x4`), stack-scalarized `layout class`, `FixedArray`, `StaticBytes`, scalar `Optional[T]` / `Result[T, E]` (up to 6 scalar leaves), `stack_array(0..65536, init)` + `array_write`, `for` / `while` loops, bit-casts (`u64_bits`, `i64_bits`, `f32_bits`, `from_f32_bits`, `f64_bits`, `from_f64_bits`), hardware float math (`sqrt`, `abs_float`, `floor`, `ceil`, `trunc`), float-to-int conversions, `atomic_*`, `heap_alloc_count*`, raw C memory ops (`c_ptr_add`, `c_ptr_is_null`, `c_load_*`, `c_store_*`), volatile MMIO, `memory_barrier`, `cpu_halt`, and verified `no_alloc` callees.
  - **Rejected:** `String` concatenation/formatting, `List` / heap `Array` / `HashMap` / `HashSet` creation, ordinary heap classes, closures that capture state, `print`, file/process I/O, and calling non-`no_alloc` functions.
- **`no_block` enforces non-blocking execution:**
  - Transitively rejects blocking I/O, file/process calls, sleeps, mutex/condvar waits, channel waits, `print`, and non-`no_block` foreign calls while allowing pure computation, bit-casts, float-to-int conversions, hardware float math, volatile MMIO, and non-blocking `no_block` helpers (such as `collections.byte_ring`).

## Stack-Scalarized Records, `StaticBytes`, and Layout Assertions

- **`layout class`** (or `value class` / `value struct`) lays out fields deterministically in memory and scalarizes inside `no_alloc` functions without heap allocation.
- **`layout_assert` / `layout_assert_offset`** verify struct size, alignment, and field offsets at compile time using `layout_size`, `layout_alignment`, `layout_offset`, and `layout_field_size`.
- **`static_bytes("...")`** embeds immutable byte payloads in read-only data; `static_bytes_ptr(sb)` returns its `U64` address.

## Bounded Spans, Ring Buffers, and MMIO (`library/memory/`, `library/collections/`)

- **`memory.bounded`:** Bounds-checked endian reads/writes (`read_u8_or`, `read_u16_le/be`, ..., `write_u64_le/be`) plus compiler-checked lexical byte loans (`ReadSpan`, `WriteSpan` via `trusted_read_span`, `trusted_write_span`, `read_span`, `write_span`, `span_len`, `span_capacity`, `span_read_or`, `span_write`, `span_copy`) verified by [`ownership.th`](../../src/compiler/analysis/ownership.th) and scalarized in `no_alloc` code.
- **`collections.byte_ring`:** Lock-free single-producer/single-consumer ring buffer usable inside `no_block no_alloc` functions.
- **`memory.mmio` & volatile intrinsics:** `volatile_read_u{8,16,32,64}(addr)` and `volatile_write_u{8,16,32,64}(addr, val)` lower directly to LLVM `load volatile` / `store volatile` instructions.
- **`memory_barrier()`** lowers to LLVM `fence seq_cst`.
- **`cpu_halt()`** lowers to inline `wfi` (AArch64 / RISC-V) or `hlt` (x86-64).

## Exporting Standalone C-ABI Objects

To build a C-ABI object or LLVM IR for embedding in a freestanding/OS/C project, mark functions `export extern "C" no_alloc` and emit `.o` or `.ll`:

```sh
thea build kernel_ops.th --c-library -o build/kernel_ops.o
thea build kernel_ops.th -o build/kernel_ops.ll --target aarch64-unknown-none-elf
```

Pass `--symbols <none|functions|lines>` to control symbol/line emission (`--debug` emits DWARF v5 `LineTablesOnly`).

## Current LLVM Backend Limits

Keep these current implementation boundaries in mind when targeting bare metal:

- **Per-function enforcement only:** There is no `--freestanding` CLI flag and `src/compiler/main.th` runs whole-module checking with `all_functions_no_alloc = false`; annotate each freestanding entry point with `no_alloc` / `no_block` directly.
- **`--target`** forwards straight to Clang (`--target=<triple>`), so pass a valid LLVM target triple (not legacy aliases like `freestanding-x86_64`).
- **`instruction_barrier()` and `cpu_relax()`** currently emit calls to `@thea_ll_instruction_barrier` and `@thea_ll_cpu_relax` rather than inline assembly, so standalone zero-runtime links must provide those symbols if used.
- **`port_in_u8`, `port_out_u8`, and inline `asm(...)`** are accepted by the type checker for forward compatibility, but are **not** yet lowered in [`llvm_builtins.th`](../../src/compiler/codegen/llvm/llvm_builtins.th) and abort during LLVM codegen.
