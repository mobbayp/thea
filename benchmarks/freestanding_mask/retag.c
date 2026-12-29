#include <stdint.h>

#ifdef __cplusplus
extern "C"
#endif
void retag(uint64_t base, int64_t count) {
    volatile uint64_t *p = (volatile uint64_t *)(uintptr_t)base;
    for (int64_t i = 0; i < count; ++i) {
        uint64_t entry = p[i];
        p[i] = (entry & ~(UINT64_C(1) << 59)) | (UINT64_C(1) << 60);
    }
}
