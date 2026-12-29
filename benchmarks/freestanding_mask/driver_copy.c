// Shared hosted time/verification for equivalent freestanding copy_bytes.
#define _POSIX_C_SOURCE 200809L
#include <inttypes.h>
#include <stdio.h>
#include <string.h>
#include <time.h>

typedef void (*copy_fn)(uint64_t, uint64_t, uint64_t);
extern void baseline(uint64_t, uint64_t, uint64_t);
extern void candidate(uint64_t, uint64_t, uint64_t);
extern void rust(uint64_t, uint64_t, uint64_t);
extern void cxx(uint64_t, uint64_t, uint64_t);
extern void c(uint64_t, uint64_t, uint64_t);

static const struct { const char *name; copy_fn fn; } impls[] = {
    {"baseline", baseline}, {"candidate", candidate}, {"rust", rust}, {"cxx", cxx}, {"c", c}
};
enum { N = 512, PASSES = 32768, TRIALS = 15, K = sizeof impls / sizeof *impls };
static _Alignas(64) uint8_t source[N + 2], destination[N + 2];

static uint64_t now_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * UINT64_C(1000000000) + ts.tv_nsec;
}

static int check(const char *name, unsigned count) {
    for (unsigned i = 0; i < sizeof destination; ++i) {
        const uint8_t expected = (i != 0 && i <= count) ? source[i] : UINT8_C(0xa5);
        if (destination[i] != expected) {
            fprintf(stderr, "%s: count %u, index %u: expected %u, got %u\n",
                    name, count, i, expected, destination[i]);
            return 0;
        }
    }
    return 1;
}

int main(void) {
    const uint64_t dst = (uint64_t)(uintptr_t)(destination + 1);
    const uint64_t src = (uint64_t)(uintptr_t)(source + 1);
    const unsigned counts[] = {0, 1, 2, 7, 31, 255, 511, N};
    uint64_t x = 123456789;
    for (unsigned i = 0; i < sizeof source; ++i) {
        x ^= x << 13; x ^= x >> 7; x ^= x << 17;
        source[i] = (uint8_t)x;
    }
    for (int k = 0; k < K; ++k) {
        for (size_t i = 0; i < sizeof counts / sizeof *counts; ++i) {
            memset(destination, 0xa5, sizeof destination);
            impls[k].fn(dst, src, counts[i]);
            if (!check(impls[k].name, counts[i])) return 1;
        }
    }
    for (int trial = -1; trial < TRIALS; ++trial) {
        for (int pos = 0; pos < K; ++pos) {
            int k = (pos + trial + K) % K;
            copy_fn fn = impls[k].fn;
            memset(destination, 0xa5, sizeof destination);
            uint64_t start = now_ns();
            for (int i = 0; i < PASSES; ++i) fn(dst, src, N);
            uint64_t elapsed = now_ns() - start;
            if (!check(impls[k].name, N)) return 1;
            if (trial >= 0)
                printf("%s %d %.6f\n", impls[k].name, trial, (double)elapsed / (PASSES * N));
        }
    }
    return 0;
}
