#!/usr/bin/env python3
"""Exercise the unified LLVM compiler and native SDK, without a GPU or external packages."""
from __future__ import annotations

import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if sys.platform == "darwin":
    HOST, TRIPLE = "mac", "aarch64-apple-darwin"
elif sys.platform == "win32":
    HOST, TRIPLE = "win", "x86_64-pc-windows-msvc"
else:
    arch = "aarch64" if platform.machine().lower() in ("arm64", "aarch64") else "x86_64"
    HOST, TRIPLE = "linux", f"{arch}-unknown-linux-gnu"
EXE = ".exe" if HOST == "win" else ""
COMPILER = ROOT / "build" / HOST / ("thea-compiler" + EXE)
DRIVER = [str(ROOT / "build" / HOST / ("thea" + EXE))]


def run(*args, error=None, timeout=90):
    result = subprocess.run(args, cwd=ROOT, capture_output=True, text=True, timeout=timeout)
    if error is None:
        ok = result.returncode == 0
    else:
        ok = result.returncode == 1 and error in result.stderr
    if not ok:
        raise AssertionError(f"{args!r} returned {result.returncode}, expected {error or 'success'}\n"
                             f"{result.stdout}\n{result.stderr}")
    return result.stdout


def build(source: str, name: str, directory: Path) -> Path:
    src = directory / (name + ".th")
    src.write_text(source, encoding="utf-8")
    exe = directory / (name + EXE)
    run(*DRIVER, "compile", "--release", src, exe)
    return exe


def expect(exe, output, *args):
    actual = run(exe, *args, timeout=30)
    if actual != output:
        raise AssertionError(f"{exe.name} expected {output!r}, got {actual!r}")


def emit(src, ll):
    run(COMPILER, "check", src, "", "library")
    run(COMPILER, "llvm", src, ll, "library", TRIPLE, "speed")
    return ll.read_text(encoding="utf-8")


def check_modules(work):
    names = {"memory/typed_buffer", "memory/mmio", "memory/bounded", "collections/byte_ring",
             "math/accelerate", "metal/metal", "thorch/cuda_argmax", "thorch/cuda_attention",
             "thorch/cuda_gpt", "thorch/cuda_ops", "thorch/cuda_train"}
    names.update("thorch/" + path.stem for path in (ROOT / "library/thorch").glob("cuda_*.th"))
    failures = []
    passed = 0
    for name in sorted(names):
        src = f"library/{name}.th"
        out = work / (Path(name).name + ".ll")
        before = len(failures)
        for args in (("check", src, "", "library"), ("llvm", src, out, "library", TRIPLE, "speed")):
            try:
                run(COMPILER, *args)
            except AssertionError as exc:
                failures.append(str(exc))
        if len(failures) == before and out.stat().st_size > 0:
            passed += 1
    print(f"PASS check and llvm for {passed}/{len(names)} library modules")
    if failures or passed != len(names):
        raise AssertionError("\n".join(failures) or "empty LLVM output")


