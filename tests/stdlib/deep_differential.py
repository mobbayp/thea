"""Deterministic native differential tests. Run with Python 3.14 and system liblz4.

The wire format is ASCII, with arbitrary bytes in hex. Each case runs through
the public Thea APIs. The references live exclusively on the Python side.
"""
from __future__ import annotations

import csv
import ctypes
import ctypes.util
import fnmatch
import gzip
import io
import json
import math
import os
import posixpath
import random
import re
import statistics
import struct
import subprocess
import sys
import tempfile
import tomllib
import zlib
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[2]
PLATFORM = "win" if sys.platform == "win32" else "mac" if sys.platform == "darwin" else "linux"
DRIVER = ROOT / "build" / PLATFORM / ("thea" + (".exe" if PLATFORM == "win" else ""))
MIN, MAX = -(1 << 63), (1 << 63) - 1
MASK = (1 << 64) - 1

COMMON = r'''
import strings
import encoding
import option
import integers

integer(s: String) -> Int
  match integers.parse(s)
    integers.ParsedInt(n) => n
    integers.InvalidInt(e) => abort(e)

unhex(s: String) -> String = option.result_expect(encoding.hex_decode(s), "invalid input hex")
hex(s: String) -> String = encoding.hex_encode(s)
flag(b: Bool) -> String = if b then "1" else "0"

run_rows(path: String) -> Unit
  for row in strings.split(read_file(path), "\n")
    if len(row) > 0
      print(evaluate(strings.split(row, "|")))
  unit
'''


def compile_program(work, name, source):
    exe = work / (name + (".exe" if PLATFORM == "win" else ""))
    src = work / (name + ".th")
    src.write_text(source, encoding="utf-8", newline="\n")
    proc = subprocess.run([DRIVER, "compile", "--release", src, exe],
                          cwd=ROOT, capture_output=True, timeout=180)
    if proc.returncode:
        raise AssertionError((proc.stdout + proc.stderr).decode(errors="replace")[-3000:])
    return exe


def run(exe, *args, timeout=45, **kwargs):
    proc = subprocess.run([exe, *args], cwd=ROOT, capture_output=True, timeout=timeout, **kwargs)
    if proc.returncode:
        raise AssertionError(f"{exe.name} exited {proc.returncode} after {proc.stdout.count(b'\n')} lines"
                             f"\n{proc.stdout[-300:]!r}\n{proc.stderr[-1500:]!r}")
    return proc.stdout.decode("ascii").splitlines()


def rows(exe, cases, label):
    path = exe.with_suffix(".txt")
    path.write_text("\n".join(cases), encoding="ascii", newline="\n")
    actual = run(exe, path)
    if len(actual) != len(cases):
        raise AssertionError(f"{label} returned {len(actual)} of {len(cases)} rows")
    return actual


def compare(exe, cases, expected, label):
    actual = rows(exe, cases, label)
    for i, (got, want) in enumerate(zip(actual, expected, strict=True)):
        if got != want:
            raise AssertionError(f"{label} row {i} {cases[i][:260]!r}\n{got[:480]!r} != {want[:480]!r}")
    print(f"PASS {label} {len(cases)}", flush=True)


def hx(s):
    return s.encode().hex() if isinstance(s, str) else s.hex()


BIG = r'''

decimal(v: bigint.BigInt) -> String
  n = len(v.limbs)
  if (n == 0 and v.negative) or (n > 0 and v.limbs[n - 1] == 0)
    abort("noncanonical sign or zero")
  for limb in v.limbs
    if limb < 0 or limb >= 1000000000
      abort("noncanonical limb")
  v.to_string()

evaluate(row: List[String]) -> String
  a = option.result_expect(bigint.bigint_parse(row[0]), "a")
  b = option.result_expect(bigint.bigint_parse(row[1]), "b")
  p = integer(row[2])
  narrow = match a.to_int()
    Ok(i) => decimal(bigint.bigint_from_int(i))
    Err(_) => "-"
  h = option.result_expect(bigint.bigint_from_hex(row[3]), "hex")
  q = if b.is_zero() then "-" else decimal(a / b)
  r = if b.is_zero() then "-" else decimal(a % b)
  modular = if b.is_zero() then "-" else decimal(bigint.bigint_pow_mod(a, integer(row[4]), b))
  strings.join([decimal(a), decimal(b), decimal(a + b), decimal(a - b), decimal(a * b), q, r,
    number_text(bigint.bigint_compare(a, b)), flag(a < b), flag(a == b), decimal(-a),
    decimal(bigint.bigint_abs(a)), decimal(bigint.bigint_gcd(a, b)), decimal(bigint.bigint_pow(a, p)),
    modular, decimal(h), a.to_hex(), number_text(a.bit_length()), narrow], "|")

check_raw() -> Unit
  z = bigint.BigInt(true, [0, 0])
  x = bigint.BigInt(true, [1000000001, 0, 0])
  y = bigint.BigInt(false, [9223372036854775807, 9223372036854775807])
  if not z.is_zero() or z.to_string() != "0" or z != bigint.bigint_zero()
    abort("negative zero")
  if decimal(x + z) != "-1000000001" or decimal(x * x) != "1000000002000000001" or decimal(x / x) != "1" or decimal(x % x) != "0"
    abort("oversized limbs")
  if y.to_string() != "9223372046078147843854775807" or option.result_is_ok(bigint.bigint_from_limbs(false, [-1]))
    abort("limb range")
  for bad in ["", "+", "-", "0x", "-0x", "+0x", "-0X", " 1", "1z", "ff_ff", "0x1" + byte_text(0)]
    if option.result_is_ok(bigint.bigint_from_hex(bad))
      abort("bad hex")
  for neg_zero_hex in ["-0x0", "-0x000000000000", "+0X0000"]
    hz = option.result_expect(bigint.bigint_from_hex(neg_zero_hex), "zero hex")
    if hz.negative or len(hz.limbs) != 0 or hz.to_hex() != "0"
      abort("hex zero canonicalization")
  if decimal(bigint.bigint_pow_mod(bigint.bigint_zero(), 0, bigint.bigint_one())) != "0"
    abort("0^0 mod 1")
  if decimal(bigint.bigint_pow_mod(bigint.bigint_from_int(-5), 3, bigint.bigint_from_int(7))) != "1"
    abort("negative base pow_mod")
  for bad in ["", "-", "+", "+-1", "1.0", "01 ", "12_3", "1" + byte_text(0)]
    if option.result_is_ok(bigint.bigint_parse(bad))
      abort("bad decimal")
  unit

main(args: List[String]) -> Unit
  if args[0] == "trap"
    z = bigint.BigInt(true, [0])
    one = bigint.bigint_one()
    if args[1] == "division"
      print(decimal(one / z))
    elif args[1] == "remainder"
      print(decimal(one % z))
    elif args[1] == "modulus"
      print(decimal(bigint.bigint_pow_mod(one, 0, z)))
    elif args[1] == "exponent"
      print(decimal(bigint.bigint_pow_mod(one, -1, one)))
    elif args[1] == "limbs"
      print(decimal(bigint.BigInt(false, [-1]) + one))
    unit
  else
    check_raw()
    run_rows(args[0])

main(arguments())
'''


def bigints(work):
    exe = compile_program(work, "big", "import bigint\n" + COMMON + BIG)
    traps(exe, ["division", "remainder", "modulus", "exponent", "limbs"])
    rng = random.Random(5419)
    edges = [0, -1, 1, MIN, MAX, MIN - 1, MAX + 1, 10**9 - 1, 10**9, 10**18,
             -(10**27 + 1), 2**256, 2**1024 - 1, -(2**1024), 10**310]
    pairs = [(a, b) for a in edges for b in edges]
    def draw():
        bits = rng.choice((8, 32, 63, 64, 128, 256, 512, 1024))
        return rng.getrandbits(bits) * rng.choice((-1, 1))
    pairs += [(draw(), draw()) for _ in range(512)]
    cases, expected = [], []
    for i, (a, b) in enumerate(pairs):
        p = rng.randrange(6)
        mod_power = (0, 1, 2, 3, 5, 16, 257, 65537, MAX)[i % 9]
        decimal = ("-" if a < 0 or a == 0 and i % 2 else "+") + "0" * (i % 13) + str(abs(a))
        hexadecimal = ("-" if a < 0 else "") + ("0X00" if i % 2 else "") + format(abs(a), "X")
        cases.append(f"{decimal}|{b}|{p}|{hexadecimal}|{mod_power}")
        # Thea / truncates toward zero. Python // floors negative quotients.
        q = abs(a) // abs(b) * (-1 if (a < 0) != (b < 0) else 1) if b else None
        expected.append("|".join(map(str, [
            a, b, a + b, a - b, a * b, q if b else "-", a - q*b if b else "-",
            (a > b) - (a < b), int(a < b), int(a == b), -a, abs(a), math.gcd(a, b), a**p,
            pow(a, mod_power, b) if b else "-", int(hexadecimal, 16), format(a, "x"), a.bit_length(),
            a if MIN <= a <= MAX else "-"])))
    compare(exe, cases, expected, "BigInt pairs (19 results each)")


