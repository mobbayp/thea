#ifdef _WIN32
#ifndef _CRT_SECURE_NO_WARNINGS
#define _CRT_SECURE_NO_WARNINGS
#endif
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
#include <fcntl.h>
#include <io.h>
#include <malloc.h>
#include <sys/stat.h>
#include <intrin.h>
#else
#ifndef _POSIX_C_SOURCE
#define _POSIX_C_SOURCE 200809L
#endif
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#elif !defined(_DEFAULT_SOURCE)
#define _DEFAULT_SOURCE
#endif
#include <fcntl.h>
#include <pthread.h>
#include <spawn.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>
extern char **environ;
#endif

#include <errno.h>
#include <inttypes.h>
#include <limits.h>
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#if defined(__APPLE__) && defined(__aarch64__)
#include <dlfcn.h>
#endif
#if defined(__aarch64__)
#include <arm_neon.h>
#endif
#if defined(__AVX2__)
#include <immintrin.h>
#endif

#if defined(_MSC_VER) && !defined(__clang__)
#define THEA_LL_NORETURN __declspec(noreturn)
#define THEA_LL_NOINLINE __declspec(noinline)
#define THEA_LL_TLS __declspec(thread)
#else
#define THEA_LL_NORETURN _Noreturn
#define THEA_LL_NOINLINE __attribute__((noinline))
#define THEA_LL_TLS _Thread_local
#endif

#if defined(_WIN32) && (defined(_M_X64) || defined(__x86_64__))
/* A hybrid Windows process may move between fast and slow gather cores
 * even when built for the native ISA. Cache the preference per thread,
 * invalidating it on migration. This is a cost hint, never an ISA check:
 * both paths are valid if the thread migrates again during the scan. */
int32_t thea_ll_prefer_vector_gather(void) {
  static THEA_LL_TLS int hybrid;
  static THEA_LL_TLS unsigned last_processor;
  static THEA_LL_TLS int prefer_vector;
  int regs[4];
  if (hybrid == 0) {
    __cpuidex(regs, 0, 0);
    hybrid = -1;
    /* GenuineIntel, hybrid flag and native core identification leaf. */
    if (regs[0] >= 0x1a && regs[1] == 0x756e6547 &&
        regs[3] == 0x49656e69 && regs[2] == 0x6c65746e) {
      __cpuidex(regs, 7, 0);
      if (regs[3] & (1 << 15)) hybrid = 1;
    }
  }
  if (hybrid < 0) return 1;
  PROCESSOR_NUMBER cpu;
  GetCurrentProcessorNumberEx(&cpu);
  unsigned processor = ((unsigned)cpu.Group << 8) + cpu.Number + 1u;
  if (processor != last_processor) {
    __cpuidex(regs, 0x1a, 0);
    /* Atom-class cores (type 0x20) favor the existing scalar loop. */
    prefer_vector = ((unsigned)regs[0] >> 24) != 0x20u;
    last_processor = processor;
  }
  return prefer_vector;
}
#endif

/* ============================================================================
 * Core Binary Layouts (must match src/compiler/codegen/llvm/emit_llvm.th)
 * ============================================================================
 *
 * TheaLlvmString: { i64 length (off 0), ptr data (off 8) }
 * TheaLlvmList:   { i64 length (off 0), ptr items (off 8) }
 * TheaLlvmArray:  { i64 length (off 0), ptr data (off 8),
 *                   i32 elem_kind (off 16), i32 elem_size (off 20) }
 * TheaLlvmObj:    { i64 tag (off 0), i64 field_count (off 8),
 *                   [field_count x i64] fields (off 16) }
 */

typedef struct TheaLlvmString {
  int64_t length;
  char *data;
} TheaLlvmString;

typedef struct TheaLlvmList {
  int64_t length;
  uint64_t *items;
  struct TheaLlvmList *left;
  struct TheaLlvmList *right;
} TheaLlvmList;

enum TheaLlvmElemKind {
  THEA_LL_ELEM_F64 = 0,
  THEA_LL_ELEM_F32 = 1,
  THEA_LL_ELEM_U8 = 2,
  THEA_LL_ELEM_I8 = 3,
  THEA_LL_ELEM_U16 = 4,
  THEA_LL_ELEM_I16 = 5,
  THEA_LL_ELEM_U32 = 6,
  THEA_LL_ELEM_I32 = 7,
  THEA_LL_ELEM_U64 = 8,
  THEA_LL_ELEM_I64 = 9,
  THEA_LL_ELEM_INT = 10,
  THEA_LL_ELEM_BOOL = 11,
  THEA_LL_ELEM_PTR = 12,
  THEA_LL_ELEM_F32X4 = 13,
  THEA_LL_ELEM_F32X8 = 14,
  THEA_LL_ELEM_F64X4 = 15,
  THEA_LL_ELEM_I32X4 = 16,
  THEA_LL_ELEM_STRUCT = 17
};

typedef struct TheaLlvmArray {
  int64_t length;
  void *data;
  int32_t elem_kind;
  int32_t elem_size;
} TheaLlvmArray;

typedef struct TheaLlvmObj {
  int64_t tag;
  int64_t field_count;
  uint64_t fields[1];
} TheaLlvmObj;

static int thea_ll_argc = 0;
static char **thea_ll_argv = NULL;
static THEA_LL_TLS int64_t thea_ll_last_payload_bytes = 0;
static volatile int64_t thea_ll_alloc_counter = 0;

static inline int64_t thea_ll_atomic_load_i64(volatile int64_t *p) {
#if defined(_MSC_VER) && !defined(__clang__)
  return (int64_t)InterlockedCompareExchange64((volatile LONG64 *)p, 0, 0);
#else
  return __atomic_load_n((int64_t *)p, __ATOMIC_SEQ_CST);
#endif
}

static inline void thea_ll_atomic_store_i64(volatile int64_t *p, int64_t v) {
#if defined(_MSC_VER) && !defined(__clang__)
  (void)InterlockedExchange64((volatile LONG64 *)p, (LONG64)v);
#else
  __atomic_store_n((int64_t *)p, v, __ATOMIC_SEQ_CST);
#endif
}

static inline int64_t thea_ll_atomic_fetch_add_i64(volatile int64_t *p, int64_t d) {
#if defined(_MSC_VER) && !defined(__clang__)
  return (int64_t)InterlockedExchangeAdd64((volatile LONG64 *)p, (LONG64)d);
#else
  return __atomic_fetch_add((int64_t *)p, d, __ATOMIC_SEQ_CST);
#endif
}

static inline int64_t thea_ll_atomic_cmpxchg_i64(volatile int64_t *p, int64_t expected, int64_t desired) {
#if defined(_MSC_VER) && !defined(__clang__)
  return (int64_t)InterlockedCompareExchange64((volatile LONG64 *)p, (LONG64)desired, (LONG64)expected);
#else
  int64_t exp = expected;
  (void)__atomic_compare_exchange_n((int64_t *)p, &exp, desired, 0, __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST);
  return exp;
#endif
}

static inline void thea_ll_cpu_pause(void) {
#if defined(_MSC_VER) && !defined(__clang__)
#if defined(_M_AMD64) || defined(_M_IX86)
  _mm_pause();
#else
  YieldProcessor();
#endif
#elif defined(__x86_64__) || defined(__i386__)
  __asm__ volatile("pause" ::: "memory");
#elif defined(__aarch64__)
  __asm__ volatile("yield" ::: "memory");
#else
  __atomic_thread_fence(__ATOMIC_SEQ_CST);
#endif
}

void thea_ll_cpu_relax(void) {
  thea_ll_cpu_pause();
}

void thea_ll_instruction_barrier(void) {
#if defined(_MSC_VER) && !defined(__clang__)
#if defined(_M_ARM64)
  __isb(_ARM64_BARRIER_SY);
#elif defined(_M_ARM)
  __isb(_ARM_BARRIER_SY);
#elif defined(_M_AMD64) || defined(_M_IX86)
  _mm_lfence();
#else
  MemoryBarrier();
#endif
#elif defined(__aarch64__)
  __asm__ volatile("isb" ::: "memory");
#elif defined(__x86_64__) || defined(__i386__)
  __asm__ volatile("lfence" ::: "memory");
#else
  __atomic_thread_fence(__ATOMIC_SEQ_CST);
#endif
}

static void *thea_ll_aligned_alloc_raw(size_t alignment, size_t bytes) {
  size_t sz = bytes == 0 ? alignment : bytes;
#ifdef _WIN32
  return _aligned_malloc(sz, alignment);
#else
  void *ptr = NULL;
  if (posix_memalign(&ptr, alignment, sz) != 0 || !ptr) return NULL;
  return ptr;
#endif
}

static void thea_ll_aligned_free_raw(void *ptr) {
  if (!ptr) return;
#ifdef _WIN32
  _aligned_free(ptr);
#else
  free(ptr);
#endif
}

static void *thea_ll_aligned_alloc_zero(size_t alignment, size_t bytes) {
  size_t sz = bytes == 0 ? alignment : bytes;
  void *ptr = thea_ll_aligned_alloc_raw(alignment, sz);
  if (!ptr) return NULL;
  memset(ptr, 0, sz);
  return ptr;
}

/* ============================================================================
 * Lock-Free Per-Thread Bump-Pointer Slab Allocator (Progressive 256K -> 4M TLAB)
 * + Sound Scoped Mark / Rewind / OS Slab & Large-Alloc Reclamation
 * + Zero-Contention Cache-Line-Padded Per-Thread Allocation Counters
 * ============================================================================
 * Fast path for allocations <= 64 KiB (+64 B slack) bumps a thread-local
 * cursor (`cursor + sz <= end`) and increments a thread-local cache-line-
 * isolated counter with ZERO atomic LOCK prefixes, ZERO false sharing, ZERO
 * CRT locks, and ZERO redundant memset(0).
 *
 * Scoped reclamation (`thea_ll_tlab_mark` / `thea_ll_tlab_rewind`):
 * - Every slab carries a 64-byte header preserving 64-byte payload alignment.
 * - Large (> 64 KiB) overflow allocations prepend a 64-byte linked node
 *   preserving 64-byte alignment. Rewind frees them or returns eligible array
 *   storage to an active compiler-delimited loop for reuse.
 * - Rewind unmaps (`munmap`/`VirtualFree`) slabs acquired after the mark and
 *   zeroes `[mark.cursor, dirty_high_water)` in the surviving mark slab so
 *   `thea_ll_alloc_zero` ALWAYS returns 100% zeroed memory with zero fast-path
 *   overhead.
 */

#define THEA_LL_TLAB_INIT_SLAB    (256u * 1024u)
#define THEA_LL_TLAB_MAX_SLAB     (4u * 1024u * 1024u)
#define THEA_LL_TLAB_MAX_ALLOC    (64u * 1024u + 64u)
#define THEA_LL_TLAB_HEADER_BYTES 64u
#define THEA_LL_TLAB_MAX_MARKS    64u
#define THEA_LL_ALLOC_MAX_SLOTS   256

typedef struct TheaLlvmSlabHeader {
  struct TheaLlvmSlabHeader *prev;
  uint8_t *base;
  size_t size;
  uint8_t *high_water;
  int is_mmap;
  int _pad0;
  uint64_t _pad1[3];
} TheaLlvmSlabHeader;

typedef struct TheaLlvmLargeNode {
  struct TheaLlvmLargeNode *prev;
  size_t payload_bytes;
  void *allocation;
  uint32_t recyclable;
  uint32_t virtual_pages;
  uint64_t _pad[4];
} TheaLlvmLargeNode;

typedef char thea_ll_slab_hdr_size_chk[(sizeof(TheaLlvmSlabHeader) == THEA_LL_TLAB_HEADER_BYTES) ? 1 : -1];
typedef char thea_ll_large_node_size_chk[(sizeof(TheaLlvmLargeNode) == THEA_LL_TLAB_HEADER_BYTES) ? 1 : -1];

typedef struct TheaLlvmTlabMarkFrame {
  TheaLlvmSlabHeader *slab;
  uint8_t *cursor;
  TheaLlvmLargeNode *large_head;
  size_t next_slab_size;
  int64_t prev_slabs_used_bytes;
  int64_t large_bytes;
  uint64_t token;
} TheaLlvmTlabMarkFrame;

typedef struct TheaLlvmAllocSlot {
  volatile int64_t count;
  uint8_t pad[56];
} TheaLlvmAllocSlot;

static TheaLlvmAllocSlot thea_ll_alloc_slots[THEA_LL_ALLOC_MAX_SLOTS];
static volatile int64_t thea_ll_alloc_slot_count = 0;
static volatile int64_t thea_ll_alloc_baseline = 0;
static volatile int64_t thea_ll_tlab_thread_seq = 0;

typedef struct TheaLlvmTlab {
  /* Hot fast-path fields (untouched instruction count on bump allocation). */
  uint8_t *cursor;
  uint8_t *end;
  TheaLlvmAllocSlot *alloc_slot;
  size_t next_slab_size;
  /* Cold slab/large/mark tracking fields (touched only on refill/large/mark/rewind). */
  TheaLlvmSlabHeader *slab;
  TheaLlvmLargeNode *large_head;
  int64_t slab_count;
  int64_t prev_slabs_used_bytes;
  int64_t large_bytes;
  uint64_t thread_id;
  uint64_t next_epoch;
  uint32_t mark_depth;
  uint32_t worker;
  TheaLlvmLargeNode *spare_arrays;
  size_t spare_bytes;
  size_t reuse_depth;
  TheaLlvmTlabMarkFrame marks[THEA_LL_TLAB_MAX_MARKS + 1u];
} TheaLlvmTlab;

static THEA_LL_TLS TheaLlvmTlab thea_ll_tlab = { 0 };
static THEA_LL_TLS struct TheaLlvmThreadPool *thea_ll_tls_active_pool = NULL;

static inline void thea_ll_slot_inc_relaxed(TheaLlvmAllocSlot *slot) {
#if defined(_MSC_VER) && !defined(__clang__)
  (void)InterlockedIncrement64((volatile LONG64 *)&slot->count);
#else
  /* One writer per slot. Concurrent heap statistics readers use atomic loads. */
  int64_t count = __atomic_load_n(&slot->count, __ATOMIC_RELAXED);
  __atomic_store_n(&slot->count, count + 1, __ATOMIC_RELAXED);
#endif
}

static THEA_LL_NOINLINE void thea_ll_count_alloc_slow(void) {
  if (!thea_ll_tlab.alloc_slot) {
    int64_t idx = thea_ll_atomic_fetch_add_i64(&thea_ll_alloc_slot_count, 1);
    if (idx < THEA_LL_ALLOC_MAX_SLOTS) {
      TheaLlvmAllocSlot *slot = &thea_ll_alloc_slots[idx];
      thea_ll_tlab.alloc_slot = slot;
      thea_ll_slot_inc_relaxed(slot);
      return;
    }
  }
#if defined(_MSC_VER) && !defined(__clang__)
  (void)InterlockedIncrement64((volatile LONG64 *)&thea_ll_alloc_counter);
#else
  (void)__atomic_fetch_add((int64_t *)&thea_ll_alloc_counter, 1, __ATOMIC_RELAXED);
#endif
}

static inline void thea_ll_count_alloc(void) {
  TheaLlvmAllocSlot *slot = thea_ll_tlab.alloc_slot;
  if (slot) {
    thea_ll_slot_inc_relaxed(slot);
  } else {
    thea_ll_count_alloc_slow();
  }
}

static int64_t thea_ll_raw_alloc_sum(void) {
  int64_t n = thea_ll_atomic_load_i64(&thea_ll_alloc_slot_count);
  if (n > THEA_LL_ALLOC_MAX_SLOTS) n = THEA_LL_ALLOC_MAX_SLOTS;
  int64_t total = thea_ll_atomic_load_i64(&thea_ll_alloc_counter);
  for (int64_t i = 0; i < n; ++i) {
#if defined(_MSC_VER) && !defined(__clang__)
    total += (int64_t)InterlockedCompareExchange64((volatile LONG64 *)&thea_ll_alloc_slots[i].count, 0, 0);
#else
    total += __atomic_load_n((int64_t *)&thea_ll_alloc_slots[i].count, __ATOMIC_ACQUIRE);
#endif
  }
  return total;
}

static uint8_t *thea_ll_tlab_acquire_slab(size_t slab_bytes, int *out_is_mmap) {
#ifdef _WIN32
  void *mem = VirtualAlloc(NULL, slab_bytes, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE);
  if (mem) {
    *out_is_mmap = 1;
    return (uint8_t *)mem;
  }
  *out_is_mmap = 0;
  return (uint8_t *)thea_ll_aligned_alloc_zero(64u, slab_bytes);
#else
#if defined(MAP_ANONYMOUS)
  int flags = MAP_PRIVATE | MAP_ANONYMOUS;
#elif defined(MAP_ANON)
  int flags = MAP_PRIVATE | MAP_ANON;
#else
  int flags = 0;
#endif
  if (flags != 0) {
    void *mem = mmap(NULL, slab_bytes, PROT_READ | PROT_WRITE, flags, -1, 0);
    if (mem != MAP_FAILED) {
      *out_is_mmap = 1;
      return (uint8_t *)mem;
    }
  }
  *out_is_mmap = 0;
  return (uint8_t *)thea_ll_aligned_alloc_zero(64u, slab_bytes);
#endif
}

static void thea_ll_tlab_release_slab(TheaLlvmSlabHeader *hdr) {
  if (!hdr) return;
  uint8_t *base = hdr->base;
  size_t sz = hdr->size;
  int is_mmap = hdr->is_mmap;
  if (is_mmap) {
#ifdef _WIN32
    (void)sz;
    (void)VirtualFree(base, 0, MEM_RELEASE);
#else
    (void)munmap(base, sz);
#endif
  } else {
    thea_ll_aligned_free_raw(base);
  }
}

THEA_LL_NORETURN void thea_ll_abort_cstr(const char *msg);

/* Loop-scoped recycling of medium-sized array storage. Only dead payloads
 * removed by a checked rewind enter the list. The lower bound limits a search
 * to at most 31 entries. Nested loops share one budget per active thread.
 * Leave very large, potentially sparse arrays to the system allocator. */
#define THEA_LL_REUSE_LIMIT (2u * 1024u * 1024u)
#define THEA_LL_REUSE_MAX_ARRAY (1024u * 1024u)

static inline void thea_ll_release_large(TheaLlvmLargeNode *node) {
#ifdef _WIN32
  if (node->virtual_pages) {
    (void)VirtualFree(node->allocation, 0, MEM_RELEASE);
    return;
  }
#endif
  free(node->allocation);
}

void thea_ll_array_reuse_begin(void) {
  ++thea_ll_tlab.reuse_depth;
}

void thea_ll_array_reuse_end(void) {
  if (!thea_ll_tlab.reuse_depth) thea_ll_abort_cstr("unmatched array reuse scope");
  if (--thea_ll_tlab.reuse_depth) return;
  while (thea_ll_tlab.spare_arrays) {
    TheaLlvmLargeNode *node = thea_ll_tlab.spare_arrays;
    thea_ll_tlab.spare_arrays = node->prev;
    thea_ll_release_large(node);
  }
  thea_ll_tlab.spare_bytes = 0;
}

enum { THEA_LL_RAW, THEA_LL_ZERO, THEA_LL_OVERWRITE };
static THEA_LL_NOINLINE void *thea_ll_tlab_alloc_large(size_t alignment, size_t bytes, int init) {
  size_t req = bytes == 0 ? 1u : bytes;
  size_t align = alignment < THEA_LL_TLAB_HEADER_BYTES ? THEA_LL_TLAB_HEADER_BYTES : alignment;
  if (req > SIZE_MAX - sizeof(TheaLlvmLargeNode)) {
    thea_ll_abort_cstr("out of memory");
  }
  int recyclable = alignment == 64u && init != THEA_LL_RAW && thea_ll_tlab.mark_depth &&
                   thea_ll_tlab.reuse_depth && req > THEA_LL_TLAB_MAX_ALLOC &&
                   req <= THEA_LL_REUSE_MAX_ARRAY;
  if (recyclable) {
    TheaLlvmLargeNode **link = &thea_ll_tlab.spare_arrays;
    while (*link && (*link)->payload_bytes != req) link = &(*link)->prev;
    if (*link) {
      TheaLlvmLargeNode *node = *link;
      *link = node->prev;
      thea_ll_tlab.spare_bytes -= req;
      node->prev = thea_ll_tlab.large_head;
      thea_ll_tlab.large_head = node;
      thea_ll_tlab.large_bytes += (int64_t)req;
      return init == THEA_LL_OVERWRITE ? (void *)(node + 1) : memset(node + 1, 0, req);
    }
  }
  size_t total = sizeof(TheaLlvmLargeNode) + req;
  /* calloc lets the allocator supply untouched zero pages for large sparse
   * arrays. Keep the original pointer for free and align the header in the
   * available slack. All callers request power-of-two alignment up to 64. */
  size_t mask = align - 1u;
  if (total > SIZE_MAX - mask) thea_ll_abort_cstr("out of memory");
  size_t span = total + mask;
  uint8_t *allocation = NULL;
#ifdef _WIN32
  /* CRT calloc can touch the whole buffer up front. Windows supplies zero
   * pages on first access. Every mapping starts at the same page offset.
   * Stagger payloads by whole cache lines to reduce cache conflicts between
   * arrays scanned together. Keep the mapping base for VirtualFree. */
  size_t skew = (size_t)thea_ll_tlab.large_bytes & (4096u - THEA_LL_TLAB_HEADER_BYTES);
  if (alignment == 64u && init != THEA_LL_RAW && req > THEA_LL_TLAB_MAX_ALLOC &&
      span <= SIZE_MAX - skew) {
    allocation = (uint8_t *)VirtualAlloc(NULL, span + skew, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE);
  }
#endif
  int virtual_pages = allocation != NULL;
  if (!allocation) allocation = init == THEA_LL_ZERO ? calloc(1, span) : malloc(span);
  if (!allocation) thea_ll_abort_cstr("out of memory");
  size_t offset = (0u - (uintptr_t)allocation) & mask;
#ifdef _WIN32
  if (virtual_pages) offset += skew;
#endif
  TheaLlvmLargeNode *node = (TheaLlvmLargeNode *)(allocation + offset);
  node->prev = thea_ll_tlab.large_head;
  node->payload_bytes = req;
  node->allocation = allocation;
  node->recyclable = recyclable;
  node->virtual_pages = virtual_pages;
  thea_ll_tlab.large_head = node;
  thea_ll_tlab.large_bytes += (int64_t)req;
  return (void *)((uint8_t *)node + sizeof(TheaLlvmLargeNode));
}

