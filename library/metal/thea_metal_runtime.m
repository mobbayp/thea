// Native Apple Silicon Metal compute runtime bridge for Thea's unified LLVM 23 backend.
// Uses zero-copy unified MTLResourceStorageModeShared buffers, live runtime MSL compilation
// via [MTLDevice newLibraryWithSource:options:error:], thread-safe in-process pipeline caching
// (os_unfair_lock), atomic launch counters, and hardware GPU command-buffer timestamps.
#import <Foundation/Foundation.h>
#import <Metal/Metal.h>
#include <os/lock.h>
#include <pthread/qos.h>
#include <sched.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef struct TheaMetalParams {
    int64_t ints[32];
    float floats[32];
    uint64_t int_count;
    uint64_t float_count;
    uint64_t buf_lens[16];
} TheaMetalParams;

typedef struct TheaMetalStr {
    char *data;
    int64_t len;
} TheaMetalStr;

typedef struct TheaMetalKernel TheaMetalKernel;

typedef struct TheaMetalPsoEntry {
    uint64_t hash;
    size_t src_len;
    int32_t fast_math;
    char *entry_name;
    char *src_copy;
    void *pso_retained; // ARC-safe (__bridge_retained id<MTLComputePipelineState>)
    TheaMetalKernel *cached_kernel;
    NSUInteger max_threads;
    NSUInteger simd_width;
} TheaMetalPsoEntry;

typedef struct TheaMetalInflightBlit {
    void *cmd_retained;   // (__bridge_retained id<MTLCommandBuffer>)
    void **bufs_retained; // array of (__bridge_retained id<MTLBuffer>)
    int32_t bufs_len;
    uint64_t bytes;
} TheaMetalInflightBlit;

typedef struct TheaMetalDevice {
    id<MTLDevice> device;
    id<MTLCommandQueue> queue;
    id<NSObject> activity;
#if __MAC_OS_X_VERSION_MAX_ALLOWED >= 150000
    id residency_set; // id<MTLResidencySet> on macOS 15+
    int32_t residency_dirty;
    int32_t residency_removals;
    uint64_t residency_removed_bytes;
#endif
    os_unfair_lock pso_lock;
    TheaMetalPsoEntry *pso_fast;
    int32_t pso_fast_len;
    int32_t pso_fast_cap;
    int32_t pso_last_idx;
    _Atomic double last_gpu_ms;
    _Atomic uint64_t launches;
    os_unfair_lock batch_lock;
    id<MTLCommandBuffer> batch_cmd;
    id<MTLComputeCommandEncoder> batch_enc;
    id<MTLCommandBuffer> inflight_cmd;
    id<MTLCommandBuffer> pending_blit_cmd;
    id<MTLBlitCommandEncoder> pending_blit_enc;
    id<MTLCommandBuffer> draining_blit_cmd;
    uint64_t pending_blit_bytes;
    uint64_t pending_freed_bytes;
    uint64_t inflight_blit_bytes;
    void **pending_blit_bufs; // (__bridge_retained id<MTLBuffer>)
    int32_t pending_blit_bufs_len;
    int32_t pending_blit_bufs_cap;
    TheaMetalInflightBlit *inflight_blits;
    int32_t inflight_blits_len;
    int32_t inflight_blits_cap;
    int32_t batch_depth;
    _Atomic int32_t has_pending_work;
    _Atomic uint32_t refcount;
} TheaMetalDevice;

// Buffers >= 512 KiB are zero-filled on the GPU via an unretained MTLBlitCommandEncoder
// (with explicit synchronous MTLBuffer release upon completion) so large allocations wire
// pages into GPU IOMMU upfront without dirtying CPU caches or delaying VRAM reclamation.
// Live zero-fills batch into a single continuous GPU blit pass (up to 2 GiB) for peak
// memory-fabric throughput, freed-but-pending buffers auto-flush every 64 MiB, and
// in-flight async blits are backpressure-capped at 4 CBs / 256 MiB to prevent OOM spikes.
#define THEA_METAL_GPU_ZERO_THRESHOLD (512U * 1024U)
#define THEA_METAL_BLIT_FLUSH_BYTES (2ULL * 1024ULL * 1024ULL * 1024ULL)
#define THEA_METAL_BLIT_FREED_FLUSH_BYTES (64ULL * 1024ULL * 1024ULL)
#define THEA_METAL_MAX_INFLIGHT_BLITS 4
#define THEA_METAL_MAX_INFLIGHT_BLIT_BYTES (256ULL * 1024ULL * 1024ULL)

typedef struct TheaMetalBuf {
    id<MTLBuffer> buffer;
    int64_t byte_len;
    int64_t elem_count;
    TheaMetalDevice *dev;
    int32_t gpu_zeroed;
    int32_t in_residency;
} TheaMetalBuf;

struct TheaMetalKernel {
    id<MTLComputePipelineState> pso;
    TheaMetalDevice *dev;
    NSUInteger max_threads;
    NSUInteger simd_width;
    int32_t cached;
};

typedef struct TheaMetalCmd {
    id<MTLCommandBuffer> cmd;
    TheaMetalDevice *dev;
} TheaMetalCmd;

static _Thread_local char g_metal_err[1024];
static _Thread_local int64_t g_metal_err_len = 0;

static void thea_metal_set_error(const char *msg) {
    if (!msg) {
        g_metal_err[0] = '\0';
        g_metal_err_len = 0;
        return;
    }
    size_t n = strlen(msg);
    if (n >= sizeof(g_metal_err)) n = sizeof(g_metal_err) - 1;
    memcpy(g_metal_err, msg, n);
    g_metal_err[n] = '\0';
    g_metal_err_len = (int64_t)n;
}

static void thea_metal_set_nserror(const char *prefix, NSError *err) {
    @autoreleasepool {
        NSString *desc = err ? err.localizedDescription : @"unknown Metal error";
        NSString *full = [NSString stringWithFormat:@"%s: %@", prefix, desc];
        thea_metal_set_error(full.UTF8String);
    }
}

static inline uint64_t thea_metal_mix64(uint64_t h, uint64_t v) {
    h ^= v;
    h *= 0xbf58476d1ce4e5b9ULL;
    h ^= h >> 31;
    return h;
}

static uint64_t thea_metal_hash_key(const char *a, size_t alen, const char *b, size_t blen) {
    uint64_t h = 0x9e3779b97f4a7c15ULL ^ (uint64_t)alen ^ ((uint64_t)blen << 32);
    if (a && alen > 0) {
        size_t i = 0;
        for (; i + 8 <= alen; i += 8) {
            uint64_t w = 0;
            memcpy(&w, a + i, 8);
            h = thea_metal_mix64(h, w);
        }
        if (i < alen) {
            uint64_t tail = 0;
            memcpy(&tail, a + i, alen - i);
            h = thea_metal_mix64(h, tail);
        }
    }
    h = thea_metal_mix64(h, 0xff51afd7ed558ccdULL);
    if (b && blen > 0) {
        size_t i = 0;
        for (; i + 8 <= blen; i += 8) {
            uint64_t w = 0;
            memcpy(&w, b + i, 8);
            h = thea_metal_mix64(h, w);
        }
        if (i < blen) {
            uint64_t tail = 0;
            memcpy(&tail, b + i, blen - i);
            h = thea_metal_mix64(h, tail);
        }
    }
    return h;
}

const char *thea_metal_last_error(void) {
    return g_metal_err;
}

int64_t thea_metal_last_error_len(void) {
    return g_metal_err_len;
}

const char *thea_metal_str_data(void *s) {
    TheaMetalStr *ms = (TheaMetalStr *)s;
    return (ms && ms->data) ? ms->data : "";
}

int64_t thea_metal_str_len(void *s) {
    TheaMetalStr *ms = (TheaMetalStr *)s;
    return ms ? ms->len : 0;
}

void thea_metal_str_free(void *s) {
    TheaMetalStr *ms = (TheaMetalStr *)s;
    if (!ms) return;
    free(ms->data);
    free(ms);
}

static TheaMetalStr *thea_metal_str_from_cstr(const char *text) {
    TheaMetalStr *ms = (TheaMetalStr *)calloc(1, sizeof(TheaMetalStr));
    if (!ms) return NULL;
    size_t n = text ? strlen(text) : 0;
    ms->data = (char *)malloc(n + 1);
    if (!ms->data) {
        free(ms);
        return NULL;
    }
    if (n > 0) memcpy(ms->data, text, n);
    ms->data[n] = '\0';
    ms->len = (int64_t)n;
    return ms;
}

int32_t thea_metal_available(void) {
    @autoreleasepool {
        id<MTLDevice> dev = MTLCreateSystemDefaultDevice();
        return dev != nil ? 1 : 0;
    }
}

static void thea_metal_dev_retain(TheaMetalDevice *d) {
    if (d) {
        atomic_fetch_add_explicit(&d->refcount, 1u, memory_order_relaxed);
    }
}

static void thea_metal_dev_release(TheaMetalDevice *d) {
    if (!d) return;
    if (atomic_fetch_sub_explicit(&d->refcount, 1u, memory_order_acq_rel) == 1u) {
        free(d);
    }
}

void *thea_metal_open(void) {
    @autoreleasepool {
        thea_metal_set_error(NULL);
        id<MTLDevice> device = MTLCreateSystemDefaultDevice();
        if (!device) {
            thea_metal_set_error("Metal default GPU device not available");
            return NULL;
        }
        id<MTLCommandQueue> queue = [device newCommandQueue];
        if (!queue) {
            thea_metal_set_error("Metal failed to create command queue");
            return NULL;
        }
        TheaMetalDevice *d = (TheaMetalDevice *)calloc(1, sizeof(TheaMetalDevice));
        if (!d) {
            thea_metal_set_error("Metal host OOM");
            return NULL;
        }
        d->device = device;
        d->queue = queue;
        (void)pthread_set_qos_class_self_np(QOS_CLASS_USER_INTERACTIVE, 0);
        d->activity = [[NSProcessInfo processInfo]
            beginActivityWithOptions:(NSActivityUserInitiated | NSActivityLatencyCritical)
                              reason:@"Thea Metal GPU compute"];
#if __MAC_OS_X_VERSION_MAX_ALLOWED >= 150000
        if (@available(macOS 15.0, *)) {
            MTLResidencySetDescriptor *rdesc = [[MTLResidencySetDescriptor alloc] init];
            rdesc.initialCapacity = 64;
            NSError *rerr = nil;
            id<MTLResidencySet> rset = [device newResidencySetWithDescriptor:rdesc error:&rerr];
            if (rset) {
                [rset requestResidency];
                [queue addResidencySet:rset];
                d->residency_set = rset;
                d->residency_dirty = 0;
                d->residency_removals = 0;
                d->residency_removed_bytes = 0;
            }
        }
#endif
        d->pso_lock = OS_UNFAIR_LOCK_INIT;
        atomic_init(&d->last_gpu_ms, 0.0);
        atomic_init(&d->launches, 0ULL);
        d->batch_lock = OS_UNFAIR_LOCK_INIT;
        d->batch_cmd = nil;
        d->batch_enc = nil;
        d->inflight_cmd = nil;
        d->pending_blit_cmd = nil;
        d->pending_blit_enc = nil;
        d->draining_blit_cmd = nil;
        d->pending_blit_bytes = 0;
        d->pending_freed_bytes = 0;
        d->inflight_blit_bytes = 0;
        d->pending_blit_bufs = NULL;
        d->pending_blit_bufs_len = 0;
        d->pending_blit_bufs_cap = 0;
        d->inflight_blits = NULL;
        d->inflight_blits_len = 0;
        d->inflight_blits_cap = 0;
        d->pso_last_idx = 0;
        d->batch_depth = 0;
        atomic_init(&d->has_pending_work, 0);
        atomic_init(&d->refcount, 1u);
        return d;
    }
}