HELPERS = r'''
evaluate(r: List[String]) -> String
  a = unhex(r[1])
  b = unhex(r[2])
  if r[0] == "p"
    rel = option.optional_or(path.relative_to(a, b), "#")
    return strings.join([hex(path.normalize(a)), hex(path.stem(a)), hex(path.extension(a)),
      hex(path.with_extension(a, unhex(r[3]))), hex(rel), hex(path.join(a, b))], "|")
  if r[0] == "g"
    return flag(path.match_glob(a, b))
  n = integer(r[3])
  lines = strings.lines_crlf(a)
  if lines != strings.lines(a)
    abort("lines mismatch")
  strings.join([hex(strings.replace_n(a, b, "X", n)), hex(strings.trim_prefix(a, b)),
    hex(strings.trim_suffix(a, b)), hex(strings.pad_left(a, n, ".")), hex(strings.pad_right(a, n)),
    hex(strings.repeat(b, n)), hex(strings.join(lines, "|")), number_text(len(lines))], "|")

helpers() -> Unit
  xs = ["z", "q", "z", "a", "q"]
  pairs = lists.zip(xs, [1, 2])
  testing.assert_eq(len(pairs), 2)
  testing.assert_eq(pairs[1].0, "q")
  testing.assert_eq(pairs[0].1, 1)
  testing.assert_eq(lists.enumerate(xs)[3].0, 3)
  testing.assert_eq(lists.enumerate(xs)[3].1, "a")
  testing.assert_true(lists.flatten(lists.chunk(xs, 2)) == xs)
  testing.assert_eq(len(lists.chunk(xs, 9223372036854775807)), 1)
  testing.assert_eq(len(lists.chunk(xs, 2)[2]), 1)
  testing.assert_true(lists.unique(xs) == ["z", "q", "a"])
  testing.assert_eq(option.optional_or(lists.binary_search([1, 2, 2, 4], 2), -1), 1)
  testing.assert_none(lists.binary_search(xs[:0], "z"))
  testing.assert_none(lists.binary_search([1, 2, 4], 3))
  testing.assert_some(lists.binary_search(["a", "z"], "z"))
  m = maps.hash_map_from_pairs([("x", 1)])
  merged = m.merge(maps.hash_map_from_pairs([("x", 2), ("y", 3)]))
  testing.assert_eq(m.get_or("y", 5), 5)
  testing.assert_eq(merged.get_or("x", 0), 2)
  testing.assert_ne(merged.len(), 1)
  testing.assert_ok(csv.parse("ok"))
  testing.assert_err(csv.parse("\""))
  for n in [1, 2, 19, 20, 21, 1000]
    stats = testing.bench_stats(n, |i| i, 3)
    testing.assert_true(stats.0 >= 0 and stats.0 <= stats.1 and stats.1 <= stats.2 and stats.2 <= stats.3)
    testing.assert_eq(stats.4, n * (n - 1) / 2 + 3)
  testing.assert_true(path.match_glob("a/b/xyz", "**/**/x?z"))
  testing.assert_false(path.match_glob(strings.repeat("a", 4096), strings.repeat("*a", 128) + "b"))
  testing.assert_false(path.match_glob(strings.repeat("a/", 512), strings.repeat("**/", 48) + "b"))
  testing.assert_false(path.match_glob(strings.repeat("a", 200), "*a*a*a*a*a*a*a*b"))
  testing.assert_false(path.match_glob(strings.repeat("a/", 200), "**/**/**/**/**/**/**/x"))
  testing.assert_eq(path.with_extension("", "txt"), ".")
  testing.assert_eq(path.with_extension("/", "txt"), "/")
  testing.assert_eq(path.with_extension(".", "txt"), ".")
  testing.assert_eq(path.with_extension("..", "txt"), "..")
  testing.assert_eq(path.with_extension(".bashrc", "bak"), ".bashrc.bak")
  testing.assert_eq(path.with_extension("dir.v1/file", "txt"), "dir.v1/file.txt")
  testing.assert_eq(path.with_extension("dir.v1/file", ".txt"), "dir.v1/file.txt")
  testing.assert_eq(path.with_extension("dir.v1/.hidden", "txt"), "dir.v1/.hidden.txt")
  mut big_rev: List[Int] = []
  for i in 0..10000
    big_rev = [i] + big_rev
  big_sorted = lists.sort(big_rev)
  testing.assert_eq(len(big_sorted), 10000)
  testing.assert_eq(big_sorted[0], 0)
  testing.assert_eq(big_sorted[9999], 9999)
  testing.assert_eq(option.optional_or(lists.binary_search(big_sorted, 7777), -1), 7777)
  unit

environment(args: List[String]) -> Unit
  print(hex(option.optional_or(os.home_dir(), "")))
  for program in args[1:]
    print(hex(option.optional_or(os.which(program), "")))
  testing.assert_none(os.which(args[1] + byte_text(0) + "junk"))
  testing.assert_none(os.which(""))
  unit

main(args: List[String]) -> Unit
  if args[0] == "env"
    environment(args)
  elif args[0] == "trap"
    key = args[1]
    if key == "assert_ne"
      testing.assert_ne(0, 0)
    elif key == "assert_true"
      testing.assert_true(false)
    elif key == "assert_false"
      testing.assert_false(true)
    elif key == "assert_ok"
      testing.assert_ok(csv.parse("\""))
    elif key == "assert_err"
      testing.assert_err(csv.parse(""))
    elif key == "assert_some"
      testing.assert_some(path.relative_to("/a", "/b"))
    elif key == "assert_none"
      testing.assert_none(path.relative_to("/a", "/"))
    elif key == "bench_stats"
      print(testing.bench_stats(0, |i| i).0)
    elif key == "chunk"
      print(len(lists.chunk([1], 0)))
    elif key == "chunk_neg"
      print(len(lists.chunk([1], -1)))
    elif key == "ext_slash"
      print(path.with_extension("a.txt", "b/c"))
    elif key == "ext_nul"
      print(path.with_extension("a.txt", "b" + byte_text(0) + "c"))
    unit
  else
    helpers()
    run_rows(args[0])
  unit

main(arguments())
'''


def traps(exe, keys):
    for key in keys:
        proc = subprocess.run([exe, "trap", key], capture_output=True, timeout=10)
        if proc.returncode != 1 or key.encode() not in proc.stderr:
            raise AssertionError(f"{key} trap {proc.returncode} {proc.stderr!r}")
    print(f"PASS expected diagnostics {len(keys)}", flush=True)


