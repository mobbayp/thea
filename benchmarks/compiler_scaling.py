"""Measure compiler RSS, CLI latency and edit latency against a second self-hosted tree."""
import argparse
import ctypes
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
HOST = {"darwin": "mac", "win32": "win", "linux": "linux"}[sys.platform]
EXE = ".exe" if HOST == "win" else ""
TRIPLE = {"mac": "aarch64-apple-darwin", "win": "x86_64-pc-windows-msvc",
          "linux": ("aarch64" if platform.machine() == "aarch64" else "x86_64") + "-unknown-linux-gnu"}[HOST]


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def generate(work, n):
    work.mkdir()
    imports, calls = [], []
    for i in range(n):
        imports.append(f"import part{i}\n")
        functions = []
        for j in range(8):
            functions.append(f"calc{j}(x: Int) -> Int\n  a = x + {i+j}\n  b = a * 2\n  b - {i}\n\n")
            calls.append(f"total += part{i}.calc{j}(total % 64)\n")
        (work / f"part{i}.th").write_bytes("".join(functions).encode())
    main = "".join(imports) + "\nmut total = 0\n" + "".join(calls) + "print(total)\n"
    (work / "main.th").write_bytes(main.encode())


def expected(n, edit):
    total = 0
    for i in range(n):
        for j in range(8):
            total += 2 * (total % 64 + i + j + (i == n - 1 and j == 0 and edit)) - i
    return str(total)


def peak_bytes(cmd, cwd, env):
    if HOST == "win":
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("size", wintypes.DWORD), ("faults", wintypes.DWORD),
                        ("peak", ctypes.c_size_t), ("other", ctypes.c_size_t * 7)]

        with subprocess.Popen(cmd, cwd=cwd, env=env) as proc:
            if proc.wait(timeout=180):
                raise RuntimeError(cmd)
            counts = Counters()
            counts.size = ctypes.sizeof(counts)
            handle = wintypes.HANDLE(int(proc._handle))
            if not ctypes.windll.psapi.GetProcessMemoryInfo(handle, ctypes.byref(counts), counts.size):
                raise ctypes.WinError()
            return counts.peak
    mac = HOST == "mac"
    args = ["-l"] if mac else ["-f", "maxrss=%M"]
    run = subprocess.run(["/usr/bin/time", *args, *cmd], cwd=cwd, env=env,
                         stderr=subprocess.PIPE, timeout=180)
    metric = re.search(rb"(\d+)\s+maximum resident" if mac else rb"maxrss=(\d+)", run.stderr)
    if run.returncode or not metric:
        raise RuntimeError(run.stderr.decode(errors="replace"))
    return int(metric[1]) * (1 if mac else 1024)


def tool(root, name="thea"):
    return root / "build" / HOST / (name + EXE)


def environment(root, cache=None):
    env = dict(os.environ, THEA_LIBRARY_ROOT=str(root / "library"))
    env.pop("THEA_NO_CACHE", None)
    env.pop("THEA_CACHE_DIR", None)
    if cache:
        env["THEA_CACHE_DIR"] = str(cache)
    return env


def rss(work, trees, n, trials):
    rows = []
    ir = work / "app.ll"
    digest = None
    for mode in ("check", "llvm"):
        for i in range(trials):
            for label in list(trees)[::1 if i % 2 == 0 else -1]:
                root = trees[label]
                ir.unlink(missing_ok=True)
                cmd = [tool(root, "thea-compiler"), mode, "main.th",
                       ir.name if mode == "llvm" else "", root / "library", TRIPLE if mode == "llvm" else "", "none"]
                peak = peak_bytes(cmd, work, environment(root))
                if peak <= 0:
                    raise RuntimeError("missing peak memory")
                if mode == "llvm":
                    digest = digest or sha(ir)
                    if sha(ir) != digest:
                        raise ValueError(f"different generated IR for {n} modules ({label})")
                rows.append(dict(modules=n, trial=i, mode=mode, variant=label,
                                 peak_bytes=peak, ir_sha256=digest))
    return rows