static THEA_LL_NOINLINE void *thea_ll_tlab_refill(size_t align, size_t sz) {
  size_t min_needed = THEA_LL_TLAB_HEADER_BYTES + sz;
  size_t slab_sz = thea_ll_tlab.next_slab_size;
  if (slab_sz < THEA_LL_TLAB_INIT_SLAB) slab_sz = THEA_LL_TLAB_INIT_SLAB;
  if (slab_sz < min_needed) {
    slab_sz = (min_needed + 4095u) & ~(size_t)4095u;
  }
  int is_mmap = 0;
  uint8_t *slab = thea_ll_tlab_acquire_slab(slab_sz, &is_mmap);
  if (!slab) thea_ll_abort_cstr("out of memory");
  /* Record exact dirty high-water mark & used bytes of the outgoing slab before switching. */
  TheaLlvmSlabHeader *old_slab = thea_ll_tlab.slab;
  if (old_slab) {
    if (thea_ll_tlab.cursor > old_slab->high_water) {
      old_slab->high_water = thea_ll_tlab.cursor;
    }
    uint8_t *old_start = old_slab->base + THEA_LL_TLAB_HEADER_BYTES;
    if (thea_ll_tlab.cursor > old_start) {
      thea_ll_tlab.prev_slabs_used_bytes += (int64_t)(thea_ll_tlab.cursor - old_start);
    }
  }
  /* OS slabs (VirtualAlloc / mmap) are page-aligned (>= 4 KiB) and the header is
   * exactly 64 bytes, so `slab + 64` satisfies align <= 64 with zero padding. */
  (void)align;
  TheaLlvmSlabHeader *hdr = (TheaLlvmSlabHeader *)slab;
  uint8_t *first_alloc = slab + THEA_LL_TLAB_HEADER_BYTES;
  hdr->prev = old_slab;
  hdr->base = slab;
  hdr->size = slab_sz;
  hdr->high_water = first_alloc + sz;
  hdr->is_mmap = is_mmap;
  thea_ll_tlab.slab = hdr;
  thea_ll_tlab.slab_count += 1;
  thea_ll_tlab.cursor = first_alloc + sz;
  thea_ll_tlab.end = slab + slab_sz;
  size_t next_sz = slab_sz * 4u;
  if (next_sz > THEA_LL_TLAB_MAX_SLAB) next_sz = THEA_LL_TLAB_MAX_SLAB;
  thea_ll_tlab.next_slab_size = next_sz;
  if (!thea_ll_tlab.alloc_slot) {
    int64_t idx = thea_ll_atomic_fetch_add_i64(&thea_ll_alloc_slot_count, 1);
    if (idx < THEA_LL_ALLOC_MAX_SLOTS) {
      thea_ll_tlab.alloc_slot = &thea_ll_alloc_slots[idx];
    }
  }
  return (void *)first_alloc;
}

static inline void *thea_ll_tlab_alloc16(size_t bytes) {
  if (bytes > THEA_LL_TLAB_MAX_ALLOC) return NULL;
  size_t sz = bytes == 0 ? 16u : ((bytes + 15u) & ~(size_t)15u);
  uint8_t *p = thea_ll_tlab.cursor;
  if ((size_t)((uintptr_t)thea_ll_tlab.end - (uintptr_t)p) >= sz) {
    thea_ll_tlab.cursor = p + sz;
    return (void *)p;
  }
  return thea_ll_tlab_refill(16u, sz);
}

static inline void *thea_ll_tlab_alloc64(size_t bytes) {
  if (bytes > THEA_LL_TLAB_MAX_ALLOC) return NULL;
  size_t sz = bytes == 0 ? 64u : ((bytes + 63u) & ~(size_t)63u);
  uintptr_t cur = (uintptr_t)thea_ll_tlab.cursor;
  uintptr_t aligned = (cur + 63u) & ~(uintptr_t)63u;
  uintptr_t end = (uintptr_t)thea_ll_tlab.end;
  if (aligned >= cur && end >= aligned && (size_t)(end - aligned) >= sz) {
    thea_ll_tlab.cursor = (uint8_t *)(aligned + sz);
    return (void *)aligned;
  }
  return thea_ll_tlab_refill(64u, sz);
}

/* Returns 1 iff `p` was allocated inside the innermost active mark scope on
 * the current thread (and therefore has lifetime <= any new buffer allocated
 * in this scope). Used to prevent lazy caches like `thea_ll_list_data` from
 * storing short-lived scoped pointers inside pre-mark or outer-scope objects. */
static int thea_ll_tlab_ptr_in_top_scope(const void *p) {
  if (!p || thea_ll_tlab.mark_depth == 0u) return 0;
  const TheaLlvmTlabMarkFrame *top = &thea_ll_tlab.marks[thea_ll_tlab.mark_depth - 1u];
  uintptr_t addr = (uintptr_t)p;
  for (TheaLlvmSlabHeader *hdr = thea_ll_tlab.slab; hdr != top->slab; hdr = hdr->prev) {
    if (!hdr) break;
    uintptr_t lo = (uintptr_t)(hdr->base + THEA_LL_TLAB_HEADER_BYTES);
    uintptr_t hi = (uintptr_t)(hdr->base + hdr->size);
    if (addr >= lo && addr < hi) return 1;
  }
  if (top->slab && top->cursor) {
    uintptr_t lo = (uintptr_t)top->cursor;
    uintptr_t hi = (uintptr_t)(top->slab->base + top->slab->size);
    if (addr >= lo && addr < hi) return 1;
  }
  for (TheaLlvmLargeNode *node = thea_ll_tlab.large_head; node != top->large_head; node = node->prev) {
    if (!node) break;
    uintptr_t lo = (uintptr_t)((uint8_t *)node + sizeof(TheaLlvmLargeNode));
    uintptr_t hi = lo + node->payload_bytes;
    if (addr >= lo && addr < hi) return 1;
  }
  return 0;
}

uint64_t thea_ll_tlab_mark(void) {
  if (thea_ll_tlab.mark_depth >= THEA_LL_TLAB_MAX_MARKS + thea_ll_tlab.worker) {
    thea_ll_abort_cstr("tlab_mark: maximum scope nesting depth (64) exceeded");
  }
  if (thea_ll_tlab.thread_id == 0u) {
    uint64_t seq = (uint64_t)thea_ll_atomic_fetch_add_i64(&thea_ll_tlab_thread_seq, 1) + 1u;
    uint64_t tls_mix = ((uintptr_t)&thea_ll_tlab >> 6) * 0x9E3779B97F4A7C15ULL;
    uint64_t tid = (seq * 0xBF58476D1CE4E5B9ULL) ^ tls_mix;
    thea_ll_tlab.thread_id = tid == 0u ? 1u : tid;
  }
  uint32_t idx = thea_ll_tlab.mark_depth;
  uint32_t new_depth = idx + 1u;
  uint64_t epoch = ++thea_ll_tlab.next_epoch;
  uint64_t mixed = thea_ll_tlab.thread_id ^ (epoch * 0x94D049BB133111EBULL) ^ 0x544C414253434F50ULL;
  uint64_t token = (mixed & ~0xFFULL) | (uint64_t)(new_depth & 0xFFu);
  if (token == 0u) token = (uint64_t)(new_depth & 0xFFu);
  TheaLlvmTlabMarkFrame *frame = &thea_ll_tlab.marks[idx];
  frame->slab = thea_ll_tlab.slab;
  frame->cursor = thea_ll_tlab.cursor;
  frame->large_head = thea_ll_tlab.large_head;
  frame->next_slab_size = thea_ll_tlab.next_slab_size;
  frame->prev_slabs_used_bytes = thea_ll_tlab.prev_slabs_used_bytes;
  frame->large_bytes = thea_ll_tlab.large_bytes;
  frame->token = token;
  thea_ll_tlab.mark_depth = new_depth;
  return token;
}

void thea_ll_tlab_rewind(uint64_t mark) {
  if (thea_ll_tlab.mark_depth == 0u) {
    thea_ll_abort_cstr("tlab_rewind: no active mark scope");
  }
  uint32_t top_idx = thea_ll_tlab.mark_depth - 1u;
  TheaLlvmTlabMarkFrame frame = thea_ll_tlab.marks[top_idx];
  if (mark == 0u || mark != frame.token) {
    thea_ll_abort_cstr("tlab_rewind: invalid, stale, or out-of-order mark");
  }
  thea_ll_tlab.mark_depth = top_idx;

  /* 1. Reclaim every large (> 64 KiB) allocation pushed since `mark`. */
  while (thea_ll_tlab.large_head != frame.large_head) {
    TheaLlvmLargeNode *node = thea_ll_tlab.large_head;
    if (!node) {
      thea_ll_abort_cstr("tlab_rewind: corrupted large allocation chain");
    }
    thea_ll_tlab.large_head = node->prev;
    thea_ll_tlab.large_bytes -= (int64_t)node->payload_bytes;
    if (node->recyclable && thea_ll_tlab.reuse_depth &&
        node->payload_bytes <= THEA_LL_REUSE_LIMIT - thea_ll_tlab.spare_bytes) {
      node->prev = thea_ll_tlab.spare_arrays;
      thea_ll_tlab.spare_arrays = node;
      thea_ll_tlab.spare_bytes += node->payload_bytes;
    } else {
      thea_ll_release_large(node);
    }
  }
  thea_ll_tlab.large_bytes = frame.large_bytes;

  /* 2. Unmap / free every OS TLAB slab acquired after `frame.slab`. */
  int stayed_in_same_slab = (thea_ll_tlab.slab == frame.slab);
  while (thea_ll_tlab.slab != frame.slab) {
    TheaLlvmSlabHeader *hdr = thea_ll_tlab.slab;
    if (!hdr) {
      thea_ll_abort_cstr("tlab_rewind: corrupted slab chain");
    }
    thea_ll_tlab.slab = hdr->prev;
    thea_ll_tlab.slab_count -= 1;
    thea_ll_tlab_release_slab(hdr);
  }

  /* 3. Restore slab state and zero the dirty slice `[frame.cursor, dirty_end)`
   *    so subsequent `thea_ll_alloc_zero` fast-path bumps remain 100% zeroed. */
  thea_ll_tlab.next_slab_size = frame.next_slab_size;
  thea_ll_tlab.prev_slabs_used_bytes = frame.prev_slabs_used_bytes;
  if (frame.slab) {
    uint8_t *dirty_end = frame.slab->high_water;
    if (stayed_in_same_slab && thea_ll_tlab.cursor > dirty_end) {
      dirty_end = thea_ll_tlab.cursor;
    }
    if (dirty_end > frame.cursor) {
      memset(frame.cursor, 0, (size_t)(dirty_end - frame.cursor));
    }
    frame.slab->high_water = frame.cursor;
    thea_ll_tlab.cursor = frame.cursor;
    thea_ll_tlab.end = frame.slab->base + frame.slab->size;
  } else {
    thea_ll_tlab.cursor = NULL;
    thea_ll_tlab.end = NULL;
  }
}

/* Dedicated OS workers start with zero-initialized TLS. Keep their allocation
 * counter and mark epochs across jobs, but release all slabs and large nodes
 * before publishing a scalar result. Reserve a frame outside the user limit. */
uint64_t thea_ll_worker_enter(void) {
  thea_ll_tlab.worker = 1;
  thea_ll_last_payload_bytes = 0;
  return thea_ll_tlab_mark();
}

void thea_ll_worker_leave(uint64_t scope) {
  thea_ll_tlab_rewind(scope);
  thea_ll_tlab.worker = 0;
}

int64_t thea_ll_tlab_stats_bytes(void) {
  int64_t cur_used = 0;
  if (thea_ll_tlab.slab && thea_ll_tlab.cursor) {
    uint8_t *start = thea_ll_tlab.slab->base + THEA_LL_TLAB_HEADER_BYTES;
    if (thea_ll_tlab.cursor > start) {
      cur_used = (int64_t)(thea_ll_tlab.cursor - start);
    }
  }
  return thea_ll_tlab.prev_slabs_used_bytes + cur_used + thea_ll_tlab.large_bytes;
}

int64_t thea_ll_tlab_slab_count(void) {
  return thea_ll_tlab.slab_count;
}

/* Raw allocation for strings/lists that immediately overwrite all payload bytes. */
static inline void *thea_ll_alloc_raw(size_t bytes) {
  size_t n = bytes == 0 ? 1u : bytes;
  void *ptr = thea_ll_tlab_alloc16(n);
  if (!ptr) {
    ptr = thea_ll_tlab_alloc_large(16u, n, THEA_LL_RAW);
  }
  thea_ll_count_alloc();
  return ptr;
}

/* Zero-initialized allocation (OS-zeroed/rewind-zeroed from TLAB fast path, zeroed tracked large). */
static inline void *thea_ll_alloc_zero(size_t bytes) {
  size_t n = bytes == 0 ? 1u : bytes;
  void *ptr = thea_ll_tlab_alloc16(n);
  if (!ptr) {
    ptr = thea_ll_tlab_alloc_large(16u, n, THEA_LL_ZERO);
  }
  thea_ll_count_alloc();
  return ptr;
}

int64_t thea_ll_heap_alloc_count(void) {
  return thea_ll_raw_alloc_sum() - thea_ll_atomic_load_i64(&thea_ll_alloc_baseline);
}

void thea_ll_heap_alloc_count_reset(void) {
  thea_ll_atomic_store_i64(&thea_ll_alloc_baseline, thea_ll_raw_alloc_sum());
}

void *thea_ll_atomic_new(int64_t init) {
  int64_t *cell = (int64_t *)thea_ll_tlab_alloc64(64u);
  if (!cell) {
    cell = (int64_t *)thea_ll_tlab_alloc_large(64u, 64u, THEA_LL_ZERO);
  }
  thea_ll_count_alloc();
  thea_ll_atomic_store_i64(cell, init);
  return (void *)cell;
}

THEA_LL_NORETURN void thea_ll_abort_cstr(const char *msg) {
  fprintf(stderr, "thea: %s\n", msg ? msg : "abort");
  /* A failing worker cannot run exit handlers that join the worker itself. */
  fflush(stderr);
  if (thea_ll_tlab.worker) _Exit(1);
  exit(1);
}

THEA_LL_NORETURN void thea_ll_abort(const TheaLlvmString *msg) {
  fputs("thea: ", stderr);
  if (msg && msg->data && msg->length > 0) {
    fwrite(msg->data, 1, (size_t)msg->length, stderr);
  }
  fputc('\n', stderr);
  fflush(stderr);
  if (thea_ll_tlab.worker) _Exit(1);
  exit(1);
}

THEA_LL_NORETURN void thea_ll_exit(int64_t code) {
  if (thea_ll_tlab.worker) {
    fflush(NULL);
    _Exit((int)code);
  }
  exit((int)code);
}

void *thea_ll_alloc(int64_t bytes) {
  size_t n = bytes <= 0 ? 1u : (size_t)bytes;
  return thea_ll_alloc_zero(n);
}

void *thea_ll_alloc_obj(int64_t tag, int64_t field_count) {
  if (field_count < 0) thea_ll_abort_cstr("negative object field count");
  if ((size_t)field_count > (SIZE_MAX - sizeof(int64_t) * 2u) / sizeof(uint64_t)) {
    thea_ll_abort_cstr("object allocation size overflow");
  }
  size_t bytes = sizeof(int64_t) * 2u + sizeof(uint64_t) * (size_t)field_count;
  TheaLlvmObj *obj = (TheaLlvmObj *)thea_ll_alloc_zero(bytes);
  obj->tag = tag;
  obj->field_count = field_count;
  return obj;
}

void *thea_ll_clone_obj(const void *base_ptr, int64_t tag, int64_t field_count) {
  TheaLlvmObj *dst = (TheaLlvmObj *)thea_ll_alloc_obj(tag, field_count);
  const TheaLlvmObj *src = (const TheaLlvmObj *)base_ptr;
  if (src && field_count > 0) {
    int64_t copy_n = src->field_count < field_count ? src->field_count : field_count;
    if (copy_n > 0) {
      memcpy(dst->fields, src->fields, sizeof(uint64_t) * (size_t)copy_n);
    }
  }
  return dst;
}

void thea_ll_set_args(int argc, char **argv) {
  thea_ll_argc = argc > 1 ? argc - 1 : 0;
  thea_ll_argv = argc > 1 ? argv + 1 : NULL;
}

/* ============================================================================
 * Printing Helpers (matching thea_runtime.c formatting)
 * ============================================================================ */

void thea_ll_print_i64(int64_t v) {
  printf("%" PRId64 "\n", v);
}

void thea_ll_print_u64(uint64_t v) {
  printf("%" PRIu64 "\n", v);
}

void thea_ll_print_f64(double v) {
  printf("%.17g\n", v);
}

void thea_ll_print_f32(float v) {
  printf("%.9g\n", (double)v);
}

void thea_ll_print_bool(int32_t v) {
  puts(v ? "true" : "false");
}

void thea_ll_print_str(const TheaLlvmString *s) {
  if (s && s->data && s->length > 0) {
    fwrite(s->data, 1, (size_t)s->length, stdout);
  }
  fputc('\n', stdout);
}

void thea_ll_print_unit(void) {
  puts("unit");
}

void thea_ll_print_f32x4(const void *ptr) {
  const float *v = (const float *)ptr;
  printf("F32x4(%.9g, %.9g, %.9g, %.9g)\n", (double)v[0], (double)v[1], (double)v[2], (double)v[3]);
}

void thea_ll_print_f32x8(const void *ptr) {
  const float *v = (const float *)ptr;
  printf("F32x8(%.9g, %.9g, %.9g, %.9g, %.9g, %.9g, %.9g, %.9g)\n",
         (double)v[0], (double)v[1], (double)v[2], (double)v[3],
         (double)v[4], (double)v[5], (double)v[6], (double)v[7]);
}

void thea_ll_print_f64x4(const void *ptr) {
  const double *v = (const double *)ptr;
  printf("F64x4(%.17g, %.17g, %.17g, %.17g)\n", v[0], v[1], v[2], v[3]);
}

void thea_ll_print_i32x4(const void *ptr) {
  const int32_t *v = (const int32_t *)ptr;
  printf("I32x4(%" PRId32 ", %" PRId32 ", %" PRId32 ", %" PRId32 ")\n", v[0], v[1], v[2], v[3]);
}

/* ============================================================================
 * Strings (Single-Allocation Header+Payload, Static Empty / 1-Byte / Small-Int)
 * ============================================================================ */

static char thea_ll_empty_cstr[1] = { '\0' };
static TheaLlvmString thea_ll_empty_str = { 0, thea_ll_empty_cstr };

#define THEA_B1_CHAR(n) { (char)(unsigned char)(n), '\0' }
#define THEA_B1_16(base) \
  THEA_B1_CHAR((base) + 0),  THEA_B1_CHAR((base) + 1),  THEA_B1_CHAR((base) + 2),  THEA_B1_CHAR((base) + 3), \
  THEA_B1_CHAR((base) + 4),  THEA_B1_CHAR((base) + 5),  THEA_B1_CHAR((base) + 6),  THEA_B1_CHAR((base) + 7), \
  THEA_B1_CHAR((base) + 8),  THEA_B1_CHAR((base) + 9),  THEA_B1_CHAR((base) + 10), THEA_B1_CHAR((base) + 11), \
  THEA_B1_CHAR((base) + 12), THEA_B1_CHAR((base) + 13), THEA_B1_CHAR((base) + 14), THEA_B1_CHAR((base) + 15)

static char thea_ll_ascii_buf[256][2] = {
  THEA_B1_16(0),   THEA_B1_16(16),  THEA_B1_16(32),  THEA_B1_16(48),
  THEA_B1_16(64),  THEA_B1_16(80),  THEA_B1_16(96),  THEA_B1_16(112),
  THEA_B1_16(128), THEA_B1_16(144), THEA_B1_16(160), THEA_B1_16(176),
  THEA_B1_16(192), THEA_B1_16(208), THEA_B1_16(224), THEA_B1_16(240)
};

#define THEA_S1_ENT(n) { 1, thea_ll_ascii_buf[n] }
#define THEA_S1_16(base) \
  THEA_S1_ENT((base) + 0),  THEA_S1_ENT((base) + 1),  THEA_S1_ENT((base) + 2),  THEA_S1_ENT((base) + 3), \
  THEA_S1_ENT((base) + 4),  THEA_S1_ENT((base) + 5),  THEA_S1_ENT((base) + 6),  THEA_S1_ENT((base) + 7), \
  THEA_S1_ENT((base) + 8),  THEA_S1_ENT((base) + 9),  THEA_S1_ENT((base) + 10), THEA_S1_ENT((base) + 11), \
  THEA_S1_ENT((base) + 12), THEA_S1_ENT((base) + 13), THEA_S1_ENT((base) + 14), THEA_S1_ENT((base) + 15)

static TheaLlvmString thea_ll_ascii_1[256] = {
  THEA_S1_16(0),   THEA_S1_16(16),  THEA_S1_16(32),  THEA_S1_16(48),
  THEA_S1_16(64),  THEA_S1_16(80),  THEA_S1_16(96),  THEA_S1_16(112),
  THEA_S1_16(128), THEA_S1_16(144), THEA_S1_16(160), THEA_S1_16(176),
  THEA_S1_16(192), THEA_S1_16(208), THEA_S1_16(224), THEA_S1_16(240)
};

#undef THEA_B1_CHAR
#undef THEA_B1_16
#undef THEA_S1_ENT
#undef THEA_S1_16

#define THEA_LL_SMALL_NUM_MAX 4096u
static char thea_ll_small_num_buf[THEA_LL_SMALL_NUM_MAX][8];
static TheaLlvmString thea_ll_small_num_str[THEA_LL_SMALL_NUM_MAX];
static volatile int64_t thea_ll_small_num_ready = 0;

static const char thea_ll_digit_pairs[201] =
  "00010203040506070809"
  "10111213141516171819"
  "20212223242526272829"
  "30313233343536373839"
  "40414243444546474849"
  "50515253545556575859"
  "60616263646566676869"
  "70717273747576777879"
  "80818283848586878889"
  "90919293949596979899";

static THEA_LL_NOINLINE void thea_ll_init_small_nums(void) {
  if (thea_ll_atomic_load_i64(&thea_ll_small_num_ready) == 2) return;
  if (thea_ll_atomic_cmpxchg_i64(&thea_ll_small_num_ready, 0, 1) == 0) {
    for (unsigned i = 0; i < THEA_LL_SMALL_NUM_MAX; ++i) {
      char *p = thea_ll_small_num_buf[i];
      int len = 0;
      if (i >= 1000u) p[len++] = (char)('0' + (i / 1000u) % 10u);
      if (i >= 100u) p[len++] = (char)('0' + (i / 100u) % 10u);
      if (i >= 10u) p[len++] = (char)('0' + (i / 10u) % 10u);
      p[len++] = (char)('0' + (i % 10u));
      p[len] = '\0';
      thea_ll_small_num_str[i].length = (int64_t)len;
      thea_ll_small_num_str[i].data = p;
    }
    thea_ll_atomic_store_i64(&thea_ll_small_num_ready, 2);
  } else {
    while (thea_ll_atomic_load_i64(&thea_ll_small_num_ready) != 2) {
      thea_ll_cpu_pause();
    }
  }
}

static int64_t thea_ll_checked_str_len_add(int64_t a, int64_t b) {
  if (a < 0 || b < 0 || a > INT64_MAX - b) {
    thea_ll_abort_cstr("string length overflow");
  }
  return a + b;
}

TheaLlvmString *thea_ll_str_from_bytes(const char *bytes, int64_t length) {
  if (length < 0) thea_ll_abort_cstr("negative string length");
  if ((uint64_t)length > (uint64_t)(SIZE_MAX - sizeof(TheaLlvmString) - 1u)) {
    thea_ll_abort_cstr("string length overflow");
  }
  if (length == 0) return &thea_ll_empty_str;
  if (length == 1 && bytes) return &thea_ll_ascii_1[(unsigned char)bytes[0]];
  size_t total = sizeof(TheaLlvmString) + (size_t)length + 1u;
  TheaLlvmString *s = (TheaLlvmString *)thea_ll_alloc_raw(total);
  s->length = length;
  s->data = (char *)(s + 1);
  if (bytes) {
    memcpy(s->data, bytes, (size_t)length);
  } else {
    memset(s->data, 0, (size_t)length);
  }
  s->data[length] = '\0';
  return s;
}