def helpers(work):
    imports = """import path
import collections.lists as lists
import collections.maps as maps
import os
import csv
import testing
"""
    exe = compile_program(work, "helpers", imports + COMMON + HELPERS)
    traps(exe, "assert_ne assert_true assert_false assert_ok assert_err assert_some assert_none bench_stats chunk".split())
    for key, expected_msg in [("chunk_neg", b"chunk"), ("ext_slash", b"extension"), ("ext_nul", b"NUL")]:
        proc = subprocess.run([exe, "trap", key], capture_output=True, timeout=10)
        if proc.returncode != 1 or expected_msg not in proc.stderr:
            raise AssertionError(f"{key} trap {proc.returncode} {proc.stderr!r}")
    rng = random.Random(327)
    cases, expected = [], []
    atoms = ["", ".", "..", "...", ".bashrc", ".a.b", "a.", "a..", "x.tar.gz", "file", "é", "foo bar"]
    paths = atoms + ["/", "//", "///", "a/b/..", "//a/b", "/foo/.a.b"]
    paths += ["/" * rng.randrange(4) + "/".join(rng.choices(atoms, k=rng.randrange(8))) for _ in range(350)]
    for a in paths:
        b = rng.choice(paths)
        new = rng.choice(["", ".new", "txt", "a.b"])
        cases.append(f"p|{hx(a)}|{hx(b)}|{hx(new)}")
        normal = posixpath.normpath(a)
        leaf = posixpath.basename(normal)
        stem, ext = posixpath.splitext(leaf)
        replacement = normal.removesuffix(ext) + ("." if new and not new.startswith(".") else "") + new
        try:
            rel = str(PurePosixPath(normal).relative_to(PurePosixPath(posixpath.normpath(b))))
            if rel == ".." or rel.startswith("../"):
                rel = "#"
        except ValueError:
            rel = "#"
        expected.append("|".join(map(hx, [normal, stem, ext, normal if leaf in ("", ".", "..") else replacement,
                                          rel, posixpath.normpath(posixpath.join(a, b))])))
    compare(exe, cases, expected, "posixpath")
    cases, expected = [], []
    globs = ["[abc]", "[!a-z]", "[]a]", "[[]", "[", "*", "?", "a", "b", "c", "[a-c]", "[-a]", "[a-]"]
    for _ in range(600):
        a = "".join(rng.choices("abca-[]\n", k=rng.randrange(11)))
        b = "".join(rng.choices(globs, k=rng.randrange(6))) or "?"
        cases.append(f"g|{hx(a)}|{hx(b)}")
        expected.append(str(int(fnmatch.fnmatchcase(a, b))))
    if hasattr(PurePosixPath, "full_match"):
        for _ in range(250):
            a = "/".join(rng.choices(["a", "b", "c", "a.th", ".x"], k=rng.randrange(1, 7)))
            b = "/".join(rng.choices(["**", "**", "*.th", "?", "[a-c]", "a", "*"], k=rng.randrange(1, 6)))
            cases.append(f"g|{hx(a)}|{hx(b)}")
            expected.append(str(int(PurePosixPath(a).full_match(b))))
    compare(exe, cases, expected, "glob")
    cases, expected = [], []
    for a in ["", "\n", "\r", "\r\n", "a\r\nb\n\n", "\r\r\n"] + [
            "".join(rng.choices("aab\r\n\x00", k=rng.randrange(30))) for _ in range(220)]:
        b = rng.choice(("", "a", "\r", "ab", "aa", "aab"))
        n = rng.randint(-2, 30)
        cases.append(f"s|{hx(a)}|{hx(b)}|{n}")
        lines = a.replace("\r\n", "\n").split("\n")
        if not lines[-1]:
            lines.pop()
        expected.append("|".join(map(hx, [a.replace(b, "X", n), a.removeprefix(b), a.removesuffix(b),
                                          a.rjust(n, "."), a.ljust(n), b*n, "|".join(lines)])) + f"|{len(lines)}")
    compare(exe, cases, expected, "strings")
    filename = "test runner" + (".EXE" if PLATFORM == "win" else "")
    good = work / filename
    good.write_bytes(b"")
    good.chmod(0o755)
    first = work / "first"
    first.mkdir()
    (first / filename).mkdir()
    (first / "plain").write_bytes(b"")
    (first / "plain").chmod(0o644)
    extra_args, extra_want = [], []
    if PLATFORM != "win":
        link_exec = work / "link_exec"
        link_dir = work / "link_dir"
        link_broken = work / "link_broken"
        link_exec.symlink_to(good)
        link_dir.symlink_to(first)
        link_broken.symlink_to(work / "does_not_exist")
        extra_args = ["link_exec", "link_dir", "link_broken"]
        extra_want = [str(link_exec), "", ""]
    env = dict(os.environ, PATH=os.pathsep.join(map(str, (first, work))), PATHEXT=".EXE;.CMD")
    relative = os.path.relpath(good, ROOT)
    for home, profile in [("/home/a", "/home/b"), ("", "/home/b"), ("", "")]:
        env.update(HOME=home, USERPROFILE=profile)
        got = run(exe, "env", "test runner", str(good), relative, "plain", "missing", str(first), *extra_args, env=env)
        assert got == list(map(hx, [home or profile, str(good), str(good), relative, "", "", "", *extra_want])), got
    print("PASS environment 3 configurations and collection/assertion/benchmark regressions", flush=True)


FORMATS = r'''
evaluate(row: List[String]) -> String
  raw = unhex(row[1])
  if row[0] == "J"
    match json.parse(raw)
      Err(_) => "-"
      Ok(v)
        s = option.result_expect(json.stringify(v), "json encode")
        v2 = option.result_expect(json.parse(s), "json reparse")
        testing.assert_eq(option.result_expect(json.stringify(v2), "json re-encode"), s)
        hex(s)
  elif row[0] == "T"
    match toml.parse(raw)
      Err(_) => "-"
      Ok(v)
        s = toml.stringify(v)
        testing.assert_ok(toml.parse(s), s)
        hex(s)
  else
    opts = option.result_expect(csv.options(row[0]), "delimiter")
    match csv.parse_with_options(raw, opts)
      Err(_) => "-"
      Ok(data)
        out = option.result_expect(csv.stringify_with_options(data, opts), "csv encode")
        decoded = option.result_expect(csv.parse_with_options(out, opts), "csv reparse")
        testing.assert_true(decoded == data)
        hex(out)

boundaries() -> Unit
  // The decoded byte limit applies to the plain prefix and any escapes.
  tiny = json.default_limits().with(max_string_bytes = 3)
  testing.assert_ok(json.parse_with_limits("\"\"", tiny.with(max_string_bytes = 0)))
  testing.assert_ok(json.parse_with_limits("\"aé\"", tiny))
  testing.assert_ok(json.parse_with_limits("\"ab\\n\"", tiny))
  testing.assert_err(json.parse_with_limits("\"abc\\n\"", tiny))
  testing.assert_err(json.parse_with_limits("\"ab\n\"", tiny))
  testing.assert_err(json.parse_with_limits("\"abc", tiny))
  match json.parse_with_limits("\"abé\"", tiny)
    Ok(_) => abort("accepted four decoded bytes")
    Err(e)
      testing.assert_eq(e.offset, 5)
      testing.assert_eq(e.message, "JSON string exceeds configured byte limit")
  huge = strings.repeat("x", 1048576)
  source = "\"" + huge + "\""
  value = option.result_expect(json.parse(source), "exact limit")
  testing.assert_eq(option.result_expect(json.stringify(value), "exact encode"), source)
  testing.assert_err(json.parse("\"" + huge + "x\""))
  testing.assert_err(json.parse(strings.repeat("[", 20000) + strings.repeat("]", 20000)))
  testing.assert_err(json.parse(strings.repeat("{\"a\":", 20000) + "1" + strings.repeat("}", 20000)))
  testing.assert_err(json.from_float(1.0 / 0.0))
  testing.assert_err(json.from_float(0.0 / 0.0))
  testing.assert_err(json.stringify(json.JsonNumber("0x10")))
  testing.assert_err(toml.parse("a=" + strings.repeat("[", 20000) + strings.repeat("]", 20000)))
  testing.assert_err(toml.parse("a=" + strings.repeat("{b=", 200) + "1" + strings.repeat("}", 200)))
  testing.assert_err(toml.parse(strings.repeat("a.", 10000) + "z=1"))
  mut cursor = csv.reader("abc", csv.default_options().with(limits = csv.default_limits().with(max_bytes = 2)))
  testing.assert_err(cursor.next_row())
  testing.assert_err(cursor.next_row())
  testing.assert_eq(cursor.position(), 0)
  mut writer = csv.writer(csv.default_options().with(delimiter = 256))
  testing.assert_err(writer.write_row(["a", "b"]))
  unit

boundaries()
run_rows(arguments()[0])
'''


def json_cases(exe, rng):
    sources = [r'"\uD83D\uDE00"', r'"\uD800"', r'"\uDC00"', r'"\uD800\u1234"', r'"\udbff\udfff"',
               r'"\u0000\u0000"', r'"\u00"', r'"\q"', r'{"a":1,"\u0061":2}', r'{"a\u0000b":1,"a\u0000c":2}',
               "1e+9999999", "-0", "-0.000e-4", "1e", "0.", "+0", "01", ".", "1 2", "true null",
               "9" * 10000, '{"n":[-0,1.00E+009,1e-999999,0.0e0,-12345678901234567890]}',
               "null\x00", "NaN", "Infinity", "[]#", "{", "", "[1,]", '{"X": 1,}', r'"\/"',
               "["*128 + "0" + "]"*128, '{"a":'*128 + "0" + "}"*128,
               b'"\xed\xa0\x80"', b'"\xc0\x80"', b'"\xf4\x90\x80\x80"']
    sources += ['"' + chr(i) + '"' for i in range(32)] + [json.dumps(chr(i)) for i in range(32)]
    # Include equivalent escaped keys on either side of the small-object cutoff.
    for width in (1, 11, 12, 13, 24, 128):
        fields = ",".join(f'"k{i}":{i}' for i in range(width))
        sources += ["{" + fields + "}", "{" + fields + r',"\u006b0":0}',
                    "{" + fields + f',"k{width - 1}":0' + "}"]
    alphabet = "abc\n\\\"\t\r\x00é😀\U0010ffff"
    for _ in range(275):
        text = "".join(rng.choices(alphabet, k=rng.randrange(100)))
        doc = {text: [rng.randrange(-10**99, 10**99), rng.uniform(-1e90, 1e90), None, True, False, text]}
        source = json.dumps(doc, ensure_ascii=rng.choice([True, False]))
        sources += [source, source[:rng.randrange(len(source))]]
    class Number(str):
        """Keep the original JSON numeric token, even beyond IEEE or int limits."""

    def render(obj):
        if isinstance(obj, Number):
            return str(obj)
        if isinstance(obj, list):
            return "[" + ",".join(map(render, obj)) + "]"
        if isinstance(obj, dict):
            return "{" + ",".join(render(k) + ":" + render(v) for k, v in obj.items()) + "}"
        return json.dumps(obj, ensure_ascii=False, allow_nan=False)

    def strict(pairs):
        if len(dict(pairs)) != len(pairs):
            raise ValueError("duplicate")
        return dict(pairs)
    def constant(value):
        raise ValueError(value)
    expected = []
    for source in sources:
        try:
            obj = json.loads(source, object_pairs_hook=strict, parse_constant=constant,
                             parse_int=Number, parse_float=Number)
            # UTF-8 encoding also rejects unpaired surrogates accepted by json.loads.
            expected.append(hx(render(obj)))
        except ValueError:
            expected.append("-")
    compare(exe, ["J|" + hx(s) for s in sources], expected, "JSON")


