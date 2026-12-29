/* Native OS threads, lock-free atomic SharedBuffer, Mutex, Condvar, and Channels.
 * No managed Thea graph crosses this boundary. Entry code is emitted by Thea's native backend. */
#ifdef _WIN32
#ifndef _CRT_SECURE_NO_WARNINGS
#define _CRT_SECURE_NO_WARNINGS
#endif
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
#include <limits.h>
#ifdef _MSC_VER
#pragma warning(disable: 4200)
#endif
#else
#ifndef _POSIX_C_SOURCE
#define _POSIX_C_SOURCE 200809L
#endif
#include <pthread.h>
#include <sched.h>
#include <stdatomic.h>
#include <unistd.h>
#include <fcntl.h>
#include <sys/stat.h>
#endif
#include <stdint.h>
#include <stddef.h>
#include <stdlib.h>
#include <stdio.h>
#include <string.h>
#include <errno.h>
#include <time.h>
#include "callback_scope.h"
#include "threads.h"

#if defined(_MSC_VER) && !defined(__clang__)
#define THEA_THREADS_NORETURN __declspec(noreturn)
#define THEA_THREADS_TLS __declspec(thread)
#else
#define THEA_THREADS_NORETURN _Noreturn
#define THEA_THREADS_TLS _Thread_local
#endif

#ifdef _WIN32
typedef SRWLOCK thea_os_mutex_t;
typedef CONDITION_VARIABLE thea_os_cond_t;
typedef struct {
    HANDLE handle;
    DWORD id;
} thea_os_thread_t;
#define THEA_OS_MUTEX_INIT SRWLOCK_INIT
#define THEA_OS_COND_INIT CONDITION_VARIABLE_INIT
#define THEA_OS_THREAD_ENTRY(name, arg) static DWORD WINAPI name(LPVOID arg)
#define THEA_OS_THREAD_RETURN return 0

static inline int thea_os_mutex_init(thea_os_mutex_t *m) { InitializeSRWLock(m); return 0; }
static inline void thea_os_mutex_destroy(thea_os_mutex_t *m) { (void)m; }
static inline int thea_os_mutex_lock(thea_os_mutex_t *m) { AcquireSRWLockExclusive(m); return 0; }
static inline int thea_os_mutex_trylock(thea_os_mutex_t *m) { return TryAcquireSRWLockExclusive(m) ? 0 : EBUSY; }
static inline int thea_os_mutex_unlock(thea_os_mutex_t *m) { ReleaseSRWLockExclusive(m); return 0; }

static inline int thea_os_cond_init(thea_os_cond_t *c) { InitializeConditionVariable(c); return 0; }
static inline void thea_os_cond_destroy(thea_os_cond_t *c) { (void)c; }
static inline int thea_os_cond_wait(thea_os_cond_t *c, thea_os_mutex_t *m) {
    return SleepConditionVariableSRW(c, m, INFINITE, 0) ? 0 : EIO;
}
static inline int32_t thea_os_cond_wait_timeout_ms(thea_os_cond_t *c, thea_os_mutex_t *m, int64_t timeout_ms) {
    DWORD ms = timeout_ms <= 0 ? 0 : (timeout_ms >= (int64_t)INFINITE ? (DWORD)(INFINITE - 1) : (DWORD)timeout_ms);
    if (SleepConditionVariableSRW(c, m, ms, 0)) return 1;
    return 0;
}
static inline void thea_cpu_relax(void) { YieldProcessor(); }
static inline void thea_os_cond_signal(thea_os_cond_t *c) { WakeConditionVariable(c); }
static inline void thea_os_cond_broadcast(thea_os_cond_t *c) { WakeAllConditionVariable(c); }

static inline int thea_os_thread_spawn(thea_os_thread_t *t, LPTHREAD_START_ROUTINE fn, void *arg) {
    t->id = 0;
    t->handle = CreateThread(NULL, 8u * 1024u * 1024u, fn, arg, 0, &t->id);
    return t->handle ? 0 : -1;
}
static inline int thea_os_thread_is_self(thea_os_thread_t t) { return t.id == GetCurrentThreadId(); }
static inline int thea_os_thread_join(thea_os_thread_t *t) {
    DWORD rc = WaitForSingleObject(t->handle, INFINITE);
    CloseHandle(t->handle);
    return rc == WAIT_OBJECT_0 ? 0 : -1;
}

typedef volatile LONG64 thea_atomic_u64;
typedef volatile LONG64 thea_atomic_uptr;
typedef volatile LONG thea_atomic_u32;
typedef volatile LONG thea_atomic_int;

static inline void thea_au64_init(thea_atomic_u64 *p, uint64_t v) { *p = (LONG64)v; }
static inline uint64_t thea_au64_load(thea_atomic_u64 *p) { return (uint64_t)InterlockedCompareExchange64(p, 0, 0); }
static inline void thea_au64_store(thea_atomic_u64 *p, uint64_t v) { (void)InterlockedExchange64(p, (LONG64)v); }
static inline uint64_t thea_au64_fetch_add(thea_atomic_u64 *p, uint64_t v) { return (uint64_t)InterlockedExchangeAdd64(p, (LONG64)v); }
static inline uint64_t thea_au64_fetch_sub(thea_atomic_u64 *p, uint64_t v) { return (uint64_t)InterlockedExchangeAdd64(p, (LONG64)(0u - v)); }
static inline uint64_t thea_au64_exchange(thea_atomic_u64 *p, uint64_t v) { return (uint64_t)InterlockedExchange64(p, (LONG64)v); }
static inline uint64_t thea_au64_cas(thea_atomic_u64 *p, uint64_t expected, uint64_t desired) {
    return (uint64_t)InterlockedCompareExchange64(p, (LONG64)desired, (LONG64)expected);
}
static inline uintptr_t thea_auptr_load(thea_atomic_uptr *p) { return (uintptr_t)(uint64_t)InterlockedCompareExchange64(p, 0, 0); }
static inline void thea_auptr_store(thea_atomic_uptr *p, uintptr_t v) { (void)InterlockedExchange64(p, (LONG64)(uint64_t)v); }
static inline uint32_t thea_au32_load(thea_atomic_u32 *p) { return (uint32_t)InterlockedCompareExchange(p, 0, 0); }
static inline uint32_t thea_au32_fetch_add(thea_atomic_u32 *p, uint32_t v) { return (uint32_t)InterlockedExchangeAdd(p, (LONG)v); }
static inline uint32_t thea_au32_fetch_sub(thea_atomic_u32 *p, uint32_t v) { return (uint32_t)InterlockedExchangeAdd(p, (LONG)(0u - v)); }
static inline void thea_aint_init(thea_atomic_int *p, int v) { *p = (LONG)v; }
static inline int thea_aint_load(thea_atomic_int *p) { return (int)InterlockedCompareExchange(p, 0, 0); }
static inline void thea_aint_store(thea_atomic_int *p, int v) { (void)InterlockedExchange(p, (LONG)v); }

static int thea_threads_win_err(DWORD err) {
    switch (err) {
        case ERROR_FILE_NOT_FOUND:
        case ERROR_PATH_NOT_FOUND: return ENOENT;
        case ERROR_ACCESS_DENIED: return EACCES;
        case ERROR_INVALID_PARAMETER: return EINVAL;
        default: return EIO;
    }
}
#else
typedef pthread_mutex_t thea_os_mutex_t;
typedef pthread_cond_t thea_os_cond_t;
typedef pthread_t thea_os_thread_t;
#define THEA_OS_MUTEX_INIT PTHREAD_MUTEX_INITIALIZER
#define THEA_OS_COND_INIT PTHREAD_COND_INITIALIZER
#define THEA_OS_THREAD_ENTRY(name, arg) static void *name(void *arg)
#define THEA_OS_THREAD_RETURN return NULL

static inline int thea_os_mutex_init(thea_os_mutex_t *m) { return pthread_mutex_init(m, NULL); }
static inline void thea_os_mutex_destroy(thea_os_mutex_t *m) { pthread_mutex_destroy(m); }
static inline int thea_os_mutex_lock(thea_os_mutex_t *m) { return pthread_mutex_lock(m); }
static inline int thea_os_mutex_trylock(thea_os_mutex_t *m) { return pthread_mutex_trylock(m); }
static inline int thea_os_mutex_unlock(thea_os_mutex_t *m) { return pthread_mutex_unlock(m); }

