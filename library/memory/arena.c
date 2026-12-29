#if !defined(_WIN32)
#define _POSIX_C_SOURCE 200809L
#endif

#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#if defined(_WIN32)
#include <malloc.h>
#endif

/*
 * Lock-free, off-heap, zero-GC-pause bump allocator (LinearArena) and flat
 * typed mutable buffers (MutF32Buffer / MutU32Buffer / MutU8Buffer).
 *
 * Zero global mutexes, zero global handle tables, zero GC scanning overhead.
 * Arenas and buffers are owned by a single thread at a time (or externally
 * synchronized by the engine's frame/job graph).
 */

#define THEA_ARENA_MIN_BLOCK_SIZE ((size_t)64)
#define THEA_ARENA_BLOCK_ALIGN    ((size_t)64)

static void *thea_aligned_alloc_bytes(size_t alignment, size_t size) {
  if (alignment < sizeof(void *)) alignment = sizeof(void *);
  if (size == 0) size = alignment;
#if defined(_WIN32)
  return _aligned_malloc(size, alignment);
#else
  void *ptr = NULL;
  if (posix_memalign(&ptr, alignment, size) != 0) return NULL;
  return ptr;
#endif
}

static void thea_aligned_free_bytes(void *ptr) {
  if (!ptr) return;
#if defined(_WIN32)
  _aligned_free(ptr);
#else
  free(ptr);
#endif
}

static int thea_is_power_of_two(size_t x) {
  return x != 0 && (x & (x - 1)) == 0;
}

static size_t thea_align_up(size_t value, size_t alignment) {
  return (value + alignment - 1u) & ~(alignment - 1u);
}

typedef struct TheaArenaBlock {
  uint8_t *data;
  size_t capacity;
  size_t used;
} TheaArenaBlock;

typedef struct TheaLinearArena {
  TheaArenaBlock *blocks;
  size_t block_count;
  size_t block_cap;
  size_t current_block;
  size_t default_block_size;
  int growable;
} TheaLinearArena;

static int thea_arena_push_block(TheaLinearArena *arena, size_t min_capacity) {
  size_t cap = arena->default_block_size;
  if (min_capacity > cap) cap = min_capacity;
  if (cap < THEA_ARENA_MIN_BLOCK_SIZE) cap = THEA_ARENA_MIN_BLOCK_SIZE;
  cap = thea_align_up(cap, THEA_ARENA_BLOCK_ALIGN);

  if (arena->block_count == arena->block_cap) {
    size_t next_cap = arena->block_cap == 0 ? 4 : arena->block_cap * 2;
    if (next_cap > SIZE_MAX / sizeof(TheaArenaBlock)) return 0;
    TheaArenaBlock *next = (TheaArenaBlock *)realloc(
        arena->blocks, next_cap * sizeof(TheaArenaBlock));
    if (!next) return 0;
    arena->blocks = next;
    arena->block_cap = next_cap;
  }

  uint8_t *mem = (uint8_t *)thea_aligned_alloc_bytes(THEA_ARENA_BLOCK_ALIGN, cap);
  if (!mem) return 0;

  TheaArenaBlock *blk = &arena->blocks[arena->block_count++];
  blk->data = mem;
  blk->capacity = cap;
  blk->used = 0;
  return 1;
}

uint64_t thea_arena_create(int64_t initial_capacity, int64_t growable) {
  if (initial_capacity < 0) return 0;
  size_t cap = (size_t)initial_capacity;
  if (cap < THEA_ARENA_MIN_BLOCK_SIZE) cap = THEA_ARENA_MIN_BLOCK_SIZE;
  if (cap > SIZE_MAX - THEA_ARENA_BLOCK_ALIGN) return 0;
  cap = thea_align_up(cap, THEA_ARENA_BLOCK_ALIGN);

  TheaLinearArena *arena = (TheaLinearArena *)malloc(sizeof(TheaLinearArena));
  if (!arena) return 0;
  arena->blocks = NULL;
  arena->block_count = 0;
  arena->block_cap = 0;
  arena->current_block = 0;
  arena->default_block_size = cap;
  arena->growable = growable != 0 ? 1 : 0;

  if (!thea_arena_push_block(arena, cap)) {
    free(arena->blocks);
    free(arena);
    return 0;
  }
  return (uint64_t)(uintptr_t)arena;
}