static inline void thea_metal_residency_commit_locked(TheaMetalDevice *d) {
#if __MAC_OS_X_VERSION_MAX_ALLOWED >= 150000
    if (d->residency_dirty && d->residency_set) {
        if (@available(macOS 15.0, *)) {
            [(id<MTLResidencySet>)d->residency_set commit];
        }
        d->residency_dirty = 0;
        d->residency_removals = 0;
        d->residency_removed_bytes = 0;
    }
#else
    (void)d;
#endif
}

static inline int32_t thea_metal_residency_add(TheaMetalDevice *d, id<MTLBuffer> mtl_buf) {
#if __MAC_OS_X_VERSION_MAX_ALLOWED >= 150000
    if (d && mtl_buf) {
        if (@available(macOS 15.0, *)) {
            int32_t added = 0;
            os_unfair_lock_lock(&d->batch_lock);
            id<MTLResidencySet> rset = (id<MTLResidencySet>)d->residency_set;
            if (rset) {
                [rset addAllocation:mtl_buf];
                d->residency_dirty = 1;
                added = 1;
            }
            os_unfair_lock_unlock(&d->batch_lock);
            return added;
        }
    }
#else
    (void)d; (void)mtl_buf;
#endif
    return 0;
}

static inline void thea_metal_residency_remove(TheaMetalDevice *d, id<MTLBuffer> mtl_buf, int64_t byte_len) {
#if __MAC_OS_X_VERSION_MAX_ALLOWED >= 150000
    if (d && mtl_buf) {
        if (@available(macOS 15.0, *)) {
            os_unfair_lock_lock(&d->batch_lock);
            id<MTLResidencySet> rset = (id<MTLResidencySet>)d->residency_set;
            if (rset) {
                [rset removeAllocation:mtl_buf];
                d->residency_dirty = 1;
                d->residency_removals += 1;
                d->residency_removed_bytes += (uint64_t)(byte_len > 0 ? byte_len : 0);
                if (d->residency_removals >= 16 ||
                    d->residency_removed_bytes >= THEA_METAL_BLIT_FREED_FLUSH_BYTES) {
                    [rset commit];
                    d->residency_dirty = 0;
                    d->residency_removals = 0;
                    d->residency_removed_bytes = 0;
                }
            }
            os_unfair_lock_unlock(&d->batch_lock);
        }
    }
#else
    (void)d; (void)mtl_buf; (void)byte_len;
#endif
}

static inline void thea_metal_release_retained_bufs(void **bufs, int32_t len) {
    if (!bufs) return;
    for (int32_t i = 0; i < len; i++) {
        if (bufs[i]) {
            id<MTLBuffer> rel = (__bridge_transfer id<MTLBuffer>)bufs[i];
            (void)rel;
            bufs[i] = NULL;
        }
    }
    free(bufs);
}

static inline void thea_metal_update_pending_flag_locked(TheaMetalDevice *d) {
    int32_t pending = (d->batch_cmd != nil || d->batch_enc != nil || d->inflight_cmd != nil ||
                       d->pending_blit_cmd != nil || d->pending_blit_enc != nil ||
                       d->inflight_blits_len > 0 || d->draining_blit_cmd != nil) ? 1 : 0;
    atomic_store_explicit(&d->has_pending_work, pending, memory_order_release);
}

// Releases any already-completed async blit command buffers and their explicitly
// retained MTLBuffers synchronously. Called with batch_lock HELD.
static void thea_metal_prune_completed_blits_locked(TheaMetalDevice *d) {
    if (d->inflight_blits_len <= 0) return;
    int32_t write_idx = 0;
    uint64_t remaining_bytes = 0;
    for (int32_t i = 0; i < d->inflight_blits_len; i++) {
        TheaMetalInflightBlit entry = d->inflight_blits[i];
        id<MTLCommandBuffer> cb = (__bridge id<MTLCommandBuffer>)entry.cmd_retained;
        if (!cb || cb.status >= MTLCommandBufferStatusCompleted) {
            thea_metal_release_retained_bufs(entry.bufs_retained, entry.bufs_len);
            if (entry.cmd_retained) {
                id<MTLCommandBuffer> rel = (__bridge_transfer id<MTLCommandBuffer>)entry.cmd_retained;
                (void)rel;
            }
        } else {
            d->inflight_blits[write_idx++] = entry;
            remaining_bytes += entry.bytes;
        }
    }
    d->inflight_blits_len = write_idx;
    d->inflight_blit_bytes = remaining_bytes;
    thea_metal_update_pending_flag_locked(d);
}

// Ends and commits `d->pending_blit_cmd` asynchronously without stalling the CPU
// (applying FIFO backpressure only when in-flight async blit queues exceed cap).
// Called with `d->batch_lock` HELD; returns with `d->batch_lock` HELD.
static void thea_metal_commit_pending_blit_locked(TheaMetalDevice *d) {
    if (!d->pending_blit_cmd) return;
    thea_metal_residency_commit_locked(d);
    if (d->pending_blit_enc) {
        [d->pending_blit_enc endEncoding];
        d->pending_blit_enc = nil;
    }
    id<MTLCommandBuffer> bcmd = d->pending_blit_cmd;
    void **bufs = d->pending_blit_bufs;
    int32_t bufs_len = d->pending_blit_bufs_len;
    uint64_t blit_bytes = d->pending_blit_bytes;
    d->pending_blit_cmd = nil;
    d->pending_blit_bytes = 0;
    d->pending_freed_bytes = 0;
    d->pending_blit_bufs = NULL;
    d->pending_blit_bufs_len = 0;
    d->pending_blit_bufs_cap = 0;

    [bcmd commit];
    thea_metal_prune_completed_blits_locked(d);
    if (d->inflight_blits_len >= d->inflight_blits_cap) {
        int32_t next_cap = d->inflight_blits_cap > 0 ? d->inflight_blits_cap * 2 : 16;
        TheaMetalInflightBlit *grown = (TheaMetalInflightBlit *)realloc(
            d->inflight_blits, (size_t)next_cap * sizeof(TheaMetalInflightBlit));
        if (grown) {
            d->inflight_blits = grown;
            d->inflight_blits_cap = next_cap;
        }
    }
    if (d->inflight_blits_len < d->inflight_blits_cap) {
        TheaMetalInflightBlit *slot = &d->inflight_blits[d->inflight_blits_len++];
        slot->cmd_retained = (__bridge_retained void *)bcmd;
        slot->bufs_retained = bufs;
        slot->bufs_len = bufs_len;
        slot->bytes = blit_bytes;
        d->inflight_blit_bytes += blit_bytes;
        atomic_store_explicit(&d->has_pending_work, 1, memory_order_release);

        // Apply FIFO backpressure if tight alloc+free loops outpace GPU blit reclamation.
        while (d->batch_depth == 0 && d->draining_blit_cmd == nil && d->inflight_blits_len > 1 &&
               (d->inflight_blits_len > THEA_METAL_MAX_INFLIGHT_BLITS ||
                d->inflight_blit_bytes > THEA_METAL_MAX_INFLIGHT_BLIT_BYTES)) {
            TheaMetalInflightBlit oldest = d->inflight_blits[0];
            memmove(&d->inflight_blits[0], &d->inflight_blits[1],
                    (size_t)(d->inflight_blits_len - 1) * sizeof(TheaMetalInflightBlit));
            d->inflight_blits_len -= 1;
            if (d->inflight_blit_bytes >= oldest.bytes) {
                d->inflight_blit_bytes -= oldest.bytes;
            } else {
                d->inflight_blit_bytes = 0;
            }
            id<MTLCommandBuffer> old_cb = oldest.cmd_retained
                ? (__bridge_transfer id<MTLCommandBuffer>)oldest.cmd_retained
                : nil;
            if (old_cb) {
                d->draining_blit_cmd = old_cb;
                atomic_store_explicit(&d->has_pending_work, 1, memory_order_release);
            }
            os_unfair_lock_unlock(&d->batch_lock);
            if (old_cb) {
                [old_cb waitUntilCompleted];
            }
            thea_metal_release_retained_bufs(oldest.bufs_retained, oldest.bufs_len);
            os_unfair_lock_lock(&d->batch_lock);
            if (old_cb && d->draining_blit_cmd == old_cb) {
                d->draining_blit_cmd = nil;
            }
            old_cb = nil;
            thea_metal_prune_completed_blits_locked(d);
        }
    } else {
        // Host OOM growing tracking array: wait and release synchronously.
        id<MTLCommandBuffer> wait_oom = bcmd;
        if (d->draining_blit_cmd == nil && wait_oom) {
            d->draining_blit_cmd = wait_oom;
            atomic_store_explicit(&d->has_pending_work, 1, memory_order_release);
        } else {
            wait_oom = nil;
        }
        os_unfair_lock_unlock(&d->batch_lock);
        [bcmd waitUntilCompleted];
        thea_metal_release_retained_bufs(bufs, bufs_len);
        os_unfair_lock_lock(&d->batch_lock);
        if (wait_oom && d->draining_blit_cmd == wait_oom) {
            d->draining_blit_cmd = nil;
        }
        wait_oom = nil;
        thea_metal_update_pending_flag_locked(d);
    }
}

// Commits any open pending blit encoder and waits for ALL in-flight GPU blits to complete,
// synchronously releasing retained MTLBuffers before returning so VRAM deltas are exact
// and concurrent threads can never observe a partially-completed GPU blit.
// Called with `d->batch_lock` HELD; returns with `d->batch_lock` HELD.
static int32_t thea_metal_drain_blits_locked(TheaMetalDevice *d, int *did_wait_out) {
    int32_t rc = 0;
    thea_metal_commit_pending_blit_locked(d);
    for (;;) {
        // Serialize drain waiters behind any active draining_blit_cmd so another thread
        // never observes inflight_blits_len == 0 while a popped blit is still executing.
        if (d->draining_blit_cmd != nil) {
            id<MTLCommandBuffer> wait_b = d->draining_blit_cmd;
            os_unfair_lock_unlock(&d->batch_lock);
            [wait_b waitUntilCompleted];
            if (did_wait_out) *did_wait_out = 1;
            if (wait_b.status >= MTLCommandBufferStatusCompleted) {
                sched_yield();
            }
            wait_b = nil;
            os_unfair_lock_lock(&d->batch_lock);
            continue;
        }
        if (d->inflight_blits_len > 0) {
            TheaMetalInflightBlit entry = d->inflight_blits[--d->inflight_blits_len];
            if (d->inflight_blit_bytes >= entry.bytes) {
                d->inflight_blit_bytes -= entry.bytes;
            } else {
                d->inflight_blit_bytes = 0;
            }
            id<MTLCommandBuffer> bcmd = entry.cmd_retained
                ? (__bridge_transfer id<MTLCommandBuffer>)entry.cmd_retained
                : nil;
            if (bcmd) {
                d->draining_blit_cmd = bcmd;
                atomic_store_explicit(&d->has_pending_work, 1, memory_order_release);
            }
            os_unfair_lock_unlock(&d->batch_lock);
            if (bcmd) {
                [bcmd waitUntilCompleted];
                if (did_wait_out) *did_wait_out = 1;
                if (bcmd.status != MTLCommandBufferStatusCompleted && rc == 0) {
                    thea_metal_set_nserror("Metal blit zero-fill failed", bcmd.error);
                    rc = -2;
                }
            }
            thea_metal_release_retained_bufs(entry.bufs_retained, entry.bufs_len);
            os_unfair_lock_lock(&d->batch_lock);
            if (bcmd && d->draining_blit_cmd == bcmd) {
                d->draining_blit_cmd = nil;
            }
            bcmd = nil;
            continue;
        }
        break;
    }
    thea_metal_update_pending_flag_locked(d);
    return rc;
}

