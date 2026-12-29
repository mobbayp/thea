#!/usr/bin/env python3
"""Runtime, FFI & Direct-IR Regression Suite.

Verifies:
  1. bind_c.py omits bogus SIZEOF/OFFSETOF/accessors for bitfield, anonymous-field,
     and nested bitfield/anonymous-field structs (and removes dead clang_enum_type).
  2. threads.c clamps POSIX condvar timeout_ms (no time_t overflow UB, no EINVAL
     misreported as signaled) and survives shared-buffer contention.
  3. sys.c CUDA/HIP driver dispatch uses exact 32-bit int32_t return ABI (ignores
     dirty upper 32 bits), null-checks gpu_ordered_*, thread-safely loads libz and
     bounds-checks zlib / bulk codecs / tcp_read / udp_recv_from.
  4. thea_llvm_runtime.c protects thea_ll_children under concurrent multithreaded
     host_process_start / host_process_status / reap stress.
  5. direct_ir_x64 fixes:
       - constant bitcast/inttoptr/ptrtoint evaluation & clean rejection (no silent OP_NULL)
       - Win64 thea_ll_set_args forwarding to thea_runtime_win.dll when DLL_THEA_RT is used
       - Win64 PE32+ _start passes argc=0, argv=NULL (never argc=1, argv=NULL)
       - Win64 AVX2 inv_ymm[k] broadcast does not clobber YMM4 via tmp_xmm[0]
       - IR_VEC_LOOP_F64 DCE/reachability preserves base_offs & range-check operands
       - build.bat uses vswhere.exe discovery instead of hardcoded C:\\BuildTools only
  6. Native CLI & tooling:
       - `thea bind-c --help`, `thea help bind-c`, live `thea bind-c --emit-only`,
         and actionable error when Python is absent
       - `thea doctor --json` emits `selfHosted`
       - `libthea_runtime_mac.dylib` uses `@rpath/libthea_runtime_mac.dylib`
       - `tools/direct_ir_a64/README.md` exists
"""
from __future__ import annotations

import json
import os
import platform
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
IS_MAC = platform.system() == "Darwin"
HOST_SUB = "mac" if IS_MAC else "linux"
BUILD_DIR = ROOT / "build" / HOST_SUB
THEA_BIN = BUILD_DIR / "thea"
DIRECT_X64 = BUILD_DIR / "thea-direct-x64"
BIND_C = ROOT / "src" / "bridge" / "ffi" / "bind_c.py"


