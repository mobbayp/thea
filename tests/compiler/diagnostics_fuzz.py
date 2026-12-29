#!/usr/bin/env python3
"""Compiler Diagnostics & Fuzz Suite.

Build with tools/build_macos.py first. Pass a suite name to replay one group.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
import build_macos as mac

CLANG = mac.find_clang()
OPT = Path(CLANG).with_name("opt")
COMPILER = mac.MAC_BUILD / "thea-compiler"
FAST = mac.MAC_BUILD / "thea-fast-m6"
DRIVER = (mac.MAC_BUILD / "thea",)
LIB = ROOT / "library"
OBJECTS = [mac.OBJ_DIR / (name + ".o") for name, _, _ in mac.LLVM_RUNTIME_SOURCES]


def run(*cmd, status=0):
    p = subprocess.run(cmd, cwd=ROOT, capture_output=True, timeout=90)
    if p.returncode != status:
        raise AssertionError(
            f"{' '.join(map(str, cmd))} exited {p.returncode}, expected {status}\n"
            f"{p.stdout[:500]!r}\n{p.stderr[:1500]!r}"
        )
    return p


def emit(path, opt):
    ll = path.with_suffix(".ll")
    run(COMPILER, "llvm", path, ll, LIB, mac.HOST_TRIPLE, opt, "none")
    run(OPT, "-passes=verify", "-disable-output", ll)
    return ll


class Harness:
    def __init__(self, work):
        self.work = work
        self.count = 0

    def source(self, name, text):
        path = self.work / (name + ".th")
        path.write_text(text.strip() + "\n", encoding="utf-8")
        return path

    def case(self, name, text, expected=None, *, trap=None, min_ir=0):
        path = self.source(name, text)
        for mode in ("-O0", "-O3", "JIT"):
            if mode == "JIT":
                cmd = (FAST, "-O3", "--compiler", COMPILER, "--library", LIB, path)
            else:
                ll = emit(path, "none" if mode == "-O0" else "speed")
                assert ll.stat().st_size >= min_ir, (name, ll.stat().st_size)
                exe = path.with_suffix("")
                run(CLANG, mode, "-mcpu=native", *mac.LLVM_STRICT_FP_FLAGS, ll, *OBJECTS,
                    *mac.MAC_STACK_FLAGS, *mac.MAC_LIBS, "-o", exe)
                cmd = (exe,)
            p = run(*cmd, status=1 if trap else 0)
            if trap:
                assert not p.stdout and trap.encode() in p.stderr, (name, mode, p.stdout, p.stderr)
            else:
                want = (str(expected) + "\n").encode()
                assert not p.stderr and p.stdout == want, (name, mode, p.stdout[:500], p.stderr, want[:500])
        self.count += 1

    def reject(self, name, text, reason):
        path = self.source(name, text)
        errors = json.loads(run(COMPILER, "--diagnostics=json", "check", path, "", LIB, status=1).stdout)
        assert any(reason in d["message"] for d in errors), (name, errors)


def arithmetic(h):
    rng = random.Random(0xA576)
    for i, n in enumerate((-130, -65, -64, -1, 0, 1, 7, 31, 32, 62, 63, 64, 65, 127, 128, 1025)):
        x = rng.randrange(-10000000, 10000000)
        y = rng.randrange(1, 80)
        # Thea masks Int shift counts to six bits. Python sign-extends right shifts.
        bits = ((x << (n & 63)) ^ ((x * y) >> (n & 63))) & ((1 << 64) - 1)
        want = bits if bits < (1 << 63) else bits - (1 << 64)
        h.case(f"shift_{i}", f"""
@noinline
mix(x: Int, y: Int, n: Int) -> Int
  mut a = x
  a <<= n
  a ^= (x * y) >> n
  a
