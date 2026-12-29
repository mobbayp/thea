#!/usr/bin/env python3
"""Measure a Thea integer kernel, repeated native batches, or a bounded file scan."""
import argparse
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
MASK = (1 << 64) - 1
GRAIN = 16384


def reference(count, seed):
    """Small input check against independent integer arithmetic."""
    total = 0
    for item in range(count):
        x = seed ^ item
        for _ in range(96):
            x = ((x ^ (x >> 12)) * 0x2545f4914f6cdd1d) & MASK
            x = (x ^ (x << 25)) & MASK
            x ^= x >> 27
        total = (total + x) & MASK
    return total


def run(exe, workers, count, seed, env):
    started = time.perf_counter_ns()
    result = subprocess.check_output([exe, str(workers), str(count), str(seed)], cwd=ROOT,
                                     env=env, text=True, timeout=120)
    return int(result.strip()) & MASK, (time.perf_counter_ns() - started) / 1e9


def measure(exe, count, trials, variants, env):
    seed = 1234567
    small = reference(29, seed)
    for workers in variants:
        got, _ = run(exe, workers, 29, seed, env)
        assert got == small, (workers, got, small)
    expected, _ = run(exe, 0, count, seed, env)
    print("checksum", expected, flush=True)
    for workers in variants:
        assert run(exe, workers, count, seed, env)[0] == expected
    samples = {workers: [] for workers in variants}
    for trial in range(trials):
        # Rotate dispatch order to avoid bias from host drift or warmup.
        for position in range(len(variants)):
            workers = variants[(position + trial) % len(variants)]
            got, elapsed = run(exe, workers, count, seed, env)
            assert got == expected, (workers, got, expected)
            samples[workers].append(elapsed)
            print(f"trial {trial + 1} {workers} {elapsed:.9f}", flush=True)
    med = {workers: statistics.median(t) for workers, t in samples.items()}
    print("requested  actual  median_ms    Q1_ms    Q3_ms  vs_serial  items_per_second")
    for workers in variants:
        q1, _, q3 = statistics.quantiles(samples[workers], n=4, method="inclusive")
        actual = min(workers, 64, max(1, count // GRAIN)) if workers else 0
        print(f"{workers:9} {actual:7} {1000 * med[workers]:10.3f} {1000 * q1:8.3f} "
              f"{1000 * q3:8.3f} {med[0] / med[workers]:9.3f}x {count / med[workers]:17.0f}")


def measure_reuse(exe, count, repeats, trials, workers, env):
    seed = 1234567

    def sample(mode, count):
        started = time.perf_counter_ns()
        got = subprocess.check_output(
            [exe, str(workers), str(count), str(seed), mode, str(repeats)],
            cwd=ROOT, env=env, text=True, timeout=120,
        )
        return int(got.strip()) & MASK, (time.perf_counter_ns() - started) / 1e6

    modes = ["restart", "reuse"]
    small = sum(reference(3, seed + index) for index in range(repeats)) & MASK
    for mode in modes:
        assert sample(mode, 3)[0] == small
    checksum, _ = sample("restart", count)
    assert sample("reuse", count)[0] == checksum
    samples = {mode: [] for mode in modes}
    for trial in range(trials):
        for mode in (reversed(modes) if trial % 2 else modes):
            got, elapsed = sample(mode, count)
            assert got == checksum, (mode, got, checksum)
            samples[mode].append(elapsed)
            print(f"trial {trial + 1} {mode} {elapsed:.3f} ms", flush=True)
    med = {mode: statistics.median(values) for mode, values in samples.items()}
    print(f"{repeats} batches × {count} items, {min(count, workers, 64)} workers, checksum {checksum}")
    print(f"restart {med['restart']:.3f} ms, reuse {med['reuse']:.3f} ms, "
          f"{med['restart'] / med['reuse']:.3f}x")


def measure_shared(exe, count, repeats, trials, variants, env):
    # Each complete 256-word period is a permutation of 0..255.
    periods, tail = divmod(count, 256)
    remainder = ((73 * i + 13) % 256 for i in range(tail))
    expected = (repeats * (periods * sum(range(128, 256)) +
                           sum(x for x in remainder if x > 127))) & MASK
    samples = {n: [] for n in variants}
    for trial in range(trials + 1):
        for pos in range(len(variants)):
            n = variants[(trial + pos) % len(variants)]
            out = subprocess.check_output(
                [exe, "shared", str(n), str(count), str(repeats)], cwd=ROOT,
                env=env, text=True, timeout=120)
            got, ns = map(int, out.split())
            assert got & MASK == expected, (n, got, expected)
            if trial:  # skip warmup
                samples[n].append(ns / 1e6)
    print(f"shared frame: {count} words × {repeats} batches, checksum {expected}")
    print("workers median_ms Q1_ms Q3_ms")
    for n, times in samples.items():
        q1, med, q3 = statistics.quantiles(times, n=4, method="inclusive")
        print(f"{n:7} {med:9.3f} {q1:.3f} {q3:.3f}")


def stream_fixture(path, mib):
    """Deterministic, nonuniform binary log with a short final block."""
    with path.open("wb") as log:
        for i in range(mib * 16):
            line = f"{i:08x} cpu={i % 8} job=complete ".encode() + b"x" * (i % 79) + b"\n"
            log.write((line * (65536 // len(line) + 1))[:65536])
        log.write(bytes(range(256)) + b"\x00\n\n\xff\n")


def stream_reference(path, width):
    if not path.is_file():
        raise ValueError("stream benchmark requires a regular file")
    total = count = lines = weighted = 0
    with path.open("rb") as log:
        while data := log.read(width):
            count += 1
            n = data.count(b"\n")
            total += len(data)
            lines += n
            weighted += n * count
    return total, count, lines & MASK, weighted & MASK


def windows_stream_sample(command, env):
    """Windows has no wait4. Query peak working set on the finished process."""
    import ctypes as ct
    from ctypes import wintypes as wt

    class MemoryCounters(ct.Structure):
        _fields_ = [("cb", wt.DWORD), ("PageFaultCount", wt.DWORD),
                    ("PeakWorkingSetSize", ct.c_size_t), ("WorkingSetSize", ct.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ct.c_size_t), ("QuotaPagedPoolUsage", ct.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ct.c_size_t), ("QuotaNonPagedPoolUsage", ct.c_size_t),
                    ("PagefileUsage", ct.c_size_t), ("PeakPagefileUsage", ct.c_size_t)]

    query = ct.WinDLL("psapi", use_last_error=True).GetProcessMemoryInfo
    query.argtypes = (wt.HANDLE, ct.POINTER(MemoryCounters), wt.DWORD)
    query.restype = wt.BOOL
    start = time.monotonic_ns()
    with subprocess.Popen(command, cwd=ROOT, env=env, text=True, stdout=subprocess.PIPE) as child:
        try:
            output, _ = child.communicate(timeout=120)
        except subprocess.TimeoutExpired:
            child.kill()
            child.communicate()
            raise
        elapsed = (time.monotonic_ns() - start) / 1e9
        if child.returncode:
            raise subprocess.CalledProcessError(child.returncode, command, output)
        info = MemoryCounters()
        info.cb = ct.sizeof(info)
        if not query(int(child._handle), ct.byref(info), info.cb):
            raise ct.WinError(ct.get_last_error())
    return tuple(map(int, output.split())), elapsed, info.PeakWorkingSetSize / 1024


def stream_sample(exe, path, workers, width, stop, env):
    # Pin the whole process (producer included), not just its pthreads, on
    # Linux. Elsewhere the worker count is a request, not a core measurement.
    affinity = os.sched_getaffinity(0) if hasattr(os, "sched_setaffinity") else None
    command = [exe, "stream", path, str(workers), str(width), str(stop)]
    if sys.platform == "win32":
        return windows_stream_sample(command, env)
    start = time.monotonic_ns()
    try:
        if affinity:
            os.sched_setaffinity(0, sorted(affinity)[:workers])
        child = subprocess.Popen(command, cwd=ROOT, env=env, text=True, stdout=subprocess.PIPE)
    finally:
        if affinity:
            os.sched_setaffinity(0, affinity)
    # Small fixed-size stdout. Linux wait4 may include the interpreter's
    # pre-exec RSS; sample the executable's own high-water mark instead.
    high_water = 0
    status_path = Path(f"/proc/{child.pid}/status")
    with child:
        while True:
            pid, status, usage = os.wait4(child.pid, os.WNOHANG)
            if pid:
                child.returncode = os.waitstatus_to_exitcode(status)
                break
            if time.monotonic_ns() - start > 120_000_000_000:
                child.kill()
                raise subprocess.TimeoutExpired(command, 120)
            if sys.platform == "linux":
                try:
                    for line in status_path.read_text().splitlines():
                        if line.startswith("VmHWM:"):
                            high_water = max(high_water, int(line.split()[1]))
                        if affinity and line.startswith("Cpus_allowed:"):
                            assert int(line.split()[1].replace(",", ""), 16).bit_count() == workers
                except (FileNotFoundError, ProcessLookupError):
                    pass  # exited during the sample
            time.sleep(0.001)
        elapsed = (time.monotonic_ns() - start) / 1e9
        output = child.stdout.read()
        if child.returncode:
            raise subprocess.CalledProcessError(child.returncode, command, output)
    rss_kib = high_water if sys.platform == "linux" else usage.ru_maxrss / (1024 if sys.platform == "darwin" else 1)
    return tuple(map(int, output.split())), elapsed, rss_kib


def measure_stream(exe, path, width, trials, variants, env):
    expected = stream_reference(path, width)
    size = expected[0]
    if not size:
        raise ValueError("stream benchmark requires a non-empty file")
    stop = min(size, width * 16)
    print(f"input_bytes={size} slots=16 block_bytes={width} ring_bytes={16*width} "
          f"LF={expected[2]} weighted={expected[3]} cpu_affinity={hasattr(os, 'sched_setaffinity')}")
    samples = {w: [] for w in variants}
    for turn in range(trials):
        for i in range(len(variants)):
            workers = variants[(i + turn) % len(variants)]
            result, elapsed, rss = stream_sample(exe, path, workers, width, 0, env)
            scan = (*result[:2], result[2] & MASK, result[3] & MASK)
            assert scan == expected and result[8:] == (0, 0), (result, expected)
            peak, ticks, gap, misses = result[4:8]
            assert 0 < peak <= 16 and ticks > 0
            halted, _, _ = stream_sample(exe, path, workers, width, stop, env)
            discarded, cancel_ns = halted[8:]
            assert halted[0] == stop and 0 < discarded <= 16 and cancel_ns >= 0, halted
            assert halted[1] + discarded == (stop + width - 1) // width, halted
            samples[workers].append((elapsed, rss, gap, cancel_ns))
            print(f"trial={turn+1} workers={workers} s={elapsed:.6f} sampled_peak_kib={rss:.0f} "
                  f"slots={peak} turns={ticks} worst_gap_ms={gap/1e6:.3f} over_16.67ms={misses} "
                  f"discarded={discarded} cancel_ms={cancel_ns/1e6:.3f}", flush=True)
    medians = {w: statistics.median(s[0] for s in rows) for w, rows in samples.items()}
    print("workers median_MiB/s vs_1_worker observed_KiB max_turn_ms median_cancel_ms max_cancel_ms")
    for workers, rows in samples.items():
        _, rss, gaps, cancels = zip(*rows)
        print(f"{workers:7} {size / (1024**2 * medians[workers]):12.2f} "
              f"{medians[1] / medians[workers]:10.2f}x {max(rss):11.0f} {max(gaps)/1e6:11.3f} "
              f"{statistics.median(cancels)/1e6:16.3f} {max(cancels)/1e6:13.3f}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--thea", type=Path, default=ROOT / "build/thea")
    ap.add_argument("--count", type=int, default=500_003)
    ap.add_argument("--trials", type=int, default=10)
    ap.add_argument("--max-workers", type=int, default=8)
    modes = ap.add_mutually_exclusive_group()
    modes.add_argument("--stream-mib", type=int, help="scan this many MiB of generated binary log data")
    modes.add_argument("--stream-file", type=Path, help="scan this regular file instead")
    ap.add_argument("--block-kib", type=int, default=256, help="streaming block size, at most 4096 KiB")
    modes.add_argument("--shared-batches", type=int, default=0,
                       help="repeat a shared word-per-pixel reduction using the same retained input")
    modes.add_argument("--repeat-batches", type=int, default=0,
                    help="compare restarting and reusing threads for this many repeated batches")
    args = ap.parse_args()
    if args.count <= 0 or args.trials < 2 or args.max_workers < 1 or min(args.repeat_batches, args.shared_batches) < 0:
        ap.error("require count > 0, at least two trials, and at least one worker")
    streaming = args.stream_file is not None or args.stream_mib is not None
    if (args.stream_mib is not None and args.stream_mib < 1) or not 1 <= args.block_kib <= 4096:
        ap.error("require --stream-mib > 0 and 1 <= --block-kib <= 4096")
    cores = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
    variants = [0] + [n for n in (1, 2, 4, 8, 16, 32, 64) if n <= min(cores, args.max_workers)]
    if not args.repeat_batches and not streaming and not args.shared_batches:
        print(f"available CPUs: {cores}; items: {args.count}; rounds per item: 96; minimum chunk: {GRAIN}")
    env = dict(os.environ, THEA_NO_CACHE="1")
    with tempfile.TemporaryDirectory(prefix="thea-cpu-chunks-") as tmp:
        exe = Path(tmp) / "cpu-chunks"
        subprocess.run([args.thea.resolve(), "compile", ROOT / "benchmarks/cpu_chunks.th", exe,
                        "--optimize", "speed"], cwd=ROOT, env=env, check=True, timeout=240)
        if streaming:
            fixture = args.stream_file.resolve() if args.stream_file else Path(tmp) / "worker.log"
            if args.stream_mib:
                stream_fixture(fixture, args.stream_mib)
            measure_stream(exe, fixture, args.block_kib * 1024, args.trials,
                           [n for n in variants if 1 <= n <= 16], env)
        elif args.shared_batches:
            measure_shared(exe, args.count, args.shared_batches, args.trials,
                           [n for n in variants if 0 < n <= args.count], env)
        elif args.repeat_batches:
            measure_reuse(exe, args.count, args.repeat_batches, args.trials,
                          min(cores, args.max_workers), env)
        else:
            measure(exe, args.count, args.trials, variants, env)
