#!/usr/bin/env python3
"""Live End-to-End Suite for Async Event-Loop Reactor (`library/concurrency/async_io.th`)
and Multi-Threaded Data-Parallel Primitives (`library/concurrency/tasks.th`).

Verifies:
  1. Static hygiene & 100% library check + LLVM IR compilation across ALL library/**/*.th
     modules (125/125) including `library/concurrency/async_io.th` and `library/concurrency/tasks.th`.
  2. Reactor core semantics:
     - Strict monotonic `(deadline_ms, id)` timer ordering (out-of-order + ties)
     - `cancel_timer` prevents firing AND prevents spurious early OS poll wakeups
     - Zero-busy-wait verification (kernel sleep with <= 3 ticks over 120ms wait)
     - Bounded `max_fds` and `max_timers` enforcement
     - `CancelToken` cooperative interruption
     - Idempotent `Reactor.close()` (double-close safe, closed-reactor guards, 0 fd leaks)
     - `register_callback` across hash table rehash
     - `AsyncTcpConn` backpressure write-cap rejection & `consume_read`
  3. Live 32-client multiplexed Reactor TCP echo server (`serve_tcp_with_hooks`):
     - 20 simultaneous multi-chunk clients (4-12 KiB fragmented payloads)
     - 8 simultaneous slow-trickle clients (16 B every 8 ms x 10 chunks)
     - 4 simultaneous half-close (`shutdown(SHUT_WR)`) clients verifying full drain+reply
     - 4 abrupt TCP RST (`SO_LINGER(1, 0)`) disconnect clients (zero disruption)
     - 1 idle client reaped by `idle_timeout_ms`
     - 5 concurrent monotonic timers firing in strict deadline order during traffic
     - Graceful shutdown via `CancelToken`, 32/32 exact byte-for-byte responses, 0 hangs, 0 leaked fds
  4. Live multi-threaded data-parallel concurrency (`library/concurrency/tasks.th`):
     - Backwards-compatible sequential `tasks.parallel_map` contract preserved
     - `parallel_for_range`, `parallel_for_chunks`, `parallel_for_chunks_range`,
       `parallel_map_int`, `parallel_map_int_array`, `parallel_map_float`,
       `parallel_map_float_list`, `parallel_reduce_int`, `parallel_reduce_int_range`,
       `parallel_reduce_float`, `parallel_reduce_float_range`
     - Edge cases: `n = 0, 1, 7, 1000, 100000`, `workers = -1, 0, 1, 2, 4, 8, 64`,
       negative bounds (`-500..500`, `-100..-10`), reversed/empty bounds, rope-backed lists
     - True OS multi-threading proof via atomic W-way thread-overlap barriers
     - 100% deterministic, bit-exact (`f64_bits`) agreement across thread counts & serial ref
     - Measured wall-clock multi-core speedup on compute-bound workload
  5. ThreadSanitizer (`-fsanitize=thread`) live execution + 20x release concurrency stress test.
"""
from __future__ import annotations

import hashlib
import os
import platform
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
IS_MAC = platform.system() == "Darwin"
IS_LINUX = platform.system() == "Linux"
IS_WIN = platform.system() == "Windows"

if IS_MAC:
    HOST, TRIPLE = "mac", "aarch64-apple-darwin"
elif IS_WIN:
    HOST, TRIPLE = "win", "x86_64-pc-windows-msvc"
else:
    arch = "aarch64" if platform.machine().lower() in ("arm64", "aarch64") else "x86_64"
    HOST, TRIPLE = "linux", f"{arch}-unknown-linux-gnu"

EXE = ".exe" if IS_WIN else ""
COMPILER = ROOT / "build" / HOST / ("thea-compiler" + EXE)
DRIVER = [str(ROOT / "build" / HOST / ("thea" + EXE))]


def find_clang() -> str:
    for cand in (
        os.environ.get("THEA_MAC_CC"),
        os.environ.get("THEA_LINUX_CC"),
        "/opt/homebrew/opt/llvm/bin/clang",
        str(Path.home() / ".local" / "llvm-23" / "bin" / "clang"),
        "/usr/local/opt/llvm/bin/clang",
        "/usr/bin/clang",
        shutil.which("clang"),
    ):
        if cand and os.path.isfile(cand):
            return cand
    raise RuntimeError("clang not found")


def run_cmd(
    cmd: list[str], *, cwd: Path = ROOT, timeout: int = 180, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout, env=env)
    if res.returncode != 0:
        raise AssertionError(
            f"Command failed (rc={res.returncode}): {' '.join(cmd)}\n"
            f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        )
    return res


def compile_thea(source: str, name: str, work: Path, *, release: bool = True) -> Path:
    src = work / f"{name}.th"
    exe = work / (name + EXE)
    src.write_text(source, encoding="utf-8", newline="\n")
    flags = ["--release"] if release else []
    run_cmd([*DRIVER, "compile", *flags, str(src), str(exe)])
    return exe


# ============================================================================
# Suite 1: Static Hygiene & Full 125/125 Library Check + LLVM Compilation
# ============================================================================
def suite1_stdlib_check_and_llvm(work: Path) -> int:
    print("[Suite 1/5] Static hygiene + 100% library check & LLVM IR emission...", flush=True)
    for rel in ("library/concurrency/async_io.th", "library/concurrency/tasks.th"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        legacy = [(i + 1, ln) for i, ln in enumerate(text.splitlines()) if re.match(r"^\s*export\b", ln)]
        assert not legacy, f"Legacy export lines in {rel}: {legacy}"
        for forbidden in ("import gpu", "from gpu"):
            assert forbidden not in text, f"Forbidden {forbidden!r} in {rel}"

    lib_files = sorted((ROOT / "library").rglob("*.th"))
    assert len(lib_files) == 125, f"Expected 125 library .th files, found {len(lib_files)}"

    ll_dir = work / "lib_ll"
    ll_dir.mkdir(exist_ok=True)
    failures: list[str] = []
    passed = 0

    def verify_one(path: Path) -> tuple[str, str | None]:
        rel = path.relative_to(ROOT).as_posix()
        ll_out = ll_dir / (rel.replace("/", "_") + ".ll")
        r1 = subprocess.run(
            [str(COMPILER), "check", rel, "", "library"],
            cwd=str(ROOT), capture_output=True, text=True, timeout=60,
        )
        if r1.returncode != 0:
            return rel, f"check failed: {r1.stderr.strip()}"
        r2 = subprocess.run(
            [str(COMPILER), "llvm", rel, str(ll_out), "library", TRIPLE, "speed"],
            cwd=str(ROOT), capture_output=True, text=True, timeout=60,
        )
        if r2.returncode != 0 or not ll_out.is_file() or ll_out.stat().st_size == 0:
            return rel, f"llvm failed: {r2.stderr.strip()}"
        ll_out.unlink(missing_ok=True)
        return rel, None

    with ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 4)) as ex:
        futs = [ex.submit(verify_one, p) for p in lib_files]
        for fut in as_completed(futs):
            rel, err = fut.result()
            if err is not None:
                failures.append(f"{rel}: {err}")
            else:
                passed += 1

    if failures:
        raise AssertionError(f"Library compilation failures ({len(failures)}/{len(lib_files)}):\n" + "\n".join(failures[:10]))
    print(f"  [PASS] Suite 1: {passed}/{len(lib_files)} library modules passed check + llvm (including async_io.th & tasks.th)", flush=True)
    return passed