print(mix({x}, {y}, {n} + len(arguments())))
""", want)

    # Exercise loop-carried values, short circuiting, captures and unboxed
    # struct returns together. Compute the reference without using LLVM.
    for i in range(8):
        seed = rng.randrange(1, 10000)
        mul = rng.randrange(3, 97, 2)
        shift = rng.randrange(1, 15)
        step = rng.randrange(2, 9)
        stop = rng.randrange(32, 257)
        x, total = seed, 0
        for j in range(stop):
            if j % step == 0:
                continue
            x = ((x * mul + j) ^ (x >> shift)) & 65535
            if x & 3 == 1 and j > 3:
                total -= x
            else:
                total += x
        h.case(f"control_{i}", f"""
layout class State
  x: Int
  total: Int
@noinline
fold_until(s: State, limit: Int, factor: Int) -> State
  mix = |x: Int, j: Int| ((x * factor + j) ^ (x >> {shift})) & 65535
  mut cur = s
  for j in 0..512
    if j >= limit
      break
    if j % {step} == 0
      continue
    cur.x = mix(cur.x, j)
    if (cur.x & 3) == 1 and j > 3
      cur.total -= cur.x
    else
      cur.total += cur.x
  cur
out = fold_until(State({seed}, 0), {stop} + len(arguments()), {mul})
print(out.x)
print(out.total)
""", f"{x}\n{total}")

    for w in (8, 16, 32, 64):
        low = -(1 << (w - 1))
        h.case(f"width_{w}", f"""
n = {w - 1} + len(arguments())
print(Int((~U{w}(0)) >> n))
print(Int(I{w}(-2) >> n))
print(Int(I{w}(1) << n))
print(Int((~U{w}(0)) + U{w}(1)))
print(Int(I{w}({low}) % I{w}(-1)))
""", f"1\n-1\n{low}\n0\n0")

    h.case("wrap", """
x = 9223372036854775807 - len(arguments())
print(wrapping_add(x, 1))
print(wrapping_sub(-x, 2))
print(wrapping_mul(x, 2))
print((-x - 1) % -1)
print(-91 / 6)
print(-91 % 6)
print(2 ** 63)
""", "-9223372036854775808\n9223372036854775807\n-2\n0\n-15\n-1\n-9223372036854775808")
    for i, expr in enumerate(("x + 1", "-x - 2", "x * 2", "-(-x - 1)")):
        h.case(f"overflow_{i}", f"x = 9223372036854775807 - len(arguments())\nprint({expr})",
               trap="Int overflow")
    h.case("constant_overflow", "print(9223372036854775807 + 1)", trap="Int overflow")
    h.case("unused_overflow", """
f(x: Int)
  y = x + 1
  unit
f(9223372036854775807 - len(arguments()))
print(1)
""", trap="Int overflow")
    h.case("shift_wide", "print(U8(1) << (8 + len(arguments())))", trap="shift count")
    h.case("shift_negative", "print(I32(1) >> (-1 + len(arguments())))", trap="shift count")


def runtime(h):
    shapes = [(0, 0, 0), (1, 0, 5), (0, 5, 7), (5, 7, 0), (13, 19, 17),
              (17, 33, 19), (8, 8, 8), (1, 1, 1), (3, 5, 1)]
    for m, k, n in shapes:
        # Check each row-major element against an independent integer product.
        values = [sum(((i * k + t) % 7 - 3) * ((t * n + j) % 5 - 2) for t in range(k))
                  for i in range(m) for j in range(n)]
        h.case(f"mm_{m}_{k}_{n}", f"""
m = {m}
k = {k}
n = {n}
a = array_filled(m * k, 0.0)
b = array_filled(k * n, 0.0)
for i in 0..len(a)
  array_write(a, i, Float(i % 7 - 3))
for j in 0..len(b)
  array_write(b, j, Float(j % 5 - 2))
c = array_matmul(a, m, k, b, n)
print(len(c))
for z in 0..len(c)
  print(c[z])
""", "\n".join(map(str, [m * n, *values])))

    h.case("closure", """
make(scale: Int) -> (Int) -> Int
  offset = scale + 1
  |x: Int| x * scale + offset
f = make(3)
g = make(-2)
print(g(f(10)))
""", -69)

    h.case("struct", """
layout class Point
  x: Int
  y: Float
  b: U8
@noinline
pick(p: Point, q: Point, flag: Bool) -> Point
  if flag then p else q
