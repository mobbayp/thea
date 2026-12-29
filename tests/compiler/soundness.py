#!/usr/bin/env python3
"""Compiler Core Soundness Regression Suite.

Verifies:
  1. `array_set` & Span.path forgery removed; `array_write` works across stdlib.
  2. `stack_array` soundness (`no_alloc` const<=65536 enforcement + escape checking).
  3. `ast_cache_write_atomic` uses native `thea_sys_fs_rename`/`remove` (zero `/bin/mv`/`/bin/rm`).
  4. Build cache isolates cross-target `target_triple` keys (no cross-target poisoning).
  5. `(WriteSpan, ReadSpan)` and `(ReadSpan, WriteSpan)` aliasing rejected in `loan_call`.
  6. Self-tail-call elimination preserves base-case `IrAssign` return value.
  7. `IR_DIV_SIMD` treated as trap-free only for float SIMD, never `I32x4`.
  8. `cpu_halt()` emits real target inline asm (`wfi` on aarch64, `hlt` on x86_64).
  9. `export extern "C"` rejects non-C-ABI `SimdType`, `Unit` params, and unboxed structs.
 10. `U32 % 4` and `U32 % 8` optimize to bitwise `and` (no `safe_rem_U32`).
 11. Dead stubs removed & Metal MSL fails loudly on unsupported statements.
 12. Counted loop versioning soundness (`base + iv`, `iv + C < bound`, `<=`, descending, aliasing, shadowing, OOB/overflow traps).
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

if sys.platform == "darwin":
    import build_macos as host_build
    BUILD_DIR = host_build.MAC_BUILD
    HOST_TRIPLE = host_build.HOST_TRIPLE
    EXE = ""
    BUILD_HINT = "python3 tools/build_macos.py --self-host"
elif sys.platform == "win32":
    import build_windows as host_build
    BUILD_DIR = host_build.WIN_BUILD
    HOST_TRIPLE = "x86_64-pc-windows-msvc"
    EXE = ".exe"
    BUILD_HINT = "python tools/build_windows.py --self-host"
else:
    import build_linux as host_build
    BUILD_DIR = host_build.LINUX_BUILD
    HOST_TRIPLE = host_build.HOST_TRIPLE
    EXE = ""
    BUILD_HINT = "python3 tools/build_linux.py --self-host"

COMPILER = BUILD_DIR / ("thea-compiler" + EXE)
LIB = ROOT / "library"
CLANG = host_build.find_clang()


def run(cmd: list[str | Path], *, expect_ok: bool = True, cwd: Path = ROOT) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        [str(c) for c in cmd],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=120,
    )
    if expect_ok and proc.returncode != 0:
        raise AssertionError(
            f"Command failed (rc={proc.returncode}): {' '.join(map(str, cmd))}\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    if not expect_ok and proc.returncode == 0:
        raise AssertionError(
            f"Expected command to fail, but it succeeded: {' '.join(map(str, cmd))}\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc


def check_rejects(work: Path, name: str, source: str, needle: str, *, mode: str = "check", extra: list[str] | None = None) -> None:
    src = work / f"{name}.th"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text(source.lstrip("\n"), encoding="utf-8")
    out = work / f"{name}.ll"
    cmd: list[str | Path] = [COMPILER, mode, src, "" if mode == "check" else out, LIB]
    if extra:
        cmd.extend(extra)
    p = run(cmd, expect_ok=False)
    combined = (p.stdout + "\n" + p.stderr).lower()
    if needle.lower() not in combined:
        raise AssertionError(
            f"[{name}] Expected diagnostic containing {needle!r}, got:\nSTDOUT:\n{p.stdout}\nSTDERR:\n{p.stderr}"
        )


def compile_and_run(work: Path, rt: list[Path], name: str, source: str, *, opt: str = "speed", clang_opt: str = "-O2") -> tuple[str, str]:
    src = work / f"{name}.th"
    ll = work / f"{name}.{opt}.ll"
    exe = work / f"{name}.{opt}.exe"
    src.write_text(source.lstrip("\n"), encoding="utf-8")
    run([COMPILER, "check", src, "", LIB])
    run([COMPILER, "llvm", src, ll, LIB, HOST_TRIPLE, opt])
    host_build.compile_llvm_executable(CLANG, ll, exe, rt, opt=clang_opt, quiet=True)
    res = run([exe])
    return res.stdout, ll.read_text(encoding="utf-8")


def suite_1_array_set_removed(work: Path, rt: list[Path]) -> None:
    print("[Suite 1/11] array_set & Span.path forgery removed...", flush=True)
    check_rejects(
        work,
        "user_array_set",
        """
a = array_filled(4, 0.0)
b = array_set(a, 0, 1.5)
print(b[0])
""",
        "undefined name array_set",
    )
    # Even a spoofed module named numerics/tensor.th must reject array_set!
    spoof_root = work / "spoof_lib"
    (spoof_root / "numerics").mkdir(parents=True, exist_ok=True)
    (spoof_root / "numerics" / "tensor.th").write_text(
        "export bad\nbad() -> Float\n  a = array_filled(2, 0.0)\n  b = array_set(a, 0, 3.0)\n  b[0]\n",
        encoding="utf-8",
    )
    driver = work / "spoof_driver.th"
    driver.write_text("from numerics.tensor import bad\nprint(bad())\n", encoding="utf-8")
    p = run([COMPILER, "check", driver, "", spoof_root], expect_ok=False)
    assert "undefined name array_set" in (p.stdout + p.stderr).lower(), p.stderr

    # Verify migrated stdlib tensor/ndarray/linalg/thorch execute cleanly with array_write
    out, _ = compile_and_run(
        work,
        rt,
        "stdlib_array_write",
        """
from numerics.tensor import tensor_from_array, tensor_add, tensor_sum
import numthea.ndarray as nd
import numthea.linalg as la
import thorch.tensor as tt
t1 = tensor_from_array(Array([1.0, 2.0, 3.0]), [3])
t2 = tensor_from_array(Array([4.0, 5.0, 6.0]), [3])
print(trunc_to_int(tensor_sum(tensor_add(t1, t2))))
a = nd.from_list([3], [2.0, 4.0, 6.0])
b = nd.add_scalar(a, 1.0)
print(trunc_to_int(nd.sum(b)))
m = nd.from_list([2, 2], [4.0, 0.0, 0.0, 9.0])
det_m = la.det(m)
print(trunc_to_int(det_m + 0.5))
x = tt.tensor_1d([1.0, 2.0, 3.0])
y = tt.t_clamp(tt.t_add(x, x), 0.0, 10.0)
print(trunc_to_int(y.data[0] + y.data[1] + y.data[2]))
""",
    )
    assert out.strip().splitlines() == ["21", "15", "36", "12"], f"Unexpected stdlib output: {out!r}"
    # Check the actual ABI pointer, payload, nested mark and allocation counters.
    probe = work / "large_array.c"
    probe.write_text(
        """
#include <stdint.h>
#include <string.h>
extern void thea_ll_array_reuse_begin(void);
extern void thea_ll_array_reuse_end(void);
extern uint64_t thea_ll_tlab_mark(void);
extern void thea_ll_tlab_rewind(uint64_t);
extern int64_t thea_ll_tlab_stats_bytes(void);
extern void *thea_ll_array_alloc_zero_data(int64_t, int32_t);
int main(void) {
    const int64_t lengths[] = {65599, 65600, 65601, 131101, 1048577};
    int64_t initial = thea_ll_tlab_stats_bytes();
    for (int round = 0; round < 4; ++round) {
        uint64_t outer = thea_ll_tlab_mark();
        uint8_t *a = thea_ll_array_alloc_zero_data(65601, 1);
        if (!a || ((uintptr_t)a & 63u) || a[65600]) return 1;
        a[65600] = 99;
        int64_t live = thea_ll_tlab_stats_bytes();
        for (int i = 0; i < 5; ++i) {
            uint64_t inner = thea_ll_tlab_mark();
            uint8_t *p = thea_ll_array_alloc_zero_data(lengths[i], 1);
            if (!p || ((uintptr_t)p & 63u)) return 2;
            for (int64_t j = 0; j < lengths[i]; ++j) if (p[j]) return 3;
            memset(p, 0xa5, (size_t)lengths[i]);
            thea_ll_tlab_rewind(inner);
            if (a[65600] != 99 || thea_ll_tlab_stats_bytes() != live) return 4;
        }
        /* Force every page of a multi-byte array to be written and read.
         * Repeated rewinds also exercise zeroing of recycled allocations. */
        const int64_t count = 262145;
        volatile uint64_t *words = thea_ll_array_alloc_zero_data(count, 8);
        if (!words || ((uintptr_t)words & 63u)) return 5;
        if (thea_ll_tlab_stats_bytes() != live + count * 8) return 6;
        for (int64_t j = 0; j < count; ++j) {
            if (words[j]) return 7;
            words[j] = ~((uint64_t)j + (uint64_t)round);
        }
        for (int64_t j = 0; j < count; ++j)
            if (words[j] != ~((uint64_t)j + (uint64_t)round)) return 8;
        if (a[65600] != 99) return 9;
        thea_ll_tlab_rewind(outer);
        if (thea_ll_tlab_stats_bytes() != initial) return 10;
    }
    /* Live blocks never enter the loop cache. Reuse must restore alignment,
     * zero every byte and respect inner and outer accounting boundaries. */
    thea_ll_array_reuse_begin();
    uint64_t outer = thea_ll_tlab_mark();
    uint8_t *live = thea_ll_array_alloc_zero_data(131101, 1);
    live[7] = 42;
    int64_t baseline = thea_ll_tlab_stats_bytes();
    thea_ll_array_reuse_begin();
    uint64_t inner = thea_ll_tlab_mark();
    uint8_t *first = thea_ll_array_alloc_zero_data(131101, 1);
    uintptr_t address = (uintptr_t)first;
    memset(first, 0xcc, 131101);
    thea_ll_tlab_rewind(inner);
    if (thea_ll_tlab_stats_bytes() != baseline) return 11;
    thea_ll_array_reuse_end();
    inner = thea_ll_tlab_mark();
    uint8_t *again = thea_ll_array_alloc_zero_data(131101, 1);
    if ((uintptr_t)again != address || (address & 63) || live == again) return 12;
    for (int i = 0; i < 131101; ++i) if (again[i]) return 13;
    if (thea_ll_tlab_stats_bytes() != baseline + 131101) return 14;
    /* Exceed the spare budget, then allocate a sparse, ineligible block. */
    for (int i = 0; i < 24; ++i) {
        uint8_t *a = thea_ll_array_alloc_zero_data(131101, 1);
        a[0] = 7;
    }
    (void)thea_ll_array_alloc_zero_data(1048577, 1);
    thea_ll_tlab_rewind(inner);
    if (live[7] != 42 || thea_ll_tlab_stats_bytes() != baseline) return 15;
    thea_ll_tlab_rewind(outer);
    thea_ll_array_reuse_end();
    if (thea_ll_tlab_stats_bytes() != initial) return 16;
    return 0;
}
""", encoding="utf-8")
    probe_exe = work / ("large_array" + EXE)
    host_build.compile_llvm_executable(CLANG, probe, probe_exe, rt, opt="-O2", quiet=True)
    run([probe_exe])
    print("  [PASS] Suite 1", flush=True)


def suite_2_stack_array_soundness(work: Path, rt: list[Path]) -> None:
    print("[Suite 2/11] stack_array no_alloc & escape checking...", flush=True)
    # 2a. no_alloc rejects dynamic, > 65536, negative, and heap-element stack_array
    check_rejects(
        work,
        "no_alloc_dyn",
        """