static inline int thea_os_cond_init(thea_os_cond_t *c) { return pthread_cond_init(c, NULL); }
static inline void thea_os_cond_destroy(thea_os_cond_t *c) { pthread_cond_destroy(c); }
static inline int thea_os_cond_wait(thea_os_cond_t *c, thea_os_mutex_t *m) { return pthread_cond_wait(c, m); }
static inline int32_t thea_os_cond_wait_timeout_ms(thea_os_cond_t *c, thea_os_mutex_t *m, int64_t timeout_ms) {
    struct timespec ts;
    if (clock_gettime(CLOCK_REALTIME, &ts) != 0) return 0;
    if (timeout_ms > 0) {
        /* Clamp to 0xFFFFFFFE ms (~49.7 days, matching Win32 INFINITE - 1) to
         * prevent signed time_t overflow UB and Darwin/POSIX EINVAL rejections. */
        const int64_t max_ms = INT64_C(4294967294);
        int64_t clamped = timeout_ms > max_ms ? max_ms : timeout_ms;
        int64_t add_sec = clamped / 1000;
        long add_nsec = (long)((clamped % 1000) * 1000000L);
        ts.tv_nsec += add_nsec;
        if (ts.tv_nsec >= 1000000000L) {
            ts.tv_nsec -= 1000000000L;
            add_sec += 1;
        }
        if (sizeof(time_t) == 4) {
            int64_t s = (int64_t)ts.tv_sec + add_sec;
            ts.tv_sec = s > INT32_MAX ? (time_t)INT32_MAX : (time_t)s;
        } else if ((int64_t)ts.tv_sec > INT64_MAX - add_sec) {
            ts.tv_sec = (time_t)INT64_MAX;
        } else {
            ts.tv_sec += (time_t)add_sec;
        }
    }
    int rc = pthread_cond_timedwait(c, m, &ts);
    if (rc == 0) return 1;
    if (rc == ETIMEDOUT) return 0;
    return 0;
}
static inline void thea_cpu_relax(void) {
#if defined(__x86_64__) || defined(__i386__)
    __asm__ __volatile__("pause" ::: "memory");
#elif defined(__aarch64__)
    __asm__ __volatile__("yield" ::: "memory");
#else
    sched_yield();
#endif
}
static inline void thea_os_cond_signal(thea_os_cond_t *c) { pthread_cond_signal(c); }
static inline void thea_os_cond_broadcast(thea_os_cond_t *c) { pthread_cond_broadcast(c); }

static inline int thea_os_thread_spawn(thea_os_thread_t *t, void *(*fn)(void *), void *arg) {
    pthread_attr_t attributes;
    if (pthread_attr_init(&attributes)) return -2;
    if (pthread_attr_setstacksize(&attributes, 8u * 1024u * 1024u)) {
        pthread_attr_destroy(&attributes);
        return -2;
    }
    int rc = pthread_create(t, &attributes, fn, arg);
    pthread_attr_destroy(&attributes);
    return rc;
}
static inline int thea_os_thread_is_self(thea_os_thread_t t) { return pthread_equal(t, pthread_self()); }
static inline int thea_os_thread_join(thea_os_thread_t *t) { return pthread_join(*t, NULL); }

typedef _Atomic(uint64_t) thea_atomic_u64;
typedef _Atomic(uintptr_t) thea_atomic_uptr;
typedef _Atomic(uint32_t) thea_atomic_u32;
typedef _Atomic int thea_atomic_int;

static inline void thea_au64_init(thea_atomic_u64 *p, uint64_t v) { atomic_init(p, v); }
static inline uint64_t thea_au64_load(thea_atomic_u64 *p) { return atomic_load_explicit(p, memory_order_seq_cst); }
static inline void thea_au64_store(thea_atomic_u64 *p, uint64_t v) { atomic_store_explicit(p, v, memory_order_seq_cst); }
static inline uint64_t thea_au64_fetch_add(thea_atomic_u64 *p, uint64_t v) { return atomic_fetch_add_explicit(p, v, memory_order_seq_cst); }
static inline uint64_t thea_au64_fetch_sub(thea_atomic_u64 *p, uint64_t v) { return atomic_fetch_sub_explicit(p, v, memory_order_seq_cst); }
static inline uint64_t thea_au64_exchange(thea_atomic_u64 *p, uint64_t v) { return atomic_exchange_explicit(p, v, memory_order_seq_cst); }
static inline uint64_t thea_au64_cas(thea_atomic_u64 *p, uint64_t expected, uint64_t desired) {
    (void)atomic_compare_exchange_strong_explicit(p, &expected, desired, memory_order_seq_cst, memory_order_seq_cst);
    return expected;
}
static inline uintptr_t thea_auptr_load(thea_atomic_uptr *p) { return atomic_load_explicit(p, memory_order_relaxed); }
static inline void thea_auptr_store(thea_atomic_uptr *p, uintptr_t v) { atomic_store_explicit(p, v, memory_order_relaxed); }
/* Order entry and the release-side drain check with slot token invalidation.
 * A reader must either see the revoked token or be counted by the releaser. */
static inline uint32_t thea_au32_load(thea_atomic_u32 *p) { return atomic_load_explicit(p, memory_order_seq_cst); }
static inline uint32_t thea_au32_fetch_add(thea_atomic_u32 *p, uint32_t v) { return atomic_fetch_add_explicit(p, v, memory_order_seq_cst); }
static inline uint32_t thea_au32_fetch_sub(thea_atomic_u32 *p, uint32_t v) { return atomic_fetch_sub_explicit(p, v, memory_order_release); }
static inline void thea_aint_init(thea_atomic_int *p, int v) { atomic_init(p, v); }
static inline int thea_aint_load(thea_atomic_int *p) { return atomic_load(p); }
static inline void thea_aint_store(thea_atomic_int *p, int v) { atomic_store(p, v); }
#endif

typedef uint64_t (*thea_thread_entry_fn)(void *);
typedef uint64_t (*thea_snapshot_fn)(void *);
struct thea_entry {
    uint64_t token;
    thea_thread_entry_fn code;
    size_t count;
    unsigned char *mask;
    thea_snapshot_fn snapshot;
    size_t scalar_slots;
    struct thea_entry *next;
};
struct thea_task {
    uint64_t token, payload, result;
    thea_os_thread_t thread;
    struct thea_entry *entry;
    uintptr_t *globals;
    size_t initialized;
    size_t references;
    int joining, joined, closed;
    int reusable, collecting; /* Worker state under thea_threads_lock. */
    enum { WORKER_IDLE, WORKER_PENDING, WORKER_DONE } work;
    thea_os_cond_t ready;
    struct thea_task *next;
};
struct thea_shared_storage {
    uint64_t count;
    size_t references;
    thea_atomic_u64 words[];
};
#define THEA_SHARED_SLOTS 65536u
#define THEA_SHARED_SLOT_MASK (THEA_SHARED_SLOTS - 1u)
struct thea_shared_slot {
    thea_atomic_u64 token;
    thea_atomic_uptr storage;
    thea_atomic_u32 active_ops;
    uint32_t next_free; /* only while released; protected by thea_threads_lock */
};

struct thea_mutex_storage {
    thea_os_mutex_t mu;
    size_t references;
};
struct thea_mutex_handle {
    uint64_t token;
    struct thea_mutex_storage *storage;
    struct thea_mutex_handle *next;
};

struct thea_cond_storage {
    thea_os_cond_t cv;
    size_t references;
};
struct thea_cond_handle {
    uint64_t token;
    struct thea_cond_storage *storage;
    struct thea_cond_handle *next;
};

struct thea_chan_msg {
    uint64_t u64_val;
    char *bytes;
    int64_t length;
    struct thea_chan_msg *next;
};
struct thea_chan_storage {
    thea_os_mutex_t mu;
    thea_os_cond_t not_empty;
    thea_os_cond_t not_full;
    uint64_t capacity;
    uint64_t count;
    int closed;
    size_t references;
    struct thea_chan_msg *head;
    struct thea_chan_msg *tail;
};
struct thea_chan_handle {
    uint64_t token;
    struct thea_chan_storage *storage;
    struct thea_chan_handle *next;
};

static thea_os_mutex_t thea_threads_lock = THEA_OS_MUTEX_INIT;
static thea_os_cond_t thea_threads_changed = THEA_OS_COND_INIT;
static uint64_t thea_next_thread_token;
static uint64_t thea_next_shared_gen = 1;
static struct thea_entry *thea_entries;
static struct thea_task *thea_tasks;
static THEA_THREADS_TLS struct thea_task *thea_current_task;
static struct thea_shared_slot thea_shared_slots[THEA_SHARED_SLOTS];
static uint32_t thea_shared_unused;
static uint32_t thea_shared_free = THEA_SHARED_SLOTS;
static struct thea_mutex_handle *thea_mutex_handles;
static struct thea_cond_handle *thea_cond_handles;
static struct thea_chan_handle *thea_chan_handles;
static int thea_threads_cleanup_registered;
static void thea_threads_cleanup(void);