a = Point(-7, 4.5, U8(245))
b = Point(11, -1.25, U8(1))
p = pick(a, b, len(arguments()) == 0)
print(p.x + trunc_int(p.y * 10.0) + Int(p.b))
""", 283)

    h.case("rec", """
@noinline
down(n: Int) -> Int
  if n <= 0 then 0 else (n % 3) + down(n - 1)
print(down(12000))
""", 12000)

    h.case("concat", """
mut text = ""
for i in 0..1025
  text = "" + text + (if i % 2 == 0 then "λ" else "") + ""
print(len(text))
print(text[-4:])
print(len(text[5:3]))
""", "1026\nλλ\n0")

    h.case("empty", """
s = "" + ""
print(len(s))
print(len(s[-100:20]))
print(s == "")
""", "0\n0\ntrue")

    h.case("slices", """
xs = [1,2,3] + [4,5,6]
print(xs[-5:-1])
print(xs[-20:100][-1])
print(len(xs[4:1]))
print("abc"[-1])
print(byte_at("abc", -3))
""", "[2, 3, 4, 5]\n6\n0\nc\n97")

    h.case("array", """
xs = Array([1.0,2.0,3.0,4.0])
print(trunc_int(xs[-1]))
print(trunc_int(xs[-4]))
ys = Array([U8(10),U8(20)])
print(Int(ys[-1]))
""", "4\n1\n20")

    h.case("large_list", """
mut xs: List[Int] = []
for i in 0..2500
  xs = xs + [i]
print(xs[-3:])
print(xs[14:17] == [14,15,16])
""", "[2497, 2498, 2499]\ntrue")

    h.case("tlab", """
type Node
  Leaf(a: Int, b: Int, text: String)
worker(start: Int, end: Int) -> Unit
  mut i = start
  while i < end
    n = Leaf(i, i * 3 + 1, "abc")
    match n
      Leaf(a,b,t)
        if a != i or b != i * 3 + 1 or t != "abc"
          abort("bad node")
    i += 1
pool = thread_pool_create(8)
heap_alloc_count_reset()
parallel_for(pool, 0, 80000, 1000, worker)
count = heap_alloc_count()
thread_pool_destroy(pool)
print(count)
""", 80000)

    # The language explicitly rejects packed Array slices. Do not treat a
    # parser failure or a runtime trap as a successful bounds check.
    h.reject("array_slice", "xs = Array([1.0, 2.0])\nys = xs[1:-1]", "Array slicing")
    for i, expr in enumerate(("[1,2,3][-4 + len(arguments())]", "Array([U8(1), U8(2)])[-3 + len(arguments())]",
                              '"x"[-2 + len(arguments())]')):
        h.case(f"bounds_{i}", f"print({expr})", trap="out of bounds")
    h.case("big_pipe", "\n".join(f'print(len("a{i:04d}{"X" * 900}"))' for i in range(1100)),
           "\n".join(["905"] * 1100), min_ir=1_048_577)


def language(h):
    index_types = """
mut trace = ""
tag(s: String, i: Int) -> Int
  trace = trace + s
  i
class Cell
  v: Int

  bump(mut self, by: Int) -> Int
    defer self.v += 1
    old = self.v
    self.v += by
    return old

class Nest[T]
  data: List[T]

impl[T] Index for Nest[T]
  index(self, i: Int) -> T
    trace = trace + "g"
    self.data[i]

impl[T] IndexMut for Nest[T]
  index_set(mut self, i: Int, val: T)
    trace = trace + "s"
    self.data[i] = val
"""

    h.case("idx2", index_types + """
mut box = Nest([Nest([Cell(10)])])
prior = box[tag("a", 0)][tag("b", 0)].bump(tag("c", 5))
print(trace)
print(prior)
print(box.data[0].data[0].v)
""", "agbgcss\n10\n16")

    h.case("idx3", index_types + """
mut box = Nest([Nest([Nest([Cell(10)])])])
prior = box[tag("a", 0)][tag("b", 0)][tag("c", 0)].bump(tag("d", 5))
print(trace)
print(prior)
print(box.data[0].data[0].data[0].v)
""", "agbgcgdsss\n10\n16")

    h.case("idxcomp", index_types + """