no_alloc dyn_sa(n: Int) -> Int
  a = stack_array(n, 0)
  a[0]
""",
        "compile-time constant length between 0 and 65536",
    )
    check_rejects(
        work,
        "no_alloc_over64k",
        """
no_alloc big_sa() -> Int
  a = stack_array(65537, 0)
  a[0]
""",
        "compile-time constant length between 0 and 65536",
    )
    check_rejects(
        work,
        "no_alloc_neg",
        """
no_alloc neg_sa() -> Int
  a = stack_array(-4, 0)
  a[0]
""",
        "compile-time constant length between 0 and 65536",
    )
    check_rejects(
        work,
        "no_alloc_mut_sa",
        """
no_alloc mut_sa() -> Int
  mut a = stack_array(4, 0)
  len(a)
""",
        "must be immutable",
    )

    # 2b. no_alloc ALLOWS compile-time constant <= 65536 stack_array with 0 heap allocs
    out, ir = compile_and_run(
        work,
        rt,
        "no_alloc_const_ok",
        """
no_alloc sum_stack() -> Int
  buf = stack_array(16, 0)
  mut i = 0
  while i < len(buf)
    array_write(buf, i, i * 2)
    i += 1
  mut acc = 0
  mut j = 0
  while j < len(buf)
    acc += buf[j]
    j += 1
  acc

print(sum_stack())
""",
    )
    assert out.strip() == "240", f"Expected 240, got {out!r}"
    assert "alloca [16 x i64], align 32" in ir, "stack_array must stay on stack"
    fn_start = ir.index("@thea_fn_sum__stack(")
    fn_end = ir.index("\n}\n", fn_start)
    assert "@thea_ll_array_alloc" not in ir[fn_start:fn_end], "no_alloc stack_array must not heap allocate!"

    # 2c. Escape checking: reject UAR, globals, heap containers, closures, loop escape
    check_rejects(
        work,
        "escape_direct_ret",
        """
bad() -> Array[Int]
  stack_array(4, 0)
""",
        "cannot return stack_array",
    )
    check_rejects(
        work,
        "escape_alias_ret",
        """
bad() -> Array[Int]
  a = stack_array(4, 0)
  b = a
  b
""",
        "cannot return stack_array",
    )
    check_rejects(
        work,
        "escape_explicit_ret",
        """
bad(flag: Bool) -> Array[Int]
  a = stack_array(4, 0)
  if flag
    return a
  array_filled(4, 0)
""",
        "cannot return stack_array",
    )
    check_rejects(
        work,
        "escape_cond_ret",
        """
bad(flag: Bool) -> Array[Int]
  a = stack_array(4, 0)
  b = array_filled(4, 0)
  if flag then a else b
""",
        "cannot return stack_array",
    )
    check_rejects(
        work,
        "escape_mut_branch_ret",
        """
bad(flag: Bool) -> Array[Int]
  mut a = array_filled(4, 0)
  if flag
    a = stack_array(4, 0)
  a
""",
        "cannot return stack_array",
    )
    check_rejects(
        work,
        "escape_global",
        """
mut g = array_filled(4, 0)
bad() -> Unit
  a = stack_array(4, 1)
  g = a
  unit
""",
        "cannot store stack_array into non-local binding",
    )
    check_rejects(
        work,
        "escape_list",
        """
bad() -> Int
  a = stack_array(4, 1)
  xs = [a]
  len(xs)
""",
        "cannot store stack_array in a List",
    )
    check_rejects(
        work,
        "escape_record",
        """
class Holder
  arr: Array[Int]
bad() -> Int
  a = stack_array(4, 1)
  h = Holder(a)
  h.arr[0]
""",
        "cannot store stack_array",
    )
    check_rejects(
        work,
        "escape_closure",
        """
bad() -> Int
  a = stack_array(4, 9)
  f() -> Int = a[0]
  f()
""",
        "cannot capture stack_array",
    )
    check_rejects(
        work,
        "escape_loop_outer",
        """
bad() -> Int
  mut prev = array_filled(4, 0)
  mut i = 0
  while i < 3
    cur = stack_array(4, i)
    prev = cur
    i += 1
  prev[0]
""",
        "cannot assign loop-local stack_array to outer variable",
    )
    # Adversarial escape vectors: callee escape, mutual recursion, map literal,
    # print() passthrough, 2/3-step loop copy, break/continue loop escape,
    # if-expression block mutation, and top-level library global stack_array.
    check_rejects(
        work,
        "escape_pass_id",
        """
id_arr(x: Array[Int]) -> Array[Int] = x
bad() -> Array[Int]
  a = stack_array(4, 42)
  id_arr(a)
""",
        "may escape",
    )
    check_rejects(
        work,
        "escape_pass_stash",
        """
mut g = array_filled(4, 0)
stash(x: Array[Int]) -> Unit
  g = x
  unit
bad() -> Unit
  a = stack_array(4, 42)
  stash(a)
""",
        "may escape",
    )
    check_rejects(
        work,
        "escape_generic_id",
        """
gid[T](x: T) -> T = x
bad() -> Array[Int]
  a = stack_array(4, 99)
  gid(a)
""",
        "may escape",
    )
    check_rejects(
        work,
        "escape_mutual_rec",
        """
mut g = array_filled(4, 0)
fa(x: Array[Int], n: Int) -> Int
  r = if n > 0 then fb(x, n - 1) else 0
  g = x
  r
fb(x: Array[Int], n: Int) -> Int
  if n > 0 then fa(x, n - 1) else x[0]
bad() -> Int
  a = stack_array(4, 5)
  fb(a, 2)
""",
        "may escape",
    )
    check_rejects(
        work,
        "escape_map_literal",
        """
bad() -> Int
  a = stack_array(4, 9)
  m = {1: a}
  len(m)
""",
        "stack_array",
    )
    check_rejects(
        work,
        "escape_print_ret",
        """
bad() -> Array[Int]
  a = stack_array(4, 9)
  print(a)
""",
        "cannot return stack_array",
    )
    check_rejects(
        work,
        "escape_loop_3step",
        """
bad() -> Array[Int]
  mut a = array_filled(4, 0)
  mut b = array_filled(4, 0)
  mut c = array_filled(4, 0)
  s = stack_array(4, 1)
  mut i = 0
  while i < 5
    c = b
    b = a
    a = s
    i += 1
  c
""",
        "cannot return stack_array",
    )
    check_rejects(
        work,
        "escape_loop_break",
        """
bad() -> Array[Int]
  mut a = array_filled(4, 0)
  s = stack_array(4, 1)
  mut i = 0
  while i < 3
    a = s
    if i == 0
      break
    a = array_filled(4, 0)
    i += 1
  a
""",
        "cannot return stack_array",
    )
    check_rejects(
        work,
        "escape_loop_continue",
        """
bad() -> Array[Int]
  mut a = array_filled(4, 0)
  mut b = array_filled(4, 0)
  s = stack_array(4, 1)
  mut i = 0
  while i < 3
    b = a
    a = s
    if i == 0
      i += 1
      continue
    a = array_filled(4, 0)
    i += 1
  b
""",
        "cannot return stack_array",
    )
    check_rejects(
        work,
        "escape_if_expr_block",
        """
bad(flag: Bool) -> Array[Int]
  mut a = array_filled(4, 0)
  v = if flag
    a = stack_array(4, 9)
    1
  else
    2
  a
""",
        "cannot return stack_array",
    )
    check_rejects(
        work,
        "escape_toplevel_lib",
        """
g = stack_array(4, 42)
export extern "C" read_g() -> Int = g[0]
""",
        "only be used inside a function",
        mode="llvm-library",
        extra=[HOST_TRIPLE, "speed"],
    )
    check_rejects(
        work,
        "escape_nested_lambda",
        """