def signature(x):
    # Distinguish 0 from -0.0, bool from int, and integral float from int.
    if isinstance(x, float):
        return ("float", x.hex())
    if isinstance(x, list):
        return list(map(signature, x))
    if isinstance(x, dict):
        return {k: signature(v) for k, v in x.items()}
    return type(x).__name__, x


def toml_cases(exe, rng):
    sources = [
        's="""\r\nalpha\\ \r\n \t beta\r\ngamma""""', "s='''\r\na\r\nb'''''",
        's=""""""', 's="""""""', 's=""""""""', 's="""""""""',
        "s=''''''", "s='''''''", "s=''''''''", "s='''''''''",
        r's="\u0000\u0001\u001a\u007f\u00ff\U0001F600"', r's="\uD800"', r's="\uDFFF"', r's="\U00110000"', r's="\UFFFFFFFF"',
        r's="\q"', "s='a\\b'", "s='oops", 's="""oops', "a=[true, # xx\r\n2, 'hi',]",
        'x = {a.b=1, a.c=2, z={t="x"}}', '""."a.b"=1\n"a.b".c=2',
        "[[a]]\n[a.b]\nx=1\n[[a]]\n[a.b]\nx=2", "[[a]]\n[[a.b]]\n[a.b.c]\n[[a.b]]\n[a.b.c]",
        "[a.b]\n[a]\nx=2", "[[a]]\n[[a]]", "a.b=1\na.c=2\n[a.d]\nx=2",
        "[a.b]\n[a]\nb.y=2", "a.b=1\n[a]", "a=1\na=2", "[a]\n[a]", "x={a=1,a=2}",
        "a=[]\n[[a]]", "a=[{}]\n[a.b]", "a={}\na.b=2", "a={}\n[a.b]", "a={}\n[[a.b]]",
        "a={x={}, x.z=1}", "a=1 #\x7f", "#\x7f", "#bad\r", b's="\xff"', "a=1\nb.c=3\nb.c=4",
        "x=+inf\ny=-inf\nz=nan", "a=[1.0,-0.0,1.0e-12,+nan,-nan,1e308,1e-320]",
        f"a={MIN}\nb={MAX}", "a = 1_000_000 # ok", "a=-0", "a=1e1_0", "v=+1.23_45e+0_2",
        "x={a=1,}", "[x", "[[x]", "a=0x_FF", "a=00", "a=+0x02", "a=1__2", "a=1.", "a=1._0",
        "a=1.0e", "x=0o8", "x=0b2", "x=0b", "a=[1,,]", "a=+", "a=1b", "a..x=1", "a=\n", ""
    ]
    for _ in range(210):
        n = rng.randrange(1 << 63)
        token = rng.choice([f"{n:_d}", f"0x{n:_x}", f"0o{n:_o}", f"0b{n:_b}", f"-{n:_d}"])
        sources.append(f'[[rows]]\nkey.z={token}\nkey.b=true\n[rows.more]\nx={rng.random()!r}\n'
                       f'[[rows]]\nkey.z={token}\n[rows.more]\nx="ok" # comment')
        sources.append("x=" + token + rng.choice(["_", ".", "__0", "!", "G"]))
    # Reuse the same short paths across headers, dotted assignments, sealed
    # values and array elements to stress namespace lifetimes.
    names = random.Random(88)
    statements = [stmt.format(key)
                  for stmt in ("[{}]", "[[{}]]", "{}=1", "{}={{}}", "{}=[{{}}]", "{}=[]",
                               "{}={{b.c=1,b.a=2}}", '{}="x"')
                  for key in ("a", "b", "a.b", "a.a", "a.b.c", "a.a.b")]
    sources.extend("\n".join(names.choices(statements, k=names.randint(2, 7))) for _ in range(8000))
    answers = rows(exe, ["T|" + hx(s) for s in sources], "TOML")
    for source, answer in zip(sources, answers, strict=True):
        try:
            expected = signature(tomllib.loads(source.decode() if isinstance(source, bytes) else source))
        except (UnicodeError, tomllib.TOMLDecodeError):
            expected = None
        got = None if answer == "-" else signature(tomllib.loads(bytes.fromhex(answer).decode()))
        if got != expected:
            raise AssertionError(f"TOML {source!r} returned {got!r}, expected {expected!r}")
    print(f"PASS TOML {len(sources)}", flush=True)


def csv_cases(exe, rng):
    cases, expected = [], []
    for delim in [",", "\t", ";"]:
        sources = ["", "\r\n", "\n\n", '""', '"a""b"', '"unterminated', '"""', '"x"oops', '"a\r\nb\n"',
                   delim, "a" + delim, delim*3 + "\r\n", "a" + delim + "\n" + "b"]
        def write(data):
            f = io.StringIO(newline="")
            csv.writer(f, delimiter=delim).writerows(data)
            return f.getvalue()
        for _ in range(95):
            data = [["".join(rng.choices("a\r\n\0b\t,;😀\"\"", k=rng.randrange(18)))
                     for _ in range(rng.randrange(7))] for _ in range(rng.randrange(8))]
            sources.append(write(data))
        for s in sources:
            cases.append(delim + "|" + hx(s))
            try:
                expected.append(hx(write(csv.reader(io.StringIO(s, newline=""), delimiter=delim, strict=True))))
            except csv.Error:
                expected.append("-")
    compare(exe, cases, expected, "CSV/TSV")


def formats(work):
    exe = compile_program(work, "formats", "import json\nimport toml\nimport csv\nimport testing\n" + COMMON + FORMATS)
    rng = random.Random(919)
    json_cases(exe, rng)
    toml_cases(exe, rng)
    csv_cases(exe, rng)


REGEX = r'''
evaluate(row: List[String]) -> String
  pat = unhex(row[1])
  s = unhex(row[2])
  match regex.compile(pat)
    Err(_) => "-"
    Ok(rx)
      found = rx.find_all(s)
      spans = rx.find_all_spans(s)
      testing.assert_eq(len(found), len(spans))
      testing.assert_eq(rx.is_match(s), len(found) > 0)
      testing.assert_eq(option.optional_is_some(rx.find(s)), len(found) > 0)
      mut output = "+"
      for i in 0..len(found)
        m = found[i]
        testing.assert_eq(spans[i].start, m.start)
        testing.assert_eq(spans[i].end, m.end)
        testing.assert_eq(spans[i].text, m.text)
        output += "|" + number_text(m.start) + "," + number_text(m.end) + "," + hex(m.text)
        for group in m.groups
          g = match group
            Some(v) => hex(v)
            None() => "-"
          output += "," + g
      output + ":" + hex(rx.replace_all(s, "!"))

stress() -> Unit
  testing.assert_err(regex.compile(strings.repeat("(?:", 10000) + strings.repeat(")", 10000)))
  testing.assert_err(regex.compile(strings.repeat("a|", 6000)))
  testing.assert_ok(regex.compile("(?:(?:(?:(?:){256}){256}){256}){256}"))
  // Deep non-tail epsilon chain in Engine 3 (PikeVM with capture group) must stay iterative.
  deep_pike = option.result_expect(regex.compile("(a)" + strings.repeat("b??", 4000)), "deep_pike")
  testing.assert_eq(option.optional_expect(deep_pike.find("a"), "deep_pike_m").text, "a")
  for bad_brace in ["{5,2}", "{999999999}", "{0,0}", "{3", "a{5,2}", "a{999999999}", "a{0,999999999}"]
    testing.assert_err(regex.compile(bad_brace), bad_brace)
  empty_grp = option.result_expect(regex.compile("()"), "()")
  egm = option.optional_expect(empty_grp.find("abc"), "egm")
  testing.assert_eq(len(egm.groups), 1)
  testing.assert_eq(option.optional_expect(egm.groups[0], "eg0"), "")
  zero_rep = option.result_expect(regex.compile("a{0,0}"), "a{0,0}")
  testing.assert_eq(option.optional_expect(zero_rep.find("aaa"), "zrm").text, "")
  for pattern in ["(a+)+$", "(a|aa)+$", "(a*)*b"]
    rx = option.result_expect(regex.compile(pattern), "classic pattern")
    for n in [1024, 8192, 65536, 524288]
      text = strings.repeat("a", n) + "!"
      testing.assert_false(rx.is_match(text))
      testing.assert_none(rx.find_span(text))
      testing.assert_none(rx.find(text))
  unit

stress()
run_rows(arguments()[0])
'''


