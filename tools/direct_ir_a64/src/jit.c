#include "ir.h"
#include <errno.h>
#include <libkern/OSCacheControl.h>
#include <pthread.h>
#include <sys/mman.h>

// Writable globals must remain writable after re-enabling JIT protection.
// The selector relocates references against the actual, separate mappings.
Entry map_jit(Module *m) {
    int flags = MAP_PRIVATE | MAP_ANON;
    u8 *data =
        mmap(NULL, page_up(m->data_size ? m->data_size : 1), PROT_READ | PROT_WRITE, flags, -1, 0);
    if (data == MAP_FAILED)
        fail(0, "mapping globals: %s", strerror(errno));
    memcpy(data, m->data, m->data_size);
    for (int i = 0; i < m->imports.n; i++) {
        Symbol *s = m->imports.v[i];
        memcpy(data + s->offset, &s->address, 8);
    }
    u8 *mem = mmap(NULL, page_up(TEXT_OFF + MAX_CODE), PROT_READ | PROT_WRITE | PROT_EXEC,
                   flags | MAP_JIT, -1, 0);
    if (mem == MAP_FAILED)
        fail(0, "MAP_JIT: %s", strerror(errno));
    u8 *code = mem + TEXT_OFF;
    for (int i = 0; i < m->rebases.n; i++) {
        Rebase r = m->rebases.v[i];
        Symbol *s = r.target;
        void *addr = s->fn ? code + 4 * s->fn->pc : s->global ? data + s->offset : s->address;
        memcpy(data + r.offset, &addr, 8);
    }
    patch_addresses(m, (uintptr_t)code, (uintptr_t)data);
    pthread_jit_write_protect_np(0);
    memcpy(code, m->code, 4 * m->words);
    pthread_jit_write_protect_np(1);
    sys_icache_invalidate(code, 4 * m->words);
    return (Entry)(code + 4 * m->main->fn->pc);
}
