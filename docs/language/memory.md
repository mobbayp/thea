# Memory Model and Scoped Resources

Thea keeps ordinary application code free of manual `malloc`/`free`, while offering explicit tools when you need bounded memory, deterministic cleanup, or zero-allocation loops.

## How the LLVM 23 Runtime Allocates

The active LLVM runtime ([`thea_llvm_runtime.c`](../../src/compiler/codegen/llvm/runtime/thea_llvm_runtime.c)) uses a **lock-free per-thread bump-pointer TLAB slab allocator**:

- Small allocations (`<= 64 KiB`) bump a thread-local cursor inside progressive `mmap` / `VirtualAlloc` slabs (`256 KiB` up to `4 MiB`), with no global locks or atomic overhead.
- Large allocations (`> 64 KiB`) are tracked in a per-thread linked list.
- **No tracing garbage collector:** The LLVM backend does not run a stop-the-world GC or emit safepoint polls/root maps. Long-lived processes and tight loops reclaim memory using TLAB scopes, explicit arenas, or scoped buffers below.
- **Legacy `memory` controls:** `thea_ll_host_memory_control` is an ABI compatibility stub returning `0`. In native LLVM binaries, `memory.native_memory_supported()` returns `false`, and calling legacy GC functions (`memory.heap_stats()`, `memory.collect()`, `memory.configure_gc()`, `memory.reset_gc()`) aborts. Use `heap_alloc_count()` / `heap_alloc_count_reset()` or `arena.tlab_live_bytes()` / `arena.tlab_slab_count()` to observe allocation instead.

## Scoped TLAB Reclamation (`import arena`)

`library/memory/byte_arena.th` (bare import `import arena`) exposes LIFO thread-local heap reclamation for batch jobs, request handlers, and benchmark kernels:

```thea
import arena

process_request(raw: String) -> Int
  arena.with_tlab_scope(() => parse_and_checksum(raw))
```

- `tlab_mark() -> U64` opens a scope. `tlab_rewind(mark: U64) -> Unit` invalidates all allocations since the mark, unmaps new slabs and clears the dirty tail of the surviving slab. `with_tlab_scope[T](body: () -> T) -> T` wraps both calls.
- In eligible loops that rewind a scope, the LLVM backend can keep up to 2 MiB of released array data per thread for reuse. Nested loops share the limit. Buffers are reused only at the same size. The compiler skips clearing a buffer when a fill or a loop it can verify writes every element before any read. Partial writes and read-modify-write loops still see the specified initial values. The outermost loop releases any spare buffers on exit. `tlab_live_bytes()` excludes spare storage, so peak process memory can be higher. On Windows, the runtime can also request up to 4,032 bytes of padding per large array mapping to vary its offset within a page.
- Scopes nest strictly LIFO up to 64 levels deep; stale, cross-thread, or out-of-order marks abort fail-closed.
- **Safety rule:** Never return or store a heap-allocated value (`String`, `List`, `Array`, heap class) created inside a rewound scope. Return scalars/unboxed values, or copy results into caller-owned buffers before the scope closes.

## Off-Heap Arenas and Mutable Buffers (`library/memory/`)

| Module | Purpose |
| --- | --- |
| `memory.byte_arena` (`import arena`) | `ByteArena` (`new`, `alloc`, `mark`, `rewind`, `reset`), `ScratchPool` (nested marks), and TLAB `with_tlab_scope` |
| `memory.arena` | Off-heap `LinearArena` plus raw `MutF32Buffer`, `MutU32Buffer`, `MutU8Buffer` (`get`/`set`/`fill`/`data_ptr`/`free`) |
| `memory.scalar_buffer` | Mutable typed scalar scratch buffers |
| `stack_array(n, init)` | Compiler builtin allocating a stack-local array (`0..65536`, verified non-escaping, allowed in `no_alloc`) |

## Static Resource Scopes

The compiler's resource-scope checker ([`src/compiler/analysis/resource_scopes.th`](../../src/compiler/analysis/resource_scopes.th)) statically enforces that scoped capabilities cannot escape their enclosing callback via return values, mutable outer bindings, container fields, or closures:

- **Escape bounds:** Fixed-point loop analysis runs up to 32 iterations; interprocedural analysis tracks up to 64 nested calls. Exceeding either bound fails compilation cleanly rather than guessing.
- **Three stdlib packages are scope-checked:**

### 1. Native Owned Byte Buffers (`memory.owned_buffer`)

Provides deterministic C-backed storage (`library/memory/owned_buffer.c`) with no exported raw pointers:

- `with_buffer(count, (buf: OwnedBuffer) => ...)` — allocates and frees deterministically on scope exit.
- `with_slice(buf, start, count, (s: BufferSlice) => ...)` — shared read-only view.
- `with_mut_slice(buf, start, count, (s: MutableBufferSlice) => ...)` — exclusive mutable view.
- `with_subslice` / `with_mut_subslice` / `with_read_slice` / `with_split_mut` — reborrowing and disjoint splitting; parent mutable capabilities are suspended while child scopes are active.
- `buffer_stats() -> BufferStats` reports live buffers, bytes, and active borrows.

### 2. Typed Scoped Buffers (`memory.typed_buffer`)

Generic scoped buffers (`Buffer[T]`, `Slice[T]`, `MutableSlice[T]`) over arbitrary Thea types:

- `with_buffer(count, init, body)`, `with_slice(owner, start, count, body)`, `with_mut_slice(owner, start, count, body)`.
- `with_subslice`, `with_mut_subslice`, `with_read_slice`, and `with_split_mut` (disjoint left/right mutable halves with independent lifetimes).
- Also supports local affine ownership (`unique_buffer`, `move_buffer`, `borrow_buffer`) checked by [`ownership.th`](../../src/compiler/analysis/ownership.th).

### 3. Bounded Cross-Thread Byte Queues (`threads`)

`threads.with_byte_queue`, `threads.try_send_block`, and `threads.with_received_block` pass `ByteQueue`, `BlockWriter`, and `BlockReader` capabilities through the same static escape checker (see [libraries/concurrency.md](../libraries/concurrency.md)).

### 4. Freestanding Span Loans (`memory.bounded`)

Inside `no_alloc` code, `memory.bounded` provides compiler-checked lexical byte loans (`ReadSpan`, `WriteSpan` via `trusted_read_span`, `trusted_write_span`, `read_span`, `write_span`, `span_len`, `span_capacity`, `span_read_or`, `span_write`, `span_copy`) verified by [`ownership.th`](../../src/compiler/analysis/ownership.th) and scalarized with zero heap allocation (see [freestanding.md](freestanding.md)).