bad() -> (Int) -> (Int) -> Int
  a = stack_array(4, 9)
  |x: Int| |y: Int| a[0] + x + y
""",
        "cannot capture stack_array",
    )

    # 2d. Valid non-escaping patterns: mut phi, 0-len no_alloc stack_array,
    #     taint clearing on full reassignment (straight-line, if/else, match),
    #     and passing stack_array to proven non-escaping helpers.
    out2, _ = compile_and_run(
        work,
        rt,
        "valid_stack_phi",
        """
no_alloc zero_sa() -> Int
  z = stack_array(0, 0)
  len(z)

valid_phi(flag: Bool) -> Int
  mut a = stack_array(16, 0)
  b = array_filled(16, 99)
  mut i = 0
  while i < 16
    a[i] = i + 1
    if flag and i == 7
      a = b
    i += 1
  a[15] + len(a)

clean_reassign(k: Int) -> Array[Int]
  mut a = stack_array(4, 1)
  match k
    0
      a = array_filled(4, 77)
    _
      a = array_filled(4, 88)
  a

sum_helper(buf: Array[Int], i: Int, acc: Int) -> Int
  if i >= len(buf) then acc else sum_helper(buf, i + 1, acc + buf[i])

use_helper() -> Int
  a = stack_array(4, 5)
  sum_helper(a, 0, 0)

print(zero_sa())
print(valid_phi(false))
print(valid_phi(true))
print(clean_reassign(0)[0] + clean_reassign(1)[0])
print(use_helper())
""",
    )
    assert out2.strip().splitlines() == ["0", "32", "32", "165", "20"], f"Unexpected valid_phi output: {out2!r}"
    print("  [PASS] Suite 2", flush=True)


def suite_3_ast_cache_native_ffi(work: Path) -> None:
    print("[Suite 3/11] ast_cache_write_atomic uses native FFI (no /bin/mv or /bin/rm)...", flush=True)
    ast_src = (ROOT / "src/compiler/parsing/ast_cache.th").read_text(encoding="utf-8")
    assert "/bin/mv" not in ast_src and "/bin/rm" not in ast_src, "ast_cache.th still references /bin/mv or /bin/rm!"
    assert "thea_sys_fs_rename" in ast_src and "thea_sys_fs_remove" in ast_src

    stage2_ll = BUILD_DIR / "stage2.ll"
    if stage2_ll.is_file():
        s2 = stage2_ll.read_text(encoding="utf-8")
        assert 'c"/bin/mv\\00"' not in s2 and 'c"/bin/rm\\00"' not in s2, "stage2.ll still embeds /bin/mv or /bin/rm!"

    cache_dir = work / "ast_cache_dir"
    cache_dir.mkdir(parents=True, exist_ok=True)
    src = work / "cache_probe.th"
    out1 = work / "cache_probe1.ll"
    out2 = work / "cache_probe2.ll"
    src.write_text("add1(x: Int) -> Int = x + 1\nprint(add1(41))\n", encoding="utf-8")

    # Cold compile populates .tast + build cache atomically via thea_sys_fs_rename
    p1 = run([COMPILER, "--trace", "llvm", src, out1, LIB, HOST_TRIPLE, "speed", "none", "", cache_dir, "v1"])
    assert "miss." in p1.stdout, f"Expected cold cache miss, got:\n{p1.stdout}"
    # Warm compile hits cache
    p2 = run([COMPILER, "--trace", "llvm", src, out2, LIB, HOST_TRIPLE, "speed", "none", "", cache_dir, "v1"])
    assert "DEBUG [compiler.cache] hit" in p2.stdout, f"Expected warm cache hit, got:\n{p2.stdout}"
    assert out1.read_bytes() == out2.read_bytes(), "Cached LLVM IR mismatch!"
    tmps = list(cache_dir.glob("*.tmp.*"))
    assert len(tmps) == 0, f"Leftover temp files in cache dir: {tmps}"
    bins = list(cache_dir.glob("bld_*.bin"))
    assert len(bins) >= 2, f"Expected manifest + artifact in cache dir, got {bins}"

    # Verify Stage 1 Python recovery host also supports atomic cache writes live!
    s1_cache = work / "s1_ast_cache_dir"
    s1_cache.mkdir(parents=True, exist_ok=True)
    run([sys.executable, ROOT / "tools/linux_recovery_host.py", "check", src, "", LIB, "", "speed", "none", "", s1_cache, "v1"])
    run([sys.executable, ROOT / "tools/linux_recovery_host.py", "check", src, "", LIB, "", "speed", "none", "", s1_cache, "v1"])
    assert len(list(s1_cache.glob("*.tmp.*"))) == 0, "Stage 1 recovery host left .tmp.* files!"
    assert len(list(s1_cache.glob("bld_*.bin"))) >= 2, "Stage 1 recovery host did not commit build cache!"
    print("  [PASS] Suite 3", flush=True)


def suite_4_build_cache_cross_target(work: Path) -> None:
    print("[Suite 4/11] build_cache isolates target_triple (no cross-target poisoning)...", flush=True)
    cache_dir = work / "cross_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    src = work / "cross_target.th"
    src.write_text("f(x: Int) -> Int = x * 3 + 1\nprint(f(10))\n", encoding="utf-8")

    ll_arm1 = work / "cross_arm1.ll"
    ll_x64_1 = work / "cross_x64_1.ll"
    ll_arm2 = work / "cross_arm2.ll"
    ll_x64_2 = work / "cross_x64_2.ll"

    p_arm1 = run([COMPILER, "--trace", "llvm", src, ll_arm1, LIB, "aarch64-apple-darwin", "speed", "none", "", cache_dir, "samekey"])
    assert 'target triple = "aarch64-apple-darwin"' in ll_arm1.read_text(encoding="utf-8")
    assert "miss." in p_arm1.stdout

    # Same cache_dir, same cache_key, DIFFERENT target triple -> MUST MISS, MUST NOT return arm64 IR!
    p_x64_1 = run([COMPILER, "--trace", "llvm", src, ll_x64_1, LIB, "x86_64-unknown-linux-gnu", "speed", "none", "", cache_dir, "samekey"])
    x64_ir = ll_x64_1.read_text(encoding="utf-8")
    assert 'target triple = "x86_64-unknown-linux-gnu"' in x64_ir, "Cache poisoning: got wrong target triple!"
    assert "miss." in p_x64_1.stdout, f"Cross-target compile wrongly hit cache:\n{p_x64_1.stdout}"

    # Now both triples hit their respective isolated cache entries
    p_arm2 = run([COMPILER, "--trace", "llvm", src, ll_arm2, LIB, "aarch64-apple-darwin", "speed", "none", "", cache_dir, "samekey"])
    assert "DEBUG [compiler.cache] hit" in p_arm2.stdout
    assert 'target triple = "aarch64-apple-darwin"' in ll_arm2.read_text(encoding="utf-8")

    p_x64_2 = run([COMPILER, "--trace", "llvm", src, ll_x64_2, LIB, "x86_64-unknown-linux-gnu", "speed", "none", "", cache_dir, "samekey"])
    assert "DEBUG [compiler.cache] hit" in p_x64_2.stdout
    assert 'target triple = "x86_64-unknown-linux-gnu"' in ll_x64_2.read_text(encoding="utf-8")
    print("  [PASS] Suite 4", flush=True)


def suite_5_span_aliasing(work: Path) -> None:
    print("[Suite 5/11] (WriteSpan, ReadSpan) & (ReadSpan, WriteSpan) borrow aliasing...", flush=True)
    own_src = (ROOT / "src/compiler/analysis/ownership.th").read_text(encoding="utf-8")
    assert "mut readers: List[String] = []" in own_src, "loan_call must track readers alongside writers!"
    assert "both writable and readable" in own_src and "both readable and writable" in own_src

    hdr = """
from memory.bounded import ReadSpan, WriteSpan, trusted_write_span, read_span, span_copy, span_len, span_capacity
"""
    check_rejects(
        work,
        "write_read_alias",
        hdr
        + """
no_alloc copy_self(w: WriteSpan) -> Bool
  r = read_span(w)
  span_copy(w, r)
""",
        "while borrowed",
    )
    check_rejects(
        work,
        "read_write_alias",
        hdr
        + """
no_alloc helper_rw(r: ReadSpan, w: WriteSpan) -> Bool
  span_copy(w, r)

no_alloc bad_rw(w: WriteSpan) -> Bool
  r = read_span(w)
  helper_rw(r, w)
""",
        "while borrowed",
    )
    check_rejects(
        work,
        "two_writers_alias",
        hdr
        + """
no_alloc two_writers(a: WriteSpan, b: WriteSpan) -> Int
  span_capacity(a) + span_capacity(b)

no_alloc bad_ww(w: WriteSpan) -> Int
  two_writers(w, w)
""",
        "twice in one call",
    )
    # Multiple shared ReadSpan borrows of the same WriteSpan in one call MUST still be allowed!
    ok_src = work / "shared_readers_ok.th"
    ok_src.write_text(
        hdr.lstrip("\n")
        + """
no_alloc two_readers(a: ReadSpan, b: ReadSpan) -> Int
  span_len(a) + span_len(b)

no_alloc ok_fn(w: WriteSpan) -> Int
  r1 = read_span(w)
  r2 = read_span(w)
  two_readers(r1, r2)

no_alloc driver() -> Int
  w = trusted_write_span(U64(0), 12)
  ok_fn(w)

