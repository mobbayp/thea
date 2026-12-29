#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static int64_t sieve(int64_t n) {
    unsigned char *composite = (unsigned char *)calloc((size_t)n, 1);
    if (n && !composite) exit(2);
    for (int64_t p = 2; p * p < n; ++p) {
        if (!composite[p]) {
            for (int64_t j = p * p; j < n; j += p) composite[j] = 1;
        }
    }
    int64_t total = 0;
    for (int64_t i = 2; i < n; ++i) {
        if (!composite[i]) total += i;
    }
    free(composite);
    return total;
}

static int64_t mandelbrot(int64_t n) {
    int64_t total = 0;
    for (int64_t row = 0; row < n; ++row) {
        double cy = 2.0 * row / n - 1.0;
        for (int64_t col = 0; col < n; ++col) {
            double cx = 3.0 * col / n - 2.0;
            double x = 0, y = 0;
            int k = 0;
            while (k < 80 && x*x + y*y <= 4.0) {
                double next_x = x*x - y*y + cx;
                y = 2.0*x*y + cy;
                x = next_x;
                ++k;
            }
            total += k;
        }
    }
    return total;
}

int main(int argc, char **argv) {
    if (argc != 3) return 2;
    int64_t n = strtoll(argv[2], NULL, 10);
    printf("%lld\n", (long long)(strcmp(argv[1], "sieve") == 0 ? sieve(n) : mandelbrot(n)));
    return 0;
}