TYPED = r"""
from memory.typed_buffer import Buffer, Slice, MutableSlice, with_buffer, with_values, with_slice, with_mut_slice, with_split_mut, with_read_slice

class Packet
  text: String
  numbers: List[Int]
  add: (Int) -> Int

packet(n: Int) -> Packet
  Packet("value " + number_text(n), [n, n + 1], |x: Int| x + n)

objects(b: Buffer[Packet]) -> List[Packet]
  b.set(9000, packet(40))
  saved = b.snapshot()
  b.fill(packet(100))
  saved

strings(b: Buffer[String]) -> List[String]
  b.set(0, "changed")
  saved = b.snapshot()
  b.fill("later")
  saved

edit(b: Buffer[Int]) -> List[Int]
  read(s: Slice[Int]) -> List[Int] = s.snapshot()
  before = with_slice(b, 1, 3, read)
  split(left: MutableSlice[Int], right: MutableSlice[Int]) -> List[Int]
    left.fill(8)
    right.set(0, 9)
    with_read_slice(left, 0, 2, read)
  update(s: MutableSlice[Int]) -> List[Int]
    p = with_split_mut(s, 2, split)
    if p != [8, 8] or s.snapshot() != [8, 8, 9]
      abort("split handoff")
    s.snapshot()
  saved = with_mut_slice(b, 1, 3, update)
  if before != [2, 3, 4] or b.snapshot() != [1, 8, 8, 9, 5]
    abort("slice alias")
  b.fill(0)
  saved

floats(b: Buffer[Float]) -> Float
  b.set(0, -1.25)
  b.at(0) + b.at(1)

bytes_test(b: Buffer[U8]) -> U8
  b.set(1, U8(255))
  b.snapshot()[1]

vectors(b: Buffer[F64x4]) -> List[F64x4]
  b.set(1, f64x4(5.0, 6.0, 7.0, 8.0))
  b.snapshot()

closures(b: Buffer[() -> Int]) -> List[() -> Int]
  for i in 0..32
    x = i + 10
    value() -> Int = x
    b.set(0, value)
  b.snapshot()

// Observe the read-only state cells without returning either capability.
observe_close(b: Buffer[Int]) -> (List[Int], List[Int])
  observe(s: Slice[Int]) -> (List[Int], List[Int]) = (s.state, s.lifetime)
  cells = with_slice(b, 0, 1, observe)
  if cells.0[0] != 1 or cells.1[0] != 0
    abort("slice did not close before owner")
  cells

reject(b: Buffer[Int]) -> Int
  mode = arguments()[0]
  if mode == "bounds"
    b.set(1, 0)
  elif mode == "negative"
    return b.at(-1)
  elif mode == "range"
    return with_slice(b, 1, 1, |s: Slice[Int]| s.length())
  elif mode == "borrow"
    write(s: Slice[Int]) -> Int
      b.set(0, 1)
      s.length()
    return with_slice(b, 0, 1, write)
  elif mode == "exclusive"
    return with_mut_slice(b, 0, 1, |s: MutableSlice[Int]| b.at(0))
  elif mode == "suspended"
    parent(s: MutableSlice[Int]) -> Int
      return with_read_slice(s, 0, 1, |child: Slice[Int]| s.at(0))
    return with_mut_slice(b, 0, 1, parent)
  b.length()

test() -> Unit
  if len(arguments()) > 0
    mode = arguments()[0]
    if mode == "huge"
      print(with_buffer(9223372036854775807, 1, reject))
    else
      print(with_buffer(1, 0, reject))
    abort("missing typed buffer trap")
  source = [1, 2] + [3, 4, 5]
  if with_values(source, edit) != [8, 8, 9] or source != [1, 2, 3, 4, 5]
    abort("owner snapshot")
  input = (["a", "b"] + ["c", "d"])[1:3]
  if with_values(input, strings) != ["changed", "c"] or input != ["b", "c"]
    abort("slice snapshot")
  if with_buffer(0, 1, |b: Buffer[Int]| len(b.snapshot())) != 0
    abort("empty")
  cells = with_buffer(1, 1, observe_close)
  if cells.0[0] != 0 or cells.1[0] != 0
    abort("capability still open")
  if with_buffer(2, 0.75, floats) != -0.5 or with_buffer(2, U8(0), bytes_test) != U8(255)
    abort("scalar slots")
  v = with_buffer(2, f64x4(1.0, 2.0, 3.0, 4.0), vectors)
  if f64x4_extract(v[0], 2) != 3.0 or f64x4_extract(v[1], 3) != 8.0
    abort("wide vector slots")
  initial() -> Int = 3
  f = with_buffer(2, initial, closures)
  if f[0]() != 41 or f[1]() != 3
    abort("closure slots")
  values = with_buffer(9001, packet(3), objects)
  if values[0].numbers[1] != 4 or values[9000].text != "value 40" or values[9000].add(2) != 42
    abort("managed snapshot")
  print("TYPED_OK")

test()
"""


def test_storage(work):
    exe = build(TYPED, "storage", work)
    expect(exe, "TYPED_OK\n")
    for mode, message in (("bounds", "index is out of bounds"), ("negative", "index is out of bounds"),
                          ("range", "slice range is out of bounds"), ("borrow", "active borrow"),
                          ("exclusive", "active borrow"), ("suspended", "active reborrow"),
                          ("huge", "allocation size overflow")):
        run(exe, mode, error=message)
    # The compiler rejects a capability that could be used after close.
    for expr, message in (("b", "scoped buffer escapes"),
                          ("with_slice(b, 0, 1, |s: Slice[Int]| s)", "borrowed slice escapes")):
        src = work / "escape.th"
        src.write_text(f"from memory.typed_buffer import Buffer, Slice, with_buffer, with_slice\n"
                       f"saved = with_buffer(1, 0, |b: Buffer[Int]| {expr})\nprint(saved.at(0))\n")
        run(COMPILER, "check", src, "", "library", error=message)
    print("PASS typed slots, detached snapshots, nested slices and lifetime guards")