def regexes(work):
    exe = compile_program(work, "regexes", "import regex\nimport testing\n" + COMMON + REGEX)
    rng = random.Random(101)
    pats = ["", "^", "$", "a$", "a*", "(a{0})", "a*?", "^|^a", "a|$", "^|$", "|a", "(|a)", "(a|)",
            "(a+)+$", "(a|aa)+$", "(a*)*b", "(a*)*", "(a?)*", "(|a)*", "(a|)*", "(a)?(b)", "a{1,3}?", "a+?", "(a|b)*",
            "[^a-z]+", r"[\dA-Z]", r"[]\-a]", r"[\s\S]", r"[\W\d]", "((ab)?c)+", "a|aa",
            "[", "(", "*", "a**", "a{2,1}", "a{2}{2}", "a?*", "{3}", "$?", "^*", "[z-a]", r"[\d-a]", "\\"]
    samples = ["", "a", "aa", "aab", "a\n", "abbc", "12-A]", "\n", "abacaba"]
    vectors = [(p, s) for p in pats for s in samples]
    atoms = ["a", "b", "[ab]", "[^b]", "[a-z]", "[!0-9]", r"\d", r"\D", r"\s", r"\w", r"\S", ".",
             "(a|aa)", "(?:ab|b)", "(a)", "(b[0-9])", "([0-9a-z])"]
    def branch():
        return "".join(rng.choice(atoms) + rng.choice(["", "*", "+", "?", "??", "*?", "{0,2}", "{1,3}", "{2,}"])
                       for _ in range(rng.randint(1, 3)))
    for _ in range(700):
        pat = rng.choice(["^", "", ""]) + branch() + rng.choice(["", "", "|" + branch()]) + rng.choice(["", "$", ""])
        vectors.append((pat, "".join(rng.choices("aaabb09!\t\n", k=rng.randrange(15)))))
    # A zero-width optional iteration must exit a bounded repeat, even if
    # another iteration could consume input. Include lazy nested captures.
    nested = random.Random(33)
    for _ in range(6000):
        body = nested.choice(["a*", "(a|aa)", "a??", "a*?", "a?b?", "|a", "a|", "a?", "a{0,2}",
                              "(a*)(b*)", "^", "$", "(a+)?", "a?|b", "(a?)*", "(a?)*?", "a{1,3}|", "[ab]*?", "|"])
        repeat = nested.choice(["+", "*", "+?", "*?", "{2,}", "{0,2}", "{1,3}", "{1,3}?", "{1,}", "{2,}?"])
        before = nested.choice(["^", "", "", "a?", "a*?", "(a|)", "a|", "(a?)?"])
        after = nested.choice(["b", "$", "", "", "a*", "a+?", "(a|b)", "|b", "a$", "a*?b", "b?"])
        s = nested.choice(["", "a", "aa", "b", "aaba", "a\n", "abba", "aaa", "b\n", "\n", "abbaba"])
        vectors.append((f"{before}({body}){repeat}{after}", s))
    cases, expected = [], []
    for pat, s in vectors:
        cases.append(f"R|{hx(pat)}|{hx(s)}")
        try:
            rx = re.compile(pat.encode())
        except re.error:
            expected.append("-")
            continue
        data = s.encode()
        out = "+"
        for m in rx.finditer(data):
            out += f"|{m.start()},{m.end()},{hx(m[0])}"
            for group in m.groups():
                out += "," + ("-" if group is None else hx(group))
        expected.append(out + ":" + hx(rx.sub(b"!", data)))
    compare(exe, cases, expected, "regex")
    linear_work(work)


def linear_work(work):
    """Count actual NFA instructions in a test-only build, independent of CPU speed.

    At each byte all threads share a generation. The closure marks each PC
    before following either edge. Thus each position processes at most M PCs,
    pushes at most 2M edges and tests at most M consuming instructions. These
    failing searches cover the full input. Check the bound and growth on each.
    """
    source = (ROOT / "library/core/regex.th").read_text()
    a = source.index("nfa_add_bool(ops:")
    b = source.index("// Engine 2:", a)
    engine = source[a:b]
    marker = "array_write(vis_gen, pc, gen)"
    assert engine.count(marker) == 1
    engine = engine.replace(marker, marker + "\n      array_write(vis_gen, m, vis_gen[m] + 1)")
    engine = engine.replace("mut vis_gen = array_filled(m, 0)", "mut vis_gen = array_filled(m + 1, 0)")
    i = engine.rindex("  false\n")
    engine = engine[:i] + '  print(number_text(m) + "|" + number_text(vis_gen[m]))\n' + engine[i:]
    driver = r'''
measure() -> Unit
  for pattern in ["(a+)+$", "(a|aa)+$", "(a*)*b"]
    rx = match compile(pattern)
      Err(e) => abort(e)
      Ok(value) => value
    for n in [1024, 8192, 65536, 524288]
      if rx.is_match(strings.repeat("a", n) + "!")
        abort("unexpected match")
  unit

measure()
'''
    exe = compile_program(work, "linear", "import strings\n" + source[:a] + engine + source[b:] + driver)
    counts = run(exe, timeout=15)
    assert len(counts) == 12
    for i, (line, n) in enumerate(zip(counts, [1024, 8192, 65536, 524288]*3)):
        m, visits = map(int, line.split("|"))
        assert n <= visits <= (n + 2)*m, (m, n, visits)
        if i % 4:
            assert visits <= 8*previous + m, (m, n, visits, previous)
        previous = visits
    print(f"PASS regex work bounds {len(counts)} searches (instructions|visits {', '.join(counts[3::4])})", flush=True)


CODECS = r'''
import compress
import io
import option

decode(kind: String, data: String, cap: Int) -> Result[String, String]
  if kind == "zlib"
    compress.zlib_decompress(data, cap)
  elif kind == "gzip"
    compress.gzip_decompress(data, cap)
  elif kind == "raw"
    compress.deflate_decompress(data, cap)
  elif kind == "block"
    compress.lz4_decompress_block(data, cap)
  else
    compress.lz4_decompress_frame(data, cap)

encode(kind: String, data: String) -> Result[String, String]
  if kind == "zlib"
    compress.zlib_compress(data)
  elif kind == "gzip"
    compress.gzip_compress(data)
  elif kind == "raw"
    compress.deflate_compress(data)
  elif kind == "block"
    block = compress.lz4_compress_block(data)
    ctx = compress.lz4_context_new()
    saved = ctx.compress_block(data)
    _ = ctx.compress_block("overwrite scratch buffer")
    if block != saved
      abort("LZ4 context block")
    Ok(block)
  else
    frame = compress.lz4_compress_frame(data)
    ctx = compress.lz4_context_new()
    saved = ctx.compress_frame(data)
    _ = ctx.compress_frame("overwrite scratch buffer")
    if frame != saved
      abort("LZ4 context frame")
    Ok(frame)

check(args: List[String]) -> Unit
  raw = read_file(args[2])
  kind = args[0]
  result = if args[1] == "encode" then encode(kind, raw) else decode(kind, raw, parse_number(args[1]))
  match result
    Err(e)
      print("error " + e)
    Ok(out)
      match io.write(args[3], out)
        io.FileWritten(_) => print("ok")
        io.WriteError(_, e) => abort(e)

check(arguments())
'''


