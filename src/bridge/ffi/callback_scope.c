/* Optional C ABI boundary. Thea callback bodies remain native Thea code. */
#ifdef _WIN32
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
#else
#include <pthread.h>
#include <stdatomic.h>
#include <unistd.h>
#endif
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

#if defined(_MSC_VER) && !defined(__clang__)
#define THEA_CB_NORETURN __declspec(noreturn)
#define THEA_CB_THREAD_LOCAL __declspec(thread)
#else
#define THEA_CB_NORETURN _Noreturn
#define THEA_CB_THREAD_LOCAL _Thread_local
#endif

/* Layout is shared with the two native emitters: previous, Thea frame,
 * allocation count, allocation chain, globals, argc, argv. */
#include "callback_scope.h"

static THEA_CB_THREAD_LOCAL struct thea_c_callback_scope *thea_active_callback_scope;

static THEA_CB_NORETURN void thea_callback_scope_error(void) {
    fputs("Thea C callback requires an active synchronous foreign call on the initiating thread\n", stderr);
    fflush(stderr);
    _exit(1);
}

void thea_c_callback_enter(void *address) {
    struct thea_c_callback_scope *scope = address;
    if (!scope) thea_callback_scope_error();
    scope->previous = thea_active_callback_scope;
    thea_active_callback_scope = scope;
}

void thea_c_callback_leave(void *address) {
    struct thea_c_callback_scope *scope = address;
    if (!scope || scope != thea_active_callback_scope) thea_callback_scope_error();
    thea_active_callback_scope = scope->previous;
}

void *thea_c_callback_current(void) {
    if (!thea_active_callback_scope) thea_callback_scope_error();
    return thea_active_callback_scope;
}

void *thea_c_callback_try_current(void) {
    return thea_active_callback_scope;
}

/* Shared by generated synchronous struct callbacks in the linked application.
 * Zero never denotes a frame; exhaustion must not wrap and revive old tokens. */
#ifdef _WIN32
static volatile LONG64 thea_next_record_token = 1;

uint64_t thea_c_callback_record_token(void) {
    for (;;) {
        LONG64 raw = InterlockedCompareExchange64(&thea_next_record_token, 0, 0);
        uint64_t token = (uint64_t)raw;
        if (token == UINT64_MAX) {
            fputs("Thea C struct callback exhausted its frame tokens\n", stderr);
            abort();
        }
        LONG64 next = (LONG64)(token + 1u);
        if (InterlockedCompareExchange64(&thea_next_record_token, next, raw) == raw)
            return token;
    }
}
#else
static _Atomic uint64_t thea_next_record_token = 1;

uint64_t thea_c_callback_record_token(void) {
    uint64_t token = atomic_load_explicit(&thea_next_record_token, memory_order_relaxed);
    for (;;) {
        if (token == UINT64_MAX) {
            fputs("Thea C struct callback exhausted its frame tokens\n", stderr);
            abort();
        }
        if (atomic_compare_exchange_weak_explicit(&thea_next_record_token, &token, token + 1,
                                                  memory_order_relaxed, memory_order_relaxed))
            return token;
    }
}
#endif

/* Capturing / async C callback trampolines (hardened-runtime safe, no MAP_JIT). */
typedef int64_t (*thea_c_closure_target_fn)(uint64_t ctx, uint64_t a0, uint64_t a1, uint64_t a2, uint64_t a3);
typedef int64_t (*thea_c_trampoline_fn)(uint64_t a0, uint64_t a1, uint64_t a2, uint64_t a3);

#define THEA_CLOSURE_SLOTS 64

struct thea_closure_slot {
    thea_c_closure_target_fn target;
    uint64_t ctx;
    uint64_t generation;
    int active;
};

#ifdef _WIN32
static SRWLOCK thea_closure_lock = SRWLOCK_INIT;
#define THEA_CLOSURE_LOCK() AcquireSRWLockExclusive(&thea_closure_lock)
#define THEA_CLOSURE_UNLOCK() ReleaseSRWLockExclusive(&thea_closure_lock)
#else
static pthread_mutex_t thea_closure_lock = PTHREAD_MUTEX_INITIALIZER;
#define THEA_CLOSURE_LOCK() pthread_mutex_lock(&thea_closure_lock)
#define THEA_CLOSURE_UNLOCK() pthread_mutex_unlock(&thea_closure_lock)
#endif
static struct thea_closure_slot thea_closure_slots[THEA_CLOSURE_SLOTS];
static uint64_t thea_closure_gen = 1;