// Enqueues a GPU blit zero-fill for a large buffer without touching CPU caches.
static int32_t thea_metal_enqueue_gpu_zero(TheaMetalDevice *d, id<MTLBuffer> mtl_buf, NSUInteger alloc_len) {
    os_unfair_lock_lock(&d->batch_lock);
    if (d->batch_depth > 0) {
        thea_metal_commit_pending_blit_locked(d);
        if (d->batch_depth > 0) {
            if (d->batch_enc) {
                [d->batch_enc endEncoding];
                d->batch_enc = nil;
            }
            if (!d->batch_cmd) {
                d->batch_cmd = [d->queue commandBuffer];
            }
            id<MTLBlitCommandEncoder> blit = d->batch_cmd ? [d->batch_cmd blitCommandEncoder] : nil;
            if (blit) {
                [blit fillBuffer:mtl_buf range:NSMakeRange(0, alloc_len) value:0];
                [blit endEncoding];
                thea_metal_update_pending_flag_locked(d);
                os_unfair_lock_unlock(&d->batch_lock);
                return 0;
            }
            os_unfair_lock_unlock(&d->batch_lock);
            return -1;
        }
    }

    thea_metal_prune_completed_blits_locked(d);
    if (d->pending_blit_bufs_len >= d->pending_blit_bufs_cap) {
        int32_t next_cap = d->pending_blit_bufs_cap > 0 ? d->pending_blit_bufs_cap * 2 : 32;
        void **grown = (void **)realloc(d->pending_blit_bufs, (size_t)next_cap * sizeof(void *));
        if (!grown) {
            os_unfair_lock_unlock(&d->batch_lock);
            return -1;
        }
        d->pending_blit_bufs = grown;
        d->pending_blit_bufs_cap = next_cap;
    }
    if (!d->pending_blit_enc) {
        // Use unretained CB + explicit pending_blit_bufs retention so waitUntilCompleted
        // releases buffers synchronously on the caller thread (zero async VRAM lag!).
        id<MTLCommandBuffer> bcmd = [d->queue commandBufferWithUnretainedReferences];
        id<MTLBlitCommandEncoder> benc = bcmd ? [bcmd blitCommandEncoder] : nil;
        if (!benc) {
            os_unfair_lock_unlock(&d->batch_lock);
            return -1;
        }
        d->pending_blit_cmd = bcmd;
        d->pending_blit_enc = benc;
        d->pending_blit_bytes = 0;
    }
    [d->pending_blit_enc fillBuffer:mtl_buf range:NSMakeRange(0, alloc_len) value:0];
    d->pending_blit_bufs[d->pending_blit_bufs_len++] = (__bridge_retained void *)mtl_buf;
    d->pending_blit_bytes += (uint64_t)alloc_len;
    atomic_store_explicit(&d->has_pending_work, 1, memory_order_release);
    if (d->pending_blit_bytes >= THEA_METAL_BLIT_FLUSH_BYTES) {
        thea_metal_commit_pending_blit_locked(d);
    }
    os_unfair_lock_unlock(&d->batch_lock);
    return 0;
}

// Called with `d->batch_lock` HELD; returns with `d->batch_lock` UNLOCKED.
// Drains all pending/in-flight blits and `inflight_cmd`, commits the current
// `batch_cmd` (if any), tracks it in `inflight_cmd` while waiting outside
// `batch_lock`, and clears `has_pending_work` only once all queues are idle.
static int32_t thea_metal_drain_and_commit_locked(
    TheaMetalDevice *d,
    int reset_depth,
    int *did_wait_out
) {
    thea_metal_residency_commit_locked(d);
    int32_t blit_rc = thea_metal_drain_blits_locked(d, did_wait_out);

    while (d->inflight_cmd != nil) {
        id<MTLCommandBuffer> wait_cmd = d->inflight_cmd;
        os_unfair_lock_unlock(&d->batch_lock);
        [wait_cmd waitUntilCompleted];
        if (did_wait_out) *did_wait_out = 1;
        os_unfair_lock_lock(&d->batch_lock);
        if (d->inflight_cmd == wait_cmd) {
            d->inflight_cmd = nil;
        }
        thea_metal_update_pending_flag_locked(d);
    }

    id<MTLComputeCommandEncoder> enc = d->batch_enc;
    id<MTLCommandBuffer> cmd = d->batch_cmd;
    d->batch_enc = nil;
    d->batch_cmd = nil;
    if (reset_depth) {
        d->batch_depth = 0;
    }
    if (enc) {
        [enc endEncoding];
        enc = nil;
    }
    if (cmd) {
        d->inflight_cmd = cmd;
        atomic_store_explicit(&d->has_pending_work, 1, memory_order_release);
        [cmd commit];
    } else {
        thea_metal_update_pending_flag_locked(d);
    }
    os_unfair_lock_unlock(&d->batch_lock);

    if (!cmd) return blit_rc;

    [cmd waitUntilCompleted];
    if (did_wait_out) *did_wait_out = 1;

    os_unfair_lock_lock(&d->batch_lock);
    if (d->inflight_cmd == cmd) {
        d->inflight_cmd = nil;
    }
    thea_metal_update_pending_flag_locked(d);
    os_unfair_lock_unlock(&d->batch_lock);

    if (cmd.status != MTLCommandBufferStatusCompleted) {
        thea_metal_set_nserror("Metal batched command execution failed", cmd.error);
        return -2;
    }
    double start_t = cmd.GPUStartTime;
    double end_t = cmd.GPUEndTime;
    if (end_t >= start_t && start_t > 0.0) {
        atomic_store_explicit(&d->last_gpu_ms, (end_t - start_t) * 1000.0, memory_order_relaxed);
    }
    return blit_rc;
}

// Flushes any encoded batched command buffer synchronously while preserving
// `d->batch_depth` (unless `reset_depth != 0`, used on device close).
// Must NOT be called with `d->batch_lock` held.
static int32_t thea_metal_flush_batch(TheaMetalDevice *d, int reset_depth, int *did_wait_out) {
    if (did_wait_out) *did_wait_out = 0;
    if (!d) return 0;
    @autoreleasepool {
        os_unfair_lock_lock(&d->batch_lock);
        return thea_metal_drain_and_commit_locked(d, reset_depth, did_wait_out);
    }
}

static inline int32_t thea_metal_auto_flush_if_needed(TheaMetalDevice *d) {
    if (!d) return 0;
    if (atomic_load_explicit(&d->has_pending_work, memory_order_acquire) == 0) {
        return 0;
    }
    return thea_metal_flush_batch(d, 0, NULL);
}

int32_t thea_metal_begin_batch(void *dev_ptr) {
    TheaMetalDevice *d = (TheaMetalDevice *)dev_ptr;
    if (!d || !d->queue) {
        thea_metal_set_error("invalid Metal device handle in begin_batch");
        return -1;
    }
    thea_metal_set_error(NULL);
    os_unfair_lock_lock(&d->batch_lock);
    d->batch_depth += 1;
    int32_t depth = d->batch_depth;
    os_unfair_lock_unlock(&d->batch_lock);
    return depth;
}

int32_t thea_metal_end_batch(void *dev_ptr) {
    TheaMetalDevice *d = (TheaMetalDevice *)dev_ptr;
    if (!d || !d->queue) {
        thea_metal_set_error("invalid Metal device handle in end_batch");
        return -1;
    }
    @autoreleasepool {
        thea_metal_set_error(NULL);
        os_unfair_lock_lock(&d->batch_lock);
        if (d->batch_depth <= 0) {
            os_unfair_lock_unlock(&d->batch_lock);
            thea_metal_set_error("metal.end_batch called without matching begin_batch");
            return -1;
        }
        d->batch_depth -= 1;
        int32_t depth = d->batch_depth;
        if (depth == 0) {
            int32_t rc = thea_metal_drain_and_commit_locked(d, 0, NULL);
            return rc != 0 ? rc : 0;
        }
        os_unfair_lock_unlock(&d->batch_lock);
        return depth;
    }
}

int32_t thea_metal_batch_depth(void *dev_ptr) {
    TheaMetalDevice *d = (TheaMetalDevice *)dev_ptr;
    if (!d) return 0;
    os_unfair_lock_lock(&d->batch_lock);
    int32_t depth = d->batch_depth;
    os_unfair_lock_unlock(&d->batch_lock);
    return depth;
}

void thea_metal_close(void *dev_ptr) {
    TheaMetalDevice *d = (TheaMetalDevice *)dev_ptr;
    if (!d) return;
    @autoreleasepool {
        (void)thea_metal_flush_batch(d, 1, NULL);
        os_unfair_lock_lock(&d->pso_lock);
        for (int32_t i = 0; i < d->pso_fast_len; i++) {
            free(d->pso_fast[i].entry_name);
            free(d->pso_fast[i].src_copy);
            if (d->pso_fast[i].cached_kernel) {
                d->pso_fast[i].cached_kernel->pso = nil;
                free(d->pso_fast[i].cached_kernel);
                d->pso_fast[i].cached_kernel = NULL;
            }
            if (d->pso_fast[i].pso_retained) {
                id<MTLComputePipelineState> rel = (__bridge_transfer id<MTLComputePipelineState>)d->pso_fast[i].pso_retained;
                (void)rel;
                d->pso_fast[i].pso_retained = NULL;
            }
        }
        free(d->pso_fast);
        d->pso_fast = NULL;
        d->pso_fast_len = 0;
        d->pso_fast_cap = 0;
        d->pso_last_idx = 0;
        os_unfair_lock_unlock(&d->pso_lock);
        id rset_to_end = nil;
        os_unfair_lock_lock(&d->batch_lock);
        if (d->pending_blit_enc) {
            [d->pending_blit_enc endEncoding];
            d->pending_blit_enc = nil;
        }
        d->pending_blit_cmd = nil;
        d->pending_blit_bytes = 0;
        d->pending_freed_bytes = 0;
        thea_metal_release_retained_bufs(d->pending_blit_bufs, d->pending_blit_bufs_len);
        d->pending_blit_bufs = NULL;
        d->pending_blit_bufs_len = 0;
        d->pending_blit_bufs_cap = 0;
        for (int32_t i = 0; i < d->inflight_blits_len; i++) {
            thea_metal_release_retained_bufs(d->inflight_blits[i].bufs_retained, d->inflight_blits[i].bufs_len);
            if (d->inflight_blits[i].cmd_retained) {
                id<MTLCommandBuffer> rel = (__bridge_transfer id<MTLCommandBuffer>)d->inflight_blits[i].cmd_retained;
                (void)rel;
            }
        }
        free(d->inflight_blits);
        d->inflight_blits = NULL;
        d->inflight_blits_len = 0;
        d->inflight_blits_cap = 0;
        d->inflight_blit_bytes = 0;
        d->draining_blit_cmd = nil;
#if __MAC_OS_X_VERSION_MAX_ALLOWED >= 150000
        rset_to_end = d->residency_set;
        d->residency_set = nil;
        d->residency_dirty = 0;
        d->residency_removals = 0;
        d->residency_removed_bytes = 0;
#endif
        atomic_store_explicit(&d->has_pending_work, 0, memory_order_release);
        os_unfair_lock_unlock(&d->batch_lock);
#if __MAC_OS_X_VERSION_MAX_ALLOWED >= 150000
        if (rset_to_end) {
            if (@available(macOS 15.0, *)) {
                id<MTLResidencySet> rset = (id<MTLResidencySet>)rset_to_end;
                if (d->queue) [d->queue removeResidencySet:rset];
                [rset endResidency];
            }
            rset_to_end = nil;
        }
#else
        (void)rset_to_end;
#endif
        if (d->activity) {
            [[NSProcessInfo processInfo] endActivity:d->activity];
            d->activity = nil;
        }
        d->queue = nil;
        d->device = nil;
    }
    thea_metal_dev_release(d);
}