MMIO = r"""
import memory.mmio as m
import memory.bounded as b
import collections.byte_ring as q

no_alloc copy_four(p: U64) -> Bool
  dst = b.trusted_write_span(p + U64(16), 4)
  src = b.trusted_read_span(p + U64(1), 4)
  b.span_copy(dst, src)

run(p: U64) -> Unit
  if not m.mmio_write_u8(p, 16, 0, U8(255)) or not m.mmio_write_u16(p, 16, 2, U16(65535))
    abort("short writes")
  if not m.mmio_write_u32(p, 16, 4, U32(4294967295)) or not m.mmio_write_u64(p, 16, 8, ~U64(42))
    abort("wide writes")
  memory_barrier()
  instruction_barrier()
  cpu_relax()
  if m.mmio_read_u8_or(p, 16, 0, U8(0)) != U8(255) or m.mmio_read_u16_or(p, 16, 2, U16(0)) != U16(65535)
    abort("short reads")
  if m.mmio_read_u32_or(p, 16, 4, U32(0)) != U32(4294967295) or m.mmio_read_u64_or(p, 16, 8, U64(0)) != ~U64(42)
    abort("wide reads")
  if m.mmio_write_u32(p, 16, 5, U32(0)) or m.mmio_write_u64(p, 15, 8, U64(0))
    abort("invalid write")
  if m.mmio_read_u32_or(p, 16, 1, U32(7)) != U32(7) or m.mmio_read_u64_or(U64(0), 8, 0, U64(99)) != U64(99)
    abort("invalid read")
  if volatile_read_u64(p + U64(8)) != ~U64(42) or b.bounded_ok(~U64(1), 2, 0, 1)
    abort("address validation")
  if not b.write_u32_be(p, 16, 1, U32(0x12345678)) or b.read_u32_le_or(p, 16, 1, U32(0)) != U32(0x78563412)
    abort("byte order")
  if b.write_u64_le(p, 8, 1, U64(0)) or b.read_u16_be_or(p, 8, 1, U16(0)) != U16(0x1234)
    abort("partial write")
  if not copy_four(p)
    abort("span copy")
  if b.read_u32_be_or(p, 20, 16, U32(0)) != U32(0x12345678)
    abort("span contents")
  size = U64(35)
  if not q.byte_ring_init(p, size) or q.byte_ring_capacity(p, size) != 3 or q.byte_ring_pop(p, size) != q.BYTE_RING_EMPTY
    abort("ring init")
  for i in 0..3
    if q.byte_ring_push(p, size, U8(i)) != 0
      abort("ring fill")
  for i in 0..1000
    if q.byte_ring_push(p, size, U8(0)) != q.BYTE_RING_FULL or q.byte_ring_length(p, size) != 3
      abort("ring full")
    if q.byte_ring_peek(p, size) != i % 256 or q.byte_ring_pop(p, size) != i % 256
      abort("ring FIFO")
    if q.byte_ring_push(p, size, U8((i + 3) % 256)) != 0
      abort("ring wrap")
  volatile_write_u64(p + U64(24), U64(4))
  if q.byte_ring_pop(p, size) != q.BYTE_RING_INVALID
    abort("invalid ring header")
  print("MMIO_OK")

p = c_alloc_zero(35)
run(p)
c_free(p)
"""


def test_mmio(work):
    exe = build(MMIO, "mmio_test", work)
    ir = emit(work / "mmio_test.th", work / "mmio_test.ll")
    ops = [f"{op} volatile i{bits} " for op in ("load", "store") for bits in (8, 16, 32, 64)]
    for op in ops + ["inttoptr i64 ", "fence seq_cst", "call void @thea_ll_instruction_barrier()",
                     "call void @thea_ll_cpu_relax()"]:
        if op not in ir and op.rstrip() + "," not in ir:
            raise AssertionError(f"missing LLVM operation {op}")
    expect(exe, "MMIO_OK\n")
    print("PASS volatile IR and execution at all widths, barriers, bounded access, FIFO wraparound")


