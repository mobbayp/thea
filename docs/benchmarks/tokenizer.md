# Thea v0.1 tokenizer measurements

These results compare [Thea](../../benchmarks/bpe_tokenizer.th) and [C++20](../../benchmarks/bpe_tokenizer_reference.cpp) on one single-threaded byte-pair encoding (BPE) task. Both programs train 128 merges and use them to encode a second input. A lower median means less time.

Thea had a lower first-call median in all three environments. On warmed calls, Thea led on Windows and WSL2, and C++ led on macOS. Including startup and exit changed the Windows result in favor of C++. The macOS launch-to-exit medians were within 2% of each other. These results describe two implementations on two machines. Scheduling, library choices and memory allocation can change the ranking.

[Individual samples](tokenizer-samples.csv) · [Benchmark driver](../../benchmarks/compare_tokenizer.py) · [Correctness checks](../../benchmarks/check_workloads.py)

## First call in a fresh process

The clock starts inside the program. It covers generating the inputs, training, encoding and hashing the results. Thea rewinds its scratch storage inside each call and can keep buffers for the next iteration. The loop releases spare buffers after timing. C++ destroys its local vectors before each call returns. These are medians from 60 new processes per program. Displayed times round ties to even.

| Environment | Thea (µs) | C++ (µs) | Thea lower in |
| --- | ---: | ---: | ---: |
| macOS | 516.5 | 545.9 | 51 of 60 rounds |
| WSL2 | 1,034.7 | 1,182.8 | 58 of 60 rounds |
| Windows 11 | 919.6 | 1,269.8 | 57 of 60 rounds |

## Warmed calls

Each of 24 new processes ran the workload once to warm up, then reported its median of nine timed calls. The table shows the median of those 24 process medians.

| Environment | Thea (µs) | C++ (µs) | Thea lower in |
| --- | ---: | ---: | ---: |
| macOS | 429.0 | 408.8 | 8 of 24 rounds |
| WSL2 | 646.3 | 868.3 | 24 of 24 rounds |
| Windows 11 | 668.8 | 1,255.6 | 24 of 24 rounds |

## Launch to exit

The external timer covers the same 60 first-call processes, including startup, printing and exit. Neither clock includes compiling the program.

| Environment | Thea (ms) | C++ (ms) | Thea lower in |
| --- | ---: | ---: | ---: |
| macOS | 2.084 | 2.112 | 24 of 60 rounds |
| WSL2 | 1.537 | 1.916 | 60 of 60 rounds |
| Windows 11 | 5.514 | 5.017 | 5 of 60 rounds |

## Method

- Two computers, three environments. macOS ran on an Apple M6. Windows 11 and Linux under WSL2 ran separately on the same Intel Core i7-13700K. WSL2 is a virtualized environment. Each executable ran on one thread without CPU pinning.
- Thea 0.1.0 used LLVM 23 with `--release --cpu native`. C++20 used Clang++ 23.1.8 on macOS and WSL2, and 23.1.3 on Windows, with `-O3`, `-mcpu=native` (Arm) or `-march=native` (x86), `-ffp-contract=off` and `-fno-fast-math`.
- Both use the same indexed algorithm and tie-breaking rule. Training reduced 53,181 tokens to 30,543. Encoding reduced 26,529 to 15,601. Every timed process had to match those counts and checksum `871429000722020567`. Separately, the Thea implementation passed 1,240 small cases against an independent Python implementation in each of three build modes.
- The driver alternated which program went first, starting each in a fresh process. It discarded two warmup rounds for each experiment. The last column counts paired rounds in which Thea took less time. The CSV includes every measured run, including outliers.
- In the CSV, `kernel_ns` holds the time of the measured call or the within-process median. The warmed rows' `process_ns` cover all ten calls, so the launch-to-exit table uses only rows marked `first`.

## Run the comparison

From a [source build](../getting-started.md#build-from-source), use the same LLVM installation for both languages. These commands compare the two current programs in alternating order. Each command discards two warmup rounds before recording samples. For compiler and source comparisons, see the [revision comparison](cpu.md#comparing-the-tokenizer-with-c20).

```sh
python3 benchmarks/check_workloads.py
python3 benchmarks/compare_tokenizer.py --rounds 60 --output build/first.json
python3 benchmarks/compare_tokenizer.py --rounds 24 --iterations 9 --output build/warm.json
```

On Windows use an x64 developer prompt and replace `python3` with `python`. Use `--cxx` to select a particular Clang++ executable.

### Source SHA-256

- Thea `027fb40d8b9fa3578411292c001f1eecd52b612fe103670b86349be25f9d2390`
- C++ `2a9b7c84ef47cf90e674a402f3a3f6e15d33cf666ae0eb36fbaa962c1805b015`