print(driver())
""",
        encoding="utf-8",
    )
    run([COMPILER, "check", ok_src, "", LIB])
    print("  [PASS] Suite 5", flush=True)


def suite_6_tail_calls_assign(work: Path, rt: list[Path]) -> None:
    print("[Suite 6/11] tail_calls.th base-case IrAssign returns exact value...", flush=True)
    src = """
tail_assign_sum(n: Int, acc: Int) -> Int
  mut res = acc
  if n <= 0
    res = res + 100
  else
    tail_assign_sum(n - 1, acc + n)

mut side_total = 0
tail_assign_unit(n: Int) -> Unit
  if n <= 0
    side_total = side_total + 5
  else
    side_total = side_total + n
    tail_assign_unit(n - 1)

print(tail_assign_sum(10, 0))
tail_assign_unit(4)
print(side_total)
"""
    out_none, _ = compile_and_run(work, rt, "tco_assign", src, opt="none", clang_opt="-O0")
    out_speed, _ = compile_and_run(work, rt, "tco_assign", src, opt="speed", clang_opt="-O3")
    assert out_none.strip().splitlines() == ["155", "15"], f"opt=none mismatch: {out_none!r}"
    assert out_speed.strip().splitlines() == ["155", "15"], f"opt=speed TCO bug! Got: {out_speed!r}"
    print("  [PASS] Suite 6", flush=True)


def suite_7_ir_div_simd_trap(work: Path, rt: list[Path]) -> None:
    print("[Suite 7/11] IR_DIV_SIMD trap safety for I32x4 vs F32x4...", flush=True)
    # 7a. 0-trip loop containing invariant I32x4 division by zero MUST NOT hoist sdiv before loop!
    src = """
zero_trip_i32x4(n: Int, a: I32x4, b: I32x4) -> Int
  mut i = 0
  mut acc = I32(0)
  while i < n
    q = a / b
    acc = acc + i32x4_hadd(q)
    i += 1
  Int(acc)

dead_i32x4_div(flag: Bool, a: I32x4, b: I32x4) -> Int
  if flag
    _unused = a / b
    1
  else
    2

print(zero_trip_i32x4(0, i32x4_splat(I32(10)), i32x4_splat(I32(0))))
print(zero_trip_i32x4(3, i32x4_splat(I32(10)), i32x4_splat(I32(2))))
print(dead_i32x4_div(false, i32x4_splat(I32(10)), i32x4_splat(I32(0))))
"""
    out, ir = compile_and_run(work, rt, "simd_div", src, opt="speed", clang_opt="-O2")
    assert out.strip().splitlines() == ["0", "60", "2"], f"Unexpected SIMD div output: {out!r}"

    # Verify @thea_ll_sdiv_i32 is inside the loop body, NOT hoisted into entry block of zero_trip_i32x4!
    fn_start = ir.index("@thea_fn_zero__trip__i32x4(")
    fn_end = ir.index("\n}\n", fn_start)
    fn_ir = ir[fn_start:fn_end]
    first_br = fn_ir.index("br ")
    entry_block = fn_ir[:first_br]
    assert "@thea_ll_sdiv_i32" not in entry_block, f"LICM illegally hoisted I32x4 sdiv into entry block!\n{fn_ir}"
    assert "@thea_ll_sdiv_i32" in fn_ir, f"Expected @thea_ll_sdiv_i32 in loop body:\n{fn_ir}"

    # Verify dead_i32x4_div kept @thea_ll_sdiv_i32 (not deleted by DCE)
    df_start = ir.index("@thea_fn_dead__i32x4__div(")
    df_end = ir.index("\n}\n", df_start)
    assert "@thea_ll_sdiv_i32" in ir[df_start:df_end], "DCE illegally deleted potentially-trapping I32x4 sdiv!"
    print("  [PASS] Suite 7", flush=True)


def suite_8_cpu_halt_asm(work: Path) -> None:
    print("[Suite 8/11] cpu_halt() emits real inline asm (wfi/hlt)...", flush=True)
    src = work / "halt.th"
    src.write_text(
        """
export extern "C" no_alloc halt_cpu() -> Unit
  cpu_halt()
""".lstrip("\n"),
        encoding="utf-8",
    )
    ll_arm = work / "halt_arm64.ll"
    ll_x64 = work / "halt_x64.ll"
    run([COMPILER, "llvm-library", src, ll_arm, LIB, "aarch64-apple-darwin", "speed"])
    run([COMPILER, "llvm-library", src, ll_x64, LIB, "x86_64-unknown-linux-gnu", "speed"])

    arm_ir = ll_arm.read_text(encoding="utf-8")
    x64_ir = ll_x64.read_text(encoding="utf-8")
    assert 'call void asm sideeffect "wfi", ""()' in arm_ir, f"Missing aarch64 wfi asm:\n{arm_ir}"
    assert 'call void asm sideeffect "hlt", ""()' in x64_ir, f"Missing x86_64 hlt asm:\n{x64_ir}"

    # Verify Clang actually assembles the host-architecture IR cleanly into an object file
    if "aarch64" in HOST_TRIPLE or "arm64" in HOST_TRIPLE:
        run([CLANG, "--target=aarch64-apple-darwin", "-O2", "-Wno-override-module", "-c", ll_arm, "-o", work / "halt_arm64.o"])
    else:
        run([CLANG, "--target=x86_64-unknown-linux-gnu", "-O2", "-Wno-override-module", "-c", ll_x64, "-o", work / "halt_x64.o"])
    print("  [PASS] Suite 8", flush=True)


def suite_9_export_extern_c_validation(work: Path) -> None:
    print("[Suite 9/11] export extern \"C\" signature validation...", flush=True)
    check_rejects(
        work,
        "simd_param",
        """
export extern "C" bad_simd_in(v: F32x4) -> Int
  trunc_to_int(Float(f32x4_hadd(v)))
""",
        "simd parameter",
    )
    check_rejects(
        work,
        "simd_ret",
        """
export extern "C" bad_simd_out(x: F32) -> F32x4
  f32x4_splat(x)
""",
        "simd return",
    )
    check_rejects(
        work,
        "unit_param",
        """
export extern "C" bad_unit_in(u: Unit) -> Int
  1
""",
        "unit parameter",
    )
    check_rejects(
        work,
        "i32x4_ret",
        """
export extern "C" bad_i32x4_out(x: I32) -> I32x4
  i32x4_splat(x)
""",
        "simd return",
        mode="llvm-library",
        extra=[HOST_TRIPLE, "speed"],
    )
    check_rejects(
        work,
        "unit_param_llvm",
        """
export extern "C" bad_unit_in_ll(u: Unit) -> Int
  1
""",
        "unit parameter",
        mode="llvm-library",
        extra=[HOST_TRIPLE, "speed"],
    )

    # Valid export extern "C" returning Unit and scalars compiles and verifies cleanly
    ok_src = work / "valid_c_export.th"
    ok_ll = work / "valid_c_export.ll"
    ok_obj = work / "valid_c_export.o"
    ok_src.write_text(
        """
export extern "C" ok_add(a: Int, b: Int) -> Int = a + b
export extern "C" ok_void(a: I32) -> Unit
  unit
""".lstrip("\n"),
        encoding="utf-8",
    )
    run([COMPILER, "llvm-library", ok_src, ok_ll, LIB, HOST_TRIPLE, "speed"])
    run([CLANG, "-O2", "-Wno-override-module", "-c", ok_ll, "-o", ok_obj])
    print("  [PASS] Suite 9", flush=True)


def suite_10_u32_mod_4_8(work: Path, rt: list[Path]) -> None:
    print("[Suite 10/11] U32 % 4 and U32 % 8 strength-reduced to bitwise and...", flush=True)
    src = """
u32_mod4(x: U32) -> U32 = x % U32(4)
u32_mod8(x: U32) -> U32 = x % U32(8)

for v in [0, 1, 3, 4, 5, 7, 8, 9, 15, 16, 1023, 4294967295]
  u = U32(v)
  print(Int(u32_mod4(u)) * 10 + Int(u32_mod8(u)))
"""
    out_none, _ = compile_and_run(work, rt, "u32_rem", src, opt="none", clang_opt="-O0")
    out_speed, ir_speed = compile_and_run(work, rt, "u32_rem", src, opt="speed", clang_opt="-O2")
    assert out_none == out_speed, f"Mismatch between none and speed:\nnone={out_none!r}\nspeed={out_speed!r}"

    for fn_name, mask in (("thea_fn_u32__mod4", "3"), ("thea_fn_u32__mod8", "7")):
        s = ir_speed.index(f"@{fn_name}(")
        e = ir_speed.index("\n}\n", s)
        body = ir_speed[s:e]
        assert f"and i32" in body and f", {mask}" in body, f"{fn_name} not optimized to `and i32 ..., {mask}`:\n{body}"
        assert "@thea_ll_safe_rem_U32" not in body, f"{fn_name} still calls safe_rem_U32:\n{body}"
    print("  [PASS] Suite 10", flush=True)


def suite_11_dead_code_and_msl(work: Path) -> None:
    print("[Suite 11/11] Dead stubs removed & Metal MSL fails on unsupported stmt...", flush=True)
    assert not (ROOT / "src/compiler/ir/learned_rewrites.th").exists(), "learned_rewrites.th must be deleted!"
    rt_th = (ROOT / "src/compiler/codegen/llvm/llvm_runtime.th").read_text(encoding="utf-8")
    assert "thea_ll_array_filled_" not in rt_th, "Dead thea_ll_array_filled_* declarations remain in llvm_runtime.th!"

    # Metal MSL must fail loudly on an unsupported match statement inside a kernel
    check_rejects(
        work,
        "msl_match_reject",
        """
import metal

type Mode
  A()
  B()