ARRAY_MATMUL = r"""
import arena

// Use binary fractions so a wrong result cannot hide behind a tolerance.
check(m: Int, k: Int, n: Int)
  mark = arena.tlab_mark()
  defer arena.tlab_rewind(mark)
  a = array_filled(m * k, 0.0)
  b = array_filled(k * n, 0.0)
  for i in 0..len(a)
    array_write(a, i, Float((i * 7 + 3) % 23 - 11) / 8.0)
  for i in 0..len(b)
    array_write(b, i, Float((i * 11 + 5) % 29 - 14) / 8.0)
  c = array_matmul(a, m, k, b, n)
  if len(c) != m * n
    abort("wrong product dimensions")
  for i in 0..m
    for j in 0..n
      mut expected = 0.0
      for p in 0..k
        expected += a[i * k + p] * b[p * n + j]
      if c[i * n + j] != expected
        abort("wrong matrix value")
  unit

// Below and at the dispatch threshold, rectangular tails, large storage,
// a zero-width reduction, and a narrow fallback that still uses a large output.
check(31, 64, 64)
check(32, 64, 64)
check(97, 83, 113)
check(97, 0, 113)
check(97, 3, 113)
check(0, 64, 64)
check(64, 64, 0)
x = array_filled(128 * 128, 0.5)
y = array_matmul(x, 128, 128, x, 128)
if array_data_ptr(x) == array_data_ptr(y) or x[0] != 0.5 or y != array_filled(128 * 128, 32.0)
  abort("aliased matrix inputs")
print("ARRAY_MATMUL_OK")
"""


MATMUL = r"""
import accelerate

invalid(mode: String) -> Int
  z = array_filled(0, 0.0)
  if mode == "negative"
    return len(accelerate.matmul(z, -1, 0, z, 0))
  if mode == "large"
    return len(accelerate.matmul(z, 0, 2147483648, z, 0))
  if mode == "overflow"
    return len(accelerate.matmul(z, 2147483647, 0, z, 2147483647))
  if mode == "left"
    return len(accelerate.matmul(z, 1, 1, z, 0))
  len(accelerate.matmul(z, 0, 1, z, 1))

multiply() -> Unit
  z = array_filled(0, 0.0)
  if len(accelerate.matmul(z, 0, 2147483647, z, 0)) != 0 or accelerate.matmul(z, 3, 0, z, 2) != array_filled(6, 0.0)
    abort("empty matrix")
  x = Array([1.0, 2.0, 3.0, 4.0])
  f = host_accelerate_matmul
  y = f(x, 2, 2, x, 2)
  if y != Array([7.0, 10.0, 15.0, 22.0]) or x[0] != 1.0 or array_data_ptr(x) == array_data_ptr(y)
    abort("aliased inputs")
  pos_inf = 1.0 / 0.0
  nan_val = 0.0 / 0.0
  sp_inf = accelerate.matmul(Array([1.0, 0.0]), 1, 2, Array([pos_inf, 1.0]), 1)
  if sp_inf[0] != pos_inf
    abort("inf propagation")
  sp_nan = accelerate.matmul(Array([0.0]), 1, 1, Array([pos_inf]), 1)
  if sp_nan[0] == sp_nan[0]
    abort("zero times inf must be NaN")
  sp_nan2 = accelerate.matmul(Array([nan_val]), 1, 1, Array([1.0]), 1)
  if sp_nan2[0] == sp_nan2[0]
    abort("NaN propagation")
  a = array_filled(35 * 37, 0.0)
  b = array_filled(37 * 33, 0.0)
  for i in 0..len(a)
    array_write(a, i, Float(i % 23 - 11) / 7.0)
  for i in 0..len(b)
    array_write(b, i, Float(i % 17 - 8) / 11.0)
  product = accelerate.matmul(a, 35, 37, b, 33)
  for i in 0..len(product)
    print(f64_bits(product[i]))
  unit

if len(arguments()) > 0
  print(invalid(arguments()[0]))
else
  multiply()
"""


def test_matmul(work):
    import struct

    expect(build(ARRAY_MATMUL, "array_matmul", work), "ARRAY_MATMUL_OK\n")
    exe = build(MATMUL, "matmul", work)
    expected = []
    for i in range(35):
        for j in range(33):
            acc = 0.0
            for k in range(37):
                x = ((i * 37 + k) % 23 - 11) / 7.0
                y = ((k * 33 + j) % 17 - 8) / 11.0
                acc += x * y
            expected.append(struct.unpack("=Q", struct.pack("=d", acc))[0])
    actual = list(map(int, run(exe).splitlines()))
    if len(actual) != len(expected):
        raise AssertionError(f"wrong matrix length {len(actual)}")
    for i, (got, want) in enumerate(zip(actual, expected)):
        if got != want:
            raise AssertionError(f"matmul{divmod(i, 33)} expected {want:#x}, got {got:#x}")
    for mode, message in (("negative", "dimensions must be"), ("large", "dimensions must be"),
                          ("overflow", "result is too large"), ("left", "left length"),
                          ("right", "right length")):
        run(exe, mode, error=message)
    print("PASS FP64 matmul, 1,155 bit-exact products, aliasing, empty shapes and dimension guards")


