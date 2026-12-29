# Reproducing CPU Benchmarks

Build the native CLI from the repository root with `make self-host` on
macOS or Linux, or `python tools/build_windows.py --self-host` on Windows.
Let other builds and tests finish. Run each command separately on an idle
machine. Use an x64 developer prompt on Windows to include MSVC.

```sh
python3 benchmarks/compare_cpu.py --output build/cpu-compare/results.json
python3 benchmarks/llvm_showdown/run_showdown.py --output build/kernels.json
python3 benchmarks/run_cpu_chunks.py --trials 9
```

On Windows use `python` and add `--thea build/win/thea.exe` to the worker
command. The first two drivers record build commands, tool versions, source
hashes and individual samples. Their defaults exclude three warmups, vary
the execution order and report the median of nine samples. A wrong answer
stops the comparison. Times have no pass threshold.

## Fresh processes

`compare_cpu.py` measures launch through exit, including argument parsing
and output. Every invocation starts a new process, so JavaScript engines
also start fresh. Compilation of native executables happens beforehand.
Thea uses `--release --cpu native`. The Clang and GCC builds use `-O3`,
native targeting and disabled floating-point contraction and fast math.

- The prime sieve sums primes below 5,000,000. The Mandelbrot grid is
  512 × 512 with an 80-iteration limit. Both have Python reference results
  and seven smaller test sizes. Implementations include Thea, C, Rust, Go,
  Swift, JavaScript (Node and Bun), Python and Ruby. The driver lists
  unavailable tools in the JSON file.
- Eight scalar cases run 20,000,000 rounds with seed 123456789 and six
  small round/seed combinations each. Python checks the U64 arithmetic
  using masking, affine composition and fast doubling. If Rust is installed,
  the driver also builds the corresponding Rust programs. Both optimizers
  may inline helpers. A source-level call need not survive optimization.

## Shared-library kernels

`run_showdown.py` alternates calls to release Thea and Clang C++20 libraries.
Timings include the call, input construction, kernel, checksum and cleanup.
Each pair first runs 17 boundary sizes from zero through 129. Stream tails
and JSON totals also have independent checks. Thea benchmarks that return
scalar checksums rewind their temporary allocations before returning.

Report scalar kernels individually. JSON includes different record builders,
and the explicit F32x8 kernels use scalar C++ source as the comparison.
Logical bytes per second count algorithmic traffic. Hardware counters would
be needed to measure traffic to DRAM.

## Repeatability on hybrid CPUs

On Windows and Linux, both language comparison drivers accept
`--pin-cpu N`. This option restricts the benchmark process and its children
to one available logical CPU for the lifetime of the run. Default runs
leave scheduling unchanged. Use an x64 developer prompt on Windows and
select an allowed logical CPU for that machine.

```sh
python3 benchmarks/llvm_showdown/run_showdown.py --trials 21 --output build/default.json
python3 benchmarks/llvm_showdown/run_showdown.py --trials 21 --pin-cpu 4 --output build/cpu4.json
```

Repeat in reverse order and keep both results. Compare the median together
with the interquartile range (`thea_iqr_ms`, `cpp_iqr_ms`) for each kernel.
The driver records the requested CPU in `pin_cpu`. A single-core run
measures scheduling sensitivity. Leave worker tests free to use all cores.

## Application correctness

Run `python3 benchmarks/check_workloads.py` to verify both applications in
development, release and release with LTO. On Windows use `python`.
The driver checks 1,240 tokenizer cases using an independent Python
implementation. These include all 1,093 sequences of at most six tokens
over three symbols, longer repeated pairs, frequency ties, held-out data
and deterministic randomized cases. It compares the rules and frequencies
in order, both token sequences, the full benchmark checksum and telemetry
output.

- `bpe_tokenizer.th` and `bpe_tokenizer_reference.cpp` both use 16-bit
  tokens, 32-bit positions and a dense frequency table. Training builds
  ordered occurrence lists and updates only the pairs adjacent to each
  replacement. The same scratch space is reset to encode a separate corpus.
  A scan to find the best pair still costs time proportional to the number
  of active pairs. The square frequency table is intended for 256 byte IDs
  plus 128 merges. Use sparse counting for large vocabularies.