class LZ4:
    """Python has no stdlib LZ4 codec. Use the independent system C library via ctypes when available."""
    def __init__(self):
        candidates = []
        found = ctypes.util.find_library("lz4")
        if found:
            candidates.append(found)
        if PLATFORM == "mac":
            candidates += ["/opt/homebrew/lib/liblz4.dylib", "/usr/local/lib/liblz4.dylib", "liblz4.dylib"]
        elif PLATFORM == "win":
            candidates += ["lz4.dll", "liblz4.dll"]
        else:
            candidates += ["liblz4.so.1", "liblz4.so"]
        lib = None
        for name in candidates:
            try:
                lib = ctypes.CDLL(name)
                break
            except OSError:
                continue
        if lib is None:
            raise RuntimeError("system liblz4 unavailable")
        ptr, size, num = ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int
        for fn, result, args in [
            ("LZ4_compress_default", num, [ptr, ptr, num, num]),
            ("LZ4_decompress_safe", num, [ptr, ptr, num, num]),
            ("LZ4F_compressFrame", size, [ptr, size, ptr, size, ptr]),
            ("LZ4F_createDecompressionContext", size, [ptr, ctypes.c_uint]),
            ("LZ4F_freeDecompressionContext", size, [ptr]),
            ("LZ4F_decompress", size, [ptr, ptr, ptr, ptr, ptr, ptr]),
        ]:
            getattr(lib, fn).argtypes = args
            getattr(lib, fn).restype = result
        self.lib = lib

    def encode(self, kind, data):
        target = ctypes.create_string_buffer(len(data) * 2 + 1024)
        if kind == "block":
            n = self.lib.LZ4_compress_default(data, target, len(data), len(target))
        else:
            n = self.lib.LZ4F_compressFrame(target, len(target), data, len(data), None)
        assert 0 < n <= len(target)
        return target.raw[:n]

    def decode(self, kind, data, n):
        target = ctypes.create_string_buffer(n + 1)
        if kind == "block":
            assert self.lib.LZ4_decompress_safe(data, target, len(data), n) == n
        else:
            ctx = ctypes.c_void_p()
            assert self.lib.LZ4F_createDecompressionContext(ctypes.byref(ctx), 100) == 0
            try:
                src, dst = ctypes.c_size_t(len(data)), ctypes.c_size_t(len(target))
                rc = self.lib.LZ4F_decompress(ctx, target, ctypes.byref(dst), data, ctypes.byref(src), None)
                assert rc == 0 and src.value == len(data) and dst.value == n
            finally:
                self.lib.LZ4F_freeDecompressionContext(ctx)
        return target.raw[:n]


def compression(work):
    exe = compile_program(work, "codecs", CODECS)
    try:
        lz4 = LZ4()
    except RuntimeError:
        lz4 = None
        print("SKIP LZ4 C-library interop (system liblz4 not installed; running pure-Thea LZ4 + zlib/gzip/raw checks)", flush=True)
    rng = random.Random(342)
    blobs = [b"", b"A", b"\0", b"abc"*4, b"\xff"*13, b"abcd"*16384, bytes(range(256))*257,
             b"z" * 1048576, *[rng.randbytes(n) for n in (14, 15, 16, 255, 256, 513, 4096, 65535, 65536, 98301)]]
    blobs.extend(rng.randbytes(rng.randrange(1, 18)) * rng.randrange(20, 500) for _ in range(10))
    src, dst = work / "in.bin", work / "out.bin"
    count = 0

    def thea(kind, mode, payload, reject=False):
        nonlocal count
        src.write_bytes(payload)
        dst.unlink(missing_ok=True)
        result = run(exe, kind, str(mode), src, dst, timeout=10)
        count += 1
        if reject:
            if not (len(result) == 1 and result[0].startswith("error ") and not dst.exists()):
                raise AssertionError(f"{kind} accepted {len(payload)} bytes with cap {mode} {payload[:40]!r}")
            return
        if result != ["ok"]:
            raise AssertionError(f"{kind} {mode} {len(payload)} bytes {result}")
        return dst.read_bytes()

    kinds = ["block", "frame"]
    src.write_bytes(b"")
    dst.unlink(missing_ok=True)
    libz_probe = run(exe, "raw", "encode", src, dst, timeout=10)
    if libz_probe == ["error libz unavailable"] and sys.platform == "win32":
        print("SKIP raw/gzip/zlib interop (system zlib1.dll not installed on Windows)", flush=True)
    else:
        kinds.extend(["raw", "gzip", "zlib"])

    for kind in kinds:
        before = count
        for idx, raw in enumerate(blobs):
            packed = thea(kind, "encode", raw)
            if kind in ("block", "frame"):
                if lz4 is not None:
                    actual = lz4.decode(kind, packed, len(raw))
                    reference = lz4.encode(kind, raw)
                else:
                    actual = thea(kind, len(raw), packed)
                    reference = packed
            elif kind == "gzip":
                actual = gzip.decompress(packed)
                reference = gzip.compress(raw, compresslevel=idx % 10, mtime=0)
            else:
                wbits = -15 if kind == "raw" else 15
                actual = zlib.decompress(packed, wbits=wbits)
                reference = zlib.compress(raw, idx % 10, wbits=wbits)
            assert actual == raw, (kind, "encode", idx)
            assert thea(kind, len(raw), reference) == raw, (kind, "decode", idx)
            if raw:
                thea(kind, 0, reference, reject=True)
                thea(kind, min(256, len(raw)-1), reference, reject=True)
            else:
                assert thea(kind, 0, reference) == b""
            if kind != "block" or len(reference) > 1:
                thea(kind, len(raw), reference[:-1], reject=True)
            if kind in ("zlib", "gzip", "frame"):
                damaged = bytearray(packed)
                damaged[-1 if kind != "gzip" else -8] ^= 1
                thea(kind, len(raw), damaged, reject=True)
        thea(kind, -1, packed, reject=True)
        if kind == "block":
            for bad in (
                b"\x10A\x01\x00",
                b"\x10B\x00\x00",
                b"\x10A\x00\x00\x50BCDEF",
                b"\x10A\x02\x00\x50BCDEF",
                b"\xf0" + b"\xff" * 4096,
                b"\x1fA\x01\x00" + b"\xff" * 4096,
                b"\xf0\xff",
                b"\x11A\x01\x00\x10B",
            ):
                thea(kind, 256, bad, reject=True)
        if kind == "gzip":
            joined = gzip.compress(blobs[-1]) + b"\0"*5 + gzip.compress(blobs[16]) + b"\0"
            expected = gzip.decompress(joined)
            assert thea(kind, len(expected), joined) == expected
            thea(kind, len(expected)-1, joined, reject=True)
            thea(kind, len(expected), joined[:-3], reject=True)
            thea(kind, len(expected) + 16, joined + b"junk", reject=True)
            big_a, big_b = rng.randbytes(100000), rng.randbytes(100000)
            big_joined = gzip.compress(big_a) + b"\0" * 70000 + gzip.compress(big_b) + b"\0" * 5
            assert thea(kind, len(big_a) + len(big_b), big_joined) == big_a + big_b
        print(f"PASS {kind} {count-before}", flush=True)
    print(f"PASS compression {count} total, {len(blobs)} payloads", flush=True)


