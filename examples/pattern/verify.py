#!/usr/bin/env python3
"""Independent regex oracle for examples/pattern.

The Thea program is a byte-oriented Thompson NFA. This script compares it to
Python's `re` with the ASCII flag on the same subset: literals, `.`, `*+?`,
`{n,m}`, `|`, groups, `^$`, `\\b\\B`, classes, and `\\d\\s\\w` plus hex escapes.
Agreement means the Thea engine found the same matching lines, not that the
two implementations share code.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "examples" / "pattern" / "main.th"
ENGINE = ROOT / "build" / "pattern"
THEA = ROOT / "build" / "thea"
SAMPLES = ROOT / "examples" / "pattern" / "samples"

UNIT = [
    ("hello", "hello world", True),
    ("hello", "world", False),
    ("h.llo", "hello", True),
    ("h.llo", "hallo", True),
    ("h.llo", "hllo", False),
    ("a*", "x", True),
    ("a+", "", False),
    ("a+", "aaa", True),
    ("a+", "b", False),
    ("^foo", "foo bar", True),
    ("^foo", "bar foo", False),
    ("foo$", "bar foo", True),
    ("foo$", "foo bar", False),
    ("[0-9]+", "abc123", True),
    ("[0-9]+", "abc", False),
    ("[^0-9]+", "123", False),
    ("[^0-9]+", "abc", True),
    ("a|b", "xbx", True),
    ("a|b", "xyz", False),
    ("(ab)+", "abab", True),
    ("(ab)+", "abx", True),
    ("(ab)+", "x", False),
    ("(?:ab)+", "abab", True),
    ("a{3}", "aaa", True),
    ("a{3}", "aa", False),
    ("a{3}", "aaaa", True),
    ("a{2,4}", "a", False),
    ("a{2,4}", "aa", True),
    ("a{2,4}", "aaaa", True),
    ("a{2,}", "a", False),
    ("a{2,}", "aaaaaa", True),
    (r"\d+", "42", True),
    (r"\d+", "xx", False),
    (r"\w+", "hello", True),
    (r"\s+", "a b", True),
    (r"\s+", "ab", False),
    (r"\bfoo\b", "foo", True),
    (r"\bfoo\b", "foobar", False),
    (r"\bfoo\b", "a foo b", True),
    (r"\Boo", "foo", True),
    (r"\Bfoo", "foo", False),
    (".", "", False),
    (".", "a", True),
    ("^$", "", True),
    ("^$", "a", False),
    ("colou?r", "color", True),
    ("colou?r", "colour", True),
    ("colou?r", "colouur", False),
    (r"\x41", "A", True),
    (r"\x41", "B", False),
    (r"[a-c]", "b", True),
    (r"[a-c]", "d", False),
    (r"[^a-c]", "d", True),
    (r"[^a-c]", "b", False),
    (r"[]]", "]", True),
    (r"[\]]", "]", True),
    ("grape", "grapefruit", True),
    ("^grape$", "grapefruit", False),
    ("^grape$", "grape", True),
    ("a?a?a?aaa", "aaa", True),
    ("(a+)+b", "aaab", True),
    ("(a+)+b", "aaa", False),
    (r"\D+", "123", False),
    (r"\D+", "a1", True),
    ("foo|bar|baz", "xxbarxx", True),
    ("(red|blue)ish", "blueish", True),
    ("(red|blue)ish", "greenish", False),
    (r"\.", "a.b", True),
    (r"\.", "ab", False),
    ("^a|b$", "xa", False),
    ("^a|b$", "a", True),
    ("^a|b$", "xb", True),
    (r"x{0}", "zzz", True),
    (r"[0-9]{3}", "ab12cd", False),
    (r"[0-9]{3}", "ab123cd", True),
    ("|a", "x", True),
    ("a|", "x", True),
    ("()", "xyz", True),
    ("a||b", "x", True),
    (r"\\", r"a\b", True),
    ("[a-z]+", "HELLO", False),
    ("[A-Z]+", "HELLO", True),
    (r"\S+", "  x", True),
    (r"^ap", "apple pie", True),
    (r"\bpie\b", "apple pie", True),
    (r"\bpie\b", "pies", False),
    ("a{0,3}", "", True),
    ("a{0,3}", "aa", True),
    ("a{0,3}", "aaaa", True),
    (r"[\x41-\x43]", "B", True),
    (r"[\x41-\x43]", "D", False),
    (r"[a-\x63]", "b", True),
    (r"[\x61-c]", "b", True),
    ("(a|ab)c", "abc", True),
    ("(a|ab)c", "ac", True),
    ("(a|ab)c", "ab", False),
]

FILES = [
    ("^ap", SAMPLES / "words.txt"),
    ("ERROR", SAMPLES / "log.txt"),
    (r"[a-z.+]+@[a-z.]+", SAMPLES / "mail.txt"),
    (r"\bPoint\b", SAMPLES / "code.txt"),
    (r"[0-9]+", SAMPLES / "code.txt"),
    ("colou?r", SAMPLES / "mail.txt"),
    (r"\bfoo\b", SAMPLES / "mail.txt"),
    (r"^2026-09-07 12:00:0[0-9] ", SAMPLES / "log.txt"),
]

REJECT = [
    ("(?=x)", "lookaround, flags, and named groups are not supported"),
    ("(?i)x", "lookaround, flags, and named groups are not supported"),
    ("a{3,2}", "counted repetition minimum exceeds maximum"),
    ("a{65}", "counted repetition is limited to 64"),
    ("a*?", "lazy quantifiers are not supported"),
    ("[z-a]", "character class range is reversed"),
    ("(abc", "unclosed group"),
    ("[abc", "unterminated character class"),
    (r"\x", "expected two hex digits after \\x"),
    (r"[\B]", "\\B is not valid in a character class"),
]


def compile_engine() -> None:
    if not THEA.is_file():
        raise SystemExit(f"missing {THEA}; run make")
    ENGINE.parent.mkdir(parents=True, exist_ok=True)
    native = subprocess.run([str(THEA), "compile", str(SOURCE), str(ENGINE)], capture_output=True, text=True)
    if native.returncode != 0:
        raise SystemExit(native.stderr or native.stdout or "native compile failed")


def run_engine(command: list[str], pattern: str, path: Path) -> str:
    result = subprocess.run(command + [pattern, str(path)], capture_output=True, text=True)
    text = (result.stderr or "") + (result.stdout or "")
    if "pattern:" in text and result.returncode != 0:
        return text
    if result.returncode not in (0, 1):
        raise SystemExit(f"{command} failed: {text.strip() or result.returncode}")
    return result.stdout


def matching_lines(report: str) -> list[str]:
    lines = report.splitlines()
    if not lines or not lines[-1].startswith("=== ") or not lines[-1].endswith(" matching lines ==="):
        raise SystemExit(f"missing match footer:\n{report}")
    return lines[:-1]


def python_lines(pattern: str, path: Path) -> list[str]:
    return [line for line in path.read_text().splitlines() if re.search(pattern, line, re.ASCII)]


def write_line(text: str) -> Path:
    handle = tempfile.NamedTemporaryFile("w", delete=False, dir=ENGINE.parent, suffix=".txt")
    handle.write(text)
    handle.write("\n")
    handle.close()
    return Path(handle.name)


def compare_unit(command: list[str], pattern: str, text: str, expect: bool) -> None:
    python = bool(re.search(pattern, text, re.ASCII))
    if python != expect:
        raise SystemExit(f"oracle disagrees: {pattern!r} {text!r} python={python} expected={expect}")
    path = write_line(text)
    try:
        report = run_engine(command, pattern, path)
        if report.startswith("pattern:") or "pattern:" in report:
            raise SystemExit(f"unit pattern rejected: {pattern!r}: {report.strip()}")
        found = text in matching_lines(report)
    finally:
        path.unlink(missing_ok=True)
    if found != expect:
        raise SystemExit(f"unit mismatch {pattern!r} {text!r}: expected {expect}, thea={found}")


def compare_file(command: list[str], pattern: str, path: Path) -> None:
    expected = python_lines(pattern, path)
    found = matching_lines(run_engine(command, pattern, path))
    if found != expected:
        raise SystemExit(
            f"{path.name} {pattern!r} differs\n--- python ---\n"
            + "\n".join(expected)
            + "\n--- thea ---\n"
            + "\n".join(found)
        )


def reject(command: list[str], pattern: str, needle: str) -> None:
    path = SAMPLES / "words.txt"
    result = subprocess.run(command + [pattern, str(path)], capture_output=True, text=True)
    text = (result.stderr or "") + (result.stdout or "")
    if result.returncode == 0 or needle not in text:
        raise SystemExit(f"expected rejection {pattern!r} containing {needle!r}, got {text.strip()!r}")


def backtracking(command: list[str]) -> tuple[float, float]:
    text = "a" * 24 + "b"
    pattern = "(a+)+$"
    path = write_line(text)
    try:
        t0 = time.perf_counter()
        python = bool(re.search(pattern, text, re.ASCII))
        python_s = time.perf_counter() - t0
        t0 = time.perf_counter()
        found = text in matching_lines(run_engine(command, pattern, path))
        thea_s = time.perf_counter() - t0
    finally:
        path.unlink(missing_ok=True)
    if python or found:
        raise SystemExit(f"backtracking case should miss: python={python} thea={found}")
    return python_s, thea_s


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--skip-compile", action="store_true")
    args = parser.parse_args()
    if not args.skip_compile:
        compile_engine()
    if not ENGINE.is_file():
        raise SystemExit(f"missing {ENGINE}")
    command = [str(ENGINE)]
    t0 = time.perf_counter()
    for pattern, text, expect in UNIT:
        compare_unit(command, pattern, text, expect)
    print(f"ok  native unit {len(UNIT):3}  {(time.perf_counter() - t0) * 1000:.1f} ms")
    t0 = time.perf_counter()
    for pattern, path in FILES:
        compare_file(command, pattern, path)
    print(f"ok  native files {len(FILES):2}  {(time.perf_counter() - t0) * 1000:.1f} ms")
    for pattern, needle in REJECT:
        reject(command, pattern, needle)
    print(f"ok  native reject {len(REJECT)}")
    python_s, thea_s = backtracking(command)
    print(f"ok  native linear (a+)+$  python {python_s:.3f}s  thea {thea_s:.3f}s")

    print("pattern oracle passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
