# Thea Language Reference

Thea is an indentation-sensitive, statically typed language that compiles to native code via LLVM 23. Bindings are immutable by default, expressions produce values, and vendor GPU kernels live in the same `.th` files as host code.

## Lexical Structure

- **Files:** UTF-8 source using `.th` (legacy `.thea` files remain supported; within one directory `foo.thea` resolves before `foo.th`).
- **Comments:** `//` line comments and nested `/* ... */` block comments.
- **Blocks:** Significant indentation (spaces; tabs are rejected) with implicit line continuation inside `()`, `[]`, and `{}`. Semicolons separate statements on one line.
- **Strings:** `"..."` (escapes `\"`, `\'`, `\\`, `\n`, `\r`, `\t`), multi-line `"""..."""`, and interpolated f-strings `f"x = {x:.2f}"` (`{{` / `}}` for literal braces).
- **Numbers:** Decimal (`1_000`), hex (`0xff`), binary (`0b1010`), octal (`0o755`), and binary64 floats (`1.5`, `1e-9`). Suffix/constructor conversions are explicit.
- **Keywords:** `if`, `elif`, `else`, `match`, `while`, `for`, `in`, `mut`, `return`, `break`, `continue`, `defer`, `unsafe`, `class`, `layout`, `value`, `struct`, `type`, `trait`, `impl`, `opaque`, `public`, `private`, `import`, `from`, `as`, `export`, `extern`, `async`, `await`, `and`, `or`, `not`, `true`, `false`, `then`, `no_alloc`, `no_block`, `self`.

## Types

| Category | Types & Notes |
| --- | --- |
| Integers | `Int` (signed 64-bit, checked overflow), exact-width `I8`, `I16`, `I32`, `I64`, `U8` (alias `Byte`), `U16`, `U32`, `U64` (wrapping arithmetic on unsigned / `wrapping_*` helpers) |
| Floating-point | `Float` (IEEE 754 binary64), `F32` (binary32). Conversions (`Float(x)`, `F32(x)`, `Int(x)`, `trunc_int`, `floor_int`, `ceil_int`, `round_int`, `*_bits`) are explicit. |
| SIMD vectors | `F32x4`, `F32x8`, `F64x4`, `I32x4` with builtins `f32x4_*`, `f32x8_*`, `f64x4_*`, `i32x4_*` (`splat`, `load`, `store`, `add`, `sub`, `mul`, `div`, `min`, `max`, `abs`, `neg`, `sqrt`, `select`, `blend`, `hadd`, `reduce_add`, `dot`, `extract`, `with`) |
| Core scalars | `Bool` (`true`, `false` — no integer truthiness), `Unit` (`()` or `unit`), `Never` (bottom type for `abort`, `exit`, `return`, `break`, `continue`) |
| Text & bytes | `String` (immutable UTF-8 / byte sequence, NUL-terminated internally), `StaticBytes` (compile-time constant byte data via `static_bytes("...")` / `static_bytes_ptr`) |
| Tuples | `(T1, T2, ...)` up to 16 elements; index with `.0`, `.1`, destructure with `(a, b) = pair` or `a, b = pair` |
| Containers | `List[T]` (persistent immutable sequence), `Array[T]` (packed contiguous buffer for scalars, SIMD, and `layout class`), `FixedArray[T; N]` (fixed-size packed scalar array, `1..4096`, valid inside `List` and classes) |
| Maps & sets | Literals `{}` / `{k: v}` (`HashMap[K, V]`) and `{a, b}` (`HashSet[T]`) alongside `library/collections/` |
| Functions | `(A, B) -> R`, right-associative (`() -> (Int) -> Int`). Free functions, lambdas, nested functions, and bound methods (`obj.method`) are first-class values. |
| Concurrency handles | `AtomicI64`, `AtomicU64`, `ThreadPool` (compiler builtins backing `library/concurrency/`) |

`print(...)` and structural `==` / `!=` work across scalars, `Unit`, `String`, `StaticBytes`, tuples, `List`, `Array`, `FixedArray`, ordinary classes, `layout class`, tagged types, `HashMap`, and `HashSet`.

## Bindings, Statements, and Expressions

```thea
x = 10                         // immutable binding (type inferred)
count: Int = 0                 // optional type annotation
mut total: List[Int] = []      // mutable binding
total = total + [1, 2]
arr[0] = 42                    // lvalue index assignment (Array / IndexMut)
box.x += 1                     // lvalue field assignment (+=, -=, *=, /=, %=)
```

- **Conditionals:** Block `if` / `elif` / `else`, inline `if cond then a else b`, and pattern conditional `if let Some(v) = opt`. Both `if` and `match` are expressions.
- **Pattern matching:** Indented or braced `match x` with `=>` or indented bodies. Supports literals, wildcards `_`, bindings, tagged constructors, class patterns, tuple patterns, ranges, and guards.
- **Loops & flow:** `for x in seq`, `for i in 0..n` (exclusive) / `0..=n` (inclusive), `while cond`, `break`, `continue`, `return expr`, `defer stmt` (runs on lexical scope exit, LIFO).
- **Operators & sugar:**
  - Arithmetic `+ - * / %`, bitwise `& | ^ ~ << >>`, comparison `== != < <= > >=`, boolean `and or not` (short-circuiting).
  - Pipeline `x |> f(y)` (passes `x` as first argument), null-coalescing `opt ?? fallback`, try propagation `expr?` (propagates `Err`/`None` out of the enclosing function).
  - List comprehensions `[expr for x in xs if cond]`, slicing `xs[a:b]`, lambdas `(x) => x + 1` or `|x| x + 1`.
  - `unsafe` blocks delimit low-level operations.

