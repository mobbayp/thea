# Concurrency (`threads`, `tasks`, `async_io`)

Thea ships three concurrency modules under [`library/concurrency/`](../../library/concurrency/) (all bare-imported) backed by [`src/bridge/ffi/threads.c`](../../src/bridge/ffi/threads.c) on **macOS, Linux, and Windows**:

- **`import threads`** — isolated-heap OS threads, lock-free atomics, mutexes, condvars, typed/bounded channels, and scoped byte queues.
- **`import tasks`** — async `Task[T]` helpers and multi-core `ThreadPool` data-parallel loops/maps/reductions.
- **`import async_io`** — zero-busy-wait event-loop `Reactor` and multiplexed non-blocking TCP server (`kqueue` / `epoll` / `WSAPoll`).

## OS Threads and Synchronization (`import threads`)

Each OS thread runs with its own thread-local TLAB heap; threads communicate through explicit shared primitives rather than sharing ordinary managed references.

### Spawning Workers
- **`threads.spawn(worker, payload)`** — compiler-lowered direct spawn taking a statically named `(U64) -> Int` worker and `U64` payload.
- **`threads.spawn_typed(worker, arg) -> TypedThread[R]`** — compiler-lowered typed thread trampoline passing/returning values via wire encoding.
- **`threads.run_chunks(items, workers, ...)`** — partitions work across a worker pool (benchmarked in [`benchmarks/run_cpu_chunks.py`](../../benchmarks/run_cpu_chunks.py)).

### Shared Primitives
- **`SharedBuffer`:** Lock-free atomic `U64` array (`load`, `store`, `fetch_add`, `fetch_sub`, `exchange`, `compare_exchange`). Handle lookups and atomics use lock-free slots in `threads.c`.
- **`Mutex` & `Condvar`:** Cross-platform OS locks (`pthread_mutex` / Win32 `SRWLOCK`, `pthread_cond` / `CONDITION_VARIABLE`) with `mutex`, `mutex_from_payload`, `with_mutex`, `condvar`, `condvar_from_payload`, `with_condvar`.
- **Channels:** Bounded thread-safe `U64Channel`, `StringChannel`, and generic `TypedChannel[T]` (built on `wire_encode_*` / `wire_decode_*` codecs).
- **Scoped Byte Queues:** `with_byte_queue`, `try_send_block`, and `with_received_block` enforce zero-escape `ByteQueue`/`BlockWriter`/`BlockReader` lifetimes through the compiler's resource-scope checker (see [language/memory.md](../language/memory.md)).

## Data Parallelism (`import tasks`)

`library/concurrency/tasks.th` combines async `Task[T]` combinators with genuine multi-core `ThreadPool` execution:

- **Parallel primitives:** `hardware_threads()`, `parallel_for_chunks`, `parallel_for_chunks_range`, `parallel_for_range`, `parallel_map_int`, `parallel_map_int_array`, `parallel_map_float`, `parallel_map_float_list`, `parallel_reduce_int`, `parallel_reduce_int_range`, `parallel_reduce_float`, `parallel_reduce_float_range`.
- *(Note: generic `tasks.parallel_map` runs sequentially on the caller; use the typed `parallel_map_*` / `parallel_for_*` / `parallel_reduce_*` functions above for multi-core thread-pool execution.)*

## Event-Loop Reactor and Multiplexed TCP (`import async_io`)

`library/concurrency/async_io.th` wraps `net.Poller` (`kqueue` on macOS, `epoll` on Linux, `WSAPoll` on Windows) and `time.monotonic_ms()`:

- **`Reactor`:** O(1) FD interest table, monotonic min-heap timers (`after_ms`, `at_ms`, `after_ms_reentrant`, `at_ms_reentrant`, `cancel_timer`), exact next-timer sleep timeout (0% idle CPU), cooperative `CancelToken` (backed by `AtomicI64`), and bounded `ReactorConfig` caps (`DEFAULT_MAX_FDS = 4096`, `DEFAULT_MAX_TIMERS = 16384`).
- **`Reactor.serve_tcp` / `serve_tcp_with_hooks` / `AsyncTcpConn`:** Single-threaded non-blocking TCP server with per-connection pre-allocated `Array[U8]` read/write buffers, partial-write handling, backpressure caps, idle timeouts, and graceful `CancelToken` shutdown.
