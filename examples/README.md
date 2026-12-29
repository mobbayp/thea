# Running Thea examples

Build the compiler, install the global `thea` command on your `PATH`, and check
the example sources:

```sh
make
make install
make check-examples
thea run examples/hello.th
thea run examples/add.th
thea run examples/native_threads.th
```

Run `make test-examples` for the [Datalog](datalog/), [Pattern](pattern/),
[Mica](mica/), [delivery planner](delivery_planner/), and
[model checker](model_checker/) verification suites. They write to `build/`.

## Native libraries & `thea.toml` projects

The [BLAS](blas/), [SQLite and HTTP](native_libraries/), and
[sensor pipeline](data_pipeline/) examples include `thea.toml` project manifests.
For the BLAS example, `examples/blas/thea.toml` automatically selects
`-framework Accelerate` on macOS and `-lblas` on Linux:

```sh
cd examples/blas && thea build --release && ./target/release/app
```

When building single files directly, pass native linker arguments after `--`
(`-framework Accelerate` is macOS-only; on Linux pass `-lblas`):

```sh
# macOS (Accelerate framework is macOS-only):
thea build examples/accelerate_matmul.th -o build/matmul --release -- -framework Accelerate
./build/matmul
thea build examples/blas/main.th -o build/blas-demo --release -- -framework Accelerate
./build/blas-demo

# Linux (LP64 CBLAS):
thea build examples/blas/main.th -o build/blas-demo --release -- -lblas
./build/blas-demo
```

The [SQLite and HTTP examples](native_libraries/README.md) and the
[sensor pipeline](data_pipeline/README.md) document their native dependencies
and linking options.

## Device code

The programs in `device/` need a Metal device at run time. The CUDA shader
can emit PTX without a CUDA device. Run it with `--ptx` to inspect the kernel.

```sh
thea run examples/device/metal_compute.th
thea build examples/cuda/shader.th -o build/shader --release
./build/shader --ptx
```