TheaLlvmString *thea_ll_str_concat(const TheaLlvmString *a, const TheaLlvmString *b) {
  int64_t la = a ? a->length : 0;
  int64_t lb = b ? b->length : 0;
  if (la == 0) return b ? (TheaLlvmString *)b : &thea_ll_empty_str;
  if (lb == 0) return (TheaLlvmString *)a;
  int64_t total = thea_ll_checked_str_len_add(la, lb);
  if ((uint64_t)total > (uint64_t)(SIZE_MAX - sizeof(TheaLlvmString) - 1u)) {
    thea_ll_abort_cstr("string length overflow");
  }
  TheaLlvmString *s = (TheaLlvmString *)thea_ll_alloc_raw(sizeof(TheaLlvmString) + (size_t)total + 1u);
  s->length = total;
  s->data = (char *)(s + 1);
  if (a->data) memcpy(s->data, a->data, (size_t)la);
  if (b->data) memcpy(s->data + la, b->data, (size_t)lb);
  s->data[total] = '\0';
  return s;
}

TheaLlvmString *thea_ll_str_concat3(const TheaLlvmString *a, const TheaLlvmString *b,
                                    const TheaLlvmString *c) {
  int64_t la = a ? a->length : 0;
  int64_t lb = b ? b->length : 0;
  int64_t lc = c ? c->length : 0;
  int64_t total = thea_ll_checked_str_len_add(thea_ll_checked_str_len_add(la, lb), lc);
  if (total == 0) return &thea_ll_empty_str;
  if (la == total) return (TheaLlvmString *)a;
  if (lb == total) return (TheaLlvmString *)b;
  if (lc == total) return (TheaLlvmString *)c;
  if ((uint64_t)total > (uint64_t)(SIZE_MAX - sizeof(TheaLlvmString) - 1u)) {
    thea_ll_abort_cstr("string length overflow");
  }
  TheaLlvmString *s = (TheaLlvmString *)thea_ll_alloc_raw(sizeof(TheaLlvmString) + (size_t)total + 1u);
  s->length = total;
  char *dst = (char *)(s + 1);
  s->data = dst;
  if (la > 0 && a->data) { memcpy(dst, a->data, (size_t)la); dst += la; }
  if (lb > 0 && b->data) { memcpy(dst, b->data, (size_t)lb); dst += lb; }
  if (lc > 0 && c->data) { memcpy(dst, c->data, (size_t)lc); dst += lc; }
  *dst = '\0';
  return s;
}

TheaLlvmString *thea_ll_str_concat4(const TheaLlvmString *a, const TheaLlvmString *b,
                                    const TheaLlvmString *c, const TheaLlvmString *d) {
  int64_t la = a ? a->length : 0;
  int64_t lb = b ? b->length : 0;
  int64_t lc = c ? c->length : 0;
  int64_t ld = d ? d->length : 0;
  int64_t total = thea_ll_checked_str_len_add(
      thea_ll_checked_str_len_add(thea_ll_checked_str_len_add(la, lb), lc), ld);
  if (total == 0) return &thea_ll_empty_str;
  if (la == total) return (TheaLlvmString *)a;
  if (lb == total) return (TheaLlvmString *)b;
  if (lc == total) return (TheaLlvmString *)c;
  if (ld == total) return (TheaLlvmString *)d;
  if ((uint64_t)total > (uint64_t)(SIZE_MAX - sizeof(TheaLlvmString) - 1u)) {
    thea_ll_abort_cstr("string length overflow");
  }
  TheaLlvmString *s = (TheaLlvmString *)thea_ll_alloc_raw(sizeof(TheaLlvmString) + (size_t)total + 1u);
  s->length = total;
  char *dst = (char *)(s + 1);
  s->data = dst;
  if (la > 0 && a->data) { memcpy(dst, a->data, (size_t)la); dst += la; }
  if (lb > 0 && b->data) { memcpy(dst, b->data, (size_t)lb); dst += lb; }
  if (lc > 0 && c->data) { memcpy(dst, c->data, (size_t)lc); dst += lc; }
  if (ld > 0 && d->data) { memcpy(dst, d->data, (size_t)ld); dst += ld; }
  *dst = '\0';
  return s;
}

TheaLlvmString *thea_ll_str_concat_n(const TheaLlvmString *const *parts, int64_t count) {
  if (!parts || count <= 0) return &thea_ll_empty_str;
  int64_t total = 0;
  const TheaLlvmString *single = NULL;
  int64_t nonempty = 0;
  for (int64_t i = 0; i < count; ++i) {
    const TheaLlvmString *p = parts[i];
    if (p && p->length > 0) {
      total = thea_ll_checked_str_len_add(total, p->length);
      single = p;
      nonempty += 1;
    }
  }
  if (total == 0) return &thea_ll_empty_str;
  if (nonempty == 1 && single) return (TheaLlvmString *)single;
  if ((uint64_t)total > (uint64_t)(SIZE_MAX - sizeof(TheaLlvmString) - 1u)) {
    thea_ll_abort_cstr("string length overflow");
  }
  TheaLlvmString *s = (TheaLlvmString *)thea_ll_alloc_raw(sizeof(TheaLlvmString) + (size_t)total + 1u);
  s->length = total;
  char *dst = (char *)(s + 1);
  s->data = dst;
  for (int64_t i = 0; i < count; ++i) {
    const TheaLlvmString *p = parts[i];
    if (p && p->length > 0 && p->data) {
      memcpy(dst, p->data, (size_t)p->length);
      dst += p->length;
    }
  }
  *dst = '\0';
  return s;
}

int32_t thea_ll_str_eq(const TheaLlvmString *a, const TheaLlvmString *b) {
  if (a == b) return 1;
  if (!a || !b) return 0;
  int64_t len = a->length;
  if (len != b->length) return 0;
  if (len == 0) return 1;
  if (a->data[0] != b->data[0]) return 0;
  if (len == 1) return 1;
  return memcmp(a->data + 1, b->data + 1, (size_t)(len - 1)) == 0 ? 1 : 0;
}

int32_t thea_ll_str_cmp(const TheaLlvmString *a, const TheaLlvmString *b) {
  int64_t la = a ? a->length : 0;
  int64_t lb = b ? b->length : 0;
  int64_t min_len = la < lb ? la : lb;
  if (min_len > 0) {
    int c = memcmp(a->data, b->data, (size_t)min_len);
    if (c != 0) return c < 0 ? -1 : 1;
  }
  if (la < lb) return -1;
  if (la > lb) return 1;
  return 0;
}

static int64_t thea_ll_norm_index(int64_t idx, int64_t len, const char *ctx) {
  int64_t pos = idx < 0 ? len + idx : idx;
  if (pos < 0 || pos >= len) thea_ll_abort_cstr(ctx);
  return pos;
}

static int64_t thea_ll_clamp_slice(int64_t idx, int64_t len) {
  int64_t pos = idx < 0 ? len + idx : idx;
  if (pos < 0) return 0;
  if (pos > len) return len;
  return pos;
}

TheaLlvmString *thea_ll_str_index(const TheaLlvmString *s, int64_t idx) {
  if (!s) thea_ll_abort_cstr("string index on null");
  int64_t pos = thea_ll_norm_index(idx, s->length, "string index out of bounds");
  return &thea_ll_ascii_1[(unsigned char)s->data[pos]];
}

TheaLlvmString *thea_ll_str_slice(const TheaLlvmString *s, int32_t has_start, int64_t start,
                                  int32_t has_end, int64_t end) {
  if (!s) thea_ll_abort_cstr("string slice on null");
  int64_t slen = s->length;
  int64_t lo = has_start ? thea_ll_clamp_slice(start, slen) : 0;
  int64_t hi = has_end ? thea_ll_clamp_slice(end, slen) : slen;
  if (hi <= lo) return &thea_ll_empty_str;
  int64_t n = hi - lo;
  if (n == slen) return (TheaLlvmString *)s;
  if (n == 1) return &thea_ll_ascii_1[(unsigned char)s->data[lo]];
  if (hi == slen && s->data && s->data[slen] == '\0') {
    /* Zero-copy suffix slice: immutable string payload already NUL-terminated at s->data[slen]. */
    TheaLlvmString *out = (TheaLlvmString *)thea_ll_alloc_raw(sizeof(TheaLlvmString));
    out->length = n;
    out->data = s->data + lo;
    return out;
  }
  return thea_ll_str_from_bytes(s->data + lo, n);
}

int64_t thea_ll_str_byte_at(const TheaLlvmString *s, int64_t idx) {
  if (!s) thea_ll_abort_cstr("byte_at on null");
  int64_t pos = thea_ll_norm_index(idx, s->length, "byte_at index out of bounds");
  return (int64_t)(unsigned char)s->data[pos];
}

int64_t thea_ll_str_byte_code(const TheaLlvmString *s) {
  if (!s || s->length != 1) thea_ll_abort_cstr("byte_code() needs a one-byte string");
  return (int64_t)(unsigned char)s->data[0];
}

TheaLlvmString *thea_ll_byte_text(int64_t byte) {
  if (byte < 0 || byte > 255) thea_ll_abort_cstr("byte_text() needs a Number from 0 through 255");
  return &thea_ll_ascii_1[(unsigned char)byte];
}

TheaLlvmString *thea_ll_number_text(int64_t n) {
  if ((uint64_t)n < (uint64_t)THEA_LL_SMALL_NUM_MAX) {
#if defined(_MSC_VER) && !defined(__clang__)
    int64_t ready = thea_ll_atomic_load_i64(&thea_ll_small_num_ready);
#else
    int64_t ready = __atomic_load_n((int64_t *)&thea_ll_small_num_ready, __ATOMIC_ACQUIRE);
#endif
    if (ready != 2) {
      thea_ll_init_small_nums();
    }
    return &thea_ll_small_num_str[(uint64_t)n];
  }
  char buf[32];
  char *end = buf + sizeof(buf);
  char *p = end;
  uint64_t u = n < 0 ? ((uint64_t)0 - (uint64_t)n) : (uint64_t)n;
  while (u >= 100u) {
    uint64_t q = u / 100u;
    unsigned rem = (unsigned)(u - q * 100u) * 2u;
    u = q;
    *--p = thea_ll_digit_pairs[rem + 1u];
    *--p = thea_ll_digit_pairs[rem];
  }
  if (u >= 10u) {
    unsigned rem = (unsigned)u * 2u;
    *--p = thea_ll_digit_pairs[rem + 1u];
    *--p = thea_ll_digit_pairs[rem];
  } else {
    *--p = (char)('0' + u);
  }
  if (n < 0) *--p = '-';
  return thea_ll_str_from_bytes(p, (int64_t)(end - p));
}

TheaLlvmString *thea_ll_float_text_f64(double d) {
  char buf[64];
  int len = snprintf(buf, sizeof(buf), "%.17g", d);
  return thea_ll_str_from_bytes(buf, (int64_t)len);
}

TheaLlvmString *thea_ll_float_text_f32(float f) {
  char buf[64];
  int len = snprintf(buf, sizeof(buf), "%.9g", (double)f);
  return thea_ll_str_from_bytes(buf, (int64_t)len);
}

int64_t thea_ll_parse_number(const TheaLlvmString *s) {
  if (!s || s->length == 0) thea_ll_abort_cstr("invalid Int text");
  char *end = NULL;
  errno = 0;
  long long v = strtoll(s->data, &end, 10);
  if (errno != 0 || end != s->data + s->length) {
    thea_ll_abort_cstr("invalid Int text");
  }
  return (int64_t)v;
}

double thea_ll_parse_float(const TheaLlvmString *s) {
  if (!s || s->length == 0) thea_ll_abort_cstr("invalid Float text");
  char *end = NULL;
  double v = strtod(s->data, &end);
  if (end == s->data || end != s->data + s->length) {
    thea_ll_abort_cstr("invalid Float text");
  }
  return v;
}

const char *thea_ll_c_str(const TheaLlvmString *s) {
  if (!s) return "";
  if (s->length > 0 && memchr(s->data, 0, (size_t)s->length) != NULL) {
    thea_ll_abort_cstr("C string argument contains an embedded NUL byte");
  }
  return s->data ? s->data : "";
}

/* ============================================================================
 * Lists (O(1) persistent concat ropes & zero-copy slices, single-alloc TLAB)
 * ============================================================================ */

static TheaLlvmList thea_ll_empty_list = { 0, NULL, NULL, NULL };

TheaLlvmList *thea_ll_list_new(int64_t count) {
  if (count < 0) thea_ll_abort_cstr("negative list length");
  if (count == 0) return &thea_ll_empty_list;
  if (count <= 2048) {
    size_t bytes = sizeof(TheaLlvmList) + (size_t)count * sizeof(uint64_t);
    TheaLlvmList *l = (TheaLlvmList *)thea_ll_alloc_zero(bytes);
    l->length = count;
    l->items = (uint64_t *)(l + 1);
    l->left = NULL;
    l->right = NULL;
    return l;
  }
  TheaLlvmList *l = (TheaLlvmList *)thea_ll_alloc_zero(sizeof(*l));
  if ((size_t)count > SIZE_MAX / sizeof(uint64_t)) thea_ll_abort_cstr("list allocation size overflow");
  l->length = count;
  l->items = (uint64_t *)thea_ll_tlab_alloc_large(16u, (size_t)count * sizeof(uint64_t), THEA_LL_ZERO);
  l->left = NULL;
  l->right = NULL;
  return l;
}

uint64_t *thea_ll_list_data(TheaLlvmList *l) {
  if (!l || l->length <= 0) return NULL;
  if (l->items) return l->items;
  int64_t total = l->length;
  if ((size_t)total > SIZE_MAX / sizeof(uint64_t)) {
    thea_ll_abort_cstr("list allocation size overflow");
  }
  /* Even the dispatching thread may be traversing a shared rope concurrently. */
  int can_cache = !thea_ll_tls_active_pool &&
                  (!thea_ll_tlab.mark_depth || thea_ll_tlab_ptr_in_top_scope(l));
  size_t buf_bytes = (size_t)total * sizeof(uint64_t);
  uint64_t *buf = (uint64_t *)thea_ll_tlab_alloc16(buf_bytes);
  if (!buf) {
    buf = (uint64_t *)thea_ll_tlab_alloc_large(16u, buf_bytes, THEA_LL_RAW);
  }
  TheaLlvmList *inline_stack[64];
  TheaLlvmList **stack = inline_stack;
  size_t cap = 64u;
  size_t sp = 0;
  int heap_stack = 0;
  stack[sp++] = l;
  int64_t pos = 0;
  while (sp > 0) {
    TheaLlvmList *cur = stack[--sp];
    while (cur && cur->length > 0) {
      if (cur->items) {
        if (cur->length == 1) {
          buf[pos++] = cur->items[0];
        } else {
          memcpy(buf + pos, cur->items, (size_t)cur->length * sizeof(uint64_t));
          pos += cur->length;
        }
        break;
      }
      /* Fast inline traversal for right-skewed `[x] + xs` cons spines (zero stack push!). */
      if (cur->left && cur->left->items && cur->left->length == 1) {
        buf[pos++] = cur->left->items[0];
        cur = cur->right;
        continue;
      }
      if (sp + 2u > cap) {
        size_t next_cap = cap * 2u;
        TheaLlvmList **grown;
        if (!heap_stack) {
          grown = (TheaLlvmList **)malloc(next_cap * sizeof(TheaLlvmList *));
          if (!grown) thea_ll_abort_cstr("out of memory");
          memcpy(grown, inline_stack, sp * sizeof(TheaLlvmList *));
          heap_stack = 1;
        } else {
          grown = (TheaLlvmList **)realloc(stack, next_cap * sizeof(TheaLlvmList *));
          if (!grown) thea_ll_abort_cstr("out of memory");
        }
        stack = grown;
        cap = next_cap;
      }
      if (cur->right && cur->right->length > 0) stack[sp++] = cur->right;
      cur = cur->left;
    }
  }
  if (heap_stack) free(stack);
  if (can_cache) {
    l->items = buf;
    l->left = NULL;
    l->right = NULL;
  }
  return buf;
}

/* Private typed storage owns flat slots, even when the input was a rope or
 * a zero-copy slice. Each slot holds bits or a packed reference, as in List.
 * Only replace the reference, never mutate or free the referenced object. */
TheaLlvmList *thea_ll_typed_storage_new(int64_t count, uint64_t initial) {
  if (count < 0) thea_ll_abort_cstr("typed buffer length cannot be negative");
  if ((uint64_t)count > PTRDIFF_MAX / sizeof(uint64_t))
    thea_ll_abort_cstr("typed buffer allocation size overflow");
  if (!count) return (TheaLlvmList *)thea_ll_alloc_zero(sizeof(TheaLlvmList));
  TheaLlvmList *storage = thea_ll_list_new(count);
  if (initial) {
    for (int64_t i = 0; i < count; ++i) storage->items[i] = initial;
  }
  return storage;
}

TheaLlvmList *thea_ll_typed_storage_copy(TheaLlvmList *src) {
  if (!src) thea_ll_abort_cstr("invalid typed buffer source");
  TheaLlvmList *dst = thea_ll_typed_storage_new(src->length, 0);
  if (src->length)
    memcpy(dst->items, thea_ll_list_data(src), (size_t)src->length * sizeof(*dst->items));
  return dst;
}

void thea_ll_typed_storage_write(TheaLlvmList *storage, int64_t index, uint64_t value) {
  if (!storage || index < 0 || index >= storage->length || !storage->items)
    thea_ll_abort_cstr("typed buffer index is out of bounds");
  storage->items[index] = value;
}

void thea_ll_typed_storage_clear(TheaLlvmList *storage) {
  if (!storage || (uint64_t)storage->length > PTRDIFF_MAX / sizeof(uint64_t) ||
      (storage->length && !storage->items))
    thea_ll_abort_cstr("invalid typed buffer storage");
  if (storage->length)
    memset(storage->items, 0, (size_t)storage->length * sizeof(*storage->items));
}

TheaLlvmList *thea_ll_list_compact(TheaLlvmList *l) {
  if (l && l->length > 0 && !l->items) {
    (void)thea_ll_list_data(l);
  }
  return l;
}

uint64_t thea_ll_list_head(const TheaLlvmList *l) {
  if (!l || l->length == 0) thea_ll_abort_cstr("head() needs a non-empty list");
  const TheaLlvmList *cur = l;
  while (!cur->items) {
    if (cur->left && cur->left->length > 0) {
      cur = cur->left;
    } else if (cur->right && cur->right->length > 0) {
      cur = cur->right;
    } else {
      thea_ll_abort_cstr("head() needs a non-empty list");
    }
  }
  return cur->items[0];
}

TheaLlvmList *thea_ll_list_concat(const TheaLlvmList *a, const TheaLlvmList *b) {
  int64_t la = a ? a->length : 0;
  int64_t lb = b ? b->length : 0;
  if (la == 0) return b ? (TheaLlvmList *)b : &thea_ll_empty_list;
  if (lb == 0) return (TheaLlvmList *)a;
  /* Shared subtrees can exceed the signed length limit in just 63 joins. */
  if (la > INT64_MAX - lb) thea_ll_abort_cstr("list length overflow");
  TheaLlvmList *node = (TheaLlvmList *)thea_ll_alloc_raw(sizeof(*node));
  node->length = la + lb;
  node->items = NULL;
  node->left = (TheaLlvmList *)a;
  node->right = (TheaLlvmList *)b;
  return node;
}

TheaLlvmList *thea_ll_list_slice(const TheaLlvmList *l, int32_t has_start, int64_t start,
                                 int32_t has_end, int64_t end) {
  if (!l) thea_ll_abort_cstr("list slice on null");
  int64_t lo = has_start ? thea_ll_clamp_slice(start, l->length) : 0;
  int64_t hi = has_end ? thea_ll_clamp_slice(end, l->length) : l->length;
  if (hi <= lo) return &thea_ll_empty_list;
  if (lo == 0 && hi == l->length) return (TheaLlvmList *)l;
  uint64_t *items = thea_ll_list_data((TheaLlvmList *)l);
  TheaLlvmList *out = (TheaLlvmList *)thea_ll_alloc_raw(sizeof(*out));
  out->length = hi - lo;
  out->items = items + lo;
  out->left = NULL;
  out->right = NULL;
  return out;
}

TheaLlvmList *thea_ll_list_tail(const TheaLlvmList *l) {
  if (!l || l->length == 0) thea_ll_abort_cstr("tail() needs a non-empty list");
  if (l->length == 1) return &thea_ll_empty_list;
  if (!l->items && l->left && l->left->length == 1) {
    return l->right;
  }
  uint64_t *items = thea_ll_list_data((TheaLlvmList *)l);
  TheaLlvmList *out = (TheaLlvmList *)thea_ll_alloc_raw(sizeof(*out));
  out->length = l->length - 1;
  out->items = items + 1;
  out->left = NULL;
  out->right = NULL;
  return out;
}

TheaLlvmList *thea_ll_list_reverse(const TheaLlvmList *l) {
  if (!l || l->length == 0) return thea_ll_list_new(0);
  int64_t n = l->length;
  uint64_t *src = thea_ll_list_data((TheaLlvmList *)l);
  TheaLlvmList *out = thea_ll_list_new(n);
  for (int64_t i = 0; i < n; ++i) {
    out->items[i] = src[n - 1 - i];
  }
  return out;
}

TheaLlvmList *thea_ll_list_push(const TheaLlvmList *l, uint64_t item) {
  TheaLlvmList *one = thea_ll_list_new(1);
  one->items[0] = item;
  return thea_ll_list_concat(l, one);
}

TheaLlvmList *thea_ll_arguments(void) {
  TheaLlvmList *out = thea_ll_list_new((int64_t)thea_ll_argc);
  for (int i = 0; i < thea_ll_argc; ++i) {
    const char *arg = thea_ll_argv[i] ? thea_ll_argv[i] : "";
    TheaLlvmString *s = thea_ll_str_from_bytes(arg, (int64_t)strlen(arg));
    out->items[i] = (uint64_t)(uintptr_t)s;
  }
  return out;
}

/* ============================================================================
 * Packed Typed Arrays
 * ============================================================================ */

int64_t thea_ll_last_array_payload_bytes(void) {
  return thea_ll_last_payload_bytes;
}

int64_t thea_runtime_last_array_payload_bytes(void) {
  return thea_ll_last_payload_bytes;
}

void *thea_ll_array_alloc_zero_data(int64_t length, int32_t elem_size) {
  if (length < 0) thea_ll_abort_cstr("array length cannot be negative");
  if (elem_size <= 0) thea_ll_abort_cstr("invalid array element size");
  if ((size_t)length > SIZE_MAX / (size_t)elem_size) thea_ll_abort_cstr("array allocation size overflow");
  size_t payload = (size_t)length * (size_t)elem_size;
  thea_ll_last_payload_bytes = (int64_t)payload;
  if (payload == 0) return NULL;
  void *data = thea_ll_tlab_alloc64(payload);
  if (!data) {
    data = thea_ll_tlab_alloc_large(64u, payload, THEA_LL_ZERO);
  }
  return data;
}

