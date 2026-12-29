#!/usr/bin/env python3
"""Compare Thea and C++ kernels in-process, checking every returned checksum."""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import platform
import statistics
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE.parent))
from benchmark_affinity import pin_cpu

sys.path.insert(0, str(ROOT / "tools"))

if sys.platform == "win32":
    from build_windows import find_clang
elif sys.platform == "darwin":
    from build_macos import find_clang
else:
    from build_linux import find_clang

# JSON includes different construction algorithms. The last two cases use
# explicit Thea vectors against scalar C++ source. Report these separately.
CASES = [
    ("splitmix64", (10_000_000,), "scalar"),
    ("saxpy_dot", (4_000_000, 5), "scalar"),
    ("gemm_f32", (512,), "scalar"),
    ("quicksort", (1_000_000,), "scalar"),
    ("radix_sort", (1_000_000,), "scalar"),
    ("json_scan", (165_000,), "build + scan"),
    ("gemm_f32_simd", (512,), "explicit SIMD"),
    ("stream_copy_reduce", (8_000_000, 6), "explicit SIMD"),
]


def bind(lib, name, nargs):
    fn = getattr(lib, name)
    fn.argtypes = [ctypes.c_int64] * nargs
    fn.restype = ctypes.c_uint64
    return fn


def stream_reference(n, reps):
    """Independent scalar oracle for the tiny cases. All sums are exact dyadics."""
    grand = 0.0
    dst = [0.0] * n
    for r in range(reps):
        scale = 1.5 if r % 2 else 0.75
        dst = [((i % 257) - 128) / 64 * scale + 0.25 for i in range(n)]
        grand += sum(dst)
    h = 1469598103934665603
    for value in dst[::64]:
        bits, = struct.unpack("I", struct.pack("f", value))
        h = (h ^ bits) * 1099511628211 % (1 << 64)
    return h ^ struct.unpack("Q", struct.pack("d", grand))[0]


def check(name, args, results, expected=None):
    if len(set(results)) != 1 or (expected is not None and results[0] != expected):
        raise ValueError(f"{name}{args}: checksums {results}, expected {expected}")
    if name in ("quicksort", "radix_sort") and results[0] == 0:
        raise ValueError(f"{name}{args}: unsorted output")


