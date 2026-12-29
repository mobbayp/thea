#include <stdint.h>

/* Use the host C compiler as an independent SysV ABI peer in both directions. */
typedef struct { double x; long n; } Pair;
typedef struct { long n; double x; } Reverse;
typedef struct { long a, b, c, d; } Large;

long seed = 37;
int64_t ext_nums[4] = { 10, 20, 30, 40 };
extern Pair exchange(Pair, long, double, long, double, long, double, long, double,
                     long, double, long, double, double, double);
extern Large large(long, long, long, long, long, long);
extern Large explicit_result(long);
extern int64_t bool_branch(uint64_t fake_bool);
extern int64_t bool_select(uint64_t fake_bool);
extern int64_t read_ext_gep(void);

Reverse callback(long a, double x, long b, double y, long c, double z, long d, double u,
                 long e, double v, long f, double w, long g, double p, double q, double r) {
    /* Force a 16-byte aligned SSE load from a local stack slot (SIGSEGV if RSP misaligned). */
    volatile __attribute__((aligned(16))) double aligned_probe[2] = { x, r };
    __asm__ volatile ("movaps %0, %%xmm0" :: "m"(aligned_probe[0]) : "xmm0");
    if (a != 7 || b != 6 || c != 5 || d != 4 || e != 3 || f != 2 || g != 1 ||
        x != 9.5 || y != 8.5 || z != 7.5 || u != 6.5 || v != 5.5 || w != 4.5 ||
        p != 3.5 || q != 2.5 || r != 1.5) return (Reverse){0, 0};
    return (Reverse){5, 3.25};
}

int main(void) {
    Pair pair = exchange((Pair){1.5, 1}, 2, 2.5, 3, 3.5, 4, 4.5, 5, 5.5, 6, 6.5, 7, 7.5, 8.5, 9.5);
    if (pair.x != 4.75 || pair.n != 42) return 1;
    Large value = large(1, 2, 3, 4, 5, 6);
    if (value.a != 3 || value.b != 7 || value.c != 5 || value.d != 6) return 2;
    value = explicit_result(99);
    if (value.a != 3 || value.b != 7 || value.c != 5 || value.d != 99) return 3;
    if (bool_branch(0xDEAD00) != 222 || bool_branch(0xCAFE01) != 111) return 4;
    if (bool_select(0xBEEF00) != 444 || bool_select(0xFACE01) != 333) return 5;
    if (read_ext_gep() != 80) return 6;
    return 0;
}