void *thea_metal_device_name_buf(void *dev_ptr) {
    @autoreleasepool {
        id<MTLDevice> device = nil;
        if (dev_ptr) {
            device = ((TheaMetalDevice *)dev_ptr)->device;
        } else {
            device = MTLCreateSystemDefaultDevice();
        }
        if (!device) return thea_metal_str_from_cstr("");
        return thea_metal_str_from_cstr(device.name.UTF8String);
    }
}

int64_t thea_metal_max_working_set(void *dev_ptr) {
    TheaMetalDevice *d = (TheaMetalDevice *)dev_ptr;
    if (!d || !d->device) return 0;
    return (int64_t)d->device.recommendedMaxWorkingSetSize;
}

static void thea_metal_reclaim_idle_allocations(TheaMetalDevice *d) {
    if (!d) return;
    @autoreleasepool {
        os_unfair_lock_lock(&d->batch_lock);
        if (d->batch_depth == 0) {
            thea_metal_residency_commit_locked(d);
            if (atomic_load_explicit(&d->has_pending_work, memory_order_acquire) != 0) {
                (void)thea_metal_drain_blits_locked(d, NULL);
            }
        }
        os_unfair_lock_unlock(&d->batch_lock);
    }
}

int64_t thea_metal_current_allocated_bytes(void *dev_ptr) {
    TheaMetalDevice *d = (TheaMetalDevice *)dev_ptr;
    if (!d || !d->device) return 0;
    thea_metal_reclaim_idle_allocations(d);
    return (int64_t)d->device.currentAllocatedSize;
}

int32_t thea_metal_mem_info(void *dev_ptr, int64_t *allocated_out, int64_t *recommended_max_out) {
    TheaMetalDevice *d = (TheaMetalDevice *)dev_ptr;
    if (!d || !d->device) {
        thea_metal_set_error("invalid Metal device handle in mem_info");
        return -1;
    }
    thea_metal_reclaim_idle_allocations(d);
    if (allocated_out) *allocated_out = (int64_t)d->device.currentAllocatedSize;
    if (recommended_max_out) *recommended_max_out = (int64_t)d->device.recommendedMaxWorkingSetSize;
    return 0;
}

int32_t thea_metal_vram_info(void *dev_ptr, int64_t *free_out, int64_t *total_out, int64_t *used_out) {
    TheaMetalDevice *d = (TheaMetalDevice *)dev_ptr;
    if (!d || !d->device) {
        if (free_out) *free_out = 0;
        if (total_out) *total_out = 0;
        if (used_out) *used_out = 0;
        thea_metal_set_error("invalid Metal device handle in vram_info");
        return -1;
    }
    thea_metal_set_error(NULL);
    thea_metal_reclaim_idle_allocations(d);
    uint64_t used_u = (uint64_t)d->device.currentAllocatedSize;
    uint64_t total_u = (uint64_t)d->device.recommendedMaxWorkingSetSize;
    uint64_t free_u = total_u > used_u ? (total_u - used_u) : 0ULL;
    int64_t used_b = used_u > (uint64_t)INT64_MAX ? INT64_MAX : (int64_t)used_u;
    int64_t total_b = total_u > (uint64_t)INT64_MAX ? INT64_MAX : (int64_t)total_u;
    int64_t free_b = free_u > (uint64_t)INT64_MAX ? INT64_MAX : (int64_t)free_u;
    if (free_out) *free_out = free_b;
    if (total_out) *total_out = total_b;
    if (used_out) *used_out = used_b;
    return 0;
}

int32_t thea_metal_has_unified_memory(void *dev_ptr) {
    TheaMetalDevice *d = (TheaMetalDevice *)dev_ptr;
    if (!d || !d->device) return 0;
    return d->device.hasUnifiedMemory ? 1 : 0;
}

int64_t thea_metal_max_tg_mem(void *dev_ptr) {
    TheaMetalDevice *d = (TheaMetalDevice *)dev_ptr;
    if (!d || !d->device) return 0;
    return (int64_t)d->device.maxThreadgroupMemoryLength;
}

double thea_metal_last_gpu_ms(void *dev_ptr) {
    TheaMetalDevice *d = (TheaMetalDevice *)dev_ptr;
    return d ? atomic_load_explicit(&d->last_gpu_ms, memory_order_relaxed) : 0.0;
}

int32_t thea_metal_sync(void *dev_ptr) {
    TheaMetalDevice *d = (TheaMetalDevice *)dev_ptr;
    if (!d || !d->queue) {
        thea_metal_set_error("invalid Metal device handle in sync");
        return -1;
    }
    @autoreleasepool {
        thea_metal_set_error(NULL);
        int did_wait = 0;
        int32_t frc = thea_metal_flush_batch(d, 0, &did_wait);
        if (frc != 0) return frc;
        if (did_wait) return 0;
        id<MTLCommandBuffer> cmd = [d->queue commandBuffer];
        if (!cmd) {
            thea_metal_set_error("Metal sync failed to allocate command buffer");
            return -1;
        }
        [cmd commit];
        [cmd waitUntilCompleted];
        if (cmd.status != MTLCommandBufferStatusCompleted) {
            thea_metal_set_nserror("Metal sync command failed", cmd.error);
            return -2;
        }
        return 0;
    }
}

// --- Zero-copy unified shared buffers ---

void *thea_metal_alloc_typed(void *dev_ptr, int64_t nbytes, int64_t elem_count) {
    TheaMetalDevice *d = (TheaMetalDevice *)dev_ptr;
    if (!d || !d->device || nbytes < 0 || elem_count < 0) {
        thea_metal_set_error("invalid Metal buffer allocation arguments");
        return NULL;
    }
    @autoreleasepool {
        NSUInteger alloc_len = nbytes > 0 ? (NSUInteger)nbytes : 16;
        id<MTLBuffer> mtl_buf = [d->device newBufferWithLength:alloc_len
                                                       options:MTLResourceStorageModeShared];
        if (!mtl_buf) {
            thea_metal_set_error("Metal newBufferWithLength failed");
            return NULL;
        }
        int32_t used_gpu_zero = 0;
        int32_t in_rset = 0;
        if (alloc_len >= THEA_METAL_GPU_ZERO_THRESHOLD && d->queue != nil) {
            in_rset = thea_metal_residency_add(d, mtl_buf);
            if (thea_metal_enqueue_gpu_zero(d, mtl_buf, alloc_len) == 0) {
                used_gpu_zero = 1;
            } else {
                memset(mtl_buf.contents, 0, alloc_len);
            }
        } else {
            memset(mtl_buf.contents, 0, alloc_len);
        }
        TheaMetalBuf *b = (TheaMetalBuf *)calloc(1, sizeof(TheaMetalBuf));
        if (!b) {
            if (in_rset) thea_metal_residency_remove(d, mtl_buf, (int64_t)alloc_len);
            thea_metal_set_error("Metal buffer wrapper OOM");
            return NULL;
        }
        b->buffer = mtl_buf;
        b->byte_len = nbytes;
        b->elem_count = elem_count;
        thea_metal_dev_retain(d);
        b->dev = d;
        b->gpu_zeroed = used_gpu_zero;
        b->in_residency = in_rset;
        return b;
    }
}

void *thea_metal_alloc_f32_from_f64(void *dev_ptr, const double *src, int64_t count) {
    TheaMetalDevice *d = (TheaMetalDevice *)dev_ptr;
    if (!d || !d->device || count < 0 || count > INT64_MAX / 4 || (count > 0 && !src)) {
        thea_metal_set_error("invalid Metal f32 upload allocation arguments");
        return NULL;
    }
    @autoreleasepool {
        int64_t nbytes = count * 4;
        NSUInteger alloc_len = nbytes > 0 ? (NSUInteger)nbytes : 16;
        id<MTLBuffer> mtl_buf = [d->device newBufferWithLength:alloc_len
                                                       options:MTLResourceStorageModeShared];
        if (!mtl_buf) {
            thea_metal_set_error("Metal newBufferWithLength failed");
            return NULL;
        }
        if (count > 0) {
            float *dst = (float *)mtl_buf.contents;
            for (int64_t i = 0; i < count; i++) {
                dst[i] = (float)src[i];
            }
        } else {
            memset(mtl_buf.contents, 0, alloc_len);
        }
        int32_t in_rset = 0;
        if (alloc_len >= THEA_METAL_GPU_ZERO_THRESHOLD) {
            in_rset = thea_metal_residency_add(d, mtl_buf);
        }
        TheaMetalBuf *b = (TheaMetalBuf *)calloc(1, sizeof(TheaMetalBuf));
        if (!b) {
            if (in_rset) thea_metal_residency_remove(d, mtl_buf, (int64_t)alloc_len);
            thea_metal_set_error("Metal buffer wrapper OOM");
            return NULL;
        }
        b->buffer = mtl_buf;
        b->byte_len = nbytes;
        b->elem_count = count;
        thea_metal_dev_retain(d);
        b->dev = d;
        b->in_residency = in_rset;
        return b;
    }
}

void *thea_metal_alloc(void *dev_ptr, int64_t nbytes) {
    return thea_metal_alloc_typed(dev_ptr, nbytes, nbytes);
}

void thea_metal_free(void *buf_ptr) {
    TheaMetalBuf *b = (TheaMetalBuf *)buf_ptr;
    if (!b) return;
    TheaMetalDevice *d = b->dev;
    int64_t blen = b->byte_len;
    int32_t gz = b->gpu_zeroed;
    int32_t ir = b->in_residency;
    @autoreleasepool {
        if (ir && d && b->buffer) {
            thea_metal_residency_remove(d, b->buffer, blen);
        }
        b->buffer = nil;
        b->dev = NULL;
        if (gz && d && atomic_load_explicit(&d->has_pending_work, memory_order_acquire) != 0) {
            os_unfair_lock_lock(&d->batch_lock);
            if (d->batch_depth == 0) {
                if (d->pending_blit_cmd != nil) {
                    d->pending_freed_bytes += (uint64_t)(blen > 0 ? blen : 0);
                    if (d->pending_freed_bytes >= THEA_METAL_BLIT_FREED_FLUSH_BYTES) {
                        thea_metal_commit_pending_blit_locked(d);
                    }
                }
                thea_metal_prune_completed_blits_locked(d);
            }
            os_unfair_lock_unlock(&d->batch_lock);
        }
    }
    free(b);
    thea_metal_dev_release(d);
}

