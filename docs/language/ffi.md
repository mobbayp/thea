# Foreign Function Interface (FFI) and Native Libraries

Thea calls C libraries directly through LLVM 23 without `libffi`, exports C-ABI functions with generated `.h` headers, and ships `thea bind-c` for generating bindings from C headers.

**Supported native targets:** macOS ARM64 (`aarch64-apple-darwin`), Linux x86-64 (`x86_64-unknown-linux-gnu`), Linux ARM64 (`aarch64-unknown-linux-gnu`), and Windows x86-64 (`x86_64-pc-windows-msvc`).

## Calling C with `extern "C"`

```thea
extern "C" puts(s: String) -> I32
extern "C" c_hypot(x: Float, y: Float) -> Float = "hypot"
```

- Every parameter and result type must be explicit. An optional `= "symbol"` selects a different C link symbol.
- `public extern "C"` exports the generated wrapper from a module.
- **Supported boundary types:**

| Thea type | C ABI type | Notes |
| --- | --- | --- |
| `I32`, `Int` / `I64` | `int32_t`, `int64_t` | Signed integers |
| `U32`, `U64` | `uint32_t`, `uint64_t` (or raw `void*`) | Unsigned integers and opaque pointers |
| `F32`, `Float` | `float`, `double` | IEEE 754 floats |
| `Bool` | `bool` / `uint8_t` | Boolean |
| `Unit` | `void` | Return type only |
| `String` | `const char *` | Zero-copy pointer to internal NUL-terminated buffer; rejects embedded NUL bytes |
| `Array[Float]` / `Array[U8]` | `const double *` / `const uint8_t *` | Borrowed pointer for the duration of the call |

Link external C libraries with `-- <linker flags>` on `thea build`, or declare `c_sources`, `libraries`, `frameworks`, and `objects` in [`thea.toml`](../compiler/projects.md).

## Direct FFI, Indirect Calls, and Foreign Memory Intrinsics

Low-level modules and generated bindings can invoke C symbols and inspect foreign memory directly:

- **Direct calls:** `c_call_{i32,i64,u32,u64,f32,f64,void,ptr}(symbol, sig, args...)`
- **Variadic calls:** `c_varargs_{i32,i64,u64,f64,void,ptr}(symbol, sig, fixed_count, args...)`
- **Indirect function pointers:** `c_call_indirect_{i32,i64,u32,u64,f32,f64,void,ptr}(fn_ptr, sig, args...)`
- **Signature codes:** `i` (`int64_t`), `I` (`int32_t`), `u` (`uint64_t`), `U` (`uint32_t`), `F` (`float`), `d` (`double`), `p` (`void*`), `s` (`const char*`, zero-copy NUL-checked), `a` (`const double*` from `Array[Float]`), `b` (`const uint8_t*` from `Array[U8]`).
- **Dynamic loading:** `os.dlopen`, `os.dlsym`, `os.dlclose` ([`library/sys/os.th`](../../library/sys/os.th)) load shared libraries at runtime and pair with `c_call_indirect_*`.
- **Foreign memory:** `c_alloc_zero(bytes)`, `c_free(ptr)`, `c_ptr_add(ptr, offset)`, `c_ptr_is_null(ptr)`, `c_load_ptr`/`c_store_ptr`, `c_load_{u8,u16,u32,u64,i8,i16,i32,i64,f32,f64}`, `c_store_{u8,u16,u32,u64,i8,i16,i32,i64,f32,f64}`, `c_cell_u32`/`c_cell_u64`, `c_copy_string(ptr, len)`, `c_copy_floats(ptr, len)`, `c_copy_bytes_from`, `c_copy_bytes_to`, and `array_data_ptr(arr) -> U64`.

## Callbacks and Thread Entry Points

- **`c_callback(fn, sig)`** creates a C-ABI function pointer (`U64`) wrapping a statically named Thea function with scalar/pointer parameters (`i`, `I`, `u`, `U`, `d`, `p`, up to 24 arguments). On LLVM 23 this emits an internal C-ABI wrapper calling the `fastcc` Thea function directly.
- **`c_thread_entry(fn)`** emits an OS thread entry trampoline (`void* (*)(void*)` / `uint32_t (*)(void*)`) used by `library/concurrency/threads.th`.
- Capturing/async closure trampolines are supported in the runtime bridge via [`src/bridge/ffi/callback_scope.c`](../../src/bridge/ffi/callback_scope.c) (64-slot thread-safe table). Note: `c_async_callback` is recognized by the type checker but not yet lowered in the LLVM backend.

## Exporting Thea Functions to C (`export extern "C"`)

```thea
export extern "C" add_f32(a: F32, b: F32) -> F32
  a + b

export extern "C" thea_version() -> Int = "my_lib_version"
  1
```

Supported exported parameter/return types: `Int` (`int64_t`), `I8..I64`, `U8..U64`, `F32` (`float`), `Float` (`double`), `Bool`, and `Unit` (`void` return).

### Native Library Outputs and C Headers

```sh
thea build api.th --shared                     # produces libapi.dylib/.so / api.dll + api.h
thea build api.th --c-library -o build/api.o   # object file + api.h
thea build api.th -o build/api.ll              # LLVM 23 text IR
thea build api.th -o build/api.bc              # LLVM bitcode
thea build api.th -o build/api.s               # target assembly
```

In `thea.toml`, set `kind = "static"` (`lib<name>.a` / `<name>.lib` + `.h`), `kind = "shared"`, or `kind = "object"` (see [projects.md](../compiler/projects.md)). Exported libraries automatically initialize the Thea runtime when called from C/C++/Rust/Python hosts.

## Generating Bindings from C Headers (`thea bind-c`)

`thea bind-c` (FFI v2, [`src/bridge/ffi/bind_c.py`](../../src/bridge/ffi/bind_c.py)) uses Python 3 and Clang's AST dump to generate Thea wrappers, layout helpers, and optional C ABI adapters:

```sh
thea bind-c include/mylib.h out_dir --module mylib \
  --target macos-arm64 --clang-arg=-Iinclude
```

- **Targets:** Auto-detects host or accepts `--target` (`macos-arm64`, `linux-x86_64`, `linux-arm64`, `windows-x86_64`, `win64`, `windows-mingw`).
- **FFI v2 capabilities:**
  - Emits direct zero-shim `c_call_*` wrappers by default (`--force-shims` reverts to C adapter functions).
  - Extracts `enum` and `#define` integer/bitmask/float constants by default (`--no-constants` disables).
  - Supports structs, nested/packed structs, bitfields, unions, fixed arrays up to 65,536 elements, and arrays of structs via `SIZEOF_*` / `OFFSETOF_*` constants and typed memory accessors (`--no-layout-helpers` disables).
  - Supports Windows/Clang calling conventions (`__stdcall`, `__cdecl`, `dllimport`) and `PFN_*` indirect function-pointer typedefs (`--indirect` switches all functions to `c_call_indirect_*`).
  - Use `--function <name>` (repeatable) to bind a subset and `--emit-only` to skip compiling the optional C adapter object.
