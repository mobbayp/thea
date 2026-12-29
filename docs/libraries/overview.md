# Standard Library Overview

[`library/`](../../library/) ships **125 Thea modules across 15 directories** (plus 5 C adapters and 1 Objective-C Metal runtime). Most modules use bare imports defined in [`src/language/program/library_layout.th`](../../src/language/program/library_layout.th); domain packages expose a top-level facade (`import collections`, `import math`, `import memory`, `import numerics`, `import numthea`, `import metal`, `import thorch`, `import gfx`, `import ui`).

## Complete Module Index (125 Modules)

| Directory | Modules | Bare Imports & Highlights |
| --- | --- | --- |
| `core/` (8) | `option`, `integers`, `bits`, `bytes`, `strings`, `format`, `regex`, `testing` | All 8 bare-imported. `Optional`/`Result` (`optional_ok_or`, `result_is_ok`, `result_or_else`), Unicode/UTF-8 (`strings.grapheme_clusters`), `ByteBuffer`, regexes, formatting, unit test assertions |
| `collections/` (10) | `collections`, `lists`, `maps`, `sets`, `ordered_maps`, `ordered_sets`, `queue`, `deque`, `heap`, `byte_ring` | Facade `collections` + 9 bare leaves. Generic `HashMap[K: Eq + Hash, V]` (`maps`), `HashSet[T: Eq + Hash]` (`sets`), `StringMap`/`StringSet`, `OrderedMap`/`OrderedSet`, `Queue`, `Deque`, `Heap`, `lists` (`sort`, `zip`, `enumerate`, `chunk`, `flatten`, `unique`, `binary_search`), `no_block` `byte_ring` |
| `data/` (11) | `json`, `toml`, `csv`, `formats`, `binary`, `encoding`, `compress`, `crypto`, `uuid`, `kv`, `sqlite` | All 11 bare-imported. Strict bounded JSON (`JsonLimits`, `fold_lines`), CSV/TSV (`CsvOptions`, `CsvReader`/`CsvWriter`), TOML 1.0 (`toml`), TOML/YAML (`formats`), `ByteReader`/`ByteWriter` (`binary`), hex/base64 (`encoding`), deflate/zlib/gzip/CRC-32/xxHash32/LZ4 (`compress`), SHA-256/HMAC/AES/Ed25519 (`crypto`), UUID v4/v7, persistent KV store, SQLite (`opaque class Db`, transactions, migrations; links `sqlite_adapter.c` + `-lsqlite3`) |
| `sys/` (9) | `os`, `io`, `path`, `windows_path`, `process`, `time`, `cli`, `log`, `project` | All 9 bare-imported. Filesystem/dir/stat/symlinks (`io`), env/dlopen/random (`os`), POSIX & Windows path helpers, subprocess execution (`ProcessSpec`, `run_with`, `run_bounded`, `run_capture`, `spawn_with`, `kill_spawned`, `exec_replace`), monotonic/wall clocks (`time`), CLI arg parsing (`cli`), structured logging (`log`), `thea.toml` loader (`project`) |
| `net/` (4) | `net`, `url`, `http`, `http_router` | All 4 bare-imported. TCP/UDP/TLS sockets & `Poller` (`kqueue`/`epoll`/`WSAPoll`), URL parsing, pure-Thea HTTP/1.1 client & `HttpServer` (`get`, `request`, `get_https`, plus legacy libcurl `get_with_limits`/`get_with_ca`), path router |
| `concurrency/` (3) | `threads`, `tasks`, `async_io` | All 3 bare-imported. See [concurrency.md](concurrency.md) |
| `memory/` (8) | `memory`, `arena`, `byte_arena`, `bounded`, `mmio`, `owned_buffer`, `scalar_buffer`, `typed_buffer` | Facade `memory` + bare `arena` (`byte_arena`). TLAB scopes, `LinearArena`, `Mut*Buffer`, `OwnedBuffer`, `TypedBuffer`, `ReadSpan`/`WriteSpan`, MMIO. See [language/memory.md](../language/memory.md) & [language/freestanding.md](../language/freestanding.md) |
| `math/` (10) | `math`, `bigint`, `complex`, `fft`, `linalg`, `linear_algebra`, `random`, `signal_processing`, `blas`, `accelerate` | Facade `math` + bare `bigint`, `random`, `linalg`, `blas`, `accelerate`. Arbitrary-precision `BigInt`, `Complex`, power-of-two `fft`, `signal_processing`, `blas` (LP64 system CBLAS `dot`/`norm2`/`matmul`), `accelerate` (portable 32×32 tiled FP64 runtime matmul) |
| `numerics/` (6) | `numerics`, `autodiff`, `dense_matrix`, `solvers`, `tensor`, `cuda_ode` | Facade `numerics`. Reverse autodiff, `DenseMatrix`, ODE/linear solvers, `Tensor`, batched CUDA RK4 (`numerics.cuda_ode`) |
| `numthea/` (12) | `numthea`, `ndarray`, `random`, `linalg`, `stats`, `fft`, `optimize`, `io_npy`, `dataframe`, `backend_cuda`, `cuda_fft`, `cuda_scan` | Facade `numthea`. See [ml.md](ml.md) and [cuda.md](cuda.md) |
| `thorch/` (19) | `thorch`, `device`, `tensor`, `nn`, `optim`, `data`, `safetensors`, `backend_metal`, `backend_cuda`, `cuda_ops`, `cuda_mma`, `cuda_attention`, `cuda_train_ops`, `cuda_reductions`, `cuda_argmax`, `cuda_gpt`, `cuda_transformer`, `cuda_train`, `cuda_growth` | Facade `thorch`. See [ml.md](ml.md) |
| `metal/` (8) | `metal`, `linalg`, `profiling`, `metal_tensor`, `metal_nn`, `metal_quant`, `metal_raytrace`, `metal_continual` | Facade `metal`. See [metal.md](metal.md) |
| `cuda/` (7) | `cuda`, `cuda_tensor`, `cuda_nn`, `cuda_quant`, `cuda_raytrace`, `cuda_continual`, `hip` | All 7 bare-imported. See [cuda.md](cuda.md) |
| `gfx/` (5) | `gfx`, `math3d`, `mesh`, `anim3d`, `gltf` | Facade `gfx`. `Vec3`/`Vec4`/`Mat4`/`Quat`/`Ray`/`Aabb`/`Frustum`, procedural meshes & `.obj`, keyframe animation (`AnimPlayer`), glTF 2.0 / `.glb` (`parse_glb`, `encode_glb`, `encode_glb_animated`, `gltf_evaluate_instances`, `gltf_animate_instances`) |
| `ui/` (5) | `ui`, `style`, `transform`, `anim`, `scene` | Facade `ui`. Renderer-independent colors/themes/styles (`BoxStyle`, `TextStyle`), 2D transforms (`Xform2D`), RK4 springs (`Spring`, `Spring2D`), retained hit-test/focus/accessibility scene (`RetainedScene`, `scene_build`, `scene_merge`, `scene_resolve`, `scene_cycle_focus`) |