static TheaLlvmArray *thea_ll_array_storage(int64_t length, int32_t elem_kind, int32_t elem_size, int init) {
  if (length < 0) thea_ll_abort_cstr("array length cannot be negative");
  if (elem_size <= 0) thea_ll_abort_cstr("invalid array element size");
  if ((size_t)length > SIZE_MAX / (size_t)elem_size) thea_ll_abort_cstr("array allocation size overflow");
  size_t payload = (size_t)length * (size_t)elem_size;
  TheaLlvmArray *arr = (TheaLlvmArray *)thea_ll_alloc_zero(sizeof(*arr));
  arr->length = length;
  arr->elem_kind = elem_kind;
  arr->elem_size = elem_size;
  if (payload > 0) {
    void *data = thea_ll_tlab_alloc64(payload);
    if (!data) {
      data = thea_ll_tlab_alloc_large(64u, payload, init);
    }
    arr->data = data;
  } else {
    arr->data = NULL;
  }
  thea_ll_last_payload_bytes = (int64_t)payload;
  return arr;
}

TheaLlvmArray *thea_ll_array_alloc(int64_t length, int32_t elem_kind, int32_t elem_size) {
  return thea_ll_array_storage(length, elem_kind, elem_size, THEA_LL_ZERO);
}

/* Compiler-only entry. The caller must initialize every element before the
 * array escapes or is read. A later ordinary allocation still clears it. */
TheaLlvmArray *thea_ll_array_alloc_overwrite(int64_t length, int32_t elem_kind, int32_t elem_size) {
  return thea_ll_array_storage(length, elem_kind, elem_size, THEA_LL_OVERWRITE);
}

TheaLlvmArray *thea_ll_array_from_list_boxed(const TheaLlvmList *list, int32_t elem_kind, int32_t elem_size) {
  int64_t n = list ? list->length : 0;
  TheaLlvmArray *arr = thea_ll_array_alloc(n, elem_kind, elem_size);
  if (n == 0) return arr;
  const uint64_t *items = thea_ll_list_data((TheaLlvmList *)list);
  unsigned char *dst = (unsigned char *)arr->data;
  for (int64_t i = 0; i < n; ++i) {
    const void *src = (const void *)(uintptr_t)items[i];
    if (src) {
      memcpy(dst + (size_t)i * (size_t)elem_size, src, (size_t)elem_size);
    }
  }
  return arr;
}

TheaLlvmArray *thea_ll_array_from_list(const TheaLlvmList *list, int32_t elem_kind, int32_t elem_size) {
  int64_t n = list ? list->length : 0;
  TheaLlvmArray *arr = thea_ll_array_alloc(n, elem_kind, elem_size);
  if (n == 0) return arr;
  const uint64_t *items = thea_ll_list_data((TheaLlvmList *)list);
  for (int64_t i = 0; i < n; ++i) {
    uint64_t raw = items[i];
    if (elem_size == 1) {
      ((uint8_t *)arr->data)[i] = (uint8_t)raw;
    } else if (elem_size == 2) {
      ((uint16_t *)arr->data)[i] = (uint16_t)raw;
    } else if (elem_size == 4) {
      ((uint32_t *)arr->data)[i] = (uint32_t)raw;
    } else {
      ((uint64_t *)arr->data)[i] = raw;
    }
  }
  return arr;
}

/* Retained for static symbol registration in tools/thea_fast_m6.c and tools/thea_fast_win.c. */
TheaLlvmArray *thea_ll_array_filled_f64(int64_t n, double val) {
  TheaLlvmArray *arr = thea_ll_array_alloc(n, THEA_LL_ELEM_F64, 8);
  double *p = (double *)arr->data;
  for (int64_t i = 0; i < n; ++i) p[i] = val;
  return arr;
}

TheaLlvmArray *thea_ll_array_filled_f32(int64_t n, float val) {
  TheaLlvmArray *arr = thea_ll_array_alloc(n, THEA_LL_ELEM_F32, 4);
  float *p = (float *)arr->data;
  for (int64_t i = 0; i < n; ++i) p[i] = val;
  return arr;
}

TheaLlvmString *thea_ll_byte_string(const TheaLlvmArray *arr) {
  if (!arr || arr->elem_size != 1) thea_ll_abort_cstr("byte_string requires Array[U8]");
  return thea_ll_str_from_bytes((const char *)arr->data, arr->length);
}

int32_t thea_ll_array_eq(const TheaLlvmArray *a, const TheaLlvmArray *b) {
  if (!a || !b) return a == b ? 1 : 0;
  if (a->length != b->length || a->elem_kind != b->elem_kind) return 0;
  if (a->length == 0) return 1;
  if (a->elem_kind == THEA_LL_ELEM_F64) {
    const double *pa = (const double *)a->data;
    const double *pb = (const double *)b->data;
    for (int64_t i = 0; i < a->length; ++i) {
      if (pa[i] != pb[i]) return 0;
    }
    return 1;
  }
  if (a->elem_kind == THEA_LL_ELEM_F32) {
    const float *pa = (const float *)a->data;
    const float *pb = (const float *)b->data;
    for (int64_t i = 0; i < a->length; ++i) {
      if (pa[i] != pb[i]) return 0;
    }
    return 1;
  }
  if (a->elem_kind == THEA_LL_ELEM_F32X4 || a->elem_kind == THEA_LL_ELEM_F32X8) {
    int64_t lanes = a->elem_kind == THEA_LL_ELEM_F32X4 ? 4 : 8;
    const float *pa = (const float *)a->data;
    const float *pb = (const float *)b->data;
    int64_t total = a->length * lanes;
    for (int64_t i = 0; i < total; ++i) {
      if (pa[i] != pb[i]) return 0;
    }
    return 1;
  }
  if (a->elem_kind == THEA_LL_ELEM_F64X4) {
    const double *pa = (const double *)a->data;
    const double *pb = (const double *)b->data;
    int64_t total = a->length * 4;
    for (int64_t i = 0; i < total; ++i) {
      if (pa[i] != pb[i]) return 0;
    }
    return 1;
  }
  if (a == b) return 1;
  return memcmp(a->data, b->data, (size_t)a->length * (size_t)a->elem_size) == 0 ? 1 : 0;
}

#if defined(__aarch64__)
static void thea_ll_matmul_f64_neon(const double * __restrict pa, int64_t rows, int64_t inner,
                                    const double * __restrict pb, int64_t cols,
                                    double * __restrict pc) {
  memset(pc, 0, (size_t)rows * (size_t)cols * sizeof(double));
  const int64_t k_block = 64;
  for (int64_t kb = 0; kb < inner; kb += k_block) {
    int64_t k_end = kb + k_block;
    if (k_end > inner) k_end = inner;
    int64_t r = 0;
    for (; r + 4 <= rows; r += 4) {
      const double *a0 = pa + (r + 0) * inner;
      const double *a1 = pa + (r + 1) * inner;
      const double *a2 = pa + (r + 2) * inner;
      const double *a3 = pa + (r + 3) * inner;
      double *c0 = pc + (r + 0) * cols;
      double *c1 = pc + (r + 1) * cols;
      double *c2 = pc + (r + 2) * cols;
      double *c3 = pc + (r + 3) * cols;
      int64_t c = 0;
      for (; c + 8 <= cols; c += 8) {
        float64x2_t r00 = vld1q_f64(c0 + c + 0), r01 = vld1q_f64(c0 + c + 2);
        float64x2_t r02 = vld1q_f64(c0 + c + 4), r03 = vld1q_f64(c0 + c + 6);
        float64x2_t r10 = vld1q_f64(c1 + c + 0), r11 = vld1q_f64(c1 + c + 2);
        float64x2_t r12 = vld1q_f64(c1 + c + 4), r13 = vld1q_f64(c1 + c + 6);
        float64x2_t r20 = vld1q_f64(c2 + c + 0), r21 = vld1q_f64(c2 + c + 2);
        float64x2_t r22 = vld1q_f64(c2 + c + 4), r23 = vld1q_f64(c2 + c + 6);
        float64x2_t r30 = vld1q_f64(c3 + c + 0), r31 = vld1q_f64(c3 + c + 2);
        float64x2_t r32 = vld1q_f64(c3 + c + 4), r33 = vld1q_f64(c3 + c + 6);
        for (int64_t k = kb; k < k_end; ++k) {
          const double *bk = pb + k * cols + c;
          float64x2_t b0 = vld1q_f64(bk + 0), b1 = vld1q_f64(bk + 2);
          float64x2_t b2 = vld1q_f64(bk + 4), b3 = vld1q_f64(bk + 6);
          float64x2_t v0 = vdupq_n_f64(a0[k]);
          r00 = vfmaq_f64(r00, v0, b0); r01 = vfmaq_f64(r01, v0, b1);
          r02 = vfmaq_f64(r02, v0, b2); r03 = vfmaq_f64(r03, v0, b3);
          float64x2_t v1 = vdupq_n_f64(a1[k]);
          r10 = vfmaq_f64(r10, v1, b0); r11 = vfmaq_f64(r11, v1, b1);
          r12 = vfmaq_f64(r12, v1, b2); r13 = vfmaq_f64(r13, v1, b3);
          float64x2_t v2 = vdupq_n_f64(a2[k]);
          r20 = vfmaq_f64(r20, v2, b0); r21 = vfmaq_f64(r21, v2, b1);
          r22 = vfmaq_f64(r22, v2, b2); r23 = vfmaq_f64(r23, v2, b3);
          float64x2_t v3 = vdupq_n_f64(a3[k]);
          r30 = vfmaq_f64(r30, v3, b0); r31 = vfmaq_f64(r31, v3, b1);
          r32 = vfmaq_f64(r32, v3, b2); r33 = vfmaq_f64(r33, v3, b3);
        }
        vst1q_f64(c0 + c + 0, r00); vst1q_f64(c0 + c + 2, r01);
        vst1q_f64(c0 + c + 4, r02); vst1q_f64(c0 + c + 6, r03);
        vst1q_f64(c1 + c + 0, r10); vst1q_f64(c1 + c + 2, r11);
        vst1q_f64(c1 + c + 4, r12); vst1q_f64(c1 + c + 6, r13);
        vst1q_f64(c2 + c + 0, r20); vst1q_f64(c2 + c + 2, r21);
        vst1q_f64(c2 + c + 4, r22); vst1q_f64(c2 + c + 6, r23);
        vst1q_f64(c3 + c + 0, r30); vst1q_f64(c3 + c + 2, r31);
        vst1q_f64(c3 + c + 4, r32); vst1q_f64(c3 + c + 6, r33);
      }
      for (; c + 4 <= cols; c += 4) {
        float64x2_t r00 = vld1q_f64(c0 + c + 0), r01 = vld1q_f64(c0 + c + 2);
        float64x2_t r10 = vld1q_f64(c1 + c + 0), r11 = vld1q_f64(c1 + c + 2);
        float64x2_t r20 = vld1q_f64(c2 + c + 0), r21 = vld1q_f64(c2 + c + 2);
        float64x2_t r30 = vld1q_f64(c3 + c + 0), r31 = vld1q_f64(c3 + c + 2);
        for (int64_t k = kb; k < k_end; ++k) {
          const double *bk = pb + k * cols + c;
          float64x2_t b0 = vld1q_f64(bk + 0), b1 = vld1q_f64(bk + 2);
          float64x2_t v0 = vdupq_n_f64(a0[k]);
          r00 = vfmaq_f64(r00, v0, b0); r01 = vfmaq_f64(r01, v0, b1);
          float64x2_t v1 = vdupq_n_f64(a1[k]);
          r10 = vfmaq_f64(r10, v1, b0); r11 = vfmaq_f64(r11, v1, b1);
          float64x2_t v2 = vdupq_n_f64(a2[k]);
          r20 = vfmaq_f64(r20, v2, b0); r21 = vfmaq_f64(r21, v2, b1);
          float64x2_t v3 = vdupq_n_f64(a3[k]);
          r30 = vfmaq_f64(r30, v3, b0); r31 = vfmaq_f64(r31, v3, b1);
        }
        vst1q_f64(c0 + c + 0, r00); vst1q_f64(c0 + c + 2, r01);
        vst1q_f64(c1 + c + 0, r10); vst1q_f64(c1 + c + 2, r11);
        vst1q_f64(c2 + c + 0, r20); vst1q_f64(c2 + c + 2, r21);
        vst1q_f64(c3 + c + 0, r30); vst1q_f64(c3 + c + 2, r31);
      }
      for (; c < cols; ++c) {
        double s0 = c0[c], s1 = c1[c], s2 = c2[c], s3 = c3[c];
        for (int64_t k = kb; k < k_end; ++k) {
          double bk = pb[k * cols + c];
          s0 = fma(a0[k], bk, s0);
          s1 = fma(a1[k], bk, s1);
          s2 = fma(a2[k], bk, s2);
          s3 = fma(a3[k], bk, s3);
        }
        c0[c] = s0; c1[c] = s1; c2[c] = s2; c3[c] = s3;
      }
    }
    for (; r < rows; ++r) {
      const double *arow = pa + r * inner;
      double *crow = pc + r * cols;
      int64_t c = 0;
      for (; c + 8 <= cols; c += 8) {
        float64x2_t r0 = vld1q_f64(crow + c + 0), r1 = vld1q_f64(crow + c + 2);
        float64x2_t r2 = vld1q_f64(crow + c + 4), r3 = vld1q_f64(crow + c + 6);
        for (int64_t k = kb; k < k_end; ++k) {
          const double *bk = pb + k * cols + c;
          float64x2_t av = vdupq_n_f64(arow[k]);
          r0 = vfmaq_f64(r0, av, vld1q_f64(bk + 0));
          r1 = vfmaq_f64(r1, av, vld1q_f64(bk + 2));
          r2 = vfmaq_f64(r2, av, vld1q_f64(bk + 4));
          r3 = vfmaq_f64(r3, av, vld1q_f64(bk + 6));
        }
        vst1q_f64(crow + c + 0, r0); vst1q_f64(crow + c + 2, r1);
        vst1q_f64(crow + c + 4, r2); vst1q_f64(crow + c + 6, r3);
      }
      for (; c + 2 <= cols; c += 2) {
        float64x2_t r0 = vld1q_f64(crow + c);
        for (int64_t k = kb; k < k_end; ++k) {
          r0 = vfmaq_f64(r0, vdupq_n_f64(arow[k]), vld1q_f64(pb + k * cols + c));
        }
        vst1q_f64(crow + c, r0);
      }
      for (; c < cols; ++c) {
        double s = crow[c];
        for (int64_t k = kb; k < k_end; ++k) {
          s = fma(arow[k], pb[k * cols + c], s);
        }
        crow[c] = s;
      }
    }
  }
}
#endif

#if defined(__AVX2__)
/* Strict IEEE-754 0-ULP default (_mm256_mul_pd + _mm256_add_pd in exact
 * left-to-right k order) with opt-in FMA fast path (-DTHEA_MATMUL_FMA -mfma).
 * Uses L1D-resident 16 KiB packed B micro-panels (KC=256, 8 cols) + register-
 * blocked 6x8 & 4x8 AVX2 micro-kernels (zero malloc, zero 4 KiB aliasing). */
#if defined(THEA_MATMUL_FMA) && defined(__FMA__)
#define THEA_AVX2_MAC_PD(acc, va, vb) _mm256_fmadd_pd((va), (vb), (acc))
#define THEA_SCALAR_MAC_F64(acc, a, b) fma((a), (b), (acc))
#else
#define THEA_AVX2_MAC_PD(acc, va, vb) _mm256_add_pd((acc), _mm256_mul_pd((va), (vb)))
#define THEA_SCALAR_MAC_F64(acc, a, b) ((acc) + (a) * (b))
#endif

#define THEA_AVX2_4X8_STEP(bp, a0k, a1k, a2k, a3k) do { \
  __m256d _b0 = _mm256_load_pd((bp) + 0); \
  __m256d _b1 = _mm256_load_pd((bp) + 4); \
  __m256d _v0 = _mm256_broadcast_sd((a0k)); \
  r00 = THEA_AVX2_MAC_PD(r00, _v0, _b0); r01 = THEA_AVX2_MAC_PD(r01, _v0, _b1); \
  __m256d _v1 = _mm256_broadcast_sd((a1k)); \
  r10 = THEA_AVX2_MAC_PD(r10, _v1, _b0); r11 = THEA_AVX2_MAC_PD(r11, _v1, _b1); \
  __m256d _v2 = _mm256_broadcast_sd((a2k)); \
  r20 = THEA_AVX2_MAC_PD(r20, _v2, _b0); r21 = THEA_AVX2_MAC_PD(r21, _v2, _b1); \
  __m256d _v3 = _mm256_broadcast_sd((a3k)); \
  r30 = THEA_AVX2_MAC_PD(r30, _v3, _b0); r31 = THEA_AVX2_MAC_PD(r31, _v3, _b1); \
} while (0)

#define THEA_AVX2_6X8_STEP(bp, a0k, a1k, a2k, a3k, a4k, a5k) do { \
  __m256d _b0 = _mm256_load_pd((bp) + 0); \
  __m256d _b1 = _mm256_load_pd((bp) + 4); \
  __m256d _v0 = _mm256_broadcast_sd((a0k)); \
  r00 = THEA_AVX2_MAC_PD(r00, _v0, _b0); r01 = THEA_AVX2_MAC_PD(r01, _v0, _b1); \
  __m256d _v1 = _mm256_broadcast_sd((a1k)); \
  r10 = THEA_AVX2_MAC_PD(r10, _v1, _b0); r11 = THEA_AVX2_MAC_PD(r11, _v1, _b1); \
  __m256d _v2 = _mm256_broadcast_sd((a2k)); \
  r20 = THEA_AVX2_MAC_PD(r20, _v2, _b0); r21 = THEA_AVX2_MAC_PD(r21, _v2, _b1); \
  __m256d _v3 = _mm256_broadcast_sd((a3k)); \
  r30 = THEA_AVX2_MAC_PD(r30, _v3, _b0); r31 = THEA_AVX2_MAC_PD(r31, _v3, _b1); \
  __m256d _v4 = _mm256_broadcast_sd((a4k)); \
  r40 = THEA_AVX2_MAC_PD(r40, _v4, _b0); r41 = THEA_AVX2_MAC_PD(r41, _v4, _b1); \
  __m256d _v5 = _mm256_broadcast_sd((a5k)); \
  r50 = THEA_AVX2_MAC_PD(r50, _v5, _b0); r51 = THEA_AVX2_MAC_PD(r51, _v5, _b1); \
} while (0)

