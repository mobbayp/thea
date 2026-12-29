// Common hosted timer for the same separately compiled freestanding ABI.
#define _POSIX_C_SOURCE 200809L
#include <inttypes.h>
#include <stdio.h>
#include <string.h>
#include <time.h>

typedef void (*retag_fn)(uint64_t, int64_t);
extern void baseline(uint64_t, int64_t);
extern void candidate(uint64_t, int64_t);
extern void rust(uint64_t, int64_t);
extern void cxx(uint64_t, int64_t);
extern void c(uint64_t, int64_t);

static const struct { const char *name; retag_fn fn; } impls[] = {
    {"baseline", baseline}, {"candidate", candidate}, {"rust", rust}, {"cxx", cxx}, {"c", c}
};
enum { N = 512, PASSES = 32768, TRIALS = 15, K = sizeof impls / sizeof *impls };
static _Alignas(64) uint64_t data[N + 2], initial[N + 2];

static uint64_t now_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * UINT64_C(1000000000) + ts.tv_nsec;
}

static int check(const char *name, int count) {
    for (int i = -1; i <= N; ++i) {
        uint64_t want = initial[i + 1];
        if (i >= 0 && i < count)
            want = (want & ~UINT64_C(0x0800000000000000)) | UINT64_C(0x1000000000000000);
        if (data[i + 1] != want) {
            fprintf(stderr, "%s: count %d, slot %d: expected %" PRIx64 ", got %" PRIx64 "\n",
                    name, count, i, want, data[i + 1]);
            return 0;
        }
    }
    return 1;
}

int main(void) {
    const uint64_t base = (uint64_t)(uintptr_t)(data + 1);
    const int counts[] = {-1, 0, 1, 2, 7, 31, 255, 511, N};
    uint64_t x = 123456789;
    for (int i = 0; i < N + 2; ++i) {
        x ^= x << 13; x ^= x >> 7; x ^= x << 17;
        initial[i] = x;
    }
    for (int k = 0; k < K; ++k) {
        for (size_t i = 0; i < sizeof counts / sizeof *counts; ++i) {
            memcpy(data, initial, sizeof data);
            impls[k].fn(base, counts[i]);
            if (!check(impls[k].name, counts[i])) return 1;
        }
    }
    // Untimed warmup, then rotate the order so every routine occupies
    // every time slot equally often. Each pass issues volatile loads/stores.
    for (int trial = -1; trial < TRIALS; ++trial) {
        for (int pos = 0; pos < K; ++pos) {
            int k = (pos + trial + K) % K;
            retag_fn fn = impls[k].fn;
            memcpy(data, initial, sizeof data);
            uint64_t start = now_ns();
            for (int i = 0; i < PASSES; ++i) fn(base, N);
            uint64_t elapsed = now_ns() - start;
            if (!check(impls[k].name, N)) return 1;
            if (trial >= 0)
                printf("%s %d %.6f\n", impls[k].name, trial, (double)elapsed / (PASSES * N));
        }
    }
    return 0;
}
