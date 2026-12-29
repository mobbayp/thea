"""Paired, single-threaded, indexed BPE. Validate both programs on every sample."""
import argparse
import hashlib
import itertools
import json
import os
from pathlib import Path
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

from benchmark_affinity import pin_cpu

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
HOST = {"darwin": "mac", "win32": "win", "linux": "linux"}[sys.platform]
EXE = ".exe" if HOST == "win" else ""
# From independent pair counting and greedy replacement. The checksum includes
# each rule, its frequency, and both final token streams.
GOLD = ["bench=bpe_tokenizer checksum=202895375:587364567 u64=53181->30543 "
        "test=26529->15601 merges=128", "871429000722020567"]


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--pin-cpu", type=int)
    parser.add_argument("--cxx", default=os.environ.get("CXX") or shutil.which("clang++"))
    parser.add_argument("--baseline", type=Path, help="second checkout, identical workload by default")
    parser.add_argument("--compare-revisions", action="store_true",
                        help="cross both Thea sources and compilers, plus both C++ references")
    parser.add_argument("--iterations", type=int, default=1,
                        help="odd number of timed kernels per process, one warmup if more than one")
    parser.add_argument("--rounds", type=int, default=42)
    args = parser.parse_args()
    if args.compare_revisions and not args.baseline:
        parser.error("--compare-revisions requires --baseline")
    if args.iterations < 1 or args.iterations % 2 == 0:
        parser.error("--iterations must be a positive odd integer")
    block = 6 if args.baseline else 2
    if not args.cxx or args.rounds < block or args.rounds % block:
        parser.error(f"specify clang++ via --cxx and a positive multiple of {block} rounds")
    report = dict(platform=platform.platform(), cpu=platform.processor(), logical_cpus=os.cpu_count(),
                  pin_cpu=args.pin_cpu, workers=1, warmup_rounds=block, gold=GOLD, builds={}, samples=[],
                  iterations=args.iterations, warmup_iterations=int(args.iterations > 1))
    cpu = "-mcpu=native" if platform.machine().lower() in ("arm64", "aarch64") else "-march=native"
    specs = {
        "thea": [ROOT / "build" / HOST / ("thea" + EXE), "build", "--release", "--cpu", "native",
                 HERE / "bpe_tokenizer.th"],
        "cpp": [args.cxx, "-std=c++20", "-O3", cpu, "-ffp-contract=off", "-fno-fast-math",
                HERE / "bpe_tokenizer_reference.cpp"],
    }
    baseline = args.baseline.resolve() if args.baseline else None
    if baseline:
        old = baseline / "benchmarks" / "bpe_tokenizer.th"
        if not args.compare_revisions and old.read_bytes() != specs["thea"][-1].read_bytes():
            raise ValueError("baseline and candidate must use identical tokenizer source")
        specs["before"] = [baseline / "build" / HOST / ("thea" + EXE), *specs["thea"][1:-1], old]
    if args.compare_revisions:
        specs["cpp_before"] = [*specs["cpp"][:-1], baseline / "benchmarks" / "bpe_tokenizer_reference.cpp"]
        specs["compiler"] = [*specs["thea"][:-1], old]
        specs["source"] = [*specs["before"][:-1], specs["thea"][-1]]
        # Balance every position and each ordered pair of neighbours once per six rounds.
        names = list(specs)
        orders = [[names[(i + j) % block] for j in (0, 1, 5, 2, 4, 3)] for i in range(block)]
    else:
        orders = list(itertools.permutations(specs))
    report["orders"] = orders
    with tempfile.TemporaryDirectory(prefix="thea-bpe-") as tmp:
        binaries = {}
        for tag, flags in specs.items():
            root = baseline if tag in ("before", "source") else ROOT
            env = dict(os.environ, THEA_NO_CACHE="1", THEA_LIBRARY_ROOT=str(root / "library"))
            binary = Path(tmp) / ("bench-" + tag + EXE)
            cmd = [*flags, "-o", binary]
            version = subprocess.check_output([flags[0], "--version"], env=env, text=True)
            subprocess.run(cmd, cwd=root, env=env, check=True, timeout=180)
            report["builds"][tag] = dict(version=version.splitlines()[0], command=list(map(str, cmd)),
                                         source_sha256=sha(flags[-1]), binary_sha256=sha(binary))
            binaries[tag] = binary

        pin_cpu(args.pin_cpu)
        for trial in range(-block, args.rounds):
            for tag in orders[trial % block]:
                start = time.perf_counter_ns()
                proc = subprocess.run([binaries[tag], str(args.iterations)], cwd=tmp, capture_output=True,
                                      check=True, timeout=60)
                wall = time.perf_counter_ns() - start
                lines = proc.stdout.decode().splitlines()
                if len(lines) != 3 or lines[:2] != GOLD or not lines[2].startswith("kernel_ns="):
                    raise ValueError((tag, trial, lines))
                ns = int(lines[2].split("=")[1])
                if not 0 < ns <= wall:
                    raise ValueError((tag, trial, ns, wall))
                if trial >= 0:
                    report["samples"].append(dict(trial=trial, program=tag, kernel_ns=ns, process_ns=wall))
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    for tag in specs:
        samples = [r for r in report["samples"] if r["program"] == tag]
        print(tag, {key: statistics.median(s[key] for s in samples) for key in ("kernel_ns", "process_ns")})


if __name__ == "__main__":
    main()
