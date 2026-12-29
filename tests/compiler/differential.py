#!/usr/bin/env python3
"""Multi-Tier Differential & Codegen Suite. Run tools/build_macos.py --self-host first."""

from __future__ import annotations

import json
import random
import tempfile
from pathlib import Path

from diagnostics_fuzz import CLANG, COMPILER, LIB, emit, mac, run

ROOT = Path(__file__).resolve().parents[2]
DIRECT = mac.MAC_BUILD / "thea-direct-a64"
FAST = mac.MAC_BUILD / "thea-fast-m6"
DYLIB = mac.MAC_BUILD / "libthea_runtime_mac.dylib"
SAN = ("-fsanitize=address,undefined", "-fno-sanitize-recover=all", "-fno-omit-frame-pointer")
MIN = -(1 << 63)
MAX = (1 << 63) - 1


def expect(label, got, want):
    if got == want:
        return
    i = next((i for i, (a, b) in enumerate(zip(got, want)) if a != b), min(len(got), len(want)))
    line = want[:i].count(b"\n") + 1
    raise AssertionError(
        f"{label} at byte {i}, line {line} "
        f"expected {want[i:i+96]!r}, got {got[i:i+96]!r}"
    )


class Matrix:
    def __init__(self, work: Path):
        self.work = work
        self.runs = self.modules = self.rejections = 0
        self.rt = mac.build_llvm_runtime_objects(CLANG, quiet=True)
        run("make", "-C", ROOT / "tools/direct_ir_a64", "all")
        self.instrumented = []
        for name, src, _ in mac.LLVM_RUNTIME_SOURCES:
            obj = work / (name + ".o")
            run(CLANG, "-std=c11", "-O1", "-g", "-Wall", "-Wextra", "-Werror", *SAN,
                *mac.LLVM_STRICT_FP_FLAGS, f"-I{mac.FFI_DIR}", "-c", src, "-o", obj)
            self.instrumented.append(obj)

    def case(self, name, source, expected=None, *, traps=None, check_jit=False, allow_direct=True):
        path = self.work / (name + ".th")
        path.write_text(source.strip() + "\n", encoding="utf-8")
        run(COMPILER, "check", path, "", LIB)
        tests = [((), (expected + "\n").encode(), b"")] if traps is None else [
            ((str(i),), b"", ("thea: " + reason + "\n").encode())
            for i, reason in enumerate(traps)
        ]
        # emit() runs opt -passes=verify on both frontend pipelines. Link the
        # same optimized IR with runtime bitcode, objects and the Direct backend.
        ll_speed = None
        tiers = ("O0", "O3", "ThinLTO", "Direct", "ASan+UBSan") if allow_direct else ("O0", "O3", "ThinLTO", "ASan+UBSan")
        for tier in tiers:
            exe = self.work / (name + "." + tier)
            if tier in ("O0", "O3"):
                ll = emit(path, "none" if tier == "O0" else "speed")
                if tier == "O3":
                    ll_speed = ll
                self.modules += 1
            if tier == "Direct":
                run(DIRECT, ll, "-o", exe)
            elif tier == "ASan+UBSan":
                run(CLANG, "-O1", *SAN, *mac.LLVM_STRICT_FP_FLAGS, ll, *self.instrumented,
                    *mac.MAC_STACK_FLAGS, *mac.MAC_LIBS, "-o", exe)
            else:
                mac.compile_llvm_executable(CLANG, ll, exe, self.rt, quiet=True,
                                            opt="-O0" if tier == "O0" else "-O3",
                                            lto=tier == "ThinLTO")
            for args, out, err in tests:
                label = f"{name} {tier} {args}"
                p = run(exe, *args, status=1 if err else 0)
                expect(label + " stdout", p.stdout, out)
                expect(label + " stderr", p.stderr, err)
                self.runs += 1
        extra_tiers = 0
        if check_jit and ll_speed is not None:
            if allow_direct:
                for args, out, err in tests:
                    p = run(DIRECT, "--jit", "--runtime", DYLIB, ll_speed, *(["--", *args] if args else []),
                            status=1 if err else 0)
                    expect(f"{name} Direct-JIT {args} stdout", p.stdout, out)
                    expect(f"{name} Direct-JIT {args} stderr", p.stderr, err)
                    self.runs += 1
                extra_tiers += 1
            if FAST.exists():
                for mode in ("--O0", "--dev", "--O3"):
                    for args, out, err in tests:
                        p = run(FAST, mode, path, *args, status=1 if err else 0)
                        expect(f"{name} LLJIT {mode} {args} stdout", p.stdout, out)
                        expect(f"{name} LLJIT {mode} {args} stderr", p.stderr, err)
                        self.runs += 1
                    extra_tiers += 1
        print(f"PASS {name} ({len(tests)} inputs x {len(tiers) + extra_tiers} builds)", flush=True)

    def reject(self, name, source, reason):
        path = self.work / (name + ".th")
        path.write_bytes((source.encode() if isinstance(source, str) else source) + b"\n")
        ll = path.with_suffix(".ll")
        for args in [("check", path, "", LIB), ("llvm", path, ll, LIB, mac.HOST_TRIPLE, "speed")]:
            p = run(COMPILER, "--diagnostics=json", *args, status=1)
            errors = json.loads(p.stdout)
            if not any(e["severity"] == "error" and reason in e["message"]
                       and e["file"] and e["line"] > 0 and e["col"] > 0 for e in errors):
                raise AssertionError(f"{name} {args[0]}: {repr(errors)[:400]}")
            if p.stderr or ll.exists():
                raise AssertionError(f"{name} unexpected output: {p.stderr[:400]!r}")
            self.rejections += 1


# Independent exact-width arithmetic expectations.
KINDS = ("U8", "U16", "U32", "U64", "I8", "I16", "I32", "I64")
WIDTHS = {
    "U8": 8,
    "U16": 16,
    "U32": 32,
    "U64": 64,
    "I8": 8,
    "I16": 16,
    "I32": 32,
    "I64": 64,
}
INFERENCE_KINDS = ("U8", "U64", "I8", "I64")
INFERENCE_BINARY_OPERATORS = (
    ("add", "+"),
    ("subtract", "-"),
    ("multiply", "*"),
    ("divide", "/"),
    ("remainder", "%"),
    ("shift_left", "<<"),
    ("shift_right", ">>"),
    ("less", "<"),
    ("greater", ">"),
    ("less_equal", "<="),
    ("greater_equal", ">="),
    ("bit_and", "&"),
    ("bit_or", "|"),
    ("bit_xor", "^"),
    ("equal", "=="),
    ("not_equal", "!="),
)