bad_kernel(tid: metal.Thread, b: metal.Bindings) -> Unit
  match A()
    A()
      metal.store_f32(0, tid.x, 1.0)
    B()
      metal.store_f32(0, tid.x, 2.0)

s = metal.msl(bad_kernel)
print(s)
""",
        "unsupported match statement in metal kernel",
        mode="llvm",
        extra=[HOST_TRIPLE, "speed"],
    )
    print("  [PASS] Suite 11", flush=True)


def suite_12_loop_versioning_soundness(work: Path, rt: list[Path]) -> None:
    print("[Suite 12/12] Counted loop versioning soundness, traps & aliasing...", flush=True)

    # 12a. Fast-path IR structure + bit-exact O0 vs O3 parity across:
    #      - non-zero iv_init + base + iv (GEMM-like)
    #      - iv + C < bound and iv + C <= bound (unrolled stream reduce)
    #      - aliased arrays (self-alias, forward overlap with loop-carried dependence, backward overlap, swap)
    #      - counted descending loop (`while jj >= lo and a[jj] > key`) + negative lo fallback
    #      - local variable shadowing inside a fast loop
    src_ok = """
gemm_inner(c: Array[F32], b: Array[F32], ci_off: Int, bk_off: Int, jj: Int, j_end: Int, aik: F32) -> Unit
  mut j = jj
  while j < j_end
    array_write(c, ci_off + j, c[ci_off + j] + aik * b[bk_off + j])
    j = j + 1
  ()

stream_copy(src: Array[F32], dst: Array[F32], sc: F32, n: Int) -> Unit
  mut i = 0
  while i < n
    array_write(dst, i, src[i] * sc + F32(0.25))
    i = i + 1
  ()

reduce8_lt(dst: Array[F32], j_init: Int, n: Int) -> F32
  mut a0 = F32(0.0)
  mut a1 = F32(0.0)
  mut a2 = F32(0.0)
  mut a3 = F32(0.0)
  mut a4 = F32(0.0)
  mut a5 = F32(0.0)
  mut a6 = F32(0.0)
  mut a7 = F32(0.0)
  mut j = j_init
  while j + 7 < n
    a0 = a0 + dst[j + 0]
    a1 = a1 + dst[j + 1]
    a2 = a2 + dst[j + 2]
    a3 = a3 + dst[j + 3]
    a4 = a4 + dst[j + 4]
    a5 = a5 + dst[j + 5]
    a6 = a6 + dst[j + 6]
    a7 = a7 + dst[j + 7]
    j = j + 8
  ((a0 + a1) + (a2 + a3)) + ((a4 + a5) + (a6 + a7))

reduce8_le(dst: Array[F32], j_init: Int, n: Int) -> F32
  mut s = F32(0.0)
  mut j = j_init
  while j + 8 <= n
    s = s + dst[j + 0] + dst[j + 3] + dst[j + 7]
    j = j + 8
  s

ins_sort(a: Array[Int], lo: Int, hi: Int) -> Unit
  mut ii = lo + 1
  while ii <= hi
    key = a[ii]
    mut jj = ii - 1
    while jj >= lo and a[jj] > key
      array_write(a, jj + 1, a[jj])
      jj = jj - 1
    array_write(a, jj + 1, key)
    ii = ii + 1
  ()

desc_neg_lo(a: Array[Int], start: Int, lo: Int) -> Int
  mut acc = 0
  mut j = start
  while j >= lo
    acc = acc + a[j]
    j = j - 1
  acc

alias_and_mut_arr(a: Array[Int], b: Array[Int], base: Int, n: Int) -> Int
  mut s = 0
  mut cur = a
  mut i = 0
  while i < n
    idx = base + i
    s = s + cur[idx] + a[idx]
    cur = b
    i = i + 1
  s

hash_f32_arr(a: Array[F32]) -> U64
  mut h = U64(1469598103934665603)
  mut i = 0
  while i < len(a)
    h = (h ^ U64(Int(f32_bits(a[i])))) * U64(1099511628211)
    i = i + 1
  h

// A selected subsequence of nonnegative loop indices is bounded by n*n.
selected_sum(flags: Array[Int], start: Int, n: Int, seed: Int) -> Int
  mut i = start
  mut total = seed
  while i < n
    if flags[i] == 1
      total += i
    i += 1
  total

flags = Array([0, 1, 1, 0, 1, 0, 1])
print(selected_sum(flags, 0, 7, -5))
print(selected_sum(flags, 2, 7, 9223372036854775795))
print(selected_sum(flags, 3, 3, 9223372036854775807))
print(selected_sum(flags, 0, -1, 55))

sum_range(start: Int, n: Int, seed: Int) -> Int
  mut i = start
  mut total = seed
  while i < n
    total += i
    i += 1
  total

print(sum_range(-3, 4, -2))
print(sum_range(3037000498, 3037000499, 0))
print(sum_range(3037000499, 3037000500, 0))
print(sum_range(9223372036854775806, 9223372036854775807, 1))

// 1. Distinct buffers, non-zero jj + base + iv
b1 = array_filled(64, F32(0.0))
c1 = array_filled(64, F32(0.0))
mut k = 0
while k < 64
  array_write(b1, k, F32(Float((k % 13) - 6) * 0.25))
  array_write(c1, k, F32(Float((k % 11) - 5) * 0.5))
  k = k + 1
gemm_inner(c1, b1, 8, 16, 3, 39, F32(1.25))
print(Int(hash_f32_arr(c1) & U64(0x7FFFFFFFFFFFFFFF)))

// 2. Aliased c == b: exact self-alias, forward overlap (loop-carried dependence!), backward overlap
a_self = array_filled(64, F32(0.0))
a_fwd = array_filled(64, F32(0.0))
a_bwd = array_filled(64, F32(0.0))
mut k2 = 0
while k2 < 64
  v = F32(Float((k2 % 17) + 1) * 0.125)
  array_write(a_self, k2, v)
  array_write(a_fwd, k2, v)
  array_write(a_bwd, k2, v)
  k2 = k2 + 1
gemm_inner(a_self, a_self, 4, 4, 2, 42, F32(0.5))
gemm_inner(a_fwd, a_fwd, 4, 0, 0, 48, F32(0.5))
gemm_inner(a_bwd, a_bwd, 0, 4, 0, 48, F32(0.5))
print(Int(hash_f32_arr(a_self) & U64(0x7FFFFFFFFFFFFFFF)))
print(Int(hash_f32_arr(a_fwd) & U64(0x7FFFFFFFFFFFFFFF)))
print(Int(hash_f32_arr(a_bwd) & U64(0x7FFFFFFFFFFFFFFF)))

// 3. Aliased src == dst in stream_copy + ping-pong swap across outer loop
s_buf = array_filled(40, F32(0.0))
d_buf = array_filled(40, F32(0.0))
mut k3 = 0
while k3 < 40
  array_write(s_buf, k3, F32(Float(k3) * 0.125))
  k3 = k3 + 1
stream_copy(s_buf, s_buf, F32(1.5), 40)
print(Int(hash_f32_arr(s_buf) & U64(0x7FFFFFFFFFFFFFFF)))
mut p_src = s_buf
mut p_dst = d_buf
mut r = 0
while r < 4
  stream_copy(p_src, p_dst, F32(0.75), 40)
  tmp = p_src
  p_src = p_dst
  p_dst = tmp
  r = r + 1
print(Int(hash_f32_arr(p_src) & U64(0x7FFFFFFFFFFFFFFF)))

// 4. Valid negative base / negative iv_init fallback (slow loop preserves negative indexing!)
neg_arr = array_filled(8, F32(0.0))
mut kn = 0
while kn < 8
  array_write(neg_arr, kn, F32(Float(kn + 1)))
  kn = kn + 1
gemm_inner(neg_arr, neg_arr, -1, 0, 2, 5, F32(2.0))
print(Int(hash_f32_arr(neg_arr) & U64(0x7FFFFFFFFFFFFFFF)))

// 5. reduce8_lt and reduce8_le across edge sizes and non-zero init
for sz in [0, 1, 7, 8, 9, 15, 16, 23, 24, 33]
  rb = array_filled(sz, F32(0.0))
  mut ri = 0
  while ri < sz
    array_write(rb, ri, F32(Float(ri + 1) * 0.25))
    ri = ri + 1
  print(Int(f32_bits(reduce8_lt(rb, 0, sz))))
  print(Int(f32_bits(reduce8_le(rb, 0, sz))))
rb2 = array_filled(20, F32(0.0))
mut ri2 = 0
while ri2 < 20
  array_write(rb2, ri2, F32(Float(ri2 + 1)))
  ri2 = ri2 + 1
print(Int(f32_bits(reduce8_lt(rb2, 3, 20))))
print(Int(f32_bits(reduce8_le(rb2, 3, 20))))

// 6. Insertion sort (<= + descending `jj >= lo and a[jj] > key`) + negative lo fallback
ia = Array([9, 1, 8, 2, 7, 3, 6, 4, 5, 0])
ins_sort(ia, 0, 9)
mut si = 0
mut isum = 0
while si < 10
  isum = isum * 11 + ia[si]
  si = si + 1
print(isum)
print(desc_neg_lo(Array([10, 20, 30, 40]), 1, -2))

// 7. Affine alias (`idx = base + i`) + loop-mutated array variable (`cur = b` must stay checked!)
print(alias_and_mut_arr(Array([1, 2, 3, 4, 5, 6]), Array([10, 20, 30, 40, 50, 60]), 2, 4))

// 8. Sibling match arms where arm 0 binds affine alias `idx = i + 1` and arm 1 binds `idx` from variant
type Choice
  UseIv()
  UseVal(v: Int)