mut box = Nest([Nest([Nest([Cell(10)])])])
box[tag("a", 0)][tag("b", 0)][tag("c", 0)].v += tag("d", 3)
box[tag("e", 0)][tag("f", 0)][tag("h", 0)].v *= tag("i", 2)
box[tag("j", 0)][tag("k", 0)][tag("l", 0)].v ^= tag("m", 5)
print(trace)
print(box.data[0].data[0].data[0].v)
""", "agbgcgdsssegfghgisssjgkglgmsss\n31")

    h.case("idxlist", index_types + """
mut box = [[[Cell(10)]]]
prior = box[tag("a", 0)][tag("b", 0)][tag("c", 0)].bump(tag("d", 5))
print(trace)
print(prior)
print(box[0][0][0].v)
""", "abcd\n10\n16")

    h.case("idxmix", index_types + """
class Row
  col: Nest[Cell]
  change(mut self)
    self.col[tag("q", 0)].bump(tag("r", 5))
class Table
  rows: Nest[Row]
  change(mut self)
    self.rows[tag("a", 0)].change()
mut tbl = Table(Nest([Row(Nest([Cell(10)]))]))
tbl.change()
print(trace)
print(tbl.rows.data[0].col.data[0].v)
""", "agqgrss\n16")

    h.case("layoutops", """
layout class Item
  n: Int
impl Add for Item
  no_alloc add(self, o: Item) -> Item = Item(self.n + o.n)
impl Sub for Item
  no_alloc sub(self, o: Item) -> Item = Item(self.n - o.n)
impl Mul for Item
  no_alloc mul(self, o: Item) -> Item = Item(self.n * o.n)
impl Neg for Item
  no_alloc neg(self) -> Item = Item(-self.n)
impl Eq for Item
  no_alloc eq(self, o: Item) -> Bool = self.n == o.n
impl Ord for Item
  no_alloc cmp(self, o: Item) -> Int = self.n - o.n
impl Index for Item
  no_alloc index(self, i: Int) -> Int = self.n + i
impl IndexMut for Item
  no_alloc index_set(mut self, i: Int, x: Int)
    self.n = x - i
no_alloc calc(a: Item, b: Item) -> Int
  mut c = -(a + b) * b - a
  c[1] += 7
  if c < a and a > b and a != b and c == Item(-12) then c[0] else 0
print(calc(Item(5), Item(2)))
""", -12)

    h.reject("noalloc_print", """
layout class Item
  n: Int
impl Add for Item
  no_alloc add(self, o: Item) -> Item
    print(self.n)
    Item(self.n + o.n)
print((Item(1) + Item(2)).n)
""", "cannot call allocating")

    h.case("genops", """
class Item[T]
  tag: T
  n: Int
impl[T] Add for Item[T]
  add(self, o: Item[T]) -> Item[T] = Item(self.tag, self.n + o.n)
impl[T] Sub for Item[T]
  sub(self, o: Item[T]) -> Item[T] = Item(self.tag, self.n - o.n)
impl[T] Mul for Item[T]
  mul(self, o: Item[T]) -> Item[T] = Item(self.tag, self.n * o.n)
impl[T] Neg for Item[T]
  neg(self) -> Item[T] = Item(self.tag, -self.n)
impl[T] Eq for Item[T]
  eq(self, o: Item[T]) -> Bool = self.n == o.n
impl[T] Ord for Item[T]
  cmp(self, o: Item[T]) -> Int = self.n - o.n
impl[T] Index for Item[T]
  index(self, i: Int) -> Int = self.n + i
impl[T] IndexMut for Item[T]
  index_set(mut self, i: Int, x: Int)
    self.n = x - i
calc[T](a: Item[T], b: Item[T]) -> Int
  mut c = -(a + b) * b - a
  c[1] += 7
  if c < a and a > b and a != b and c == Item("x", -12) then c[0] else 0
print(calc(Item("x", 5), Item("x", 2)))
""", -12)

    h.case("match_expr", """
mut steps = 0
step() -> Optional[Int]
  steps += 1
  if steps <= 5 then Some(steps) else None()