RANGE_CASES = (
    ("U8", "-1", "0", "255"),
    ("U8", "256", "0", "255"),
    ("Byte", "256", "0", "255"),
    ("U16", "-1", "0", "65535"),
    ("U16", "65536", "0", "65535"),
    ("U32", "-1", "0", "4294967295"),
    ("U32", "4294967296", "0", "4294967295"),
    ("U64", "-1", "0", "9223372036854775807"),
    ("I8", "-129", "-128", "127"),
    ("I8", "128", "-128", "127"),
    ("I16", "-32769", "-32768", "32767"),
    ("I16", "32768", "-32768", "32767"),
    ("I32", "-2147483649", "-2147483648", "2147483647"),
    ("I32", "2147483648", "-2147483648", "2147483647"),
)


def is_unsigned(kind: str) -> bool:
    return kind.startswith("U")


def normalize(kind: str, value: int) -> int:
    width = WIDTHS[kind]
    modulus = 1 << width
    raw = value % modulus
    if is_unsigned(kind) or raw < (1 << (width - 1)):
        return raw
    return raw - modulus


def printed(kind: str, value: int) -> str:
    width = WIDTHS[kind]
    if is_unsigned(kind):
        return str(value % (1 << width))
    return str(normalize(kind, value))


def truncating_division(left: int, right: int) -> int:
    magnitude = abs(left) // abs(right)
    return -magnitude if (left < 0) != (right < 0) else magnitude


def exact_value(kind: str, value: int) -> str:
    if kind == "I64" and value == -(1 << 63):
        return "I64(-9223372036854775807 - 1)"
    return f"{kind}({value})"


def maximum_expression(kind: str) -> str:
    if kind == "U64":
        return "~U64(0)"
    width = WIDTHS[kind]
    maximum = (1 << width) - 1 if is_unsigned(kind) else (1 << (width - 1)) - 1
    return exact_value(kind, maximum)


def minimum_expression(kind: str) -> str:
    minimum = 0 if is_unsigned(kind) else -(1 << (WIDTHS[kind] - 1))
    return exact_value(kind, minimum)


def arithmetic_source() -> tuple[str, tuple[str, ...]]:
    lines: list[str] = []
    expected: list[str] = []

    for kind in INFERENCE_KINDS:
        suffix = kind.lower()
        for name, operator in INFERENCE_BINARY_OPERATORS:
            lines.append(
                f"infer_{suffix}_{name}(left, right) = left {operator} right"
            )
        lines.append(f"infer_{suffix}_invert(value) = ~value")

    def emit(kind: str, expression: str, value: int) -> None:
        lines.append(f"print({expression})")
        expected.append(printed(kind, value))

    def emit_bool(expression: str, value: bool) -> None:
        lines.append(f"print({expression})")
        expected.append("true" if value else "false")

    for kind in KINDS:
        width = WIDTHS[kind]
        maximum = (1 << width) - 1 if is_unsigned(kind) else (1 << (width - 1)) - 1
        minimum = 0 if is_unsigned(kind) else -(1 << (width - 1))
        maximum_value = maximum_expression(kind)
        minimum_value = minimum_expression(kind)
        one = exact_value(kind, 1)
        two = exact_value(kind, 2)
        three = exact_value(kind, 3)

        emit(kind, f"{maximum_value} + {one}", maximum + 1)
        emit(kind, f"{minimum_value} - {one}", minimum - 1)
        emit(kind, f"{maximum_value} * {two}", maximum * 2)
        emit(kind, f"{maximum_value} << 0", maximum)
        emit(kind, f"{one} << {width - 1}", 1 << (width - 1))

        dividend = maximum if is_unsigned(kind) else minimum
        emit(kind, f"{maximum_value if is_unsigned(kind) else minimum_value} / {three}", truncating_division(dividend, 3))
        quotient = truncating_division(dividend, 3)
        emit(kind, f"{maximum_value if is_unsigned(kind) else minimum_value} % {three}", dividend - quotient * 3)
        emit(kind, f"{maximum_value if is_unsigned(kind) else minimum_value} >> {width - 1}", 1 if is_unsigned(kind) else -1)
        emit(kind, f"{maximum_value if is_unsigned(kind) else minimum_value} >> 0", dividend)

        if not is_unsigned(kind):
            negative_one = exact_value(kind, -1)
            emit(kind, f"{minimum_value} % {negative_one}", 0)

        if kind == "U64":
            near_maximum = f"({maximum_value} - {one})"
            emit(kind, f"{maximum_value} / {near_maximum}", 1)
            emit(kind, f"{maximum_value} % {near_maximum}", 1)

    for kind in INFERENCE_KINDS:
        suffix = kind.lower()
        left = 6 if is_unsigned(kind) else -6
        right = 3
        left_value = exact_value(kind, left)
        right_value = exact_value(kind, right)
        binary = lambda name: f"infer_{suffix}_{name}({left_value}, {right_value})"
        emit(kind, binary("add"), left + right)
        emit(kind, binary("subtract"), left - right)
        emit(kind, binary("multiply"), left * right)
        emit(kind, binary("divide"), truncating_division(left, right))
        quotient = truncating_division(left, right)
        emit(kind, binary("remainder"), left - quotient * right)
        emit(kind, f"infer_{suffix}_shift_left({left_value}, 1)", left << 1)
        emit(kind, f"infer_{suffix}_shift_right({left_value}, 1)", left >> 1)
        emit_bool(binary("less"), left < right)
        emit_bool(binary("greater"), left > right)
        emit_bool(binary("less_equal"), left <= right)
        emit_bool(binary("greater_equal"), left >= right)
        emit(kind, binary("bit_and"), left & right)
        emit(kind, binary("bit_or"), left | right)
        emit(kind, binary("bit_xor"), left ^ right)
        emit_bool(binary("equal"), left == right)
        emit_bool(binary("not_equal"), left != right)
        emit(kind, f"infer_{suffix}_invert({left_value})", ~left)

    return "\n".join(lines) + "\n", tuple(expected)


