#!/usr/bin/env python3
"""Compare two Thea launchers, Rust, C++, and C on x86-64 volatile loops."""
import argparse
import os
import platform
import shlex
import statistics
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


def run(*args):
    print("+", shlex.join(map(str, args)), flush=True)
    return subprocess.check_output(args, cwd=HERE, text=True)


def measure(path, args):
    baseline, candidate = path / "baseline.o", path / "candidate.o"
    symbol, thea_src = "retag", "retag.th"
    c_src, rust_src, driver_src = "retag.c", "retag.rs", "driver.c"
    if args.copy_source:
        # Exercise the project's actual helper body with a public C symbol.
        os_source = args.copy_source.read_text()
        old = "export copy_bytes, crc32"
        if os_source.count(old) != 1:
            raise ValueError(f"{args.copy_source}: no unique copy_bytes export directive")
        thea_src = path / "copy.thea"
        thea_src.write_text(os_source.replace(old, 'export extern "C" copy_bytes', 1))
        symbol, c_src, rust_src, driver_src = "copy_bytes", "copy.c", "copy.rs", "driver_copy.c"
    flags = ["-O3", "-ffreestanding", "-march=x86-64", "-mno-red-zone", "-c"]
    for tool in ["rustc", "g++", "cc"]:
        print(run(tool, "--version").splitlines()[0])
    for launcher, dest in [(args.baseline, baseline), (args.candidate, candidate)]:
        run(launcher.resolve(), "compile", thea_src, dest,
            "--target", "freestanding-x86_64", "--optimize", "speed")
    run("rustc", "--crate-type=lib", "--emit=obj", "-Copt-level=3", "-Cpanic=abort",
        "-Cno-redzone=yes", "-Ctarget-cpu=x86-64", rust_src, "-o", path / "rust.o")
    run("g++", "-x", "c++", "-std=c++17", "-fno-exceptions", "-fno-rtti",
        *flags, c_src, "-o", path / "cxx.o")
    run("cc", "-std=c11", *flags, c_src, "-o", path / "c.o")

    samples = {name: [] for name in ("baseline", "candidate", "rust", "cxx", "c")}
    sizes = {}
    objects = []
    for name in samples:
        obj = path / (name + ".o")
        text_bytes = sum(int(line.split()[1]) for line in run("size", "-A", obj).splitlines()
                         if line.startswith(".text"))
        symbols = run("readelf", "--wide", "-s", obj).splitlines()
        function_bytes, = [int(line.split()[2]) for line in symbols if line.endswith(" " + symbol)]
        sizes[name] = (obj.stat().st_size, text_bytes, function_bytes)
        if run("nm", "-u", obj).strip():
            raise RuntimeError(f"{obj}: not self-contained")
        run("objcopy", "--redefine-sym", symbol + "=" + name, obj)
        objects.append(obj)

    exe = path / "driver"
    run("cc", "-std=c11", "-O3", "-no-pie", "-Wl,-z,noexecstack", driver_src,
        *objects, "-o", exe)
    for repeat in range(3):
        raw = run(exe)
        print(raw, end="")
        for row in raw.splitlines():
            name, trial, ns = row.split()
            samples[name].append(float(ns))
        print("Repeat", repeat + 1, "medians (ns/entry):",
              {name: statistics.median(values[-15:]) for name, values in samples.items()})
    print(f"implementation   .o bytes    text bytes    {symbol} bytes   median ns/entry   [Q1,Q3]")
    for name, values in samples.items():
        if len(values) != 45:
            raise RuntimeError(f"{name}: expected 45 timings")
        q1, median, q3 = statistics.quantiles(values, n=4, method="inclusive")
        total, text_bytes, function_bytes = sizes[name]
        print(f"{name:12} {total:12} {text_bytes:13} {function_bytes:14} "
              f"{median:17.4f}   [{q1:.4f},{q3:.4f}]")



if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True, help="unmodified build/thea")
    parser.add_argument("--candidate", type=Path, default=Path("build/thea"))
    parser.add_argument("--copy-source", type=Path, nargs="?",
                        const=HERE.parents[1] / "os/kernel/memory/bytes.th",
                        help="benchmark AnorOS copy_bytes instead of retag")
    args = parser.parse_args()
    if platform.system() != "Linux" or platform.machine() != "x86_64":
        parser.error("run on x86-64 Linux")
    os.environ["THEA_NO_CACHE"] = "1"
    cpu = min(os.sched_getaffinity(0))
    os.sched_setaffinity(0, {cpu})
    print("Pinned CPU:", cpu)
    with tempfile.TemporaryDirectory() as tmp:
        measure(Path(tmp), args)
