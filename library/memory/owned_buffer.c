/* Native storage behind stdlib.memory.owned_buffer's opaque capabilities.
 * Tokens are (generation, slot), never addresses. Registry metadata is a
 * bounded high-water cache; every buffer payload is freed at scope exit.
 */
#include <stdint.h>
#include <stddef.h>
#include <stdlib.h>
#include <string.h>
#ifdef _WIN32
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
#else
#include <pthread.h>
#endif
#include <limits.h>

enum { OWNED_FREE = 0, OWNED_OWNER = 1, OWNED_READ = 2, OWNED_MUT = 3, OWNED_RETIRED = 4 };
enum { OWNED_CLOSED = -1, OWNED_BOUNDS = -2, OWNED_BUSY = -3, OWNED_READONLY = -4, OWNED_ALLOCATION = -5 };

typedef struct {
    uint32_t generation;
    uint32_t kind;
    uint32_t owner_index;
    uint32_t owner_generation;
    size_t start;
    size_t length;
    uint8_t *data;
    uint64_t readers;
    uint64_t writer;
    uint64_t parent;  /* Token of an immediate enclosing borrow, or zero. */
    uint32_t children;
} OwnedEntry;

#ifdef _WIN32
static SRWLOCK owned_lock = SRWLOCK_INIT;
#define OWNED_LOCK() AcquireSRWLockExclusive(&owned_lock)
#define OWNED_UNLOCK() ReleaseSRWLockExclusive(&owned_lock)
#else
static pthread_mutex_t owned_lock = PTHREAD_MUTEX_INITIALIZER;
#define OWNED_LOCK() pthread_mutex_lock(&owned_lock)
#define OWNED_UNLOCK() pthread_mutex_unlock(&owned_lock)
#endif
static OwnedEntry *owned_entries;
static size_t owned_capacity;
static int64_t owned_buffers;
static int64_t owned_bytes;
static int64_t owned_borrows;

static uint64_t owned_token(size_t index) {
    return ((uint64_t)owned_entries[index].generation << 32) | (uint64_t)(index + 1);
}

static OwnedEntry *owned_lookup(uint64_t token) {
    uint32_t number = (uint32_t)token;
    uint32_t generation = (uint32_t)(token >> 32);
    if (!number || !generation || (size_t)number > owned_capacity) return NULL;
    OwnedEntry *entry = &owned_entries[(size_t)number - 1];
    if (entry->generation != generation || entry->kind == OWNED_FREE || entry->kind == OWNED_RETIRED) return NULL;
    return entry;
}

static size_t owned_slot(void) {
    for (size_t i = 0; i < owned_capacity; ++i) {
        if (owned_entries[i].kind == OWNED_FREE) return i;
    }
    size_t next = owned_capacity ? owned_capacity * 2 : 16;
    if (next <= owned_capacity || next > UINT32_MAX || next > SIZE_MAX / sizeof(OwnedEntry)) return SIZE_MAX;
    OwnedEntry *entries = realloc(owned_entries, next * sizeof(OwnedEntry));
    if (!entries) return SIZE_MAX;
    memset(entries + owned_capacity, 0, (next - owned_capacity) * sizeof(OwnedEntry));
    for (size_t i = owned_capacity; i < next; ++i) entries[i].generation = 1;
    size_t index = owned_capacity;
    owned_entries = entries;
    owned_capacity = next;
    return index;
}

static void owned_release(OwnedEntry *entry) {
    uint32_t generation = entry->generation;
    memset(entry, 0, sizeof(*entry));
    if (generation == UINT32_MAX) {
        entry->generation = generation;
        entry->kind = OWNED_RETIRED; /* Old capabilities can never resurrect. */
    } else {
        entry->generation = generation + 1;
    }
}

static OwnedEntry *owned_storage(OwnedEntry *entry) {
    if (!entry) return NULL;
    if (entry->kind == OWNED_OWNER) return entry;
    if (entry->kind != OWNED_READ && entry->kind != OWNED_MUT) return NULL;
    if ((size_t)entry->owner_index >= owned_capacity) return NULL;
    OwnedEntry *owner = &owned_entries[entry->owner_index];
    if (owner->kind != OWNED_OWNER || owner->generation != entry->owner_generation) return NULL;
    return owner;
}