WORKERS = r"""
import threads
import arena
import tasks
from option import Some, None
from memory.typed_buffer import Buffer, with_buffer

mut seed = 17
signed = I32(-17)
floating = 1.25
small = F32(3.5)
enabled = true
private_data = ["parent"]
mut names = ["before"]
mut large_result = array_filled(0, 0)

allocate(n: Int) -> Int
  label = "job " + number_text(n)
  large = array_filled(12000, n)
  keep(b: Buffer[String]) -> String
    b.set(8999, label + "!")
    saved = b.snapshot()
    b.fill("replaced")
    saved[8999]
  if with_buffer(9000, label, keep) != label + "!" or large[11999] != n
    abort("worker heap corruption")
  mut sum = 0
  for i in 0..512
    tmp = [label, label + number_text(n + i)]
    if tmp[0] != label
      abort("slab corruption")
    sum += len(tmp[1])
  if arena.tlab_slab_count() < 1 or sum == 0
    abort("missing worker allocations")
  n

fresh() -> Unit
  if arena.tlab_live_bytes() != 0 or arena.tlab_slab_count() != 0
    abort("worker retained an earlier job")
  if seed != 17 or signed != I32(-17) or floating != 1.25 or small != F32(3.5) or not enabled
    abort("wrong scalar snapshot")
  seed = 29
  unit

race(payload: U64) -> U64
  fresh()
  state = threads.shared_from_payload(payload)
  id = state.fetch_add(0, U64(1))
  while state.load(0) != U64(8)
    cpu_relax()
  n = allocate(Int(id))
  check_maps()
  for i in 0..5000
    _ = state.fetch_add(1, U64(1))
  state.release()
  U64(n)

batch(payload: U64) -> U64
  fresh()
  c = threads.chunk_from_payload(payload)
  U64(allocate(c.first) + c.stop) + c.payload

reader(b: threads.BlockReader) -> U64
  U64(allocate(Int(b.at(0))))

receive(job: U64) -> U64
  fresh()
  threads.with_received_block(job, reader)

produce(queue: threads.ByteQueue) -> Unit
  for i in 0..24
    send(b: threads.BlockWriter) -> Int
      b.push(U8(i))
      b.len()
    _ = threads.try_send_block(queue, send)
    match queue.take()
      Some(v)
        if v != U64(i)
          abort("queue payload")
      None()
        abort("missing block")
  unit

nested(n: U64) -> U64
  if n == U64(0)
    return U64(seed)
  seed += 1
  child = threads.spawn(nested, n - U64(1))
  result = child.join()
  child.close()
  result

forbidden(payload: U64) -> U64 = U64(len(private_data))

echo(payload: U64) -> U64 = payload

fail(payload: U64) -> U64
  abort("worker stop")
  payload

overflow(payload: U64) -> U64
  Int(payload) + 9223372036854775807
  payload

check_maps() -> Unit
  prefix = ["key:", "item:"]
  state = array_filled(1, 0)
  f(s: String) -> String
    i = state[0]
    array_write(state, 0, i + 1)
    prefix[i % 2] + s + number_text(i)
  result = tasks.parallel_map(["a", "b", "c", "d"], 8, f)
  if result != ["key:a0", "item:b1", "key:c2", "item:d3"] or state[0] != 4
    abort("captured managed result or evaluation order")
  if len(tasks.parallel_map([], 0, f)) != 0 or state[0] != 4
    abort("empty map")
  factor = 13
  if tasks.parallel_map([1, 3, 5], 8, |x: Int| factor * x) != [13, 39, 65]
    abort("numeric map")
  unit

reduce_job(first: Int, stop: Int, count: AtomicI64) -> Int
  used = arena.tlab_live_bytes()
  _ = atomic_fetch_add(count, 1)
  while atomic_load(count) < 8
    cpu_relax()
  _ = allocate(first)
  if used == 0 then 1 else 0

// Elect one background worker, then observe both small and large allocations
// on the caller after the shared-context pool has been destroyed.
publish(first: Int, stop: Int, gate: AtomicI64) -> Unit
  fresh_heap = arena.tlab_live_bytes() == 0
  if fresh_heap and atomic_cas(gate, 0, 1)
    names = ["result " + number_text(first)]
    large_result = array_filled(12000, 42)
  elif not fresh_heap
    while atomic_load(gate) == 0
      cpu_relax()
  unit

pool_test() -> Unit
  pool = thread_pool_create(8)
  counter = atomic_i64(0)
  baseline = arena.tlab_live_bytes()
  slabs = arena.tlab_slab_count()
  for i in 0..12
    m = arena.tlab_mark()
    atomic_store(counter, 0)
    fresh_count = parallel_reduce_i64_ctx(pool, 0, 8, 1, counter, reduce_job)
    if fresh_count != 7
      abort("expected seven fresh heaps plus caller")
    arena.tlab_rewind(m)
    if arena.tlab_live_bytes() != baseline or arena.tlab_slab_count() != slabs
      abort("worker slabs survived caller rewind")
  parallel_for_ctx(pool, 0, 8, 1, atomic_i64(0), publish)
  thread_pool_destroy(pool)
  if names[0][:7] != "result " or len(large_result) != 12000 or large_result[11999] != 42
    abort("lost worker allocations")
  unit

run() -> Unit
  if len(arguments()) > 0
    if arguments()[0] == "overflow"
      print(threads.spawn(overflow, U64(1)).join())
    entry = if arguments()[0] == "global" then c_thread_entry(forbidden) else c_thread_entry(fail)
    print(threads.start(entry, U64(1)).join())
    abort("missing worker failure")
  state = threads.shared_buffer(2, U64(0))
  mut jobs: List[threads.Thread] = []
  for i in 0..8
    jobs = [threads.spawn(race, state.payload())] + jobs
  mut total = U64(0)
  for job in jobs
    result = job.join()
    if result != job.join()
      abort("non-repeatable join")
    job.close()
    total += result
  if state.load(1) != U64(40000) or total != U64(28)
    abort("atomic contention")
  state.release()
  mut inputs: List[U64] = []
  for i in 0..32
    inputs = [U64(i)] + inputs
  rows = threads.run_chunk_batches(c_thread_entry(batch), inputs, 80, 8, 1)
  if len(rows) != 32
    abort("missing rows")
  for i in 0..32
    if len(rows[i]) != 8
      abort("missing chunk")
    for j in 0..8
      if rows[i][j] != U64(j * 20 + 10) + inputs[i]
        abort("reused worker result")
  threads.with_byte_queue(c_thread_entry(receive), 2, 4, 16, produce)
  parent = threads.spawn(nested, U64(2))
  if parent.join() != U64(19) or seed != 17
    abort("nested worker snapshot")
  parent.close()
  full = threads.spawn(echo, ~U64(0))
  if full.join() != ~U64(0)
    abort("U64 payload or result was truncated")
  full.close()
  pool_test()
  check_maps()
  print("WORKERS_OK")

run()
"""