void *thea_metal_buf_contents(void *buf_ptr) {
    TheaMetalBuf *b = (TheaMetalBuf *)buf_ptr;
    if (!b || !b->buffer) return NULL;
    if (thea_metal_auto_flush_if_needed(b->dev) != 0) return NULL;
    return b->buffer.contents;
}

int64_t thea_metal_buf_length(void *buf_ptr) {
    TheaMetalBuf *b = (TheaMetalBuf *)buf_ptr;
    return b ? b->byte_len : 0;
}

int32_t thea_metal_buf_zero(void *buf_ptr) {
    TheaMetalBuf *b = (TheaMetalBuf *)buf_ptr;
    if (!b || !b->buffer) {
        thea_metal_set_error("invalid Metal buffer handle in zero");
        return -1;
    }
    if (b->byte_len >= (int64_t)THEA_METAL_GPU_ZERO_THRESHOLD && b->dev && b->dev->queue) {
        @autoreleasepool {
            if (thea_metal_enqueue_gpu_zero(b->dev, b->buffer, (NSUInteger)b->byte_len) == 0) {
                b->gpu_zeroed = 1;
                return 0;
            }
        }
    }
    if (thea_metal_auto_flush_if_needed(b->dev) != 0) return -2;
    if (b->byte_len > 0) {
        memset(b->buffer.contents, 0, (size_t)b->byte_len);
    }
    return 0;
}

int32_t thea_metal_buf_copy_offset(void *src_ptr, int64_t src_off, void *dst_ptr, int64_t dst_off, int64_t nbytes) {
    TheaMetalBuf *s = (TheaMetalBuf *)src_ptr;
    TheaMetalBuf *d = (TheaMetalBuf *)dst_ptr;
    if (!s || !d || !s->buffer || !d->buffer || nbytes < 0 || src_off < 0 || dst_off < 0) {
        thea_metal_set_error("invalid Metal buffer copy arguments");
        return -1;
    }
    if (nbytes > s->byte_len || src_off > s->byte_len - nbytes ||
        nbytes > d->byte_len || dst_off > d->byte_len - nbytes) {
        thea_metal_set_error("Metal buffer copy out of bounds");
        return -2;
    }
    if (thea_metal_auto_flush_if_needed(s->dev) != 0) return -3;
    if (d->dev != s->dev && thea_metal_auto_flush_if_needed(d->dev) != 0) return -3;
    if (nbytes > 0) {
        memmove((char *)d->buffer.contents + dst_off, (const char *)s->buffer.contents + src_off, (size_t)nbytes);
    }
    return 0;
}

int32_t thea_metal_buf_copy(void *src_ptr, void *dst_ptr, int64_t nbytes) {
    return thea_metal_buf_copy_offset(src_ptr, 0, dst_ptr, 0, nbytes);
}

int32_t thea_metal_write_f32_from_f64(void *buf_ptr, const double *src, int64_t count) {
    TheaMetalBuf *b = (TheaMetalBuf *)buf_ptr;
    if (!b || !b->buffer || count < 0 || count > b->byte_len / 4) return -1;
    if (thea_metal_auto_flush_if_needed(b->dev) != 0) return -2;
    if (count == 0) return 0;
    if (!src) return -1;
    float *dst = (float *)b->buffer.contents;
    for (int64_t i = 0; i < count; i++) {
        dst[i] = (float)src[i];
    }
    return 0;
}

void *thea_metal_read_f32_to_f64(void *buf_ptr, int64_t count) {
    TheaMetalBuf *b = (TheaMetalBuf *)buf_ptr;
    if (!b || !b->buffer || count < 0 || count > b->byte_len / 4) return NULL;
    if (thea_metal_auto_flush_if_needed(b->dev) != 0) return NULL;
    double *out = (double *)malloc((size_t)(count > 0 ? count : 1) * sizeof(double));
    if (!out) return NULL;
    const float *src = (const float *)b->buffer.contents;
    for (int64_t i = 0; i < count; i++) {
        out[i] = (double)src[i];
    }
    return out;
}

int32_t thea_metal_set_f32(void *buf_ptr, int64_t index, double val) {
    TheaMetalBuf *b = (TheaMetalBuf *)buf_ptr;
    if (!b || !b->buffer || index < 0 || index >= b->byte_len / 4) return -1;
    if (thea_metal_auto_flush_if_needed(b->dev) != 0) return -2;
    ((float *)b->buffer.contents)[index] = (float)val;
    return 0;
}

double thea_metal_get_f32(void *buf_ptr, int64_t index) {
    thea_metal_set_error(NULL);
    TheaMetalBuf *b = (TheaMetalBuf *)buf_ptr;
    if (!b || !b->buffer || index < 0 || index >= b->byte_len / 4) {
        thea_metal_set_error("Metal get_f32 index out of bounds");
        return 0.0;
    }
    if (thea_metal_auto_flush_if_needed(b->dev) != 0) return 0.0;
    return (double)((const float *)b->buffer.contents)[index];
}

int32_t thea_metal_read_f32_checked(void *buf_ptr, int64_t index, double *out_val) {
    TheaMetalBuf *b = (TheaMetalBuf *)buf_ptr;
    if (!b || !b->buffer || !out_val || index < 0 || index >= b->byte_len / 4) {
        thea_metal_set_error("Metal read_f32 index out of bounds");
        return -1;
    }
    if (thea_metal_auto_flush_if_needed(b->dev) != 0) return -2;
    *out_val = (double)((const float *)b->buffer.contents)[index];
    return 0;
}

int32_t thea_metal_set_u32(void *buf_ptr, int64_t index, int64_t val) {
    TheaMetalBuf *b = (TheaMetalBuf *)buf_ptr;
    if (!b || !b->buffer || index < 0 || index >= b->byte_len / 4) return -1;
    if (thea_metal_auto_flush_if_needed(b->dev) != 0) return -2;
    ((uint32_t *)b->buffer.contents)[index] = (uint32_t)val;
    return 0;
}

int64_t thea_metal_get_u32(void *buf_ptr, int64_t index) {
    TheaMetalBuf *b = (TheaMetalBuf *)buf_ptr;
    if (!b || !b->buffer || index < 0 || index >= b->byte_len / 4) return 0;
    if (thea_metal_auto_flush_if_needed(b->dev) != 0) return 0;
    return (int64_t)((const uint32_t *)b->buffer.contents)[index];
}

// --- Thread-safe live MSL compilation + zero-alloc flat pipeline cache ---

static int32_t thea_metal_get_or_compile_pso(
    TheaMetalDevice *d,
    const char *entry_name,
    const char *msl_src,
    int32_t fast_math,
    id<MTLComputePipelineState> __strong *pso_out,
    TheaMetalKernel **cached_kern_out,
    NSUInteger *max_threads_out,
    NSUInteger *simd_width_out
) {
    if (!d || !d->device || !entry_name || !msl_src || !pso_out) {
        thea_metal_set_error("invalid Metal compile arguments");
        return -1;
    }
    int32_t fm = fast_math ? 1 : 0;
    size_t nlen = strlen(entry_name);
    size_t slen = strlen(msl_src);
    uint64_t key_hash = thea_metal_hash_key(entry_name, nlen, msl_src, slen) ^ (fm ? 0x9e3779b97f4a7c15ULL : 0ULL);

    // 1. Zero-alloc flat C cache lookup (check last-hit slot first!) with exact source-string verification
    os_unfair_lock_lock(&d->pso_lock);
    int32_t last_i = d->pso_last_idx;
    if (last_i >= 0 && last_i < d->pso_fast_len) {
        TheaMetalPsoEntry *e = &d->pso_fast[last_i];
        if (e->hash == key_hash && e->src_len == slen && e->fast_math == fm &&
            e->entry_name && strcmp(e->entry_name, entry_name) == 0 &&
            e->src_copy && memcmp(e->src_copy, msl_src, slen) == 0 &&
            e->pso_retained) {
            *pso_out = (__bridge id<MTLComputePipelineState>)e->pso_retained;
            if (cached_kern_out) *cached_kern_out = e->cached_kernel;
            if (max_threads_out) *max_threads_out = e->max_threads;
            if (simd_width_out) *simd_width_out = e->simd_width;
            os_unfair_lock_unlock(&d->pso_lock);
            return 0;
        }
    }
    for (int32_t i = 0; i < d->pso_fast_len; i++) {
        if (i == last_i) continue;
        TheaMetalPsoEntry *e = &d->pso_fast[i];
        if (e->hash == key_hash && e->src_len == slen && e->fast_math == fm &&
            e->entry_name && strcmp(e->entry_name, entry_name) == 0 &&
            e->src_copy && memcmp(e->src_copy, msl_src, slen) == 0 &&
            e->pso_retained) {
            d->pso_last_idx = i;
            *pso_out = (__bridge id<MTLComputePipelineState>)e->pso_retained;
            if (cached_kern_out) *cached_kern_out = e->cached_kernel;
            if (max_threads_out) *max_threads_out = e->max_threads;
            if (simd_width_out) *simd_width_out = e->simd_width;
            os_unfair_lock_unlock(&d->pso_lock);
            return 0;
        }
    }
    os_unfair_lock_unlock(&d->pso_lock);

    // 2. Cold compile outside lock
    @autoreleasepool {
        thea_metal_set_error(NULL);
        NSString *src_str = [NSString stringWithUTF8String:msl_src];
        if (!src_str) {
            thea_metal_set_error("MSL source is not valid UTF-8");
            return -1;
        }
        MTLCompileOptions *opts = [[MTLCompileOptions alloc] init];
        // Default safe mode protects IEEE NaN/Inf/max-subtraction; fast_math opts into MTLMathModeFast.
#if __MAC_OS_X_VERSION_MAX_ALLOWED >= 150000
        if (@available(macOS 15.0, *)) {
            opts.mathMode = fm ? MTLMathModeFast : MTLMathModeSafe;
        } else
#endif
        {
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wdeprecated-declarations"
            opts.fastMathEnabled = fm ? YES : NO;
#pragma clang diagnostic pop
        }
        NSError *err = nil;
        id<MTLLibrary> lib = [d->device newLibraryWithSource:src_str options:opts error:&err];
        if (!lib) {
            thea_metal_set_nserror("Metal MSL compile failed", err);
            return -1;
        }
        NSString *fn_name = [NSString stringWithUTF8String:entry_name];
        id<MTLFunction> fn = [lib newFunctionWithName:fn_name];
        if (!fn) {
            NSString *msg = [NSString stringWithFormat:@"Metal entry function '%s' not found in compiled MSL", entry_name];
            thea_metal_set_error(msg.UTF8String);
            return -1;
        }
        id<MTLComputePipelineState> built = [d->device newComputePipelineStateWithFunction:fn error:&err];
        if (!built) {
            thea_metal_set_nserror("Metal compute pipeline creation failed", err);
            return -1;
        }
        NSUInteger mt = built.maxTotalThreadsPerThreadgroup;
        NSUInteger sw = built.threadExecutionWidth;

        TheaMetalKernel *cached_k = NULL;
        os_unfair_lock_lock(&d->pso_lock);
        for (int32_t i = 0; i < d->pso_fast_len; i++) {
            TheaMetalPsoEntry *e = &d->pso_fast[i];
            if (e->hash == key_hash && e->src_len == slen && e->fast_math == fm &&
                e->entry_name && strcmp(e->entry_name, entry_name) == 0 &&
                e->src_copy && memcmp(e->src_copy, msl_src, slen) == 0 &&
                e->pso_retained) {
                *pso_out = (__bridge id<MTLComputePipelineState>)e->pso_retained;
                if (cached_kern_out) *cached_kern_out = e->cached_kernel;
                if (max_threads_out) *max_threads_out = e->max_threads;
                if (simd_width_out) *simd_width_out = e->simd_width;
                os_unfair_lock_unlock(&d->pso_lock);
                return 0;
            }
        }
        if (d->pso_fast_len >= d->pso_fast_cap) {
            int32_t next_cap = d->pso_fast_cap > 0 ? d->pso_fast_cap * 2 : 32;
            TheaMetalPsoEntry *grown = (TheaMetalPsoEntry *)realloc(
                d->pso_fast, (size_t)next_cap * sizeof(TheaMetalPsoEntry));
            if (grown) {
                d->pso_fast = grown;
                d->pso_fast_cap = next_cap;
            }
        }
        if (d->pso_fast_len < d->pso_fast_cap) {
            char *ncopy = (char *)malloc(nlen + 1);
            char *scopy = (char *)malloc(slen + 1);
            TheaMetalKernel *ck = (TheaMetalKernel *)calloc(1, sizeof(TheaMetalKernel));
            if (ncopy && scopy && ck) {
                memcpy(ncopy, entry_name, nlen + 1);
                memcpy(scopy, msl_src, slen + 1);
                ck->pso = built;
                ck->dev = d;
                ck->max_threads = mt;
                ck->simd_width = sw;
                ck->cached = 1;
                int32_t slot = d->pso_fast_len++;
                TheaMetalPsoEntry *e = &d->pso_fast[slot];
                d->pso_last_idx = slot;
                e->hash = key_hash;
                e->src_len = slen;
                e->fast_math = fm;
                e->entry_name = ncopy;
                e->src_copy = scopy;
                e->pso_retained = (__bridge_retained void *)built;
                e->cached_kernel = ck;
                e->max_threads = mt;
                e->simd_width = sw;
                cached_k = ck;
            } else {
                free(ncopy);
                free(scopy);
                free(ck);
            }
        }
        os_unfair_lock_unlock(&d->pso_lock);

        *pso_out = built;
        if (cached_kern_out) *cached_kern_out = cached_k;
        if (max_threads_out) *max_threads_out = mt;
        if (simd_width_out) *simd_width_out = sw;
        return 0;
    }
}