static THEA_THREADS_NORETURN void thea_threads_error(const char *message) {
    fprintf(stderr, "Thea threads: %s\n", message);
    fflush(stderr);
    _exit(1);
}
static void *thea_threads_allocate(size_t bytes) {
    void *result = calloc(1, bytes ? bytes : 1);
    if (!result) thea_threads_error("allocation failed");
    return result;
}
static void thea_ensure_cleanup_locked(void) {
    if (!thea_threads_cleanup_registered) {
        if (atexit(thea_threads_cleanup)) thea_threads_error("cannot register resource cleanup");
        thea_threads_cleanup_registered = 1;
    }
}
static uint64_t thea_threads_token_locked(void) {
    if (thea_next_thread_token == UINT64_MAX) thea_threads_error("handle space exhausted");
    thea_ensure_cleanup_locked();
    return ++thea_next_thread_token;
}

static uint64_t thea_register_entry(void *code, void *mask, uint64_t count,
                                    thea_snapshot_fn snapshot, uint64_t scalar_slots) {
    if (!code || count > SIZE_MAX / (2 * sizeof(uintptr_t)) || (count && !mask))
        thea_threads_error("invalid native thread entry metadata");
    if (scalar_slots > SIZE_MAX / sizeof(uint64_t) || (scalar_slots && !snapshot))
        thea_threads_error("invalid LLVM thread entry metadata");
    thea_os_mutex_lock(&thea_threads_lock);
    for (struct thea_entry *entry = thea_entries; entry; entry = entry->next) {
        if (entry->code == (thea_thread_entry_fn)code && entry->count == count &&
            entry->snapshot == snapshot && entry->scalar_slots == scalar_slots &&
            (!count || !memcmp(entry->mask, mask, (size_t)count))) {
            uint64_t result = entry->token;
            thea_os_mutex_unlock(&thea_threads_lock);
            return result;
        }
    }
    struct thea_entry *entry = thea_threads_allocate(sizeof *entry);
    entry->token = thea_threads_token_locked();
    entry->code = (thea_thread_entry_fn)code;
    entry->count = (size_t)count;
    entry->snapshot = snapshot;
    entry->scalar_slots = (size_t)scalar_slots;
    if (count) {
        entry->mask = thea_threads_allocate((size_t)count);
        memcpy(entry->mask, mask, (size_t)count);
    }
    entry->next = thea_entries;
    thea_entries = entry;
    uint64_t result = entry->token;
    thea_os_mutex_unlock(&thea_threads_lock);
    return result;
}
uint64_t thea_thread_register_entry(void *code, void *mask, uint64_t count) {
    return thea_register_entry(code, mask, count, NULL, 0);
}
/* LLVM has no legacy global table. The generated copier reads only scalar
 * symbols and returns the length of the initialized prefix. */
uint64_t thea_ll_thread_register(void *code, thea_snapshot_fn snapshot, uint64_t scalar_slots) {
    return thea_register_entry(code, NULL, 0, snapshot, scalar_slots);
}
void *thea_ll_thread_global(void *symbol, int64_t slot) {
    struct thea_task *task = thea_current_task;
    if (!task) return symbol;
    if (slot < 0 || (uint64_t)slot >= task->initialized)
        thea_threads_error("global used before initialization in native worker");
    return &task->globals[slot];
}
uint64_t thea_thread_payload(void *address) {
    return ((struct thea_task *)address)->payload;
}
void thea_thread_copy_globals(void *address, void *globals) {
    struct thea_task *task = address;
    if (task->entry->count)
        memcpy(globals, task->globals, task->entry->count * 2 * sizeof(uintptr_t));
}
static uint64_t thea_run_entry(struct thea_task *task) {
    thea_current_task = task;
    uint64_t result = task->entry->code(task);
    thea_current_task = NULL;
    return result;
}
THEA_OS_THREAD_ENTRY(thea_thread_run, address) {
    struct thea_task *task = address;
    task->result = thea_run_entry(task);
    THEA_OS_THREAD_RETURN;
}
THEA_OS_THREAD_ENTRY(thea_worker_run, address) {
    struct thea_task *task = address;
    thea_os_mutex_lock(&thea_threads_lock);
    for (;;) {
        while (task->work != WORKER_PENDING && !task->closed)
            thea_os_cond_wait(&task->ready, &thea_threads_lock);
        if (task->work != WORKER_PENDING) break;
        thea_os_mutex_unlock(&thea_threads_lock);
        uint64_t result = thea_run_entry(task);
        thea_os_mutex_lock(&thea_threads_lock);
        task->result = result;
        task->work = WORKER_DONE;
        thea_os_cond_broadcast(&task->ready);
    }
    thea_os_mutex_unlock(&thea_threads_lock);
    THEA_OS_THREAD_RETURN;
}
static void thea_thread_snapshot(struct thea_task *task) {
    /* LLVM entries use native symbols. Only legacy global tables require
     * a synchronous caller frame, including on each reusable submission. */
    if (task->entry->scalar_slots) {
        size_t bytes = task->entry->scalar_slots * sizeof(*task->globals);
        if (!task->globals) task->globals = thea_threads_allocate(bytes);
        if (thea_current_task) {
            /* A nested spawn must see its parent's private assignments. */
            if (task->entry->snapshot != thea_current_task->entry->snapshot ||
                task->entry->scalar_slots != thea_current_task->entry->scalar_slots)
                thea_threads_error("incompatible native thread globals");
            memcpy(task->globals, thea_current_task->globals, bytes);
            task->initialized = thea_current_task->initialized;
        } else {
            task->initialized = task->entry->snapshot(task->globals);
            if (task->initialized > task->entry->scalar_slots)
                thea_threads_error("invalid native thread snapshot");
        }
        return;
    }
    if (!task->entry->count) return;
    struct thea_c_callback_scope *scope = thea_c_callback_current();
    const uintptr_t *parent_globals = (const uintptr_t *)scope->state[3];
    if (!task->globals)
        task->globals = thea_threads_allocate(task->entry->count * 2 * sizeof(uintptr_t));
    for (size_t index = 0; index < task->entry->count; ++index) {
        if (task->entry->mask[index]) {
            if (!parent_globals) thea_threads_error("missing native thread globals");
            task->globals[index * 2] = parent_globals[index * 2];
            task->globals[index * 2 + 1] = parent_globals[index * 2 + 1];
        }
    }
}
static struct thea_entry *thea_entry_lookup_locked(uint64_t entry_token) {
    struct thea_entry *entry = thea_entries;
    while (entry && entry->token != entry_token) entry = entry->next;
    if (!entry) thea_threads_error("invalid native thread entry handle");
    return entry;
}
static uint64_t thea_thread_create(uint64_t entry_token, uint64_t payload, int reusable) {
    thea_os_mutex_lock(&thea_threads_lock);
    struct thea_entry *entry = thea_entry_lookup_locked(entry_token);
    struct thea_task *task = thea_threads_allocate(sizeof *task);
    task->token = thea_threads_token_locked();
    task->entry = entry;
    task->payload = payload;
    task->references = 1;
    task->reusable = reusable;
    if (reusable) {
        if (entry->count) (void)thea_c_callback_current();
        if (thea_os_cond_init(&task->ready))
            thea_threads_error("cannot configure reusable worker");
    } else {
        thea_thread_snapshot(task);
    }
    int create_status = thea_os_thread_spawn(&task->thread, reusable ? thea_worker_run : thea_thread_run, task);
    if (create_status) {
        if (reusable) thea_os_cond_destroy(&task->ready);
        free(task->globals);
        free(task);
        thea_threads_error(create_status == -2 ? "cannot configure native thread stack" : "pthread_create failed");
    }
    task->next = thea_tasks;
    thea_tasks = task;
    uint64_t result = task->token;
    thea_os_mutex_unlock(&thea_threads_lock);
    return result;
}
uint64_t thea_thread_start(uint64_t entry, uint64_t payload) {
    return thea_thread_create(entry, payload, 0);
}
uint64_t thea_worker_start(uint64_t entry) {
    return thea_thread_create(entry, 0, 1);
}
static struct thea_task *thea_thread_acquire(uint64_t token) {
    thea_os_mutex_lock(&thea_threads_lock);
    struct thea_task *task = thea_tasks;
    while (task && task->token != token) task = task->next;
    if (!task || task->closed) thea_threads_error("invalid or closed thread handle");
    ++task->references;
    thea_os_mutex_unlock(&thea_threads_lock);
    return task;
}
static void thea_thread_release_task(struct thea_task *task) {
    thea_os_mutex_lock(&thea_threads_lock);
    if (!--task->references) {
        if (task->reusable) thea_os_cond_destroy(&task->ready);
        free(task->globals);
        free(task);
    }
    thea_os_mutex_unlock(&thea_threads_lock);
}
static uint64_t thea_thread_wait_task(struct thea_task *task) {
    thea_os_mutex_lock(&thea_threads_lock);
    if (!task->joined && thea_os_thread_is_self(task->thread)) thea_threads_error("a thread cannot join itself");
    while (task->joining && !task->joined)
        thea_os_cond_wait(&thea_threads_changed, &thea_threads_lock);
    if (!task->joined) {
        task->joining = 1;
        thea_os_mutex_unlock(&thea_threads_lock);
        if (thea_os_thread_join(&task->thread)) thea_threads_error("pthread_join failed");
        thea_os_mutex_lock(&thea_threads_lock);
        task->joined = 1;
        thea_os_cond_broadcast(&thea_threads_changed);
    }
    uint64_t result = task->result;
    thea_os_mutex_unlock(&thea_threads_lock);
    return result;
}
void thea_worker_submit(uint64_t token, uint64_t payload) {
    struct thea_task *task = thea_thread_acquire(token);
    thea_os_mutex_lock(&thea_threads_lock);
    if (!task->reusable || task->closed || task->work != WORKER_IDLE)
        thea_threads_error("reusable worker is not idle");
    thea_thread_snapshot(task);
    task->payload = payload;
    task->work = WORKER_PENDING;
    thea_os_cond_signal(&task->ready);
    thea_os_mutex_unlock(&thea_threads_lock);
    thea_thread_release_task(task);
}
uint64_t thea_worker_take(uint64_t token) {
    struct thea_task *task = thea_thread_acquire(token);
    thea_os_mutex_lock(&thea_threads_lock);
    if (!task->reusable || task->closed || task->work == WORKER_IDLE || task->collecting ||
        thea_os_thread_is_self(task->thread))
        thea_threads_error("reusable worker has no available result");
    task->collecting = 1;
    while (task->work == WORKER_PENDING)
        thea_os_cond_wait(&task->ready, &thea_threads_lock);
    task->collecting = 0;
    uint64_t result = task->result;
    task->work = WORKER_IDLE;
    thea_os_mutex_unlock(&thea_threads_lock);
    thea_thread_release_task(task);
    return result;
}
uint64_t thea_thread_join(uint64_t token) {
    struct thea_task *task = thea_thread_acquire(token);
    if (task->reusable) thea_threads_error("cannot join reusable worker; collect its result");
    uint64_t result = thea_thread_wait_task(task);
    thea_thread_release_task(task);
    return result;
}
void thea_thread_close(uint64_t token) {
    struct thea_task *task = thea_thread_acquire(token);
    thea_os_mutex_lock(&thea_threads_lock);
    struct thea_task **link = &thea_tasks;
    while (*link && *link != task) link = &(*link)->next;
    if (!*link || task->closed) thea_threads_error("invalid or closed thread handle");
    *link = task->next;
    task->closed = 1;
    if (task->reusable) thea_os_cond_broadcast(&task->ready);
    --task->references;
    thea_os_mutex_unlock(&thea_threads_lock);
    (void)thea_thread_wait_task(task);
    thea_thread_release_task(task);
}