def test_workers(work):
    exe = build(WORKERS, "workers", work)
    for _ in range(5):
        expect(exe, "WORKERS_OK\n")
    run(exe, "global", error="global used before initialization")
    run(exe, "abort", error="worker stop")
    run(exe, "overflow", error="Int overflow")
    early = build("""
import threads
start_early() -> U64
  job = threads.spawn(read_later, U64(0))
  result = job.join()
  job.close()
  result
print(start_early())
later = 42
read_later(n: U64) -> U64 = n + U64(later)
""", "early", work)
    run(early, error="global used before initialization")
    print("PASS 5 runs of 8-way worker contention, reusable pools, queue jobs, nested snapshots and tasks.parallel_map")
    example = (ROOT / "examples/native_threads.th").read_text(encoding="utf-8")
    expect(build(example, "native_threads", work), "20000\n20000\n")


def test_threads_sync(work):
    prog = """
from threads import shared_buffer, shared_from_payload, start, mutex, mutex_from_payload, condvar, condvar_from_payload, u64_channel, u64_channel_from_payload, string_channel, string_channel_from_payload
from option import Some, None

// Lock-free atomic worker: increments slot 0 by 500, decrements slot 1 by 200
atomic_worker(payload: U64) -> U64
  buf = shared_from_payload(payload)
  mut i = 0
  while i < 500
    old = buf.fetch_add(0, U64(1))
    i = i + 1
  mut j = 0
  while j < 200
    old = buf.fetch_sub(1, U64(1))
    j = j + 1
  buf.release()
  U64(1)

// Mutex + Condvar worker: payload is shared_buffer holding [mutex_tok, cond_tok, flag, counter]
cond_worker(payload: U64) -> U64
  state = shared_from_payload(payload)
  mu = mutex_from_payload(state.load(0))
  cv = condvar_from_payload(state.load(1))
  mu.lock()
  while state.load(2) == U64(0)
    cv.wait(mu)
  cur = state.load(3)
  state.store(3, cur + U64(77))
  state.store(2, U64(2))
  cv.signal()
  mu.unlock()
  cv.release()
  mu.release()
  state.release()
  U64(77)

// U64 bounded channel producer
u64_producer(payload: U64) -> U64
  ch = u64_channel_from_payload(payload)
  mut i = 1
  while i <= 20
    ok = ch.send(U64(i))
    if not ok
      abort("u64 send failed")
    i = i + 1
  ch.close()
  ch.release()
  U64(20)

// String channel producer
str_producer(payload: U64) -> U64
  ch = string_channel_from_payload(payload)
  ok1 = ch.send("alpha")
  ok2 = ch.send("")
  ok3 = ch.send("omega")
  if not ok1 or not ok2 or not ok3
    abort("str send failed")
  ch.close()
  ch.release()
  U64(3)

main() -> Unit
  // 1. Lock-free SharedBuffer contention across 4 threads
  buf = shared_buffer(3, U64(0))
  buf.store(1, U64(1000))
  buf.store(2, U64(10))
  prev_ex = buf.exchange(2, U64(99))
  if prev_ex != U64(10) or buf.load(2) != U64(99)
    abort("exchange failed")
  t1 = start(c_thread_entry(atomic_worker), buf.payload())
  t2 = start(c_thread_entry(atomic_worker), buf.payload())
  t3 = start(c_thread_entry(atomic_worker), buf.payload())
  t4 = start(c_thread_entry(atomic_worker), buf.payload())
  r1 = t1.join()
  r2 = t2.join()
  r3 = t3.join()
  r4 = t4.join()
  t1.close()
  t2.close()
  t3.close()
  t4.close()
  if buf.load(0) != U64(2000) or buf.load(1) != U64(200)
    abort("atomic contention mismatch")
  buf.release()

  // 2. Mutex + Condvar handshake
  mu = mutex()
  cv = condvar()
  st = shared_buffer(4, U64(0))
  st.store(0, mu.payload())
  st.store(1, cv.payload())
  tw = start(c_thread_entry(cond_worker), st.payload())
  mu.lock()
  st.store(2, U64(1))
  cv.broadcast()
  while st.load(2) != U64(2)
    cv.wait(mu)
  mu.unlock()
  rw = tw.join()
  tw.close()
  if rw != U64(77) or st.load(3) != U64(77)
    abort("condvar handshake failed")
  st.release()
  cv.release()
  mu.release()

  // 3. Bounded U64Channel (capacity 3, 20 items)
  uch = u64_channel(3)
  tu = start(c_thread_entry(u64_producer), uch.payload())
  mut sum = U64(0)
  mut done_u = false
  while not done_u
    match uch.recv()
      Some(v)
        sum = sum + v
        unit
      None()
        done_u = true
        unit
  ru = tu.join()
  tu.close()
  if sum != U64(210) or not uch.is_closed()
    abort("u64 channel sum mismatch")
  uch.release()

  // 4. Unbounded StringChannel (including empty string + close EOF)
  sch = string_channel(0)
  ts = start(c_thread_entry(str_producer), sch.payload())
  mut msgs: List[String] = []
  mut done_s = false
  while not done_s
    match sch.recv()
      Some(m)
        msgs = [m] + msgs
        unit
      None()
        done_s = true
        unit
  rs = ts.join()
  ts.close()
  ordered = list_reverse(msgs)
  if len(ordered) != 3 or ordered[0] != "alpha" or ordered[1] != "" or ordered[2] != "omega"
    abort("string channel mismatch")
  sch.release()

  print("THREADS_SYNC_OK")
  unit

main()
"""
    expect(build(prog, "test_threads_sync", work), "THREADS_SYNC_OK\n")
    print("PASS lock-free atomics, mutex, condition variable, U64 and string channels")