void *thea_metal_compile_msl_opts(void *dev_ptr, const char *entry_name, const char *msl_src, int32_t fast_math) {
    TheaMetalDevice *d = (TheaMetalDevice *)dev_ptr;
    id<MTLComputePipelineState> pso = nil;
    TheaMetalKernel *cached_k = NULL;
    NSUInteger mt = 0, sw = 0;
    if (thea_metal_get_or_compile_pso(d, entry_name, msl_src, fast_math, &pso, &cached_k, &mt, &sw) != 0) {
        return NULL;
    }
    if (cached_k) {
        return cached_k;
    }
    TheaMetalKernel *k = (TheaMetalKernel *)calloc(1, sizeof(TheaMetalKernel));
    if (!k) {
        thea_metal_set_error("Metal kernel wrapper OOM");
        return NULL;
    }
    k->pso = pso;
    k->dev = d;
    k->max_threads = mt;
    k->simd_width = sw;
    k->cached = 0;
    return k;
}

void *thea_metal_compile_msl(void *dev_ptr, const char *entry_name, const char *msl_src) {
    return thea_metal_compile_msl_opts(dev_ptr, entry_name, msl_src, 0);
}

void *thea_metal_compile_msl_fast(void *dev_ptr, const char *entry_name, const char *msl_src) {
    return thea_metal_compile_msl_opts(dev_ptr, entry_name, msl_src, 1);
}

void thea_metal_free_kernel(void *kern_ptr) {
    TheaMetalKernel *k = (TheaMetalKernel *)kern_ptr;
    if (!k || k->cached) return;
    @autoreleasepool {
        k->pso = nil;
    }
    free(k);
}

int64_t thea_metal_kernel_max_threads(void *kern_ptr) {
    TheaMetalKernel *k = (TheaMetalKernel *)kern_ptr;
    return k ? (int64_t)k->max_threads : 0;
}

int64_t thea_metal_kernel_simd_width(void *kern_ptr) {
    TheaMetalKernel *k = (TheaMetalKernel *)kern_ptr;
    return k ? (int64_t)k->simd_width : 0;
}

// --- Dispatch helpers ---

static int32_t thea_metal_validate_and_pack(
    TheaMetalDevice *d,
    id<MTLComputePipelineState> pso,
    NSUInteger max_threads,
    int use_threads,
    int64_t gx, int64_t gy, int64_t gz,
    int64_t bx, int64_t by, int64_t bz,
    int64_t shared_bytes,
    const uint64_t *buf_handles,
    const int64_t *buf_elem_lens,
    int64_t buf_count,
    const int64_t *ints,
    int64_t int_count,
    const double *floats,
    int64_t float_count,
    TheaMetalBuf *resolved_bufs[16],
    TheaMetalParams *params_out
) {
    if (!d || !d->device || !d->queue || !pso) {
        thea_metal_set_error("invalid Metal device or kernel handle");
        return -1;
    }
    if (buf_count < 0 || buf_count > 16 || int_count < 0 || int_count > 32 || float_count < 0 || float_count > 32) {
        thea_metal_set_error("Metal dispatch argument count out of range");
        return -1;
    }
    if ((buf_count > 0 && !buf_handles) || (int_count > 0 && !ints) || (float_count > 0 && !floats)) {
        thea_metal_set_error("null Metal dispatch argument array");
        return -1;
    }
    if (gx <= 0 || gy <= 0 || gz <= 0 || bx <= 0 || by <= 0 || bz <= 0) {
        thea_metal_set_error("Metal dispatch dimensions must be positive");
        return -1;
    }
    if (shared_bytes < 0 ||
        (uint64_t)shared_bytes > (uint64_t)d->device.maxThreadgroupMemoryLength ||
        (shared_bytes > 0 && ((((uint64_t)shared_bytes + 15ULL) & ~15ULL) > (uint64_t)d->device.maxThreadgroupMemoryLength))) {
        thea_metal_set_error("Metal threadgroup shared_bytes out of device limits");
        return -1;
    }
    if (!use_threads) {
        NSUInteger max_t = max_threads > 0 ? max_threads : 1024;
        if ((uint64_t)bx > (uint64_t)max_t || (uint64_t)by > (uint64_t)max_t || (uint64_t)bz > (uint64_t)max_t ||
            ((uint64_t)bx * (uint64_t)by) > (uint64_t)max_t ||
            ((uint64_t)bx * (uint64_t)by * (uint64_t)bz) > (uint64_t)max_t) {
            thea_metal_set_error("Metal threadsPerThreadgroup exceeds pipeline maxTotalThreadsPerThreadgroup");
            return -1;
        }
    }
    memset(params_out, 0, sizeof(*params_out));
    params_out->int_count = (uint64_t)int_count;
    params_out->float_count = (uint64_t)float_count;
    for (int64_t i = 0; i < buf_count; i++) {
        TheaMetalBuf *b = (TheaMetalBuf *)(uintptr_t)buf_handles[i];
        if (!b || !b->buffer) {
            thea_metal_set_error("null Metal buffer handle in dispatch");
            return -1;
        }
        if (b->dev != d) {
            thea_metal_set_error("Metal dispatch buffer belongs to a different device");
            return -1;
        }
        resolved_bufs[i] = b;
        params_out->buf_lens[i] = buf_elem_lens ? (uint64_t)buf_elem_lens[i] : (uint64_t)b->elem_count;
    }
    for (int64_t i = 0; i < int_count; i++) {
        params_out->ints[i] = ints[i];
    }
    for (int64_t i = 0; i < float_count; i++) {
        params_out->floats[i] = (float)floats[i];
    }
    return 0;
}

static void thea_metal_encode_on_encoder(
    id<MTLComputeCommandEncoder> enc,
    id<MTLComputePipelineState> pso,
    NSUInteger max_threads,
    int use_threads,
    int64_t gx, int64_t gy, int64_t gz,
    int64_t bx, int64_t by, int64_t bz,
    int64_t shared_bytes,
    id<MTLBuffer> const kept_bufs[16],
    int64_t buf_count,
    const TheaMetalParams *params
) {
    [enc setComputePipelineState:pso];
    for (int64_t i = 0; i < buf_count; i++) {
        [enc setBuffer:kept_bufs[i] offset:0 atIndex:(NSUInteger)i];
    }
    [enc setBytes:params length:sizeof(*params) atIndex:16];
    if (shared_bytes > 0) {
        NSUInteger aligned = ((NSUInteger)shared_bytes + 15U) & ~15U;
        [enc setThreadgroupMemoryLength:aligned atIndex:0];
    }
    NSUInteger ubx = (NSUInteger)bx;
    NSUInteger uby = (NSUInteger)by;
    NSUInteger ubz = (NSUInteger)bz;
    if (use_threads) {
        NSUInteger max_t = max_threads > 0 ? max_threads : 256;
        if (ubx > max_t) ubx = max_t;
        if ((NSUInteger)gx < ubx) ubx = (NSUInteger)gx;
        [enc dispatchThreads:MTLSizeMake((NSUInteger)gx, (NSUInteger)gy, (NSUInteger)gz)
            threadsPerThreadgroup:MTLSizeMake(ubx, uby, ubz)];
    } else {
        [enc dispatchThreadgroups:MTLSizeMake((NSUInteger)gx, (NSUInteger)gy, (NSUInteger)gz)
            threadsPerThreadgroup:MTLSizeMake(ubx, uby, ubz)];
    }
}