# ============================================================================
# Suite 2: Reactor Core Semantics (Timers, Cancel, Zero-Busy-Wait, Bounds, Close)
# ============================================================================
REACTOR_CORE_SOURCE = r'''
import async_io
import net
import time
import io
from option import Result, Ok, Err

must[T](res: Result[T, String], label: String) -> T
  match res
    Ok(v) => v
    Err(e) => abort(label + " failed: " + e)

reject[T](res: Result[T, String], label: String) -> Unit
  match res
    Ok(_) => abort(label + " unexpectedly succeeded")
    Err(_) => unit

count_open_fds() -> Int
  match io.list_dir("/dev/fd")
    Ok(entries)
      len(entries)
    Err(_)
      match io.list_dir("/proc/self/fd")
        Ok(entries) => len(entries)
        Err(_) => -1

main() -> Unit
  base_fds = count_open_fds()

  // 1. Strict monotonic timer order + FIFO tie-breaking + cancelled timer suppression
  mut r = must(async_io.reactor_new(), "reactor_new")
  order = array_filled(16, 0)
  order_len = array_filled(1, 0)
  record(tag: Int) -> Unit
    idx = order_len[0]
    array_write(order, idx, tag)
    array_write(order_len, 0, idx + 1)
    unit

  now = time.monotonic_ms()
  _ = must(r.at_ms(now + 90, || record(4)), "t4")
  t_cancel_early = must(r.at_ms(now + 10, || record(99)), "t_cancel_early")
  _ = must(r.at_ms(now + 35, || record(1)), "t1")
  _ = must(r.at_ms(now + 60, || record(2)), "t2")
  _ = must(r.at_ms(now + 60, || record(3)), "t3_tie")
  t_cancel_late = must(r.at_ms(now + 75, || record(98)), "t_cancel_late")

  if r.pending_timers() != 6
    abort("expected 6 pending timers")
  if not r.cancel_timer(t_cancel_early)
    abort("cancel early should return true")
  if r.cancel_timer(t_cancel_early)
    abort("double cancel should return false")
  if not r.cancel_timer(t_cancel_late)
    abort("cancel late should return true")
  if r.pending_timers() != 4
    abort("expected 4 pending timers after cancels")

  // First tick should sleep until ~35ms (NOT wake at 10ms for cancelled t_cancel_early!)
  w0 = r.next_timer_wait_ms()
  if w0 < 15 or w0 > 60
    abort("cancelled early timer corrupted next_timer_wait_ms: " + number_text(w0))

  t0 = time.monotonic_ms()
  mut ticks = 0
  while not r.is_idle()
    _ = must(r.tick(500), "tick_timers")
    ticks = ticks + 1
    if ticks > 20
      abort("too many ticks for 4 timers (busy-wait detected): " + number_text(ticks))
  elapsed = time.monotonic_ms() - t0
  if elapsed < 75 or elapsed > 1500
    abort("unexpected timer elapsed ms: " + number_text(elapsed))
  if order_len[0] != 4
    abort("expected 4 fired timers, got " + number_text(order_len[0]))
  if order[0] != 1 or order[1] != 2 or order[2] != 3 or order[3] != 4
    abort("wrong timer firing order: " + number_text(order[0]) + "," + number_text(order[1]) + "," + number_text(order[2]) + "," + number_text(order[3]))

  // 2. Zero-busy-wait single-timer sleep test (120 ms timer must finish in <= 3 ticks!)
  fired_120 = array_filled(1, 0)
  _ = must(r.after_ms(120, || array_write(fired_120, 0, 1)), "t120")
  z0 = time.monotonic_ms()
  mut zticks = 0
  while not r.is_idle()
    _ = must(r.tick(500), "tick_z")
    zticks = zticks + 1
  z_elapsed = time.monotonic_ms() - z0
  if fired_120[0] != 1 or z_elapsed < 95 or zticks > 3
    abort("zero-busy-wait check failed: fired=" + number_text(fired_120[0]) + " ms=" + number_text(z_elapsed) + " ticks=" + number_text(zticks))

  // 3. CancelToken interrupts run_until_idle before a long 5000 ms timer fires
  tok = async_io.cancel_token()
  r.set_cancel_token(tok)
  long_fired = array_filled(1, 0)
  _ = must(r.after_ms(5000, || array_write(long_fired, 0, 1)), "t_long")
  _ = must(r.after_ms(30, || tok.cancel()), "t_cancel_tok")
  c0 = time.monotonic_ms()
  res_c = must(r.run_until_idle(3000), "run_cancel")
  c_elapsed = time.monotonic_ms() - c0
  if not tok.is_cancelled() or long_fired[0] != 0 or c_elapsed > 1000 or res_c.timers_fired != 1
    abort("CancelToken interrupt failed: elapsed=" + number_text(c_elapsed) + " fired=" + number_text(res_c.timers_fired))
  tok.reset()

  // 4. Bounded limits (max_timers = 3, max_fds = 2)
  mut r_lim = must(async_io.reactor_with_config(async_io.ReactorConfig(2, 3, 16)), "reactor_lim")
  _ = must(r_lim.after_ms(500, || unit), "lim_t1")
  _ = must(r_lim.after_ms(500, || unit), "lim_t2")
  _ = must(r_lim.after_ms(500, || unit), "lim_t3")
  reject(r_lim.after_ms(500, || unit), "max_timers_exceeded")

  l1 = must(net.tcp_listen("127.0.0.1", 0, 8), "l1")
  l2 = must(net.tcp_listen("127.0.0.1", 0, 8), "l2")
  l3 = must(net.tcp_listen("127.0.0.1", 0, 8), "l3")
  _ = must(r_lim.register(l1.fd(), async_io.EVENT_READ), "reg1")
  _ = must(r_lim.register(l2.fd(), async_io.EVENT_READ), "reg2")
  reject(r_lim.register(l3.fd(), async_io.EVENT_READ), "max_fds_exceeded")
  // Updating existing fd should succeed even when at max_fds!
  _ = must(r_lim.register(l1.fd(), async_io.EVENT_READ | async_io.EVENT_WRITE), "rereg1")
  _ = must(r_lim.unregister(l1.fd()), "unreg1")
  _ = must(r_lim.register(l3.fd(), async_io.EVENT_READ), "reg3_after_unreg")
  _ = must(r_lim.close(), "close_r_lim_1")
  // Double-close MUST be idempotent!
  _ = must(r_lim.close(), "close_r_lim_2")
  reject(r_lim.tick(10), "tick_after_close")
  reject(r_lim.after_ms(10, || unit), "after_after_close")
  reject(r_lim.register(l1.fd(), async_io.EVENT_READ), "reg_after_close")
  reject(r_lim.run_until_idle(10), "run_after_close")
  _ = l1.close()
  _ = l2.close()
  _ = l3.close()

  // 5. register_callback live I/O wakeup test + backpressure write-cap check
  cb_hits = array_filled(1, 0)
  lst = must(net.tcp_listen("127.0.0.1", 0, 16), "cb_listen")
  lport = must(lst.local_port(), "cb_port")
  cli = must(net.tcp_connect("127.0.0.1", lport, 3000), "cb_cli")
  srv = must(lst.accept(3000), "cb_srv")
  _ = must(srv.set_nonblocking(true), "cb_nb")
  mut r_cb = must(async_io.reactor_new(), "r_cb")
  on_cb = |fd: Int, ev: Int| -> Unit
    if (ev & async_io.EVENT_READ) != 0
      array_write(cb_hits, 0, cb_hits[0] + 1)
    unit
  _ = must(r_cb.register_callback(srv.fd(), async_io.EVENT_READ, on_cb), "reg_cb")
  _ = must(cli.write_all("hello-reactor-cb"), "cb_write")
  tr_cb = must(r_cb.tick(1000), "cb_tick")
  got_cb = must(srv.read(64, 0), "cb_read")
  if cb_hits[0] != 1 or tr_cb.io_events != 1 or got_cb != "hello-reactor-cb"
    abort("register_callback failed: hits=" + number_text(cb_hits[0]) + " got=" + got_cb)
  _ = must(r_cb.close(), "close_r_cb")
  _ = must(r_cb.close(), "close_r_cb_2")
  _ = cli.close()
  _ = srv.close()
  _ = lst.close()

  // 6. 1,200-cycle fd-churn test (register_callback + unregister + distinct fds)
  //    proving zero tombstone probe degradation, zero fd_cbs leak, and live wakeup
  mut r_churn = must(async_io.reactor_with_config(async_io.ReactorConfig(64, 64, 32)), "r_churn")
  lst_ch = must(net.tcp_listen("127.0.0.1", 0, 64), "lst_ch")
  ch_port = must(lst_ch.local_port(), "ch_port")
  mut ch_i = 0
  while ch_i < 1000
    _ = must(r_churn.register_callback(lst_ch.fd(), async_io.EVENT_READ, |fd: Int, ev: Int| unit), "ch_reg_cb")
    _ = must(r_churn.unregister(lst_ch.fd()), "ch_unreg")
    ch_i = ch_i + 1
  // Also churn distinct socket fds across multiple table rehashes
  mut ch_s = 0
  while ch_s < 40
    c_tmp = must(net.tcp_connect("127.0.0.1", ch_port, 2000), "ch_conn")
    s_tmp = must(lst_ch.accept(2000), "ch_acc")
    _ = must(r_churn.register_callback(c_tmp.fd(), async_io.EVENT_READ, |fd: Int, ev: Int| unit), "ch_reg_c")
    _ = must(r_churn.register(s_tmp.fd(), async_io.EVENT_READ), "ch_reg_s")
    _ = must(r_churn.unregister(c_tmp.fd()), "ch_unreg_c")
    _ = must(r_churn.unregister(s_tmp.fd()), "ch_unreg_s")
    _ = c_tmp.close()
    _ = s_tmp.close()
    ch_s = ch_s + 1
  if r_churn.fd_count() != 0
    abort("fd_count non-zero after 1,080 churn cycles: " + number_text(r_churn.fd_count()))
  ch_hit = array_filled(1, 0)
  _ = must(r_churn.register_callback(lst_ch.fd(), async_io.EVENT_READ, |fd: Int, ev: Int| array_write(ch_hit, 0, 1)), "ch_reg_live")
  c_live = must(net.tcp_connect("127.0.0.1", ch_port, 2000), "ch_cli_live")
  _ = must(r_churn.tick(1000), "ch_tick_live")
  s_live = must(lst_ch.accept(2000), "ch_srv_live")
  if ch_hit[0] != 1
    abort("live callback after 1,080 churn cycles failed to fire")
  _ = c_live.close()
  _ = s_live.close()
  _ = must(r_churn.close(), "close_r_churn")
  _ = lst_ch.close()

  // 7. Timer overflow safety (INT64_MAX, INT64_MIN, negative delay, >INT32_MAX budget)
  int_max = 9223372036854775807
  int_min = -9223372036854775807 - 1
  mut r_ovf = must(async_io.reactor_new(), "r_ovf")
  t_huge = must(r_ovf.after_ms(int_max, || abort("INT64_MAX timer must not fire")), "t_huge")
  if r_ovf.next_timer_wait_ms() <= 0
    abort("after_ms(INT64_MAX) overflowed")
  if not r_ovf.cancel_timer(t_huge)
    abort("cancel_timer(t_huge) failed")
  ovf_fired = array_filled(1, 0)
  _ = must(r_ovf.at_ms(int_min, || array_write(ovf_fired, 0, ovf_fired[0] + 1)), "t_int_min")
  if r_ovf.next_timer_wait_ms() != 0
    abort("at_ms(INT64_MIN) should have 0ms wait")
  _ = must(r_ovf.after_ms(-9999, || array_write(ovf_fired, 0, ovf_fired[0] + 10)), "t_neg_delay")
  _ = must(r_ovf.run_until_idle(3000000000), "run_3b_ms")
  if ovf_fired[0] != 11 or not r_ovf.is_idle()
    abort("overflow/negative timer test failed: " + number_text(ovf_fired[0]))
  _ = must(r_ovf.close(), "close_r_ovf")

  // 8. Timer tombstone compaction: 5,000 cancel cycles behind 1 early timer with max_timers=16
  mut r_tomb = must(async_io.reactor_with_config(async_io.ReactorConfig(32, 16, 16)), "r_tomb")
  early_ok = array_filled(1, 0)
  _ = must(r_tomb.after_ms(40, || array_write(early_ok, 0, 1)), "tomb_early")
  mut tk = 0
  while tk < 5000
    tid_tmp = must(r_tomb.after_ms(60000, || abort("cancelled tombstone timer fired")), "tomb_push")
    if not r_tomb.cancel_timer(tid_tmp)
      abort("tomb_cancel failed")
    tk = tk + 1
  if r_tomb.pending_timers() != 1
    abort("expected 1 live timer after 5000 tombstones, got " + number_text(r_tomb.pending_timers()))
  _ = must(r_tomb.run_until_idle(1000), "tomb_run")
  if early_ok[0] != 1 or r_tomb.pending_timers() != 0
    abort("early timer failed after 5000 tombstones")
  _ = must(r_tomb.close(), "close_r_tomb")

  // 9. Re-entrant timer safety:
  //    - plain callback cancels another timer (including stale-gen post-rehash cancel!)
  //    - after_ms_reentrant cancels another timer and registers 0ms + 20ms timers
  //    - mid-callback close() halts remaining same-deadline timers cleanly
  mut r_re = must(async_io.reactor_new(), "r_re")
  rf = array_filled(7, 0)
  t_vic_same = must(r_re.after_ms(35, || array_write(rf, 1, 1)), "re_vic_same")
  cb_plain_cancel = || -> Unit
    array_write(rf, 0, 1)
    _ = r_re.cancel_timer(t_vic_same)
    unit
  _ = must(r_re.after_ms(10, cb_plain_cancel), "re_plain_cancel")

  // Stale-gen cancel: capture r_re before forcing tset rehash (>40 timers)
  t_vic_stale = must(r_re.after_ms(45, || array_write(rf, 6, 1)), "re_vic_stale")
  cb_stale_cancel = || -> Unit
    _ = r_re.cancel_timer(t_vic_stale)
    unit
  _ = must(r_re.after_ms(12, cb_stale_cancel), "re_stale_cancel")
  mut rh_i = 0
  while rh_i < 80
    dt = must(r_re.after_ms(60000, || abort("rehash dummy fired")), "re_dummy")
    _ = r_re.cancel_timer(dt)
    rh_i = rh_i + 1

  t_vic_re = must(r_re.after_ms(60, || array_write(rf, 3, 1)), "re_vic_re")
  cb_reent = |rx: async_io.Reactor| -> async_io.Reactor
    mut rr = rx
    array_write(rf, 2, 1)
    _ = rr.cancel_timer(t_vic_re)
    _ = must(rr.after_ms(0, || array_write(rf, 4, 1)), "re_sched_0")
    _ = must(rr.after_ms(20, || array_write(rf, 5, 1)), "re_sched_20")
    rr
  _ = must(r_re.after_ms_reentrant(15, cb_reent), "re_sched_reent")
  _ = must(r_re.run_until_idle(1000), "re_run")
  if rf[0] != 1 or rf[1] != 0 or rf[2] != 1 or rf[3] != 0 or rf[4] != 1 or rf[5] != 1 or rf[6] != 0 or r_re.pending_timers() != 0 or not r_re.is_idle()
    abort("re-entrant timer suite failed")

  close_after_hit = array_filled(1, 0)
  cb_mid_close = || -> Unit
    _ = r_re.close()
    unit
  _ = must(r_re.after_ms(5, cb_mid_close), "re_mid_close")
  _ = must(r_re.after_ms(5, || array_write(close_after_hit, 0, 1)), "re_after_close")
  _ = must(r_re.run_until_idle(500), "re_close_run")
  if not r_re.is_closed() or close_after_hit[0] != 0 or r_re.pending_timers() != 0 or r_re.fd_count() != 0
    abort("mid-callback close failed")
  _ = must(r_re.close(), "re_close_idempotent")

  // Close primary reactor (double close idempotent)
  _ = must(r.close(), "close_r_1")
  _ = must(r.close(), "close_r_2")

  // Verify 0 leaked file descriptors
  end_fds = count_open_fds()
  if base_fds >= 0 and end_fds != base_fds
    abort("FD leak detected in core reactor test: before=" + number_text(base_fds) + " after=" + number_text(end_fds))

  print("CORE_REACTOR_OK ticks=" + number_text(ticks) + " zticks=" + number_text(zticks) + " elapsed_ms=" + number_text(elapsed) + " fds=" + number_text(base_fds) + "->" + number_text(end_fds))
  unit

main()
'''