def find_clang() -> str:
    tools_dir = str(ROOT / "tools")
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    if HOST == "mac":
        import build_macos
        return build_macos.find_clang()
    if HOST == "win":
        import build_windows
        return build_windows.find_clang()
    import build_linux
    return build_linux.find_clang()


def test_sdk(work):
    clang = find_clang()
    sdk = work / ("thread_sdk" + EXE)
    ffi = ROOT / "src/bridge/ffi"
    flags = ["-std=c11", "-O3", "-Wall", "-Wextra", "-Werror"]
    run(clang, *flags, "-c", "src/compiler/codegen/llvm/runtime/thea_llvm_runtime.c",
        "-o", work / "runtime.o")
    run(clang, *flags, "-I", ffi, "tests/fixtures/ffi_headers/thread_sdk.c", ffi / "threads.c",
        ffi / "callback_scope.c", *([] if HOST == "win" else ["-pthread"]), "-o", sdk)
    expect(sdk, "")
    for mode, message in (("missing-scope", "active synchronous foreign call"),
                          ("closed", "closed thread handle"), ("double-close", "closed thread handle"),
                          ("wrong-kind", "closed thread handle"), ("released", "released shared buffer"),
                          ("bounds", "out of bounds"),
                          ("entry", "invalid native thread entry")):
        run(sdk, mode, error=message)
    print("PASS strict C11 build and legacy SDK callback, handle and scope checks")