match_sibling_alias(a: Array[Int], c: Choice, n: Int) -> Int
  mut s = 0
  mut i = 0
  while i + 1 < n
    match c
      UseIv()
        idx = i + 1
        s = s + a[idx] + idx
      UseVal(idx)
        s = s + a[idx]
    i = i + 1
  s

print(match_sibling_alias(Array([10, 20, 30, 40]), UseIv(), 4))
print(match_sibling_alias(Array([10, 20, 30, 40]), UseVal(-1), 4))

// 9. zero_inited LlvmIdxTrie overwrite (>=4 zero-inited vars, then v1 assigned negative before loop!)
zero_trie_neg_iv(a: Array[Int], n: Int) -> Int
  mut v1 = 0
  mut v2 = 0
  mut v3 = 0
  mut v4 = 0
  v1 = -2
  mut s = 0
  while v1 < n
    s = s + a[v1]
    v1 = v1 + 1
  v2 = 1
  v3 = 2
  v4 = 3
  s + v2 + v3 + v4

print(zero_trie_neg_iv(Array([10, 20, 30, 40]), 2))

// 10. Exit-iteration boundary on `j + 7 < n` (n = INT64_MAX - 7 must NOT overflow!),
//     inv_mul negative/zero/empty edge cases, and descending lo = INT64_MIN & jj = 0!
cond_exit_edge(j0: Int, n: Int) -> Int
  mut j = j0
  while j + 7 < n
    j = j + 8
  j

inv_mul_edges(inv: Int, k0: Int, n: Int) -> Int
  mut s = 0
  mut k = k0
  while k < n
    s = s + k * inv
    k = k + 1
  s

print(cond_exit_edge(9223372036854775792, 9223372036854775800))
print(inv_mul_edges(-3, 0, 5))
print(inv_mul_edges(0, 0, 5))
print(inv_mul_edges(7, 5, 5))
print(desc_neg_lo(Array([10, 20, 30, 40]), 0, 0))
print(desc_neg_lo(Array([10, 20, 30, 40]), -1, 0))
"""
    out_none, _ = compile_and_run(work, rt, "loop_opt_ok", src_ok, opt="none", clang_opt="-O0")
    out_speed, ir_speed = compile_and_run(work, rt, "loop_opt_ok", src_ok, opt="speed", clang_opt="-O3")
    assert out_none == out_speed, f"O0 vs O3 mismatch:\nO0:\n{out_none}\nO3:\n{out_speed}"

    # Verify LLVM 23 auto-vectorizes gemm_inner and stream_copy under strict IEEE-754!
    vec_p = subprocess.run(
        [
            CLANG,
            "-O3",
            *host_build.llvm_target_simd_flags(HOST_TRIPLE, cpu="native"),
            *host_build.LLVM_STRICT_FP_FLAGS,
            "-Rpass=loop-vectorize",
            "-c",
            str(work / "loop_opt_ok.speed.ll"),
            "-o",
            str(work / "loop_opt_ok.vec.o"),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert vec_p.returncode == 0, vec_p.stderr
    assert "vectorized loop" in vec_p.stderr, f"Expected LLVM loop vectorization remarks, got:\n{vec_p.stderr}"

    # Verify fast-path IR has zero traps & zero checked adds in wh_fbody for gemm_inner, reduce8_lt, reduce8_le, ins_sort
    for fn_sym in ("thea_fn_gemm__inner", "thea_fn_reduce8__lt", "thea_fn_reduce8__le", "thea_fn_ins__sort"):
        fn_s = ir_speed.index(f"@{fn_sym}(")
        fn_e = ir_speed.index("\n}\n", fn_s)
        fn_ir = ir_speed[fn_s:fn_e]
        assert "wh_fast_" in fn_ir, f"{fn_sym} did not emit versioned fast loop!"
        fb_s = fn_ir.index("wh_fbody_")
        fb_e = fn_ir.index("wh_slow_", fb_s)
        fb_ir = fn_ir[fb_s:fb_e]
        if fn_sym != "thea_fn_ins__sort":
            assert "@llvm.trap" not in fb_ir and "@thea_ll_abort" not in fb_ir, f"{fn_sym} fast loop still traps!\n{fb_ir}"
            assert "@thea_ll_checked_add" not in fb_ir, f"{fn_sym} fast loop still calls checked_add!\n{fb_ir}"
        assert "%lp_data_" in fn_ir, f"{fn_sym} did not hoist array data pointer!"

    fn_s = ir_speed.index("@thea_fn_selected__sum(")
    fn_ir = ir_speed[fn_s:ir_speed.index("\n}\n", fn_s)]
    assert "%lg_sum_range_" in fn_ir and "%lg_sum_safe_" in fn_ir
    fast = fn_ir[fn_ir.index("wh_fbody_"):fn_ir.index("wh_slow_", fn_ir.index("wh_fbody_"))]
    assert "%acc_n_" in fast and "add nsw i64" in fast
    assert "@thea_ll_checked_add" not in fast

    # A store immediately followed by a unique conditional increment is
    # guarded once. The source and destination may alias. Negative cursor
    # seeds and short outputs take the checked fallback.
    compaction = """
compact(src: Array[Int], dst: Array[Int], n: Int, start: Int) -> Int
  mut i = 0
  mut w = start
  while i < n
    value = src[i]
    if value > 0
      array_write(dst, w, value)
      w += 1
    i += 1
  w

a = Array([1, 0, 2, -1, 3])
print(compact(a, a, 5, 0))
print(a[0] * 100 + a[1] * 10 + a[2])
b = Array([0, 0])
print(compact(Array([9, 4]), b, 2, -1))
print(b[0] * 10 + b[1])
print(compact(Array([0, 3, 0]), b, 3, 0))
print(compact(Array([4]), b, 0, 1))

gather(indices: Array[Int], data: Array[Int], n: Int) -> Int
  mut i = 0
  mut total = 0
  while i < n
    slot = indices[i]
    total += data[slot]
    i += 1
  total

print(gather(Array([-1, 0]), Array([4, 5, 9]), 2))

filter_nonzero(data: Array[Int], n: Int) -> Int
  mut i = 0
  mut kept = 0
  while i < n
    item = data[i]
    array_write(data, kept, item)
    kept += if item == 0 then 0 else 1
    i += 1
  kept

c = Array([0, 8, 0, 9, 0])
print(filter_nonzero(c, 5))
print(c[0] * 10 + c[1])
print(filter_nonzero(Array([0, 0]), 2))
print(filter_nonzero(Array([3, 3]), 2))
"""
    out, compact_ir = compile_and_run(work, rt, "compact", compaction, clang_opt="-O3")
    assert out.splitlines() == ["3", "123", "1", "49", "1", "1", "13", "2", "89", "0", "2"], out
    fn = compact_ir.split("@thea_fn_compact(", 1)[1].split("\n}\n", 1)[0]
    assert "%lg_cursor_" in fn
    fast, slow = fn.split("wh_fbody_", 1)[1].split("wh_slow_", 1)
    assert "%as_oob_" not in fast and "%as_oob_" in slow
    gather = compact_ir.split("@thea_fn_gather(", 1)[1].split("\n}\n", 1)[0]
    fast = gather.split("wh_fbody_", 1)[1].split("wh_slow_", 1)[0]
    assert "%ix_oob_" in fast and "%lp_data_" in fast
    pred = compact_ir.split("@thea_fn_filter__nonzero(", 1)[1].split("\n}\n", 1)[0]
    assert "%lg_cursor_" in pred
    fast = pred.split("wh_fbody_", 1)[1].split("wh_slow_", 1)[0]
    assert "%as_oob_" not in fast and "%acc_n_" in fast and "@thea_ll_checked_add" not in fast

    # 12b. Exhaustive OOB & i64 overflow trap fidelity tests (must trap identically at -O3!)
    # Reuse ends at the common loop exit, including break. An early return
    # can bypass that exit, so the compiler must decline the optimization.
    result, ir = compile_and_run(work, rt, "reuse_scoped_arrays", """
import arena

one(n: Int) -> Int
  mark = arena.tlab_mark()
  a = array_filled(n, 0)
  value = a[0] + a[-1]
  array_write(a, 0, 101)
  array_write(a, -1, 97)
  arena.tlab_rewind(mark)
  value

repeat_work(n: Int) -> Int
  mut i = 0
  mut sum = 0
  while i < n
    v = one(18000)
    i += 1
    if i == 2
      continue
    sum += v + 1
    if i == 5
      break
  sum

early(n: Int) -> Int
  mut i = 0
  while i < n
    v = one(18000)
    if i == 1
      return v
    i += 1
  -1

print(repeat_work(0))
print(repeat_work(9))
print(early(3))
""", clang_opt="-O3")
    assert result.splitlines() == ["0", "4", "0"], result
    assert ir.count("call void @thea_ll_array_reuse_begin()") == 1
    assert ir.count("call void @thea_ll_array_reuse_end()") == 1

    # A window can feed a call, including a call that changes the next value.
    # Fast and slow paths still read that value in the correct iteration.
    result, ir = compile_and_run(work, rt, "window_and_overwrite", """
import arena

observe(a: Array[Int], total: Int, value: Int) -> Int
  array_write(a, 1, 7)
  total + value

window(a: Array[Int], n: Int) -> Int
  mut i = 0
  mut total = 0
  while i + 1 < n
    key = a[i] + a[i + 1]
    total = observe(a, total, key)
    i += 1
  total

pack(a: Array[Int], start: Int, w0: U32, stop: Int) -> Int
  mut read = start
  mut keep = w0
  while read < stop
    value = a[read]
    read += 1
    array_write(a, Int(keep), value)
    if value > 0
      keep += if value != 4 then U32(1) else U32(0)
  Int(keep)