def integers(h):
    source, want = arithmetic_source()
    h.case("constant_widths", source, "\n".join(want))

    # Exercise registers, not just literals. Use Python integers for every
    # result, including unsigned magnitudes above the signed carrier range.
    rng = random.Random(0xA574)
    lines = ["zero = len(arguments())"]
    expected = []
    for kind in KINDS:
        width = WIDTHS[kind]
        signed = kind.startswith("I")
        low = -(1 << (width - 1)) if signed else 0
        high = (1 << (width - signed)) - 1
        fn = "test_" + kind
        lines.extend(["@noinline", f"{fn}(a: {kind}, b: {kind}, n: Int) -> Unit"])
        for expr in ["a+b", "a-b", "a*b", "a/b", "a%b", "(a ^ b) & ~b", "a << n", "a >> n",
                     "a < b", "a >= b", "a == b", "i64_bits(a)" if kind == "U64" else "Int(a)"]:
            lines.append(f"  print({expr})")
        lines.append("  unit")

        def value(x):
            if kind == "U64":
                return f"u64_bits({normalize('I64', x)} + zero)"
            return f"{kind}({x} + zero)"

        pairs = [(low, 3, 0), (high, 1, width - 1), (high, low or high - 1, 1)]
        for _ in range(16):
            pairs.append((rng.randint(low, high), rng.randint(low, high) or 1, rng.randrange(width)))
        for a, b, n in pairs:
            lines.append(f"{fn}({value(a)}, {value(b)}, {n} + zero)")
            q = truncating_division(a, b)
            expected.extend(normalize(kind, x) for x in
                            (a+b, a-b, a*b, q, a-b*q, (a ^ b) & ~b, a << n, a >> n))
            expected.extend((a < b, a >= b, a == b, normalize("I64", a)))

    for count in (MIN, -65, -1, 0, 1, 63, 64, 65, MAX):
        for n in (str(count), f"({count} + zero)"):
            lines += [f"print(-9 << {n})", f"print(-9 >> {n})"]
            expected += [normalize("I64", -9 << (count & 63)), -9 >> (count & 63)]
    lines.extend([f"print({MIN} % -1)", f"print(({MIN} + zero) % -1)",
                  f"print(wrapping_mul({MAX}, 3))", f"print(wrapping_add({MAX}, 1))"])
    expected.extend([0, 0, MAX - 2, MIN])
    h.case("dynamic_widths", "\n".join(lines), "\n".join(str(v).lower() for v in expected))


def traps(h):
    # Dispatch at runtime so a single IR module covers many independent
    # failing paths. Each discarded expression must trap before the sentinel.
    branches = []
    reasons = []

    def trap(expr, reason):
        branches.append(f"  if id == {len(reasons)}\n    unused = {expr}\n    unit")
        reasons.append(reason)

    for expr in (f"{MAX} + 1", f"{MAX} + one", f"{MIN} - one", f"{MAX} * (one + 1)", f"-({MIN} + z)"):
        trap(expr, "Int overflow")
    trap(f"{MIN} / -1", "Int division overflow")
    trap(f"({MIN} + z) / -one", "Int division overflow")
    trap("12 / z", "Int division by zero")
    trap("12 % z", "Int remainder by zero")
    trap("(2 + z) ** (z - 1)", "negative Int exponent")
    trap('byte_code(if z == 0 then "ab" else "a")', "byte_code() needs a one-byte string")
    for kind in KINDS:
        w = WIDTHS[kind]
        trap(f"{kind}(1) / {kind}(z)", f"{kind} division by zero")
        trap(f"{kind}(1) % {kind}(z)", f"{kind} remainder by zero")
        if kind.startswith("I"):
            trap(f"{kind}({-(1 << (w - 1))}) / {kind}(-one)", f"{kind} division overflow")
        for op, n in [("<<", str(w)), (">>", "-one"), ("<<", "64 + z")]:
            trap(f"{kind}(1) {op} ({n})", f"{kind} shift count must be between 0 and {w - 1}")
    for kind, x, lo, hi in RANGE_CASES:
        msg = f"{'U8' if kind == 'Byte' else kind}() needs an Int from {lo} through {hi}"
        trap(f"{kind}({x})", msg)
        trap(f"{kind}({x} + z)", msg)
    trap("cast(256 + z)", "U8() needs an Int from 0 through 255")
    trap("Int(~U64(z))", "Int() cannot represent this U64 value")
    trap("Int(U64(1) << 63)", "Int() cannot represent this U64 value")

    for fn in ("trunc", "floor", "ceil", "round"):
        reason = "Float value is outside Int range"
        trap(f"{fn}_int(0.0 / 0.0)", reason)
        for expr in ["zero / zero", "1.0 / zero", "-1.0 / zero", "9223372036854775808.0", "-1.0e30"]:
            trap(f"{fn}_to_int({expr})", reason)
            trap(f"{fn}_to_int(F32({expr}))", reason)
    for expr in ["zero / zero", "1.0 / zero", "-1.0 / zero", "9223372036854775808.0", "-1.0e30"]:
        trap(f"Int(F32({expr}))", "Float value is outside Int range")
    for target in ['"abc"', "[1,2,3]", "Array([1.0, 2.0])", "Array([U8(7)])"]:
        for idx in (MIN, MAX, -4):
            msg = "string index out of bounds" if target.startswith('"') else "index out of bounds"
            trap(f"{target}[{idx} + z]", msg)
    trap(f'byte_at("abc", {MIN} + z)', "index out of bounds")
    trap("abort(\"must run\")", "must run")
    trap("large_rope()", "list length overflow")
    trap("overflow_step()", "Int overflow")

    source = f"""
large_rope() -> Int
  mut xs = [1]
  for i in 0..63
    xs = xs + xs
  len(xs)
overflow_step() -> Int
  mut i = {MAX - 1}
  while i < {MAX}
    i += 2
  i
run(id: Int, z: Int) -> Unit
  one = 1 + z
  zero = Float(z)
  cast = U8
""" + "\n".join(branches) + """
  print("missing trap")
  unit
run(parse_number(arguments()[0]), len(arguments()) - 1)
"""
    h.case("discarded_traps", source, traps=reasons)