def suite2_reactor_core(work: Path) -> None:
    print("[Suite 2/5] Reactor core semantics (timers, cancel, zero-busy-wait, limits, idempotent close)...", flush=True)
    exe = compile_thea(REACTOR_CORE_SOURCE, "reactor_core", work, release=True)
    res = run_cmd([str(exe)], timeout=30)
    out = res.stdout.strip()
    assert out.startswith("CORE_REACTOR_OK "), f"Unexpected output: {out!r}\n{res.stderr}"
    print(f"  [PASS] Suite 2: {out}", flush=True)


# ============================================================================
# Suite 3: Live 32-Client Multiplexed Reactor TCP Echo Server
# ============================================================================
REACTOR_SERVER_SOURCE = r'''
import async_io
import net
import io
import time
import strings
from option import Result, Ok, Err

must[T](res: Result[T, String], label: String) -> T
  match res
    Ok(v) => v
    Err(e) => abort(label + " failed: " + e)

count_open_fds() -> Int
  match io.list_dir("/dev/fd")
    Ok(entries)
      len(entries)
    Err(_)
      match io.list_dir("/proc/self/fd")
        Ok(entries) => len(entries)
        Err(_) => -1

main() -> Unit
  args = arguments()
  port_file = args[0]
  base_fds = count_open_fds()

  listener = must(net.tcp_listen("127.0.0.1", 0, 128), "tcp_listen")
  port = must(listener.local_port(), "local_port")

  mut reactor = must(async_io.reactor_new(), "reactor_new")
  cancel = async_io.cancel_token()

  // Schedule 5 concurrent timers out of order while serving 32+ live clients
  t_order = array_filled(8, 0)
  t_len = array_filled(1, 0)
  rec_t(v: Int) -> Unit
    idx = t_len[0]
    if idx < 8
      array_write(t_order, idx, v)
      array_write(t_len, 0, idx + 1)
    unit

  t_base = time.monotonic_ms()
  _ = must(reactor.at_ms(t_base + 140, || rec_t(5)), "rt5")
  _ = must(reactor.at_ms(t_base + 40, || rec_t(1)), "rt1")
  _ = must(reactor.at_ms(t_base + 100, || rec_t(3)), "rt3")
  _ = must(reactor.at_ms(t_base + 70, || rec_t(2)), "rt2")
  _ = must(reactor.at_ms(t_base + 100, || rec_t(4)), "rt4")
  // Safety watchdog timer so test can never hang even if driver crashes
  _ = must(reactor.after_ms(12000, || cancel.cancel()), "watchdog")

  // Configure backpressure caps + 350ms idle timeout so idle client gets reaped cleanly
  cfg = async_io.TcpServerConfig(128, 32768, 65536, 350, 4096, 2048)

  bp_rejected = array_filled(1, 0)
  on_data(conn: async_io.AsyncTcpConn) -> Unit
    chunk = conn.take_read_buffer()
    if len(chunk) == 0
      return unit
    if chunk == "SHUTDOWN\n"
      _ = conn.queue_write("BYE\n")
      conn.close_after_write()
      cancel.cancel()
      return unit
    if strings.starts_with(chunk, "BP_TEST:")
      // Deliberately exceed max_write_buf (65536) to prove hard backpressure guard!
      mut big = "X"
      mut k = 0
      while k < 16
        big = big + big
        k = k + 1
      match conn.queue_write(big + "Z")
        Err(_)
          array_write(bp_rejected, 0, bp_rejected[0] + 1)
          _ = conn.queue_write("BP_OK\n")
          conn.close_after_write()
        Ok(_)
          abort("expected write backpressure rejection")
      return unit
    match conn.queue_write(chunk)
      Ok(_) => unit
      Err(_) => conn.close_now("backpressure")
    unit

  // Publish port atomically after listener + reactor are ready
  _ = io.write_atomic(port_file, number_text(port))

  stats = must(reactor.serve_tcp(listener, cfg, cancel, on_data, 15000), "serve_tcp")

  _ = must(listener.close(), "close_listener")
  _ = must(reactor.close(), "close_reactor_1")
  _ = must(reactor.close(), "close_reactor_2")

  // Verify strict deadline order of the 5 concurrent timers
  if t_len[0] != 5 or t_order[0] != 1 or t_order[1] != 2 or t_order[2] != 3 or t_order[3] != 4 or t_order[4] != 5
    abort("concurrent reactor timer order mismatch: len=" + number_text(t_len[0]) + " seq=" + number_text(t_order[0]) + "," + number_text(t_order[1]) + "," + number_text(t_order[2]) + "," + number_text(t_order[3]) + "," + number_text(t_order[4]))

  if bp_rejected[0] != 1
    abort("expected 1 backpressure rejection, got " + number_text(bp_rejected[0]))

  end_fds = count_open_fds()
  fd_leak = if base_fds >= 0 then end_fds - base_fds else 0
  if fd_leak != 0
    abort("FD leak detected: base=" + number_text(base_fds) + " end=" + number_text(end_fds))

  print("REACTOR_32_OK accepted=" + number_text(stats.accepted) + " closed=" + number_text(stats.closed) + " idle_closed=" + number_text(stats.idle_closed) + " bytes_read=" + number_text(stats.bytes_read) + " bytes_written=" + number_text(stats.bytes_written) + " ticks=" + number_text(stats.ticks) + " fd_leak=" + number_text(fd_leak))
  unit

main()
'''


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


