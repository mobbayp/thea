#include <stdint.h>
#include <pthread.h>

typedef double (*wide_callback)(int32_t, int32_t, int32_t, int32_t, int32_t,
    int32_t, int32_t, int32_t, int32_t, double, double, double, double, double,
    double, double, double, double, uint64_t, uint64_t, uint64_t,
    int64_t, int64_t, int64_t);

double header_invoke_wide(void *address) {
    wide_callback callback = (wide_callback)address;
    return callback(-1, 2, -3, 4, -5, 6, -7, 8, -9,
        0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0, 4.5,
        UINT64_MAX, UINT64_C(0x8000000000000000), UINT64_C(17),
        INT64_MIN, INT64_C(23), INT64_MAX);
}

typedef int64_t (*simple_callback)(int64_t);
int64_t header_invoke_simple(void *address, int64_t value) {
    return ((simple_callback)address)(value);
}
void header_invoke_void(void *address, int32_t value) {
    ((void (*)(int32_t))address)(value);
}
void *header_invoke_pointer(void *address, void *value) {
    return ((void *(*)(void *))address)(value);
}
static void *foreign_thread(void *address) {
    ((simple_callback)address)(7);
    return 0;
}
int32_t header_foreign_thread(void *address) {
    pthread_t thread;
    if (pthread_create(&thread, 0, foreign_thread, address)) return -1;
    return pthread_join(thread, 0);
}