static int32_t thea_metal_launch_pso_impl(
    TheaMetalDevice *d,
    id<MTLComputePipelineState> pso,
    NSUInteger max_threads,
    int use_threads,
    int require_batch,
    int64_t gx, int64_t gy, int64_t gz,
    int64_t bx, int64_t by, int64_t bz,
    int64_t shared_bytes,
    const uint64_t *buf_handles,
    const int64_t *buf_elem_lens,
    int64_t buf_count,
    const int64_t *ints,
    int64_t int_count,
    const double *floats,
    int64_t float_count
) {
    @autoreleasepool {
        thea_metal_set_error(NULL);
        TheaMetalBuf *resolved_bufs[16];
        TheaMetalParams params;
        if (thea_metal_validate_and_pack(
                d, pso, max_threads, use_threads, gx, gy, gz, bx, by, bz, shared_bytes,
                buf_handles, buf_elem_lens, buf_count,
                ints, int_count, floats, float_count,
                resolved_bufs, &params) != 0) {
            return -1;
        }

        // Strongly retain PSO and every MTLBuffer on the stack across unretained CB execution
        // so concurrent free/close on another thread can never release GPU-active resources.
        id<MTLComputePipelineState> kept_pso = pso;
        id<MTLBuffer> kept_bufs[16];
        for (int64_t i = 0; i < buf_count; i++) {
            kept_bufs[i] = resolved_bufs[i]->buffer;
        }

        os_unfair_lock_lock(&d->batch_lock);
        if (require_batch && d->batch_depth <= 0) {
            os_unfair_lock_unlock(&d->batch_lock);
            thea_metal_set_error("Metal batch_encode_* called outside begin_batch/end_batch scope");
            return -1;
        }
        thea_metal_residency_commit_locked(d);
        int had_blits = 0;
        if (d->pending_blit_cmd != nil) {
            thea_metal_commit_pending_blit_locked(d);
            had_blits = 1;
        }
        if (d->inflight_blits_len > 0) {
            thea_metal_prune_completed_blits_locked(d);
            if (d->inflight_blits_len > 0) had_blits = 1;
        }
        if (d->batch_depth > 0) {
            if (!d->batch_enc) {
                id<MTLCommandBuffer> bcmd = d->batch_cmd ? d->batch_cmd : [d->queue commandBuffer];
                if (!bcmd) {
                    os_unfair_lock_unlock(&d->batch_lock);
                    thea_metal_set_error("Metal failed to allocate batched command buffer");
                    return -1;
                }
                id<MTLComputeCommandEncoder> benc = [bcmd computeCommandEncoder];
                if (!benc) {
                    os_unfair_lock_unlock(&d->batch_lock);
                    thea_metal_set_error("Metal failed to allocate batched compute encoder");
                    return -1;
                }
                d->batch_cmd = bcmd;
                d->batch_enc = benc;
                atomic_store_explicit(&d->has_pending_work, 1, memory_order_release);
            }
            thea_metal_encode_on_encoder(
                d->batch_enc, kept_pso, max_threads, use_threads, gx, gy, gz, bx, by, bz,
                shared_bytes, kept_bufs, buf_count, &params);
            os_unfair_lock_unlock(&d->batch_lock);
            atomic_fetch_add_explicit(&d->launches, 1ULL, memory_order_relaxed);
            return 0;
        }
        if (require_batch) {
            os_unfair_lock_unlock(&d->batch_lock);
            thea_metal_set_error("Metal batch_encode_* called outside begin_batch/end_batch scope");
            return -1;
        }
        os_unfair_lock_unlock(&d->batch_lock);

        // Synchronous path waits until completed before returning while kept_pso/kept_bufs hold strong refs.
        id<MTLCommandBuffer> cmd = [d->queue commandBufferWithUnretainedReferences];
        if (!cmd) {
            thea_metal_set_error("Metal failed to allocate command buffer");
            return -1;
        }
        id<MTLComputeCommandEncoder> enc = [cmd computeCommandEncoder];
        if (!enc) {
            thea_metal_set_error("Metal failed to allocate compute encoder");
            return -1;
        }
        thea_metal_encode_on_encoder(
            enc, kept_pso, max_threads, use_threads, gx, gy, gz, bx, by, bz,
            shared_bytes, kept_bufs, buf_count, &params);
        [enc endEncoding];
        [cmd commit];
        [cmd waitUntilCompleted];
        // Release stack strong refs strictly AFTER waitUntilCompleted returns.
        for (int64_t i = 0; i < buf_count; i++) {
            kept_bufs[i] = nil;
        }
        kept_pso = nil;
        if (had_blits) {
            os_unfair_lock_lock(&d->batch_lock);
            thea_metal_prune_completed_blits_locked(d);
            os_unfair_lock_unlock(&d->batch_lock);
        }
        if (cmd.status != MTLCommandBufferStatusCompleted) {
            thea_metal_set_nserror("Metal command execution failed", cmd.error);
            return -2;
        }
        double start_t = cmd.GPUStartTime;
        double end_t = cmd.GPUEndTime;
        if (end_t >= start_t && start_t > 0.0) {
            atomic_store_explicit(&d->last_gpu_ms, (end_t - start_t) * 1000.0, memory_order_relaxed);
        }
        atomic_fetch_add_explicit(&d->launches, 1ULL, memory_order_relaxed);
        return 0;
    }
}

static int32_t thea_metal_launch_impl(
    TheaMetalDevice *d,
    TheaMetalKernel *k,
    int use_threads,
    int64_t gx, int64_t gy, int64_t gz,
    int64_t bx, int64_t by, int64_t bz,
    int64_t shared_bytes,
    const uint64_t *buf_handles,
    const int64_t *buf_elem_lens,
    int64_t buf_count,
    const int64_t *ints,
    int64_t int_count,
    const double *floats,
    int64_t float_count
) {
    if (!k || !k->pso) {
        thea_metal_set_error("invalid Metal kernel handle");
        return -1;
    }
    if (k->dev && k->dev != d) {
        thea_metal_set_error("Metal kernel belongs to a different device");
        return -1;
    }
    return thea_metal_launch_pso_impl(
        d, k->pso, k->max_threads, use_threads, 0, gx, gy, gz, bx, by, bz, shared_bytes,
        buf_handles, buf_elem_lens, buf_count, ints, int_count, floats, float_count);
}

// --- Zero-malloc by-value fixed-arity direct dispatchers (up to 4/6/8/9 bufs + 4 ints + 2 floats!) ---
// counts_flags packs: mode_flags | (n_bufs << 8) | (n_ints << 16) | (n_floats << 24)
//   mode_flags: bit 0 = use_threads, bit 1 = require_batch, bit 2 = fast_math (msl only)
// gy_gz packs: (gy & 0xFFFFFFFF) | (gz << 32)
// bx_by_bz packs: (bx & 0xFFFF) | ((by & 0xFFFF) << 16) | ((bz & 0xFFFF) << 32)

static inline void thea_metal_unpack_dims(
    int64_t counts_flags, int64_t gy_gz, int64_t bx_by_bz,
    int *use_threads, int *req_batch, int32_t *fast_math,
    int64_t *n_bufs, int64_t *n_ints, int64_t *n_floats,
    int64_t *gy, int64_t *gz, int64_t *bx, int64_t *by, int64_t *bz
) {
    uint64_t cf = (uint64_t)counts_flags;
    uint64_t mode = cf & 0xFFULL;
    *use_threads = (int)(mode & 1ULL);
    *req_batch = (int)((mode >> 1) & 1ULL);
    *fast_math = (int32_t)((mode >> 2) & 1ULL);
    *n_bufs = (int64_t)((cf >> 8) & 0xFFULL);
    *n_ints = (int64_t)((cf >> 16) & 0xFFULL);
    *n_floats = (int64_t)((cf >> 24) & 0xFFULL);
    uint64_t yg = (uint64_t)gy_gz;
    *gy = (int64_t)(yg & 0xFFFFFFFFULL);
    *gz = (int64_t)((yg >> 32) & 0xFFFFFFFFULL);
    uint64_t bg = (uint64_t)bx_by_bz;
    *bx = (int64_t)(bg & 0xFFFFULL);
    *by = (int64_t)((bg >> 16) & 0xFFFFULL);
    *bz = (int64_t)((bg >> 32) & 0xFFFFULL);
}

int32_t thea_metal_dispatch_4b_4i_2f(
    void *dev_ptr, void *kern_ptr, int64_t counts_flags,
    int64_t gx, int64_t gy_gz, int64_t bx_by_bz, int64_t shared_bytes,
    uint64_t b0, uint64_t b1, uint64_t b2, uint64_t b3,
    int64_t i0, int64_t i1, int64_t i2, int64_t i3,
    double f0, double f1
) {
    TheaMetalDevice *d = (TheaMetalDevice *)dev_ptr;
    TheaMetalKernel *k = (TheaMetalKernel *)kern_ptr;
    if (!k || !k->pso) { thea_metal_set_error("invalid Metal kernel handle"); return -1; }
    if (k->dev && k->dev != d) { thea_metal_set_error("Metal kernel belongs to a different device"); return -1; }
    int use_threads = 0, req_batch = 0; int32_t fast_math = 0;
    int64_t n_bufs = 0, n_ints = 0, n_floats = 0, gy = 0, gz = 0, bx = 0, by = 0, bz = 0;
    thea_metal_unpack_dims(counts_flags, gy_gz, bx_by_bz, &use_threads, &req_batch, &fast_math,
                           &n_bufs, &n_ints, &n_floats, &gy, &gz, &bx, &by, &bz);
    (void)fast_math;
    if (n_bufs < 0 || n_bufs > 4 || n_ints < 0 || n_ints > 4 || n_floats < 0 || n_floats > 2) {
        thea_metal_set_error("Metal dispatch_4b_4i_2f arg count out of range");
        return -1;
    }
    if (use_threads && gx <= 0) return 0;
    uint64_t bufs[4] = {b0, b1, b2, b3};
    int64_t ints[4] = {i0, i1, i2, i3};
    double floats[2] = {f0, f1};
    int64_t eff_bx = (use_threads && bx <= 0) ? 256 : bx;
    return thea_metal_launch_pso_impl(
        d, k->pso, k->max_threads, use_threads, req_batch,
        gx, gy, gz, eff_bx, by, bz, shared_bytes,
        bufs, NULL, n_bufs, ints, n_ints, floats, n_floats);
}

int32_t thea_metal_dispatch_6b_4i_2f(
    void *dev_ptr, void *kern_ptr, int64_t counts_flags,
    int64_t gx, int64_t gy_gz, int64_t bx_by_bz, int64_t shared_bytes,
    uint64_t b0, uint64_t b1, uint64_t b2, uint64_t b3, uint64_t b4, uint64_t b5,
    int64_t i0, int64_t i1, int64_t i2, int64_t i3,
    double f0, double f1
) {
    TheaMetalDevice *d = (TheaMetalDevice *)dev_ptr;
    TheaMetalKernel *k = (TheaMetalKernel *)kern_ptr;
    if (!k || !k->pso) { thea_metal_set_error("invalid Metal kernel handle"); return -1; }
    if (k->dev && k->dev != d) { thea_metal_set_error("Metal kernel belongs to a different device"); return -1; }
    int use_threads = 0, req_batch = 0; int32_t fast_math = 0;
    int64_t n_bufs = 0, n_ints = 0, n_floats = 0, gy = 0, gz = 0, bx = 0, by = 0, bz = 0;
    thea_metal_unpack_dims(counts_flags, gy_gz, bx_by_bz, &use_threads, &req_batch, &fast_math,
                           &n_bufs, &n_ints, &n_floats, &gy, &gz, &bx, &by, &bz);
    (void)fast_math;
    if (n_bufs < 0 || n_bufs > 6 || n_ints < 0 || n_ints > 4 || n_floats < 0 || n_floats > 2) {
        thea_metal_set_error("Metal dispatch_6b_4i_2f arg count out of range");
        return -1;
    }
    if (use_threads && gx <= 0) return 0;
    uint64_t bufs[6] = {b0, b1, b2, b3, b4, b5};
    int64_t ints[4] = {i0, i1, i2, i3};
    double floats[2] = {f0, f1};
    int64_t eff_bx = (use_threads && bx <= 0) ? 256 : bx;
    return thea_metal_launch_pso_impl(
        d, k->pso, k->max_threads, use_threads, req_batch,
        gx, gy, gz, eff_bx, by, bz, shared_bytes,
        bufs, NULL, n_bufs, ints, n_ints, floats, n_floats);
}