static void thea_ll_matmul_f64_avx2(const double * __restrict pa, int64_t rows, int64_t inner,
                                    const double * __restrict pb, int64_t cols,
                                    double * __restrict pc) {
  enum { KC = 256 };
  _Alignas(32) double bp_buf[KC * 8];

  for (int64_t kb = 0; kb < inner; kb += KC) {
    int64_t klen = inner - kb;
    if (klen > KC) klen = KC;
    int first_k = (kb == 0);

    int64_t c = 0;
    for (; c + 8 <= cols; c += 8) {
      /* Pack one 8-column x klen micro-panel of B into 16 KiB L1D-hot buffer */
      const double *bsrc = pb + kb * cols + c;
      for (int64_t k = 0; k < klen; ++k) {
        _mm256_store_pd(bp_buf + k * 8 + 0, _mm256_loadu_pd(bsrc + k * cols + 0));
        _mm256_store_pd(bp_buf + k * 8 + 4, _mm256_loadu_pd(bsrc + k * cols + 4));
      }

      int64_t r = 0;
      for (; r + 6 <= rows; r += 6) {
        const double *a0 = pa + (r + 0) * inner + kb;
        const double *a1 = pa + (r + 1) * inner + kb;
        const double *a2 = pa + (r + 2) * inner + kb;
        const double *a3 = pa + (r + 3) * inner + kb;
        const double *a4 = pa + (r + 4) * inner + kb;
        const double *a5 = pa + (r + 5) * inner + kb;
        double *c0 = pc + (r + 0) * cols + c;
        double *c1 = pc + (r + 1) * cols + c;
        double *c2 = pc + (r + 2) * cols + c;
        double *c3 = pc + (r + 3) * cols + c;
        double *c4 = pc + (r + 4) * cols + c;
        double *c5 = pc + (r + 5) * cols + c;
        __m256d r00, r01, r10, r11, r20, r21, r30, r31, r40, r41, r50, r51;
        if (first_k) {
          r00 = _mm256_setzero_pd(); r01 = _mm256_setzero_pd();
          r10 = _mm256_setzero_pd(); r11 = _mm256_setzero_pd();
          r20 = _mm256_setzero_pd(); r21 = _mm256_setzero_pd();
          r30 = _mm256_setzero_pd(); r31 = _mm256_setzero_pd();
          r40 = _mm256_setzero_pd(); r41 = _mm256_setzero_pd();
          r50 = _mm256_setzero_pd(); r51 = _mm256_setzero_pd();
        } else {
          r00 = _mm256_loadu_pd(c0 + 0); r01 = _mm256_loadu_pd(c0 + 4);
          r10 = _mm256_loadu_pd(c1 + 0); r11 = _mm256_loadu_pd(c1 + 4);
          r20 = _mm256_loadu_pd(c2 + 0); r21 = _mm256_loadu_pd(c2 + 4);
          r30 = _mm256_loadu_pd(c3 + 0); r31 = _mm256_loadu_pd(c3 + 4);
          r40 = _mm256_loadu_pd(c4 + 0); r41 = _mm256_loadu_pd(c4 + 4);
          r50 = _mm256_loadu_pd(c5 + 0); r51 = _mm256_loadu_pd(c5 + 4);
        }
        const double *bp = bp_buf;
        int64_t k = 0;
        for (; k + 2 <= klen; k += 2, bp += 16) {
          THEA_AVX2_6X8_STEP(bp + 0, a0 + k + 0, a1 + k + 0, a2 + k + 0, a3 + k + 0, a4 + k + 0, a5 + k + 0);
          THEA_AVX2_6X8_STEP(bp + 8, a0 + k + 1, a1 + k + 1, a2 + k + 1, a3 + k + 1, a4 + k + 1, a5 + k + 1);
        }
        for (; k < klen; ++k, bp += 8) {
          THEA_AVX2_6X8_STEP(bp, a0 + k, a1 + k, a2 + k, a3 + k, a4 + k, a5 + k);
        }
        _mm256_storeu_pd(c0 + 0, r00); _mm256_storeu_pd(c0 + 4, r01);
        _mm256_storeu_pd(c1 + 0, r10); _mm256_storeu_pd(c1 + 4, r11);
        _mm256_storeu_pd(c2 + 0, r20); _mm256_storeu_pd(c2 + 4, r21);
        _mm256_storeu_pd(c3 + 0, r30); _mm256_storeu_pd(c3 + 4, r31);
        _mm256_storeu_pd(c4 + 0, r40); _mm256_storeu_pd(c4 + 4, r41);
        _mm256_storeu_pd(c5 + 0, r50); _mm256_storeu_pd(c5 + 4, r51);
      }
      for (; r + 4 <= rows; r += 4) {
        const double *a0 = pa + (r + 0) * inner + kb;
        const double *a1 = pa + (r + 1) * inner + kb;
        const double *a2 = pa + (r + 2) * inner + kb;
        const double *a3 = pa + (r + 3) * inner + kb;
        double *c0 = pc + (r + 0) * cols + c;
        double *c1 = pc + (r + 1) * cols + c;
        double *c2 = pc + (r + 2) * cols + c;
        double *c3 = pc + (r + 3) * cols + c;
        __m256d r00, r01, r10, r11, r20, r21, r30, r31;
        if (first_k) {
          r00 = _mm256_setzero_pd(); r01 = _mm256_setzero_pd();
          r10 = _mm256_setzero_pd(); r11 = _mm256_setzero_pd();
          r20 = _mm256_setzero_pd(); r21 = _mm256_setzero_pd();
          r30 = _mm256_setzero_pd(); r31 = _mm256_setzero_pd();
        } else {
          r00 = _mm256_loadu_pd(c0 + 0); r01 = _mm256_loadu_pd(c0 + 4);
          r10 = _mm256_loadu_pd(c1 + 0); r11 = _mm256_loadu_pd(c1 + 4);
          r20 = _mm256_loadu_pd(c2 + 0); r21 = _mm256_loadu_pd(c2 + 4);
          r30 = _mm256_loadu_pd(c3 + 0); r31 = _mm256_loadu_pd(c3 + 4);
        }
        const double *bp = bp_buf;
        int64_t k = 0;
        for (; k + 2 <= klen; k += 2, bp += 16) {
          THEA_AVX2_4X8_STEP(bp + 0, a0 + k + 0, a1 + k + 0, a2 + k + 0, a3 + k + 0);
          THEA_AVX2_4X8_STEP(bp + 8, a0 + k + 1, a1 + k + 1, a2 + k + 1, a3 + k + 1);
        }
        for (; k < klen; ++k, bp += 8) {
          THEA_AVX2_4X8_STEP(bp, a0 + k, a1 + k, a2 + k, a3 + k);
        }
        _mm256_storeu_pd(c0 + 0, r00); _mm256_storeu_pd(c0 + 4, r01);
        _mm256_storeu_pd(c1 + 0, r10); _mm256_storeu_pd(c1 + 4, r11);
        _mm256_storeu_pd(c2 + 0, r20); _mm256_storeu_pd(c2 + 4, r21);
        _mm256_storeu_pd(c3 + 0, r30); _mm256_storeu_pd(c3 + 4, r31);
      }
      for (; r < rows; ++r) {
        const double *arow = pa + r * inner + kb;
        double *crow = pc + r * cols + c;
        __m256d r0 = first_k ? _mm256_setzero_pd() : _mm256_loadu_pd(crow + 0);
        __m256d r1 = first_k ? _mm256_setzero_pd() : _mm256_loadu_pd(crow + 4);
        const double *bp = bp_buf;
        for (int64_t k = 0; k < klen; ++k, bp += 8) {
          __m256d av = _mm256_broadcast_sd(arow + k);
          r0 = THEA_AVX2_MAC_PD(r0, av, _mm256_load_pd(bp + 0));
          r1 = THEA_AVX2_MAC_PD(r1, av, _mm256_load_pd(bp + 4));
        }
        _mm256_storeu_pd(crow + 0, r0);
        _mm256_storeu_pd(crow + 4, r1);
      }
    }

    /* Irregular column cleanup tail (0..7 remaining columns) */
    if (c + 4 <= cols) {
      int64_t r = 0;
      for (; r + 4 <= rows; r += 4) {
        const double *a0 = pa + (r + 0) * inner + kb;
        const double *a1 = pa + (r + 1) * inner + kb;
        const double *a2 = pa + (r + 2) * inner + kb;
        const double *a3 = pa + (r + 3) * inner + kb;
        double *c0 = pc + (r + 0) * cols + c;
        double *c1 = pc + (r + 1) * cols + c;
        double *c2 = pc + (r + 2) * cols + c;
        double *c3 = pc + (r + 3) * cols + c;
        __m256d r0 = first_k ? _mm256_setzero_pd() : _mm256_loadu_pd(c0);
        __m256d r1 = first_k ? _mm256_setzero_pd() : _mm256_loadu_pd(c1);
        __m256d r2 = first_k ? _mm256_setzero_pd() : _mm256_loadu_pd(c2);
        __m256d r3 = first_k ? _mm256_setzero_pd() : _mm256_loadu_pd(c3);
        for (int64_t k = 0; k < klen; ++k) {
          __m256d bv = _mm256_loadu_pd(pb + (kb + k) * cols + c);
          r0 = THEA_AVX2_MAC_PD(r0, _mm256_broadcast_sd(a0 + k), bv);
          r1 = THEA_AVX2_MAC_PD(r1, _mm256_broadcast_sd(a1 + k), bv);
          r2 = THEA_AVX2_MAC_PD(r2, _mm256_broadcast_sd(a2 + k), bv);
          r3 = THEA_AVX2_MAC_PD(r3, _mm256_broadcast_sd(a3 + k), bv);
        }
        _mm256_storeu_pd(c0, r0); _mm256_storeu_pd(c1, r1);
        _mm256_storeu_pd(c2, r2); _mm256_storeu_pd(c3, r3);
      }
      for (; r < rows; ++r) {
        const double *arow = pa + r * inner + kb;
        double *crow = pc + r * cols + c;
        __m256d rv = first_k ? _mm256_setzero_pd() : _mm256_loadu_pd(crow);
        for (int64_t k = 0; k < klen; ++k) {
          rv = THEA_AVX2_MAC_PD(rv, _mm256_broadcast_sd(arow + k),
                                _mm256_loadu_pd(pb + (kb + k) * cols + c));
        }
        _mm256_storeu_pd(crow, rv);
      }
      c += 4;
    }
    for (; c < cols; ++c) {
      int64_t r = 0;
      for (; r + 4 <= rows; r += 4) {
        const double *a0 = pa + (r + 0) * inner + kb;
        const double *a1 = pa + (r + 1) * inner + kb;
        const double *a2 = pa + (r + 2) * inner + kb;
        const double *a3 = pa + (r + 3) * inner + kb;
        double s0 = first_k ? 0.0 : pc[(r + 0) * cols + c];
        double s1 = first_k ? 0.0 : pc[(r + 1) * cols + c];
        double s2 = first_k ? 0.0 : pc[(r + 2) * cols + c];
        double s3 = first_k ? 0.0 : pc[(r + 3) * cols + c];
        for (int64_t k = 0; k < klen; ++k) {
          double bv = pb[(kb + k) * cols + c];
          s0 = THEA_SCALAR_MAC_F64(s0, a0[k], bv);
          s1 = THEA_SCALAR_MAC_F64(s1, a1[k], bv);
          s2 = THEA_SCALAR_MAC_F64(s2, a2[k], bv);
          s3 = THEA_SCALAR_MAC_F64(s3, a3[k], bv);
        }
        pc[(r + 0) * cols + c] = s0;
        pc[(r + 1) * cols + c] = s1;
        pc[(r + 2) * cols + c] = s2;
        pc[(r + 3) * cols + c] = s3;
      }
      for (; r < rows; ++r) {
        const double *arow = pa + r * inner + kb;
        double s = first_k ? 0.0 : pc[r * cols + c];
        for (int64_t k = 0; k < klen; ++k) {
          s = THEA_SCALAR_MAC_F64(s, arow[k], pb[(kb + k) * cols + c]);
        }
        pc[r * cols + c] = s;
      }
    }
  }
}

#undef THEA_AVX2_6X8_STEP
#undef THEA_AVX2_4X8_STEP
#undef THEA_AVX2_MAC_PD
#undef THEA_SCALAR_MAC_F64
#endif

#if defined(__APPLE__) && defined(__aarch64__)
/* The LP64 CBLAS ABI uses 32-bit dimensions. Resolve Accelerate's BLAS
 * component once, only for matrix workloads. Keep the handle alive for
 * subsequent calls, including those from JIT code and worker threads. */
typedef void (*TheaLlvmDgemm)(int, int, int, int, int, int, double,
                              const double *, int, const double *, int, double, double *, int);
static pthread_once_t thea_ll_blas_once = PTHREAD_ONCE_INIT;
static TheaLlvmDgemm thea_ll_dgemm;

static void thea_ll_init_blas(void) {
  void *lib = dlopen("/usr/lib/libblas.dylib", RTLD_LAZY | RTLD_LOCAL);
  if (!lib) return;
  thea_ll_dgemm = (TheaLlvmDgemm)dlsym(lib, "cblas_dgemm");
  if (!thea_ll_dgemm) dlclose(lib);
}

static int thea_ll_try_dgemm(const double *a, int64_t m, int64_t k,
                             const double *b, int64_t n, double *c) {
  /* Keep small products on NEON. The caller has checked m*n. Divide the
   * threshold by k rather than overflowing a three-dimensional product. */
  const int64_t min_macs = 128 * 1024;
  if (m < 8 || n < 8 || k < 8 || m > INT32_MAX || n > INT32_MAX || k > INT32_MAX ||
      m * n <= (min_macs - 1) / k) return 0;
  pthread_once(&thea_ll_blas_once, thea_ll_init_blas);
  if (!thea_ll_dgemm) return 0;
  enum { RowMajor = 101, NoTrans = 111 };
  thea_ll_dgemm(RowMajor, NoTrans, NoTrans, (int)m, (int)n, (int)k,
                1.0, a, (int)k, b, (int)n, 0.0, c, (int)n);
  return 1;
}
#endif

TheaLlvmArray *thea_ll_array_matmul(const TheaLlvmArray *a, int64_t rows, int64_t inner,
                                    const TheaLlvmArray *b, int64_t cols) {
  if (!a || !b || rows < 0 || inner < 0 || cols < 0 ||
      (inner > 0 && (rows > INT64_MAX / inner || cols > INT64_MAX / inner)) ||
      a->length != rows * inner || b->length != inner * cols) {
    thea_ll_abort_cstr("array_matmul dimension mismatch");
  }
  if (cols > 0 && (uint64_t)rows > (uint64_t)INT64_MAX / (uint64_t)cols) {
    thea_ll_abort_cstr("array allocation size overflow");
  }
#if defined(__AVX2__) || defined(__aarch64__)
  /* The native kernels fully define C (NEON clears it, DGEMM uses beta=0).
   * Avoid zero-filling a second time. Empty reductions still return zeros. */
  if (rows == 0 || cols == 0 || inner == 0) {
    return thea_ll_array_alloc(rows * cols, THEA_LL_ELEM_F64, 8);
  }
  int64_t out_len = rows * cols;
  if ((size_t)out_len > SIZE_MAX / 8u) {
    thea_ll_abort_cstr("array allocation size overflow");
  }
  size_t out_bytes = (size_t)out_len * 8u;
  TheaLlvmArray *out = (TheaLlvmArray *)thea_ll_alloc_zero(sizeof(*out));
  out->length = out_len;
  out->elem_kind = THEA_LL_ELEM_F64;
  out->elem_size = 8;
  void *out_data = thea_ll_tlab_alloc64(out_bytes);
  if (!out_data) {
    out_data = thea_ll_tlab_alloc_large(64u, out_bytes, THEA_LL_RAW);
  }
  out->data = out_data;
  thea_ll_last_payload_bytes = (int64_t)out_bytes;
#else
  TheaLlvmArray *out = thea_ll_array_alloc(rows * cols, THEA_LL_ELEM_F64, 8);
  if (rows == 0 || cols == 0 || inner == 0) return out;
#endif
  const double *pa = (const double *)a->data;
  const double *pb = (const double *)b->data;
  double *pc = (double *)out->data;
#if defined(__APPLE__) && defined(__aarch64__)
  if (thea_ll_try_dgemm(pa, rows, inner, pb, cols, pc)) return out;
#endif
#if defined(__aarch64__)
  thea_ll_matmul_f64_neon(pa, rows, inner, pb, cols, pc);
#elif defined(__AVX2__)
  thea_ll_matmul_f64_avx2(pa, rows, inner, pb, cols, pc);
#else
  /* Transpose B into row-major B^T and compute 4x4 register-blocked tiles while
   * strictly preserving exact k = 0..inner-1 IEEE-754 summation order (0-ULP). */
  double bt_stack[4096];
  size_t bt_count = (size_t)cols * (size_t)inner;
  double *bt = (bt_count <= 4096u) ? bt_stack : (double *)malloc(bt_count * sizeof(double));
  if (!bt) thea_ll_abort_cstr("array_matmul out of memory");
  for (int64_t k = 0; k < inner; ++k) {
    const double *brow = pb + k * cols;
    for (int64_t c = 0; c < cols; ++c) {
      bt[c * inner + k] = brow[c];
    }
  }
  int64_t r = 0;
  for (; r + 3 < rows; r += 4) {
    const double *a0 = pa + (r + 0) * inner;
    const double *a1 = pa + (r + 1) * inner;
    const double *a2 = pa + (r + 2) * inner;
    const double *a3 = pa + (r + 3) * inner;
    double *c0 = pc + (r + 0) * cols;
    double *c1 = pc + (r + 1) * cols;
    double *c2 = pc + (r + 2) * cols;
    double *c3 = pc + (r + 3) * cols;
    int64_t c = 0;
    for (; c + 3 < cols; c += 4) {
      const double *b0 = bt + (c + 0) * inner;
      const double *b1 = bt + (c + 1) * inner;
      const double *b2 = bt + (c + 2) * inner;
      const double *b3 = bt + (c + 3) * inner;
      double s00 = 0.0, s01 = 0.0, s02 = 0.0, s03 = 0.0;
      double s10 = 0.0, s11 = 0.0, s12 = 0.0, s13 = 0.0;
      double s20 = 0.0, s21 = 0.0, s22 = 0.0, s23 = 0.0;
      double s30 = 0.0, s31 = 0.0, s32 = 0.0, s33 = 0.0;
      for (int64_t k = 0; k < inner; ++k) {
        double av0 = a0[k], av1 = a1[k], av2 = a2[k], av3 = a3[k];
        double bv0 = b0[k], bv1 = b1[k], bv2 = b2[k], bv3 = b3[k];
        s00 += av0 * bv0; s01 += av0 * bv1; s02 += av0 * bv2; s03 += av0 * bv3;
        s10 += av1 * bv0; s11 += av1 * bv1; s12 += av1 * bv2; s13 += av1 * bv3;
        s20 += av2 * bv0; s21 += av2 * bv1; s22 += av2 * bv2; s23 += av2 * bv3;
        s30 += av3 * bv0; s31 += av3 * bv1; s32 += av3 * bv2; s33 += av3 * bv3;
      }
      c0[c + 0] = s00; c0[c + 1] = s01; c0[c + 2] = s02; c0[c + 3] = s03;
      c1[c + 0] = s10; c1[c + 1] = s11; c1[c + 2] = s12; c1[c + 3] = s13;
      c2[c + 0] = s20; c2[c + 1] = s21; c2[c + 2] = s22; c2[c + 3] = s23;
      c3[c + 0] = s30; c3[c + 1] = s31; c3[c + 2] = s32; c3[c + 3] = s33;
    }
    for (; c < cols; ++c) {
      const double *b0 = bt + c * inner;
      double s0 = 0.0, s1 = 0.0, s2 = 0.0, s3 = 0.0;
      for (int64_t k = 0; k < inner; ++k) {
        double bv = b0[k];
        s0 += a0[k] * bv; s1 += a1[k] * bv; s2 += a2[k] * bv; s3 += a3[k] * bv;
      }
      c0[c] = s0; c1[c] = s1; c2[c] = s2; c3[c] = s3;
    }
  }
  for (; r < rows; ++r) {
    const double *arow = pa + r * inner;
    double *crow = pc + r * cols;
    for (int64_t c = 0; c < cols; ++c) {
      const double *btrow = bt + c * inner;
      double acc = 0.0;
      for (int64_t k = 0; k < inner; ++k) {
        acc += arow[k] * btrow[k];
      }
      crow[c] = acc;
    }
  }
  if (bt != bt_stack) free(bt);
#endif
  return out;
}

/* Keep Accelerate's LP64 dimension and exact length contract on every LLVM
 * target. Traverse K in order, tiling B and C for contiguous inner updates.
 * Unlike the fast NEON array_matmul path this does not require fused MACs. */
#if defined(__GNUC__) && !defined(__clang__)
__attribute__((optimize("fp-contract=off")))
#endif
TheaLlvmArray *thea_ll_host_accelerate_matmul(const TheaLlvmArray *left, int64_t rows,
                                            int64_t inner, const TheaLlvmArray *right, int64_t cols) {
#if defined(__clang__)
#pragma clang fp contract(off)
#endif
  if ((uint64_t)rows > INT32_MAX || (uint64_t)inner > INT32_MAX || (uint64_t)cols > INT32_MAX)
    thea_ll_abort_cstr("accelerate.matmul dimensions must be in 0..2147483647");
  /* Each product of two checked dimensions fits in int64_t. */
  if (!left || left->length != rows * inner)
    thea_ll_abort_cstr("accelerate.matmul left length does not match rows * inner");
  if (!right || right->length != inner * cols)
    thea_ll_abort_cstr("accelerate.matmul right length does not match inner * columns");
  if (left->elem_kind != THEA_LL_ELEM_F64 || right->elem_kind != THEA_LL_ELEM_F64 ||
      left->elem_size != sizeof(double) || right->elem_size != sizeof(double) ||
      (left->length && !left->data) || (right->length && !right->data) ||
      (uint64_t)left->length > PTRDIFF_MAX / sizeof(double) ||
      (uint64_t)right->length > PTRDIFF_MAX / sizeof(double))
    thea_ll_abort_cstr("accelerate.matmul requires packed Float arrays");
  if ((uint64_t)(rows * cols) > PTRDIFF_MAX / sizeof(double))
    thea_ll_abort_cstr("accelerate.matmul result is too large");
  TheaLlvmArray *out = thea_ll_array_alloc(rows * cols, THEA_LL_ELEM_F64, sizeof(double));
  if (!rows || !cols || !inner) return out;
  const double *a = left->data, *b = right->data;
  double *c = out->data;
  enum { TILE = 32 };
  for (int64_t ib = 0; ib < rows; ib += TILE) {
    int64_t imax = ib + TILE < rows ? ib + TILE : rows;
    for (int64_t kb = 0; kb < inner; kb += TILE) {
      int64_t kmax = kb + TILE < inner ? kb + TILE : inner;
      for (int64_t jb = 0; jb < cols; jb += TILE) {
        int64_t jmax = jb + TILE < cols ? jb + TILE : cols;
        for (int64_t i = ib; i < imax; ++i) {
          for (int64_t k = kb; k < kmax; ++k) {
            double x = a[i * inner + k];
            for (int64_t j = jb; j < jmax; ++j)
              c[i * cols + j] += x * b[k * cols + j];
          }
        }
      }
    }
  }
  return out;
}

/* ============================================================================
 * Integer Power & Basic File I/O
 * ============================================================================ */

int64_t thea_ll_pow_i64(int64_t base, int64_t exp) {
  if (exp < 0) thea_ll_abort_cstr("negative Int exponent");
  uint64_t b = (uint64_t)base;
  uint64_t e = (uint64_t)exp;
  uint64_t r = 1;
  while (e) {
    if (e & 1u) r *= b;
    e >>= 1;
    if (e) b *= b;
  }
  return (int64_t)r;
}

static int thea_ll_str_has_nul(const TheaLlvmString *s) {
  if (!s || !s->data || s->length <= 0) return 0;
  return memchr(s->data, 0, (size_t)s->length) != NULL;
}

static TheaLlvmList *thea_ll_file_read_error(const TheaLlvmString *path, const char *msg) {
  TheaLlvmList *res = thea_ll_list_new(2);
  res->items[0] = (uint64_t)(uintptr_t)thea_ll_str_from_bytes(msg, (int64_t)strlen(msg));
  res->items[1] = (uint64_t)(uintptr_t)(path ? path : thea_ll_str_from_bytes("", 0));
  return res;
}

static int thea_ll_fd_open_ro(const char *path) {
#ifdef _WIN32
  return _open(path, _O_RDONLY | _O_BINARY);
#else
  return open(path, O_RDONLY);
#endif
}

static int thea_ll_fd_open_wo_trunc(const char *path) {
#ifdef _WIN32
  return _open(path, _O_WRONLY | _O_CREAT | _O_TRUNC | _O_BINARY, _S_IREAD | _S_IWRITE);
#else
#ifdef __APPLE__
  /* The macOS JIT passes an inherited pipe as /dev/fd/N. Duplicate only
   * that kind of descriptor: sandboxed processes may lack /dev/fd access.
   * The writer closes the copy after flushing the complete IR. */
  if (strncmp(path, "/dev/fd/", 8) == 0 && path[8] >= '0' && path[8] <= '9') {
    char *end;
    long fd = strtol(path + 8, &end, 10);
    struct stat st;
    if (*end == '\0' && fd <= INT_MAX && fstat((int)fd, &st) == 0 && S_ISFIFO(st.st_mode))
      return dup((int)fd);
  }
#endif
  return open(path, O_WRONLY | O_CREAT | O_TRUNC, 0644);
#endif
}

static int64_t thea_ll_fd_seek(int fd, int64_t offset, int whence) {
#ifdef _WIN32
  return (int64_t)_lseeki64(fd, offset, whence);
#else
  return (int64_t)lseek(fd, (off_t)offset, whence);
#endif
}

static int64_t thea_ll_fd_read(int fd, void *buffer, size_t count) {
#ifdef _WIN32
  unsigned int chunk = count > (size_t)INT_MAX ? (unsigned int)INT_MAX : (unsigned int)count;
  return (int64_t)_read(fd, buffer, chunk);
#else
  return (int64_t)read(fd, buffer, count);
#endif
}

static int64_t thea_ll_fd_write(int fd, const void *buffer, size_t count) {
#ifdef _WIN32
  unsigned int chunk = count > (size_t)INT_MAX ? (unsigned int)INT_MAX : (unsigned int)count;
  return (int64_t)_write(fd, buffer, chunk);
#else
  return (int64_t)write(fd, buffer, count);
#endif
}

static int thea_ll_fd_close(int fd) {
#ifdef _WIN32
  return _close(fd);
#else
  return close(fd);
#endif
}

TheaLlvmString *thea_ll_read_file(const TheaLlvmString *path) {
  const char *cpath = thea_ll_c_str(path);
  int fd = thea_ll_fd_open_ro(cpath);
  if (fd < 0) thea_ll_abort_cstr("read_file: failed to open file");
  int64_t sz = thea_ll_fd_seek(fd, 0, SEEK_END);
  if (sz < 0 || thea_ll_fd_seek(fd, 0, SEEK_SET) != 0) {
    thea_ll_fd_close(fd);
    thea_ll_abort_cstr("read_file: seek failed");
  }
  char *buf = (char *)malloc((size_t)sz + 1u);
  if (!buf) {
    thea_ll_fd_close(fd);
    thea_ll_abort_cstr("out of memory");
  }
  size_t got = 0;
  while (got < (size_t)sz) {
    int64_t n = thea_ll_fd_read(fd, buf + got, (size_t)sz - got);
    if (n < 0 && errno == EINTR) continue;
    if (n <= 0) {
      free(buf);
      thea_ll_fd_close(fd);
      thea_ll_abort_cstr("read_file: incomplete transfer");
    }
    got += (size_t)n;
  }
  thea_ll_fd_close(fd);
  TheaLlvmString *res = thea_ll_str_from_bytes(buf, (int64_t)got);
  free(buf);
  return res;
}

