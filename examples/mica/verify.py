#!/usr/bin/env python3
"""Compare optimized and unoptimized builds of the Mica compiler and VM."""

from __future__ import annotations

import math
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
THEA = ROOT / "build" / "thea"
SOURCE = ROOT / "examples" / "mica" / "main.th"
VERIFIER_SOURCE = ROOT / "examples" / "mica" / "verifier_cases.th"
PROGRAMS = ROOT / "examples" / "mica" / "programs"
OUT = ROOT / "build" / "mica-verify"


def run(command: list[object], *, expect: int | None = 0) -> subprocess.CompletedProcess[str]:
    result = subprocess.run([str(part) for part in command], capture_output=True, text=True)
    if expect is not None and result.returncode != expect:
        raise SystemExit(
            f"command failed ({result.returncode}, expected {expect}): {' '.join(map(str, command))}\n"
            f"{result.stderr}{result.stdout}"
        )
    return result


def fibonacci(value: int) -> int:
    if value < 2:
        return value
    return fibonacci(value - 1) + fibonacci(value - 2)


def is_prime(value: int) -> bool:
    if value < 2:
        return False
    divisor = 2
    while divisor * divisor <= value:
        if value % divisor == 0:
            return False
        divisor += 1
    return True


def showcase_expected() -> str:
    lines = [
        "mica",
        str(math.factorial(10)),
        str(fibonacci(12)),
        str(math.gcd(1071, 462)),
        str(is_prime(97)).lower(),
        str(is_prime(221)).lower(),
        "negative:zero:positive",
        "false",
        "true",
        str("alpha" < "beta").lower(),
        str(2 + 3 * 4 == 14).lower(),
    ]
    return "\n".join(lines) + "\n"


def compile_routes(source: Path, basename: str) -> dict[str, list[str]]:
    if not THEA.is_file():
        raise SystemExit(f"missing {THEA}; run make")
    OUT.mkdir(parents=True, exist_ok=True)
    routes = {}
    for label, optimize in (("native", "speed"), ("unoptimized", "none")):
        output = OUT / (basename if label == "native" else f"{basename}-{label}")
        run([THEA, "compile", source, output, "--optimize", optimize])
        routes[label] = [str(output)]
    return routes


def check_showcase(label: str, command: list[str]) -> None:
    result = run(command + [str(PROGRAMS / "showcase.mica")])
    expected = showcase_expected()
    if result.stdout != expected or result.stderr:
        raise SystemExit(
            f"{label} showcase mismatch\n--- expected ---\n{expected}"
            f"--- stdout ---\n{result.stdout}--- stderr ---\n{result.stderr}"
        )


def check_modes(label: str, command: list[str]) -> str:
    checked = run(command + ["--check", str(PROGRAMS / "showcase.mica")])
    if checked.stdout != "ok\n" or checked.stderr:
        raise SystemExit(f"{label} check mode mismatch: {checked!r}")
    dumped = run(command + ["--dump", str(PROGRAMS / "showcase.mica")])
    required = ("fn main/0", "fn fibonacci/1", "jump-false", "call factorial/1")
    if any(fragment not in dumped.stdout for fragment in required):
        raise SystemExit(f"{label} disassembly is incomplete:\n{dumped.stdout}")
    if "call noisy/" in dumped.stdout:
        raise SystemExit(f"{label} optimizer failed to remove a constant short-circuit call")
    if dumped.stderr:
        raise SystemExit(f"{label} dump wrote to stderr: {dumped.stderr}")
    return dumped.stdout


def check_diagnostics(label: str, command: list[str]) -> tuple[str, str, str]:
    invalid = run(command + [str(PROGRAMS / "invalid_types.mica")], expect=1)
    expected = [
        "line 6: argument 2 has type String, expected Int",
        "line 6: binding answer has type Int, declared Bool",
        "line 7: cannot set undefined binding missing",
        "line 8: if condition has type Int, expected Bool",
        "line 11: function add expects 2 arguments, got 3",
        "line 11: undefined binding ghost",
        "line 12: return has type Bool, expected Int",
    ]
    for message in expected:
        if message not in invalid.stdout:
            raise SystemExit(f"{label} missing semantic diagnostic {message!r}:\n{invalid.stdout}")
    unknown_type = run(command + [str(PROGRAMS / "invalid_unknown_type.mica")], expect=1)
    if "line 1:14: expected a type (Int, Bool, or String), got 'Flort'" not in unknown_type.stdout:
        raise SystemExit(f"{label} missing unknown-type diagnostic:\n{unknown_type.stdout}")
    malformed = run(command + [str(PROGRAMS / "invalid_syntax.mica")], expect=1)
    if "newline in string" not in malformed.stdout or "expected an expression" not in malformed.stdout:
        raise SystemExit(f"{label} missing syntax diagnostics:\n{malformed.stdout}")
    if invalid.stderr or malformed.stderr or unknown_type.stderr:
        raise SystemExit(f"{label} diagnostics wrote to stderr: {invalid.stderr}{malformed.stderr}{unknown_type.stderr}")
    return invalid.stdout, malformed.stdout, unknown_type.stdout


def check_runtime_error(label: str, command: list[str]) -> None:
    failed = run(command + [str(PROGRAMS / "runtime_error.mica")], expect=1)
    expected = "before\nmica runtime: line 2: division by zero\n"
    if failed.stdout != expected or failed.stderr:
        raise SystemExit(f"{label} runtime diagnostic mismatch: {failed.stdout!r} {failed.stderr!r}")


def main() -> int:
    routes = compile_routes(SOURCE, "mica")
    reference_dump: str | None = None
    reference_diagnostics: tuple[str, str, str] | None = None
    for label, command in routes.items():
        check_showcase(label, command)
        dump = check_modes(label, command)
        diagnostics = check_diagnostics(label, command)
        if reference_dump is None:
            reference_dump = dump
            reference_diagnostics = diagnostics
        elif dump != reference_dump or diagnostics != reference_diagnostics:
            raise SystemExit(f"{label} dump or diagnostics differ from native Mica")
        check_runtime_error(label, command)
        print(f"ok  mica {label}: compile/check/optimize/verify/execute/diagnose")
    verifier_routes = compile_routes(VERIFIER_SOURCE, "mica-verifier-cases")
    expected_verifier = "valid\nunderflow\njump\nlocal\ncall\nunknown\nfallthrough\nmerge\nunreachable-unknown\n"
    for label, command in verifier_routes.items():
        result = run(command)
        if result.stdout != expected_verifier or result.stderr:
            raise SystemExit(f"{label} malformed-bytecode controls failed: {result!r}")
        print(f"ok  mica {label}: malformed-bytecode verifier controls")
    print("mica oracle passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