twice(x: Int) -> Int = x * 2
choose(x: Int) -> Int
  return match x { 1 => 50, _ => twice(match x { 3 => 33, _ => x }) }
mut acc = 0
while let Some(v) = match step() { Some(x) => Some(x), _ => None() }
  if let Some(y) = match v { 2 | 4 => None(), _ => Some(v) }
    acc += choose(y)
print(acc)
print(steps)
""", "126\n6")

    h.case("defer", """
mut trace = ""
log(s: String)
  trace = trace + s
class Meter
  n: Int
  run(mut self, stop: Int) -> Int
    defer log("X")
    defer self.n += 100
    for i in 0..3
      defer log("A")
      for j in 0..3
        defer log("B")
        unsafe
          defer log("U")
          if j == 0
            continue
          self.n += 1
          if i == stop
            return self.n
          break
    self.n
mut m = Meter(0)
print(m.run(1))
print(m.n)
print(trace)
trace = ""
print(m.run(5))
print(m.n)
print(trace)
""", "2\n102\nUBUBAUBUBAX\n105\n205\nUBUBAUBUBAUBUBAX")

    h.case("defer_unsafe", """
mut trace = ""
log(s: String)
  trace = trace + s
class Gate
  n: Int
  pull(mut self, flag: Bool) -> Int
    defer log("Q")
    defer self.n += 5
    return unsafe
      defer log("U")
      if flag
        self.n += 1
        return self.n
      self.n + 2
mut g = Gate(3)
print(g.pull(true))
print(g.n)
print(g.pull(false))
print(g.n)
print(trace)
""", "4\n9\n11\n14\nUQUQ")

    h.case("fold_max", """
mut acc = 0
for i in 9223372036854775804..=9223372036854775807
  acc += 1
print(acc)
""", 4)

    h.case("structural", """
class Pair
  a: Int
  b: Int

type Tree
  Node(value: Int, rest: Tree)
  End()

print([Pair(1, 2),Pair(3, 4)])
print([Node(7, End())])
print([true, false])
print([[U8(8)], [U8(224)]])
print([I8(-3), I8(2)])
print([~U64(0)])
print([1.25, 0.0])
print(["a", "b"])
print([Some(4), None()])
""", "[Pair(1, 2), Pair(3, 4)]\n[Node(7, End())]\n[true, false]\n[[8], [224]]\n[-3, 2]\n[18446744073709551615]\n[1.25, 0]\n[a, b]\n[Some(4), None()]")

    h.reject("immutable", index_types + """
box = Nest([Cell(3)])
box[tag("a", 0)].bump(5)
""", "immutable")
    h.reject("temporary", index_types + """
Nest([Cell(3)])[tag("a", 0)].bump(5)
""", "temporary expression")


def visibility(h):
    # Exercise the validator's fast path in a module with no opaque types.
    h.source("plain", """
public
class Exposed
  label: Int
  private key: Int
  read(self) -> Int = self.key
exposed() -> Exposed = Exposed(18, 37)
""")
    prefix = "from plain import exposed\n"
    h.case("public_field", prefix + "print(exposed().label)\nprint(exposed().with(label=20).read())", "18\n37")
    for i, expr in enumerate(["apply(f, value) = f(value)\napply(print, exposed())",
                              'print({"foo": exposed()})', "print((exposed(), 3))",
                              "print(Some(exposed()))", "print(exposed() == exposed())"]):
        h.reject(f"plain_{i}", prefix + expr, "class 'Exposed' has private fields")

    h.source("leaf", """
private
secret() -> Int = 37

public
opaque class Vault
  n: Int
  read(self) -> Int = self.n
  private hide(self) -> Int = self.n

opaque type Key
  KeyOf(n: Int)

class Visible
  private n: Int
  read(self) -> Int = self.n
  private hide(self) -> Int = self.n

make() -> Vault = Vault(secret())
key() -> Key = KeyOf(secret())
make_visible() -> Visible = Visible(secret())
""")
    names = "Vault, Key, Visible, make, key, make_visible"
    h.source("facade", "public from leaf import " + names)
    h.source("outer", "public from facade import " + names)
    h.case("access", """
