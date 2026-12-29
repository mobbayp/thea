# Projects (`thea.toml`), CLI, and Compiler Caching

## Installing the CLI

From a source checkout on macOS or Linux (`make install` symlinks `$PREFIX/bin/thea` to `build/<os>/thea`, default `PREFIX=$HOME/.local`):

```sh
make
make install
export PATH="$HOME/.local/bin:$PATH"
thea doctor --json
```

Remove the symlink with `make uninstall`. On Windows, invoke `.\bin\thea.cmd` or `.\build\win\thea.exe` (or add the `bin` folder to your user `Path`).

## Scaffolding a Project

```sh
thea init my_app        # binary package (src/main.th, tests/, thea.toml)
thea init my_lib --lib  # library package (src/lib.th, tests/, thea.toml)
cd my_app
thea build --plan --json
thea run
thea test --json
```

Commands (`build`, `run`, `check`, `test`) automatically discover the nearest `thea.toml` in the current or parent directories.

## Declarative `thea.toml` v2

`thea.toml` is strictly declarative TOML 1.0 (never executed as code). All declared paths are containment-checked against the project root (`..` traversal and symlink escapes emit `THP*` diagnostics).

```toml
[project]
name = "engine_suite"
version = "0.1.0"
entry = "src/main.th"          # or a directory containing main.th
paths = ["shared", "shared/*"] # aliases: include_paths, module_paths
default_targets = ["app"]

[tests]
paths = ["tests"]
exclude = ["tests/slow_*.th"]

[profile.fast]
opt = "speed"                  # "none" (-O0) or "speed" (-O3)
lto = true
fma = true
cpu = "native"

[target.core]
kind = "static"                # "bin" | "lib" | "static" | "shared" | "object"
entry = "core/lib.th"
public_paths = ["core"]
c_sources = ["native/accel.c"]
c_include_dirs = ["native/include"]
public_c_include_dirs = ["native/public_inc"]
c_defines = ["ACCEL_SIMD=1"]

[target.app]
kind = "bin"
entry = "apps/main.th"
uses = ["core"]

[target.app.macos]
frameworks = ["Accelerate"]
objects = ["prebuilt/extra.o"]

[target.app.linux]
libraries = ["blas"]

[target.app.windows]
objects = ["prebuilt/extra.obj"]
libraries = ["vendor/lib/foo.dll"]
```

- **Target kinds & outputs:** `bin`, `lib`, `static` (`lib<name>.a`/`<name>.lib` + `.h`), `shared` (`lib<name>.dylib`/`.so`/`<name>.dll` + `.h`), and `object` (`.o`/`.obj`). Additional optional target keys include `sources`, `output`, `profile`, `default`, `link_libs`, `link_dirs`, and `public_objects`. Built artifacts default to `target/<profile>/` (`target/debug/` for `dev`, `target/release/` for `--release`).
- **DAG propagation:** `uses = [...]` builds dependencies in topological order and propagates `public_paths`, `public_c_include_dirs`, `public_objects`, and rpaths (`@loader_path` on macOS, `$ORIGIN` on Linux).
- **C11 compilation:** `c_sources` compiles C11 files with header dependency tracking and links them alongside Thea code.

### Workspaces and `thea.lock`

```toml
[workspace]
members = ["libs/*", "apps/*"]
exclude = ["apps/experimental"]
default_members = ["apps/cli"]

[workspace.dependencies]
math_ext = { path = "libs/math_ext" }
```

Members inherit workspace dependencies with `{ workspace = true }` or declare local `path` and pinned `git` (`rev`, `tag`, `branch`) dependencies. Thea writes a deterministic `thea.lock`; pass `--locked` in CI to reject lockfile drift.

## CLI Workflows and JSON Diagnostics

```sh
# Project / workspace commands
thea build --plan --json
thea build --release --all --json
thea run --bin app -- arg1 arg2
thea check --all --json
thea test --release --json

# Single-file & tooling commands
thea run app.th --release -- arg1
thea build app.th --release -o build/app -- -lm
thea build api.th --shared
thea check app.th --json                  # array of diagnostic objects ([] on success)
thea check app.th --diagnostic-format=json # {version: 1, diagnostics: [...]}
thea outline app.th --json
thea bind-c header.h out_dir --module mylib
thea fmt src/ --check                     # or --write
thea lint src/
thea doc src/
thea doctor --json
thea lsp
thea repl
```

Arguments after `--` on `thea build` forward to the native linker; arguments after `--` on `thea run` forward to the program. Outside a `thea.toml` project, `thea test` runs the native smoke suite.

## Opt-In Compiler Disk Cache (`THEA_CACHE_DIR`)

Source-file `thea check` and the compiler step of `thea build` support an opt-in disk cache for faster repeated checks and incremental leaf edits. Caching is off by default.

```sh
export THEA_CACHE_DIR="$(mktemp -d)"   # PowerShell: Join-Path $env:LOCALAPPDATA "Thea\Cache"
thea check examples/add.th
THEA_NO_CACHE=1 thea check examples/add.th
unset THEA_CACHE_DIR
```

- **Security:** Use an absolute path writable only by you (treat cached IR as executable code). The CLI ignores relative paths, symlinks at the cache root or its `compiler-v2` subdirectory, and disables caching whenever `THEA_NO_CACHE` is nonempty. Remove `<THEA_CACHE_DIR>/compiler-v2` when idle to reclaim disk space.
- **What gets reused:**
  - Each compiler binary gets an isolated prefix. Parsed modules are stored in a per-entry syntax archive keyed by path and source digest.
  - Whole `check` and LLVM IR results require exact matches on options, working directory, target, resolved import graph, file contents, and adapter inputs. Multiple library roots bypass whole-result reuse.
  - After a successful `check`, body edits in import-free leaf modules containing only unchanged-signature `Int`/`Float`/`Bool` functions over literals/params/locals recheck only the changed leaves; any unsupported edit falls back to a full check.
  - Native builds still invoke the linker, and the cache does not store program output or Direct-IR JIT executables.
- Measure compiler RSS and cached edit latency with `benchmarks/compiler_scaling.py` (see [benchmarks/cpu.md](../benchmarks/cpu.md#compiler-scaling-and-edit-latency)).