- `telemetry.th` processes requests individually. It copies the results of
  request parsing into caller-owned buffers before reclaiming scratch
  memory. Database writes and hash updates happen outside those scopes.
  The log and its in-memory index still grow with the number of records.
  The driver supplies disposable paths for `BENCH_WAL_PATH` and
  `BENCH_CSV_PATH`. When comparing against a service that prebuilds all
  its requests, include input construction on both sides by timing from
  process start through exit.

### Comparing the tokenizer with C++20

Use the same LLVM installation for Thea and Clang++. Pass its full
`clang++` path to `--cxx` if needed. Run the correctness suite first.
On Windows use an x64 developer prompt and `python`. See [tokenizer.md](tokenizer.md)
for published v0.1 measurements and raw CSV samples.

```sh
python3 benchmarks/check_workloads.py
python3 benchmarks/compare_tokenizer.py --output build/bpe.json
python3 benchmarks/compare_tokenizer.py --baseline ../thea-before --output build/bpe-change.json
```

The two programs use one worker each. The driver builds release Thea and
C++20 at `-O3` for the native CPU with strict floating-point flags. It
excludes compilation and runs one complete permutation cycle as a warmup.
It records 42 fresh processes per implementation in balanced order. Adding
`--baseline` tests another self-hosted checkout and requires identical Thea
workload bytes. Each block of six then covers every three-program order.
Use `--pin-cpu N` on Linux or Windows for a separate affinity run.

If the workload changed, add `--compare-revisions` alongside `--baseline`.
This tests both versions of the source on both Thea toolchains, plus each
checkout's C++ reference compiled with the same flags. Each six-round block
balances positions and neighbouring pairs. The tags `before` and `thea`
measure the old and new combinations. `compiler` changes only the toolchain,
`source` changes only the Thea source and `cpp_before` and `cpp` track the
two C++ references. Compare Thea with the reference for the same algorithm.

By default each process times one kernel including corpus generation, training,
encoding, checksums and scratch cleanup. Process time also includes startup,
output and exit. Both programs must report checksum `871429000722020567`.
Exactly 128 rules reduce 53,181 training tokens to 30,543 and 26,529 test
tokens to 15,601. The JSON includes both clocks, actual run order, compiler
versions, build commands and source and binary digests. Keep the C++ index
and workload matched when reporting a language comparison.

For a separate warmed measurement add `--iterations 9`. Each fresh process
runs one untimed kernel and reports the median of nine more, checking the
checksum every time. Process time includes all ten runs. Keep the warmed
and first-kernel measurements separate.

## Compiler scaling and edit latency

Measure compiler peak memory (RSS on Unix, working set on Windows; Linux needs
GNU `/usr/bin/time`) and cached single-leaf edit latency across two checkouts
built with the same LLVM installation (see [`THEA_CACHE_DIR`](../compiler/projects.md#opt-in-compiler-disk-cache-thea_cache_dir)):

```sh
python3 benchmarks/compiler_scaling.py --baseline ../thea-before \
  --sizes 64 256 512 1024 1536 --rss-trials 3 --edit-size 512 --trials 8 \
  --output build/compiler-scaling.json
```

The script requires identical LLVM IR across checkouts, rotates caching off/on
across balanced trials (use a multiple of four), and measures `check`, dev IR
emission, and full dev builds separately.

## Workers

`run_cpu_chunks.py` compares the same 500,003-item reduction across worker
counts, including a serial baseline. Use `--repeat-batches 8` to compare
thread reuse, `--shared-batches 8` for a retained input or `--stream-mib 32`
for file processing. Each mode verifies its results. The stream driver also
checks cancellation. Its memory column reports peak resident size on macOS,
sampled high-water RSS on Linux, and peak working set on Windows. File cache
state and process startup affect throughput. On Linux the stream driver limits
the process to the requested number of logical CPUs. Other hosts use the
default scheduler.

## Numerical light path (RK4)

`benchmarks/light_path.th` (single ray) and `benchmarks/light_path_batch.th`
(batched rays) integrate Fermat's ray equation in a graded-index slab using
binary64 RK4 and can be compared directly against the Python/NumPy references:

```sh
thea run --release benchmarks/light_path.th -- 20000 0.2 0.002 0.1 100 1.5
python3 benchmarks/light_path_reference.py 20000 0.2 0.002 0.1 100 1.5

thea run --release benchmarks/light_path_batch.th -- 4096 1000 0.2 100 1.5
python3 benchmarks/light_path_batch_reference.py --numpy 4096 1000 0.2 100 1.5
```