import outer
print(outer.make().read())
print(outer.make_visible().read())
print({"key": 4})
print({7})
""", "37\n37\n{key: 4}\n{7}")
    cases = [
        ("x = Vault(0)", "opaque type"),
        ("x = make().n", "opaque type"),
        ("x = make().with(n=0)", "opaque type"),
        ("x = make().hide", "private method"),
        ("x = Visible(0)", "private fields"),
        ("x = make_visible().n", "private field"),
        ("x = make_visible().hide()", "private method"),
        ("x = make_visible().with(n=1)", "private field"),
        ("x = match make_visible() { Visible(n) => n }", "private fields"),
        ("print([make()])", "opaque type"),
        ("print(key())", "opaque type"),
        ("x = key() == key()", "opaque type"),
        ("print(make_visible())", "private fields"),
        ("p = print\np([make_visible()])", "private fields"),
        ("x = make_visible() == make_visible()", "private fields"),
    ]
    for module in ("leaf", "outer"):
        for i, (expr, reason) in enumerate(cases):
            h.reject(f"privacy_{module}_{i}", f"from {module} import {names}\n{expr}", reason)
        for symbol in ("secret", "KeyOf"):
            h.reject(f"hidden_{module}_{symbol}", f"import {module}\nx = {module}.{symbol}", "undefined name")


def diagnostics(h):
    # All three operations must handle the *same* path. A path rewritten
    # into a missing module also yields valid JSON, so verify the contents.
    path = h.work / 'λ "quotes" \\ snow☃\t.th'
    target = h.work / "dx.ll"
    launcher = ROOT / "bin/thea"
    native = (COMPILER, "--diagnostics=json")
    for snippet in ['x = "unfinished', 'if )', 'x = match 1 { 1 => }', 'x = "\\q"', 'x = "☃" + )']:
        path.write_text(snippet + "\n", encoding="utf-8")
        for cmd in [
            (*DRIVER, "check", "--json", path),
            (*DRIVER, "check", path, "--diagnostics=json"),
            (*DRIVER, "outline", "--json", path),
            (*DRIVER, "compile", "--diagnostics=json", path, target),
            (launcher, "check", "--json", path),
            (launcher, "outline", path, "--json"),
            (launcher, "compile", path, target, "--diagnostics=json"),
            (*native, "llvm", path, target, LIB, mac.HOST_TRIPLE, "speed"),
        ]:
            error = json.loads(run(*cmd, status=1).stdout)[0]
            assert error["file"] == str(path) and error["source_line"] == snippet, error
            assert error["severity"] == "error" and error["line"] == 1 and error["message"], error

    path.write_text('public extern "C" square(x: Int) -> Int = x * x\n', encoding="utf-8")
    assert json.loads(run(*DRIVER, "check", path, "--json").stdout) == []
    assert json.loads(run(launcher, "check", path, "--json").stdout) == []
    assert json.loads(run(launcher, "compile", "--diagnostics=json", path, target).stdout) == []
    for cmd in [(*DRIVER, "outline", path, "--json"), (launcher, "outline", "--json", path), (*native, "outline", path)]:
        outline = json.loads(run(*cmd).stdout)
        assert outline["file"] == str(path) and outline["functions"][0]["name"] == "square"
    assert json.loads(run(*DRIVER, "compile", "--diagnostics=json", "--c-library", path, target).stdout) == []
    assert target.stat().st_size and target.with_suffix(".h").stat().st_size
    obj = target.with_suffix(".o")
    assert json.loads(run(*DRIVER, "compile", "--diagnostics=json", "--c-library", path, obj).stdout) == []
    host = h.work / "caller.c"
    host.write_text('#include "dx.h"\nint main(void) { return square(9) != 81; }\n', encoding="utf-8")
    run(CLANG, host, obj, "-o", host.with_suffix(""))
    run(host.with_suffix(""))
    cache = h.work / "cache"
    cache.mkdir()
    compile_args = ("--trace", "llvm", path, target, LIB, mac.HOST_TRIPLE, "speed", "none", "", cache, "v1")
    assert json.loads(run(*native, *compile_args).stdout) == []
    assert b"[compiler.cache] hit" in run(COMPILER, *compile_args).stdout
    target.unlink()
    assert json.loads(run(*native, *compile_args).stdout) == [] and target.stat().st_size
    bad_target = h.work / "missing" / 'out"λ.ll'
    error = json.loads(run(*native, "llvm", path, bad_target, LIB, mac.HOST_TRIPLE, "speed", status=1).stdout)[0]
    assert error["code"] == "TH400" and error["file"] == str(bad_target), error
    path.write_text("print(42)\n", encoding="utf-8")
    assert run(*DRIVER, "run", "--diagnostics=json", path).stdout == b"42\n"
    path.unlink()
    missing = json.loads(run(*DRIVER, "check", "--json", path, status=1).stdout)[0]
    assert missing["code"] == "TH101" and str(path) in missing["message"], missing

    rng = random.Random(312)
    tokens = ['match', '{', '}', '=>', '1', '()', '\\', '->', 'if let', 'x', '=', '\x10', '⇨', '\x00',
              '  ', '\n', '"', '.', 'type', 'class', '[', ']', ')', 'while', 'unsafe', 'defer', 'private',
              'impl', 'mut', '(', ',', ':', 'return', '?', '*', 'operator', 'f"']
    inputs = [b'x = "\xff" + nope', b'print("a\x01\tb", missing)', 'print(λ)'.encode(),
              b"f() -> Int\n  unsafe { 42 }\nprint(f())"]
    for _ in range(64):
        inputs.append(" ".join(rng.choices(tokens, k=rng.randint(1, 45))).encode())
    for data in inputs:
        path.write_bytes(data + b"\n")
        for op in [("check", path, "", LIB), ("outline-json", path),
                   ("llvm", path, target, LIB, mac.HOST_TRIPLE, "speed")]:
            p = subprocess.run([*native, *op], cwd=ROOT, capture_output=True, timeout=10)
            try:
                result = json.loads(p.stdout)
            except ValueError as exc:
                raise AssertionError((op, data, p.returncode, p.stdout, p.stderr)) from exc
            if p.returncode == 0:
                assert result == [] or (op[0] == "outline-json" and result["file"] == str(path))
            else:
                assert p.returncode == 1 and result[0]["severity"] == "error", (data, op, p)


def metal(h):
    # currentAllocatedSize counts live GPU resources, unlike RSS, which also
    # includes the driver cache and the Thea allocator's retained slabs.
    meter = h.work / "measure.m"
    meter.write_text("""#import <Metal/Metal.h>