def measure(tlib, clib, trials, warmups):
    rows = {}
    sizes = (0, 1, 2, 7, 8, 9, 15, 16, 17, 18, 31, 32, 33, 63, 64, 65, 129)
    for name, args, group in CASES:
        fns = [bind(tlib, "thea_bench_" + name, len(args)),
               bind(clib, "cpp_bench_" + name.removesuffix("_simd"), len(args))]
        for n in sizes:
            small = (n, *args[1:])
            expected = None
            if name == "stream_copy_reduce":
                expected = stream_reference(*small)
            elif name == "json_scan":
                expected = ((28 * n) << 32) ^ ((123456 + 99 + 875) * n)
            check(name, small, [fn(*small) for fn in fns], expected)

        samples = [[], []]
        expected = None
        if name == "json_scan":
            expected = ((28 * args[0]) << 32) ^ ((123456 + 99 + 875) * args[0])
        if name == "radix_sort":
            expected = rows["quicksort"]["checksum"]
        for r in range(-warmups, trials):
            results = [None, None]
            for idx in (r % 2, 1 - r % 2):
                fn = fns[idx]
                start = time.perf_counter_ns()
                result = fn(*args)
                elapsed = time.perf_counter_ns() - start
                results[idx] = result
                if r >= 0:
                    samples[idx].append(elapsed / 1e6)
            check(name, args, results, expected)
            expected = results[0]

        th, cpp = map(statistics.median, samples)
        row = dict(group=group, args=args, checksum=expected, thea_ms=th, cpp_ms=cpp,
                   thea_samples_ms=samples[0], cpp_samples_ms=samples[1])
        for label, series in (("thea", samples[0]), ("cpp", samples[1])):
            if len(series) > 1:
                q1, _, q3 = statistics.quantiles(series, n=4, method="inclusive")
                row[label + "_iqr_ms"] = q3 - q1
        extra = ""
        if name.startswith("gemm"):
            work = 2 * args[0] ** 3 / 1e6
            extra = f"  {work/th:.1f}/{work/cpp:.1f} GFLOP/s"
        if name == "json_scan":
            size = bind(clib, "cpp_record_bytes", 0)() * args[0]
            row["input_bytes"] = size
            extra = f"  {size/1e3/th:.0f}/{size/1e3/cpp:.0f} MB/s"
        if name == "stream_copy_reduce":
            work = args[0] * args[1] * 4 * 3 / 1e6
            extra = f"  {work/th:.1f}/{work/cpp:.1f} logical GB/s"
        rows[name] = row
        print(f"{name:20} {group:14} {th:8.3f} {cpp:8.3f} {th/cpp:8.3f}x  {expected:#018x}{extra}")
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trials", type=int, default=9)
    parser.add_argument("--warmups", type=int, default=3)
    parser.add_argument("--output", type=Path, help="Write raw timings and build details as JSON")
    parser.add_argument("--pin-cpu", type=int, help="restrict the run to one logical CPU on Windows or Linux")
    opts = parser.parse_args()
    try:
        pin_cpu(opts.pin_cpu)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    if opts.trials < 1 or opts.warmups < 1:
        parser.error("trials and warmups must be positive")
    win = sys.platform == "win32"
    thea = ROOT / "build" / ("win/thea.exe" if win else "mac/thea" if sys.platform == "darwin" else "linux/thea")
    clang = find_clang()
    target = "-mcpu=native" if platform.machine().lower() in ("aarch64", "arm64") else "-march=native"
    ext = ".dll" if win else ".dylib" if sys.platform == "darwin" else ".so"
    sources = [HERE / "thea_showdown.th", HERE / "cpp_showdown.cpp"]
    report = dict(host=platform.platform(), pin_cpu=opts.pin_cpu, trials=opts.trials, warmups=opts.warmups, builds=[])
    with tempfile.TemporaryDirectory(prefix="thea-showdown-") as td:
        paths = [Path(td) / (s.stem + ext) for s in sources]
        commands = [
            [thea, "build", sources[0], "--release", "--cpu", "native", "--shared", "-o", paths[0]],
            [clang, "--driver-mode=g++", "-std=c++20", "-O3", target, "-ffp-contract=off",
             "-fno-fast-math", *(["-dynamiclib"] if sys.platform == "darwin" else
                                 ["-shared"] if win else ["-fPIC", "-shared"]),
             sources[1], "-o", paths[1]],
        ]
        for cmd, source in zip(commands, sources):
            version = subprocess.check_output([cmd[0], "--version"], text=True).splitlines()[0]
            start = time.perf_counter()
            subprocess.run(cmd, cwd=td, check=True, timeout=120)
            elapsed = time.perf_counter() - start
            report["builds"].append(dict(version=version, command=list(map(str, cmd)), seconds=elapsed,
                                         source_sha256=hashlib.sha256(source.read_bytes()).hexdigest()))
            print(f"{version}  build {elapsed:.3f}s")
        print("Median ms per call, including setup, checksums and cleanup")
        print(f"{'Kernel':20} {'Group':14} {'Thea':>8} {'C++':>8} {'Thea/C++':>9}  Checksum")
        libs = []
        try:
            for path in paths:
                libs.append(ctypes.CDLL(str(path)))
            report["rows"] = measure(*libs, opts.trials, opts.warmups)
        finally:
            if win:
                import _ctypes
                for lib in libs:
                    _ctypes.FreeLibrary(lib._handle)
    if opts.output:
        opts.output.parent.mkdir(parents=True, exist_ok=True)
        opts.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