void thea_arena_destroy(uint64_t handle) {
  if (handle == 0) return;
  TheaLinearArena *arena = (TheaLinearArena *)(uintptr_t)handle;
  for (size_t i = 0; i < arena->block_count; ++i) {
    thea_aligned_free_bytes(arena->blocks[i].data);
  }
  free(arena->blocks);
  free(arena);
}

static uint8_t *thea_arena_alloc_slow(TheaLinearArena *arena, size_t size, size_t align) {
  /* Check already-allocated recycled blocks first (zero OS mallocs after reset). */
  for (size_t i = arena->current_block + 1; i < arena->block_count; ++i) {
    TheaArenaBlock *blk = &arena->blocks[i];
    size_t aligned = thea_align_up((size_t)(uintptr_t)blk->data, align) -
                     (size_t)(uintptr_t)blk->data;
    if (aligned <= blk->capacity && size <= blk->capacity - aligned) {
      arena->current_block = i;
      blk->used = aligned + size;
      return blk->data + aligned;
    }
  }

  if (!arena->growable) return NULL;
  size_t extra = align > THEA_ARENA_BLOCK_ALIGN ? align : 0;
  if (size > SIZE_MAX - extra) return NULL;
  if (!thea_arena_push_block(arena, size + extra)) return NULL;

  arena->current_block = arena->block_count - 1;
  TheaArenaBlock *blk = &arena->blocks[arena->current_block];
  size_t aligned = thea_align_up((size_t)(uintptr_t)blk->data, align) -
                   (size_t)(uintptr_t)blk->data;
  if (aligned > blk->capacity || size > blk->capacity - aligned) return NULL;
  blk->used = aligned + size;
  return blk->data + aligned;
}

uint64_t thea_arena_alloc(uint64_t handle, int64_t size, int64_t align) {
  if (handle == 0 || size < 0 || align <= 0) return 0;
  size_t sz = (size_t)size;
  size_t al = (size_t)align;
  if (!thea_is_power_of_two(al) || al > 65536u) return 0;

  TheaLinearArena *arena = (TheaLinearArena *)(uintptr_t)handle;
  TheaArenaBlock *blk = &arena->blocks[arena->current_block];

  uintptr_t base = (uintptr_t)blk->data;
  uintptr_t cur = base + blk->used;
  uintptr_t aligned_addr = (cur + (al - 1u)) & ~((uintptr_t)al - 1u);
  size_t aligned_off = (size_t)(aligned_addr - base);

  if (aligned_off <= blk->capacity && sz <= blk->capacity - aligned_off) {
    blk->used = aligned_off + sz;
    return (uint64_t)aligned_addr;
  }

  uint8_t *slow = thea_arena_alloc_slow(arena, sz, al);
  return (uint64_t)(uintptr_t)slow;
}

uint64_t thea_arena_alloc_zeroed(uint64_t handle, int64_t size, int64_t align) {
  uint64_t ptr = thea_arena_alloc(handle, size, align);
  if (ptr != 0 && size > 0) {
    memset((void *)(uintptr_t)ptr, 0, (size_t)size);
  }
  return ptr;
}

void thea_arena_reset(uint64_t handle) {
  if (handle == 0) return;
  TheaLinearArena *arena = (TheaLinearArena *)(uintptr_t)handle;
  for (size_t i = 0; i <= arena->current_block && i < arena->block_count; ++i) {
    arena->blocks[i].used = 0;
  }
  arena->current_block = 0;
}

uint64_t thea_arena_mark(uint64_t handle) {
  if (handle == 0) return 0;
  TheaLinearArena *arena = (TheaLinearArena *)(uintptr_t)handle;
  size_t blk = arena->current_block;
  size_t off = arena->blocks[blk].used;
  return (((uint64_t)blk & 0xFFFFULL) << 48) | ((uint64_t)off & 0x0000FFFFFFFFFFFFULL);
}

void thea_arena_rewind(uint64_t handle, uint64_t mark) {
  if (handle == 0) return;
  TheaLinearArena *arena = (TheaLinearArena *)(uintptr_t)handle;
  size_t blk = (size_t)((mark >> 48) & 0xFFFFULL);
  size_t off = (size_t)(mark & 0x0000FFFFFFFFFFFFULL);
  if (blk >= arena->block_count) return;
  if (off > arena->blocks[blk].capacity) return;
  for (size_t i = blk + 1; i <= arena->current_block && i < arena->block_count; ++i) {
    arena->blocks[i].used = 0;
  }
  arena->current_block = blk;
  arena->blocks[blk].used = off;
}

