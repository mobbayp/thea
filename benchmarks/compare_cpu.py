#!/usr/bin/env python3
"""Compare release executables and scripts in fresh processes. Requires a built Thea."""
from __future__ import annotations

import argparse
import functools
import hashlib
import json
import os
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from benchmark_affinity import pin_cpu
from cross_language import loops

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
WIN = sys.platform == "win32"
MAC = sys.platform == "darwin"
HOST = "win" if WIN else "mac" if MAC else "linux"
EXE = ".exe" if WIN else ""
DEFAULT_THEA = ROOT / "build" / HOST / ("thea" + EXE)
NATIVE = "-mcpu=native" if platform.machine().lower() in ("arm64", "aarch64") else "-march=native"
MASK = (1 << 64) - 1
A, B = 6364136223846793005, 1442695040888963407
SCALAR = {"integer": ("xorshift",), "recurrence": ("affine", "fibonacci"),
          "control": ("straight", "branches", "nested", "helpers", "calls")}


def power_map(a, b, n, value):
    """Apply x -> a*x + b modulo 2**64 n times by squaring."""
    while n:
        if n & 1:
            value = (a * value + b) & MASK
        b = (a * b + b) & MASK
        a = (a * a) & MASK
        n >>= 1
    return value


def fib_pair(n):
    if not n:
        return 0, 1
    x, y = fib_pair(n // 2)
    a, b = (x * (2*y - x)) & MASK, (x*x + y*y) & MASK
    return (b, (a + b) & MASK) if n & 1 else (a, b)


@functools.lru_cache(None)
def scalar_result(mode, n, seed):
    if mode == "xorshift":
        x = seed
        for _ in range(n):
            x ^= (x << 13) & MASK
            x ^= x >> 7
            x ^= (x << 17) & MASK
        return x
    if mode == "fibonacci":
        x, y = fib_pair(n)
        return (x * seed + y * (seed ^ 1140071481932319848)) & MASK
    if mode == "branches":
        c, d = 2862933555777941757, 3037000493
        x = power_map(A*c, B*c + d, n // 2, seed)
        return (x*A + B) & MASK if n & 1 else x
    if mode == "nested":
        offset = 0
        for i in range(4):
            offset = (offset*A + B + i) & MASK
        return power_map(pow(A, 4, 1 << 64), offset, n, seed)
    return power_map(A, B, n, seed)


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def run(cmd, expected):
    start = time.perf_counter_ns()
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=90)
    elapsed_ms = (time.perf_counter_ns() - start) / 1e6
    if p.returncode or p.stdout.strip() != str(expected).encode():
        raise RuntimeError(f"{cmd} expected {expected}, got {p.stdout!r}, exit {p.returncode}: {p.stderr!r}")
    return elapsed_ms


def measure(programs, args, expected, opts):
    samples = {label: [] for label in programs}
    labels = list(programs)
    orders = []
    for i in range(-opts.warmups, opts.trials):
        shift = i % len(labels)
        order = labels[shift:] + labels[:shift]
        if i >= 0:
            orders.append(order)
        for label in order:
            ms = run(programs[label] + args, expected)
            if i >= 0:
                samples[label].append(ms)
    medians = {label: statistics.median(values) for label, values in samples.items()}
    print("  ".join(f"{name} {value:.3f}" for name, value in medians.items()), flush=True)
    return dict(args=args, expected=str(expected), median_ms=medians, samples_ms=samples, orders=orders)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--thea", type=Path, default=DEFAULT_THEA)
    parser.add_argument("--rustc", default="rustc")
    parser.add_argument("--trials", type=int, default=9)
    parser.add_argument("--warmups", type=int, default=3)
    parser.add_argument("--output", type=Path, default=ROOT / "build/cpu-compare/results.json")
    parser.add_argument("--pin-cpu", type=int, help="restrict the run to one logical CPU on Windows or Linux")
    opts = parser.parse_args()
    try:
        pin_cpu(opts.pin_cpu)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    if opts.trials < 1 or opts.warmups < 1:
        parser.error("trials and warmups must be positive")
    thea = str(opts.thea.resolve())
    sys.path.insert(0, str(ROOT / "tools"))
    if WIN:
        from build_windows import find_clang
    elif MAC:
        from build_macos import find_clang
    else:
        from build_linux import find_clang
    cc = find_clang()
    report = dict(host=platform.platform(), logical_cpus=os.cpu_count(), pin_cpu=opts.pin_cpu, warmups=opts.warmups, trials=opts.trials,
                  versions={}, skipped=[], programs={}, rows={})
    thea_flags = [thea, "build", "--release", "--cpu", "native"]
    rustc = str(Path(opts.rustc).absolute()) if Path(opts.rustc).is_file() else opts.rustc
    rust_flags = [rustc, "-O", "-C", "target-cpu=native"]
    c_flags = ["-std=c17", "-O3", NATIVE, "-ffp-contract=off", "-fno-fast-math"]
    compilers = {
        "Thea": ("th", thea_flags), "Clang C": ("c", [cc, *c_flags]),
        "Rust": ("rs", rust_flags), "Go": ("go", ["go", "build"]),
        "Swift": ("swift", ["swiftc", "-O", "-whole-module-optimization"]),
    }
    if sys.platform.startswith("linux"):
        compilers["GCC C"] = ("c", ["gcc", *c_flags])
    if WIN:
        compilers["MSVC C"] = ("c", ["cl", "/nologo", "/O2", "/fp:strict", "/arch:AVX2"])
    scripts = {"Node": ("js", "node"), "Bun": ("js", "bun"),
               "Python": ("py", sys.executable), "Ruby": ("rb", "ruby")}

    with tempfile.TemporaryDirectory(prefix="thea-cpu-") as tmp:
        def version(label, tool):
            if not shutil.which(tool):
                if label == "Thea":
                    parser.error(f"build Thea first, missing {tool}")
                report["skipped"].append(label)
                return False
            flag = "version" if label == "Go" else "/?" if label == "MSVC C" else "--version"
            text = subprocess.check_output([tool, flag], stderr=subprocess.STDOUT, text=True)
            report["versions"][label] = text.splitlines()[0]
            return True

        def build(label, src, base):
            exe = Path(tmp) / (src.stem + "-" + label.replace(" ", "") + EXE)
            if label == "Go":
                cmd = [*base, "-o", str(exe), str(src)]
            elif label == "MSVC C":
                cmd = [*base, str(src), "/Fe:" + str(exe)]
            else:
                cmd = [*base, str(src), "-o", str(exe)]
            t = time.perf_counter_ns()
            subprocess.run(cmd, cwd=tmp, check=True, timeout=120)
            build_ms = (time.perf_counter_ns() - t) / 1e6
            report["programs"][exe.name] = dict(cmd=cmd, source_sha256=digest(src),
                build_ms=build_ms, bytes=exe.stat().st_size, binary_sha256=digest(exe))
            return [str(exe)]

        multi = {}
        for label, (ext, flags) in compilers.items():
            if version(label, flags[0]):
                multi[label] = build(label, HERE / "cross_language" / ("loops." + ext), flags)
        for label, (ext, tool) in scripts.items():
            if version(label, tool):
                src = HERE / "cross_language" / ("loops." + ext)
                multi[label] = [tool, str(src)]
                report["programs"][label] = dict(cmd=multi[label], source_sha256=digest(src))
        scalar = {}
        for family in SCALAR:
            scalar[family] = {"Thea": build("Thea", HERE / f"cpu_{family}.th", thea_flags)}
            if "Rust" in multi:
                scalar[family]["Rust"] = build("Rust", HERE / f"cpu_{family}_reference.rs", rust_flags)
        print("Skipped unavailable tools:", ", ".join(report["skipped"]) or "none")
        print("Validating boundary cases and computing reference outputs...", flush=True)
        cases = {}
        for mode, n in (("sieve", 5_000_000), ("mandelbrot", 512)):
            oracle = getattr(loops, mode)
            for small in (0, 1, 2, 3, 17, 65, 257):
                expected = oracle(small)
                for cmd in multi.values():
                    run([*cmd, mode, str(small)], expected)
            cases[mode] = (multi, [mode, str(n)], oracle(n))
        for family, modes in SCALAR.items():
            for mode in modes:
                prefix = [] if mode == "xorshift" else [mode]
                for n, seed in ((0, 1), (1, 0), (2, 97), (7, 2**63-1), (16, 31), (257, 42)):
                    expected = scalar_result(mode, n, seed)
                    for cmd in scalar[family].values():
                        run([*cmd, *prefix, str(n), str(seed)], expected)
                n, seed = 20_000_000, 123456789
                cases[mode] = (scalar[family], [*prefix, str(n), str(seed)], scalar_result(mode, n, seed))

        print("Median fresh process ms, including startup, argument parsing and output")
        for name, case in cases.items():
            print(f"{name:12}", end=" ", flush=True)
            report["rows"][name] = measure(*case, opts)
        opts.output.parent.mkdir(parents=True, exist_ok=True)
        opts.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"Validated all samples. Results saved to {opts.output}")


if __name__ == "__main__":
    main()