jump(a: Array[Int], stop: Int) -> Int
  mut read = 0
  mut keep = U32(0)
  while read < stop
    read += 1
    array_write(a, Int(keep), read)
    keep += U32(2)
  Int(keep)

full(n: Int) -> Int
  m = arena.tlab_mark()
  a = array_filled(n, U32(0))
  mut i = 0
  while i < n
    array_write(a, i, U32(i + 1))
    i += 1
  result = Int(a[0]) + Int(a[-1])
  arena.tlab_rewind(m)
  result

partial(n: Int) -> Int
  m = arena.tlab_mark()
  a = array_filled(n, U32(0))
  mut i = 0
  while i < n - 1
    array_write(a, i, U32(9))
    i += 1
  result = Int(a[-1])
  arena.tlab_rewind(m)
  result

update(n: Int) -> Int
  m = arena.tlab_mark()
  a = array_filled(n, U32(0))
  mut i = 0
  while i < n
    array_write(a, i, a[i] + U32(1))
    i += 1
  result = Int(a[0])
  arena.tlab_rewind(m)
  result

print(window(Array([1, 2, 3]), 3))
print(window(Array([1]), 1))
a = Array([4, 0, 7, 8])
print(pack(a, 0, U32(0), 4))
print(a[0] * 10 + a[1])
print(pack(Array([1, 2, 3]), 0, U32(1), 2))
print(jump(Array([1, 2, 3]), 2))
mut rep = 0
while rep < 2
  print(full(18000))
  print(partial(18000))
  print(update(18000))
  rep += 1
""", clang_opt="-O3")
    assert result.splitlines() == ["13", "0", "2", "78", "3", "4"] + ["18001", "0", "1"] * 2, result

    def function_ir(name):
        return ir.split(f"@thea_fn_{name}(", 1)[1].split("\n}\n", 1)[0]

    assert "wh_fast_" in function_ir("window") and "wh_slow_" in function_ir("window")
    assert "call void @llvm.assume(i1 %cursor_guard_" in function_ir("pack")
    assert "%cursor_guard_" not in function_ir("jump")
    assert "@thea_ll_array_alloc_overwrite(" in function_ir("full")
    for name in ("partial", "update"):
        assert "@thea_ll_array_alloc(" in function_ir(name)
        assert "@thea_ll_array_alloc_overwrite(" not in function_ir(name)

    # Compare the entire modified array, including the rejected last store,
    # with a scalar oracle. Exercise all masks, high unsigned words, ties,
    # partial batches, a nonzero seed and overlapping source/table storage.
    gather_src = """
ranked(a: Array[U32], t: Array[U32], n: Int, seed: U64) -> U64
  mut i = 0
  mut w = 0
  mut best = seed
  while i < n
    x = a[i]
    y = t[Int(x)]
    array_write(a, w, x)
    w += if y > U32(7) then 1 else 0
    v = (U64(Int(y)) << 32) | U64(Int(~x))
    best = if v > best then v else best
    i += 1
  print(w)
  best

lowest(a: Array[U32], t: Array[U32], n: Int) -> U64
  mut i = 0
  mut w = 0
  mut low = ~U64(0)
  while i < n
    x = a[i]
    y = t[Int(x)]
    array_write(a, w, x)
    w += if y <= U32(7) then 1 else 0
    v = U64(Int(y))
    low = if v < low then v else low
    i += 1
  print(w)
  low

plain(a: Array[U32], t: Array[U32], n: Int) -> Int
  mut i = 0
  mut w = 0
  while i < n
    x = a[i]
    y = t[Int(x)]
    array_write(a, w, x)
    w += if y != U32(0) then 1 else 0
    i += 1
  w

different(a: Array[U32], t: Array[U32], n: Int) -> Int
  mut i = 0
  mut w = 0
  while i < n
    x = a[i]
    y = t[Int(x)]
    array_write(a, w, y)
    w += if y > U32(7) then 1 else 0
    i += 1
  w

show(a: Array[U32], t: Array[U32], n: Int, seed: U64)
  best = ranked(a, t, n, seed)
  print(Int(best >> 32))
  print(Int(best & U64(0xffffffff)))
  mut i = 0
  while i < len(a)
    print(Int(a[i]))
    i += 1

trial(mask: Int, n: Int)
  a = array_filled(25, U32(0))
  t = array_filled(8, U32(0))
  mut i = 0
  while i < 25
    array_write(a, i, U32(i % 8))
    if i < 8 and ((mask >> i) & 1) == 1
      array_write(t, i, U32(0xffffffff))
    i += 1
  show(a, t, n, U64(17) << 32)

mut mask = 0
while mask < 256
  trial(mask, 8)
  mask += 1
mut n = 0
while n <= 25
  trial(149, n)
  n += 1
alias = Array([U32(1), U32(0), U32(1), U32(2), U32(8), U32(3), U32(7), U32(4), U32(0)])
show(alias, alias, 9, U64(0))
a = Array([U32(0), U32(1), U32(2), U32(3), U32(4), U32(5), U32(6), U32(7)])
t = Array([U32(9), U32(2), U32(3), U32(4), U32(8), U32(7), U32(5), U32(6)])
print(Int(lowest(a, t, 8)))
print(plain(a, t, 8))
print(different(a, t, 8))
print(Int(a[0]))
"""
    result, ir = compile_and_run(work, rt, "gather_filter", gather_src, clang_opt="-O3")
    expected = []

    def reference(a, t, n, best):
        w = 0
        for i in range(n):
            x = a[i]
            y = t[x]
            a[w] = x
            w += y > 7
            best = max(best, (y << 32) | (x ^ 0xffffffff))
        expected.extend([w, best >> 32, best & 0xffffffff, *a])

    for mask, n in [(m, 8) for m in range(256)] + [(149, k) for k in range(26)]:
        reference([i % 8 for i in range(25)], [0xffffffff if mask >> i & 1 else 0 for i in range(8)], n, 17 << 32)
    alias = [1, 0, 1, 2, 8, 3, 7, 4, 0]
    reference(alias, alias, 9, 0)
    expected.extend([6, 2, 8, 0, 6])
    assert list(map(int, result.splitlines())) == expected
    assert "@thea_ll_gather_" not in function_ir("different")
    if HOST_TRIPLE.startswith("x86_64"):
        for name in ("ranked", "lowest", "plain"):
            assert "@thea_ll_gather_" in function_ir(name)
        assert "@llvm.masked.gather." in ir
    else:
        assert "@thea_ll_gather_" not in ir

    trap_cases = [
        ("gather_late_oob", "index out of bounds", """
plain(a: Array[U32], t: Array[U32], n: Int) -> Int
  mut i = 0
  mut w = 0
  while i < n
    x = a[i]
    y = t[Int(x)]
    array_write(a, w, x)
    w += if y > U32(0) then 1 else 0
    i += 1
  w
a = array_filled(16, U32(0))
array_write(a, 14, U32(0xffffffff))
print(plain(a, Array([U32(1)]), 16))
"""),
        ("window_short_array", "index out of bounds", """
add(x: Int, y: Int) -> Int
  x + y
window(a: Array[Int], n: Int) -> Int
  mut i = 0
  mut total = 0
  while i + 1 < n
    key = a[i] + a[i + 1]
    total = add(total, key)
    i += 1
  total
print(window(Array([1, 2]), 3))
"""),
        ("packed_cursor_ahead", "index out of bounds", """
pack(a: Array[Int], stop: Int, w0: U32) -> Int
  mut read = 0
  mut keep = w0
  while read < stop
    read += 1
    array_write(a, Int(keep), read)
    keep += U32(1)
  Int(keep)
print(pack(Array([0]), 1, U32(1)))
"""),
        ("empty_header_read", "index out of bounds", """
a = array_filled(0, 1)
print(a[0])
"""),
        ("empty_header_write", "index out of bounds", """
a = array_filled(0, 1)
array_write(a, -1, 7)
"""),
        ("cursor_large_predicate", "index out of bounds", """
f(a: Array[Int], n: Int)
  mut w = 0
  mut i = 0
  while i < n
    array_write(a, w, i)
    w += if i == 0 then 2 else 0
    i += 1
f(Array([0, 0]), 2)
"""),
        ("cursor_predicate_must_execute", "index out of bounds", """
f(a: Array[Int], b: Array[Int], n: Int)
  mut w = 0
  mut i = 0
  while i < n
    array_write(a, w, i)
    w += if b[i] > 0 then 1 else 0
    i += 1
f(Array([0, 0]), Array([1]), 2)
"""),
        ("cursor_predicate_overflow", "int overflow", """
f(seed: Int, n: Int) -> Int
  mut w = seed
  mut i = 0
  while i < n
    w += if i > 0 then 1 else 0
    i += 1
  w
print(f(9223372036854775807, 2))
"""),
        ("cursor_after_increment", "index out of bounds", """
f(dst: Array[Int], n: Int)
  mut i = 0
  mut w = 0
  while i < n
    array_write(dst, w, i)
    w += 1
    array_write(dst, w, i)
    i += 1
f(Array([0]), 1)
"""),
        ("cursor_short_destination", "index out of bounds", """
f(dst: Array[Int], n: Int)
  mut i = 0
  mut w = 0
  while i < n
    if i >= 0
      array_write(dst, w, i)
      w += 1
    i += 1
f(Array([0]), 2)
"""),
        ("cursor_double_update", "index out of bounds", """
f(dst: Array[Int], n: Int)
  mut i = 0
  mut w = 0
  while i < n
    array_write(dst, w, i)
    w += 1
    w += 1
    i += 1
f(Array([0, 0]), 2)
"""),
        ("cursor_skips_induction", "index out of bounds", """