static int64_t thea_closure_dispatch(int slot, uint64_t a0, uint64_t a1, uint64_t a2, uint64_t a3) {
    THEA_CLOSURE_LOCK();
    if (!thea_closure_slots[slot].active || !thea_closure_slots[slot].target) {
        THEA_CLOSURE_UNLOCK();
        fputs("Thea C closure callback invoked after release\n", stderr);
        fflush(stderr);
        _exit(1);
    }
    thea_c_closure_target_fn fn = thea_closure_slots[slot].target;
    uint64_t ctx = thea_closure_slots[slot].ctx;
    THEA_CLOSURE_UNLOCK();
    return fn(ctx, a0, a1, a2, a3);
}

#define THEA_TRAMP_1(N) \
    static int64_t thea_tramp_##N(uint64_t a0, uint64_t a1, uint64_t a2, uint64_t a3) { \
        return thea_closure_dispatch(N, a0, a1, a2, a3); \
    }

THEA_TRAMP_1(0) THEA_TRAMP_1(1) THEA_TRAMP_1(2) THEA_TRAMP_1(3)
THEA_TRAMP_1(4) THEA_TRAMP_1(5) THEA_TRAMP_1(6) THEA_TRAMP_1(7)
THEA_TRAMP_1(8) THEA_TRAMP_1(9)
THEA_TRAMP_1(10) THEA_TRAMP_1(11) THEA_TRAMP_1(12) THEA_TRAMP_1(13)
THEA_TRAMP_1(14) THEA_TRAMP_1(15) THEA_TRAMP_1(16) THEA_TRAMP_1(17)
THEA_TRAMP_1(18) THEA_TRAMP_1(19)
THEA_TRAMP_1(20) THEA_TRAMP_1(21) THEA_TRAMP_1(22) THEA_TRAMP_1(23)
THEA_TRAMP_1(24) THEA_TRAMP_1(25) THEA_TRAMP_1(26) THEA_TRAMP_1(27)
THEA_TRAMP_1(28) THEA_TRAMP_1(29)
THEA_TRAMP_1(30) THEA_TRAMP_1(31) THEA_TRAMP_1(32) THEA_TRAMP_1(33)
THEA_TRAMP_1(34) THEA_TRAMP_1(35) THEA_TRAMP_1(36) THEA_TRAMP_1(37)
THEA_TRAMP_1(38) THEA_TRAMP_1(39)
THEA_TRAMP_1(40) THEA_TRAMP_1(41) THEA_TRAMP_1(42) THEA_TRAMP_1(43)
THEA_TRAMP_1(44) THEA_TRAMP_1(45) THEA_TRAMP_1(46) THEA_TRAMP_1(47)
THEA_TRAMP_1(48) THEA_TRAMP_1(49)
THEA_TRAMP_1(50) THEA_TRAMP_1(51) THEA_TRAMP_1(52) THEA_TRAMP_1(53)
THEA_TRAMP_1(54) THEA_TRAMP_1(55) THEA_TRAMP_1(56) THEA_TRAMP_1(57)
THEA_TRAMP_1(58) THEA_TRAMP_1(59)
THEA_TRAMP_1(60) THEA_TRAMP_1(61) THEA_TRAMP_1(62) THEA_TRAMP_1(63)