def suite3_live_32_client_reactor(work: Path) -> dict[str, str]:
    print("[Suite 3/5] Live 32-client multiplexed Reactor TCP server (multi-chunk, trickle, HUP/RST, idle, timers, CancelToken)...", flush=True)
    exe = compile_thea(REACTOR_SERVER_SOURCE, "reactor_srv_32", work, release=True)
    port_file = work / "reactor_port.txt"

    proc = subprocess.Popen(
        [str(exe), str(port_file)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.time() + 5.0
        port = 0
        while time.time() < deadline:
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=2)
                raise AssertionError(f"Reactor server exited early rc={proc.returncode}\n{out}\n{err}")
            try:
                txt = port_file.read_text(encoding="utf-8").strip()
                if txt:
                    port = int(txt)
                    break
            except (FileNotFoundError, PermissionError, OSError, ValueError):
                pass
            time.sleep(0.01)
        assert port > 0, "Reactor server did not publish listening port"

        start_barrier = threading.Barrier(38)  # 32 echo + 4 RST + 1 idle + 1 backpressure
        errors: list[str] = []
        echo_ok = [0]
        lock = threading.Lock()

        def run_multichunk_client(cid: int) -> None:
            try:
                payload = (f"C{cid:02d}-" + hashlib.sha256(f"seed-{cid}".encode()).hexdigest() + "|").encode() * (60 + (cid % 5) * 30)
                with socket.create_connection(("127.0.0.1", port), timeout=6.0) as s:
                    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    start_barrier.wait(timeout=5.0)
                    # Send in fragmented chunks while reading concurrently via receiver thread
                    recv_buf: list[bytes] = []
                    recv_err: list[Exception] = []

                    def reader() -> None:
                        try:
                            recv_buf.append(_recv_exact(s, len(payload)))
                        except Exception as exc:
                            recv_err.append(exc)

                    rt = threading.Thread(target=reader)
                    rt.start()
                    off = 0
                    step = 517 + (cid * 31) % 700
                    while off < len(payload):
                        s.sendall(payload[off:off + step])
                        off += step
                        if (off // step) % 3 == 0:
                            time.sleep(0.002)
                    rt.join(timeout=6.0)
                    if recv_err:
                        raise recv_err[0]
                    got = recv_buf[0] if recv_buf else b""
                    if got != payload:
                        raise AssertionError(f"client {cid} payload mismatch: got {len(got)}B vs want {len(payload)}B")
                with lock:
                    echo_ok[0] += 1
            except Exception as exc:
                with lock:
                    errors.append(f"multichunk[{cid}]: {exc}")

        def run_trickle_client(cid: int) -> None:
            try:
                chunks = [f"TRICKLE-{cid:02d}-{k:02d}!\n".encode() for k in range(10)]
                payload = b"".join(chunks)
                with socket.create_connection(("127.0.0.1", port), timeout=6.0) as s:
                    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    start_barrier.wait(timeout=5.0)
                    got = bytearray()
                    for ch in chunks:
                        s.sendall(ch)
                        time.sleep(0.008)
                        got.extend(_recv_exact(s, len(ch)))
                    if bytes(got) != payload:
                        raise AssertionError(f"trickle {cid} mismatch")
                with lock:
                    echo_ok[0] += 1
            except Exception as exc:
                with lock:
                    errors.append(f"trickle[{cid}]: {exc}")

        def run_halfclose_client(cid: int) -> None:
            try:
                payload = (f"HALFCLOSE-{cid:02d}-" + "Z" * 100 + "\n").encode() * 25
                with socket.create_connection(("127.0.0.1", port), timeout=6.0) as s:
                    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    start_barrier.wait(timeout=5.0)
                    s.sendall(payload)
                    s.shutdown(socket.SHUT_WR)
                    got = bytearray()
                    while True:
                        chunk = s.recv(4096)
                        if not chunk:
                            break
                        got.extend(chunk)
                    if bytes(got) != payload:
                        raise AssertionError(f"halfclose {cid} mismatch: got {len(got)}B vs {len(payload)}B")
                with lock:
                    echo_ok[0] += 1
            except Exception as exc:
                with lock:
                    errors.append(f"halfclose[{cid}]: {exc}")

        def run_rst_client(rid: int) -> None:
            try:
                s = socket.create_connection(("127.0.0.1", port), timeout=5.0)
                start_barrier.wait(timeout=5.0)
                s.sendall(f"ABRUPT_RST_{rid}".encode())
                # Force hard TCP RST on close (SO_LINGER onoff=1, linger=0)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("HH" if IS_WIN else "ii", 1, 0))
                s.close()
            except Exception as exc:
                with lock:
                    errors.append(f"rst[{rid}]: {exc}")

        def run_idle_client() -> None:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=5.0) as s:
                    start_barrier.wait(timeout=5.0)
                    s.settimeout(2.0)
                    # Wait for server idle_timeout_ms (350ms) to cleanly close our socket
                    data = s.recv(64)
                    if data != b"":
                        raise AssertionError(f"idle client got unexpected bytes: {data!r}")
            except Exception as exc:
                with lock:
                    errors.append(f"idle: {exc}")

        def run_backpressure_client() -> None:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=5.0) as s:
                    start_barrier.wait(timeout=5.0)
                    s.sendall(b"BP_TEST:trigger")
                    got = _recv_exact(s, 6)
                    if got != b"BP_OK\n":
                        raise AssertionError(f"backpressure client got {got!r}")
            except Exception as exc:
                with lock:
                    errors.append(f"bp: {exc}")

        t0 = time.perf_counter()
        threads: list[threading.Thread] = []
        for i in range(20):
            threads.append(threading.Thread(target=run_multichunk_client, args=(i,)))
        for i in range(20, 28):
            threads.append(threading.Thread(target=run_trickle_client, args=(i,)))
        for i in range(28, 32):
            threads.append(threading.Thread(target=run_halfclose_client, args=(i,)))
        for r_i in range(4):
            threads.append(threading.Thread(target=run_rst_client, args=(r_i,)))
        threads.append(threading.Thread(target=run_idle_client))
        threads.append(threading.Thread(target=run_backpressure_client))

        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=10.0)
            assert not th.is_alive(), "Client thread hung!"

        assert not errors, "Client errors:\n" + "\n".join(errors)
        assert echo_ok[0] == 32, f"Expected 32/32 echo clients OK, got {echo_ok[0]}"

        # Ensure the 5 concurrent timers (max 140ms) have all fired, then trigger clean CancelToken shutdown
        with socket.create_connection(("127.0.0.1", port), timeout=5.0) as ctrl:
            ctrl.sendall(b"SHUTDOWN\n")
            try:
                _ = ctrl.recv(64)
            except OSError:
                pass

        out, err = proc.communicate(timeout=5.0)
        wall_ms = (time.perf_counter() - t0) * 1000.0
        assert proc.returncode == 0, f"Reactor server failed rc={proc.returncode}\nSTDOUT:\n{out}\nSTDERR:\n{err}"
        line = out.strip()
        assert line.startswith("REACTOR_32_OK "), f"Unexpected server output: {line!r}\n{err}"

        kv = dict(tok.split("=", 1) for tok in line.split()[1:])
        assert int(kv["accepted"]) >= 38, f"Expected >= 38 accepted clients: {kv}"
        assert int(kv["idle_closed"]) >= 1, f"Expected >= 1 idle timeout close: {kv}"
        assert int(kv["fd_leak"]) == 0, f"Expected 0 leaked fds: {kv}"
        kv["wall_ms"] = f"{wall_ms:.1f}"
        print(
            f"  [PASS] Suite 3: 32/32 exact echo + 4 RST + 1 idle + 1 backpressure + 5 ordered timers "
            f"(accepted={kv['accepted']}, bytes={kv['bytes_read']}B, ticks={kv['ticks']}, fd_leak=0, wall={wall_ms:.1f}ms)",
            flush=True,
        )
        return kv
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3)