NUMERIC = r'''
evaluate(row: List[String]) -> String
  if row[0] == "S"
    mut values: List[Float] = []
    for field in row[1:]
      values = [from_f64_bits(u64_bits(integer(field)))] + values
    xs = list_reverse(values)
    return strings.join([float_text(math.mean(xs)), float_text(math.population_variance(xs)),
      float_text(math.sample_variance(xs)), float_text(math.population_standard_deviation(xs)),
      float_text(math.sample_standard_deviation(xs)), float_text(math.degrees(xs[0])), float_text(math.radians(xs[0]))], "|")
  if row[0] == "F"
    v = from_f64_bits(u64_bits(integer(row[1])))
    return format.format_spec_float(v, row[2]) + "|" + flag(math.is_nan(v)) + flag(math.is_infinite(v)) + flag(math.is_finite(v))
  if row[0] == "V"
    data = unhex(row[1])
    mut r = binary.reader_from_string("!" + data)
    testing.assert_ok(r.skip(1))
    match r.read_varuint()
      Ok(v)
        return number_text(i64_bits(v)) + "|" + number_text(r.position() - 1)
      Err(e)
        testing.assert_eq(r.position(), 1)
        testing.assert_err(r.read_varint())
        testing.assert_eq(r.position(), 1)
        return "-"
  a = integer(row[1])
  b = integer(row[2])
  start = integer(row[3])
  width = integer(row[4])
  mut w = binary.writer(1)
  w.write_i64_le(a)
  w.write_i64_be(a)
  small = I32((a << 32) >> 32)
  w.write_i32_be(small)
  w.write_i32_le(small)
  w.write_varint(a)
  w.write_varuint(u64_bits(b))
  mut r = w.to_reader()
  testing.assert_eq(option.result_expect(r.read_i64_le(), "i64le"), a)
  testing.assert_eq(option.result_expect(r.read_i64_be(), "i64be"), a)
  testing.assert_eq(Int(option.result_expect(r.read_i32_be(), "i32be")), Int(small))
  testing.assert_eq(Int(option.result_expect(r.read_i32_le(), "i32le")), Int(small))
  testing.assert_eq(option.result_expect(r.read_varint(), "varint"), a)
  testing.assert_eq(i64_bits(option.result_expect(r.read_varuint(), "varuint")), b)
  testing.assert_true(r.is_eof())
  strings.join([hex(w.to_string()), number_text(bits.popcount(a)), number_text(bits.hamming_distance(a, b)),
    number_text(bits.extract_bits(a, start, width)), number_text(bits.replace_bits(a, start, width, b)),
    number_text(bits.low_bits_mask(width)), flag(bits.bit_is_set(a, start)), number_text(bits.toggle_bit(a, start)),
    number_text(bits.set_bit(a, start)), number_text(bits.clear_bit(a, start)), number_text(math.gcd(a, b)),
    format.format_spec_int(a, "x"), format.format_spec_int(a, "X"), format.format_spec_int(a, "024o"),
    format.format_spec_int(a, "b"), format.format_spec_int(a, "022d"), format.decimal(a, 18)], "|")

bounds() -> Unit
  testing.assert_eq(math.fibonacci(92), 7540113804746346429)
  testing.assert_eq(math.factorial(20), 2432902008176640000)
  testing.assert_eq(math.permutations(20, 20), math.factorial(20))
  testing.assert_eq(math.abs_int(-9223372036854775807), 9223372036854775807)
  nan = 0.0 / 0.0
  testing.assert_true(math.is_nan(math.clamp_float(nan, 0.0, 1.0)))
  testing.assert_true(math.is_nan(math.min_float(nan, 1.0)))
  testing.assert_true(math.is_nan(math.max_float(1.0, nan)))
  testing.assert_true(math.is_nan(math.sign_float(nan)))
  testing.assert_true(math.is_nan(math.sample_variance([nan, 0.0])))
  testing.assert_true(math.mean([math.FLOAT_MAX, math.FLOAT_MAX, -1.0 / 0.0, -1.0 / 0.0]) == -1.0 / 0.0)
  testing.assert_true(math.mean([math.FLOAT_MAX, math.FLOAT_MAX]) == math.FLOAT_MAX)
  testing.assert_true(math.mean([math.FLOAT_MAX, math.FLOAT_MAX, -math.FLOAT_MAX, -math.FLOAT_MAX]) == 0.0)
  testing.assert_eq(len(format.format_spec_int(-1, "0100000d")), 100000)
  testing.assert_eq(f"{-9223372036854775807 - 1:x}", "-8000000000000000")
  for n in 0..8
    mut r = binary.reader_from_string("abcdefghij")
    testing.assert_ok(r.skip(1))
    mut window = option.result_expect(r.slice(n), "slice")
    testing.assert_err(window.read_i64_be())
    testing.assert_err(window.read_f64_le())
    testing.assert_err(window.slice(9223372036854775807))
    testing.assert_err(window.skip(9223372036854775807))
    testing.assert_err(window.seek(-1))
    testing.assert_eq(window.position(), 0)
    testing.assert_eq(r.position(), n + 1)
  for data in ["", "0361", "028080", "03eda080", "ffffffffffffffffff01", "80808080808080808002"]
    mut r = binary.reader_from_string(unhex(data))
    testing.assert_err(r.read_string())
    testing.assert_eq(r.position(), 0)
  unit

main(args: List[String]) -> Unit
  if args[0] == "trap"
    if args[1] == "abs_int"
      print(math.abs_int(-9223372036854775807 - 1))
    elif args[1] == "gcd_min_min"
      print(math.gcd(-9223372036854775807 - 1, -9223372036854775807 - 1))
    elif args[1] == "gcd_min_0"
      print(math.gcd(-9223372036854775807 - 1, 0))
    elif args[1] == "gcd_0_min"
      print(math.gcd(0, -9223372036854775807 - 1))
    elif args[1] == "factorial"
      print(math.factorial(9223372036854775807))
    elif args[1] == "permutations"
      print(math.permutations(9223372036854775807, 2))
    elif args[1] == "fibonacci"
      print(math.fibonacci(93))
    elif args[1] == "lcm"
      print(math.lcm(9223372036854775807, 2))
    elif args[1] == "width"
      print(format.format_spec_int(1, "9999999999999999999999d"))
    unit
  else
    bounds()
    run_rows(args[0])

main(arguments())
'''


def signed(x, bits=64):
    half = 1 << (bits-1)
    return (x + half) % (2*half) - half


def varuint(n):
    out = bytearray()
    while n >= 128:
        out.append((n & 127) | 128)
        n >>= 7
    return bytes(out + bytes([n]))


def numbers(work):
    exe = compile_program(work, "numbers", "import math\nimport format\nimport bits\nimport binary\nimport testing\n" + COMMON + NUMERIC)
    traps(exe, ["abs_int", "factorial", "permutations", "fibonacci", "lcm", "width"])
    for key in ("gcd_min_min", "gcd_min_0", "gcd_0_min"):
        proc = subprocess.run([exe, "trap", key], capture_output=True, timeout=10)
        if proc.returncode != 1 or b"abs_int" not in proc.stderr:
            raise AssertionError(f"{key} trap {proc.returncode} {proc.stderr!r}")
    rng = random.Random(352)
    cases, expected = [], []
    edges = [MIN, MAX, -1, 0, 1, 2, -2, -(1 << 31), (1 << 31) - 1]
    pairs = [(a, b) for a in edges for b in edges if math.gcd(a, b) <= MAX]
    pairs.extend((rng.randint(MIN, MAX), rng.randint(MIN, MAX)) for _ in range(320))
    for i, (a, b) in enumerate(pairs):
        start = rng.randrange(64) if i >= 65 else 0
        width = rng.randrange(65-start) if i >= 65 else i
        mask = (1 << width)-1
        bit = 1 << start
        field = mask << start
        raw = struct.pack("<q", a) + struct.pack(">qi", a, signed(a, 32)) + struct.pack("<i", signed(a, 32))
        raw += varuint((a << 1) ^ (a >> 63)) + varuint(b & MASK)
        cases.append(f"I|{a}|{b}|{start}|{width}")
        expected.append("|".join(map(str, [
            raw.hex(), (a & MASK).bit_count(), ((a ^ b) & MASK).bit_count(), signed((a >> start) & mask),
            signed((a & ~field) | ((b << start) & field)), signed(mask), int(bool(a & bit)),
            signed(a ^ bit), signed(a | bit), signed(a & ~bit), math.gcd(a, b),
            f"{a:x}", f"{a:X}", f"{a:024o}", f"{a:b}", f"{a:022d}",
            ("-" if a < 0 else "") + f"{abs(a)//10**18}.{abs(a)%10**18:018d}"])))
    compare(exe, cases, expected, "integers/binary/bits/math")
    cases, expected = [], []
    for raw in [b"\x80"*n for n in range(12)] + [b"\xff"*9 + bytes([b, 0]) for b in range(256)] + [
            rng.randbytes(rng.randrange(15)) for _ in range(220)]:
        cases.append("V|" + hx(raw))
        value = 0
        result = "-"
        for i, b in enumerate(raw[:10]):
            value |= (b & 127) << (i*7)
            if b < 128:
                if value <= MASK:
                    result = f"{signed(value)}|{i+1}"
                break
        expected.append(result)
    compare(exe, cases, expected, "varints")
    cases, expected = [], []
    floats = [math.inf, -math.inf, math.nan, -0.0, 0.0, -1e-310, sys.float_info.max, 1e15,
              1.005, 2.675, -0.5, 0.5, 1.5, 2.5, 3.125, -999.9999999999, math.pi]
    floats += [struct.unpack("<d", rng.randbytes(8))[0] for _ in range(120)]
    floats += [rng.uniform(-1e10, 1e10) for _ in range(60)]
    for x in floats:
        bits, = struct.unpack("<q", struct.pack("<d", x))
        for spec in [".0f", "011.2f", ".6f", ".12f"]:
            cases.append(f"F|{bits}|{spec}")
            expected.append(format(x, spec) + "|" + "".join(str(int(f(x))) for f in (math.isnan, math.isinf, math.isfinite)))
    compare(exe, cases, expected, "fixed-point floats")
    largest = sys.float_info.max
    vectors = [[-1e154, 1e154], [-1e-200, 1e-200], [1e16, 1e16 + 2], [largest, largest],
               [largest, -largest], [1e306, 0.0, -1e306], [0.0, 5e-324], [0.0, 0.0]]
    for _ in range(240):
        scale = math.ldexp(1.0, rng.randrange(-1022, 1024))
        vectors.append([scale * rng.uniform(-1, 1) for _ in range(rng.randrange(2, 16))])
    cases = ["S|" + "|".join(str(struct.unpack("<q", struct.pack("<d", x))[0]) for x in xs) for xs in vectors]
    answers = rows(exe, cases, "statistics")
    for xs, answer in zip(vectors, answers, strict=True):
        want = []
        for f in (statistics.mean, statistics.pvariance, statistics.variance, statistics.pstdev, statistics.stdev):
            try:
                want.append(f(xs))
            except OverflowError:
                want.append(math.inf)
        want += [math.degrees(xs[0]), math.radians(xs[0])]
        for i, (got, target) in enumerate(zip(map(float, answer.split("|")), want, strict=True)):
            tol = math.ulp(max(map(abs, xs))) if i == 0 else 5e-324
            assert math.isclose(got, target, rel_tol=2e-14, abs_tol=tol), (xs, i, got, target)
    print(f"PASS statistics and angle conversions {len(cases)}", flush=True)