int64_t thea_arena_used(uint64_t handle) {
  if (handle == 0) return 0;
  TheaLinearArena *arena = (TheaLinearArena *)(uintptr_t)handle;
  size_t total = 0;
  for (size_t i = 0; i <= arena->current_block && i < arena->block_count; ++i) {
    total += arena->blocks[i].used;
  }
  return (int64_t)total;
}

int64_t thea_arena_capacity(uint64_t handle) {
  if (handle == 0) return 0;
  TheaLinearArena *arena = (TheaLinearArena *)(uintptr_t)handle;
  size_t total = 0;
  for (size_t i = 0; i < arena->block_count; ++i) {
    total += arena->blocks[i].capacity;
  }
  return (int64_t)total;
}

int64_t thea_arena_block_count(uint64_t handle) {
  if (handle == 0) return 0;
  TheaLinearArena *arena = (TheaLinearArena *)(uintptr_t)handle;
  return (int64_t)arena->block_count;
}

/* ============================================================================
 * Lock-free flat typed engine buffers (zero global mutex, direct pointer I/O)
 * ============================================================================ */

uint64_t thea_buf_alloc_zeroed(int64_t byte_len, int64_t align) {
  if (byte_len < 0 || align <= 0) return 0;
  size_t al = (size_t)align;
  if (!thea_is_power_of_two(al) || al > 65536u) return 0;
  size_t sz = (size_t)byte_len;
  size_t alloc_sz = sz > 0 ? sz : al;
  void *ptr = thea_aligned_alloc_bytes(al, alloc_sz);
  if (!ptr) return 0;
  memset(ptr, 0, alloc_sz);
  return (uint64_t)(uintptr_t)ptr;
}

void thea_buf_free(uint64_t ptr) {
  thea_aligned_free_bytes((void *)(uintptr_t)ptr);
}

float thea_buf_get_f32(uint64_t ptr, int64_t index) {
  const float *data = (const float *)(uintptr_t)ptr;
  return data[(size_t)index];
}

void thea_buf_set_f32(uint64_t ptr, int64_t index, float value) {
  float *data = (float *)(uintptr_t)ptr;
  data[(size_t)index] = value;
}

void thea_buf_fill_f32(uint64_t ptr, int64_t count, float value) {
  if (ptr == 0 || count <= 0) return;
  float *data = (float *)(uintptr_t)ptr;
  size_t n = (size_t)count;
  for (size_t i = 0; i < n; ++i) data[i] = value;
}

int64_t thea_buf_get_u32(uint64_t ptr, int64_t index) {
  const uint32_t *data = (const uint32_t *)(uintptr_t)ptr;
  return (int64_t)data[(size_t)index];
}

void thea_buf_set_u32(uint64_t ptr, int64_t index, uint32_t value) {
  uint32_t *data = (uint32_t *)(uintptr_t)ptr;
  data[(size_t)index] = value;
}

void thea_buf_fill_u32(uint64_t ptr, int64_t count, uint32_t value) {
  if (ptr == 0 || count <= 0) return;
  uint32_t *data = (uint32_t *)(uintptr_t)ptr;
  size_t n = (size_t)count;
  for (size_t i = 0; i < n; ++i) data[i] = value;
}

int64_t thea_buf_get_u8(uint64_t ptr, int64_t index) {
  const uint8_t *data = (const uint8_t *)(uintptr_t)ptr;
  return (int64_t)data[(size_t)index];
}

void thea_buf_set_u8(uint64_t ptr, int64_t index, int64_t value) {
  uint8_t *data = (uint8_t *)(uintptr_t)ptr;
  data[(size_t)index] = (uint8_t)value;
}

void thea_buf_fill_u8(uint64_t ptr, int64_t count, int64_t value) {
  if (ptr == 0 || count <= 0) return;
  memset((void *)(uintptr_t)ptr, (int)(value & 0xFF), (size_t)count);
}

void thea_buf_copy_bytes(uint64_t dst_ptr, uint64_t src_ptr, int64_t byte_len) {
  if (dst_ptr == 0 || src_ptr == 0 || byte_len <= 0) return;
  memcpy((void *)(uintptr_t)dst_ptr, (const void *)(uintptr_t)src_ptr, (size_t)byte_len);
}