int64_t metal_live_bytes(void) {
    @autoreleasepool {
        return (int64_t)MTLCreateSystemDefaultDevice().currentAllocatedSize;
    }
}
""", encoding="utf-8")
    path = h.source("device", """
import metal
import metal.metal_tensor as mt
from option import Result, Ok, Err

ok[T](r: Result[T, String]) -> T
  match r
    Ok(v) => v
    Err(msg) => abort(msg)

edge(t: metal.Thread, x: metal.F32Buf, dst: metal.F32Buf, n: Int) -> Unit
  i = t.x
  if i < n
    dst.set(i, x[n - 1 - i] * 2.0 + 1.0)

check_loss(dev: metal.Device, base: Float, delta: Float)
  logits = array_filled(513, base)
  array_write(logits, 512, base + delta)
  l = ok(mt.from_array(dev, 1, 513, logits))
  targets = ok(mt.labels_from_list(dev, [512]))
  loss = ok(mt.softmax_cross_entropy(dev, l, targets))
  grad = ok(mt.softmax_cross_entropy_backward(dev, l, targets))
  g = ok(grad.to_array())
  denom = 512.0 + exp(delta)
  if not (abs_float(loss - (ln(denom) - delta)) < 0.00001)
    abort("cross entropy error " + float_text(loss))
  for i in 0..513
    expected = if i == 512 then exp(delta) / denom - 1.0 else 1.0 / denom
    if not (abs_float(g[i] - expected) < 0.000001)
      abort("gradient mismatch")
  grad.free()
  targets.free()
  l.free()