FILES = r'''
import kv
import log
import json
import io
import encoding
import testing
import option
import strings

logging(path: String, size: Int) -> Unit
  file = option.result_expect(io.open_write(path), "log open")
  cfg = option.result_expect(log.logger("test", log.INFO, true), "logger")
  message = "x\n" + byte_text(0) + "é"
  for invalid in ["", "01", "NaN", "1\n", "1,\"other\":2", "1e+", "true"]
    testing.assert_err(log.write_event(file, cfg, log.INFO, message, [log.Field("n", json.JsonNumber(invalid))]))
  fields = [log.int_field("n", -9223372036854775807 - 1), log.bool_field("ok", true), log.text_field("s", message)]
  testing.assert_err(log.write_event(file, cfg, log.INFO, message, fields + fields))
  testing.assert_err(log.write_event(file, cfg, log.INFO, byte_text(255)))
  testing.assert_eq(option.result_expect(file.size(), "no invalid output"), 0)
  n = option.result_expect(log.write_event(file, cfg, log.INFO, message, fields), "write")
  testing.assert_eq(n, size)
  small = option.result_expect(log.logger("test", log.INFO, true, false, size - 1), "short")
  exact = option.result_expect(log.logger("test", log.INFO, true, false, n), "exact")
  testing.assert_err(log.write_event(file, small, log.INFO, message, fields))
  testing.assert_eq(option.result_expect(log.write_event(file, exact, log.INFO, message, fields), "write"), n)
  testing.assert_ok(log.write(file, log.INFO, log.WARN, "a\n\r\t\\" + byte_text(127) + byte_text(0)))
  testing.assert_ok(file.close())
  unit

drive(args: List[String]) -> Unit
  path = args[1]
  if args[0] == "log"
    return logging(path, parse_number(args[2]))
  mut db = match kv.open(path)
    Err(e)
      print("invalid")
      return unit
    Ok(value) => value
  if args[0] == "headers"
    testing.assert_ok(db.put("", ""))
    testing.assert_ok(db.put("binary" + byte_text(0), strings.repeat(byte_text(255), 65537)))
    testing.assert_ok(db.delete(""))
    testing.assert_ok(db.close())
    return unit
  if args[0] == "replay"
    print(number_text(db.stats().recovered_truncated_bytes))
    testing.assert_eq(option.optional_expect(db.get("k"), "saved"), "saved")
    testing.assert_none(db.get("lost"))
    testing.assert_ok(db.put("after", "ok"))
  elif args[0] == "random"
    for row in strings.lines(read_file(args[2]))
      parts = strings.split(row, "|")
      k = option.result_expect(encoding.hex_decode(parts[1]), "key")
      if parts[0] == "put"
        testing.assert_ok(db.put(k, option.result_expect(encoding.hex_decode(parts[2]), "value")))
      elif parts[0] == "del"
        testing.assert_ok(db.delete(k))
      else
        testing.assert_ok(db.compact())
      testing.assert_eq(db.stats().total_records - db.stats().dead_records, db.len())
    testing.assert_ok(db.compact())
  testing.assert_ok(db.close())
  testing.assert_err(db.put("x", "y"))
  mut again = option.result_expect(kv.open_sync(path), "reopen")
  testing.assert_eq(again.stats().recovered_truncated_bytes, 0)
  if args[0] == "replay"
    testing.assert_eq(option.optional_expect(again.get("after"), "after"), "ok")
  elif args[0] == "random"
    for k in again.keys()
      print(encoding.hex_encode(k) + "|" + encoding.hex_encode(option.optional_expect(again.get(k), "get")))
  else
    print("unexpected success")
  testing.assert_ok(again.close())
  unit

drive(arguments())
'''


def wal_record(key, value, flag=1):
    meta = struct.pack("<IIB", len(key), len(value), flag) + key + value
    return b"TKV1" + struct.pack("<I", zlib.crc32(meta)) + meta


def files(work):
    exe = compile_program(work, "files", FILES)
    path = work / "wal"
    # Independent WAL byte comparison covers the two length fields, CRC,
    # embedded zeroes and the tombstone flag.
    run(exe, "headers", path)
    assert path.read_bytes() == (wal_record(b"", b"") +
        wal_record(b"binary\0", b"\xff" * 65537) + wal_record(b"", b"", 2))
    saved = wal_record(b"k", b"saved")
    partial = wal_record(b"lost", b"a\0bTKV1" + bytes(range(22)))
    for n in range(len(partial)):
        path.write_bytes(saved + partial[:n])
        assert run(exe, "replay", path) == [str(n)], n
        assert path.read_bytes() == saved + wal_record(b"after", b"ok")
    corrupted = [b"unrelated", saved + b"garbage", b"TKV1" + b"\xff"*12]
    for record in (saved, saved + partial):
        for offset in range(len(saved)):
            bad = bytearray(record)
            bad[offset] ^= 128
            corrupted.append(bytes(bad))
    for data in corrupted:
        path.write_bytes(data)
        assert run(exe, "invalid", path) == ["invalid"], data
        assert path.read_bytes() == data
    print(f"PASS KV {len(partial)} partial tails, {len(corrupted)} corrupt files", flush=True)
    path.unlink()
    sentinel = work / "wal.compact.tmp"
    sentinel.write_bytes(b"keep")
    commands = work / "commands"
    rng = random.Random(707)
    keys = [b"", b"k\0", *[rng.randbytes(rng.randrange(1, 30)) for _ in range(190)]]
    model, ops = {}, []
    for i in range(1200):
        key = rng.choice(keys)
        if i % 227 == 0:
            ops.append("compact|")
        elif rng.random() < .3:
            model.pop(key, None)
            ops.append("del|" + hx(key))
        else:
            model[key] = rng.randbytes(rng.randrange(240))
            ops.append("put|" + hx(key) + "|" + hx(model[key]))
    # Nonzero offsets, binary records and a value crossing the 64 KiB slab boundary.
    for key, value in ((b"empty", b""), (b"one", b"\xff"), (b"wide", bytes(range(256)) * 257)):
        model[key] = value
        ops.append("put|" + hx(key) + "|" + hx(value))
    commands.write_text("\n".join(ops), encoding="ascii", newline="\n")
    data = run(exe, "random", path, commands)
    assert sorted(data) == sorted(hx(k) + "|" + hx(v) for k, v in model.items())
    assert sentinel.read_bytes() == b"keep"
    print(f"PASS KV {len(ops)} operations, {len(model)} surviving keys", flush=True)
    target = work / "events"
    message = "x\n\0é"
    event = {"level": "INFO", "subsystem": "test", "message": message,
             "fields": {"n": MIN, "ok": True, "s": message}}
    length = len(json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode()) + 1
    run(exe, "log", target, str(length))
    lines = target.read_bytes().splitlines()
    assert len(lines) == 3 and lines[0] == lines[1] and lines[2] == br"WARN a\n\r\t\\\x7f\x00"
    assert json.loads(lines[0]) == event
    print("PASS log 3 emitted lines and 10 rejected events", flush=True)


def main():
    temp = ROOT / "build" / "tmp"
    temp.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=temp, prefix="stdlib-polish-") as td:
        for suite in (bigints, helpers, formats, regexes, numbers, files, compression):
            suite(Path(td))
    print("PASS stdlib")


if __name__ == "__main__":
    main()