int64_t thea_ll_write_file(const TheaLlvmString *path, const TheaLlvmString *content) {
  const char *cpath = thea_ll_c_str(path);
#ifdef _WIN32
  if (strncmp(cpath, "\\\\.\\thea-fd\\", 12) == 0) {
    char *endp = NULL;
    unsigned long long raw = strtoull(cpath + 12, &endp, 10);
    if (!endp || *endp != '\0' || raw == 0) return -1;
    HANDLE h = (HANDLE)(uintptr_t)raw;
    if (GetFileType(h) != FILE_TYPE_PIPE) return -1;
    size_t len = content && content->length > 0 ? (size_t)content->length : 0;
    size_t wrote = 0;
    while (wrote < len) {
      DWORD chunk = (len - wrote > 0x7fffffffu) ? 0x7fffffffu : (DWORD)(len - wrote);
      DWORD n = 0;
      if (!WriteFile(h, content->data + wrote, chunk, &n, NULL) || n == 0) {
        CloseHandle(h);
        return -1;
      }
      wrote += (size_t)n;
    }
    CloseHandle(h);
    return (int64_t)wrote;
  }
  if (cpath[0] == '-' && cpath[1] == '\0') {
    HANDLE h = GetStdHandle(STD_OUTPUT_HANDLE);
    if (h == INVALID_HANDLE_VALUE || h == NULL) return -1;
    size_t len = content && content->length > 0 ? (size_t)content->length : 0;
    size_t wrote = 0;
    while (wrote < len) {
      DWORD chunk = (len - wrote > 0x7fffffffu) ? 0x7fffffffu : (DWORD)(len - wrote);
      DWORD n = 0;
      if (!WriteFile(h, content->data + wrote, chunk, &n, NULL) || n == 0) return -1;
      wrote += (size_t)n;
    }
    return (int64_t)wrote;
  }
#endif
  int fd = thea_ll_fd_open_wo_trunc(cpath);
  if (fd < 0) return -1;
  size_t len = content && content->length > 0 ? (size_t)content->length : 0;
  size_t wrote = 0;
  while (wrote < len) {
    int64_t n = thea_ll_fd_write(fd, content->data + wrote, len - wrote);
    if (n < 0 && errno == EINTR) continue;
    if (n <= 0) {
      thea_ll_fd_close(fd);
      return -1;
    }
    wrote += (size_t)n;
  }
  if (thea_ll_fd_close(fd) != 0) return -1;
  return (int64_t)wrote;
}

int64_t thea_ll_host_write_file(const TheaLlvmString *path, const TheaLlvmString *content) {
  if (!path || thea_ll_str_has_nul(path)) return -1;
  const char *cpath = path->data ? path->data : "";
  int fd = thea_ll_fd_open_wo_trunc(cpath);
  if (fd < 0) return -2;
  size_t len = content && content->length > 0 ? (size_t)content->length : 0;
  size_t wrote = 0;
  while (wrote < len) {
    int64_t n = thea_ll_fd_write(fd, content->data + wrote, len - wrote);
    if (n < 0 && errno == EINTR) continue;
    if (n <= 0) {
      thea_ll_fd_close(fd);
      return -3;
    }
    wrote += (size_t)n;
  }
  return thea_ll_fd_close(fd) == 0 ? (int64_t)wrote : -4;
}

TheaLlvmList *thea_ll_host_read_file(const TheaLlvmString *path) {
  if (!path || thea_ll_str_has_nul(path)) {
    return thea_ll_file_read_error(path, "path contains a NUL byte");
  }
  int fd = thea_ll_fd_open_ro(path->data ? path->data : "");
  if (fd < 0) return thea_ll_file_read_error(path, "cannot open file");
  int64_t sz = thea_ll_fd_seek(fd, 0, SEEK_END);
  if (sz < 0 || (uint64_t)sz > (uint64_t)INT64_MAX - 8u || thea_ll_fd_seek(fd, 0, SEEK_SET) != 0) {
    thea_ll_fd_close(fd);
    return thea_ll_file_read_error(path, "incomplete or failed transfer");
  }
  char *buf = (char *)malloc((size_t)sz + 1u);
  if (!buf) {
    thea_ll_fd_close(fd);
    return thea_ll_file_read_error(path, "out of memory");
  }
  size_t got = 0;
  while (got < (size_t)sz) {
    int64_t n = thea_ll_fd_read(fd, buf + got, (size_t)sz - got);
    if (n < 0 && errno == EINTR) continue;
    if (n <= 0) {
      free(buf);
      thea_ll_fd_close(fd);
      return thea_ll_file_read_error(path, "incomplete or failed transfer");
    }
    got += (size_t)n;
  }
  if (thea_ll_fd_close(fd) != 0) {
    free(buf);
    return thea_ll_file_read_error(path, "cannot close file");
  }
  TheaLlvmString *s = thea_ll_str_from_bytes(buf, (int64_t)got);
  free(buf);
  TheaLlvmList *res = thea_ll_list_new(1);
  res->items[0] = (uint64_t)(uintptr_t)s;
  return res;
}

TheaLlvmList *thea_ll_host_read_file_bounded(const TheaLlvmString *path, int64_t max_bytes) {
  if (max_bytes < 0) return thea_ll_file_read_error(path, "byte limit cannot be negative");
  if (!path || thea_ll_str_has_nul(path)) {
    return thea_ll_file_read_error(path, "path contains a NUL byte");
  }
  int fd = thea_ll_fd_open_ro(path->data ? path->data : "");
  if (fd < 0) return thea_ll_file_read_error(path, "cannot open file");
  int64_t sz = thea_ll_fd_seek(fd, 0, SEEK_END);
  if (sz < 0 || (uint64_t)sz > (uint64_t)INT64_MAX - 8u || thea_ll_fd_seek(fd, 0, SEEK_SET) != 0) {
    thea_ll_fd_close(fd);
    return thea_ll_file_read_error(path, "incomplete or failed transfer");
  }
  if ((uint64_t)sz > (uint64_t)max_bytes) {
    if (thea_ll_fd_close(fd) != 0) return thea_ll_file_read_error(path, "cannot close file");
    return thea_ll_file_read_error(path, "file exceeds byte limit");
  }
  char *buf = (char *)malloc((size_t)sz + 1u);
  if (!buf) {
    thea_ll_fd_close(fd);
    return thea_ll_file_read_error(path, "out of memory");
  }
  size_t got = 0;
  while (got < (size_t)sz) {
    int64_t n = thea_ll_fd_read(fd, buf + got, (size_t)sz - got);
    if (n < 0 && errno == EINTR) continue;
    if (n <= 0) {
      free(buf);
      thea_ll_fd_close(fd);
      return thea_ll_file_read_error(path, "incomplete or failed transfer");
    }
    got += (size_t)n;
  }
  if (thea_ll_fd_close(fd) != 0) {
    free(buf);
    return thea_ll_file_read_error(path, "cannot close file");
  }
  TheaLlvmString *s = thea_ll_str_from_bytes(buf, (int64_t)got);
  free(buf);
  TheaLlvmList *res = thea_ll_list_new(1);
  res->items[0] = (uint64_t)(uintptr_t)s;
  return res;
}

TheaLlvmList *thea_ll_host_read_file_range(const TheaLlvmString *path, int64_t offset, int64_t max_bytes) {
  if (offset < 0) return thea_ll_file_read_error(path, "byte offset cannot be negative");
  if (max_bytes < 0) return thea_ll_file_read_error(path, "byte limit cannot be negative");
  if (!path || thea_ll_str_has_nul(path)) {
    return thea_ll_file_read_error(path, "path contains a NUL byte");
  }
  int fd = thea_ll_fd_open_ro(path->data ? path->data : "");
  if (fd < 0) return thea_ll_file_read_error(path, "cannot open file");
  int64_t sz = thea_ll_fd_seek(fd, 0, SEEK_END);
  if (sz < 0) {
    thea_ll_fd_close(fd);
    return thea_ll_file_read_error(path, "incomplete or failed transfer");
  }
  uint64_t uoff = (uint64_t)offset;
  uint64_t ulim = (uint64_t)max_bytes;
  uint64_t usz = (uint64_t)sz;
  uint64_t cnt64 = uoff >= usz ? 0u : (usz - uoff);
  if (cnt64 > ulim) cnt64 = ulim;
  if (cnt64 > (uint64_t)SIZE_MAX || (cnt64 && thea_ll_fd_seek(fd, offset, SEEK_SET) != offset)) {
    thea_ll_fd_close(fd);
    return thea_ll_file_read_error(path, "incomplete or failed transfer");
  }
  size_t cnt = (size_t)cnt64;
  char *buf = (char *)malloc(cnt + 1u);
  if (!buf) {
    thea_ll_fd_close(fd);
    return thea_ll_file_read_error(path, "out of memory");
  }
  size_t got = 0;
  while (got < cnt) {
    int64_t n = thea_ll_fd_read(fd, buf + got, cnt - got);
    if (n < 0 && errno == EINTR) continue;
    if (n <= 0) {
      free(buf);
      thea_ll_fd_close(fd);
      return thea_ll_file_read_error(path, "incomplete or failed transfer");
    }
    got += (size_t)n;
  }
  if (thea_ll_fd_close(fd) != 0) {
    free(buf);
    return thea_ll_file_read_error(path, "cannot close file");
  }
  TheaLlvmString *s = thea_ll_str_from_bytes(buf, (int64_t)got);
  free(buf);
  TheaLlvmList *res = thea_ll_list_new(1);
  res->items[0] = (uint64_t)(uintptr_t)s;
  return res;
}

/* ============================================================================
 * UTF-8 Scalars
 * ============================================================================ */

static size_t thea_ll_utf8_next(const TheaLlvmString *text, size_t index, int64_t *scalar) {
  unsigned lead = (unsigned char)text->data[index];
  if (lead < 128u) {
    *scalar = (int64_t)lead;
    return index + 1;
  }
  size_t len = (size_t)text->length;
  if (lead >= 194u && lead <= 223u) {
    if (index + 1 < len) {
      unsigned b1 = (unsigned char)text->data[index + 1];
      if ((b1 & 0xC0u) == 0x80u) {
        *scalar = (int64_t)((lead - 192u) * 64u + (b1 - 128u));
        return index + 2;
      }
    }
    *scalar = 65533;
    return index + 1;
  }
  if (lead >= 224u && lead <= 239u) {
    if (index + 2 < len) {
      unsigned b1 = (unsigned char)text->data[index + 1];
      unsigned b2 = (unsigned char)text->data[index + 2];
      if ((b1 & 0xC0u) == 0x80u && (b2 & 0xC0u) == 0x80u) {
        unsigned cp = (lead - 224u) * 4096u + (b1 - 128u) * 64u + (b2 - 128u);
        if (cp >= 2048u && (cp < 55296u || cp >= 57344u)) {
          *scalar = (int64_t)cp;
          return index + 3;
        }
      }
    }
    *scalar = 65533;
    return index + 1;
  }
  if (lead >= 240u && lead <= 244u) {
    if (index + 3 < len) {
      unsigned b1 = (unsigned char)text->data[index + 1];
      unsigned b2 = (unsigned char)text->data[index + 2];
      unsigned b3 = (unsigned char)text->data[index + 3];
      if ((b1 & 0xC0u) == 0x80u && (b2 & 0xC0u) == 0x80u && (b3 & 0xC0u) == 0x80u) {
        unsigned cp = (lead - 240u) * 262144u + (b1 - 128u) * 4096u + (b2 - 128u) * 64u + (b3 - 128u);
        if (cp >= 65536u && cp <= 1114111u) {
          *scalar = (int64_t)cp;
          return index + 4;
        }
      }
    }
    *scalar = 65533;
    return index + 1;
  }
  *scalar = 65533;
  return index + 1;
}

int64_t thea_ll_scalar_count(const TheaLlvmString *text) {
  if (!text || text->length <= 0) return 0;
  size_t index = 0;
  size_t len = (size_t)text->length;
  int64_t count = 0;
  int64_t scalar = 0;
  while (index < len) {
    index = thea_ll_utf8_next(text, index, &scalar);
    count += 1;
  }
  return count;
}

TheaLlvmList *thea_ll_scalars(const TheaLlvmString *text) {
  int64_t count = thea_ll_scalar_count(text);
  TheaLlvmList *out = thea_ll_list_new(count);
  if (count == 0) return out;
  size_t index = 0;
  size_t len = (size_t)text->length;
  int64_t written = 0;
  int64_t scalar = 0;
  while (index < len) {
    index = thea_ll_utf8_next(text, index, &scalar);
    out->items[written++] = (uint64_t)scalar;
  }
  return out;
}

/* ============================================================================
 * Host Process Spawning & Memory Control
 * ============================================================================ */

#ifdef _WIN32
static int thea_ll_win_err_to_errno(DWORD err) {
  switch (err) {
    case ERROR_FILE_NOT_FOUND:
    case ERROR_PATH_NOT_FOUND: return ENOENT;
    case ERROR_ACCESS_DENIED: return EACCES;
    case ERROR_NOT_ENOUGH_MEMORY:
    case ERROR_OUTOFMEMORY: return ENOMEM;
    case ERROR_BAD_EXE_FORMAT: return ENOEXEC;
    case ERROR_DIRECTORY: return ENOTDIR;
    case ERROR_INVALID_PARAMETER: return EINVAL;
    default: return EIO;
  }
}

static void thea_ll_win_append_char(char **buf, size_t *len, size_t *cap, char ch) {
  if (*len + 2 > *cap) {
    size_t next = *cap ? *cap * 2 : 256;
    char *grown = (char *)realloc(*buf, next);
    if (!grown) thea_ll_abort_cstr("out of memory while building Windows command line");
    *buf = grown;
    *cap = next;
  }
  (*buf)[(*len)++] = ch;
  (*buf)[*len] = '\0';
}

static char *thea_ll_win_build_cmdline(size_t argc, char **argv) {
  char *cmd = NULL;
  size_t len = 0, cap = 0;
  for (size_t i = 0; i < argc; ++i) {
    const char *arg = argv[i] ? argv[i] : "";
    if (i > 0) thea_ll_win_append_char(&cmd, &len, &cap, ' ');
    int need_quote = (arg[0] == '\0');
    for (const char *p = arg; *p && !need_quote; ++p) {
      if (*p == ' ' || *p == '\t' || *p == '\n' || *p == '\v' || *p == '"') need_quote = 1;
    }
    if (!need_quote) {
      for (const char *p = arg; *p; ++p) thea_ll_win_append_char(&cmd, &len, &cap, *p);
    } else {
      thea_ll_win_append_char(&cmd, &len, &cap, '"');
      for (const char *p = arg; *p; ) {
        size_t slashes = 0;
        while (*p == '\\') { ++slashes; ++p; }
        if (*p == '\0') {
          for (size_t k = 0; k < slashes * 2; ++k) thea_ll_win_append_char(&cmd, &len, &cap, '\\');
          break;
        } else if (*p == '"') {
          for (size_t k = 0; k < slashes * 2 + 1; ++k) thea_ll_win_append_char(&cmd, &len, &cap, '\\');
          thea_ll_win_append_char(&cmd, &len, &cap, '"');
          ++p;
        } else {
          for (size_t k = 0; k < slashes; ++k) thea_ll_win_append_char(&cmd, &len, &cap, '\\');
          thea_ll_win_append_char(&cmd, &len, &cap, *p++);
        }
      }
      thea_ll_win_append_char(&cmd, &len, &cap, '"');
    }
  }
  if (!cmd) {
    cmd = (char *)calloc(1, 1);
    if (!cmd) thea_ll_abort_cstr("out of memory while building Windows command line");
  }
  return cmd;
}

static int thea_ll_win_spawn(const char *executable, size_t argc, char **argv, HANDLE *out_process) {
  char *cmdline = thea_ll_win_build_cmdline(argc, argv);
  STARTUPINFOA si;
  PROCESS_INFORMATION pi;
  memset(&si, 0, sizeof(si));
  memset(&pi, 0, sizeof(pi));
  si.cb = sizeof(si);
  BOOL ok = CreateProcessA(executable, cmdline, NULL, NULL, TRUE, 0, NULL, NULL, &si, &pi);
  DWORD err = ok ? 0 : GetLastError();
  free(cmdline);
  if (!ok) return thea_ll_win_err_to_errno(err);
  CloseHandle(pi.hThread);
  *out_process = pi.hProcess;
  return 0;
}

typedef struct TheaLlvmChild {
  struct TheaLlvmChild *next;
  int64_t token;
  HANDLE handle;
  int terminal;
  int waiting;
  int64_t status;
} TheaLlvmChild;

static SRWLOCK thea_ll_children_lock = SRWLOCK_INIT;
static SRWLOCK thea_ll_children_atexit_lock = SRWLOCK_INIT;
static CONDITION_VARIABLE thea_ll_children_cv = CONDITION_VARIABLE_INIT;
static TheaLlvmChild *thea_ll_children = NULL;
static int64_t thea_ll_last_child_token = 0;
static int thea_ll_children_cleanup_registered = 0;

int64_t thea_ll_host_process_status(int64_t token, int64_t mode) {
  if (mode < 0 || mode > 2) return -256 - EINVAL;
  AcquireSRWLockExclusive(&thea_ll_children_lock);
  for (;;) {
    TheaLlvmChild **link = &thea_ll_children;
    while (*link && (*link)->token != token) link = &(*link)->next;
    TheaLlvmChild *child = *link;
    if (!child) {
      ReleaseSRWLockExclusive(&thea_ll_children_lock);
      return -256 - ESRCH;
    }
    if (child->waiting) {
      if (mode == 0) {
        ReleaseSRWLockExclusive(&thea_ll_children_lock);
        return 65536;
      }
      SleepConditionVariableSRW(&thea_ll_children_cv, &thea_ll_children_lock, INFINITE, 0);
      continue;
    }
    if (!child->terminal) {
      if (mode == 0) {
        DWORD wr = WaitForSingleObject(child->handle, 0);
        if (wr == WAIT_TIMEOUT) {
          ReleaseSRWLockExclusive(&thea_ll_children_lock);
          return 65536;
        }
        if (wr != WAIT_OBJECT_0) {
          child->status = -256 - thea_ll_win_err_to_errno(GetLastError());
        } else {
          DWORD exit_code = 0;
          if (!GetExitCodeProcess(child->handle, &exit_code))
            child->status = -256 - thea_ll_win_err_to_errno(GetLastError());
          else
            child->status = (int64_t)((exit_code & 0xFFu) << 8);
        }
        CloseHandle(child->handle);
        child->handle = NULL;
        child->terminal = 1;
      } else {
        HANDLE h = child->handle;
        child->waiting = 1;
        ReleaseSRWLockExclusive(&thea_ll_children_lock);

        DWORD wr = WaitForSingleObject(h, INFINITE);
        int64_t computed_status;
        if (wr != WAIT_OBJECT_0) {
          computed_status = -256 - thea_ll_win_err_to_errno(GetLastError());
        } else {
          DWORD exit_code = 0;
          if (!GetExitCodeProcess(h, &exit_code))
            computed_status = -256 - thea_ll_win_err_to_errno(GetLastError());
          else
            computed_status = (int64_t)((exit_code & 0xFFu) << 8);
        }
        CloseHandle(h);

        AcquireSRWLockExclusive(&thea_ll_children_lock);
        child->handle = NULL;
        child->status = computed_status;
        child->terminal = 1;
        child->waiting = 0;
        WakeAllConditionVariable(&thea_ll_children_cv);
        if (mode == 2) {
          TheaLlvmChild **rm = &thea_ll_children;
          while (*rm && *rm != child) rm = &(*rm)->next;
          if (*rm == child) *rm = child->next;
          ReleaseSRWLockExclusive(&thea_ll_children_lock);
          free(child);
          return computed_status;
        }
        ReleaseSRWLockExclusive(&thea_ll_children_lock);
        return computed_status;
      }
    }
    int64_t result = child->status;
    if (mode == 2) {
      *link = child->next;
      ReleaseSRWLockExclusive(&thea_ll_children_lock);
      free(child);
      return result;
    }
    ReleaseSRWLockExclusive(&thea_ll_children_lock);
    return result;
  }
}

static void thea_ll_close_children(void) {
  for (;;) {
    AcquireSRWLockExclusive(&thea_ll_children_lock);
    int64_t tok = thea_ll_children ? thea_ll_children->token : 0;
    ReleaseSRWLockExclusive(&thea_ll_children_lock);
    if (!tok) break;
    (void)thea_ll_host_process_status(tok, 2);
  }
}

int64_t thea_ll_host_process_wait(const TheaLlvmString *executable, const TheaLlvmList *args) {
  const char *exe_c = thea_ll_c_str(executable);
  int64_t count = args ? args->length : 0;
  const uint64_t *items = count > 0 ? thea_ll_list_data((TheaLlvmList *)args) : NULL;
  char **argv = (char **)malloc(((size_t)count + 2u) * sizeof(char *));
  if (!argv) thea_ll_abort_cstr("out of memory");
  argv[0] = (char *)exe_c;
  for (int64_t i = 0; i < count; ++i) {
    argv[i + 1] = (char *)thea_ll_c_str((const TheaLlvmString *)(uintptr_t)items[i]);
  }
  argv[count + 1] = NULL;
  (void)fflush(NULL);
  HANDLE child = NULL;
  int spawn_err = thea_ll_win_spawn(exe_c, (size_t)count + 1u, argv, &child);
  free(argv);
  if (spawn_err != 0) return -spawn_err;
  DWORD wr = WaitForSingleObject(child, INFINITE);
  if (wr != WAIT_OBJECT_0) {
    DWORD err = GetLastError();
    CloseHandle(child);
    return -256 - thea_ll_win_err_to_errno(err);
  }
  DWORD exit_code = 0;
  if (!GetExitCodeProcess(child, &exit_code)) {
    DWORD err = GetLastError();
    CloseHandle(child);
    return -256 - thea_ll_win_err_to_errno(err);
  }
  CloseHandle(child);
  return (int64_t)((exit_code & 0xFFu) << 8);
}