def workloads(h):
    h.case("nan_containers", """
from option import Optional, Some, None, Result, Ok, Err
type FTree
  Leaf(v: Float)
  Node(l: FTree, r: FTree)
type Even
  ENil()
  ECons(x: Odd)
type Odd
  OVal(v: Float)
  OCons(x: Even)
class GBox[T]
  v: T
layout class LVec
  x: Float
  y: F32

run() -> Unit
  z = Float(len(arguments()))
  nan = z / z
  nz = -0.0 * (z + 1.0)
  l = [nan]
  print(l == l)
  print(l == [nan])
  print([nz] == [0.0])
  l32 = [F32(nan)]
  print(l32 == l32)
  ll = [[nan]]
  print(ll == ll)
  t = Leaf(nan)
  print(t == t)
  print(t == Leaf(nan))
  t_nz = Node(Leaf(nz), Leaf(1.0))
  t_pz = Node(Leaf(0.0), Leaf(1.0))
  print(t_nz == t_pz)
  ev = ECons(OVal(nan))
  print(ev == ev)
  opt_n: Optional[Float] = Some(nan)
  print(opt_n == opt_n)
  print([opt_n] == [opt_n])
  res_n: Result[Float, Int] = Ok(nan)
  print(res_n == res_n)
  tup = (1, nan)
  print(tup == tup)
  gb = GBox(nan)
  print(gb == gb)
  print([gb] == [gb])
  alv = Array([LVec(nan, F32(1.0))])
  print(alv == alv)
  print(Array([LVec(nz, F32(-0.0))]) == Array([LVec(0.0, F32(0.0))]))
  a = array_filled(2, nan)
  print(a == a)
  print(a == array_filled(2, nan))
  print(array_filled(2, nz) == array_filled(2, 0.0))
  a32 = array_filled(2, F32(nan))
  print(a32 == a32)
  fa1 = FixedArray([U8(1), U8(2)])
  fa2 = FixedArray([U8(1), U8(2)])
  fa3 = FixedArray([U8(1), U8(3)])
  print(fa1 == fa2)
  print(fa1 == fa3)
  unit
run()
""", "\n".join([
        "false", "false", "true", "false", "false",
        "false", "false", "true",
        "false", "false", "false", "false", "false", "false", "false",
        "false", "true",
        "false", "false", "true", "false",
        "true", "false",
    ]), check_jit=True)

    h.case("nan_simd", """
z = Float(len(arguments()))
nan = z / z
nz = -0.0 * (z + 1.0)
v4 = f32x4_splat(F32(nan))
print(v4 == v4)
print([v4] == [v4])
print(Array([v4]) == Array([v4]))
print(Array([f32x4_splat(F32(nz))]) == Array([f32x4_splat(F32(0.0))]))
v8 = f32x8_splat(F32(nan))
print(v8 == v8)
print([v8] == [v8])
print(Array([v8]) == Array([v8]))
d4 = f64x4_splat(nan)
print(d4 == d4)
print([d4] == [d4])
print(Array([d4]) == Array([d4]))
print(Array([f64x4_splat(nz)]) == Array([f64x4_splat(0.0)]))
""", "\n".join([
        "false", "false", "false", "true",
        "false", "false", "false",
        "false", "false", "false", "true",
    ]), check_jit=True, allow_direct=False)

    h.case("generic_mut_self_try", """
from option import Result, Ok, Err
class Counter[T]
  val: T
  steps: Int
  bump(mut self, n: Int) -> Result[Int, String]
    defer
      self.steps = self.steps + 100
    if n < 0
      return Err("neg")
    self.steps = self.steps + n
    Ok(self.steps)
  bump_twice(mut self, a: Int, b: Int) -> Result[Int, String]
    defer
      self.steps = self.steps + 1000
    x = self.bump(a)?
    y = self.bump(b)?
    Ok(x + y)
  bump_pair_expr(mut self, a: Int, b: Int) -> Result[Int, String]
    Ok(self.bump(a)? + self.bump(b)?)

mut c = Counter("hi", 0)
print(c.bump_twice(5, 7))
print(c.steps)
print(c.bump_twice(3, -1))
print(c.steps)
print(c.bump_pair_expr(2, 4))
print(c.steps)
print(c.bump_pair_expr(2, -5))
print(c.steps)
""", "\n".join([
        "Ok(117)", "1212", "Err(neg)", "2415",
        "Ok(4938)", "2621", "Err(neg)", "2823",
    ]), check_jit=True)

    h.case("stdlib_signed_codecs", f"""
import arena
import binary
import threads
from option import Ok, Err

print(binary.zigzag_decode(binary.zigzag_encode(-1)))
print(binary.zigzag_decode(binary.zigzag_encode(-123456789)))
print(binary.zigzag_decode(binary.zigzag_encode({MIN})))
print(binary.zigzag_decode(binary.zigzag_encode({MAX})))
mut w = binary.writer(64)
w.write_i32_le(I32(-2147483648))
w.write_i32_be(I32(-1))
w.write_i64_le({MIN})
w.write_i64_be(-42)
mut r = w.to_reader()
print(r.read_i32_le())
print(r.read_i32_be())
print(r.read_i64_le())
print(r.read_i64_be())
match arena.byte_arena(64)
  Ok(a0)
    mut ar = a0
    _ = ar.write_i64_le(0, {MIN})
    _ = ar.write_i64_le(8, -99)
    print(ar.read_i64_le(0))
    print(ar.read_i64_le(8))
  Err(e)
    print(e)
print(threads.wire_decode_int(threads.wire_encode_int({MIN})))
print(threads.wire_decode_int_list(threads.wire_encode_int_list([-1, {MIN}, 0, {MAX}])))
""", "\n".join([
        "-1", "-123456789", str(MIN), str(MAX),
        "Ok(-2147483648)", "Ok(-1)", f"Ok({MIN})", "Ok(-42)",
        f"Ok({MIN})", "Ok(-99)",
        str(MIN), f"[-1, {MIN}, 0, {MAX}]",
    ]))

    h.case("ieee754", """
z = Float(len(arguments()))
neg = -z
inf = 1.0 / z
n = inf - inf
print(neg == z)
print(f64_bits(neg))
print(f64_bits(-0.0 * 2.0))
print(f64_bits(-0.0 + 0.0))
print(1.0 / neg)
print(1.0 / z)
print(f32_bits(F32(neg)))
print(f64_bits(Float(F32(neg))))
print(n == n)
print(n != n)
print(n < z)
print(n <= z)
print(z > n)
print(z >= n)
print(n != inf - inf)
a = F32(inf)
b = a - a
print(b == b)
print(b != b)
print(b < a)
print(b <= a)
print(a > b)
print(a >= b)
print(round_to_int(-2.5))
print(round_to_int(F32(2.5)))
print(trunc_to_int(-2.875))
print(floor_to_int(F32(-0.1)))
print(ceil_to_int(-0.1))
print(trunc_int(-9223372036854775808.0))
print(round_int(9223372036854774784.0))
print(trunc_int(F32(-9223372036854775808.0)))
print(floor_int(F32(9223371487098961920.0)))
print(Int(F32(-7.9)))
print(Int(F32(-9223372036854775808.0)))
print(Int(F32(9223371487098961920.0)))
f_int = Int
print(f_int(F32(-7.9)))
print(f64_bits(0.1 + 0.2))
print(f64_bits(1.0e-300 * 1.0e-23))
""", "\n".join([
        "true", str(1 << 63), str(1 << 63), "0", "-inf", "inf", str(1 << 31), str(1 << 63),
        "false", "true", "false", "false", "false", "false", "true",
        "false", "true", "false", "false", "false", "false",
        "-3", "3", "-2", "-1", "0", str(MIN), str((1 << 63) - 1024), str(MIN),
        str((1 << 63) - (1 << 39)),
        "-7", str(MIN), str((1 << 63) - (1 << 39)), "-7",
        "4599075939470750516", "2",
    ]))

    h.case("abi", """
layout class Data
  a: Int
  b: I16
  c: U8
  d: Float
@noinline
choose(x: Data, y: Data, yes: Bool) -> Data
  if yes then x else y
@noinline
weighted(a: I8, b: I16, c: I32, d: I64, e: U8, f: U16, g: U32, h: U64, i: I8, j: I16, k: U32) -> Int
  Int(a) + Int(b) + Int(c) + Int(d) + Int(e) + Int(f) + Int(g) + Int(h) + Int(i) + Int(j) + Int(k)
@noinline
mix(a: Float, b: F32, c: F32, d: Float, e: F32, f: Float, g: Float, h: Float, i: F32, j: Float) -> Float
  a + Float(b) - Float(c) + d - Float(e) + f - g + h - Float(i) + j
n = len(arguments())
p = choose(Data(-9, I16(-256), U8(255), -1.25), Data(0, I16(0), U8(0), 0.0), n == 0)
print(p.a + Int(p.b) + Int(p.c))
print(p.d)
print(weighted(I8(-7 + n), I16(-15), I32(-10000), I64(3), U8(255), U16(60000), U32(2147483648), U64(1), I8(-7), I16(-15), U32(3000000000)))
print(mix(Float(n), F32(-1.0), F32(2.0), -3.0, F32(-4.0), 5.0, 6.0, -7.0, F32(8.0), -9.0))
""", "-10\n-1.25\n5147533863\n-27")

    h.case("closures", """
trait Measure
  score(self) -> Int
  twice(self) -> Int = self.score() * 2

class Pair
  a: Int
  b: I16
impl Measure for Pair
  score(self) -> Int = self.a + Int(self.b)

class Box[T]
  value: T
  apply(self, f: (T) -> Int) -> Int = f(self.value)
  replace(mut self, next: T) -> T
    old = self.value
    self.value = next
    old

type Tree
  Tip(p: Pair)
  Fork(a: Tree, b: Tree)

@noinline
visit(t: Tree, f: (Int) -> Int) -> Int
  match t
    Tip(p) if p.a < 0 => -f(p.twice())
    Tip(p) => f(p.twice())
    Fork(a, b) => visit(a, f) + visit(b, f)

make(n: Int) -> List[(Int) -> Int]
  mut jobs: List[(Int) -> Int] = []
  mut x = -5
  for i in 0..n
    p = Pair(i, I16(-3))
    outer = |base: Int| -> (Int) -> Int
      y = x + base
      |v: Int| v * (i + 1) + y + p.score()
    x += 10
    jobs = jobs + [outer(7)]
  jobs

fs = make(12)
tree = Fork(Tip(Pair(3, I16(-1))), Fork(Tip(Pair(-1, I16(-4))), Tip(Pair(8, I16(2)))))
mut box = Box(tree)
for f in fs
  print(box.apply(|t: Tree| visit(t, f)))
prior = box.replace(Tip(Pair(1, I16(0))))
print(visit(prior, fs[0]))
print(visit(box.value, fs[1]))
mut strs = Box("abc")
print(strs.replace("xyzzy"))
print(strs.apply(|s: String| len(s)))
""", "\n".join(str(33 + 45*i) for i in range(12)) + "\n33\n14\nabc\n5")

    h.case("cleanup", """
mut log = ""
mark(s: String) -> Unit
  log += s

take(k: Int, stop: Int) -> Result[Int, String]
  mark(number_text(k))
  if k == stop then Err("no") else Ok(k)

class Counter
  n: Int
  eval(mut self, stop: Int) -> Result[Int, String]
    defer mark("X")
    defer self.n += 100
    for i in 0..4
      defer mark("L")
      self.n += 1
      unsafe
        defer mark("B")
        if i == 0
          continue
        if i == 2
          break
        self.n += take(1, stop)? + take(2, stop)?
    v = match stop
      4 => take(4, stop)?
      _ => take(3, stop)?
    return Ok(self.n + v)
for stop in 0..5
  log = ""
  mut c = Counter(0)
  print(c.eval(stop))
  print(c.n)
  print(log)

descend(n: Int, stop: Int) -> Result[Int, String]
  defer mark(number_text(n))
  mut a = n
  f = |v: Int| v + a
  a += 1
  if n == 0
    return Ok(f(a))
  k = take(n, stop)?
  descend(k - 1, stop)
for stop in [0, 2]
  log = ""
  print(descend(4, stop))
  print(log)
""", """Ok(9)
106
BL12BLBL3X
Err(no)
102
BL1BLX
Err(no)
102
BL12BLX
Err(no)
106
BL12BLBL3X
Err(no)
106
BL12BLBL4X
Ok(1)
432101234
Err(no)
432234""")

    h.case("effects", """
extern "C" put(c: I32) -> I32 = "putchar"
mut count = 0
tick(n: Int) -> Int
  count += 1
  n
twice(n: Int) -> Int = n + n
discard(n: Int) -> Int = 12
run() -> Unit
  ignored = put(I32(65))
  a = tick(7)
  print(twice(tick(9)))
  print(discard(tick(8)))
  print(count)
  print(false and tick(0) == 0)
  print(true or tick(1) == 1)
  print(count)
  unit
run()
""", "A18\n12\n3\nfalse\ntrue\n3")

    h.case("loops", """
@noinline
stepper(xs: Array[Float], ys: Array[Float], start: Int, end: Int, step: Int) -> Float
  mut i = start
  mut total = 0.0
  while i < end
    v = xs[i]
    array_write(ys, i, v + 2.0)
    total += xs[i] + v
    if i == 0 and step < 0
      break
    i += step
  total

@noinline
fold(x: Int, stop: Int) -> Int
  mut p = x
  mut q = x + 1
  mut i = 0
  while i < 7
    i += 1
    if i == 2
      continue
    if i == stop
      return p * 10 + q
    if i > 5
      break
    p = p + q
    q = p - q
  p * 10 + q

@noinline
swap(n: Int, a: Int, b: Int) -> Int
  if n == 0 then a * 10 + b else swap(n - 1, b, a)
xs = Array([0.0, 1.0, 2.0, 3.0, 4.0])
alias = xs
print(stepper(xs, alias, 0, 5, 1))
print(stepper(xs, alias, 4, 5, -2))
print(stepper(xs, alias, -5, 0, 1))
for i in 0..len(xs)
  print(xs[i])
for t in 1..8
  print(fold(1, t))
print(swap(10001, 2, 7))
for i in 9223372036854775805..=9223372036854775807
  print(i)
print(9223372036854775806..=9223372036854775807)
mut j = 9223372036854775805
mut count = 0
while j < 9223372036854775807
  count += 1
  j += 1
print(count)
""", "30\n30\n62\n6\n5\n8\n7\n10\n12\n117\n31\n43\n74\n117\n117\n72\n"
         f"{MAX-2}\n{MAX-1}\n{MAX}\n[{MAX-1}, {MAX}]\n2")

    # The C runtime stores strings flat and uses lazy concat trees for lists.
    # Flatten a pre-mark list inside the scope, rewind, then read it again.
    h.case("ropes", """
import arena
from collections import maps
s = "ab" + byte_text(0) + "cd"
t = "ab" + byte_text(0) + "ce"
print(len(s))
print(s)
print(s[1:4])
print(s[-3] == byte_text(0))
print(s != t)
print(s < t)
print(s.hash() != t.hash())
mut m: maps.HashMap[String, Int] = maps.hash_map()
m = m.set(s, 1)
m = m.set(t, 2)
print(m.at("a" + s[1:]))
print(m.at(t))
lo = -9223372036854775808
hi = 9223372036854775807
print(len(s[5:2]))
print(s[lo:hi])
print(len(s[hi:lo]))
mut xs: List[Int] = []
mut text = ""
for i in 0..10000
  text = text + (if i % 2 == 0 then "a" else "b")
  xs = xs + [i]
print(len(text))
print(text[-5:])
print(text[5001])
print(text[0:9998] == text[2:])
for r in 0..3
  before = arena.tlab_live_bytes()
  mark = arena.tlab_mark()
  print(xs[lo:hi][-1])
  print(xs[9995:] == [9995, 9996, 9997, 9998, 9999])
  print(xs[-9999:4])
  print(xs[5:2])
  print(xs[hi:lo])
  arena.tlab_rewind(mark)
  print(before == arena.tlab_live_bytes())
print(xs[5000])
print(xs[-1])
""", "5\nab\0cd\nb\0c\ntrue\ntrue\ntrue\ntrue\n1\n2\n0\nab\0cd\n0\n10000\nbabab\nb\ntrue\n"
         + "9999\ntrue\n[1, 2, 3]\n[]\n[]\ntrue\n" * 3 + "5000\n9999")

