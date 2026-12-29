<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="editors/assets/thea-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="editors/assets/thea-light.svg">
    <img src="editors/assets/thea-light.svg" alt="Thea" width="330">
  </picture>
</h1>

**Thea is a general-purpose programming language for scripts, native apps and GPU kernels.**
It checks types before execution and compiles to native code. You can write a Metal or CUDA kernel in the same file as the CPU code that calls it.

[Get started](#get-started) · [Examples](examples/) · [Language guide](docs/language/grammar.md) · [Benchmarks](docs/benchmarks/tokenizer.md)

## A first look

The [Iris animation](examples/iris.th) uses this function to move 131,072 particles into the shape of Thea’s logo. Try it with a single point.

```thea
mix(a: Float, b: Float, t: Float) -> Float = a + (b - a) * t

for step in 0..5
  print(mix(20.0, 100.0, Float(step) / 4.0))
```

Save this as `motion.th`. Running `thea run motion.th` prints `20`, `40`, `60`, `80` and `100`, one per line.

## Get started

**v0.1 is an early release.** Expect language and library changes. The installed tools run without Python.

Thea targets macOS (Apple Silicon), Linux (x86-64 or ARM64) and Windows (x86-64). If you cloned this repository, [build from source](docs/getting-started.md#build-from-source) first.

For a prebuilt archive, [verify the checksum](docs/getting-started.md#verify-an-archive), extract the archive and open a terminal in its top directory. Keep the files together. Native builds and Linux ARM64 runs require Clang, a linker and the platform SDK.

**macOS and Linux**

```sh
./bin/thea run examples/hello.th
```

**Windows PowerShell**

```powershell
.\bin\thea.exe run examples\hello.th
```

Both commands print `Hello from Thea!`. The [installation guide](docs/getting-started.md) explains how to set up the toolchain and add `thea` to your PATH.

## CPU and GPU in one file

In the [Metal example](examples/device/metal_profile.th), each GPU thread increments one element. The CPU code passes `metal.kernel(add_one)` to `metal.load_kernel` and dispatches it with `metal.launch_1d_async`.

```thea
import metal

add_one(t: metal.Thread, values: metal.U32Buf, count: Int) -> Unit
  if t.x < count
    values.set(t.x, values[t.x] + U32(1))
```

On Apple Silicon with the Metal toolchain, run `thea run examples/device/metal_profile.th`. It checks all 262,144 results and writes `metal-trace.json`. For NVIDIA GPUs, see the [CUDA renderer](examples/cuda/shader.th).

## What else can I build?

- **Scripts and apps.** [Plan delivery routes](examples/delivery_planner/main.th) or [process JSON and write to SQLite](examples/data_pipeline/). Bindings are immutable unless marked `mut`. Thea manages ordinary values [automatically](docs/language/memory.md).
- **Native libraries.** [Call C functions](docs/language/ffi.md) or export your own with a generated C header. Use `thea build motion.th --release` for an optimized executable.
- **Developer tools.** The [compiler](src/compiler/), [CLI](tools/cli/) and [language server](tools/tooling.th) are themselves written in Thea.

## Explore

[Create a project](docs/compiler/projects.md) · [Standard library](docs/libraries/overview.md) · [Compiler](docs/compiler/architecture.md) · [Documentation](docs/README.md) · [MIT license](LICENSE)
