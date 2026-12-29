#!/usr/bin/env python3
"""Unified cross-platform test runner for Thea's categorical test suites.

Usage:
  python3 tests/run.py                         # run all suites supported on this host
  python3 tests/run.py --suite compiler        # run one category
  python3 tests/run.py --suite stdlib cli      # run multiple categories
  python3 tests/run.py --list                  # list all suites and host applicability
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import platform
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CATEGORIES = ("compiler", "runtime", "stdlib", "cli", "gpu", "packaging")


@dataclass(frozen=True)
class SuiteSpec:
    category: str
    name: str
    rel_path: str
    platforms: tuple[str, ...]
    arches: tuple[str, ...] = ()
    args: tuple[str, ...] = ()

    def host_supported(self, plat: str, arch: str) -> tuple[bool, str]:
        if plat not in self.platforms:
            return False, f"requires {'/'.join(self.platforms)} (host is {plat})"
        if self.arches and arch not in self.arches:
            return False, f"requires {'/'.join(self.arches)} (host is {arch})"
        return True, "supported"


SUITES: tuple[SuiteSpec, ...] = (
    # Compiler
    SuiteSpec("compiler", "release_matrix", "tests/compiler/release_matrix.py", ("darwin", "linux", "win32")),
    SuiteSpec("compiler", "soundness", "tests/compiler/soundness.py", ("darwin", "linux", "win32")),
    SuiteSpec("compiler", "differential", "tests/compiler/differential.py", ("darwin",), ("arm64",)),
    SuiteSpec("compiler", "diagnostics_fuzz", "tests/compiler/diagnostics_fuzz.py", ("darwin",), ("arm64",)),
    SuiteSpec("compiler", "direct_ir_a64", "tests/compiler/direct_ir_a64.py", ("darwin",), ("arm64",)),
    SuiteSpec("compiler", "direct_ir_x64_linux", "tests/compiler/direct_ir_x64_linux.py", ("linux",), ("x86_64",)),
    SuiteSpec("compiler", "direct_ir_x64_win", "tests/compiler/direct_ir_x64_win.py", ("win32",), ("x86_64",)),
    SuiteSpec("compiler", "arm64_debuggers", "tests/compiler/arm64_debuggers.py", ("darwin", "linux")),
    # Runtime
    SuiteSpec("runtime", "direct_and_ffi", "tests/runtime/direct_and_ffi.py", ("darwin", "linux")),
    SuiteSpec("runtime", "threads_and_sdk", "tests/runtime/threads_and_sdk.py", ("darwin", "linux", "win32")),
    SuiteSpec("runtime", "async_reactor", "tests/runtime/async_reactor.py", ("darwin", "linux", "win32")),
    SuiteSpec("runtime", "tls_poll_fs", "tests/runtime/tls_poll_fs.py", ("darwin", "linux")),
    SuiteSpec("runtime", "linux_x64", "tests/runtime/linux_x64.py", ("linux",)),
    # Standard library
    SuiteSpec("stdlib", "layout", "tests/stdlib/layout.py", ("darwin", "linux", "win32")),
    SuiteSpec("stdlib", "core_stdlib", "tests/stdlib/core_stdlib.py", ("darwin", "linux", "win32")),
    SuiteSpec("stdlib", "deep_differential", "tests/stdlib/deep_differential.py", ("darwin", "linux", "win32")),
    # CLI & tooling
    SuiteSpec("cli", "cli_and_install", "tests/cli/cli_and_install.py", ("darwin", "linux")),
    SuiteSpec("cli", "launcher", "tests/cli/launcher.py", ("darwin", "linux")),
    SuiteSpec("cli", "package_manager", "tests/cli/package_manager.py", ("darwin", "linux")),
    SuiteSpec("cli", "project_toml", "tests/cli/project_toml.py", ("darwin", "linux")),
    SuiteSpec("cli", "lsp_and_tooling", "tests/cli/lsp_and_tooling.py", ("darwin", "linux")),
    SuiteSpec("cli", "tooling_hardening", "tests/cli/tooling_hardening.py", ("darwin",), ("arm64",)),
    SuiteSpec("cli", "agent_dx", "tests/cli/agent_dx.py", ("darwin", "win32")),
    SuiteSpec("cli", "agent_mcp_gpu", "tests/cli/agent_mcp_gpu.py", ("darwin", "win32")),
    # GPU
    SuiteSpec("gpu", "metal_core", "tests/gpu/metal_core.py", ("darwin",), ("arm64",)),
    SuiteSpec("gpu", "dual_gpu_autolink", "tests/gpu/dual_gpu_autolink.py", ("darwin",), ("arm64",)),
    SuiteSpec("gpu", "cuda_windows", "tests/gpu/cuda_windows.py", ("win32",), ("x86_64",)),
    # Packaging & editor integration
    SuiteSpec("packaging", "release", "tests/packaging/release.py", ("darwin", "linux", "win32")),
    SuiteSpec("packaging", "editor_linguist", "tests/packaging/editor_linguist.py", ("darwin", "linux", "win32")),
)


def host_platform() -> tuple[str, str]:
    plat = sys.platform
    if plat.startswith("linux"):
        plat = "linux"
    machine = platform.machine().lower()
    if machine in ("amd64", "x86_64"):
        arch = "x86_64"
    elif machine in ("arm64", "aarch64"):
        arch = "arm64"
    else:
        arch = machine
    return plat, arch


def resolve_categories(raw: list[str] | None) -> list[str]:
    if not raw:
        return list(CATEGORIES)
    selected: list[str] = []
    for item in raw:
        for part in item.split(","):
            cat = part.strip().lower()
            if not cat:
                continue
            if cat == "all":
                return list(CATEGORIES)
            if cat not in CATEGORIES:
                choices = ", ".join((*CATEGORIES, "all"))
                raise SystemExit(f"error: unknown suite category {cat!r} (choose from: {choices})")
            if cat not in selected:
                selected.append(cat)
    return selected or list(CATEGORIES)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run Thea's categorical public test suites on the current host."
    )
    parser.add_argument(
        "--suite",
        nargs="+",
        default=None,
        help="Suite category(s) to run: compiler, runtime, stdlib, cli, gpu, packaging, or all.",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List all matching test suites and whether they run on this host.",
    )
    parser.add_argument(
        "--fail-fast",
        action="store_true",
        help="Stop immediately after the first failing suite.",
    )
    args = parser.parse_args(argv)

    plat, arch = host_platform()
    selected_categories = set(resolve_categories(args.suite))
    selected = [s for s in SUITES if s.category in selected_categories]

    if args.list:
        print(f"Host: {plat}/{arch}")
        for spec in selected:
            ok, reason = spec.host_supported(plat, arch)
            status = "RUN " if ok else "SKIP"
            note = "" if ok else f" ({reason})"
            print(f"  [{status}] {spec.category:10s} {spec.name:20s} {spec.rel_path}{note}")
        return 0

    passed: list[tuple[SuiteSpec, float]] = []
    skipped: list[tuple[SuiteSpec, str]] = []
    failed: list[tuple[SuiteSpec, int, float]] = []
    t_total = time.perf_counter()

    print(f"=== Thea Test Runner ({plat}/{arch}) ===", flush=True)
    for spec in selected:
        ok, reason = spec.host_supported(plat, arch)
        if not ok:
            print(f"[SKIP] {spec.category}/{spec.name} ({reason})", flush=True)
            skipped.append((spec, reason))
            continue

        script = ROOT / spec.rel_path
        if not script.is_file():
            print(f"[FAIL] {spec.category}/{spec.name}: missing {spec.rel_path}", flush=True)
            failed.append((spec, 1, 0.0))
            if args.fail_fast:
                break
            continue

        print(f"\n>>> [{spec.category}/{spec.name}] {spec.rel_path}", flush=True)
        t0 = time.perf_counter()
        proc = subprocess.run([sys.executable, str(script), *spec.args], cwd=str(ROOT))
        dt = time.perf_counter() - t0
        if proc.returncode == 0:
            print(f"[PASS] {spec.category}/{spec.name} ({dt:.2f}s)", flush=True)
            passed.append((spec, dt))
        else:
            print(f"[FAIL] {spec.category}/{spec.name} (exit {proc.returncode}, {dt:.2f}s)", flush=True)
            failed.append((spec, proc.returncode, dt))
            if args.fail_fast:
                break

    total_dt = time.perf_counter() - t_total
    print("\n=== Summary ===", flush=True)
    print(f"  Passed:  {len(passed)}", flush=True)
    print(f"  Skipped: {len(skipped)}", flush=True)
    print(f"  Failed:  {len(failed)}", flush=True)
    print(f"  Total:   {total_dt:.2f}s", flush=True)
    if failed:
        for spec, rc, _ in failed:
            print(f"  FAILED: {spec.category}/{spec.name} ({spec.rel_path}, rc={rc})", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