static int owned_access(OwnedEntry *entry, uint64_t token, int write, OwnedEntry **storage) {
    OwnedEntry *owner = owned_storage(entry);
    if (!owner) return OWNED_CLOSED;
    if (entry->kind == OWNED_OWNER) {
        if (owner->writer || (write && owner->readers)) return OWNED_BUSY;
    } else if (entry->kind == OWNED_READ) {
        if (write) return OWNED_READONLY;
        if (owner->writer || !owner->readers) return OWNED_CLOSED;
    } else if (owner->writer != token) {
        return entry->children ? OWNED_BUSY : OWNED_CLOSED;
    }
    *storage = owner;
    return 0;
}

uint64_t thea_owned_open(int64_t count) {
    if (count < 0 || (uint64_t)count > SIZE_MAX) return 0;
    OWNED_LOCK();
    if (count > INT64_MAX - owned_bytes) { OWNED_UNLOCK(); return 0; }
    size_t index = owned_slot();
    if (index == SIZE_MAX) { OWNED_UNLOCK(); return 0; }
    uint8_t *data = calloc(count ? (size_t)count : 1, 1);
    if (!data) { OWNED_UNLOCK(); return 0; }
    OwnedEntry *entry = &owned_entries[index];
    entry->kind = OWNED_OWNER;
    entry->length = (size_t)count;
    entry->data = data;
    ++owned_buffers;
    owned_bytes += count;
    uint64_t token = owned_token(index);
    OWNED_UNLOCK();
    return token;
}

int64_t thea_owned_length(uint64_t token) {
    OWNED_LOCK();
    OwnedEntry *entry = owned_lookup(token);
    int64_t result = OWNED_CLOSED;
    if (owned_storage(entry)) {
        result = entry->kind == OWNED_MUT && entry->children ? OWNED_BUSY : (int64_t)entry->length;
    }
    OWNED_UNLOCK();
    return result;
}

int64_t thea_owned_read(uint64_t token, int64_t index) {
    OWNED_LOCK();
    OwnedEntry *entry = owned_lookup(token), *owner = NULL;
    int code = owned_access(entry, token, 0, &owner);
    int64_t result = code;
    if (!code) {
        if (index < 0 || (uint64_t)index >= entry->length) result = OWNED_BOUNDS;
        else result = owner->data[entry->start + (size_t)index];
    }
    OWNED_UNLOCK();
    return result;
}

int64_t thea_owned_write(uint64_t token, int64_t index, int64_t value) {
    OWNED_LOCK();
    OwnedEntry *entry = owned_lookup(token), *owner = NULL;
    int code = owned_access(entry, token, 1, &owner);
    if (!code) {
        if (index < 0 || (uint64_t)index >= entry->length || value < 0 || value > 255) code = OWNED_BOUNDS;
        else owner->data[entry->start + (size_t)index] = (uint8_t)value;
    }
    OWNED_UNLOCK();
    return code;
}

int64_t thea_owned_fill(uint64_t token, int64_t value) {
    OWNED_LOCK();
    OwnedEntry *entry = owned_lookup(token), *owner = NULL;
    int code = owned_access(entry, token, 1, &owner);
    if (!code) {
        if (value < 0 || value > 255) code = OWNED_BOUNDS;
        else if (entry->length) memset(owner->data + entry->start, (int)value, entry->length);
    }
    OWNED_UNLOCK();
    return code;
}

static int owned_range(OwnedEntry *entry, int64_t start, int64_t count) {
    return start >= 0 && count >= 0 &&
           (uint64_t)start <= entry->length && (uint64_t)count <= entry->length - (size_t)start;
}

/* Called with the lock held, after checking permissions and the parent range.
 * start is relative to the root storage. No view owns or allocates payload. */
static uint64_t owned_view(uint32_t owner_index, uint64_t parent, size_t start, size_t count, int writable) {
    size_t index = owned_slot(); /* realloc may move every entry. */
    if (index == SIZE_MAX) return 0;
    OwnedEntry *owner = &owned_entries[owner_index];
    OwnedEntry *entry = &owned_entries[index];
    entry->kind = writable ? OWNED_MUT : OWNED_READ;
    entry->owner_index = owner_index;
    entry->owner_generation = owner->generation;
    entry->start = start;
    entry->length = count;
    entry->parent = parent;
    if (parent) ++owned_entries[(uint32_t)parent - 1].children;
    uint64_t result = owned_token(index);
    if (writable) owner->writer = result; else ++owner->readers;
    ++owned_borrows;
    return result;
}