verify(dev: metal.Device)
  m = 17
  k = 33
  n = 19
  a = array_filled(m * k, 0.0)
  b = array_filled(k * n, 0.0)
  for i in 0..len(a)
    array_write(a, i, Float(i % 11 - 5))
  for i in 0..len(b)
    array_write(b, i, Float(i % 13 - 6))
  x = ok(mt.from_array(dev, m, k, a))
  y = ok(mt.from_array(dev, k, n, b))
  xt = ok(mt.transpose(dev, x))
  yt = ok(mt.transpose(dev, y))
  c = ok(mt.matmul(dev, x, y))
  d = ok(mt.matmul_at_b(dev, xt, y))
  e = ok(mt.matmul_a_bt(dev, x, yt))
  ca = ok(c.to_array())
  da = ok(d.to_array())
  ea = ok(e.to_array())
  for i in 0..m
    for j in 0..n
      mut ref = 0.0
      for z in 0..k
        ref += a[i * k + z] * b[z * n + j]
      p = i * n + j
      if ca[p] != ref or da[p] != ref or ea[p] != ref
        abort("matmul mismatch")
  c.free()
  d.free()
  e.free()
  xt.free()
  yt.free()
  x.free()
  y.free()
  print("gemm")
  check_loss(dev, 1000.0, 1.0)
  check_loss(dev, 100000000.0, 0.0)
  print("ce")
  kernel = ok(metal.load_kernel(dev, metal.kernel(edge)))
  for size in [1, 31, 33, 257, 513]
    inp = array_filled(size, 0.0)
    for i in 0..size
      array_write(inp, i, Float(i))
    buf = ok(metal.f32_from_array(dev, inp))
    dst = ok(metal.f32_zeros(dev, size + 1))
    ok(metal.launch_1d(dev, kernel, size + 1, [buf.raw(), dst.raw()], [size], []))
    got = dst.to_array()
    if got[size] != 0.0
      abort("guard element changed")
    for i in 0..size
      if got[i] != Float((size - 1 - i) * 2 + 1)
        abort("kernel mismatch")
    buf.free()
    dst.free()
  kernel.free()
  print("edge")
  ok(dev.sync())
  before = c_call_i64("metal_live_bytes", "")
  for t in 0..500
    tmp = ok(mt.zeros(dev, 256, 1024))
    if t == 0 and c_call_i64("metal_live_bytes", "") <= before
      abort("missing live Metal allocation")
    tmp.free()
  ok(dev.sync())
  after = c_call_i64("metal_live_bytes", "")
  if after > before
    abort("retained Metal bytes: " + number_text(after - before))
  print("freed")
dev = ok(metal.open())
verify(dev)
dev.close()
""")
    ll = emit(path, "speed")
    exe = path.with_suffix("")
    run(CLANG, "-O3", "-fobjc-arc", *mac.LLVM_STRICT_FP_FLAGS, ll, *OBJECTS,
        LIB / "metal/thea_metal_runtime.m", meter, "-framework", "Metal", "-framework", "Foundation",
        "-o", exe)
    result = run(exe)
    assert result.stdout == b"gemm\nce\nedge\nfreed\n", result


def main():
    suites = (arithmetic, runtime, language, visibility, diagnostics, metal)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", nargs="?", choices=[fn.__name__ for fn in suites])
    args = parser.parse_args()
    if not all(binary.is_file() for binary in (COMPILER, FAST, OPT)):
        parser.error("build the native compiler and LLJIT with tools/build_macos.py and Homebrew LLVM")
    with tempfile.TemporaryDirectory(prefix="diagnostics-", dir=mac.MAC_BUILD) as td:
        os.environ["TMPDIR"] = td
        h = Harness(Path(td))
        for suite in suites:
            if not args.suite or args.suite == suite.__name__:
                suite(h)
                print(f"[PASS] {suite.__name__}", flush=True)
        if h.count:
            print(f"PASS ({h.count} programs verified at -O0, -O3 and OrcLLJIT)")


if __name__ == "__main__":
    main()