def diagnostics(h):
    n = 1200
    h.reject("parens", "print(" + "("*n + "1" + ")"*n + ")", "nesting")
    h.reject("brackets", "print(" + "["*n + "1" + "]"*n + ")", "nesting")
    blocks = "".join("  "*i + "if true\n" for i in range(1, n+1))
    h.reject("blocks", "f() -> Int\n" + blocks + "  "*(n+1) + "return 1\n  0", "nesting")
    h.reject("pipe_chain", "f(x: Int) -> Int\n  x + 1\nprint(len(arguments())" + " |> f" * n + ")", "nesting")
    h.reject("unary_chain", "a = len(arguments())\nprint(" + "-" * n + "a)", "nesting")
    h.reject("add_chain", "a = len(arguments())\nprint(a" + " + a" * n + ")", "nesting")
    h.reject("member_chain", "class C\n  a: C\nc(x: C) -> C = x" + ".a" * n, "nesting")
    h.reject("lambda_chain", "f = " + "|x: Int| " * n + "1\nprint(0)", "nesting")
    h.reject("inline_if_chain", "a = len(arguments()) == 0\nprint(" + "if a then " * n + "1" + " else 0" * n + ")", "nesting")
    h.reject("fn_type_chain", "f(g: " + "() -> " * n + "Int) -> Int = 0\nprint(0)", "nesting")
    for i, bad in enumerate([b"\xff", b"\x80", b"\xc0\xaf", b"\xed\xa0\x80", b"\xf4\x90\x80\x80", b"\xe2\x82"]):
        h.reject(f"utf8_{i}", b'print("' + bad + b'")', "invalid UTF-8")
        h.reject(f"comment_{i}", b"print(2)\n// " + bad, "invalid UTF-8")
        # Plain-text diagnostic stderr must also remain valid UTF-8.
        p = run(COMPILER, "check", h.work / f"utf8_{i}.th", "", LIB, status=1)
        p.stderr.decode("utf-8")
        h.rejections += 1
    h.reject("nul", b'print("ab\0cd")', "NUL")
    h.reject("nul_comment", b"// \0\nprint(2)", "NUL")
    h.reject("nul_token", b"print(1)\0print(2)", "NUL")
    h.reject("triple", 'print("""no end', "unterminated string")
    # Only // comments are supported. A stray C-style opener must be diagnosed.
    h.reject("comment", "/* no end", "expected an expression")
    h.reject("huge", "print(" + "9"*12000 + ")", "integer literal exceeds")
    h.reject("cycle", "type A = B\ntype B = A", "cyclic type alias")
    (h.work / "other.th").write_text("import cycle_main\n", encoding="utf-8")
    h.reject("cycle_main", "import other", "import cycle")
    h.reject("polymorphic", "f[T](x: T) -> Int\n  f([x])\nprint(f(0))", "type contains itself")
    h.reject("fields", "class Box\n  x: Int\n  x: Int", "field is already")
    h.reject("variants", "type Tag\n  A(n: Int)\n  A(y: Int)", "variant A is already")
    h.reject("methods", "class Box\n  x: Int\n  get(self) = self.x\n  get(self) = self.x",
             "method Box.get is already")
    h.reject("layout", "layout class Node\n  child: Node", "layout field child")
    h.reject("array_slice", "print(Array([1.0, 2.0])[1:0])", "Array slicing")
    h.reject("guard", """
type Value
  A(v: Int)
  B()
f(x: Value) -> Int
  match x
    A(n) if n >= 0 => n
    B() => 0
print(f(A(-1)))
""", "non-exhaustive match")
    h.reject("mut_capture", """
f() -> Int
  mut v = 1
  g = |x: Int| -> Int
    v += x
    v
  g(2)
print(f())
""", "not a mut binding")
    h.reject("ownership", """
from memory.owned_buffer import unique_buffer, borrow_buffer
bad() -> () -> Int
  buf = unique_buffer(8)
  view = borrow_buffer(buf, 0, 1)
  reader() -> Int = view.length()
  reader
""", "cannot capture or pass a unique buffer or borrow")
    h.reject("resource", """
from memory.owned_buffer import with_buffer, OwnedBuffer
leak(buf: OwnedBuffer) -> () -> Int
  f = || buf.length()
  f
r = with_buffer(8, leak)
""", "scoped buffer escapes")
    print(f"PASS {h.rejections} diagnostic checks", flush=True)