REACTOR_HARDENING_SOURCE = r'''
import async_io
import net
import io
import time
import strings
from option import Result, Ok, Err

must[T](res: Result[T, String], label: String) -> T
  match res
    Ok(v) => v
    Err(e) => abort(label + " failed: " + e)

count_open_fds() -> Int
  match io.list_dir("/dev/fd")
    Ok(entries) => len(entries)
    Err(_)
      match io.list_dir("/proc/self/fd")
        Ok(entries) => len(entries)
        Err(_) => -1

main() -> Unit
  args = arguments()
  port_file = args[0]
  base_fds = count_open_fds()

  lst = must(net.tcp_listen("127.0.0.1", 0, 64), "h_listen")
  port = must(lst.local_port(), "h_port")
  mut r = must(async_io.reactor_new(), "h_reactor")
  cancel = async_io.cancel_token()
  _ = must(r.after_ms(12000, || cancel.cancel()), "h_watchdog")

  // max_conns=4 exercises listener pause/resume under 12 simultaneous clients;
  // max_read_buf=64 exercises exact read-buffer pause; max_write_buf=2097152 +
  // write_chunk_bytes=262144 exercises partial non-blocking send() + EAGAIN!
  cfg = async_io.TcpServerConfig(4, 64, 2097152, 250, 32, 262144)

  // Deterministic 2 MiB payload (2097152 bytes) with unique 16-byte blocks
  mut pat = ""
  mut i = 0
  while i < 4096
    pat = pat + (number_text(10000000 + i) + "_ABCDEF\n")
    i = i + 1
  mut big = pat
  mut k = 0
  while k < 5
    big = big + big
    k = k + 1

  exact_cap_ok = array_filled(1, 0)
  on_data = |conn: async_io.AsyncTcpConn| -> Unit
    buf = conn.read_buffer()
    if strings.starts_with(buf, "SLOWLORIS_FILL")
      // Deliberately leave bytes unconsumed so read_buf hits exact max_read_buf=64
      if conn.pending_read_bytes() > 64
        abort("read_buf exceeded max_read_buf=64")
      return unit
    chunk = conn.take_read_buffer()
    if len(chunk) == 0
      return unit
    if chunk == "STOP\n"
      _ = conn.queue_write("OK\n")
      conn.close_after_write()
      cancel.cancel()
      return unit
    if chunk == "BIG2M\n"
      // Exact max_write_buf (2097152 == max_write_buf) MUST succeed,
      // and queuing 1 more byte (> max_write_buf) MUST fail!
      _ = must(conn.queue_write(big), "exact_max_write")
      match conn.queue_write("X")
        Err(_) => array_write(exact_cap_ok, 0, exact_cap_ok[0] + 1)
        Ok(_) => abort("queue_write > max_write_buf unexpectedly succeeded")
      conn.close_after_write()
      return unit
    _ = conn.queue_write(chunk)
    conn.close_after_write()
    unit

  _ = io.write_atomic(port_file, number_text(port))
  stats = must(r.serve_tcp(lst, cfg, cancel, on_data, 15000), "h_serve")
  _ = must(lst.close(), "h_lst_close")
  _ = must(r.close(), "h_r_close")

  if exact_cap_ok[0] != 1
    abort("expected 1 exact max_write_buf boundary check, got " + number_text(exact_cap_ok[0]))
  end_fds = count_open_fds()
  fd_leak = if base_fds >= 0 then end_fds - base_fds else 0
  if fd_leak != 0
    abort("FD leak in hardening server: " + number_text(fd_leak))
  print("HARDEN_OK accepted=" + number_text(stats.accepted) + " closed=" + number_text(stats.closed) + " idle_closed=" + number_text(stats.idle_closed) + " ticks=" + number_text(stats.ticks) + " fd_leak=0")
  unit

main()
'''


def suite3b_partial_write_and_max_conns(work: Path) -> None:
    print("[Suite 3b/5] Partial non-blocking write integrity (2 MiB slow reader) + max_conns=4 pause/resume + Slowloris...", flush=True)
    exe = compile_thea(REACTOR_HARDENING_SOURCE, "reactor_harden", work, release=True)
    port_file = work / "harden_port.txt"
    proc = subprocess.Popen(
        [str(exe), str(port_file)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.time() + 5.0
        port = 0
        while time.time() < deadline:
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=2)
                raise AssertionError(f"Hardening server exited early rc={proc.returncode}\n{out}\n{err}")
            try:
                txt = port_file.read_text(encoding="utf-8").strip()
                if txt:
                    port = int(txt)
                    break
            except (FileNotFoundError, PermissionError, OSError, ValueError):
                pass
            time.sleep(0.01)
        assert port > 0, "Hardening server did not publish port"

        # 1. 2 MiB slow-reader partial-write test + exact max_write_buf boundary
        pat = b"".join(f"{10000000 + i}_ABCDEF\n".encode() for i in range(4096))
        want = pat * 32
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(6.0)
            # Set SO_RCVBUF BEFORE connect() per POSIX TCP so SYN advertises the
            # real window scale (setting tiny SO_RCVBUF after connect() on Linux
            # triggers 50ms/segment zero-window probes on 64 KiB loopback MTU).
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 16384 if sys.platform == "linux" else 4096)
            s.connect(("127.0.0.1", port))
            s.sendall(b"BIG2M\n")
            time.sleep(0.15)
            got = bytearray()
            while True:
                chunk = s.recv(4096 if sys.platform == "linux" else 2048)
                if not chunk:
                    break
                got.extend(chunk)
        assert len(got) == len(want) and bytes(got) == want, (
            f"2 MiB partial-write stream corrupted: got {len(got)}B vs want {len(want)}B"
        )

        # 2. max_conns=4 listener pause/resume with 12 simultaneous clients
        errors: list[str] = []
        ok_count = [0]
        lock = threading.Lock()
        barrier = threading.Barrier(12)

        def run_burst(idx: int) -> None:
            try:
                msg = f"BURST-{idx:02d}-PAYLOAD\n".encode()
                barrier.wait(timeout=5.0)
                with socket.create_connection(("127.0.0.1", port), timeout=6.0) as s:
                    s.sendall(msg)
                    got_b = _recv_exact(s, len(msg))
                    if got_b != msg:
                        raise AssertionError(f"burst[{idx}] got {got_b!r} want {msg!r}")
                with lock:
                    ok_count[0] += 1
            except Exception as exc:
                with lock:
                    errors.append(f"burst[{idx}]: {exc}")

        bthreads = [threading.Thread(target=run_burst, args=(i,)) for i in range(12)]
        for th in bthreads:
            th.start()
        for th in bthreads:
            th.join(timeout=8.0)
            assert not th.is_alive(), "max_conns burst client hung (listener pause/resume deadlock!)"
        assert not errors, "max_conns burst errors: " + "; ".join(errors)
        assert ok_count[0] == 12, f"Expected 12/12 burst clients, got {ok_count[0]}"

        # 3. Slowloris read_buf=64 fill + idle timeout reap
        with socket.create_connection(("127.0.0.1", port), timeout=5.0) as slow:
            slow.settimeout(2.0)
            slow.sendall(b"SLOWLORIS_FILL")
            time.sleep(0.02)
            # Fill beyond max_read_buf=64; server pauses reads cleanly and reaps via idle_timeout_ms=250.
            # Per TCP semantics, closing a socket with unread kernel recv bytes sends RST (or FIN if drained).
            slow.sendall(b"A" * 128)
            try:
                eof = slow.recv(64)
                assert eof == b"", f"Expected idle reap EOF/RST for Slowloris client, got {eof!r}"
            except ConnectionResetError:
                pass

        # 4. Clean shutdown
        with socket.create_connection(("127.0.0.1", port), timeout=5.0) as ctrl:
            ctrl.sendall(b"STOP\n")
            _ = _recv_exact(ctrl, 3)

        out, err = proc.communicate(timeout=5.0)
        assert proc.returncode == 0, f"Hardening server failed rc={proc.returncode}\n{out}\n{err}"
        line = out.strip()
        assert line.startswith("HARDEN_OK "), f"Unexpected output: {line!r}\n{err}"
        hkv = dict(tok.split("=", 1) for tok in line.split()[1:])
        assert int(hkv["idle_closed"]) >= 1, f"Expected Slowloris idle reap: {hkv}"
        assert int(hkv["ticks"]) < 400, f"Excessive ticks (possible CPU spin while read-paused/write-idle): {hkv}"
        print(f"  [PASS] Suite 3b: 2 MiB partial-write exact + 12/12 max_conns=4 pause/resume + Slowloris ({line})", flush=True)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3)


