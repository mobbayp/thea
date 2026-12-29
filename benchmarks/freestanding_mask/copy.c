#include <stdint.h>

#ifdef __cplusplus
extern "C"
#endif
void copy_bytes(uint64_t dst, uint64_t src, uint64_t count) {
    volatile uint8_t *out = (volatile uint8_t *)(uintptr_t)dst;
    const volatile uint8_t *in = (const volatile uint8_t *)(uintptr_t)src;
    for (uint64_t i = 0; i < count; ++i) out[i] = in[i];
}