int64_t thea_ll_host_process_start(const TheaLlvmString *executable, const TheaLlvmList *args) {
  TheaLlvmChild *child = (TheaLlvmChild *)malloc(sizeof(*child));
  if (!child) return -ENOMEM;

  AcquireSRWLockExclusive(&thea_ll_children_lock);
  if (thea_ll_last_child_token == INT64_MAX) {
    ReleaseSRWLockExclusive(&thea_ll_children_lock);
    free(child);
    return -EOVERFLOW;
  }
  ReleaseSRWLockExclusive(&thea_ll_children_lock);

  /* Register atexit outside thea_ll_children_lock to avoid AB-BA lock inversion
   * with UCRT's internal exit lock while thea_ll_close_children() runs at exit. */
  AcquireSRWLockExclusive(&thea_ll_children_atexit_lock);
  if (!thea_ll_children_cleanup_registered) {
    if (atexit(thea_ll_close_children) != 0) {
      ReleaseSRWLockExclusive(&thea_ll_children_atexit_lock);
      free(child);
      return -ENOMEM;
    }
    thea_ll_children_cleanup_registered = 1;
  }
  ReleaseSRWLockExclusive(&thea_ll_children_atexit_lock);

  const char *exe_c = thea_ll_c_str(executable);
  int64_t count = args ? args->length : 0;
  const uint64_t *items = count > 0 ? thea_ll_list_data((TheaLlvmList *)args) : NULL;
  char **argv = (char **)malloc(((size_t)count + 2u) * sizeof(char *));
  if (!argv) {
    free(child);
    return -ENOMEM;
  }
  argv[0] = (char *)exe_c;
  for (int64_t i = 0; i < count; ++i) {
    argv[i + 1] = (char *)thea_ll_c_str((const TheaLlvmString *)(uintptr_t)items[i]);
  }
  argv[count + 1] = NULL;
  (void)fflush(NULL);
  int err = thea_ll_win_spawn(exe_c, (size_t)count + 1u, argv, &child->handle);
  free(argv);
  if (err != 0) {
    free(child);
    return -err;
  }

  AcquireSRWLockExclusive(&thea_ll_children_lock);
  if (thea_ll_last_child_token == INT64_MAX) {
    HANDLE h = child->handle;
    ReleaseSRWLockExclusive(&thea_ll_children_lock);
    CloseHandle(h);
    free(child);
    return -EOVERFLOW;
  }
  int64_t token = ++thea_ll_last_child_token;
  child->token = token;
  child->terminal = 0;
  child->waiting = 0;
  child->status = 0;
  child->next = thea_ll_children;
  thea_ll_children = child;
  ReleaseSRWLockExclusive(&thea_ll_children_lock);
  return token;
}
#else
typedef struct TheaLlvmChild {
  struct TheaLlvmChild *next;
  int64_t token;
  pid_t pid;
  int terminal;
  int waiting;
  int64_t status;
} TheaLlvmChild;

static pthread_mutex_t thea_ll_children_lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_mutex_t thea_ll_children_atexit_lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t thea_ll_children_cv = PTHREAD_COND_INITIALIZER;
static TheaLlvmChild *thea_ll_children = NULL;
static int64_t thea_ll_last_child_token = 0;
static int thea_ll_children_cleanup_registered = 0;

int64_t thea_ll_host_process_status(int64_t token, int64_t mode) {
  if (mode < 0 || mode > 2) return -256 - EINVAL;
  pthread_mutex_lock(&thea_ll_children_lock);
  for (;;) {
    TheaLlvmChild **link = &thea_ll_children;
    while (*link && (*link)->token != token) link = &(*link)->next;
    TheaLlvmChild *child = *link;
    if (!child) {
      pthread_mutex_unlock(&thea_ll_children_lock);
      return -256 - ESRCH;
    }
    if (child->waiting) {
      if (mode == 0) {
        pthread_mutex_unlock(&thea_ll_children_lock);
        return 65536;
      }
      pthread_cond_wait(&thea_ll_children_cv, &thea_ll_children_lock);
      continue;
    }
    if (!child->terminal) {
      if (mode == 0) {
        int status = 0;
        pid_t waited;
        do {
          waited = waitpid(child->pid, &status, WNOHANG);
        } while (waited < 0 && errno == EINTR);
        if (waited == 0) {
          pthread_mutex_unlock(&thea_ll_children_lock);
          return 65536;
        }
        child->status = waited < 0 ? -256 - errno : (int64_t)status;
        child->terminal = 1;
      } else {
        pid_t pid = child->pid;
        child->waiting = 1;
        pthread_mutex_unlock(&thea_ll_children_lock);

        int status = 0;
        pid_t waited;
        do {
          waited = waitpid(pid, &status, 0);
        } while (waited < 0 && errno == EINTR);
        int64_t computed_status = waited < 0 ? -256 - errno : (int64_t)status;

        pthread_mutex_lock(&thea_ll_children_lock);
        child->status = computed_status;
        child->terminal = 1;
        child->waiting = 0;
        pthread_cond_broadcast(&thea_ll_children_cv);
        if (mode == 2) {
          TheaLlvmChild **rm = &thea_ll_children;
          while (*rm && *rm != child) rm = &(*rm)->next;
          if (*rm == child) *rm = child->next;
          pthread_mutex_unlock(&thea_ll_children_lock);
          free(child);
          return computed_status;
        }
        pthread_mutex_unlock(&thea_ll_children_lock);
        return computed_status;
      }
    }
    int64_t result = child->status;
    if (mode == 2) {
      *link = child->next;
      pthread_mutex_unlock(&thea_ll_children_lock);
      free(child);
      return result;
    }
    pthread_mutex_unlock(&thea_ll_children_lock);
    return result;
  }
}

static void thea_ll_close_children(void) {
  for (;;) {
    pthread_mutex_lock(&thea_ll_children_lock);
    int64_t tok = thea_ll_children ? thea_ll_children->token : 0;
    pthread_mutex_unlock(&thea_ll_children_lock);
    if (!tok) break;
    (void)thea_ll_host_process_status(tok, 2);
  }
}

int64_t thea_ll_host_process_wait(const TheaLlvmString *executable, const TheaLlvmList *args) {
  const char *exe_c = thea_ll_c_str(executable);
  int64_t count = args ? args->length : 0;
  const uint64_t *items = count > 0 ? thea_ll_list_data((TheaLlvmList *)args) : NULL;
  char **argv = (char **)malloc(((size_t)count + 2u) * sizeof(char *));
  if (!argv) thea_ll_abort_cstr("out of memory");
  argv[0] = (char *)exe_c;
  for (int64_t i = 0; i < count; ++i) {
    argv[i + 1] = (char *)thea_ll_c_str((const TheaLlvmString *)(uintptr_t)items[i]);
  }
  argv[count + 1] = NULL;
  (void)fflush(NULL);
  pid_t child = 0;
  int spawn_err = posix_spawn(&child, exe_c, NULL, NULL, argv, environ);
  free(argv);
  if (spawn_err != 0) return -spawn_err;
  int status = 0;
  pid_t waited;
  do {
    waited = waitpid(child, &status, 0);
  } while (waited < 0 && errno == EINTR);
  if (waited < 0) return -256 - errno;
  return (int64_t)status;
}

int64_t thea_ll_host_process_start(const TheaLlvmString *executable, const TheaLlvmList *args) {
  TheaLlvmChild *child = (TheaLlvmChild *)malloc(sizeof(*child));
  if (!child) return -ENOMEM;

  pthread_mutex_lock(&thea_ll_children_lock);
  if (thea_ll_last_child_token == INT64_MAX) {
    pthread_mutex_unlock(&thea_ll_children_lock);
    free(child);
    return -EOVERFLOW;
  }
  pthread_mutex_unlock(&thea_ll_children_lock);

  /* Register atexit outside thea_ll_children_lock to avoid AB-BA lock inversion
   * with libc's exit lock while thea_ll_close_children() runs at exit. */
  pthread_mutex_lock(&thea_ll_children_atexit_lock);
  if (!thea_ll_children_cleanup_registered) {
    if (atexit(thea_ll_close_children) != 0) {
      pthread_mutex_unlock(&thea_ll_children_atexit_lock);
      free(child);
      return -ENOMEM;
    }
    thea_ll_children_cleanup_registered = 1;
  }
  pthread_mutex_unlock(&thea_ll_children_atexit_lock);

  const char *exe_c = thea_ll_c_str(executable);
  int64_t count = args ? args->length : 0;
  const uint64_t *items = count > 0 ? thea_ll_list_data((TheaLlvmList *)args) : NULL;
  char **argv = (char **)malloc(((size_t)count + 2u) * sizeof(char *));
  if (!argv) {
    free(child);
    return -ENOMEM;
  }
  argv[0] = (char *)exe_c;
  for (int64_t i = 0; i < count; ++i) {
    argv[i + 1] = (char *)thea_ll_c_str((const TheaLlvmString *)(uintptr_t)items[i]);
  }
  argv[count + 1] = NULL;
  (void)fflush(NULL);
  int err = posix_spawn(&child->pid, exe_c, NULL, NULL, argv, environ);
  free(argv);
  if (err != 0) {
    free(child);
    return -err;
  }

  pthread_mutex_lock(&thea_ll_children_lock);
  if (thea_ll_last_child_token == INT64_MAX) {
    pid_t pid = child->pid;
    pthread_mutex_unlock(&thea_ll_children_lock);
    int st = 0;
    while (waitpid(pid, &st, 0) < 0 && errno == EINTR) {}
    free(child);
    return -EOVERFLOW;
  }
  int64_t token = ++thea_ll_last_child_token;
  child->token = token;
  child->terminal = 0;
  child->waiting = 0;
  child->status = 0;
  child->next = thea_ll_children;
  thea_ll_children = child;
  pthread_mutex_unlock(&thea_ll_children_lock);
  return token;
}
#endif

/* ABI compatibility stub for host_memory_control() emitted by llvm_builtins.th
 * (called by src/compiler/main.th and library/memory/memory.th). The LLVM backend
 * uses direct host allocation without an internal collector. */
int64_t thea_ll_host_memory_control(int64_t op, int64_t arg) {
  (void)op;
  (void)arg;
  return 0;
}

/* ============================================================================
 * Transcendental Libm Math Helpers (hot ops sqrt/fabs/floor/ceil/trunc/round
 * use direct @llvm.* hardware intrinsics with zero call overhead!)
 * ============================================================================ */

double thea_ll_math_sin_f64(double x) { return sin(x); }
double thea_ll_math_cos_f64(double x) { return cos(x); }
double thea_ll_math_tan_f64(double x) { return tan(x); }
double thea_ll_math_asin_f64(double x) { return asin(x); }
double thea_ll_math_acos_f64(double x) { return acos(x); }
double thea_ll_math_atan_f64(double x) { return atan(x); }
double thea_ll_math_sinh_f64(double x) { return sinh(x); }
double thea_ll_math_cosh_f64(double x) { return cosh(x); }
double thea_ll_math_tanh_f64(double x) { return tanh(x); }
double thea_ll_math_asinh_f64(double x) { return asinh(x); }
double thea_ll_math_acosh_f64(double x) { return acosh(x); }
double thea_ll_math_atanh_f64(double x) { return atanh(x); }
double thea_ll_math_exp_f64(double x) { return exp(x); }
double thea_ll_math_exp2_f64(double x) { return exp2(x); }
double thea_ll_math_expm1_f64(double x) { return expm1(x); }
double thea_ll_math_ln_f64(double x) { return log(x); }
double thea_ll_math_log2_f64(double x) { return log2(x); }
double thea_ll_math_log10_f64(double x) { return log10(x); }
double thea_ll_math_log1p_f64(double x) { return log1p(x); }
double thea_ll_math_cbrt_f64(double x) { return cbrt(x); }
double thea_ll_math_erf_f64(double x) { return erf(x); }
double thea_ll_math_erfc_f64(double x) { return erfc(x); }
double thea_ll_math_gamma_f64(double x) { return tgamma(x); }
double thea_ll_math_ln_gamma_f64(double x) { return lgamma(x); }
double thea_ll_math_atan2_f64(double a, double b) { return atan2(a, b); }
double thea_ll_math_hypot_f64(double a, double b) { return hypot(a, b); }
double thea_ll_math_pow_f64(double a, double b) { return pow(a, b); }
double thea_ll_math_fmod_f64(double a, double b) { return fmod(a, b); }
double thea_ll_math_remainder_f64(double a, double b) { return remainder(a, b); }

float thea_ll_math_sin_f32(float x) { return sinf(x); }
float thea_ll_math_cos_f32(float x) { return cosf(x); }
float thea_ll_math_tan_f32(float x) { return tanf(x); }
float thea_ll_math_asin_f32(float x) { return asinf(x); }
float thea_ll_math_acos_f32(float x) { return acosf(x); }
float thea_ll_math_atan_f32(float x) { return atanf(x); }
float thea_ll_math_sinh_f32(float x) { return sinhf(x); }
float thea_ll_math_cosh_f32(float x) { return coshf(x); }
float thea_ll_math_tanh_f32(float x) { return tanhf(x); }
float thea_ll_math_asinh_f32(float x) { return asinhf(x); }
float thea_ll_math_acosh_f32(float x) { return acoshf(x); }
float thea_ll_math_atanh_f32(float x) { return atanhf(x); }
float thea_ll_math_exp_f32(float x) { return expf(x); }
float thea_ll_math_exp2_f32(float x) { return exp2f(x); }
float thea_ll_math_expm1_f32(float x) { return expm1f(x); }
float thea_ll_math_ln_f32(float x) { return logf(x); }
float thea_ll_math_log2_f32(float x) { return log2f(x); }
float thea_ll_math_log10_f32(float x) { return log10f(x); }
float thea_ll_math_log1p_f32(float x) { return log1pf(x); }
float thea_ll_math_cbrt_f32(float x) { return cbrtf(x); }
float thea_ll_math_erf_f32(float x) { return erff(x); }
float thea_ll_math_erfc_f32(float x) { return erfcf(x); }
float thea_ll_math_gamma_f32(float x) { return tgammaf(x); }
float thea_ll_math_ln_gamma_f32(float x) { return lgammaf(x); }
float thea_ll_math_atan2_f32(float a, float b) { return atan2f(a, b); }
float thea_ll_math_hypot_f32(float a, float b) { return hypotf(a, b); }
float thea_ll_math_pow_f32(float a, float b) { return powf(a, b); }
float thea_ll_math_fmod_f32(float a, float b) { return fmodf(a, b); }
float thea_ll_math_remainder_f32(float a, float b) { return remainderf(a, b); }

/* ============================================================================
 * FFI v2 Allocation / Cell / Bulk Copy Helpers
 * (c_load_* and c_store_* are emitted 100% inline in LLVM IR!)
 * ============================================================================ */

static THEA_LL_TLS uint64_t thea_ll_cell_ring[256];
static THEA_LL_TLS uint32_t thea_ll_cell_cursor = 0;

uint64_t thea_ll_c_alloc_zero(int64_t bytes) {
  if (bytes < 0) thea_ll_abort_cstr("c_alloc_zero size cannot be negative");
  size_t n = bytes == 0 ? 1u : (size_t)bytes;
  void *p = calloc(1, n);
  if (!p) thea_ll_abort_cstr("c_alloc_zero out of memory");
  return (uint64_t)(uintptr_t)p;
}

void thea_ll_c_free(uint64_t addr) {
  if (addr != 0) free((void *)(uintptr_t)addr);
}

/* Safety & Lifetime Contract for thea_ll_c_cell():
 * Returns the address of a zeroed 8-byte slot in a 256-entry thread-local ring
 * buffer intended ONLY for short-lived synchronous C out-parameters.
 * Callers MUST NOT free the returned address, share it across threads, or retain
 * it across 256+ subsequent c_cell() calls on the same thread (which overwrite
 * earlier ring slots). Use c_alloc_zero()/c_free() for heap-owned storage. */
uint64_t thea_ll_c_cell(void) {
  uint32_t idx = (thea_ll_cell_cursor++) & 255u;
  thea_ll_cell_ring[idx] = 0;
  return (uint64_t)(uintptr_t)&thea_ll_cell_ring[idx];
}

TheaLlvmArray *thea_ll_c_copy_bytes_from(uint64_t addr, int64_t length) {
  if (length < 0) thea_ll_abort_cstr("c_copy_bytes_from length cannot be negative");
  if (addr == 0 && length != 0) thea_ll_abort_cstr("c_copy_bytes_from requires non-null address");
  TheaLlvmArray *arr = thea_ll_array_alloc(length, THEA_LL_ELEM_U8, 1);
  if (length > 0) memcpy(arr->data, (const void *)(uintptr_t)addr, (size_t)length);
  return arr;
}

int64_t thea_ll_c_copy_bytes_to(uint64_t addr, const TheaLlvmArray *arr) {
  if (!arr || arr->elem_size != 1) thea_ll_abort_cstr("c_copy_bytes_to requires Array[U8]");
  if (addr == 0 && arr->length != 0) thea_ll_abort_cstr("c_copy_bytes_to requires non-null address");
  if (arr->length > 0) memcpy((void *)(uintptr_t)addr, arr->data, (size_t)arr->length);
  return arr->length;
}

TheaLlvmString *thea_ll_c_copy_string(uint64_t addr, int64_t length) {
  if (length < 0) thea_ll_abort_cstr("c_copy_string length cannot be negative");
  if (addr == 0 && length != 0) thea_ll_abort_cstr("c_copy_string requires non-null address");
  return thea_ll_str_from_bytes(length == 0 ? "" : (const char *)(uintptr_t)addr, length);
}

TheaLlvmArray *thea_ll_c_copy_floats(uint64_t addr, int64_t count) {
  if (count < 0) thea_ll_abort_cstr("c_copy_floats count cannot be negative");
  if (addr == 0 && count != 0) thea_ll_abort_cstr("c_copy_floats requires non-null address");
  TheaLlvmArray *arr = thea_ll_array_alloc(count, THEA_LL_ELEM_F64, 8);
  if (count > 0) memcpy(arr->data, (const void *)(uintptr_t)addr, (size_t)count * sizeof(double));
  return arr;
}

/* ============================================================================
 * Native Persistent ThreadPool + Deterministic Parallel Reduce
 * (Win32 SRWLOCK/CONDITION_VARIABLE + POSIX pthread, hybrid spin-then-park)
 * ============================================================================ */

typedef void (*TheaLlvmParallelForFn)(int64_t start, int64_t end, void *ctx);
typedef int64_t (*TheaLlvmReduceI64Fn)(int64_t start, int64_t end, void *ctx);
typedef double (*TheaLlvmReduceF64Fn)(int64_t start, int64_t end, void *ctx);
typedef uint64_t (*TheaLlvmReduceU64Fn)(int64_t start, int64_t end, void *ctx);

enum TheaLlvmJobKind {
  THEA_LL_JOB_FOR = 0,
  THEA_LL_JOB_REDUCE_I64 = 1,
  THEA_LL_JOB_REDUCE_F64 = 2,
  THEA_LL_JOB_REDUCE_U64_XOR = 3
};

typedef struct TheaLlvmThreadPool {
  int64_t num_threads;
  int64_t num_workers;
  char pad0[48];

  /* Hot worker-shared state (separate cache lines to avoid false sharing) */
  volatile int64_t generation;
  char pad1[56];
  volatile int64_t next_chunk;
  char pad2[56];
  volatile int64_t active_workers;
  char pad3[56];
  volatile int64_t sleeping_workers;
  volatile int64_t shutdown;
  char pad4[48];

  /* Current job descriptor (immutable during a generation) */
  int64_t job_start;
  int64_t job_end;
  int64_t job_step;
  int64_t job_num_chunks;
  int32_t job_kind;
  int32_t pad5;
  union {
    TheaLlvmParallelForFn fn_for;
    TheaLlvmReduceI64Fn fn_i64;
    TheaLlvmReduceF64Fn fn_f64;
    TheaLlvmReduceU64Fn fn_u64;
  } job_fn;
  void *job_ctx;

  /* Reusable deterministic reduction buffer */
  void *reduce_buf;
  size_t reduce_cap;

  /* Shared-context jobs can publish managed results to the dispatcher. */
  TheaLlvmSlabHeader *finished_slabs;
  TheaLlvmLargeNode *finished_large;

#ifdef _WIN32
  SRWLOCK wake_lock;
  CONDITION_VARIABLE wake_cv;
  SRWLOCK dispatch_lock;
  HANDLE *threads;
#else
  pthread_mutex_t wake_lock;
  pthread_cond_t wake_cv;
  pthread_mutex_t dispatch_lock;
  pthread_t *threads;
#endif
} TheaLlvmThreadPool;

/* Unlike isolated c_thread_entry callbacks, parallel_for and reduce accept
 * caller-owned contexts. Move allocations to the caller's active scope so
 * published values survive the dispatch and its pool. No lock on jobs that
 * allocated nothing. Only dedicated pool threads execute this handoff. */
static void thea_ll_pool_publish_heap(TheaLlvmThreadPool *pool) {
  TheaLlvmTlab *t = &thea_ll_tlab;
  if (!t->slab && !t->large_head) return;
#ifdef _WIN32
  AcquireSRWLockExclusive(&pool->wake_lock);
#else
  pthread_mutex_lock(&pool->wake_lock);
#endif
  if (t->slab) t->slab->high_water = t->cursor;
  while (t->slab) {
    TheaLlvmSlabHeader *s = t->slab;
    t->slab = s->prev;
    --t->slab_count;
    s->prev = pool->finished_slabs;
    pool->finished_slabs = s;
  }
  while (t->large_head) {
    TheaLlvmLargeNode *n = t->large_head;
    t->large_head = n->prev;
    n->prev = pool->finished_large;
    pool->finished_large = n;
  }
#ifdef _WIN32
  ReleaseSRWLockExclusive(&pool->wake_lock);
#else
  pthread_mutex_unlock(&pool->wake_lock);
#endif
}

/* All workers have released their job and the dispatch lock is still held. */
static void thea_ll_pool_adopt_heap(TheaLlvmThreadPool *pool) {
  TheaLlvmTlab *t = &thea_ll_tlab;
  while (pool->finished_slabs) {
    TheaLlvmSlabHeader *s = pool->finished_slabs;
    pool->finished_slabs = s->prev;
    if (t->slab) {
      t->slab->high_water = t->cursor;
      t->prev_slabs_used_bytes += t->cursor - (t->slab->base + THEA_LL_TLAB_HEADER_BYTES);
    }
    s->prev = t->slab;
    t->slab = s;
    ++t->slab_count;
    t->cursor = s->high_water;
    t->end = s->base + s->size;
  }
  while (pool->finished_large) {
    TheaLlvmLargeNode *n = pool->finished_large;
    pool->finished_large = n->prev;
    n->prev = t->large_head;
    t->large_head = n;
    t->large_bytes += (int64_t)n->payload_bytes;
  }
}

int64_t thea_ll_pool_hardware_threads(void) {
#ifdef _WIN32
  DWORD n = GetActiveProcessorCount(ALL_PROCESSOR_GROUPS);
  return n > 0 ? (int64_t)n : 1;
#else
  long n = sysconf(_SC_NPROCESSORS_ONLN);
  return n > 0 ? (int64_t)n : 1;
#endif
}

static void thea_ll_pool_chunk_bounds(int64_t start, int64_t end, uint64_t step,
                                      uint64_t k, int64_t *out_s, int64_t *out_e) {
  uint64_t us = (uint64_t)start + k * step;
  uint64_t rem = (uint64_t)end - us;
  uint64_t ue = rem > step ? (us + step) : (uint64_t)end;
  *out_s = (int64_t)us;
  *out_e = (int64_t)ue;
}