uint64_t thea_owned_borrow(uint64_t token, int64_t start, int64_t count, int64_t mutable) {
    OWNED_LOCK();
    OwnedEntry *owner = owned_lookup(token);
    uint64_t result = 0;
    if (owner && owner->kind == OWNED_OWNER && owned_range(owner, start, count) &&
        !owner->writer && (mutable ? !owner->readers : owner->readers < UINT64_MAX)) {
        result = owned_view((uint32_t)token - 1, 0, (size_t)start, (size_t)count, mutable != 0);
    }
    OWNED_UNLOCK();
    return result;
}

uint64_t thea_owned_reborrow(uint64_t token, int64_t start, int64_t count, int64_t mutable) {
    if (mutable != 0 && mutable != 1) return 0;
    OWNED_LOCK();
    OwnedEntry *parent = owned_lookup(token), *owner = NULL;
    uint64_t result = 0;
    if (parent && parent->kind == (mutable ? OWNED_MUT : OWNED_READ) &&
        owned_access(parent, token, mutable != 0, &owner) == 0 &&
        owned_range(parent, start, count) && (mutable || owner->readers < UINT64_MAX)) {
        // The child fits in the parent, and the parent is inside the owner.
        // The checked, owner-relative offset cannot escape or overflow.
        result = owned_view(parent->owner_index, token, parent->start + (size_t)start, (size_t)count, mutable != 0);
    }
    OWNED_UNLOCK();
    return result;
}

int64_t thea_owned_end(uint64_t token) {
    OWNED_LOCK();
    OwnedEntry *entry = owned_lookup(token), *owner = owned_storage(entry);
    if (!entry || !owner || (entry->kind != OWNED_READ && entry->kind != OWNED_MUT)) {
        OWNED_UNLOCK(); return OWNED_CLOSED;
    }
    if (entry->children) { OWNED_UNLOCK(); return OWNED_BUSY; }
    if ((entry->kind == OWNED_MUT && owner->writer != token) ||
        (entry->kind == OWNED_READ && (owner->writer || !owner->readers))) {
        OWNED_UNLOCK(); return OWNED_CLOSED;
    }
    if (entry->parent) {
        OwnedEntry *parent = owned_lookup(entry->parent);
        if (!parent || parent->kind != entry->kind || !parent->children || owned_storage(parent) != owner) {
            OWNED_UNLOCK(); return OWNED_CLOSED;
        }
        --parent->children;
    }
    // The active mutable view alone can close, and restores its immediate
    // parent (or releases the root writer). The generation invalidates the
    // old token before the lock is released.
    if (entry->kind == OWNED_MUT) owner->writer = entry->parent; else --owner->readers;
    owned_release(entry);
    --owned_borrows;
    OWNED_UNLOCK();
    return 0;
}

int64_t thea_owned_close(uint64_t token) {
    OWNED_LOCK();
    OwnedEntry *entry = owned_lookup(token);
    if (!entry || entry->kind != OWNED_OWNER) { OWNED_UNLOCK(); return OWNED_CLOSED; }
    if (entry->readers || entry->writer) { OWNED_UNLOCK(); return OWNED_BUSY; }
    free(entry->data);
    --owned_buffers;
    owned_bytes -= (int64_t)entry->length;
    owned_release(entry);
    OWNED_UNLOCK();
    return 0;
}

uint64_t thea_owned_snapshot(uint64_t token) {
    OWNED_LOCK();
    OwnedEntry *entry = owned_lookup(token), *owner = NULL;
    int code = owned_access(entry, token, 0, &owner);
    uint8_t *copy = NULL;
    if (!code) {
        copy = malloc(entry->length ? entry->length : 1);
        if (copy && entry->length) memcpy(copy, owner->data + entry->start, entry->length);
    }
    OWNED_UNLOCK();
    return (uint64_t)(uintptr_t)copy;
}

int64_t thea_owned_stats(int64_t which) {
    OWNED_LOCK();
    int64_t result = which == 0 ? owned_buffers : (which == 1 ? owned_bytes : (which == 2 ? owned_borrows : (which == 3 ? (int64_t)owned_capacity : -1)));
    OWNED_UNLOCK();
    return result;
}