static const thea_c_trampoline_fn thea_trampoline_table[THEA_CLOSURE_SLOTS] = {
    thea_tramp_0,  thea_tramp_1,  thea_tramp_2,  thea_tramp_3,
    thea_tramp_4,  thea_tramp_5,  thea_tramp_6,  thea_tramp_7,
    thea_tramp_8,  thea_tramp_9,  thea_tramp_10, thea_tramp_11,
    thea_tramp_12, thea_tramp_13, thea_tramp_14, thea_tramp_15,
    thea_tramp_16, thea_tramp_17, thea_tramp_18, thea_tramp_19,
    thea_tramp_20, thea_tramp_21, thea_tramp_22, thea_tramp_23,
    thea_tramp_24, thea_tramp_25, thea_tramp_26, thea_tramp_27,
    thea_tramp_28, thea_tramp_29, thea_tramp_30, thea_tramp_31,
    thea_tramp_32, thea_tramp_33, thea_tramp_34, thea_tramp_35,
    thea_tramp_36, thea_tramp_37, thea_tramp_38, thea_tramp_39,
    thea_tramp_40, thea_tramp_41, thea_tramp_42, thea_tramp_43,
    thea_tramp_44, thea_tramp_45, thea_tramp_46, thea_tramp_47,
    thea_tramp_48, thea_tramp_49, thea_tramp_50, thea_tramp_51,
    thea_tramp_52, thea_tramp_53, thea_tramp_54, thea_tramp_55,
    thea_tramp_56, thea_tramp_57, thea_tramp_58, thea_tramp_59,
    thea_tramp_60, thea_tramp_61, thea_tramp_62, thea_tramp_63
};

uint64_t thea_c_closure_ctx_alloc(uint64_t w0, uint64_t w1, uint64_t w2, uint64_t w3) {
    uint64_t *box = malloc(4 * sizeof(uint64_t));
    if (!box) {
        fputs("Thea C closure context allocation failed\n", stderr);
        fflush(stderr);
        _exit(1);
    }
    box[0] = w0;
    box[1] = w1;
    box[2] = w2;
    box[3] = w3;
    return (uint64_t)(uintptr_t)box;
}

uint64_t thea_c_closure_ctx_get(uint64_t ctx, int64_t index) {
    if (!ctx || index < 0 || index >= 4) return 0;
    return ((const uint64_t *)(uintptr_t)ctx)[index];
}

void thea_c_closure_ctx_set(uint64_t ctx, int64_t index, uint64_t value) {
    if (!ctx || index < 0 || index >= 4) return;
    ((uint64_t *)(uintptr_t)ctx)[index] = value;
}

void thea_c_closure_ctx_free(uint64_t ctx) {
    if (ctx) free((void *)(uintptr_t)ctx);
}

uint64_t thea_c_bind_closure(void *target_fn, uint64_t ctx) {
    if (!target_fn) return 0;
    THEA_CLOSURE_LOCK();
    for (int i = 0; i < THEA_CLOSURE_SLOTS; i++) {
        if (!thea_closure_slots[i].active) {
            uint64_t gen = ++thea_closure_gen;
            thea_closure_slots[i].target = (thea_c_closure_target_fn)(uintptr_t)target_fn;
            thea_closure_slots[i].ctx = ctx;
            thea_closure_slots[i].generation = gen;
            thea_closure_slots[i].active = 1;
            THEA_CLOSURE_UNLOCK();
            return (gen << 8) | (uint64_t)i;
        }
    }
    THEA_CLOSURE_UNLOCK();
    return 0;
}

void *thea_c_closure_fn_ptr(uint64_t handle) {
    uint64_t gen = handle >> 8;
    int slot = (int)(handle & 0xffu);
    if (gen == 0 || slot < 0 || slot >= THEA_CLOSURE_SLOTS) return NULL;
    THEA_CLOSURE_LOCK();
    void *res = NULL;
    if (thea_closure_slots[slot].active && thea_closure_slots[slot].generation == gen) {
        res = (void *)(uintptr_t)thea_trampoline_table[slot];
    }
    THEA_CLOSURE_UNLOCK();
    return res;
}

int64_t thea_c_unbind_closure(uint64_t handle) {
    uint64_t gen = handle >> 8;
    int slot = (int)(handle & 0xffu);
    if (gen == 0 || slot < 0 || slot >= THEA_CLOSURE_SLOTS) return -1;
    THEA_CLOSURE_LOCK();
    if (thea_closure_slots[slot].active && thea_closure_slots[slot].generation == gen) {
        thea_closure_slots[slot].active = 0;
        thea_closure_slots[slot].target = NULL;
        thea_closure_slots[slot].ctx = 0;
        THEA_CLOSURE_UNLOCK();
        return 0;
    }
    THEA_CLOSURE_UNLOCK();
    return -1;
}