static void thea_ll_pool_run_chunks(TheaLlvmThreadPool *pool) {
  int64_t start = pool->job_start;
  int64_t end = pool->job_end;
  uint64_t step = (uint64_t)pool->job_step;
  int64_t num_chunks = pool->job_num_chunks;
  int32_t kind = pool->job_kind;
  void *ctx = pool->job_ctx;
  void *rbuf = pool->reduce_buf;

  TheaLlvmThreadPool *prev_tls = thea_ll_tls_active_pool;
  thea_ll_tls_active_pool = pool;

  if (kind == THEA_LL_JOB_FOR) {
    TheaLlvmParallelForFn fn = pool->job_fn.fn_for;
    for (;;) {
      int64_t k = thea_ll_atomic_fetch_add_i64(&pool->next_chunk, 1);
      if (k >= num_chunks) break;
      int64_t s = 0, e = 0;
      thea_ll_pool_chunk_bounds(start, end, step, (uint64_t)k, &s, &e);
      fn(s, e, ctx);
    }
  } else if (kind == THEA_LL_JOB_REDUCE_I64) {
    TheaLlvmReduceI64Fn fn = pool->job_fn.fn_i64;
    int64_t *out = (int64_t *)rbuf;
    for (;;) {
      int64_t k = thea_ll_atomic_fetch_add_i64(&pool->next_chunk, 1);
      if (k >= num_chunks) break;
      int64_t s = 0, e = 0;
      thea_ll_pool_chunk_bounds(start, end, step, (uint64_t)k, &s, &e);
      out[k] = fn(s, e, ctx);
    }
  } else if (kind == THEA_LL_JOB_REDUCE_F64) {
    TheaLlvmReduceF64Fn fn = pool->job_fn.fn_f64;
    double *out = (double *)rbuf;
    for (;;) {
      int64_t k = thea_ll_atomic_fetch_add_i64(&pool->next_chunk, 1);
      if (k >= num_chunks) break;
      int64_t s = 0, e = 0;
      thea_ll_pool_chunk_bounds(start, end, step, (uint64_t)k, &s, &e);
      out[k] = fn(s, e, ctx);
    }
  } else {
    TheaLlvmReduceU64Fn fn = pool->job_fn.fn_u64;
    uint64_t *out = (uint64_t *)rbuf;
    for (;;) {
      int64_t k = thea_ll_atomic_fetch_add_i64(&pool->next_chunk, 1);
      if (k >= num_chunks) break;
      int64_t s = 0, e = 0;
      thea_ll_pool_chunk_bounds(start, end, step, (uint64_t)k, &s, &e);
      out[k] = fn(s, e, ctx);
    }
  }

  thea_ll_tls_active_pool = prev_tls;
}

static void thea_ll_pool_worker_loop(TheaLlvmThreadPool *pool) {
  int64_t seen_gen = 0;
  for (;;) {
    int64_t cur_gen = thea_ll_atomic_load_i64(&pool->generation);
    if (cur_gen == seen_gen) {
      int spin = 0;
      while (spin < 2048) {
        if (thea_ll_atomic_load_i64(&pool->shutdown) != 0) return;
        cur_gen = thea_ll_atomic_load_i64(&pool->generation);
        if (cur_gen != seen_gen) break;
        thea_ll_cpu_pause();
        ++spin;
      }
      if (cur_gen == seen_gen) {
#ifdef _WIN32
        AcquireSRWLockExclusive(&pool->wake_lock);
        (void)thea_ll_atomic_fetch_add_i64(&pool->sleeping_workers, 1);
        while (thea_ll_atomic_load_i64(&pool->generation) == seen_gen &&
               thea_ll_atomic_load_i64(&pool->shutdown) == 0) {
          SleepConditionVariableSRW(&pool->wake_cv, &pool->wake_lock, INFINITE, 0);
        }
        (void)thea_ll_atomic_fetch_add_i64(&pool->sleeping_workers, -1);
        ReleaseSRWLockExclusive(&pool->wake_lock);
#else
        pthread_mutex_lock(&pool->wake_lock);
        (void)thea_ll_atomic_fetch_add_i64(&pool->sleeping_workers, 1);
        while (thea_ll_atomic_load_i64(&pool->generation) == seen_gen &&
               thea_ll_atomic_load_i64(&pool->shutdown) == 0) {
          pthread_cond_wait(&pool->wake_cv, &pool->wake_lock);
        }
        (void)thea_ll_atomic_fetch_add_i64(&pool->sleeping_workers, -1);
        pthread_mutex_unlock(&pool->wake_lock);
#endif
        if (thea_ll_atomic_load_i64(&pool->shutdown) != 0) return;
        cur_gen = thea_ll_atomic_load_i64(&pool->generation);
      }
    }
    if (thea_ll_atomic_load_i64(&pool->shutdown) != 0) return;
    seen_gen = cur_gen;
    uint64_t scope = thea_ll_worker_enter();
    thea_ll_pool_run_chunks(pool);
    thea_ll_pool_publish_heap(pool);
    thea_ll_worker_leave(scope);
    (void)thea_ll_atomic_fetch_add_i64(&pool->active_workers, -1);
  }
}

#ifdef _WIN32
static DWORD WINAPI thea_ll_pool_win32_entry(LPVOID param) {
  thea_ll_pool_worker_loop((TheaLlvmThreadPool *)param);
  return 0;
}
#else
static void *thea_ll_pool_posix_entry(void *param) {
  thea_ll_pool_worker_loop((TheaLlvmThreadPool *)param);
  return NULL;
}
#endif

static void thea_ll_pool_ensure_reduce_buf(TheaLlvmThreadPool *pool, size_t num_chunks) {
  if (num_chunks <= pool->reduce_cap) return;
  if (num_chunks > SIZE_MAX / 8u) {
    thea_ll_abort_cstr("thread pool reduce buffer out of memory");
  }
  size_t next_cap = pool->reduce_cap ? pool->reduce_cap : 256u;
  while (next_cap < num_chunks) {
    if (next_cap > (SIZE_MAX / 8u) / 2u) {
      next_cap = num_chunks;
      break;
    }
    next_cap *= 2u;
  }
  void *nbuf = realloc(pool->reduce_buf, next_cap * 8u);
  if (!nbuf) thea_ll_abort_cstr("thread pool reduce buffer out of memory");
  pool->reduce_buf = nbuf;
  pool->reduce_cap = next_cap;
}

void *thea_ll_pool_create(int64_t threads) {
  int64_t n = threads <= 0 ? thea_ll_pool_hardware_threads() : threads;
  if (n < 1) n = 1;
  if (n > 256) n = 256;
  TheaLlvmThreadPool *pool = (TheaLlvmThreadPool *)thea_ll_aligned_alloc_zero(64u, sizeof(*pool));
  if (!pool) thea_ll_abort_cstr("thread_pool_create out of memory");
  pool->num_threads = n;
  pool->num_workers = n - 1;
  pool->reduce_cap = 512u;
  pool->reduce_buf = malloc(pool->reduce_cap * 8u);
  if (!pool->reduce_buf) thea_ll_abort_cstr("thread_pool_create out of memory");
#ifdef _WIN32
  InitializeSRWLock(&pool->wake_lock);
  InitializeConditionVariable(&pool->wake_cv);
  InitializeSRWLock(&pool->dispatch_lock);
  if (pool->num_workers > 0) {
    pool->threads = (HANDLE *)calloc((size_t)pool->num_workers, sizeof(HANDLE));
    if (!pool->threads) thea_ll_abort_cstr("thread_pool_create out of memory");
    for (int64_t i = 0; i < pool->num_workers; ++i) {
      pool->threads[i] = CreateThread(NULL, 8u * 1024u * 1024u, thea_ll_pool_win32_entry, pool, 0, NULL);
      if (!pool->threads[i]) thea_ll_abort_cstr("CreateThread failed");
    }
  }
#else
  pthread_mutex_init(&pool->wake_lock, NULL);
  pthread_cond_init(&pool->wake_cv, NULL);
  pthread_mutex_init(&pool->dispatch_lock, NULL);
  if (pool->num_workers > 0) {
    pool->threads = (pthread_t *)calloc((size_t)pool->num_workers, sizeof(pthread_t));
    if (!pool->threads) thea_ll_abort_cstr("thread_pool_create out of memory");
    pthread_attr_t attr;
    pthread_attr_init(&attr);
    pthread_attr_setstacksize(&attr, 8u * 1024u * 1024u);
    for (int64_t i = 0; i < pool->num_workers; ++i) {
      if (pthread_create(&pool->threads[i], &attr, thea_ll_pool_posix_entry, pool) != 0)
        thea_ll_abort_cstr("pthread_create failed");
    }
    pthread_attr_destroy(&attr);
  }
#endif
  return (void *)pool;
}

static volatile int64_t thea_ll_default_pool_ptr = 0;
static volatile int64_t thea_ll_default_pool_lock = 0;

void *thea_ll_pool_default(void) {
  int64_t cur = thea_ll_atomic_load_i64(&thea_ll_default_pool_ptr);
  if (cur != 0) return (void *)(uintptr_t)cur;
  while (thea_ll_atomic_cmpxchg_i64(&thea_ll_default_pool_lock, 0, 1) != 0) {
    thea_ll_cpu_pause();
  }
  cur = thea_ll_atomic_load_i64(&thea_ll_default_pool_ptr);
  if (cur == 0) {
    void *created = thea_ll_pool_create(0);
    thea_ll_atomic_store_i64(&thea_ll_default_pool_ptr, (int64_t)(uintptr_t)created);
    cur = (int64_t)(uintptr_t)created;
  }
  thea_ll_atomic_store_i64(&thea_ll_default_pool_lock, 0);
  return (void *)(uintptr_t)cur;
}

void thea_ll_pool_destroy(void *pool_ptr) {
  if (!pool_ptr) return;
  if ((int64_t)(uintptr_t)pool_ptr == thea_ll_atomic_load_i64(&thea_ll_default_pool_ptr))
    return;
  TheaLlvmThreadPool *pool = (TheaLlvmThreadPool *)pool_ptr;
  if (pool->num_workers > 0) {
#ifdef _WIN32
    AcquireSRWLockExclusive(&pool->wake_lock);
    thea_ll_atomic_store_i64(&pool->shutdown, 1);
    WakeAllConditionVariable(&pool->wake_cv);
    ReleaseSRWLockExclusive(&pool->wake_lock);
    for (int64_t i = 0; i < pool->num_workers; ++i) {
      WaitForSingleObject(pool->threads[i], INFINITE);
      CloseHandle(pool->threads[i]);
    }
    free(pool->threads);
#else
    pthread_mutex_lock(&pool->wake_lock);
    thea_ll_atomic_store_i64(&pool->shutdown, 1);
    pthread_cond_broadcast(&pool->wake_cv);
    pthread_mutex_unlock(&pool->wake_lock);
    for (int64_t i = 0; i < pool->num_workers; ++i) {
      pthread_join(pool->threads[i], NULL);
    }
    free(pool->threads);
#endif
  }
#ifndef _WIN32
  pthread_cond_destroy(&pool->wake_cv);
  pthread_mutex_destroy(&pool->wake_lock);
  pthread_mutex_destroy(&pool->dispatch_lock);
#endif
  free(pool->reduce_buf);
#ifdef _WIN32
  _aligned_free(pool);
#else
  free(pool);
#endif
}

int64_t thea_ll_pool_size(void *pool_ptr) {
  TheaLlvmThreadPool *pool = pool_ptr ? (TheaLlvmThreadPool *)pool_ptr
                                      : (TheaLlvmThreadPool *)thea_ll_pool_default();
  return pool->num_threads;
}

static uint64_t thea_ll_pool_effective_step(uint64_t n, int64_t chunk) {
  if (chunk > 0) return (uint64_t)chunk;
  return (n - 1u) / 256u + 1u;
}

static int64_t thea_ll_pool_plan_chunks(int64_t start, int64_t end, int64_t chunk,
                                        uint64_t *out_step) {
  uint64_t n = (uint64_t)end - (uint64_t)start;
  uint64_t step = thea_ll_pool_effective_step(n, chunk);
  uint64_t num_chunks = (n - 1u) / step + 1u;
  /* Reserve headroom for up to 256 workers incrementing next_chunk past the end. */
  if (num_chunks > (uint64_t)(INT64_MAX - 256)) {
    thea_ll_abort_cstr("parallel chunk count overflow");
  }
  *out_step = step;
  return (int64_t)num_chunks;
}

static void thea_ll_pool_dispatch(TheaLlvmThreadPool *pool, int64_t start, int64_t end,
                                  uint64_t step, int64_t num_chunks, int32_t kind,
                                  void *fn_ptr, void *ctx) {
  pool->job_start = start;
  pool->job_end = end;
  pool->job_step = (int64_t)step;
  pool->job_num_chunks = num_chunks;
  pool->job_kind = kind;
  if (kind == THEA_LL_JOB_FOR) {
    TheaLlvmParallelForFn fn;
    memcpy(&fn, &fn_ptr, sizeof(fn));
    pool->job_fn.fn_for = fn;
  } else if (kind == THEA_LL_JOB_REDUCE_I64) {
    TheaLlvmReduceI64Fn fn;
    memcpy(&fn, &fn_ptr, sizeof(fn));
    pool->job_fn.fn_i64 = fn;
  } else if (kind == THEA_LL_JOB_REDUCE_F64) {
    TheaLlvmReduceF64Fn fn;
    memcpy(&fn, &fn_ptr, sizeof(fn));
    pool->job_fn.fn_f64 = fn;
  } else {
    TheaLlvmReduceU64Fn fn;
    memcpy(&fn, &fn_ptr, sizeof(fn));
    pool->job_fn.fn_u64 = fn;
  }
  pool->job_ctx = ctx;

  if (pool->num_workers <= 0 || num_chunks <= 1 || thea_ll_tls_active_pool == pool) {
    thea_ll_atomic_store_i64(&pool->next_chunk, 0);
    thea_ll_pool_run_chunks(pool);
    return;
  }

  thea_ll_atomic_store_i64(&pool->next_chunk, 0);
  thea_ll_atomic_store_i64(&pool->active_workers, pool->num_workers);
  (void)thea_ll_atomic_fetch_add_i64(&pool->generation, 1);

  if (thea_ll_atomic_load_i64(&pool->sleeping_workers) > 0) {
#ifdef _WIN32
    AcquireSRWLockExclusive(&pool->wake_lock);
    WakeAllConditionVariable(&pool->wake_cv);
    ReleaseSRWLockExclusive(&pool->wake_lock);
#else
    pthread_mutex_lock(&pool->wake_lock);
    pthread_cond_broadcast(&pool->wake_cv);
    pthread_mutex_unlock(&pool->wake_lock);
#endif
  }

  /* Main thread participates as worker 0 */
  thea_ll_pool_run_chunks(pool);

  while (thea_ll_atomic_load_i64(&pool->active_workers) > 0) {
    thea_ll_cpu_pause();
  }
  thea_ll_pool_adopt_heap(pool);
}

void thea_ll_pool_parallel_for(void *pool_ptr, int64_t start, int64_t end, int64_t chunk,
                               void (*fn)(int64_t, int64_t, void *), void *ctx) {
  if (end <= start) return;
  TheaLlvmThreadPool *pool = pool_ptr ? (TheaLlvmThreadPool *)pool_ptr
                                      : (TheaLlvmThreadPool *)thea_ll_pool_default();
  uint64_t step = 0;
  int64_t num_chunks = thea_ll_pool_plan_chunks(start, end, chunk, &step);
  if (pool->num_workers <= 0 || num_chunks <= 1 || thea_ll_tls_active_pool == pool) {
    for (int64_t k = 0; k < num_chunks; ++k) {
      int64_t s = 0, e = 0;
      thea_ll_pool_chunk_bounds(start, end, step, (uint64_t)k, &s, &e);
      fn(s, e, ctx);
    }
    return;
  }
  void *fn_raw = NULL;
  memcpy(&fn_raw, &fn, sizeof(fn));
#ifdef _WIN32
  AcquireSRWLockExclusive(&pool->dispatch_lock);
  thea_ll_pool_dispatch(pool, start, end, step, num_chunks, THEA_LL_JOB_FOR, fn_raw, ctx);
  ReleaseSRWLockExclusive(&pool->dispatch_lock);
#else
  pthread_mutex_lock(&pool->dispatch_lock);
  thea_ll_pool_dispatch(pool, start, end, step, num_chunks, THEA_LL_JOB_FOR, fn_raw, ctx);
  pthread_mutex_unlock(&pool->dispatch_lock);
#endif
}

int64_t thea_ll_pool_reduce_i64(void *pool_ptr, int64_t start, int64_t end, int64_t chunk,
                                int64_t (*fn)(int64_t, int64_t, void *), void *ctx) {
  if (end <= start) return 0;
  TheaLlvmThreadPool *pool = pool_ptr ? (TheaLlvmThreadPool *)pool_ptr
                                      : (TheaLlvmThreadPool *)thea_ll_pool_default();
  uint64_t step = 0;
  int64_t num_chunks = thea_ll_pool_plan_chunks(start, end, chunk, &step);
  if ((uint64_t)num_chunks > (uint64_t)(SIZE_MAX / sizeof(int64_t))) {
    thea_ll_abort_cstr("parallel_reduce out of memory");
  }
  if (thea_ll_tls_active_pool == pool || pool->num_workers <= 0 || num_chunks <= 1) {
    int64_t *buf = (int64_t *)malloc((size_t)num_chunks * sizeof(int64_t));
    if (!buf) thea_ll_abort_cstr("parallel_reduce out of memory");
    for (int64_t k = 0; k < num_chunks; ++k) {
      int64_t s = 0, e = 0;
      thea_ll_pool_chunk_bounds(start, end, step, (uint64_t)k, &s, &e);
      buf[k] = fn(s, e, ctx);
    }
    for (size_t stride = 1; stride < (size_t)num_chunks; stride <<= 1) {
      for (size_t i = 0; i + stride < (size_t)num_chunks; i += (stride << 1))
        buf[i] = (int64_t)((uint64_t)buf[i] + (uint64_t)buf[i + stride]);
    }
    int64_t result = buf[0];
    free(buf);
    return result;
  }
  void *fn_raw = NULL;
  memcpy(&fn_raw, &fn, sizeof(fn));
#ifdef _WIN32
  AcquireSRWLockExclusive(&pool->dispatch_lock);
#else
  pthread_mutex_lock(&pool->dispatch_lock);
#endif
  thea_ll_pool_ensure_reduce_buf(pool, (size_t)num_chunks);
  thea_ll_pool_dispatch(pool, start, end, step, num_chunks, THEA_LL_JOB_REDUCE_I64, fn_raw, ctx);
  int64_t *buf = (int64_t *)pool->reduce_buf;
  for (size_t stride = 1; stride < (size_t)num_chunks; stride <<= 1) {
    for (size_t i = 0; i + stride < (size_t)num_chunks; i += (stride << 1))
      buf[i] = (int64_t)((uint64_t)buf[i] + (uint64_t)buf[i + stride]);
  }
  int64_t result = buf[0];
#ifdef _WIN32
  ReleaseSRWLockExclusive(&pool->dispatch_lock);
#else
  pthread_mutex_unlock(&pool->dispatch_lock);
#endif
  return result;
}

double thea_ll_pool_reduce_f64(void *pool_ptr, int64_t start, int64_t end, int64_t chunk,
                               double (*fn)(int64_t, int64_t, void *), void *ctx) {
  if (end <= start) return 0.0;
  TheaLlvmThreadPool *pool = pool_ptr ? (TheaLlvmThreadPool *)pool_ptr
                                      : (TheaLlvmThreadPool *)thea_ll_pool_default();
  uint64_t step = 0;
  int64_t num_chunks = thea_ll_pool_plan_chunks(start, end, chunk, &step);
  if ((uint64_t)num_chunks > (uint64_t)(SIZE_MAX / sizeof(double))) {
    thea_ll_abort_cstr("parallel_reduce out of memory");
  }
  if (thea_ll_tls_active_pool == pool || pool->num_workers <= 0 || num_chunks <= 1) {
    double *buf = (double *)malloc((size_t)num_chunks * sizeof(double));
    if (!buf) thea_ll_abort_cstr("parallel_reduce out of memory");
    for (int64_t k = 0; k < num_chunks; ++k) {
      int64_t s = 0, e = 0;
      thea_ll_pool_chunk_bounds(start, end, step, (uint64_t)k, &s, &e);
      buf[k] = fn(s, e, ctx);
    }
    for (size_t stride = 1; stride < (size_t)num_chunks; stride <<= 1) {
      for (size_t i = 0; i + stride < (size_t)num_chunks; i += (stride << 1))
        buf[i] = buf[i] + buf[i + stride];
    }
    double result = buf[0];
    free(buf);
    return result;
  }
  void *fn_raw = NULL;
  memcpy(&fn_raw, &fn, sizeof(fn));
#ifdef _WIN32
  AcquireSRWLockExclusive(&pool->dispatch_lock);
#else
  pthread_mutex_lock(&pool->dispatch_lock);
#endif
  thea_ll_pool_ensure_reduce_buf(pool, (size_t)num_chunks);
  thea_ll_pool_dispatch(pool, start, end, step, num_chunks, THEA_LL_JOB_REDUCE_F64, fn_raw, ctx);
  double *buf = (double *)pool->reduce_buf;
  for (size_t stride = 1; stride < (size_t)num_chunks; stride <<= 1) {
    for (size_t i = 0; i + stride < (size_t)num_chunks; i += (stride << 1))
      buf[i] = buf[i] + buf[i + stride];
  }
  double result = buf[0];
#ifdef _WIN32
  ReleaseSRWLockExclusive(&pool->dispatch_lock);
#else
  pthread_mutex_unlock(&pool->dispatch_lock);
#endif
  return result;
}

uint64_t thea_ll_pool_reduce_u64_xor(void *pool_ptr, int64_t start, int64_t end, int64_t chunk,
                                     uint64_t (*fn)(int64_t, int64_t, void *), void *ctx) {
  if (end <= start) return 0;
  TheaLlvmThreadPool *pool = pool_ptr ? (TheaLlvmThreadPool *)pool_ptr
                                      : (TheaLlvmThreadPool *)thea_ll_pool_default();
  uint64_t step = 0;
  int64_t num_chunks = thea_ll_pool_plan_chunks(start, end, chunk, &step);
  if ((uint64_t)num_chunks > (uint64_t)(SIZE_MAX / sizeof(uint64_t))) {
    thea_ll_abort_cstr("parallel_reduce out of memory");
  }
  if (thea_ll_tls_active_pool == pool || pool->num_workers <= 0 || num_chunks <= 1) {
    uint64_t *buf = (uint64_t *)malloc((size_t)num_chunks * sizeof(uint64_t));
    if (!buf) thea_ll_abort_cstr("parallel_reduce out of memory");
    for (int64_t k = 0; k < num_chunks; ++k) {
      int64_t s = 0, e = 0;
      thea_ll_pool_chunk_bounds(start, end, step, (uint64_t)k, &s, &e);
      buf[k] = fn(s, e, ctx);
    }
    for (size_t stride = 1; stride < (size_t)num_chunks; stride <<= 1) {
      for (size_t i = 0; i + stride < (size_t)num_chunks; i += (stride << 1))
        buf[i] ^= buf[i + stride];
    }
    uint64_t result = buf[0];
    free(buf);
    return result;
  }
  void *fn_raw = NULL;
  memcpy(&fn_raw, &fn, sizeof(fn));
#ifdef _WIN32
  AcquireSRWLockExclusive(&pool->dispatch_lock);
#else
  pthread_mutex_lock(&pool->dispatch_lock);
#endif
  thea_ll_pool_ensure_reduce_buf(pool, (size_t)num_chunks);
  thea_ll_pool_dispatch(pool, start, end, step, num_chunks, THEA_LL_JOB_REDUCE_U64_XOR, fn_raw, ctx);
  uint64_t *buf = (uint64_t *)pool->reduce_buf;
  for (size_t stride = 1; stride < (size_t)num_chunks; stride <<= 1) {
    for (size_t i = 0; i + stride < (size_t)num_chunks; i += (stride << 1))
      buf[i] ^= buf[i + stride];
  }
  uint64_t result = buf[0];
#ifdef _WIN32
  ReleaseSRWLockExclusive(&pool->dispatch_lock);
#else
  pthread_mutex_unlock(&pool->dispatch_lock);
#endif
  return result;
}