/* Single-producer native byte ring. Outstanding slots include in-flight work
 * AND completed results until collected in submission order. Only indices
 * change hands. A reader has no pointer or handle into the producer's heap. */
struct thea_block {
    uint64_t token, result;
    unsigned char *data;
    size_t length;
    int done;
};

struct thea_byte_queue {
    uint64_t token, writer;
    struct thea_byte_queue *previous;
    struct thea_task snapshot;  /* immutable entry and scalar-global copy */
    struct thea_block *slots;
    unsigned char *bytes;
    size_t capacity, width;
    size_t head, count;         /* producer-owned, never read by workers */
    size_t next, pending;       /* FIFO dispatch under lock */
#ifdef _WIN32
    HANDLE file_handle;
#else
    int fd;
#endif
    int64_t file_size;
    thea_os_thread_t workers[64];
    size_t nworkers;
    thea_os_mutex_t lock;
    thea_os_cond_t work, completion;
    int stopping;
    thea_atomic_int cancelled;
};

/* Queue handles live only on their producer's scope stack. The worker thunk
 * gets one fresh, single-use job token and a new managed heap per block. */
static THEA_THREADS_TLS struct thea_byte_queue *thea_queues, *thea_worker_queue;
static THEA_THREADS_TLS struct thea_block *thea_job, *thea_reader;

static uint64_t thea_block_token(void) {
    thea_os_mutex_lock(&thea_threads_lock);
    uint64_t token = thea_threads_token_locked();
    thea_os_mutex_unlock(&thea_threads_lock);
    return token;
}

static struct thea_byte_queue *thea_queue_owner(uint64_t token) {
    for (struct thea_byte_queue *q = thea_queues; q; q = q->previous) {
        if (q->token != token) continue;
        if (q->writer) thea_threads_error("queue cannot be reentered during a fill");
        return q;
    }
    thea_threads_error("invalid or released byte queue");
}

THEA_OS_THREAD_ENTRY(thea_queue_run, address) {
    struct thea_byte_queue *q = address;
    struct thea_task task = {.entry = q->snapshot.entry, .globals = q->snapshot.globals,
                             .initialized = q->snapshot.initialized};
    /* Each job sees the original snapshot, even if the previous job assigned
     * a scalar global. Legacy thunks already copy their own tables. */
    size_t bytes = task.entry->scalar_slots * sizeof(*task.globals);
    if (bytes) task.globals = thea_threads_allocate(bytes);
    thea_worker_queue = q;
    thea_os_mutex_lock(&q->lock);
    for (;;) {
        while (!q->pending && !q->stopping) thea_os_cond_wait(&q->work, &q->lock);
        if (!q->pending) break;
        struct thea_block *block = &q->slots[q->next];
        q->next = (q->next + 1) % q->capacity;
        --q->pending;
        thea_os_mutex_unlock(&q->lock);

        thea_job = block;
        task.payload = block->token;
        if (bytes) memcpy(task.globals, q->snapshot.globals, bytes);
        uint64_t result = thea_run_entry(&task);
        if (thea_job || thea_reader)
            thea_threads_error("byte worker must call with_received_block once");

        thea_os_mutex_lock(&q->lock);
        block->result = result;
        block->done = 1;
        thea_os_cond_signal(&q->completion);
    }
    thea_os_mutex_unlock(&q->lock);
    if (bytes) free(task.globals);
    thea_worker_queue = NULL;
    THEA_OS_THREAD_RETURN;
}

uint64_t thea_thread_queue_open(uint64_t entry, int64_t workers, int64_t slots, int64_t width) {
    if (workers < 1 || workers > 64 || slots < workers || slots > 4096 ||
        width < 1 || width > (64 * 1024 * 1024) / slots)
        thea_threads_error("invalid byte queue dimensions");
    struct thea_byte_queue *q = thea_threads_allocate(sizeof *q);
    thea_os_mutex_lock(&thea_threads_lock);
    q->token = thea_threads_token_locked();
    q->snapshot.entry = thea_entry_lookup_locked(entry);
    thea_os_mutex_unlock(&thea_threads_lock);
    thea_thread_snapshot(&q->snapshot);
    q->capacity = (size_t)slots;
    q->width = (size_t)width;
#ifdef _WIN32
    q->file_handle = INVALID_HANDLE_VALUE;
#else
    q->fd = -1;
#endif
    q->slots = thea_threads_allocate(q->capacity * sizeof *q->slots);
    q->bytes = thea_threads_allocate(q->capacity * q->width);
    for (size_t i = 0; i < q->capacity; ++i) q->slots[i].data = q->bytes + i * q->width;
    thea_aint_init(&q->cancelled, 0);
    if (thea_os_mutex_init(&q->lock) || thea_os_cond_init(&q->work) ||
        thea_os_cond_init(&q->completion))
        thea_threads_error("cannot configure byte queue");
    for (q->nworkers = 0; q->nworkers < (size_t)workers; ++q->nworkers)
        if (thea_os_thread_spawn(&q->workers[q->nworkers], thea_queue_run, q))
            thea_threads_error("cannot start byte queue worker");
    q->previous = thea_queues;
    thea_queues = q;
    return q->token;
}