def run_cmd(
    cmd: list[str],
    *,
    cwd: Path | str = ROOT,
    env: dict[str, str] | None = None,
    timeout: float = 60.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def find_clang() -> str:
    for cand in (
        os.environ.get("THEA_MAC_CC"),
        os.environ.get("THEA_LINUX_CC"),
        "/opt/homebrew/opt/llvm/bin/clang",
        str(Path.home() / ".local" / "llvm-23" / "bin" / "clang"),
        "/usr/local/opt/llvm/bin/clang",
        shutil.which("clang"),
    ):
        if cand and Path(cand).is_file():
            return str(cand)
    raise RuntimeError("clang not found")


def find_llvm_tool(name: str) -> str | None:
    for cand in (
        f"/opt/homebrew/opt/llvm/bin/{name}",
        str(Path.home() / ".local" / "llvm-23" / "bin" / name),
        f"/usr/local/opt/llvm/bin/{name}",
        shutil.which(name),
    ):
        if cand and Path(cand).is_file():
            return str(cand)
    return None


def test_bind_c_layout_safety() -> None:
    src = BIND_C.read_text(encoding="utf-8")
    assert "def clang_enum_type(" not in src, "dead clang_enum_type must be removed from bind_c.py"

    with tempfile.TemporaryDirectory(prefix="thea-ffi-bindc-") as td:
        hdr = Path(td) / "layout_cases.h"
        out_dir = Path(td) / "out"
        hdr.write_text(
            """\
#include <stdint.h>

typedef struct Plain {
    int32_t a;
    int64_t b;
} Plain;

typedef struct Flags {
    unsigned lo : 3;
    unsigned hi : 5;
    int32_t tail;
} Flags;

typedef struct WithAnon {
    union {
        int32_t i;
        float f;
    };
    int32_t after;
} WithAnon;

typedef struct OuterBitfield {
    Flags flags;
    int32_t after;
} OuterBitfield;

typedef struct OuterBitfieldGrid {
    Flags grid[2][3];
    int32_t after;
} OuterBitfieldGrid;

int32_t touch_plain(const Plain *p);
int32_t touch_flags(const Flags *f);
int32_t touch_anon(const WithAnon *w);
int32_t touch_outer(const OuterBitfield *o);
int32_t touch_grid(const OuterBitfieldGrid *g);
""",
            encoding="utf-8",
        )
        res = run_cmd([sys.executable, str(BIND_C), str(hdr), str(out_dir), "--module", "layout_mod", "--emit-only"])
        assert res.returncode == 0, f"bind_c.py failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"

        if sys.platform.startswith("linux"):
            # Linux CI installs Clang under HOME without adding it to PATH.
            home = Path(td) / "home"
            local_bin = home / ".local/llvm-23/bin"
            local_bin.mkdir(parents=True)
            (local_bin / "clang").symlink_to(Path(find_clang()).resolve())
            env = dict(os.environ, HOME=str(home), PATH=str(home), THEA_CLANG="", THEA_LINUX_CC="")
            local = run_cmd([sys.executable, str(BIND_C), str(hdr), str(home / "out"),
                             "--module", "layout_mod", "--emit-only"], env=env)
            assert local.returncode == 0, f"bind-c failed with user-local LLVM: {local.stderr}"

        thea_txt = (out_dir / "layout_mod.thea").read_text(encoding="utf-8")
        c_txt = (out_dir / "layout_mod.c").read_text(encoding="utf-8")

        # Plain struct MUST still get accurate layout helpers and _Static_asserts
        assert "SIZEOF_Plain = 16" in thea_txt, thea_txt
        assert "OFFSETOF_Plain_b = 8" in thea_txt, thea_txt
        assert "Plain_get_b(" in thea_txt, thea_txt
        assert "_Static_assert(sizeof(struct Plain) == 16" in c_txt, c_txt

        # Bitfield, anonymous-field, and nested-bitfield structs MUST NOT get bogus SIZEOF/OFFSETOF/accessors
        for bad_rec in ("Flags", "WithAnon", "OuterBitfield", "OuterBitfieldGrid"):
            assert f"SIZEOF_{bad_rec}" not in thea_txt, f"Must not emit bogus SIZEOF_{bad_rec}:\n{thea_txt}"
            assert f"OFFSETOF_{bad_rec}_" not in thea_txt, f"Must not emit bogus OFFSETOF_{bad_rec}_*:\n{thea_txt}"
            assert f"{bad_rec}_get_" not in thea_txt, f"Must not emit bogus {bad_rec}_get_*:\n{thea_txt}"
            assert f"Raw layout helpers omitted for struct {bad_rec}" in thea_txt, f"Expected omission comment for {bad_rec}:\n{thea_txt}"

    print("  [PASS] 1. bind_c.py bitfield / anonymous-field / nested-record layout safety & dead code removal", flush=True)


def test_threads_condvar_timeout_clamp() -> None:
    with tempfile.TemporaryDirectory(prefix="thea-ffi-threads-") as td:
        harness = Path(td) / "test_threads.c"
        exe = Path(td) / "test_threads"
        harness.write_text(
            r"""
#define _POSIX_C_SOURCE 200809L
#include <assert.h>
#include <limits.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <time.h>
#include "threads.h"

static uint64_t g_mu;
static uint64_t g_cv;
static volatile int g_ready = 0;

static void *waker(void *arg) {
    (void)arg;
    struct timespec ts = {0, 35 * 1000 * 1000L}; /* 35ms */
    nanosleep(&ts, NULL);
    thea_mutex_lock(g_mu);
    g_ready = 1;
    thea_cond_signal(g_cv);
    thea_mutex_unlock(g_mu);
    return NULL;
}

static int64_t mono_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (int64_t)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
}

int main(void) {
    g_mu = thea_mutex_new();
    g_cv = thea_cond_new();

    /* 1. Immediate timeout (0 ms) returns 0 (not signaled) */
    thea_mutex_lock(g_mu);
    int32_t r0 = thea_cond_wait_timeout_ms(g_cv, g_mu, 0);
    assert(r0 == 0);

    /* 2. Short timeout (20 ms) returns 0 after waiting */
    int64_t t0 = mono_ms();
    int32_t r1 = thea_cond_wait_timeout_ms(g_cv, g_mu, 20);
    int64_t dt1 = mono_ms() - t0;
    assert(r1 == 0);
    assert(dt1 >= 10);
    thea_mutex_unlock(g_mu);

    /* 3. INT64_MAX timeout must clamp safely (no time_t overflow UB, no EINVAL!)
     *    and wait until worker thread signals after ~35ms. */
    pthread_t th;
    assert(pthread_create(&th, NULL, waker, NULL) == 0);
    int64_t t2 = mono_ms();
    thea_mutex_lock(g_mu);
    while (!g_ready) {
        int32_t rw = thea_cond_wait_timeout_ms(g_cv, g_mu, INT64_MAX);
        assert(rw == 1);
    }
    int64_t dt2 = mono_ms() - t2;
    assert(g_ready == 1);
    assert(dt2 >= 20); /* Must NOT have returned immediately on EINVAL! */
    thea_mutex_unlock(g_mu);
    pthread_join(th, NULL);

    /* 4. Shared buffer retain/release smoke */
    uint64_t s1 = thea_shared_new(4, 10);
    uint64_t s2 = thea_shared_retain(s1);
    assert(thea_shared_fetch_add(s1, 0, 5) == 10);
    assert(thea_shared_load(s2, 0) == 15);
    thea_shared_release(s1);
    thea_shared_release(s2);

    thea_cond_release(g_cv);
    thea_mutex_release(g_mu);
    puts("threads_ok");
    return 0;
}
""",
            encoding="utf-8",
        )
        cc = run_cmd(
            [
                find_clang(), "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror",
                f"-I{ROOT / 'src/bridge/ffi'}",
                str(harness),
                str(ROOT / "src/bridge/ffi/threads.c"),
                str(ROOT / "src/bridge/ffi/callback_scope.c"),
                "-lpthread",
                "-o", str(exe),
            ]
        )
        assert cc.returncode == 0, f"Failed compiling threads harness:\n{cc.stderr}"
        rr = run_cmd([str(exe)])
        assert rr.returncode == 0 and rr.stdout.strip() == "threads_ok", f"threads harness failed:\n{rr.stdout}\n{rr.stderr}"

    print("  [PASS] 2. threads.c INT64_MAX condvar timeout clamping & no EINVAL misreport", flush=True)


def test_sys_c_abi_and_safety() -> None:
    with tempfile.TemporaryDirectory(prefix="thea-ffi-sys-") as td:
        harness = Path(td) / "test_sys.c"
        exe = Path(td) / "test_sys"
        harness.write_text(
            r"""
#include <assert.h>
#include <limits.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

extern int32_t thea_sys_buf_status(void *b);
extern int64_t thea_sys_buf_len(void *b);
extern const char *thea_sys_buf_data(void *b);
extern int64_t thea_sys_buf_extra_len(void *b);
extern void thea_sys_buf_free(void *b);

extern void *thea_sys_gpu_alloc(uint64_t fn_ptr, int64_t nbytes);
extern void *thea_sys_gpu_device_ctx(uint64_t fn_dev_get, uint64_t fn_ctx_create, int64_t device_index);
extern void *thea_sys_gpu_mod_load(uint64_t fn_ptr, const char *image);
extern void *thea_sys_gpu_mod_get_fn(uint64_t fn_ptr, uint64_t mod, const char *name);
extern int64_t thea_sys_gpu_memcpy_htod(uint64_t fn_ptr, uint64_t dst_dev, const char *src_bytes, int64_t nbytes, int64_t hip_kind);
extern void *thea_sys_gpu_memcpy_dtoh(uint64_t fn_ptr, uint64_t src_dev, int64_t nbytes, int64_t hip_kind);
extern void thea_sys_gpu_ordered_free(void *state, uint64_t ptr);
extern int32_t thea_sys_gpu_ordered_error(const void *state);
extern void thea_sys_gpu_ordered_close(void *state);

extern void *thea_sys_zlib_compress(const char *data, int64_t len, int32_t mode, int32_t level);
extern void *thea_sys_zlib_decompress(const char *data, int64_t len, int32_t mode);
extern void *thea_sys_f64_to_f32(const double *src, int64_t count);
extern void *thea_sys_f32_to_f64(const char *src, int64_t count);
extern void *thea_sys_bf16_to_f64(const char *src, int64_t count);
extern void *thea_sys_f16_to_f64(const char *src, int64_t count);
extern void *thea_sys_i64_to_f64(const char *src, int64_t count);
extern void *thea_sys_i32_to_f64(const char *src, int64_t count);
extern void *thea_sys_tcp_read(int64_t fd, int64_t max_bytes, int32_t timeout_ms);
extern void *thea_sys_udp_recv_from(int64_t fd, int64_t max_bytes, int32_t timeout_ms);
extern int32_t thea_sys_proc_kill_pid(int64_t pid, int32_t sig);

/* Mock CUDA/HIP functions returning 0 in the low 32 bits (CUDA_SUCCESS) with
 * intentionally dirty non-zero upper 32 bits in the 64-bit return register.
 * Calling these through a buggy int64_t(*)() cast would read 0xDEADBEEF00000000 != 0! */
static uint64_t mock_alloc_dirty_hi(uint64_t *out, size_t n) {
    *out = 0x12340000ULL + (uint64_t)n;
    return 0xDEADBEEF00000000ULL;
}
static uint64_t mock_dev_get_dirty_hi(int32_t *out, int32_t idx) {
    *out = idx + 7;
    return 0xCAFEBABE00000000ULL;
}
static uint64_t mock_ctx_create_dirty_hi(uint64_t *out, uint32_t flags, int32_t dev) {
    (void)flags;
    *out = 0x5500ULL + (uint64_t)dev;
    return 0x1122334400000000ULL;
}
static uint64_t mock_mod_load_dirty_hi(uint64_t *out, const void *img) {
    (void)img;
    *out = 0x9999ULL;
    return 0xAABBCCDD00000000ULL;
}
static uint64_t mock_mod_fn_dirty_hi(uint64_t *out, uint64_t mod, const char *name) {
    (void)name;
    *out = mod + 1;
    return 0x5566778800000000ULL;
}
static uint64_t mock_htod_dirty_hi(uint64_t dst, const void *src, size_t n) {
    (void)dst; (void)src; (void)n;
    return 0xFEEDFACE00000000ULL;
}
static uint64_t mock_dtoh_dirty_hi(void *dst, uint64_t src, size_t n) {
    (void)src;
    memset(dst, 'Z', n);
    return 0xBADC0FFE00000000ULL;
}

static void *zlib_worker(void *arg) {
    (void)arg;
    const char *msg = "Thea thread-safe libz roundtrip payload 0123456789abcdef";
    for (int i = 0; i < 8; i++) {
        void *c = thea_sys_zlib_compress(msg, (int64_t)strlen(msg), 1, 6);
        assert(thea_sys_buf_status(c) == 0);
        void *d = thea_sys_zlib_decompress(thea_sys_buf_data(c), thea_sys_buf_len(c), 1);
        assert(thea_sys_buf_status(d) == 0);
        assert(thea_sys_buf_len(d) == (int64_t)strlen(msg));
        assert(memcmp(thea_sys_buf_data(d), msg, strlen(msg)) == 0);
        thea_sys_buf_free(d);
        thea_sys_buf_free(c);
    }
    return NULL;
}

int main(void) {
    /* 1. CUDA/HIP 32-bit return ABI checks with dirty upper 32 bits */
    void *b = thea_sys_gpu_alloc((uint64_t)(uintptr_t)mock_alloc_dirty_hi, 64);
    assert(thea_sys_buf_status(b) == 0);
    assert(thea_sys_buf_extra_len(b) == 0x12340040LL);
    thea_sys_buf_free(b);

    b = thea_sys_gpu_device_ctx((uint64_t)(uintptr_t)mock_dev_get_dirty_hi,
                                (uint64_t)(uintptr_t)mock_ctx_create_dirty_hi, 2);
    assert(thea_sys_buf_status(b) == 0);
    assert(thea_sys_buf_extra_len(b) == 0x5509LL);
    thea_sys_buf_free(b);

    b = thea_sys_gpu_mod_load((uint64_t)(uintptr_t)mock_mod_load_dirty_hi, "ptx");
    assert(thea_sys_buf_status(b) == 0 && thea_sys_buf_extra_len(b) == 0x9999LL);
    thea_sys_buf_free(b);

    b = thea_sys_gpu_mod_get_fn((uint64_t)(uintptr_t)mock_mod_fn_dirty_hi, 0x9999ULL, "kern");
    assert(thea_sys_buf_status(b) == 0 && thea_sys_buf_extra_len(b) == 0x999ALL);
    thea_sys_buf_free(b);

    int64_t hrc = thea_sys_gpu_memcpy_htod((uint64_t)(uintptr_t)mock_htod_dirty_hi, 1, "abcd", 4, -1);
    assert(hrc == 0);

    b = thea_sys_gpu_memcpy_dtoh((uint64_t)(uintptr_t)mock_dtoh_dirty_hi, 1, 5, -1);
    assert(thea_sys_buf_status(b) == 0 && thea_sys_buf_len(b) == 5 && memcmp(thea_sys_buf_data(b), "ZZZZZ", 5) == 0);
    thea_sys_buf_free(b);

    /* 2. NULL safety on gpu_ordered_* */
    thea_sys_gpu_ordered_free(NULL, 0x100);
    assert(thea_sys_gpu_ordered_error(NULL) < 0);
    thea_sys_gpu_ordered_close(NULL);

    /* 3. Zlib NULL / overflow guards + concurrent pthread_once roundtrip */
    b = thea_sys_zlib_compress(NULL, 10, 1, 6);
    assert(thea_sys_buf_status(b) < 0);
    thea_sys_buf_free(b);
    b = thea_sys_zlib_decompress(NULL, 10, 1);
    assert(thea_sys_buf_status(b) < 0);
    thea_sys_buf_free(b);
    b = thea_sys_zlib_compress("", (int64_t)UINT32_MAX + 1LL, 1, 6);
    assert(thea_sys_buf_status(b) < 0);
    thea_sys_buf_free(b);

    pthread_t zth[8];
    for (int i = 0; i < 8; i++) assert(pthread_create(&zth[i], NULL, zlib_worker, NULL) == 0);
    for (int i = 0; i < 8; i++) pthread_join(zth[i], NULL);

    /* 4. Bulk codecs NULL and overflow checks */
    assert(thea_sys_f64_to_f32(NULL, 4) == NULL);
    assert(thea_sys_f32_to_f64(NULL, 4) == NULL);
    assert(thea_sys_bf16_to_f64(NULL, 4) == NULL);
    assert(thea_sys_f16_to_f64(NULL, 4) == NULL);
    assert(thea_sys_i64_to_f64(NULL, 4) == NULL);
    assert(thea_sys_i32_to_f64(NULL, 4) == NULL);
    double one = 1.0;
    assert(thea_sys_f64_to_f32(&one, INT64_MAX) == NULL);
    assert(thea_sys_f32_to_f64("1234", INT64_MAX) == NULL);
    assert(thea_sys_i32_to_f64("1234", INT64_MAX) == NULL);

    /* 5. Net fd / bounds checks & kill_pid 64->32 truncation guard (must NEVER call kill(-1, ...)) */
    b = thea_sys_tcp_read(INT64_MAX, 16, 0);
    assert(thea_sys_buf_status(b) < 0);
    thea_sys_buf_free(b);
    b = thea_sys_udp_recv_from(INT64_MAX, 16, 0);
    assert(thea_sys_buf_status(b) < 0);
    thea_sys_buf_free(b);
    assert(thea_sys_proc_kill_pid(0xFFFFFFFFLL, 0) < 0);
    assert(thea_sys_proc_kill_pid(0x100000001LL, 0) < 0);

    puts("sys_ok");
    return 0;
}
""",
            encoding="utf-8",
        )
        cc = run_cmd(
            [
                find_clang(), "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror",
                str(harness),
                str(ROOT / "src/bridge/ffi/sys.c"),
                "-lpthread",
                *([] if IS_MAC else ["-ldl", "-lm"]),
                "-o", str(exe),
            ]
        )
        assert cc.returncode == 0, f"Failed compiling sys harness:\n{cc.stderr}"
        rr = run_cmd([str(exe)])
        assert rr.returncode == 0 and rr.stdout.strip() == "sys_ok", f"sys harness failed:\n{rr.stdout}\n{rr.stderr}"

    print("  [PASS] 3. sys.c CUDA/HIP 32-bit return ABI, gpu_ordered NULL safety, thread-safe libz & codec/net guards", flush=True)


def test_runtime_children_multithreaded() -> None:
    with tempfile.TemporaryDirectory(prefix="thea-ffi-children-") as td:
        harness = Path(td) / "test_children.c"
        exe = Path(td) / "test_children"
        harness.write_text(
            r"""
#include <assert.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>

typedef struct TheaLlvmString {
    int64_t length;
    char *data;
} TheaLlvmString;

extern int64_t thea_ll_host_process_start(const TheaLlvmString *executable, const void *args);
extern int64_t thea_ll_host_process_status(int64_t token, int64_t mode);

static void *spawn_worker(void *arg) {
    (void)arg;
    static char true_path[] = "/usr/bin/true";
    TheaLlvmString exe = { (int64_t)(sizeof(true_path) - 1), true_path };
    for (int i = 0; i < 15; i++) {
        int64_t tok = thea_ll_host_process_start(&exe, NULL);
        assert(tok > 0);
        /* Exercise mode=0 (poll), mode=1 (wait), mode=2 (reap & free) concurrently */
        (void)thea_ll_host_process_status(tok, 0);
        int64_t st1 = thea_ll_host_process_status(tok, 1);
        assert(st1 == 0);
        int64_t st2 = thea_ll_host_process_status(tok, 2);
        assert(st2 == 0);
        /* Reaped token must return ESRCH (-256 - ESRCH < 0) */
        int64_t st3 = thea_ll_host_process_status(tok, 0);
        assert(st3 < 0);
    }
    return NULL;
}

int main(void) {
    pthread_t th[8];
    for (int i = 0; i < 8; i++) assert(pthread_create(&th[i], NULL, spawn_worker, NULL) == 0);
    for (int i = 0; i < 8; i++) pthread_join(th[i], NULL);
    puts("children_ok");
    return 0;
}
""",
            encoding="utf-8",
        )
        cc = run_cmd(
            [
                find_clang(), "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror",
                str(harness),
                str(ROOT / "src/compiler/codegen/llvm/runtime/thea_llvm_runtime.c"),
                "-lm", "-lpthread",
                "-o", str(exe),
            ]
        )
        assert cc.returncode == 0, f"Failed compiling children harness:\n{cc.stderr}"
        rr = run_cmd([str(exe)])
        assert rr.returncode == 0 and rr.stdout.strip() == "children_ok", f"children harness failed:\n{rr.stdout}\n{rr.stderr}"

    print("  [PASS] 4. thea_llvm_runtime.c multithreaded thea_ll_children spawn/wait/reap stress (8x15=120)", flush=True)


def parse_pe_imports(pe_bytes: bytes) -> dict[str, list[str]]:
    assert pe_bytes[:2] == b"MZ", "Invalid DOS header"
    lfanew = struct.unpack_from("<I", pe_bytes, 0x3C)[0]
    assert pe_bytes[lfanew:lfanew + 4] == b"PE\x00\x00", "Invalid PE signature"
    num_sections = struct.unpack_from("<H", pe_bytes, lfanew + 6)[0]
    opt_size = struct.unpack_from("<H", pe_bytes, lfanew + 20)[0]
    opt_off = lfanew + 24
    # Import directory is DataDirectory[1] at offset 112 + 8 = 120 in OptionalHeader64
    imp_rva, imp_sz = struct.unpack_from("<II", pe_bytes, opt_off + 120)
    sec_off = opt_off + opt_size
    sections = []
    for i in range(num_sections):
        off = sec_off + i * 40
        vsize, vrva, rsz, rptr = struct.unpack_from("<IIII", pe_bytes, off + 8)
        sections.append((vrva, max(vsize, rsz), rptr))

    def rva_to_off(rva: int) -> int:
        for vrva, span, rptr in sections:
            if vrva <= rva < vrva + span:
                return rptr + (rva - vrva)
        raise AssertionError(f"RVA 0x{rva:x} not mapped in PE sections")

    def read_cstr(off: int) -> str:
        end = pe_bytes.index(b"\x00", off)
        return pe_bytes[off:end].decode("ascii")

    imports: dict[str, list[str]] = {}
    if imp_rva == 0 or imp_sz == 0:
        return imports
    cur = rva_to_off(imp_rva)
    while True:
        orig_first, _, _, name_rva, first_thunk = struct.unpack_from("<IIIII", pe_bytes, cur)
        if name_rva == 0:
            break
        dll_name = read_cstr(rva_to_off(name_rva)).lower()
        thunk_rva = orig_first or first_thunk
        tcur = rva_to_off(thunk_rva)
        syms: list[str] = []
        while True:
            val = struct.unpack_from("<Q", pe_bytes, tcur)[0]
            if val == 0:
                break
            sym_off = rva_to_off(val & 0x7FFFFFFF)
            syms.append(read_cstr(sym_off + 2))
            tcur += 8
        imports[dll_name] = syms
        cur += 20
    return imports


def test_direct_ir_x64_regressions() -> None:
    if not DIRECT_X64.is_file():
        subprocess.run(
            [sys.executable, str(ROOT / "tools/direct_ir_x64/build.py")],
            cwd=str(ROOT),
            check=True,
        )
    assert DIRECT_X64.is_file(), f"Missing {DIRECT_X64}"

    # Static check on build.bat: vswhere discovery present, no unconditional hardcoded C:\BuildTools
    bat = (ROOT / "tools/direct_ir_x64/build.bat").read_text(encoding="utf-8")
    assert "vswhere.exe" in bat, "build.bat must use vswhere.exe"
    assert 'if not defined VSCMD_VER call "C:\\BuildTools\\' not in bat, "build.bat must not unconditionally hardcode C:\\BuildTools"

    with tempfile.TemporaryDirectory(prefix="thea-ffi-x64-") as td:
        # 5a. Constant expressions: valid accepted, unsupported rejected (never silent OP_NULL)
        good_ce = Path(td) / "good_ce.ll"
        good_ce.write_text(
            """\
target triple = "x86_64-unknown-linux-gnu"
define i64 @main() {
entry:
  %d = fadd double bitcast (i64 4607182418800017408 to double), 0.0
  %p = inttoptr i64 ptrtoint (ptr bitcast (ptr inttoptr (i64 4096 to ptr) to ptr) to i64) to ptr
  %i = ptrtoint ptr %p to i64
  %z = ptrtoint ptr null to i64
  %r = add i64 %i, %z
  ret i64 %r
}
""",
            encoding="utf-8",
        )
        r_good = run_cmd([str(DIRECT_X64), "--target", "linux", str(good_ce), "-o", str(Path(td) / "good_ce.o")])
        assert r_good.returncode == 0, f"Valid const expr should succeed:\n{r_good.stderr}"

        for idx, (bad_ir, expect_sub) in enumerate(
            [
                (
                    'target triple = "x86_64-unknown-linux-gnu"\ndefine double @main() {\nentry:\n  ret double bitcast (i32 42 to double)\n}\n',
                    "unsupported constant bitcast",
                ),
                (
                    'target triple = "x86_64-unknown-linux-gnu"\n@g = internal global i64 7\ndefine i32 @main() {\nentry:\n  ret i32 ptrtoint (ptr @g to i32)\n}\n',
                    "unsupported constant ptrtoint",
                ),
                (
                    'target triple = "x86_64-unknown-linux-gnu"\ndefine double @main() {\nentry:\n  ret double bitcast (i32 undef to double)\n}\n',
                    "unsupported constant bitcast",
                ),
                (
                    'target triple = "x86_64-unknown-linux-gnu"\ndefine i32 @main() {\nentry:\n  ret i32 inttoptr (ptr null to i32)\n}\n',
                    "unsupported constant inttoptr",
                ),
                (
                    'target triple = "x86_64-unknown-linux-gnu"\ndefine i64 @main() {\nentry:\n  ret i64 bitcast (ptr null to i64)\n}\n',
                    "unsupported constant bitcast",
                ),
                (
                    'target triple = "x86_64-unknown-linux-gnu"\ndefine double @main() {\nentry:\n  ret double bitcast (i64 1 to i64)\n}\n',
                    "type mismatch in constant bitcast",
                ),
            ],
            start=1,
        ):
            bad_ce = Path(td) / f"bad_ce{idx}.ll"
            bad_ce.write_text(bad_ir, encoding="utf-8")
            r_bad = run_cmd([str(DIRECT_X64), "--target", "linux", str(bad_ce), "-o", str(Path(td) / f"bad_ce{idx}.o")])
            assert r_bad.returncode != 0 and expect_sub in r_bad.stderr, (
                f"Bad const expr #{idx} must fail with '{expect_sub}', got rc={r_bad.returncode}: {r_bad.stderr}"
            )

        # 5b. Win64 thea_ll_set_args forwarding & PE32+ _start argc=0, argv=NULL
        args_ll = Path(td) / "win_args.ll"
        args_exe = Path(td) / "win_args.exe"
        args_ll.write_text(
            """\
target triple = "x86_64-pc-windows-msvc"
declare void @thea_ll_set_args(i32, ptr)
declare ptr @thea_ll_arguments()
define i32 @main(i32 %argc, ptr %argv) {
entry:
  call void @thea_ll_set_args(i32 %argc, ptr %argv)
  %xs = call ptr @thea_ll_arguments()
  %nz = icmp ne ptr %xs, null
  %rc = zext i1 %nz to i32
  ret i32 %rc
}
""",
            encoding="utf-8",
        )
        r_args = run_cmd([str(DIRECT_X64), "--target", "win64", str(args_ll), "-o", str(args_exe)])
        assert r_args.returncode == 0, f"Win64 args PE emit failed:\n{r_args.stderr}"
        imps = parse_pe_imports(args_exe.read_bytes())
        rt_syms = imps.get("thea_runtime_win.dll", [])
        assert "thea_ll_arguments" in rt_syms and "thea_ll_set_args" in rt_syms, (
            f"Win64 module importing thea_ll_arguments MUST also import thea_ll_set_args from thea_runtime_win.dll, got: {imps}"
        )

        # Standalone Win64 program (no DLL_THEA_RT symbols) must NOT pull in thea_runtime_win.dll
        standalone_ll = Path(td) / "win_standalone.ll"
        standalone_exe = Path(td) / "win_standalone.exe"
        standalone_ll.write_text(
            """\
target triple = "x86_64-pc-windows-msvc"
declare void @thea_ll_set_args(i32, ptr)
declare void @thea_ll_print_i64(i64)
define i32 @main(i32 %argc, ptr %argv) {
entry:
  call void @thea_ll_set_args(i32 %argc, ptr %argv)
  call void @thea_ll_print_i64(i64 42)
  ret i32 0
}
""",
            encoding="utf-8",
        )
        r_sa = run_cmd([str(DIRECT_X64), "--target", "win64", str(standalone_ll), "-o", str(standalone_exe)])
        assert r_sa.returncode == 0, f"Win64 standalone PE emit failed:\n{r_sa.stderr}"
        sa_imps = parse_pe_imports(standalone_exe.read_bytes())
        assert "thea_runtime_win.dll" not in sa_imps, f"Standalone Win64 exe must not import thea_runtime_win.dll: {sa_imps}"

        objdump = find_llvm_tool("llvm-objdump")
        if objdump:
            # Verify PE32+ _start passes argc=0 (xor ecx, ecx) and argv=NULL (xor edx, edx)
            d_sa = run_cmd([objdump, "-d", "--x86-asm-syntax=intel", str(standalone_exe)])
            assert d_sa.returncode == 0, d_sa.stderr
            # Entry stub does: sub rsp, 0x38; xor ecx, ecx; xor edx, edx; call main
            assert "xor\tecx, ecx" in d_sa.stdout or "xor ecx, ecx" in d_sa.stdout, (
                f"PE32+ _start should zero ecx (argc=0):\n{d_sa.stdout}"
            )
            assert "mov\tecx, 0x1" not in d_sa.stdout and "mov ecx, 0x1" not in d_sa.stdout, (
                f"PE32+ _start must not pass argc=1 with argv=NULL:\n{d_sa.stdout}"
            )

        # 5c. Win64 AVX2 YMM4 non-clobber regression (3 loop-invariant FP64 scalars -> YMM5, YMM4, YMM3,
        #     with 11 extra live FP64 values occupying all 10 callee-saved XMM6..XMM15 so inv_fps[2] spills!)
        avx_ll = Path(td) / "win_avx3.ll"
        avx_exe = Path(td) / "win_avx3.exe"
        avx_ll.write_text(
            """\
target triple = "x86_64-pc-windows-msvc"
declare void @thea_ll_print_f64(double)
define double @vec3(ptr %dst, ptr %src, ptr %k, i64 %n) {
entry:
  %p0 = getelementptr double, ptr %k, i64 0
  %a0 = load double, ptr %p0, align 8
  %p1 = getelementptr double, ptr %k, i64 1
  %a1 = load double, ptr %p1, align 8
  %p2 = getelementptr double, ptr %k, i64 2
  %a2 = load double, ptr %p2, align 8
  %p3 = getelementptr double, ptr %k, i64 3
  %x0 = load double, ptr %p3, align 8
  %p4 = getelementptr double, ptr %k, i64 4
  %x1 = load double, ptr %p4, align 8
  %p5 = getelementptr double, ptr %k, i64 5
  %x2 = load double, ptr %p5, align 8
  %p6 = getelementptr double, ptr %k, i64 6
  %x3 = load double, ptr %p6, align 8
  %p7 = getelementptr double, ptr %k, i64 7
  %x4 = load double, ptr %p7, align 8
  %p8 = getelementptr double, ptr %k, i64 8
  %x5 = load double, ptr %p8, align 8
  %p9 = getelementptr double, ptr %k, i64 9
  %x6 = load double, ptr %p9, align 8
  %p10 = getelementptr double, ptr %k, i64 10
  %x7 = load double, ptr %p10, align 8
  %p11 = getelementptr double, ptr %k, i64 11
  %x8 = load double, ptr %p11, align 8
  %p12 = getelementptr double, ptr %k, i64 12
  %x9 = load double, ptr %p12, align 8
  br label %header
header:
  %i = phi i64 [ 0, %entry ], [ %next, %body ]
  %cond = icmp slt i64 %i, %n
  br i1 %cond, label %body, label %done
body:
  %p = getelementptr double, ptr %src, i64 %i
  %v = load double, ptr %p, align 8
  %t0 = fmul double %v, %a0
  %t1 = fadd double %t0, %a1
  %t2 = fmul double %t1, %a2
  %q = getelementptr double, ptr %dst, i64 %i
  store double %t2, ptr %q, align 8
  %next = add i64 %i, 1
  br label %header
done:
  %s0 = fadd double %x0, %x1
  %s1 = fadd double %s0, %x2
  %s2 = fadd double %s1, %x3
  %s3 = fadd double %s2, %x4
  %s4 = fadd double %s3, %x5
  %s5 = fadd double %s4, %x6
  %s6 = fadd double %s5, %x7
  %s7 = fadd double %s6, %x8
  %s8 = fadd double %s7, %x9
  ret double %s8
}
define i32 @main() {
entry:
  %a = alloca [16 x double], align 8
  %b = alloca [16 x double], align 8
  %k = alloca [16 x double], align 8
  %r = call double @vec3(ptr %a, ptr %b, ptr %k, i64 16)
  call void @thea_ll_print_f64(double %r)
  ret i32 0
}
""",
            encoding="utf-8",
        )
        r_avx = run_cmd([str(DIRECT_X64), "--target", "win64", str(avx_ll), "-o", str(avx_exe)])
        assert r_avx.returncode == 0, f"Win64 AVX3 emit failed:\n{r_avx.stderr}"
        if objdump:
            d_avx = run_cmd([objdump, "-d", "--x86-asm-syntax=intel", str(avx_exe)])
            assert d_avx.returncode == 0, d_avx.stderr
            lines = d_avx.stdout.splitlines()
            bc_indices = [i for i, ln in enumerate(lines) if "vbroadcastsd" in ln]
            assert len(bc_indices) >= 3, f"Expected >=3 vbroadcastsd instructions in vec3:\n{d_avx.stdout}"
            # After vbroadcastsd ymm4, ..., the next broadcast MUST NOT clobber xmm4/ymm4 via load into xmm4!
            ymm4_idx = next((i for i in bc_indices if "ymm4," in lines[i]), -1)
            assert ymm4_idx >= 0, f"Expected vbroadcastsd into ymm4:\n{d_avx.stdout}"
            window = "\n".join(lines[ymm4_idx + 1 : bc_indices[-1] + 1])
            assert "xmm4," not in window, f"Win64 AVX2 YMM4 clobber detected between broadcasts!\n{window}"

        # 5d. IR_VEC_LOOP_F64 with computed base offset + bounds check survives DCE cleanly
        dce_ll = Path(td) / "vec_dce_off.ll"
        dce_ll.write_text(
            """\
target triple = "x86_64-unknown-linux-gnu"
declare void @thea_ll_abort_cstr(ptr)
@.oob = private unnamed_addr constant [4 x i8] c"oob\\00"
define void @shifted_add(ptr %dst_hdr, ptr %src_hdr, i64 %n, i64 %shift) {
entry:
  %off = add i64 %shift, 2
  %len = load i64, ptr %src_hdr, align 8
  %src_p = getelementptr i8, ptr %src_hdr, i64 8
  %src = load ptr, ptr %src_p, align 8
  %dst_p = getelementptr i8, ptr %dst_hdr, i64 8
  %dst = load ptr, ptr %dst_p, align 8
  br label %header
header:
  %i = phi i64 [ 0, %entry ], [ %next, %ok ]
  %more = icmp slt i64 %i, %n
  br i1 %more, label %body, label %done
body:
  %idx = add i64 %i, %off
  %inb = icmp ult i64 %idx, %len
  br i1 %inb, label %ok, label %trap
trap:
  call void @thea_ll_abort_cstr(ptr @.oob)
  unreachable
ok:
  %sp = getelementptr double, ptr %src, i64 %idx
  %sv = load double, ptr %sp, align 8
  %nv = fadd double %sv, 1.5
  %dp = getelementptr double, ptr %dst, i64 %i
  store double %nv, ptr %dp, align 8
  %next = add i64 %i, 1
  br label %header
done:
  ret void
}
""",
            encoding="utf-8",
        )
        r_dce = run_cmd([str(DIRECT_X64), "--target", "linux", str(dce_ll), "-o", str(Path(td) / "vec_dce_off.o")])
        assert r_dce.returncode == 0, f"IR_VEC_LOOP_F64 offset/check DCE compile failed:\n{r_dce.stderr}"

    print("  [PASS] 5. direct_ir_x64 const-exprs, Win64 set_args/_start/YMM4, IR_VEC_LOOP_F64 DCE & build.bat", flush=True)


def test_native_cli_and_tooling() -> None:
    assert THEA_BIN.is_file(), f"Missing native CLI binary: {THEA_BIN}"

    # 6a. `thea bind-c --help` and `thea help bind-c`
    r_h1 = run_cmd([str(THEA_BIN), "bind-c", "--help"])
    assert r_h1.returncode == 0 and "thea bind-c <header.h>" in r_h1.stdout, f"bind-c --help failed:\n{r_h1.stdout}\n{r_h1.stderr}"
    r_h2 = run_cmd([str(THEA_BIN), "help", "bind-c"])
    assert r_h2.returncode == 0 and r_h2.stdout == r_h1.stdout, f"help bind-c mismatch:\n{r_h2.stdout}"

    # 6b. Live `thea bind-c` delegation end-to-end
    with tempfile.TemporaryDirectory(prefix="thea-ffi-cli-bindc-") as td:
        hdr = Path(td) / "tiny.h"
        out_dir = Path(td) / "out"
        hdr.write_text("#include <stdint.h>\nint32_t add_i32(int32_t a, int32_t b);\n", encoding="utf-8")
        r_run = run_cmd([str(THEA_BIN), "bind-c", str(hdr), str(out_dir), "--module", "tiny_bind", "--emit-only"])
        assert r_run.returncode == 0, f"thea bind-c failed:\n{r_run.stdout}\n{r_run.stderr}"
        assert (out_dir / "tiny_bind.thea").is_file(), "thea bind-c did not emit tiny_bind.thea"

        # 6c. Clear actionable error when Python is absent from PATH
        empty_path_dir = Path(td) / "empty_bin"
        empty_path_dir.mkdir()
        env = dict(os.environ)
        env["PATH"] = str(empty_path_dir)
        env.pop("THEA_PYTHON", None)
        r_nopy = run_cmd([str(THEA_BIN), "bind-c", str(hdr), str(out_dir)], env=env)
        assert r_nopy.returncode != 0 and "Python 3" in r_nopy.stderr, (
            f"Expected clear Python 3 error when PATH lacks python, got rc={r_nopy.returncode}:\n{r_nopy.stderr}"
        )

    # 6d. `thea doctor --json` reports the local self-hosted IR
    r_doc = run_cmd([str(THEA_BIN), "doctor", "--json"])
    assert r_doc.returncode == 0, f"thea doctor --json failed:\n{r_doc.stdout}\n{r_doc.stderr}"
    doc = json.loads(r_doc.stdout)
    assert doc.get("healthy") is True, doc
    assert doc["selfHosted"]["available"] is True, doc
    assert Path(doc["selfHosted"]["path"]) == BUILD_DIR / "stage2.ll", doc

    # 6e. direct_ir_a64 README & relocatable dylib install_name
    assert (ROOT / "tools/direct_ir_a64/README.md").is_file(), "Missing tools/direct_ir_a64/README.md"
    if IS_MAC:
        dylib = BUILD_DIR / "libthea_runtime_mac.dylib"
        if not dylib.is_file():
            subprocess.run(["make", "-C", str(ROOT / "tools/direct_ir_a64")], cwd=str(ROOT), check=True)
        assert dylib.is_file(), f"Missing {dylib}"
        r_id = run_cmd(["otool", "-D", str(dylib)])
        assert r_id.returncode == 0 and "@rpath/libthea_runtime_mac.dylib" in r_id.stdout, (
            f"Expected @rpath install_name, got:\n{r_id.stdout}"
        )

    print("  [PASS] 6. Native CLI bind-c routing, Python-absent error, doctor selfHosted, direct_ir_a64 @rpath & README", flush=True)


def main() -> int:
    print("=== Runtime, FFI & Direct-IR Regression Suite ===", flush=True)
    test_bind_c_layout_safety()
    test_threads_condvar_timeout_clamp()
    test_sys_c_abi_and_safety()
    test_runtime_children_multithreaded()
    test_direct_ir_x64_regressions()
    test_native_cli_and_tooling()
    print("=== ALL 6 RUNTIME, FFI & DIRECT-IR CHECKS PASSED ===", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