## Functions, Generics, and Attributes

```thea
add(a: Int, b: Int = 1) -> Int = a + b

map_list[T, U](xs: List[T], f: (T) -> U) -> List[U]
  mut out: List[U] = []
  for x in xs
    out = out + [f(x)]
  out
```

- Parameters may mix positional arguments (first) with named arguments (`Point(3, y = 4)`) and default values.
- Missing parameter/return annotations are inferred monomorphically. Explicit `[T, U]` generic functions specialize per call signature (limit: 4,096 instances per program, 256 active nested instances; polymorphic recursion is rejected).
- Nested functions capture immutable snapshots of outer bindings.
- **Modifiers & attributes:** `no_alloc`, `no_block` (see [freestanding.md](freestanding.md)), `async` / `await` (lowered over `library/concurrency/tasks.th`), and `@must_use`, `@inline`, `@noinline`, `@cold`, `@value`.

## Classes, Tagged Types, Traits, and Aliases

### Classes and `layout class`

```thea
class Counter
  private value: Int = 0

  inc(mut self, step: Int = 1) -> Unit
    self.value += step

  read(self) -> Int = self.value
```

- Fields and methods default to public within the class's visibility; mark internal members `private`.
- Methods take `self` (immutable) or `mut self` (mutating receiver). Immutable functional update syntax `obj.with(field = val)` creates an updated copy.
- **`layout class`** (aliases: `value class`, `value struct`, `@value class`, `@value struct`) is a flat, unboxed C-compatible value record supporting scalars, `F32`, `StaticBytes`, SIMD vectors, `FixedArray`, and atomic/pool handles. Layout constructors cannot be stored as first-class function values, and `match` does not destructure layout values directly. Compile-time layout queries (`layout_size`, `layout_alignment`, `layout_offset`, `layout_field_size`, `layout_assert`, `layout_assert_offset`) verify exact byte offsets.

### Tagged types (sum types) and aliases

```thea
type Shape
  Circle(radius: Float)
  Rect(width: Float, height: Float)

type Pair[T] = (T, T)
```

- `type Name = TypeRef` defines a transparent alias; zero-parameter aliases to a single-constructor nominal type also alias its constructor.

### Traits and operator overloading

```thea
trait Summarizable
  summary(self) -> String
  label(self) -> String = self.summary()   // default method

impl Summarizable for Counter
  summary(self) -> String = f"count={self.read()}"
```

- Generic bounds use `T: TraitA + TraitB` (e.g. `impl [T: Eq + Hash] ...`).
- Built-in operator traits: `Add`, `Sub`, `Mul`, `Div`, `Mod`, `Rem`, `Eq`, `Ord`, `Index`, `IndexMut`.

## Modules, Visibility, and Opacity

- **Imports:** `import pkg`, `import pkg.sub as s`, `import a, b as c`, `from pkg import item as local`. Bare aliases resolve shipped modules under `library/` (see [libraries/overview.md](../libraries/overview.md)). Imports are file-scoped and never leak transitively.
- **Folder packages:** Pair `pkg.th` (facade) with a `pkg/` directory.
- **Visibility sections:** `public` and `private` switch visibility for subsequent declarations in a file. Inline forms `public import`, `public from`, `public extern "C"`, and `public opaque class/type` are also valid. Non-opaque tagged types inside a `public` section automatically export their variant constructors.
- **Opaque types:** `opaque class T` / `opaque type T` exports the type name for signatures and method calls while keeping construction, field access, `.with`, and pattern matching private to the defining module.

## Core Builtins

Defined in [`src/language/program/builtins.th`](../../src/language/program/builtins.th):

- **I/O & runtime:** `print`, `arguments`, `read_file`, `write_file`, `abort`, `exit`, `unit`, `heap_alloc_count`, `heap_alloc_count_reset`.
- **Sequences & arrays:** `len`, `head`, `tail`, `list_compact`, `list_reverse`, `buffer`, `buffer_push`, `buffer_set`, `buffer_len`, `freeze`, `Array`, `array_filled`, `array_write`, `array_data_ptr`, `stack_array`, `FixedArray`, `byte_string`, `array_matmul`.
- **Text & parsing:** `parse_number`, `parse_float`, `number_text`, `float_text`, `byte_code`, `byte_at`, `byte_text`, `scalars`, `scalar_count`.
- **Math & conversions:** `sqrt`, `cbrt`, `exp`, `exp2`, `expm1`, `ln`, `log2`, `log10`, `log1p`, `sin`, `cos`, `tan`, `asin`, `acos`, `atan`, `sinh`, `cosh`, `tanh`, `asinh`, `acosh`, `atanh`, `erf`, `erfc`, `gamma`, `ln_gamma`, `floor`, `ceil`, `round`, `trunc`, `abs_float`, `atan2`, `hypot`, `pow`, `fmod`, `copysign`, `remainder`, `wrapping_add`, `wrapping_sub`, `wrapping_mul`, exact-width constructors, float-to-int conversions, and bit-casts (`u64_bits`, `i64_bits`, `f32_bits`, `from_f32_bits`, `f64_bits`, `from_f64_bits`).
- **Low-level domains:** See [ffi.md](ffi.md) (`extern "C"`, `c_call_*`, `c_load_*`/`c_store_*`), [freestanding.md](freestanding.md) (`volatile_*`, `memory_barrier`, `cpu_halt`, `layout_*`), and [kernels.md](kernels.md) (`metal.*`, `cuda.*`, `hip.*`).