## Quick Domain Notes

### Collections & Data Formats
- Use `{k: v}` / `maps.hash_map()` (`HashMap[K: Eq + Hash, V]`) and `{a, b}` / `sets.hash_set()` (`HashSet[T: Eq + Hash]`) for general keys, or `StringMap`/`StringSet` for string-only lookups.
- `json` and `csv` enforce explicit nesting/size bounds (`JsonLimits` defaults to 128 nesting levels; `CsvLimits` bounds rows/fields) and offer streaming `fold_lines` / `fold_file` helpers.
- `http.get(url)` and `http.request(...)` run pure-Thea HTTP/1.1 + TLS (returning `HttpError(-1, msg)` on failures); legacy `http.get_with_limits` / `http.get_with_ca` use `http_adapter.c` + `libcurl`.

### BLAS vs. `accelerate`
- **`import blas`** links against system LP64 CBLAS (`cblas_ddot`, `cblas_dnrm2`, `cblas_dgemm`) — pass `-framework Accelerate` on macOS or `-lblas` on Linux (see [`examples/blas/`](../../examples/blas/)).
- **`import accelerate`** (`accelerate.matmul`) calls `host_accelerate_matmul`, which the LLVM runtime implements as a portable 32×32 tiled FP64 C loop (`fp-contract=off`) across all operating systems — it does not load Apple's Accelerate framework. Use `import blas` when you want system `cblas_dgemm`.
