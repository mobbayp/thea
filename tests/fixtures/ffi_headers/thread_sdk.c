#include "threads.h"
#include "callback_scope.h"
#include <assert.h>
#include <string.h>

static uint64_t worker(void *task) {
    uintptr_t globals[6] = {0};
    thea_thread_copy_globals(task, globals);
    assert(globals[0] == 42 && globals[1] == 1);
    assert(globals[2] == 0 && globals[3] == 0);
    assert(globals[4] == 9 && globals[5] == 0);
    uint64_t shared = thea_thread_payload(task);
    for (unsigned index = 0; index < 20000; ++index)
        thea_shared_fetch_add(shared, 0, 1);
    return UINT64_MAX;
}
int main(int argc, char **argv) {
    uintptr_t globals[6] = {42, 1, UINTPTR_MAX, 1, 9, 0};
    unsigned char mask[3] = {1, 0, 1};
    struct thea_c_callback_scope scope = {0};
    scope.state[3] = (uintptr_t)globals;
    uint64_t entry = thea_thread_register_entry((void *)worker, mask, 3);
    assert(thea_thread_register_entry((void *)worker, mask, 3) == entry);
    uint64_t shared = thea_shared_new(2, 0);
    uint64_t alias = thea_shared_retain(shared);
    assert(alias != shared && thea_shared_len(alias) == 2);
    thea_shared_store(shared, 1, UINT64_MAX);
    assert(thea_shared_fetch_add(alias, 1, 1) == UINT64_MAX);
    assert(thea_shared_load(shared, 1) == 0);
    assert(thea_shared_cas(alias, 1, 0, 7) == 0);
    assert(thea_shared_cas(alias, 1, 0, 8) == 7);
    uint64_t handles[8];
    thea_c_callback_enter(&scope);
    for (unsigned index = 0; index < 8; ++index)
        handles[index] = thea_thread_start(entry, alias);
    thea_c_callback_leave(&scope);
    for (unsigned index = 0; index < 8; ++index) {
        assert(thea_thread_join(handles[index]) == UINT64_MAX);
        assert(thea_thread_join(handles[index]) == UINT64_MAX);
        thea_thread_close(handles[index]);
    }
    assert(thea_shared_load(alias, 0) == 160000);
    thea_shared_release(shared);
    assert(thea_shared_load(alias, 1) == 7);
    if (argc == 1) {
        /* Exercise every slot, then reuse non-adjacent holes without
         * disturbing the still-live handles. One slot holds alias. */
        static uint64_t held[65535];
        for (unsigned i = 0; i < 65535; ++i) held[i] = thea_shared_new(1, i);
        for (unsigned i = 0; i < 65535; i += 3) thea_shared_release(held[i]);
        for (unsigned i = 0; i < 65535; i += 3) {
            uint64_t fresh = thea_shared_retain(alias);
            assert(fresh != held[i]);
            held[i] = fresh;
        }
        for (unsigned i = 0; i < 65535; ++i) {
            assert(thea_shared_load(held[i], 0) == (i % 3 ? i : 160000));
            thea_shared_release(held[i]);
        }
    }
    if (argc > 1) {
        if (!strcmp(argv[1], "closed")) thea_thread_join(handles[0]);
        if (!strcmp(argv[1], "double-close")) thea_thread_close(handles[0]);
        if (!strcmp(argv[1], "released")) {
            uint64_t fresh = thea_shared_retain(alias);
            assert(fresh != shared);
            thea_shared_load(shared, 0);
        }
        if (!strcmp(argv[1], "bounds")) thea_shared_load(alias, 2);
        if (!strcmp(argv[1], "wrong-kind")) thea_thread_join(alias);
        if (!strcmp(argv[1], "entry")) {
            thea_c_callback_enter(&scope);
            thea_thread_start(alias, 0);
        }
        if (!strcmp(argv[1], "missing-scope")) thea_thread_start(entry, alias);
    }
    thea_shared_release(alias);
    return 0;
}