# ============================================================================
# Suite 4: Multi-Threaded Data-Parallel Concurrency, Determinism & Speedup
# ============================================================================
PARALLEL_SOURCE = r'''
import tasks
import time
from option import Some, None

mix_int(x: Int) -> Int
  mut v = wrapping_add(x, 1234567)
  v = wrapping_mul(v ^ (v >> 13), 2654435761)
  v ^ (v >> 16)

// Deterministic compute-bound FP64 transform (exact same operations serial vs parallel)
heavy_fp(x: Float) -> Float
  mut acc = x * 0.0001 + 0.5
  mut k = 0
  while k < 48
    acc = sin(acc) * cos(acc * 0.5 + 0.25) + 0.375
    k = k + 1
  acc

light_fp(x: Float) -> Float
  (x * 1.25 + 0.5) * 0.5

make_int_list(n: Int) -> List[Int]
  mut b: List[Int] = buffer()
  mut i = 0
  while i < n
    b = buffer_push(b, i * 3 - 7)
    i = i + 1
  list_compact(freeze(b))

make_float_array(n: Int) -> Array[Float]
  a = array_filled(n, 0.0)
  mut i = 0
  while i < n
    array_write(a, i, Float(i % 97 - 48) * 0.125)
    i = i + 1
  a

verify_n(n: Int) -> Unit
  xs_l = make_int_list(n)
  xs_a = array_filled(n, 0)
  mut i = 0
  while i < n
    array_write(xs_a, i, i * 3 - 7)
    i = i + 1
  xf_a = make_float_array(n)

  // Serial references
  ser_i = array_filled(n, 0)
  ser_f = array_filled(n, 0.0)
  mut ser_sum_i = 42
  mut ser_sum_f = 0.0
  i = 0
  while i < n
    vi = mix_int(xs_a[i])
    vf = light_fp(xf_a[i])
    array_write(ser_i, i, vi)
    array_write(ser_f, i, vf)
    ser_sum_i = ser_sum_i + ((i * 7 - 3) % 101)
    ser_sum_f = ser_sum_f + Float(i % 16) * 0.125
    i = i + 1

  // Reference float reduce at workers=1 for bit-exact multi-worker comparison
  red_f_1 = tasks.parallel_reduce_float(n, 1, |idx: Int| Float((idx * 17) % 131 - 65) / 13.0)

  for w in [-1, 0, 1, 2, 4, 8, 64]
    // 1. parallel_map_int (List[Int])
    ml = tasks.parallel_map_int(xs_l, w, mix_int)
    if len(ml) != n
      abort("parallel_map_int bad len")
    i = 0
    while i < n
      if ml[i] != ser_i[i]
        abort("parallel_map_int mismatch at n=" + number_text(n) + " w=" + number_text(w) + " i=" + number_text(i))
      i = i + 1

    // 2. parallel_map_int_array (Array[Int])
    ma = tasks.parallel_map_int_array(xs_a, w, mix_int)
    if len(ma) != n
      abort("parallel_map_int_array bad len")
    i = 0
    while i < n
      if ma[i] != ser_i[i]
        abort("parallel_map_int_array mismatch")
      i = i + 1

    // 3. parallel_map_float (Array[Float]) - bit-exact f64_bits check!
    mf = tasks.parallel_map_float(xf_a, w, light_fp)
    if len(mf) != n
      abort("parallel_map_float bad len")
    i = 0
    while i < n
      if f64_bits(mf[i]) != f64_bits(ser_f[i])
        abort("parallel_map_float bit mismatch")
      i = i + 1

    // 4. parallel_reduce_int
    ri = tasks.parallel_reduce_int(n, w, 42, |idx: Int| (idx * 7 - 3) % 101)
    if ri != ser_sum_i
      abort("parallel_reduce_int mismatch at n=" + number_text(n) + " w=" + number_text(w))

    // 5. parallel_reduce_float (exact dyadic matches serial, non-dyadic is bit-exact across ALL workers!)
    rf_dyadic = tasks.parallel_reduce_float(n, w, |idx: Int| Float(idx % 16) * 0.125)
    if f64_bits(rf_dyadic) != f64_bits(ser_sum_f)
      abort("parallel_reduce_float dyadic mismatch at n=" + number_text(n) + " w=" + number_text(w))
    rf_nd = tasks.parallel_reduce_float(n, w, |idx: Int| Float((idx * 17) % 131 - 65) / 13.0)
    if f64_bits(rf_nd) != f64_bits(red_f_1)
      abort("parallel_reduce_float not bit-exact across workers at n=" + number_text(n) + " w=" + number_text(w))

    // 6. parallel_for_chunks
    chk_out = array_filled(n, 0)
    chk_body = |lo: Int, hi: Int| -> Unit
      mut j = lo
      while j < hi
        array_write(chk_out, j, mix_int(xs_a[j]))
        j = j + 1
      unit
    tasks.parallel_for_chunks(n, w, chk_body)
    i = 0
    while i < n
      if chk_out[i] != ser_i[i]
        abort("parallel_for_chunks mismatch")
      i = i + 1
  unit

test_barriers(hw: Int) -> Int
  bw = if hw >= 4 then 4 elif hw >= 2 then 2 else 1
  if bw < 2
    return 1

  // Barrier 1: prove parallel_for_range executes simultaneously on bw OS threads!
  b1 = atomic_i64(0)
  bar1 = |idx: Int| -> Unit
    _ = atomic_fetch_add(b1, 1)
    while atomic_load(b1) < bw
      cpu_relax()
    unit
  tasks.parallel_for_range(0, bw, bw, bar1)
  if atomic_load(b1) != bw
    abort("parallel_for_range barrier failed")

  // Barrier 2: prove parallel_for_chunks executes simultaneously on bw OS threads!
  b2 = atomic_i64(0)
  bar2 = |lo: Int, hi: Int| -> Unit
    _ = atomic_fetch_add(b2, 1)
    while atomic_load(b2) < bw
      cpu_relax()
    unit
  tasks.parallel_for_chunks(bw, bw, bar2)
  if atomic_load(b2) != bw
    abort("parallel_for_chunks barrier failed")

  // Barrier 3: prove parallel_reduce_int executes simultaneously on bw OS threads!
  b3 = atomic_i64(0)
  bar3 = |idx: Int| -> Int
    _ = atomic_fetch_add(b3, 1)
    while atomic_load(b3) < bw
      cpu_relax()
    idx + 1
  r3 = tasks.parallel_reduce_int(bw, bw, 100, bar3)
  want3 = 100 + (bw * (bw + 1)) / 2
  if r3 != want3 or atomic_load(b3) != bw
    abort("parallel_reduce_int barrier failed")

  // Barrier 4: prove parallel_map_int executes simultaneously on bw OS threads!
  b4 = atomic_i64(0)
  mut in4: List[Int] = []
  mut k = 0
  while k < bw
    in4 = in4 + [k + 10]
    k = k + 1
  bar4 = |x: Int| -> Int
    _ = atomic_fetch_add(b4, 1)
    while atomic_load(b4) < bw
      cpu_relax()
    x * 2
  out4 = tasks.parallel_map_int(in4, bw, bar4)
  if atomic_load(b4) != bw or len(out4) != bw or out4[0] != 20 or out4[bw - 1] != (bw + 9) * 2
    abort("parallel_map_int barrier failed")

  bw

main() -> Unit
  args = arguments()
  run_bench = len(args) > 0 and args[0] == "bench"
  hw = tasks.hardware_threads()
  if hw < 1
    abort("hardware_threads < 1")

  // 1. Backwards compatibility: existing tasks.parallel_map + cooperative Task APIs
  seq_state = array_filled(1, 0)
  seq_fn = |s: String| -> String
    i = seq_state[0]
    array_write(seq_state, 0, i + 1)
    s + number_text(i)
  compat = tasks.parallel_map(["a", "b", "c", "d"], 8, seq_fn)
  if compat != ["a0", "b1", "c2", "d3"] or seq_state[0] != 4
    abort("tasks.parallel_map backwards-compat broken")
  ja = tasks.block_on(tasks.join_all([tasks.ready(10), tasks.ready(20), tasks.ready(30)]))
  if ja != [10, 20, 30]
    abort("tasks.join_all backwards-compat broken")
  ch = tasks.int_channel(4)
  _ = tasks.block_on(ch.send(77))
  got_ch = tasks.block_on(ch.recv())
  ch.release()
  match got_ch
    Some(v)
      if v != 77
        abort("tasks.AsyncChannel backwards-compat value mismatch")
    None()
      abort("tasks.AsyncChannel backwards-compat missing value")

  // 1b. Captured-value closures in parallel_map_int / parallel_map_float / parallel_reduce_*
  cap_scale = 3.5
  cap_bias = 19
  cap_i = tasks.parallel_map_int([1, 2, 3, 4, 5, 6, 7, 8], 4, |x: Int| x * cap_bias + 1)
  if cap_i[0] != 20 or cap_i[7] != 153
    abort("captured closure parallel_map_int failed")
  cap_f = tasks.parallel_map_float(Array([1.0, 2.0, 4.0, 8.0]), 4, |x: Float| x * cap_scale)
  if cap_f[0] != 3.5 or cap_f[3] != 28.0
    abort("captured closure parallel_map_float failed")
  if tasks.parallel_reduce_int(100, 4, 0, |i: Int| i + cap_bias) != 4950 + 1900
    abort("captured closure parallel_reduce_int failed")
  if tasks.parallel_reduce_float(8, 4, |i: Int| Float(i) * cap_scale) != 28.0 * 3.5
    abort("captured closure parallel_reduce_float failed")

  // 2. Rope-backed List[Int] and List[Float] (must compact safely before parallel dispatch!)
  rope_i = [1, 2, 3, 4] + [5, 6, 7, 8] + [9, 10, 11, 12] + [13, 14, 15, 16]
  rope_im = tasks.parallel_map_int(rope_i, 4, |x: Int| x * x + 1)
  if len(rope_im) != 16 or rope_im[0] != 2 or rope_im[15] != 257
    abort("rope parallel_map_int failed")
  rope_f = [1.0, 2.0, 3.0, 4.0] + [5.0, 6.0, 7.0, 8.0]
  rope_fm = tasks.parallel_map_float_list(rope_f, 4, |x: Float| x * 2.5)
  if len(rope_fm) != 8 or rope_fm[0] != 2.5 or rope_fm[7] != 20.0
    abort("rope parallel_map_float_list failed")

  // 3. Negative bounds & reversed/empty range edge cases
  neg_arr = array_filled(1000, 0)
  neg_body = |idx: Int| -> Unit
    array_write(neg_arr, idx + 500, idx * 2)
    unit
  tasks.parallel_for_range(-500, 500, 4, neg_body)
  mut ni = 0
  while ni < 1000
    if neg_arr[ni] != (ni - 500) * 2
      abort("negative bounds parallel_for_range mismatch")
    ni = ni + 1
  // Reversed / empty bounds must be no-ops
  touched = atomic_i64(0)
  touch_idx = |idx: Int| -> Unit
    _ = atomic_fetch_add(touched, 1)
    unit
  touch_chunk = |lo: Int, hi: Int| -> Unit
    _ = atomic_fetch_add(touched, 1)
    unit
  tasks.parallel_for_range(10, 5, 4, touch_idx)
  tasks.parallel_for_range(-5, -5, 4, touch_idx)
  tasks.parallel_for_chunks(-10, 4, touch_chunk)
  if atomic_load(touched) != 0
    abort("empty/reversed range should not execute body")
  neg_sum = tasks.parallel_reduce_int_range(-100, -10, 4, 5, |idx: Int| idx)
  // Sum of -100..-11 = -(100+11)*90/2 = -4995; +5 = -4990
  if neg_sum != -4990
    abort("negative range reduce mismatch: " + number_text(neg_sum))
  if tasks.parallel_reduce_int_range(5, -5, 4, 77, |idx: Int| idx) != 77
    abort("empty range reduce_int mismatch")
  if tasks.parallel_reduce_float_range(5, -5, 4, |idx: Int| Float(idx)) != 0.0
    abort("empty range reduce_float mismatch")

  // 3b. Overflow bounds [INT64_MIN, 0) and [INT64_MIN, INT64_MAX), chunk_size edges,
  //     and huge workers=1000000 clamping without spawning 1M threads!
  int_min = -9223372036854775807 - 1
  int_max = 9223372036854775807
  ovf_chunks = atomic_i64(0)
  ovf_cb = |lo: Int, hi: Int| -> Unit
    if hi <= lo
      abort("invalid chunk lo >= hi")
    _ = atomic_fetch_add(ovf_chunks, 1)
    unit
  tasks.parallel_for_chunks_range(int_min, 0, 4611686018427387904, 1, ovf_cb)
  if atomic_load(ovf_chunks) != 2
    abort("[INT64_MIN, 0) chunk count mismatch: " + number_text(atomic_load(ovf_chunks)))
  atomic_store(ovf_chunks, 0)
  tasks.parallel_for_chunks_range(int_min, int_max, 4611686018427387904, 1000000, ovf_cb)
  if atomic_load(ovf_chunks) != 4
    abort("[INT64_MIN, INT64_MAX) chunk count mismatch: " + number_text(atomic_load(ovf_chunks)))
  // Negative and oversized chunk_size edge cases
  chk_sum = atomic_i64(0)
  chk_add = |lo: Int, hi: Int| -> Unit
    _ = atomic_fetch_add(chk_sum, hi - lo)
    unit
  tasks.parallel_for_chunks_range(0, 100, -10, 1000000, chk_add)
  tasks.parallel_for_chunks_range(0, 100, 1000000, 1000000, chk_add)
  if atomic_load(chk_sum) != 200
    abort("chunk_size edge sum mismatch")

  // 3c. IEEE-754 bit-exact determinism of parallel_reduce_float under -0.0, NaN, +Inf, -Inf
  nz_1 = tasks.parallel_reduce_float(1, 1, |idx: Int| -0.0)
  nan_v = 0.0 / 0.0
  inf_p = 1.0 / 0.0
  inf_n = -1.0 / 0.0
  nan_ref = tasks.parallel_reduce_float(300, 1, |idx: Int| if idx == 173 then nan_v else Float(idx) * 0.25)
  inf_ref = tasks.parallel_reduce_float(300, 1, |idx: Int| if idx == 100 then inf_p else Float(idx))
  ninf_ref = tasks.parallel_reduce_float(300, 1, |idx: Int| if idx == 100 then inf_n else Float(idx))
  both_inf_ref = tasks.parallel_reduce_float(300, 1, |idx: Int| if idx == 10 then inf_p elif idx == 250 then inf_n else 1.0)
  neg_rng_ref = tasks.parallel_reduce_float_range(-400, -50, 1, |idx: Int| Float(idx) / 7.0)
  for w_ieee in [-1, 0, 1, 2, 4, 8, 1000000]
    if f64_bits(tasks.parallel_reduce_float(257, w_ieee, |idx: Int| -0.0)) != f64_bits(nz_1)
      abort("parallel_reduce_float -0.0 mismatch at w=" + number_text(w_ieee))
    if f64_bits(tasks.parallel_reduce_float(300, w_ieee, |idx: Int| if idx == 173 then nan_v else Float(idx) * 0.25)) != f64_bits(nan_ref)
      abort("parallel_reduce_float NaN mismatch at w=" + number_text(w_ieee))
    if f64_bits(tasks.parallel_reduce_float(300, w_ieee, |idx: Int| if idx == 100 then inf_p else Float(idx))) != f64_bits(inf_ref)
      abort("parallel_reduce_float +Inf mismatch at w=" + number_text(w_ieee))
    if f64_bits(tasks.parallel_reduce_float(300, w_ieee, |idx: Int| if idx == 100 then inf_n else Float(idx))) != f64_bits(ninf_ref)
      abort("parallel_reduce_float -Inf mismatch at w=" + number_text(w_ieee))
    if f64_bits(tasks.parallel_reduce_float(300, w_ieee, |idx: Int| if idx == 10 then inf_p elif idx == 250 then inf_n else 1.0)) != f64_bits(both_inf_ref)
      abort("parallel_reduce_float +Inf+(-Inf) mismatch at w=" + number_text(w_ieee))
    if f64_bits(tasks.parallel_reduce_float_range(-400, -50, w_ieee, |idx: Int| Float(idx) / 7.0)) != f64_bits(neg_rng_ref)
      abort("parallel_reduce_float_range negative mismatch at w=" + number_text(w_ieee))

  // 3d. 100-call pool lifecycle/leak test + huge workers=1000000 map/reduce checks
  pool_xs = make_float_array(512)
  mut pk = 0
  while pk < 100
    po = tasks.parallel_map_float(pool_xs, 4, light_fp)
    if f64_bits(po[0]) != f64_bits(light_fp(pool_xs[0])) or f64_bits(po[511]) != f64_bits(light_fp(pool_xs[511]))
      abort("100-call pool map mismatch at iter=" + number_text(pk))
    pk = pk + 1
  m_1m_i = tasks.parallel_map_int([1, 2, 3, 4, 5, 6, 7, 8], 1000000, |x: Int| x * 5)
  if len(m_1m_i) != 8 or m_1m_i[7] != 40
    abort("workers=1000000 parallel_map_int failed")
  m_1m_f = tasks.parallel_map_float(pool_xs, 1000000, light_fp)
  if f64_bits(m_1m_f[511]) != f64_bits(light_fp(pool_xs[511]))
    abort("workers=1000000 parallel_map_float failed")

  // 4. Exhaustive size & worker matrix (n = 0, 1, 7, 1000, 100000)
  verify_n(0)
  verify_n(1)
  verify_n(7)
  verify_n(1000)
  if run_bench
    verify_n(100000)
  else
    verify_n(4096)

  // 5. Prove genuine simultaneous multi-thread execution via W-way atomic barriers
  bw = test_barriers(hw)

  // 6. Optional multi-core wall-clock speedup benchmark (for release mode)
  if run_bench
    bn = 240000
    bxs = make_float_array(bn)
    // Warm up default thread pool
    _ = tasks.parallel_reduce_float(2048, 0, |idx: Int| heavy_fp(Float(idx)))

    t1_0 = time.monotonic_ns()
    m_serial = tasks.parallel_map_float(bxs, 1, heavy_fp)
    t1_1 = time.monotonic_ns()
    tpar_0 = time.monotonic_ns()
    m_par = tasks.parallel_map_float(bxs, 0, heavy_fp)
    tpar_1 = time.monotonic_ns()

    // Bit-exact check on all 240,000 FP64 outputs
    mut bi = 0
    while bi < bn
      if f64_bits(m_serial[bi]) != f64_bits(m_par[bi])
        abort("bench parallel_map_float bit mismatch at " + number_text(bi))
      bi = bi + 1

    r1_0 = time.monotonic_ns()
    red_ser = tasks.parallel_reduce_float(bn, 1, |idx: Int| heavy_fp(Float(idx)))
    r1_1 = time.monotonic_ns()
    rpar_0 = time.monotonic_ns()
    red_par = tasks.parallel_reduce_float(bn, 0, |idx: Int| heavy_fp(Float(idx)))
    rpar_1 = time.monotonic_ns()

    if f64_bits(red_ser) != f64_bits(red_par)
      abort("bench parallel_reduce_float bit mismatch")

    map_1_us = (t1_1 - t1_0) / 1000
    map_p_us = (tpar_1 - tpar_0) / 1000
    red_1_us = (r1_1 - r1_0) / 1000
    red_p_us = (rpar_1 - rpar_0) / 1000
    print("PARALLEL_OK hw=" + number_text(hw) + " barrier_threads=" + number_text(bw) + " map_1_us=" + number_text(map_1_us) + " map_p_us=" + number_text(map_p_us) + " red_1_us=" + number_text(red_1_us) + " red_p_us=" + number_text(red_p_us))
  else
    print("PARALLEL_OK hw=" + number_text(hw) + " barrier_threads=" + number_text(bw))
  unit

main()
'''


