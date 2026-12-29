# Getting started with Thea

If you cloned the repository, [build from source](#build-from-source). If you have a prebuilt archive, [verify it](#verify-an-archive) before extracting it. The packaged CLI and the programs it builds run without Python.

## Verify an archive

Download the archive for your system and `SHA256SUMS.txt` from the same release. Replace the filename in the appropriate command with the one you downloaded. Compare the resulting hexadecimal digest with the corresponding entry in the checksum file before extracting it.

| System | Command |
| --- | --- |
| macOS | `shasum -a 256 thea-v0.1.0-darwin-arm64.tar.gz` |
| Linux | `sha256sum thea-v0.1.0-linux-x86_64.tar.gz` (substitute `arm64` for `x86_64` on ARM) |
| Windows PowerShell | `Get-FileHash .\thea-v0.1.0-windows-x86_64.zip -Algorithm SHA256` |

Keep the directory intact. The CLI uses the compiler, library and runtime files next to it. Run commands from the extracted directory unless stated otherwise.

## Install the CLI

On macOS or Linux, the installer creates a symlink. Keep the extracted directory where you want it to live. To remove the symlink later, run `./tools/install.sh --uninstall`.

```sh
./tools/install.sh
export PATH="$HOME/.local/bin:$PATH"
thea doctor --json
thea run examples/hello.th
```

On Windows, add the extracted `bin` directory to your user PATH or use these commands in PowerShell.

```powershell
.\bin\thea.exe doctor --json
.\bin\thea.exe run examples\hello.th
```

## Platform support

| Host | Eligible single-file `thea run` | Native build tools | GPU examples |
| --- | --- | --- | --- |
| macOS, Apple Silicon | Direct-IR JIT, LLVM LLJIT fallback | LLVM 23 Clang and Xcode Command Line Tools | [Metal](../examples/device/metal_compute.th) |
| Linux, x86-64 | Direct-IR JIT, `--dev` fallback | LLVM 23 Clang, LLD and system development files | [CUDA](../examples/cuda/shader.th) with NVIDIA hardware and driver |
| Linux, ARM64 | Native development build | LLVM 23 Clang, LLD and system development files | CPU path documented here |
| Windows, x86-64 | Direct-IR JIT, LLVM LLJIT / `--dev` fallback | LLVM 23 Clang and LLD, MSVC x64 tools and Windows SDK | [CUDA](../examples/cuda/shader.th) with NVIDIA hardware and driver |

The Windows AOT build targets AVX2; Linux x86-64 builds can use AVX2 when the build host supports it, and the Direct-IR x86-64 JIT detects host ISA features via CPUID at runtime. Native builds (`--dev` and `--release`) require the listed build tools. On macOS, setting `THEA_LLVM_DYLIB` to an absolute path bypasses Direct-IR and forces `thea-fast-m6` (`libLLVM.dylib`); on Windows, setting `THEA_LLVM_DLL` bypasses Direct-IR and forces `thea-fast-win.exe` (`LLVM-C.dll`). Pass `--dev` (e.g. `thea run examples/hello.th --dev`) to bypass any JIT.

## Build from source

Install Python 3 and the tools listed above. The release workflow uses Python 3.13. The compiler, CLI and tooling bootstrap from source. See [self-hosting bootstrap](compiler/architecture.md#self-hosting-bootstrap) and [CI toolchain setup](../.github/workflows/release.yml).

- **macOS** needs Clang and `libLTO.dylib` from LLVM 23. Check the LLVM version before building. Metal examples also need the Apple Metal toolchain.
- **Linux** needs the LLVM 23 binaries on PATH, including `clang` and `ld.lld`. The bootstrap also checks `~/.local/llvm-23/bin`. Install the development packages for SQLite, curl and OpenSSL to build native adapter examples.
- **Windows** needs `clang.exe` and `lld-link.exe` from LLVM 23 on PATH. Use an x64 Developer PowerShell with the MSVC build tools and Windows SDK available.

On macOS or Linux, open a terminal at the root of the source checkout.

```sh
make
make install
export PATH="$HOME/.local/bin:$PATH"
thea run examples/hello.th
```

On Windows, open the same directory in Developer PowerShell.

```powershell
python tools\build_windows.py --self-host
.\build\win\thea.exe run examples\hello.th
```

## Build a project

Once `thea` is on PATH, start in a writable directory.

```sh
thea init first_app
cd first_app
thea run
thea test
thea build --release
```

The generated program prints `hello from first_app`. See the [project guide](compiler/projects.md) for workspaces, C sources, pinned dependencies and target selection.

## Try the graphics examples

From the root of the release or source tree, run `thea run examples/iris.th --release -- 42 iris.ppm`. This writes a 1,080 × 1,080 RGB image using the CPU. Choose frame 0 through 119. Open the file in a PPM viewer. To render a sequence, compile once with `thea build examples/iris.th --release -o iris` and pass each frame number and output path to the executable.

On a Mac with Apple Silicon, run `thea run examples/device/metal_compute.th`. The [complete program](../examples/device/metal_compute.th) dispatches a matrix multiply and a reduction, then checks the GPU results on the CPU. A successful run prints `Metal compute: 16x16 matrix product and shared reduction verified`.

## Command reference

| Command | Use |
| --- | --- |
| `thea run` | Run a file or project. Use `--` before program arguments. |
| `thea build` | Build a native executable, object or library. Single-file builds optimize by default (`--dev` disables); projects use `--release` for `-O3` and `--lto` for ThinLTO. |
| `thea check` | Type-check without running or linking. |
| `thea init` | Create an app or library project. |
| `thea test` | Run project tests or the toolchain smoke suite. |
| `thea fmt` | Check or format source files. |
| `thea doctor` | Inspect the installed toolchain. |
| `thea lsp` | Start the language server over standard input and output. |
| `thea repl` | Open the interactive prompt. |

Run `thea <command> --help` to see its options. Additional subcommands include `bind-c`, `outline`, `lint`, `doc`, and `fast-run`. For native libraries and C headers, see [FFI and C exports](language/ffi.md). For compiler internals, see [compiler architecture](compiler/architecture.md).

## Verify a source checkout

Package from a clean checkout immediately after the three-stage build. Tests and benchmarks built with `--cpu native` can replace runtime objects under `build/` with machine-specific variants.

```sh
python3 tools/package_release.py --version 0.1.0 --verify
python3 tests/run.py
python3 benchmarks/check_workloads.py
```

Run `python3 tests/run.py --list` to inspect the suites. The [optional SQLite and LZ4 integration tests](../tests/interop/README.md) can use downloaded or local upstream archives. The [project map](README.md) links the language, library and compiler documentation.