def test_private_slots(work):
    # The source-language checker makes these helpers private to typed_buffer.
    # Probe the runtime guards and exact post-clear contents independently.
    src = work / "slots.c"
    src.write_text(r"""
#include "thea_llvm_runtime.c"
#include <assert.h>
int main(int argc, char **argv) {
    uint64_t scope = thea_ll_worker_enter();
    TheaLlvmList *s = thea_ll_typed_storage_new(9001, UINT64_MAX);
    if (argc > 1) {
        if (!strcmp(argv[1], "negative")) thea_ll_typed_storage_new(-1, 0);
        if (!strcmp(argv[1], "overflow")) thea_ll_typed_storage_new(INT64_MAX, 0);
        thea_ll_typed_storage_write(s, !strcmp(argv[1], "below") ? -1 : s->length, 0);
        return 2;
    }
    thea_ll_typed_storage_write(s, 9000, 42);
    TheaLlvmList *saved = thea_ll_typed_storage_copy(s);
    assert(saved != s && saved->items != s->items);
    thea_ll_typed_storage_clear(s);
    for (int i = 0; i < 9001; ++i) {
        assert(!s->items[i]);
        assert(saved->items[i] == (i == 9000 ? 42 : UINT64_MAX));
    }
    TheaLlvmList *empty = thea_ll_typed_storage_new(0, 0);
    assert(thea_ll_typed_storage_copy(empty) != empty);
    thea_ll_typed_storage_clear(empty);
    thea_ll_worker_leave(scope);
    assert(!thea_ll_tlab_slab_count() && !thea_ll_tlab_stats_bytes());
    return 0;
}
""", encoding="utf-8")
    exe = work / ("slots" + EXE)
    run(find_clang(), "-std=c11", "-O3", "-Wall", "-Wextra", "-Werror",
        "-I", "src/compiler/codegen/llvm/runtime", src,
        *([] if HOST == "win" else ["-lm", "-pthread"]), "-o", exe)
    expect(exe, "")
    for mode, message in (("negative", "length cannot be negative"), ("overflow", "allocation size overflow"),
                          ("below", "out of bounds"), ("above", "out of bounds")):
        run(exe, mode, error=message)
    print("PASS runtime storage bounds, zeroed slots, empty copies and worker heap reclamation")


def test_metal(work):
    source = """
import metal
convert(t: metal.Thread, out: metal.F32Buf, x: Float) -> Unit
  out.set(t.x, Float(metal.trunc_int(x)))
print(metal.trunc_int(-3.9))
print(metal.msl(convert))
"""
    if HOST == "mac":
        output = run(build(source, "metal_host", work))
        if not output.startswith("-3\n") or "long(v_x)" not in output:
            raise AssertionError(f"incorrect host or MSL conversion\n{output}")
    else:
        src = work / "metal_host.th"
        src.write_text(source, encoding="utf-8")
        emit(src, work / "metal_host.ll")
    bad_user = work / "user_trunc_int.th"
    bad_user.write_text("public\ntrunc_int(x: Float) -> Int = 0\n", encoding="utf-8")
    run(COMPILER, "check", bad_user, "", "library", error="trunc_int is already defined as a built-in")
    print("PASS metal.trunc_int host, shader lowering, and user-code builtin guard")


def main():
    tmp = ROOT / "build/tmp"
    tmp.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(prefix="llvm-stdlib-", dir=tmp) as directory:
        work = Path(directory)
        test_sdk(work)
        test_private_slots(work)
        test_storage(work)
        test_mmio(work)
        test_matmul(work)
        test_workers(work)
        test_threads_sync(work)
        test_metal(work)
        check_modules(work)
    print("LLVM_STDLIB_THREADS_OK")


if __name__ == "__main__":
    main()