int64_t thea_thread_queue_source(uint64_t token, const char *path) {
    struct thea_byte_queue *q = thea_queue_owner(token);
#ifdef _WIN32
    if (q->stopping || q->file_handle != INVALID_HANDLE_VALUE) return -EINVAL;
    HANDLE h = CreateFileA(path, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                           NULL, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    if (h == INVALID_HANDLE_VALUE) return -thea_threads_win_err(GetLastError());
    LARGE_INTEGER sz;
    if (GetFileType(h) != FILE_TYPE_DISK || !GetFileSizeEx(h, &sz) || sz.QuadPart < 0) {
        CloseHandle(h);
        return -EINVAL;
    }
    q->file_handle = h;
    q->file_size = (int64_t)sz.QuadPart;
    return q->file_size;
#else
    if (q->stopping || q->fd >= 0) return -EINVAL;
    int fd = open(path, O_RDONLY | O_CLOEXEC | O_NONBLOCK);
    if (fd < 0) return -errno;
    struct stat st;
    int error = fstat(fd, &st) ? errno : 0;
    if (!error && (!S_ISREG(st.st_mode) || st.st_size < 0)) error = EINVAL;
    if (error) {
        close(fd);
        return -error;
    }
    q->fd = fd;
    q->file_size = st.st_size;
    return q->file_size;
#endif
}

int64_t thea_thread_queue_pending(uint64_t token) {
    return (int64_t)thea_queue_owner(token)->count;
}

int32_t thea_thread_queue_ready(uint64_t token) {
    struct thea_byte_queue *q = thea_queue_owner(token);
    thea_os_mutex_lock(&q->lock);
    int ready = q->count && q->slots[q->head].done;
    thea_os_mutex_unlock(&q->lock);
    return ready;
}

uint64_t thea_thread_queue_take(uint64_t token) {
    struct thea_byte_queue *q = thea_queue_owner(token);
    if (!q->count) thea_threads_error("no outstanding byte block");
    thea_os_mutex_lock(&q->lock);
    struct thea_block *block = &q->slots[q->head];
    while (!block->done) thea_os_cond_wait(&q->completion, &q->lock);
    uint64_t result = block->result;
    q->head = (q->head + 1) % q->capacity;
    --q->count;
    thea_os_mutex_unlock(&q->lock);
    return result;
}

/* Normal scope exit drains all published work. Cancellation discards work
 * still waiting for dispatch. Either way, join before reclaiming any slot. */
static int64_t thea_queue_stop(struct thea_byte_queue *q, int cancel) {
    if (q->stopping) return 0;
    thea_os_mutex_lock(&q->lock);
    q->stopping = 1;
    if (cancel) {
        thea_aint_store(&q->cancelled, 1);
        q->pending = 0;
    }
    thea_os_cond_broadcast(&q->work);
    thea_os_mutex_unlock(&q->lock);
    for (size_t i = 0; i < q->nworkers; ++i)
        if (thea_os_thread_join(&q->workers[i])) thea_threads_error("cannot join byte worker");
    int64_t outstanding = (int64_t)q->count;
    q->count = 0;
#ifdef _WIN32
    if (q->file_handle != INVALID_HANDLE_VALUE) {
        CloseHandle(q->file_handle);
        q->file_handle = INVALID_HANDLE_VALUE;
    }
#else
    if (q->fd >= 0) close(q->fd);
#endif
    free(q->slots);
    free(q->bytes);
    free(q->snapshot.globals);
    return outstanding;
}

int64_t thea_thread_queue_cancel(uint64_t token) {
    return thea_queue_stop(thea_queue_owner(token), 1);
}

void thea_thread_queue_close(uint64_t token) {
    struct thea_byte_queue *q = thea_queue_owner(token);
    if (q != thea_queues) thea_threads_error("byte queues must close in scope order");
    thea_queue_stop(q, 0);
    thea_os_mutex_destroy(&q->lock);
    thea_os_cond_destroy(&q->work);
    thea_os_cond_destroy(&q->completion);
    thea_queues = q->previous;
    free(q);
}

static struct thea_byte_queue *thea_writing_queue(uint64_t lease) {
    for (struct thea_byte_queue *q = thea_queues; q; q = q->previous)
        if (lease && lease == q->writer) return q;
    thea_threads_error("expired block writer");
}

static struct thea_block *thea_queue_tail(struct thea_byte_queue *q) {
    return &q->slots[(q->head + q->count) % q->capacity];
}

uint64_t thea_thread_writer_begin(uint64_t token) {
    struct thea_byte_queue *q = thea_queue_owner(token);
    if (q->stopping || q->count == q->capacity) return 0;
    thea_queue_tail(q)->length = 0;
    q->writer = thea_block_token();
    return q->writer;
}

int64_t thea_thread_writer_len(uint64_t lease) {
    return (int64_t)thea_queue_tail(thea_writing_queue(lease))->length;
}

void thea_thread_writer_append(uint64_t lease, const char *data, int64_t length) {
    struct thea_byte_queue *q = thea_writing_queue(lease);
    struct thea_block *block = thea_queue_tail(q);
    if (length < 0 || (size_t)length > q->width - block->length)
        thea_threads_error("block capacity exceeded");
    if (length) memcpy(block->data + block->length, data, (size_t)length);
    block->length += (size_t)length;
}

void thea_thread_writer_push(uint64_t lease, int64_t value) {
    if (value < 0 || value > 255) thea_threads_error("invalid byte value");
    unsigned char byte = (unsigned char)value;
    thea_thread_writer_append(lease, (const char *)&byte, 1);
}

int64_t thea_thread_writer_read(uint64_t lease, int64_t offset) {
    struct thea_byte_queue *q = thea_writing_queue(lease);
    struct thea_block *block = thea_queue_tail(q);
#ifdef _WIN32
    if (offset < 0 || q->file_handle == INVALID_HANDLE_VALUE || block->length) return -EINVAL;
    if (offset >= q->file_size) return 0;
    size_t n = q->width;
    if (q->file_size - offset < (int64_t)n) n = (size_t)(q->file_size - offset);
    size_t at = 0;
    while (at < n) {
        OVERLAPPED ov;
        memset(&ov, 0, sizeof(ov));
        uint64_t pos = (uint64_t)offset + (uint64_t)at;
        ov.Offset = (DWORD)(pos & 0xFFFFFFFFu);
        ov.OffsetHigh = (DWORD)(pos >> 32);
        DWORD want = (DWORD)((n - at) > (size_t)INT_MAX ? (size_t)INT_MAX : (n - at));
        DWORD got = 0;
        if (!ReadFile(q->file_handle, block->data + at, want, &got, &ov))
            return -thea_threads_win_err(GetLastError());
        if (got == 0) return -EIO;
        at += (size_t)got;
    }
    block->length = n;
    return (int64_t)n;
#else
    if (offset < 0 || q->fd < 0 || block->length) return -EINVAL;
    if (offset >= q->file_size) return 0;
    size_t n = q->width;
    if (q->file_size - offset < (int64_t)n) n = (size_t)(q->file_size - offset);
    size_t at = 0;
    while (at < n) {
        ssize_t got = pread(q->fd, block->data + at, n - at, offset + (int64_t)at);
        if (got < 0 && errno == EINTR) continue;
        if (got <= 0) return got ? -errno : -EIO;
        at += (size_t)got;
    }
    block->length = n;
    return (int64_t)n;
#endif
}

void thea_thread_writer_commit(uint64_t lease) {
    struct thea_byte_queue *q = thea_writing_queue(lease);
    struct thea_block *block = thea_queue_tail(q);
    q->writer = 0; /* revoke write access BEFORE publishing */
    if (!block->length) return;
    block->token = thea_block_token();
    block->done = 0;
    thea_os_mutex_lock(&q->lock);
    ++q->count;
    ++q->pending;
    thea_os_cond_signal(&q->work);
    thea_os_mutex_unlock(&q->lock);
}

uint64_t thea_thread_reader_begin(uint64_t job) {
    if (!thea_job || thea_job->token != job)
        thea_threads_error("invalid or consumed byte job");
    thea_reader = thea_job;
    thea_job = NULL;
    return job;
}

static struct thea_block *thea_reading_block(uint64_t lease) {
    if (!thea_reader || thea_reader->token != lease)
        thea_threads_error("expired block reader");
    return thea_reader;
}

void thea_thread_reader_end(uint64_t lease) {
    thea_reading_block(lease);
    thea_reader = NULL;
}

int64_t thea_thread_reader_len(uint64_t lease) {
    return (int64_t)thea_reading_block(lease)->length;
}

int64_t thea_thread_reader_at(uint64_t lease, int64_t index) {
    struct thea_block *block = thea_reading_block(lease);
    if (index < 0 || (size_t)index >= block->length)
        thea_threads_error("block byte out of bounds");
    return block->data[index];
}

uint64_t thea_thread_reader_word(uint64_t lease, int64_t offset) {
    struct thea_block *block = thea_reading_block(lease);
    if (offset < 0 || (size_t)offset > block->length || block->length - (size_t)offset < 8)
        thea_threads_error("block word out of bounds");
    uint64_t result;
    /* Both supported native ABIs are little-endian. Do not assume alignment. */
    memcpy(&result, block->data + offset, sizeof result);
    return result;
}

int32_t thea_thread_reader_cancelled(uint64_t lease) {
    thea_reading_block(lease);
    return thea_aint_load(&thea_worker_queue->cancelled);
}

/* The registry lock protects issuance and recycling, never a word access.
 * Adjacent retained handles otherwise bounce the same cache line on every
 * active_ops increment/decrement, even for read-only workers. Hand out fresh
 * slots by column in a table eight slots wide (192 bytes on native targets).
 * The transpose visits every slot once; a free list in the existing padding
 * reuses that spread without scanning all live handles or growing the table. */
static uint32_t thea_shared_slot_locked(void) {
    uint32_t *link = &thea_shared_free;
    while (*link != THEA_SHARED_SLOTS) {
        uint32_t i = *link;
        struct thea_shared_slot *slot = &thea_shared_slots[i];
        if (!thea_au32_load(&slot->active_ops)) {
            *link = slot->next_free;
            return i;
        }
        link = &slot->next_free;
    }
    if (thea_shared_unused == THEA_SHARED_SLOTS)
        thea_threads_error("shared buffer handle table exhausted");
    const uint32_t columns = 8, rows = THEA_SHARED_SLOTS / columns;
    uint32_t index = thea_shared_unused++;
    return (index % rows) * columns + index / rows;
}
static uint64_t thea_shared_alloc_slot_locked(struct thea_shared_storage *storage) {
    thea_ensure_cleanup_locked();
    uint32_t i = thea_shared_slot_locked();
    uint64_t gen = thea_next_shared_gen++;
    if (gen == 0 || gen > ((uint64_t)1 << 47)) thea_threads_error("shared buffer handle space exhausted");
    uint64_t tok = (gen << 16) | (uint64_t)i;
    if (storage->references == SIZE_MAX) thea_threads_error("shared buffer reference count overflow");
    ++storage->references;
    thea_auptr_store(&thea_shared_slots[i].storage, (uintptr_t)storage);
    thea_au64_store(&thea_shared_slots[i].token, tok);
    return tok;
}
static struct thea_shared_slot *thea_shared_enter_lockfree(uint64_t token, struct thea_shared_storage **out_storage) {
    if (token == 0) thea_threads_error("invalid or released shared buffer handle");
    uint32_t idx = (uint32_t)(token & THEA_SHARED_SLOT_MASK);
    struct thea_shared_slot *slot = &thea_shared_slots[idx];
    thea_au32_fetch_add(&slot->active_ops, 1u);
    if (thea_au64_load(&slot->token) != token) {
        thea_au32_fetch_sub(&slot->active_ops, 1u);
        thea_threads_error("invalid or released shared buffer handle");
    }
    struct thea_shared_storage *st = (struct thea_shared_storage *)thea_auptr_load(&slot->storage);
    if (!st) {
        thea_au32_fetch_sub(&slot->active_ops, 1u);
        thea_threads_error("invalid or released shared buffer handle");
    }
    *out_storage = st;
    return slot;
}
static void thea_shared_leave_lockfree(struct thea_shared_slot *slot) {
    thea_au32_fetch_sub(&slot->active_ops, 1u);
}
uint64_t thea_shared_new(uint64_t count, uint64_t initial) {
    if (count > (SIZE_MAX - sizeof(struct thea_shared_storage)) / sizeof(thea_atomic_u64))
        thea_threads_error("shared buffer size exceeds native range");
    struct thea_shared_storage *storage = thea_threads_allocate(sizeof *storage + (size_t)count * sizeof(storage->words[0]));
    storage->count = count;
    for (uint64_t index = 0; index < count; ++index) thea_au64_init(&storage->words[index], initial);
    thea_os_mutex_lock(&thea_threads_lock);
    uint64_t token = thea_shared_alloc_slot_locked(storage);
    thea_os_mutex_unlock(&thea_threads_lock);
    return token;
}
uint64_t thea_shared_retain(uint64_t token) {
    if (token == 0) thea_threads_error("invalid or released shared buffer handle");
    thea_os_mutex_lock(&thea_threads_lock);
    uint32_t idx = (uint32_t)(token & THEA_SHARED_SLOT_MASK);
    if (thea_au64_load(&thea_shared_slots[idx].token) != token)
        thea_threads_error("invalid or released shared buffer handle");
    struct thea_shared_storage *st = (struct thea_shared_storage *)thea_auptr_load(&thea_shared_slots[idx].storage);
    uint64_t result = thea_shared_alloc_slot_locked(st);
    thea_os_mutex_unlock(&thea_threads_lock);
    return result;
}
void thea_shared_release(uint64_t token) {
    if (token == 0) thea_threads_error("invalid or released shared buffer handle");
    thea_os_mutex_lock(&thea_threads_lock);
    uint32_t idx = (uint32_t)(token & THEA_SHARED_SLOT_MASK);
    struct thea_shared_slot *slot = &thea_shared_slots[idx];
    if (thea_au64_load(&slot->token) != token)
        thea_threads_error("invalid or released shared buffer handle");
    struct thea_shared_storage *st = (struct thea_shared_storage *)thea_auptr_load(&slot->storage);
    thea_au64_store(&slot->token, 0);
    while (thea_au32_load(&slot->active_ops) != 0) {
        /* Bounded wait for in-flight lock-free atomic instruction. */
        thea_cpu_relax();
    }
    thea_auptr_store(&slot->storage, 0);
    slot->next_free = thea_shared_free;
    thea_shared_free = idx;
    if (!--st->references) free(st);
    thea_os_mutex_unlock(&thea_threads_lock);
}
uint64_t thea_shared_len(uint64_t token) {
    struct thea_shared_storage *st = NULL;
    struct thea_shared_slot *slot = thea_shared_enter_lockfree(token, &st);
    uint64_t result = st->count;
    thea_shared_leave_lockfree(slot);
    return result;
}
uint64_t thea_shared_load(uint64_t token, uint64_t index) {
    struct thea_shared_storage *st = NULL;
    struct thea_shared_slot *slot = thea_shared_enter_lockfree(token, &st);
    if (index >= st->count) { thea_shared_leave_lockfree(slot); thea_threads_error("shared buffer index out of bounds"); }
    uint64_t value = thea_au64_load(&st->words[index]);
    thea_shared_leave_lockfree(slot);
    return value;
}
void thea_shared_store(uint64_t token, uint64_t index, uint64_t value) {
    struct thea_shared_storage *st = NULL;
    struct thea_shared_slot *slot = thea_shared_enter_lockfree(token, &st);
    if (index >= st->count) { thea_shared_leave_lockfree(slot); thea_threads_error("shared buffer index out of bounds"); }
    thea_au64_store(&st->words[index], value);
    thea_shared_leave_lockfree(slot);
}
uint64_t thea_shared_fetch_add(uint64_t token, uint64_t index, uint64_t value) {
    struct thea_shared_storage *st = NULL;
    struct thea_shared_slot *slot = thea_shared_enter_lockfree(token, &st);
    if (index >= st->count) { thea_shared_leave_lockfree(slot); thea_threads_error("shared buffer index out of bounds"); }
    uint64_t previous = thea_au64_fetch_add(&st->words[index], value);
    thea_shared_leave_lockfree(slot);
    return previous;
}
uint64_t thea_shared_fetch_sub(uint64_t token, uint64_t index, uint64_t value) {
    struct thea_shared_storage *st = NULL;
    struct thea_shared_slot *slot = thea_shared_enter_lockfree(token, &st);
    if (index >= st->count) { thea_shared_leave_lockfree(slot); thea_threads_error("shared buffer index out of bounds"); }
    uint64_t previous = thea_au64_fetch_sub(&st->words[index], value);
    thea_shared_leave_lockfree(slot);
    return previous;
}
uint64_t thea_shared_exchange(uint64_t token, uint64_t index, uint64_t value) {
    struct thea_shared_storage *st = NULL;
    struct thea_shared_slot *slot = thea_shared_enter_lockfree(token, &st);
    if (index >= st->count) { thea_shared_leave_lockfree(slot); thea_threads_error("shared buffer index out of bounds"); }
    uint64_t previous = thea_au64_exchange(&st->words[index], value);
    thea_shared_leave_lockfree(slot);
    return previous;
}
uint64_t thea_shared_cas(uint64_t token, uint64_t index, uint64_t expected, uint64_t desired) {
    struct thea_shared_storage *st = NULL;
    struct thea_shared_slot *slot = thea_shared_enter_lockfree(token, &st);
    if (index >= st->count) { thea_shared_leave_lockfree(slot); thea_threads_error("shared buffer index out of bounds"); }
    uint64_t result = thea_au64_cas(&st->words[index], expected, desired);
    thea_shared_leave_lockfree(slot);
    return result;
}

/* OS Mutex */
static struct thea_mutex_storage *thea_mutex_pin(uint64_t token) {
    thea_os_mutex_lock(&thea_threads_lock);
    struct thea_mutex_handle *h = thea_mutex_handles;
    while (h && h->token != token) h = h->next;
    if (!h) thea_threads_error("invalid or released mutex handle");
    struct thea_mutex_storage *st = h->storage;
    ++st->references;
    thea_os_mutex_unlock(&thea_threads_lock);
    return st;
}
static void thea_mutex_unpin(struct thea_mutex_storage *st) {
    thea_os_mutex_lock(&thea_threads_lock);
    if (!--st->references) {
        thea_os_mutex_destroy(&st->mu);
        free(st);
    }
    thea_os_mutex_unlock(&thea_threads_lock);
}
static uint64_t thea_mutex_wrap_locked(struct thea_mutex_storage *st) {
    struct thea_mutex_handle *h = thea_threads_allocate(sizeof *h);
    h->token = thea_threads_token_locked();
    h->storage = st;
    h->next = thea_mutex_handles;
    thea_mutex_handles = h;
    ++st->references;
    return h->token;
}
uint64_t thea_mutex_new(void) {
    struct thea_mutex_storage *st = thea_threads_allocate(sizeof *st);
    if (thea_os_mutex_init(&st->mu)) thea_threads_error("pthread_mutex_init failed");
    thea_os_mutex_lock(&thea_threads_lock);
    uint64_t tok = thea_mutex_wrap_locked(st);
    thea_os_mutex_unlock(&thea_threads_lock);
    return tok;
}
uint64_t thea_mutex_retain(uint64_t token) {
    thea_os_mutex_lock(&thea_threads_lock);
    struct thea_mutex_handle *h = thea_mutex_handles;
    while (h && h->token != token) h = h->next;
    if (!h) thea_threads_error("invalid or released mutex handle");
    uint64_t tok = thea_mutex_wrap_locked(h->storage);
    thea_os_mutex_unlock(&thea_threads_lock);
    return tok;
}
void thea_mutex_release(uint64_t token) {
    thea_os_mutex_lock(&thea_threads_lock);
    struct thea_mutex_handle **link = &thea_mutex_handles;
    while (*link && (*link)->token != token) link = &(*link)->next;
    if (!*link) thea_threads_error("invalid or released mutex handle");
    struct thea_mutex_handle *h = *link;
    *link = h->next;
    struct thea_mutex_storage *st = h->storage;
    free(h);
    if (!--st->references) {
        thea_os_mutex_destroy(&st->mu);
        free(st);
    }
    thea_os_mutex_unlock(&thea_threads_lock);
}
void thea_mutex_lock(uint64_t token) {
    struct thea_mutex_storage *st = thea_mutex_pin(token);
    if (thea_os_mutex_lock(&st->mu)) thea_threads_error("pthread_mutex_lock failed");
    thea_mutex_unpin(st);
}
int32_t thea_mutex_try_lock(uint64_t token) {
    struct thea_mutex_storage *st = thea_mutex_pin(token);
    int rc = thea_os_mutex_trylock(&st->mu);
    thea_mutex_unpin(st);
    if (rc == 0) return 1;
    if (rc == EBUSY) return 0;
    thea_threads_error("pthread_mutex_trylock failed");
}
void thea_mutex_unlock(uint64_t token) {
    struct thea_mutex_storage *st = thea_mutex_pin(token);
    if (thea_os_mutex_unlock(&st->mu)) thea_threads_error("pthread_mutex_unlock failed");
    thea_mutex_unpin(st);
}

/* OS Condvar */
static struct thea_cond_storage *thea_cond_pin(uint64_t token) {
    thea_os_mutex_lock(&thea_threads_lock);
    struct thea_cond_handle *h = thea_cond_handles;
    while (h && h->token != token) h = h->next;
    if (!h) thea_threads_error("invalid or released condvar handle");
    struct thea_cond_storage *st = h->storage;
    ++st->references;
    thea_os_mutex_unlock(&thea_threads_lock);
    return st;
}
static void thea_cond_unpin(struct thea_cond_storage *st) {
    thea_os_mutex_lock(&thea_threads_lock);
    if (!--st->references) {
        thea_os_cond_destroy(&st->cv);
        free(st);
    }
    thea_os_mutex_unlock(&thea_threads_lock);
}
static uint64_t thea_cond_wrap_locked(struct thea_cond_storage *st) {
    struct thea_cond_handle *h = thea_threads_allocate(sizeof *h);
    h->token = thea_threads_token_locked();
    h->storage = st;
    h->next = thea_cond_handles;
    thea_cond_handles = h;
    ++st->references;
    return h->token;
}
uint64_t thea_cond_new(void) {
    struct thea_cond_storage *st = thea_threads_allocate(sizeof *st);
    if (thea_os_cond_init(&st->cv)) thea_threads_error("pthread_cond_init failed");
    thea_os_mutex_lock(&thea_threads_lock);
    uint64_t tok = thea_cond_wrap_locked(st);
    thea_os_mutex_unlock(&thea_threads_lock);
    return tok;
}
uint64_t thea_cond_retain(uint64_t token) {
    thea_os_mutex_lock(&thea_threads_lock);
    struct thea_cond_handle *h = thea_cond_handles;
    while (h && h->token != token) h = h->next;
    if (!h) thea_threads_error("invalid or released condvar handle");
    uint64_t tok = thea_cond_wrap_locked(h->storage);
    thea_os_mutex_unlock(&thea_threads_lock);
    return tok;
}
void thea_cond_release(uint64_t token) {
    thea_os_mutex_lock(&thea_threads_lock);
    struct thea_cond_handle **link = &thea_cond_handles;
    while (*link && (*link)->token != token) link = &(*link)->next;
    if (!*link) thea_threads_error("invalid or released condvar handle");
    struct thea_cond_handle *h = *link;
    *link = h->next;
    struct thea_cond_storage *st = h->storage;
    free(h);
    if (!--st->references) {
        thea_os_cond_destroy(&st->cv);
        free(st);
    }
    thea_os_mutex_unlock(&thea_threads_lock);
}
void thea_cond_wait(uint64_t cond_handle, uint64_t mutex_handle) {
    struct thea_cond_storage *cv = thea_cond_pin(cond_handle);
    struct thea_mutex_storage *mu = thea_mutex_pin(mutex_handle);
    (void)thea_os_cond_wait(&cv->cv, &mu->mu);
    thea_mutex_unpin(mu);
    thea_cond_unpin(cv);
}
int32_t thea_cond_wait_timeout_ms(uint64_t cond_handle, uint64_t mutex_handle, int64_t timeout_ms) {
    struct thea_cond_storage *cv = thea_cond_pin(cond_handle);
    struct thea_mutex_storage *mu = thea_mutex_pin(mutex_handle);
    int32_t woke = thea_os_cond_wait_timeout_ms(&cv->cv, &mu->mu, timeout_ms);
    thea_mutex_unpin(mu);
    thea_cond_unpin(cv);
    return woke;
}
void thea_cond_signal(uint64_t cond_handle) {
    struct thea_cond_storage *cv = thea_cond_pin(cond_handle);
    thea_os_cond_signal(&cv->cv);
    thea_cond_unpin(cv);
}
void thea_cond_broadcast(uint64_t cond_handle) {
    struct thea_cond_storage *cv = thea_cond_pin(cond_handle);
    thea_os_cond_broadcast(&cv->cv);
    thea_cond_unpin(cv);
}

/* Thread-safe MPMC Channel */
static void thea_chan_destroy(struct thea_chan_storage *st) {
    struct thea_chan_msg *m = st->head;
    while (m) {
        struct thea_chan_msg *next = m->next;
        free(m->bytes);
        free(m);
        m = next;
    }
    thea_os_cond_destroy(&st->not_full);
    thea_os_cond_destroy(&st->not_empty);
    thea_os_mutex_destroy(&st->mu);
    free(st);
}
static struct thea_chan_storage *thea_chan_pin(uint64_t token) {
    thea_os_mutex_lock(&thea_threads_lock);
    struct thea_chan_handle *h = thea_chan_handles;
    while (h && h->token != token) h = h->next;
    if (!h) thea_threads_error("invalid or released channel handle");
    struct thea_chan_storage *st = h->storage;
    ++st->references;
    thea_os_mutex_unlock(&thea_threads_lock);
    return st;
}
static void thea_chan_unpin(struct thea_chan_storage *st) {
    thea_os_mutex_lock(&thea_threads_lock);
    if (!--st->references) thea_chan_destroy(st);
    thea_os_mutex_unlock(&thea_threads_lock);
}
static uint64_t thea_chan_wrap_locked(struct thea_chan_storage *st) {
    struct thea_chan_handle *h = thea_threads_allocate(sizeof *h);
    h->token = thea_threads_token_locked();
    h->storage = st;
    h->next = thea_chan_handles;
    thea_chan_handles = h;
    ++st->references;
    return h->token;
}
uint64_t thea_chan_new(uint64_t capacity) {
    struct thea_chan_storage *st = thea_threads_allocate(sizeof *st);
    thea_os_mutex_init(&st->mu);
    thea_os_cond_init(&st->not_empty);
    thea_os_cond_init(&st->not_full);
    st->capacity = capacity;
    thea_os_mutex_lock(&thea_threads_lock);
    uint64_t tok = thea_chan_wrap_locked(st);
    thea_os_mutex_unlock(&thea_threads_lock);
    return tok;
}
uint64_t thea_chan_retain(uint64_t token) {
    thea_os_mutex_lock(&thea_threads_lock);
    struct thea_chan_handle *h = thea_chan_handles;
    while (h && h->token != token) h = h->next;
    if (!h) thea_threads_error("invalid or released channel handle");
    uint64_t tok = thea_chan_wrap_locked(h->storage);
    thea_os_mutex_unlock(&thea_threads_lock);
    return tok;
}
void thea_chan_release(uint64_t token) {
    thea_os_mutex_lock(&thea_threads_lock);
    struct thea_chan_handle **link = &thea_chan_handles;
    while (*link && (*link)->token != token) link = &(*link)->next;
    if (!*link) thea_threads_error("invalid or released channel handle");
    struct thea_chan_handle *h = *link;
    *link = h->next;
    struct thea_chan_storage *st = h->storage;
    free(h);
    if (!--st->references) thea_chan_destroy(st);
    thea_os_mutex_unlock(&thea_threads_lock);
}
void thea_chan_close(uint64_t token) {
    struct thea_chan_storage *st = thea_chan_pin(token);
    thea_os_mutex_lock(&st->mu);
    st->closed = 1;
    thea_os_cond_broadcast(&st->not_empty);
    thea_os_cond_broadcast(&st->not_full);
    thea_os_mutex_unlock(&st->mu);
    thea_chan_unpin(st);
}
int32_t thea_chan_is_closed(uint64_t token) {
    struct thea_chan_storage *st = thea_chan_pin(token);
    thea_os_mutex_lock(&st->mu);
    int32_t res = st->closed ? 1 : 0;
    thea_os_mutex_unlock(&st->mu);
    thea_chan_unpin(st);
    return res;
}
int64_t thea_chan_len(uint64_t token) {
    struct thea_chan_storage *st = thea_chan_pin(token);
    thea_os_mutex_lock(&st->mu);
    int64_t res = (int64_t)st->count;
    thea_os_mutex_unlock(&st->mu);
    thea_chan_unpin(st);
    return res;
}
static int32_t thea_chan_push_impl(struct thea_chan_storage *st, uint64_t u64_val, const char *data, int64_t length, int blocking) {
    thea_os_mutex_lock(&st->mu);
    while (!st->closed && st->capacity > 0 && st->count >= st->capacity) {
        if (!blocking) {
            thea_os_mutex_unlock(&st->mu);
            return 0;
        }
        thea_os_cond_wait(&st->not_full, &st->mu);
    }
    if (st->closed) {
        thea_os_mutex_unlock(&st->mu);
        return blocking ? 0 : -1;
    }
    struct thea_chan_msg *m = thea_threads_allocate(sizeof *m);
    m->u64_val = u64_val;
    m->length = length;
    if (length >= 0) {
        m->bytes = thea_threads_allocate((size_t)length + 1);
        if (length > 0 && data) memcpy(m->bytes, data, (size_t)length);
    }
    if (st->tail) st->tail->next = m; else st->head = m;
    st->tail = m;
    st->count++;
    thea_os_cond_signal(&st->not_empty);
    thea_os_mutex_unlock(&st->mu);
    return 1;
}
static struct thea_chan_msg *thea_chan_pop_impl(struct thea_chan_storage *st, int blocking, int *out_closed) {
    thea_os_mutex_lock(&st->mu);
    while (!st->head && !st->closed) {
        if (!blocking) {
            *out_closed = 0;
            thea_os_mutex_unlock(&st->mu);
            return NULL;
        }
        thea_os_cond_wait(&st->not_empty, &st->mu);
    }
    if (!st->head) {
        *out_closed = 1;
        thea_os_mutex_unlock(&st->mu);
        return NULL;
    }
    struct thea_chan_msg *m = st->head;
    st->head = m->next;
    if (!st->head) st->tail = NULL;
    st->count--;
    *out_closed = 0;
    thea_os_cond_signal(&st->not_full);
    thea_os_mutex_unlock(&st->mu);
    return m;
}
int32_t thea_chan_send_u64(uint64_t handle, uint64_t value) {
    struct thea_chan_storage *st = thea_chan_pin(handle);
    int32_t rc = thea_chan_push_impl(st, value, NULL, -1, 1);
    thea_chan_unpin(st);
    return rc;
}
int32_t thea_chan_try_send_u64(uint64_t handle, uint64_t value) {
    struct thea_chan_storage *st = thea_chan_pin(handle);
    int32_t rc = thea_chan_push_impl(st, value, NULL, -1, 0);
    thea_chan_unpin(st);
    return rc;
}
int32_t thea_chan_recv_u64(uint64_t handle, uint64_t *out_value) {
    struct thea_chan_storage *st = thea_chan_pin(handle);
    int closed = 0;
    struct thea_chan_msg *m = thea_chan_pop_impl(st, 1, &closed);
    thea_chan_unpin(st);
    if (!m) return 0;
    if (out_value) *out_value = m->u64_val;
    free(m->bytes);
    free(m);
    return 1;
}
int32_t thea_chan_try_recv_u64(uint64_t handle, uint64_t *out_value) {
    struct thea_chan_storage *st = thea_chan_pin(handle);
    int closed = 0;
    struct thea_chan_msg *m = thea_chan_pop_impl(st, 0, &closed);
    thea_chan_unpin(st);
    if (!m) return closed ? -1 : 0;
    if (out_value) *out_value = m->u64_val;
    free(m->bytes);
    free(m);
    return 1;
}
int32_t thea_chan_send_bytes(uint64_t handle, const char *data, int64_t length) {
    if (length < 0) thea_threads_error("negative channel byte length");
    struct thea_chan_storage *st = thea_chan_pin(handle);
    int32_t rc = thea_chan_push_impl(st, 0, data, length, 1);
    thea_chan_unpin(st);
    return rc;
}
int32_t thea_chan_try_send_bytes(uint64_t handle, const char *data, int64_t length) {
    if (length < 0) thea_threads_error("negative channel byte length");
    struct thea_chan_storage *st = thea_chan_pin(handle);
    int32_t rc = thea_chan_push_impl(st, 0, data, length, 0);
    thea_chan_unpin(st);
    return rc;
}
void *thea_chan_recv_bytes(uint64_t handle, int64_t *out_length) {
    struct thea_chan_storage *st = thea_chan_pin(handle);
    int closed = 0;
    struct thea_chan_msg *m = thea_chan_pop_impl(st, 1, &closed);
    thea_chan_unpin(st);
    if (!m) {
        if (out_length) *out_length = -1;
        return NULL;
    }
    char *bytes = m->bytes;
    if (out_length) *out_length = m->length >= 0 ? m->length : 0;
    free(m);
    return bytes;
}
void *thea_chan_try_recv_bytes(uint64_t handle, int64_t *out_length) {
    struct thea_chan_storage *st = thea_chan_pin(handle);
    int closed = 0;
    struct thea_chan_msg *m = thea_chan_pop_impl(st, 0, &closed);
    thea_chan_unpin(st);
    if (!m) {
        if (out_length) *out_length = closed ? -1 : -2;
        return NULL;
    }
    char *bytes = m->bytes;
    if (out_length) *out_length = m->length >= 0 ? m->length : 0;
    free(m);
    return bytes;
}
void thea_chan_free_bytes(void *ptr) {
    free(ptr);
}

static void thea_threads_cleanup(void) {
    for (;;) {
        thea_os_mutex_lock(&thea_threads_lock);
        uint64_t token = thea_tasks ? thea_tasks->token : 0;
        thea_os_mutex_unlock(&thea_threads_lock);
        if (!token) break;
        thea_thread_close(token);
    }
    thea_os_mutex_lock(&thea_threads_lock);
    for (uint32_t i = 0; i < THEA_SHARED_SLOTS; ++i) {
        if (thea_au64_load(&thea_shared_slots[i].token) != 0) {
            struct thea_shared_storage *st = (struct thea_shared_storage *)thea_auptr_load(&thea_shared_slots[i].storage);
            thea_au64_store(&thea_shared_slots[i].token, 0);
            thea_auptr_store(&thea_shared_slots[i].storage, 0);
            if (st && !--st->references) free(st);
        }
    }
    while (thea_mutex_handles) {
        struct thea_mutex_handle *h = thea_mutex_handles;
        thea_mutex_handles = h->next;
        if (!--h->storage->references) { thea_os_mutex_destroy(&h->storage->mu); free(h->storage); }
        free(h);
    }
    while (thea_cond_handles) {
        struct thea_cond_handle *h = thea_cond_handles;
        thea_cond_handles = h->next;
        if (!--h->storage->references) { thea_os_cond_destroy(&h->storage->cv); free(h->storage); }
        free(h);
    }
    while (thea_chan_handles) {
        struct thea_chan_handle *h = thea_chan_handles;
        thea_chan_handles = h->next;
        if (!--h->storage->references) thea_chan_destroy(h->storage);
        free(h);
    }
    while (thea_entries) {
        struct thea_entry *entry = thea_entries;
        thea_entries = entry->next;
        free(entry->mask);
        free(entry);
    }
    thea_os_mutex_unlock(&thea_threads_lock);
}