def suite4_parallel_concurrency(work: Path) -> tuple[Path, dict[str, str]]:
    print("[Suite 4/5] Multi-threaded parallel primitives (barriers, bit-exact determinism, edge cases, speedup)...", flush=True)
    exe = compile_thea(PARALLEL_SOURCE, "parallel_suite", work, release=True)
    res = run_cmd([str(exe), "bench"], timeout=60)
    line = res.stdout.strip()
    assert line.startswith("PARALLEL_OK "), f"Unexpected output: {line!r}\n{res.stderr}"
    kv = dict(tok.split("=", 1) for tok in line.split()[1:])
    hw = int(kv["hw"])
    bw = int(kv["barrier_threads"])
    map_1 = max(1, int(kv["map_1_us"]))
    map_p = max(1, int(kv["map_p_us"]))
    red_1 = max(1, int(kv["red_1_us"]))
    red_p = max(1, int(kv["red_p_us"]))
    map_speedup = map_1 / map_p
    red_speedup = red_1 / red_p
    if hw >= 2:
        assert bw >= 2, f"Expected multi-thread barrier >= 2 on hw={hw}, got {bw}"
    if hw >= 4:
        assert map_speedup >= 1.5, f"Expected >= 1.5x map speedup on {hw} cores, got {map_speedup:.2f}x ({map_1}us vs {map_p}us)"
        assert red_speedup >= 1.5, f"Expected >= 1.5x reduce speedup on {hw} cores, got {red_speedup:.2f}x ({red_1}us vs {red_p}us)"
    kv["map_speedup"] = f"{map_speedup:.2f}x"
    kv["red_speedup"] = f"{red_speedup:.2f}x"
    print(
        f"  [PASS] Suite 4: hw={hw}, barrier={bw} simultaneous OS threads, "
        f"map speedup={map_speedup:.2f}x ({map_1/1000:.1f}ms->{map_p/1000:.1f}ms), "
        f"reduce speedup={red_speedup:.2f}x ({red_1/1000:.1f}ms->{red_p/1000:.1f}ms), 100% bit-exact",
        flush=True,
    )
    return exe, kv