f(dst: Array[Int], n: Int)
  mut i = 0
  mut w = 0
  while i < n
    array_write(dst, w, i)
    w += 1
    if w < 2
      continue
    i += 1
f(Array([0]), 1)
"""),
        ("indirect_index", "index out of bounds", """
f(src: Array[Int], dst: Array[Int], n: Int)
  mut i = 0
  while i < n
    key = src[i]
    array_write(dst, key, i)
    i += 1
f(Array([0, 2]), Array([0, 0]), 2)
"""),
        ("sum_indices_overflow", "int overflow", """
f(n: Int, seed: Int) -> Int
  mut i = 0
  mut total = seed
  while i < n
    if i > 0
      total += i
    i += 1
  total
print(f(4, 9223372036854775804))
"""),
        ("sum_indices_negative_start", "int overflow", """
f(start: Int, n: Int) -> Int
  mut i = start
  mut total = -9223372036854775807 - 1
  while i < n
    total += i
    i += 1
  total
print(f(-1, 1))
"""),
        ("sum_indices_large_bound", "int overflow", """
f(start: Int, n: Int) -> Int
  mut i = start
  mut total = 2
  while i < n
    total += i
    i += 1
  total
print(f(9223372036854775806, 9223372036854775807))
"""),
        ("sum_indices_multiple_updates", "int overflow", """
f(n: Int) -> Int
  mut total = 0
  mut i = 0
  while i < n
    total = 9223372036854775807
    total += i
    i += 1
  total
print(f(2))
"""),
        ("base_neg_oob", "index out of bounds", """
f(c: Array[F32], b: Array[F32], base: Int, jj: Int, j_end: Int) -> F32
  mut j = jj
  while j < j_end
    array_write(c, base + j, c[base + j] + b[j])
    j = j + 1
  c[0]
c = array_filled(8, F32(1.0))
b = array_filled(8, F32(1.0))
print(Int(f32_bits(f(c, b, -20, 0, 4))))
"""),
        ("iv_neg_oob", "index out of bounds", """
f(c: Array[F32], b: Array[F32], base: Int, jj: Int, j_end: Int) -> F32
  mut j = jj
  while j < j_end
    array_write(c, base + j, c[base + j] + b[j])
    j = j + 1
  c[0]
c = array_filled(8, F32(1.0))
b = array_filled(8, F32(1.0))
print(Int(f32_bits(f(c, b, 0, -20, 4))))
"""),
        ("base_plus_bound_oob", "index out of bounds", """
f(c: Array[F32], b: Array[F32], base: Int, jj: Int, j_end: Int) -> F32
  mut j = jj
  while j < j_end
    array_write(c, base + j, c[base + j] + b[j])
    j = j + 1
  c[0]
c = array_filled(8, F32(1.0))
b = array_filled(8, F32(1.0))
print(Int(f32_bits(f(c, b, 5, 0, 4))))
"""),
        ("base_plus_j_overflow", "int overflow", """
f(c: Array[F32], b: Array[F32], base: Int, jj: Int, j_end: Int) -> F32
  mut j = jj
  while j < j_end
    array_write(c, base + j, c[base + j] + b[j])
    j = j + 1
  c[0]
c = array_filled(8, F32(1.0))
b = array_filled(8, F32(1.0))
print(Int(f32_bits(f(c, b, 9223372036854775806, 2, 4))))
"""),
        ("reduce8_lt_oob", "index out of bounds", """
f(dst: Array[F32], n: Int) -> F32
  mut s = F32(0.0)
  mut j = 0
  while j + 7 < n
    s = s + dst[j + 0] + dst[j + 7]
    j = j + 8
  s
dst = array_filled(15, F32(1.0))
print(Int(f32_bits(f(dst, 16))))
"""),
        ("reduce8_le_oob", "index out of bounds", """
f(dst: Array[F32], n: Int) -> F32
  mut s = F32(0.0)
  mut j = 0
  while j + 8 <= n
    s = s + dst[j + 7]
    j = j + 8
  s
dst = array_filled(15, F32(1.0))
print(Int(f32_bits(f(dst, 16))))
"""),
        ("cond_init_overflow", "int overflow", """
f(dst: Array[F32], j0: Int, n: Int) -> F32
  mut s = F32(0.0)
  mut j = j0
  while j + 7 < n
    s = s + dst[j + 0]
    j = j + 8
  s
dst = array_filled(16, F32(1.0))
print(Int(f32_bits(f(dst, 9223372036854775805, 16))))
"""),
        ("le_bound_oob", "index out of bounds", """
f(a: Array[Int], hi: Int) -> Int
  mut s = 0
  mut i = 0
  while i <= hi
    s = s + a[i]
    i = i + 1
  s
print(f(Array([1, 2, 3]), 3))
"""),
        ("le_step_overflow", "int overflow", """
f(i0: Int, hi: Int) -> Int
  mut s = 0
  mut i = i0
  while i <= hi
    s = s + 1
    i = i + 1
  s
print(f(9223372036854775807, 9223372036854775807))
"""),
        ("inv_mul_overflow", "int overflow", """
f(n: Int, k_end: Int) -> Int
  mut s = 0
  mut k = 1
  while k < k_end
    s = k * n
    k = k + 1
  s
print(f(5000000000000000000, 3))
"""),
        ("desc_oob", "index out of bounds", """
f(a: Array[Int], start: Int, lo: Int) -> Int
  mut j = start
  while j >= lo and a[j] > 0
    array_write(a, j + 1, a[j])
    j = j - 1
  j
print(f(Array([1, 2, 3]), 2, 0))
"""),
        ("sibling_match_alias_leak_oob", "index out of bounds", """
type Choice
  A()
  B(v: Int)
f(a: Array[Int], c: Choice, n: Int) -> Int
  mut s = 0
  mut i = 0
  while i + 1 < n
    match c
      A()
        idx = i + 1
        s = s + a[idx] + idx
      B(idx)
        s = s + a[idx]
    i = i + 1
  s
print(f(Array([1, 2, 3, 4]), B(999999), 4))
"""),
        ("sibling_if_alias_leak_oob", "index out of bounds", """
f(a: Array[Int], flag: Bool, bad: Int, n: Int) -> Int
  mut s = 0
  mut i = 0
  while i + 1 < n
    if flag
      idx = i + 1
      s = s + a[idx] + idx
    else
      mut idx = bad
      if n == -999
        idx = 0
      s = s + a[idx]
    i = i + 1
  s
print(f(Array([1, 2, 3, 4]), false, 999999, 4))
"""),
        ("zero_inited_trie_overwrite_oob", "index out of bounds", """
f(a: Array[Int], n: Int) -> Int
  mut v1 = 0
  mut v2 = 0
  mut v3 = 0
  mut v4 = 0
  v1 = -50
  mut s = 0
  while v1 < n
    s = s + a[v1]
    v1 = v1 + 1
  v2 = 1
  v3 = 2
  v4 = 3
  s + v2 + v3 + v4
print(f(Array([1, 2, 3, 4]), 4))
"""),
        ("cond_exit_overflow", "int overflow", """
f(j0: Int, n: Int) -> Int
  mut j = j0
  while j + 7 < n
    j = j + 8
  j
print(f(9223372036854775793, 9223372036854775801))
"""),
        ("const_i64max_le_dynstep_acc_overflow", "int overflow", """
f(i0: Int, step: Int) -> Int
  mut acc = 0
  mut i = i0
  while i <= 9223372036854775807
    acc = acc + 1
    i = i + step
  acc
print(f(9223372036854775807, 1))
"""),
        ("desc_int64_min_lo_oob", "index out of bounds", """
f(a: Array[Int], start: Int, lo: Int) -> Int
  mut s = 0
  mut j = start
  while j >= lo
    s = s + a[j]
    j = j - 1
  s
print(f(Array([1, 2, 3]), 1, -9223372036854775807 - 1))
"""),
    ]
    for tname, err_needle, tsrc in trap_cases:
        th = work / f"trap_{tname}.th"
        ll = work / f"trap_{tname}.ll"
        exe = work / f"trap_{tname}.exe"
        th.write_text(tsrc.lstrip("\n"), encoding="utf-8")
        run([COMPILER, "check", th, "", LIB])
        run([COMPILER, "llvm", th, ll, LIB, HOST_TRIPLE, "speed"])
        host_build.compile_llvm_executable(CLANG, ll, exe, rt, opt="-O3", quiet=True)
        res = run([exe], expect_ok=False)
        assert err_needle in res.stderr.lower(), f"[{tname}] Expected {err_needle!r} in stderr, got: {res.stderr!r}"

    print("  [PASS] Suite 12", flush=True)


def main() -> int:
    if not COMPILER.is_file():
        print(f"ERROR: {COMPILER} not found; run `{BUILD_HINT}` first", file=sys.stderr)
        return 1
    rt = host_build.build_llvm_runtime_objects(CLANG, quiet=True)
    with tempfile.TemporaryDirectory(prefix="thea_soundness_") as td:
        work = Path(td)
        suite_1_array_set_removed(work, rt)
        suite_2_stack_array_soundness(work, rt)
        suite_3_ast_cache_native_ffi(work)
        suite_4_build_cache_cross_target(work)
        suite_5_span_aliasing(work)
        suite_6_tail_calls_assign(work, rt)
        suite_7_ir_div_simd_trap(work, rt)
        suite_8_cpu_halt_asm(work)
        suite_9_export_extern_c_validation(work)
        suite_10_u32_mod_4_8(work, rt)
        suite_11_dead_code_and_msl(work)
        suite_12_loop_versioning_soundness(work, rt)
    print("\nALL 12 SUITES PASSED: Compiler Core Soundness Regression Suite", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