def latency(work, trees, n, trials):
    rows = []
    leaf = work / f"part{n-1}.th"
    original = leaf.read_bytes()
    # Keep the size fixed even at a decimal boundary.
    delta = 1 if n % 10 else -1
    edited = original.replace(f"x + {n-1}\n".encode(), f"x + {n-1+delta}\n".encode(), 1)
    if edited == original or len(edited) != len(original):
        raise ValueError("invalid edit")
    answers = [expected(n, change) for change in (0, delta)]
    if answers[0] == answers[1]:
        raise ValueError("unobservable edit")
    variants = ["before", "after", "before_cached", "cached"]
    for mode, output in [("check", None), ("ir", "app.ll"), ("link", "app" + EXE)]:
        hashes = {}
        for i in range(-1, trials):
            start = i % len(variants)
            order = variants[start:] + variants[:start]
            for label in order:
                root = trees["before" if label in ("before", "before_cached") else "after"]
                cache = work / f"cache-{mode}-{i}-{label}" if label.endswith("cached") else None
                env = environment(root, cache)
                cmd = [tool(root), "check", "main.th"] if not output else [
                    tool(root), "build", "--dev", "main.th", "-o", output]
                leaf.write_bytes(original)
                for state in ("fresh", "unchanged", "edited"):
                    if state == "edited":
                        leaf.write_bytes(edited)
                    if output:
                        (work / output).unlink(missing_ok=True)
                    ts = time.perf_counter_ns()
                    result = subprocess.run(cmd, cwd=work, env=env, capture_output=True, timeout=180)
                    elapsed = time.perf_counter_ns() - ts
                    if result.returncode:
                        raise RuntimeError((cmd, result.stdout, result.stderr))
                    if mode == "link":
                        actual = subprocess.check_output([work / output], cwd=work, timeout=20)
                        if actual.decode().strip() != answers[state == "edited"]:
                            raise ValueError((state, label, actual, answers))
                    if mode == "ir":
                        digest = sha(work / output)
                        if hashes.setdefault(state == "edited", digest) != digest:
                            raise ValueError((state, label, "different IR"))
                    if i >= 0:
                        rows.append(dict(modules=n, trial=i, mode=mode, variant=label,
                                         state=state, ns=elapsed))
                if cache:
                    files = [f for f in cache.rglob("*") if f.is_file()]
                    if not any("bld_m_" in f.name and f.suffix == ".bin" for f in files):
                        raise RuntimeError("compiler cache unavailable")
                    if i >= 0:
                        rows[-1].update(cache_files=len(files), cache_bytes=sum(f.stat().st_size for f in files))
        print(mode, {label: [round(statistics.median(
            r["ns"] for r in rows if (r["mode"], r["variant"], r["state"]) == (mode, label, state)
        ) / 1e6, 2) for state in ("fresh", "unchanged", "edited")] for label in variants}, flush=True)
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", required=True, type=Path)
    parser.add_argument("--candidate", default=ROOT, type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--sizes", type=int, nargs="+", default=[64, 256, 512, 1024])
    parser.add_argument("--edit-size", type=int, default=512)
    parser.add_argument("--trials", type=int, default=8)
    parser.add_argument("--rss-trials", type=int, default=3)
    args = parser.parse_args()
    if min(*args.sizes, args.edit_size, args.trials, args.rss_trials) < 1:
        parser.error("sizes and trial counts must be positive")
    trees = {"before": args.baseline.resolve(), "after": args.candidate.resolve()}
    report = dict(platform=platform.platform(), target=TRIPLE, logical_cpus=os.cpu_count(),
                  functions_per_module=8, warmup_series=1, rss=[], tools={})
    for label, root in trees.items():
        report["tools"][label] = {k: sha(tool(root, k)) for k in ("thea", "thea-compiler")}
    with tempfile.TemporaryDirectory(prefix="thea-scale-") as tmp:
        for n in args.sizes:
            with tempfile.TemporaryDirectory(dir=tmp) as case:
                work = Path(case).resolve() / "project"
                generate(work, n)
                report["rss"].extend(rss(work, trees, n, args.rss_trials))
                print(f"{n} modules passed", flush=True)
        work = Path(tmp).resolve() / "edits"
        generate(work, args.edit_size)
        report["latency"] = latency(work, trees, args.edit_size, args.trials)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