# ============================================================================
# Suite 5: ThreadSanitizer (-fsanitize=thread) + 20x Concurrency Stress Runs
# ============================================================================
def suite5_tsan_and_stress(work: Path, rel_exe: Path) -> str:
    print("[Suite 5/5] ThreadSanitizer (-fsanitize=thread) + 20x concurrent stress runs...", flush=True)

    # 5a. 20x consecutive release stress runs
    for run_i in range(20):
        r = run_cmd([str(rel_exe)], timeout=30)
        assert r.stdout.strip().startswith("PARALLEL_OK "), f"Stress run {run_i + 1}/20 failed: {r.stdout!r}"

    # 5b. Full ThreadSanitizer build & execution (LLVM IR + runtime C sources compiled with -fsanitize=thread)
    tsan_status = "skipped"
    if not IS_WIN:
        clang = find_clang()
        # Probe TSan runtime availability on host clang
        probe_c = work / "tsan_probe.c"
        probe_exe = work / "tsan_probe"
        probe_c.write_text("#include <pthread.h>\nint main(void){return 0;}\n", encoding="utf-8")
        pr = subprocess.run([clang, "-fsanitize=thread", "-O1", "-g", str(probe_c), "-o", str(probe_exe)],
                            capture_output=True, text=True)
        if pr.returncode == 0:
            src = work / "parallel_suite.th"
            ll = work / "parallel_suite_tsan.ll"
            run_cmd([str(COMPILER), "llvm", str(src), str(ll), "library", TRIPLE, "speed"])
            rt_dir = ROOT / "src/compiler/codegen/llvm/runtime"
            ffi_dir = ROOT / "src/bridge/ffi"
            c_sources = [
                rt_dir / "thea_llvm_runtime.c",
                ffi_dir / "callback_scope.c",
                ffi_dir / "threads.c",
                ffi_dir / "sys.c",
                ROOT / "library/memory/owned_buffer.c",
                ROOT / "library/memory/arena.c",
            ]
            tsan_objs: list[str] = []
            for cs in c_sources:
                obj = work / (cs.stem + "_tsan.o")
                run_cmd([
                    clang, "-std=c11", "-O1", "-g", "-fsanitize=thread",
                    "-fno-omit-frame-pointer", f"-I{ffi_dir}",
                    "-c", str(cs), "-o", str(obj),
                ])
                tsan_objs.append(str(obj))
            ll_obj = work / "parallel_suite_tsan.o"
            run_cmd([
                clang, "-O1", "-g", "-fsanitize=thread",
                "-Wno-override-module", "-ffp-contract=off", "-fno-fast-math",
                "-c", str(ll), "-o", str(ll_obj),
            ])
            tsan_exe = work / "parallel_suite_tsan"
            extra_libs = ["-lm", "-lpthread"]
            if IS_MAC:
                extra_libs += ["-framework", "Security", "-framework", "CoreFoundation"]
            elif IS_LINUX:
                extra_libs += ["-ldl"]
            run_cmd([
                clang, "-O1", "-g", "-fsanitize=thread",
                str(ll_obj), *tsan_objs, *extra_libs, "-o", str(tsan_exe),
            ])
            tsan_env = dict(os.environ)
            tsan_env["TSAN_OPTIONS"] = "halt_on_error=1:second_deadlock_stack=1"
            tres = run_cmd([str(tsan_exe)], timeout=60, env=tsan_env)
            assert tres.stdout.strip().startswith("PARALLEL_OK "), f"TSan run bad output: {tres.stdout!r}\n{tres.stderr}"
            assert "ThreadSanitizer" not in tres.stderr, f"TSan reported warnings:\n{tres.stderr}"
            tsan_status = "PASS (0 data races)"
        else:
            tsan_status = f"unavailable ({pr.stderr.strip()[:80]})"

        # 5c. AddressSanitizer + UBSan on reactor core (kqueue/epoll/timers/buffers)
        probe_asan = work / "asan_probe"
        pa = subprocess.run(
            [clang, "-fsanitize=address,undefined", "-fno-sanitize-recover=all", "-O1", "-g", str(probe_c), "-o", str(probe_asan)],
            capture_output=True, text=True,
        )
        if pa.returncode == 0:
            rc_src = work / "reactor_core.th"
            rc_ll = work / "reactor_core_asan.ll"
            run_cmd([str(COMPILER), "llvm", str(rc_src), str(rc_ll), "library", TRIPLE, "speed"])
            rt_dir = ROOT / "src/compiler/codegen/llvm/runtime"
            ffi_dir = ROOT / "src/bridge/ffi"
            c_sources = [
                rt_dir / "thea_llvm_runtime.c",
                ffi_dir / "callback_scope.c",
                ffi_dir / "threads.c",
                ffi_dir / "sys.c",
                ROOT / "library/memory/owned_buffer.c",
                ROOT / "library/memory/arena.c",
            ]
            asan_objs: list[str] = []
            for cs in c_sources:
                obj = work / (cs.stem + "_asan.o")
                run_cmd([
                    clang, "-std=c11", "-O1", "-g", "-fsanitize=address,undefined",
                    "-fno-sanitize-recover=all", "-fno-omit-frame-pointer", f"-I{ffi_dir}",
                    "-c", str(cs), "-o", str(obj),
                ])
                asan_objs.append(str(obj))
            rc_obj = work / "reactor_core_asan.o"
            run_cmd([
                clang, "-O1", "-g", "-fsanitize=address,undefined",
                "-fno-sanitize-recover=all", "-Wno-override-module", "-ffp-contract=off", "-fno-fast-math",
                "-c", str(rc_ll), "-o", str(rc_obj),
            ])
            rc_exe = work / "reactor_core_asan"
            extra_libs = ["-lm", "-lpthread"]
            if IS_MAC:
                extra_libs += ["-framework", "Security", "-framework", "CoreFoundation"]
            elif IS_LINUX:
                extra_libs += ["-ldl"]
            run_cmd([
                clang, "-O1", "-g", "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
                str(rc_obj), *asan_objs, *extra_libs, "-o", str(rc_exe),
            ])
            ares = run_cmd([str(rc_exe)], timeout=40)
            assert ares.stdout.strip().startswith("CORE_REACTOR_OK "), f"ASan reactor run failed: {ares.stdout!r}\n{ares.stderr}"
            tsan_status += " + ASan/UBSan(reactor): PASS"

    print(f"  [PASS] Suite 5: 20/20 release stress runs clean + TSan: {tsan_status}", flush=True)
    return tsan_status


def main() -> None:
    tmp = ROOT / "build/tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="async-reactor-par-", dir=tmp) as td:
        work = Path(td)
        lib_count = suite1_stdlib_check_and_llvm(work)
        suite2_reactor_core(work)
        srv_kv = suite3_live_32_client_reactor(work)
        suite3b_partial_write_and_max_conns(work)
        par_exe, par_kv = suite4_parallel_concurrency(work)
        tsan_status = suite5_tsan_and_stress(work, par_exe)
    print(
        f"ASYNC_REACTOR_PARALLEL_OK "
        f"stdlib={lib_count}/{lib_count} "
        f"reactor_32=32/32(fd_leak=0,wall={srv_kv['wall_ms']}ms) "
        f"parallel_speedup=(map:{par_kv['map_speedup']},red:{par_kv['red_speedup']}) "
        f"tsan={tsan_status}",
        flush=True,
    )


if __name__ == "__main__":
    main()