int32_t thea_metal_dispatch_8b_4i_2f(
    void *dev_ptr, void *kern_ptr, int64_t counts_flags,
    int64_t gx, int64_t gy_gz, int64_t bx_by_bz, int64_t shared_bytes,
    uint64_t b0, uint64_t b1, uint64_t b2, uint64_t b3, uint64_t b4, uint64_t b5, uint64_t b6, uint64_t b7,
    int64_t i0, int64_t i1, int64_t i2, int64_t i3,
    double f0, double f1
) {
    TheaMetalDevice *d = (TheaMetalDevice *)dev_ptr;
    TheaMetalKernel *k = (TheaMetalKernel *)kern_ptr;
    if (!k || !k->pso) { thea_metal_set_error("invalid Metal kernel handle"); return -1; }
    if (k->dev && k->dev != d) { thea_metal_set_error("Metal kernel belongs to a different device"); return -1; }
    int use_threads = 0, req_batch = 0; int32_t fast_math = 0;
    int64_t n_bufs = 0, n_ints = 0, n_floats = 0, gy = 0, gz = 0, bx = 0, by = 0, bz = 0;
    thea_metal_unpack_dims(counts_flags, gy_gz, bx_by_bz, &use_threads, &req_batch, &fast_math,
                           &n_bufs, &n_ints, &n_floats, &gy, &gz, &bx, &by, &bz);
    (void)fast_math;
    if (n_bufs < 0 || n_bufs > 8 || n_ints < 0 || n_ints > 4 || n_floats < 0 || n_floats > 2) {
        thea_metal_set_error("Metal dispatch_8b_4i_2f arg count out of range");
        return -1;
    }
    if (use_threads && gx <= 0) return 0;
    uint64_t bufs[8] = {b0, b1, b2, b3, b4, b5, b6, b7};
    int64_t ints[4] = {i0, i1, i2, i3};
    double floats[2] = {f0, f1};
    int64_t eff_bx = (use_threads && bx <= 0) ? 256 : bx;
    return thea_metal_launch_pso_impl(
        d, k->pso, k->max_threads, use_threads, req_batch,
        gx, gy, gz, eff_bx, by, bz, shared_bytes,
        bufs, NULL, n_bufs, ints, n_ints, floats, n_floats);
}

int32_t thea_metal_dispatch_9b_4i_2f(
    void *dev_ptr, void *kern_ptr, int64_t counts_flags,
    int64_t gx, int64_t gy_gz, int64_t bx_by_bz, int64_t shared_bytes,
    uint64_t b0, uint64_t b1, uint64_t b2, uint64_t b3, uint64_t b4, uint64_t b5, uint64_t b6, uint64_t b7, uint64_t b8,
    int64_t i0, int64_t i1, int64_t i2, int64_t i3,
    double f0, double f1
) {
    TheaMetalDevice *d = (TheaMetalDevice *)dev_ptr;
    TheaMetalKernel *k = (TheaMetalKernel *)kern_ptr;
    if (!k || !k->pso) { thea_metal_set_error("invalid Metal kernel handle"); return -1; }
    if (k->dev && k->dev != d) { thea_metal_set_error("Metal kernel belongs to a different device"); return -1; }
    int use_threads = 0, req_batch = 0; int32_t fast_math = 0;
    int64_t n_bufs = 0, n_ints = 0, n_floats = 0, gy = 0, gz = 0, bx = 0, by = 0, bz = 0;
    thea_metal_unpack_dims(counts_flags, gy_gz, bx_by_bz, &use_threads, &req_batch, &fast_math,
                           &n_bufs, &n_ints, &n_floats, &gy, &gz, &bx, &by, &bz);
    (void)fast_math;
    if (n_bufs < 0 || n_bufs > 9 || n_ints < 0 || n_ints > 4 || n_floats < 0 || n_floats > 2) {
        thea_metal_set_error("Metal dispatch_9b_4i_2f arg count out of range");
        return -1;
    }
    if (use_threads && gx <= 0) return 0;
    uint64_t bufs[9] = {b0, b1, b2, b3, b4, b5, b6, b7, b8};
    int64_t ints[4] = {i0, i1, i2, i3};
    double floats[2] = {f0, f1};
    int64_t eff_bx = (use_threads && bx <= 0) ? 256 : bx;
    return thea_metal_launch_pso_impl(
        d, k->pso, k->max_threads, use_threads, req_batch,
        gx, gy, gz, eff_bx, by, bz, shared_bytes,
        bufs, NULL, n_bufs, ints, n_ints, floats, n_floats);
}

int32_t thea_metal_dispatch_msl_4b_4i_2f(
    void *dev_ptr, const char *entry_name, const char *msl_src, int64_t counts_flags,
    int64_t gx, int64_t gy_gz, int64_t bx_by_bz, int64_t shared_bytes,
    uint64_t b0, uint64_t b1, uint64_t b2, uint64_t b3,
    int64_t i0, int64_t i1, int64_t i2, int64_t i3,
    double f0, double f1
) {
    int use_threads = 0, req_batch = 0; int32_t fast_math = 0;
    int64_t n_bufs = 0, n_ints = 0, n_floats = 0, gy = 0, gz = 0, bx = 0, by = 0, bz = 0;
    thea_metal_unpack_dims(counts_flags, gy_gz, bx_by_bz, &use_threads, &req_batch, &fast_math,
                           &n_bufs, &n_ints, &n_floats, &gy, &gz, &bx, &by, &bz);
    if (use_threads && gx <= 0) return 0;
    if (n_bufs < 0 || n_bufs > 4 || n_ints < 0 || n_ints > 4 || n_floats < 0 || n_floats > 2) {
        thea_metal_set_error("Metal dispatch_msl_4b_4i_2f arg count out of range");
        return -1;
    }
    TheaMetalDevice *d = (TheaMetalDevice *)dev_ptr;
    id<MTLComputePipelineState> pso = nil;
    NSUInteger mt = 0, sw = 0;
    if (thea_metal_get_or_compile_pso(d, entry_name, msl_src, fast_math, &pso, NULL, &mt, &sw) != 0) {
        return -1;
    }
    uint64_t bufs[4] = {b0, b1, b2, b3};
    int64_t ints[4] = {i0, i1, i2, i3};
    double floats[2] = {f0, f1};
    int64_t eff_bx = (use_threads && bx <= 0) ? 256 : bx;
    return thea_metal_launch_pso_impl(
        d, pso, mt, use_threads, req_batch,
        gx, gy, gz, eff_bx, by, bz, shared_bytes,
        bufs, NULL, n_bufs, ints, n_ints, floats, n_floats);
}

int32_t thea_metal_launch_1d(
    void *dev_ptr, void *kern_ptr,
    int64_t n, int64_t block_size, int64_t shared_bytes,
    const uint64_t *buf_handles, const int64_t *buf_elem_lens, int64_t buf_count,
    const int64_t *ints, int64_t int_count,
    const double *floats, int64_t float_count
) {
    if (n <= 0) return 0;
    int64_t bs = block_size > 0 ? block_size : 256;
    return thea_metal_launch_impl(
        (TheaMetalDevice *)dev_ptr, (TheaMetalKernel *)kern_ptr,
        1, n, 1, 1, bs, 1, 1, shared_bytes,
        buf_handles, buf_elem_lens, buf_count,
        ints, int_count, floats, float_count);
}

int32_t thea_metal_launch_groups(
    void *dev_ptr, void *kern_ptr,
    int64_t gx, int64_t gy, int64_t gz,
    int64_t bx, int64_t by, int64_t bz,
    int64_t shared_bytes,
    const uint64_t *buf_handles, const int64_t *buf_elem_lens, int64_t buf_count,
    const int64_t *ints, int64_t int_count,
    const double *floats, int64_t float_count
) {
    return thea_metal_launch_impl(
        (TheaMetalDevice *)dev_ptr, (TheaMetalKernel *)kern_ptr,
        0, gx, gy, gz, bx, by, bz, shared_bytes,
        buf_handles, buf_elem_lens, buf_count,
        ints, int_count, floats, float_count);
}

void *thea_metal_launch_1d_async(
    void *dev_ptr, void *kern_ptr,
    int64_t n, int64_t block_size, int64_t shared_bytes,
    const uint64_t *buf_handles, const int64_t *buf_elem_lens, int64_t buf_count,
    const int64_t *ints, int64_t int_count,
    const double *floats, int64_t float_count
) {
    TheaMetalDevice *d = (TheaMetalDevice *)dev_ptr;
    TheaMetalKernel *k = (TheaMetalKernel *)kern_ptr;
    @autoreleasepool {
        thea_metal_set_error(NULL);
        if (k && k->dev && k->dev != d) {
            thea_metal_set_error("Metal kernel belongs to a different device");
            return NULL;
        }
        if (thea_metal_auto_flush_if_needed(d) != 0) return NULL;
        int64_t bs = block_size > 0 ? block_size : 256;
        TheaMetalBuf *resolved_bufs[16];
        TheaMetalParams params;
        if (thea_metal_validate_and_pack(
                d, k ? k->pso : nil, k ? k->max_threads : 0, 1, n > 0 ? n : 1, 1, 1, bs, 1, 1, shared_bytes,
                buf_handles, buf_elem_lens, buf_count,
                ints, int_count, floats, float_count,
                resolved_bufs, &params) != 0) {
            return NULL;
        }
        id<MTLBuffer> kept_bufs[16];
        for (int64_t i = 0; i < buf_count; i++) {
            kept_bufs[i] = resolved_bufs[i]->buffer;
        }
        os_unfair_lock_lock(&d->batch_lock);
        thea_metal_residency_commit_locked(d);
        os_unfair_lock_unlock(&d->batch_lock);
        id<MTLCommandBuffer> cmd = [d->queue commandBuffer];
        if (!cmd) {
            thea_metal_set_error("Metal failed to allocate command buffer");
            return NULL;
        }
        id<MTLComputeCommandEncoder> enc = [cmd computeCommandEncoder];
        if (!enc) {
            thea_metal_set_error("Metal failed to allocate compute encoder");
            return NULL;
        }
        thea_metal_encode_on_encoder(
            enc, k->pso, k->max_threads, 1, n > 0 ? n : 1, 1, 1, bs, 1, 1,
            shared_bytes, kept_bufs, buf_count, &params);
        [enc endEncoding];
        [cmd commit];
        atomic_fetch_add_explicit(&d->launches, 1ULL, memory_order_relaxed);
        TheaMetalCmd *c = (TheaMetalCmd *)calloc(1, sizeof(TheaMetalCmd));
        if (!c) {
            thea_metal_set_error("Metal command wrapper OOM");
            return NULL;
        }
        c->cmd = cmd;
        thea_metal_dev_retain(d);
        c->dev = d;
        return c;
    }
}

int32_t thea_metal_cmd_wait(void *cmd_ptr) {
    TheaMetalCmd *c = (TheaMetalCmd *)cmd_ptr;
    if (!c || !c->cmd) return -1;
    @autoreleasepool {
        [c->cmd waitUntilCompleted];
        if (c->cmd.status != MTLCommandBufferStatusCompleted) {
            thea_metal_set_nserror("Metal async command failed", c->cmd.error);
            return -2;
        }
        double start_t = c->cmd.GPUStartTime;
        double end_t = c->cmd.GPUEndTime;
        if (c->dev && end_t >= start_t && start_t > 0.0) {
            atomic_store_explicit(&c->dev->last_gpu_ms, (end_t - start_t) * 1000.0, memory_order_relaxed);
        }
        return 0;
    }
}

double thea_metal_cmd_elapsed_ms(void *cmd_ptr) {
    TheaMetalCmd *c = (TheaMetalCmd *)cmd_ptr;
    if (!c || !c->cmd) return 0.0;
    double start_t = c->cmd.GPUStartTime;
    double end_t = c->cmd.GPUEndTime;
    if (end_t >= start_t && start_t > 0.0) {
        return (end_t - start_t) * 1000.0;
    }
    return 0.0;
}

void thea_metal_cmd_free(void *cmd_ptr) {
    TheaMetalCmd *c = (TheaMetalCmd *)cmd_ptr;
    if (!c) return;
    TheaMetalDevice *d = c->dev;
    @autoreleasepool {
        c->cmd = nil;
        c->dev = NULL;
    }
    free(c);
    thea_metal_dev_release(d);
}