def runtime_and_c_library(h):
    # 1. Pure numeric + foreign-memory llvm-library with /, %, fixed shifts,
    #    checked casts (Int(U64), Int(F32), trunc_to_int), SIMD lane extract,
    #    c_load_u8, and c_call_indirect_i64 must link standalone WITHOUT
    #    thea_llvm_runtime.c.
    lib_src = """export extern "C" f_math
f_math(a: Int, b: Int, x: U32, s: Int, v: Float, f: F32, u: U64, p: U64, fp: U64) -> Int
  q = a / b
  r = a % b
  w = Int(x << s)
  t = trunc_to_int(v)
  fi = Int(f)
  ui = Int(u)
  sv = f32x4_splat(f)
  sl = trunc_to_int(f32x4_extract(sv, 1))
  unsafe
    b0 = Int(c_load_u8(p, 0))
    cr = c_call_indirect_i64(fp, "i", b0)
    q + r + w + t + fi + ui + sl + cr
"""
    lib_th = h.work / "freestanding.th"
    lib_ll = h.work / "freestanding.ll"
    lib_c = h.work / "freestanding_main.c"
    lib_exe = h.work / "freestanding_exe"
    lib_th.write_text(lib_src, encoding="utf-8")
    run(COMPILER, "llvm-library", lib_th, lib_ll, LIB, mac.HOST_TRIPLE, "speed")
    h.modules += 1
    lib_c.write_text(
        '#include <stdio.h>\n#include <stdint.h>\n'
        'extern int64_t f_math(int64_t, int64_t, uint32_t, int64_t, double, float, uint64_t, uint64_t, uint64_t);\n'
        'static int64_t add10(int64_t x) { return x + 10; }\n'
        'int main(void) {\n'
        '  uint8_t byte_val = 5;\n'
        '  int64_t r = f_math(20, 6, 3u, 2, -4.75, -7.9f, 100ull, (uint64_t)(uintptr_t)&byte_val, (uint64_t)(uintptr_t)&add10);\n'
        '  printf("%lld\\n", (long long)r);\n'
        '  return 0;\n'
        '}\n',
        encoding="utf-8",
    )
    run(CLANG, "-O2", "-Wno-override-module", lib_ll, lib_c, "-o", lib_exe)
    p = run(lib_exe)
    expect("freestanding_c_lib stdout", p.stdout, b"114\n")
    h.runs += 1
    print("PASS freestanding_c_lib (standalone C link without runtime)", flush=True)

    # 2. Direct C11 runtime ASan+UBSan stress for ThreadPool extreme ranges
    #    (signed overflow UB regression) and thea_ll_array_eq float/SIMD NaN/-0.0.
    rt_c = h.work / "rt_ubsan_harness.c"
    rt_exe = h.work / "rt_ubsan_harness"
    rt_c.write_text(r'''
#include <assert.h>
#include <limits.h>
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

typedef struct {
  int64_t length;
  void *data;
  int32_t elem_kind;
  int32_t elem_size;
} TheaLlvmArray;

extern void *thea_ll_pool_create(int64_t threads);
extern void thea_ll_pool_destroy(void *pool_ptr);
extern void thea_ll_pool_parallel_for(void *pool_ptr, int64_t start, int64_t end, int64_t chunk,
                                      void (*fn)(int64_t, int64_t, void *), void *ctx);
extern int64_t thea_ll_pool_reduce_i64(void *pool_ptr, int64_t start, int64_t end, int64_t chunk,
                                       int64_t (*fn)(int64_t, int64_t, void *), void *ctx);
extern double thea_ll_pool_reduce_f64(void *pool_ptr, int64_t start, int64_t end, int64_t chunk,
                                      double (*fn)(int64_t, int64_t, void *), void *ctx);
extern uint64_t thea_ll_pool_reduce_u64_xor(void *pool_ptr, int64_t start, int64_t end, int64_t chunk,
                                            uint64_t (*fn)(int64_t, int64_t, void *), void *ctx);
extern TheaLlvmArray *thea_ll_array_alloc(int64_t length, int32_t elem_kind, int32_t elem_size);
extern int32_t thea_ll_array_eq(const TheaLlvmArray *a, const TheaLlvmArray *b);

static void noop_for(int64_t s, int64_t e, void *ctx) {
  (void)s; (void)e;
  int64_t *c = (int64_t *)ctx;
  __atomic_fetch_add(c, 1, __ATOMIC_RELAXED);
}
static int64_t count_chunks_i64(int64_t s, int64_t e, void *ctx) {
  (void)ctx;
  return e > s ? 1 : -1000;
}
static double count_chunks_f64(int64_t s, int64_t e, void *ctx) {
  (void)ctx;
  return e > s ? 1.0 : -1000.0;
}
static uint64_t xor_chunks(int64_t s, int64_t e, void *ctx) {
  (void)ctx;
  return (uint64_t)s ^ (uint64_t)e;
}

int main(void) {
  void *pool = thea_ll_pool_create(2);
  int64_t visits = 0;
  /* Wide negative-to-INT64_MAX spans that previously triggered signed overflow UB */
  thea_ll_pool_parallel_for(pool, -10, INT64_MAX, INT64_MAX, noop_for, &visits);
  assert(visits == 2);
  int64_t c1 = thea_ll_pool_reduce_i64(pool, -10, INT64_MAX, INT64_MAX, count_chunks_i64, NULL);
  assert(c1 == 2);
  int64_t c2 = thea_ll_pool_reduce_i64(pool, INT64_MIN, INT64_MAX, 0, count_chunks_i64, NULL);
  assert(c2 == 256);
  double cf = thea_ll_pool_reduce_f64(pool, INT64_MIN, INT64_MAX, 0, count_chunks_f64, NULL);
  assert(cf == 256.0);
  uint64_t cx = thea_ll_pool_reduce_u64_xor(pool, -10, INT64_MAX, INT64_MAX, xor_chunks, NULL);
  assert(cx == ((uint64_t)(int64_t)-10 ^ (uint64_t)INT64_MAX));
  /* Negative chunk including INT64_MIN (must auto-chunk without negation UB) and empty ranges */
  int64_t cmin = thea_ll_pool_reduce_i64(pool, INT64_MIN, INT64_MAX, INT64_MIN, count_chunks_i64, NULL);
  assert(cmin == 256);
  int64_t cneg = thea_ll_pool_reduce_i64(pool, 0, 1000, -7, count_chunks_i64, NULL);
  assert(cneg == 250);
  int64_t visits_empty = 0;
  thea_ll_pool_parallel_for(pool, 10, 5, 1, noop_for, &visits_empty);
  thea_ll_pool_parallel_for(pool, 5, 5, 0, noop_for, &visits_empty);
  assert(visits_empty == 0);
  assert(thea_ll_pool_reduce_i64(pool, 10, 5, 1, count_chunks_i64, NULL) == 0);
  assert(thea_ll_pool_reduce_f64(pool, 10, 5, 1, count_chunks_f64, NULL) == 0.0);
  assert(thea_ll_pool_reduce_u64_xor(pool, 10, 5, 1, xor_chunks, NULL) == 0u);
  thea_ll_pool_destroy(pool);

  /* thea_ll_array_eq: NaN != NaN on self-alias and float SIMD kinds, -0.0 == +0.0 */
  double dnan = nan("");
  float fnan = nanf("");
  TheaLlvmArray *af64 = thea_ll_array_alloc(2, 0, 8);
  ((double *)af64->data)[0] = 1.0; ((double *)af64->data)[1] = dnan;
  assert(thea_ll_array_eq(af64, af64) == 0);

  TheaLlvmArray *af32 = thea_ll_array_alloc(2, 1, 4);
  ((float *)af32->data)[0] = 1.0f; ((float *)af32->data)[1] = fnan;
  assert(thea_ll_array_eq(af32, af32) == 0);

  /* F32X4 (kind 13), F32X8 (kind 14), F64X4 (kind 15) */
  TheaLlvmArray *v4n = thea_ll_array_alloc(1, 13, 16);
  for (int i = 0; i < 4; ++i) ((float *)v4n->data)[i] = (i == 2) ? fnan : 0.0f;
  assert(thea_ll_array_eq(v4n, v4n) == 0);

  TheaLlvmArray *v4neg = thea_ll_array_alloc(1, 13, 16);
  TheaLlvmArray *v4pos = thea_ll_array_alloc(1, 13, 16);
  for (int i = 0; i < 4; ++i) { ((float *)v4neg->data)[i] = -0.0f; ((float *)v4pos->data)[i] = 0.0f; }
  assert(thea_ll_array_eq(v4neg, v4pos) == 1);

  TheaLlvmArray *v8n = thea_ll_array_alloc(1, 14, 32);
  for (int i = 0; i < 8; ++i) ((float *)v8n->data)[i] = (i == 7) ? fnan : 1.0f;
  assert(thea_ll_array_eq(v8n, v8n) == 0);

  TheaLlvmArray *d4n = thea_ll_array_alloc(1, 15, 32);
  for (int i = 0; i < 4; ++i) ((double *)d4n->data)[i] = (i == 3) ? dnan : 1.0;
  assert(thea_ll_array_eq(d4n, d4n) == 0);

  TheaLlvmArray *d4neg = thea_ll_array_alloc(1, 15, 32);
  TheaLlvmArray *d4pos = thea_ll_array_alloc(1, 15, 32);
  for (int i = 0; i < 4; ++i) { ((double *)d4neg->data)[i] = -0.0; ((double *)d4pos->data)[i] = 0.0; }
  assert(thea_ll_array_eq(d4neg, d4pos) == 1);

  printf("RT_UBSAN_OK\n");
  return 0;
}
''', encoding="utf-8")
    run(CLANG, "-std=c11", "-O1", "-g", "-Wall", "-Wextra", "-Werror", *SAN,
        rt_c, *h.instrumented, *mac.MAC_LIBS, "-o", rt_exe)
    p = run(rt_exe)
    expect("rt_ubsan_harness stdout", p.stdout, b"RT_UBSAN_OK\n")
    h.runs += 1
    print("PASS rt_ubsan_harness (ThreadPool extreme spans + float/SIMD array_eq under ASan+UBSan)", flush=True)


def main():
    with tempfile.TemporaryDirectory(dir=mac.MAC_BUILD, prefix="differential-") as tmp:
        h = Matrix(Path(tmp))
        diagnostics(h)
        integers(h)
        workloads(h)
        traps(h)
        runtime_and_c_library(h)
        print(f"DIFFERENTIAL_OK {h.modules} verified IR modules, {h.runs} executions, {h.rejections} diagnostics")


if __name__ == "__main__":
    main()
