#ifndef THEA_CALLBACK_SCOPE_H
#define THEA_CALLBACK_SCOPE_H
#include <stdint.h>
struct thea_c_callback_scope {
    struct thea_c_callback_scope *previous;
    uintptr_t state[6];
};
void thea_c_callback_enter(void *address);
void thea_c_callback_leave(void *address);
void *thea_c_callback_current(void);
void *thea_c_callback_try_current(void);
uint64_t thea_c_callback_record_token(void);
uint64_t thea_c_closure_ctx_alloc(uint64_t w0, uint64_t w1, uint64_t w2, uint64_t w3);
uint64_t thea_c_closure_ctx_get(uint64_t ctx, int64_t index);
void thea_c_closure_ctx_set(uint64_t ctx, int64_t index, uint64_t value);
void thea_c_closure_ctx_free(uint64_t ctx);
uint64_t thea_c_bind_closure(void *target_fn, uint64_t ctx);
void *thea_c_closure_fn_ptr(uint64_t handle);
int64_t thea_c_unbind_closure(uint64_t handle);
#endif
