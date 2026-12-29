// C++20 reference for the matching Thea kernels. Build with FP contraction off.
#include <cmath>
#include <cstdint>
#include <cstring>
#include <vector>

#ifdef _WIN32
#define API extern "C" __declspec(dllexport)
#else
#define API extern "C" __attribute__((visibility("default")))
#endif

static inline uint32_t f32_to_u32(float x) {
    uint32_t b;
    std::memcpy(&b, &x, 4);
    return b;
}

static inline uint64_t splitmix64_step(uint64_t x) {
    x += 0x9e3779b97f4a7c15ULL;
    x = (x ^ (x >> 30)) * 0xbf58476d1ce4e5b9ULL;
    x = (x ^ (x >> 27)) * 0x94d049bb133111ebULL;
    return x ^ (x >> 31);
}

// 1. SplitMix64 (10M hashes)
API uint64_t cpp_bench_splitmix64(int64_t n) {
    uint64_t acc = 0;
    uint64_t s = 0x123456789ABCDEF0ULL;
    for (int64_t i = 0; i < n; ++i) {
        s = splitmix64_step(s ^ uint64_t(i));
        acc ^= s;
    }
    return acc;
}

// 2. F32 SAXPY + Dot Product (strict IEEE-754, non-invariant across reps via alpha tweak)
API uint64_t cpp_bench_saxpy_dot(int64_t n, int64_t reps) {
    std::vector<float> x(n), y(n);
    for (int64_t i = 0; i < n; ++i) {
        x[i] = float(double((i % 251) - 125) * 0.03125);
        y[i] = float(double((i % 199) - 99) * 0.0625);
    }
    double total = 0.0;
    for (int64_t r = 0; r < reps; ++r) {
        float alpha = (r & 1) ? 0.99609375f : 1.00390625f;
        float *__restrict yp = y.data();
        const float *__restrict xp = x.data();
        for (int64_t i = 0; i < n; ++i) {
            yp[i] = alpha * xp[i] + yp[i];
        }
        float dot = 0.0f;
        for (int64_t i = 0; i < n; ++i) {
            dot = dot + yp[i] * xp[i];
        }
        total += double(dot);
    }
    uint64_t h = 1469598103934665603ULL;
    for (int64_t i = 0; i < n; i += 64) {
        h = (h ^ uint64_t(f32_to_u32(y[i]))) * 1099511628211ULL;
    }
    uint64_t tb;
    std::memcpy(&tb, &total, 8);
    return h ^ tb;
}

// 3. 512x512 Tiled F32 GEMM (32x32 cache-blocked i-k-j order, strict IEEE-754)
API uint64_t cpp_bench_gemm_f32(int64_t n) {
    std::vector<float> A(n * n), B(n * n), C(n * n, 0.0f);
    for (int64_t i = 0; i < n * n; ++i) {
        A[i] = float(double(((i * 17) % 97) - 48) * 0.0625);
        B[i] = float(double(((i * 31) % 89) - 44) * 0.0625);
    }
    const float *__restrict ap = A.data();
    const float *__restrict bp = B.data();
    float *__restrict cp = C.data();
    const int64_t BS = 32;
    for (int64_t ii = 0; ii < n; ii += BS) {
        int64_t i_end = (ii + BS < n) ? (ii + BS) : n;
        for (int64_t kk = 0; kk < n; kk += BS) {
            int64_t k_end = (kk + BS < n) ? (kk + BS) : n;
            for (int64_t jj = 0; jj < n; jj += BS) {
                int64_t j_end = (jj + BS < n) ? (jj + BS) : n;
                for (int64_t i = ii; i < i_end; ++i) {
                    int64_t ci_off = i * n;
                    int64_t ai_off = i * n;
                    for (int64_t k = kk; k < k_end; ++k) {
                        float aik = ap[ai_off + k];
                        int64_t bk_off = k * n;
                        for (int64_t j = jj; j < j_end; ++j) {
                            cp[ci_off + j] = cp[ci_off + j] + aik * bp[bk_off + j];
                        }
                    }
                }
            }
        }
    }
    uint64_t h = 1469598103934665603ULL;
    for (int64_t i = 0; i < n * n; ++i) {
        h = (h ^ uint64_t(f32_to_u32(cp[i]))) * 1099511628211ULL;
    }
    return h;
}

// 4A. In-Place Iterative Quicksort (1M U32 keys)
static void qsort_u32(uint32_t *a, int64_t n) {
    if (n <= 1) return;
    int64_t stk_lo[128], stk_hi[128];
    int sp = 0;
    stk_lo[sp] = 0; stk_hi[sp] = n - 1; ++sp;
    while (sp > 0) {
        --sp;
        int64_t lo = stk_lo[sp], hi = stk_hi[sp];
        while (hi - lo > 16) {
            int64_t mid = lo + ((hi - lo) >> 1);
            uint32_t pivot = a[mid];
            int64_t i = lo, j = hi;
            while (i <= j) {
                while (a[i] < pivot) ++i;
                while (a[j] > pivot) --j;
                if (i <= j) {
                    uint32_t tmp = a[i]; a[i] = a[j]; a[j] = tmp;
                    ++i; --j;
                }
            }
            if (j - lo < hi - i) {
                if (i < hi) { stk_lo[sp] = i; stk_hi[sp] = hi; ++sp; }
                hi = j;
            } else {
                if (lo < j) { stk_lo[sp] = lo; stk_hi[sp] = j; ++sp; }
                lo = i;
            }
        }
        // Insertion sort tail
        for (int64_t i = lo + 1; i <= hi; ++i) {
            uint32_t key = a[i];
            int64_t j = i - 1;
            while (j >= lo && a[j] > key) {
                a[j + 1] = a[j];
                --j;
            }
            a[j + 1] = key;
        }
    }
}

API uint64_t cpp_bench_quicksort(int64_t n) {
    std::vector<uint32_t> a(n);
    uint64_t s = 0xCAFEBABE12345678ULL;
    for (int64_t i = 0; i < n; ++i) {
        s = splitmix64_step(s);
        a[i] = uint32_t(s);
    }
    qsort_u32(a.data(), n);
    uint64_t h = 1469598103934665603ULL;
    for (int64_t i = 0; i < n; ++i) {
        if (i > 0 && a[i] < a[i - 1]) return 0ULL;
        h = (h ^ uint64_t(a[i])) * 1099511628211ULL;
    }
    return h;
}

// 4B. 4-Pass 8-bit LSD Radix Sort (1M U32 keys)
API uint64_t cpp_bench_radix_sort(int64_t n) {
    std::vector<uint32_t> a(n), tmp(n);
    uint64_t s = 0xCAFEBABE12345678ULL;
    for (int64_t i = 0; i < n; ++i) {
        s = splitmix64_step(s);
        a[i] = uint32_t(s);
    }
    int64_t counts[256];
    uint32_t *src = a.data();
    uint32_t *dst = tmp.data();
    for (int pass = 0; pass < 4; ++pass) {
        int shift = pass * 8;
        for (int b = 0; b < 256; ++b) counts[b] = 0;
        for (int64_t i = 0; i < n; ++i) counts[(src[i] >> shift) & 255u]++;
        int64_t sum = 0;
        for (int b = 0; b < 256; ++b) {
            int64_t c = counts[b];
            counts[b] = sum;
            sum += c;
        }
        for (int64_t i = 0; i < n; ++i) {
            uint32_t v = src[i];
            int64_t pos = counts[(v >> shift) & 255u]++;
            dst[pos] = v;
        }
        std::swap(src, dst);
    }
    uint64_t h = 1469598103934665603ULL;
    for (int64_t i = 0; i < n; ++i) {
        if (i > 0 && src[i] < src[i - 1]) return 0ULL;
        h = (h ^ uint64_t(src[i])) * 1099511628211ULL;
    }
    return h;
}

// 5. JSON / Lexer Scanning Throughput (byte-by-byte structural tokenizer over repeated records)
static constexpr char record[] = "{\"id\":123456,\"name\":\"thea_llvm23\",\"score\":99.875,\"tags\":[\"fast\",\"safe\",\"simd\"],\"active\":true},";

API uint64_t cpp_record_bytes() {
    return sizeof(record) - 1;
}

API uint64_t cpp_bench_json_scan(int64_t repeats) {
    const int64_t rlen = int64_t(cpp_record_bytes());
    std::vector<uint8_t> buf(rlen * repeats);
    for (int64_t r = 0; r < repeats; ++r) {
        std::memcpy(buf.data() + r * rlen, record, size_t(rlen));
    }
    const int64_t total = int64_t(buf.size());
    const uint8_t *p = buf.data();
    int64_t tokens = 0;
    int64_t in_str = 0;
    int64_t num_sum = 0;
    int64_t i = 0;
    while (i < total) {
        uint8_t ch = p[i];
        if (in_str != 0) {
            if (ch == 34) { // '"'
                in_str = 0;
                tokens += 1;
            }
            i += 1;
        } else if (ch == 34) {
            in_str = 1;
            i += 1;
        } else if (ch == 123 || ch == 125 || ch == 91 || ch == 93 || ch == 58 || ch == 44) {
            tokens += 1;
            i += 1;
        } else if (ch >= 48 && ch <= 57) {
            int64_t val = 0;
            while (i < total && p[i] >= 48 && p[i] <= 57) {
                val = val * 10 + int64_t(p[i] - 48);
                i += 1;
            }
            num_sum += val;
            tokens += 1;
        } else {
            i += 1;
        }
    }
    return (uint64_t(tokens) << 32) ^ uint64_t(num_sum);
}

// 6. SIMD Stream Copy + Scale + Reduction (8M F32 = 32 MB per buffer)
API uint64_t cpp_bench_stream_copy_reduce(int64_t n, int64_t reps) {
    std::vector<float> src(n), dst(n, 0.0f);
    for (int64_t i = 0; i < n; ++i) {
        src[i] = float(double((i % 257) - 128) * 0.015625);
    }
    const float *__restrict sp = src.data();
    float *__restrict dp = dst.data();
    double grand = 0.0;
    for (int64_t r = 0; r < reps; ++r) {
        float sc = (r & 1) ? 1.5f : 0.75f;
        for (int64_t i = 0; i < n; ++i) {
            dp[i] = sp[i] * sc + 0.25f;
        }
        float acc0 = 0.0f, acc1 = 0.0f, acc2 = 0.0f, acc3 = 0.0f;
        float acc4 = 0.0f, acc5 = 0.0f, acc6 = 0.0f, acc7 = 0.0f;
        int64_t i = 0;
        for (; i + 7 < n; i += 8) {
            acc0 += dp[i + 0]; acc1 += dp[i + 1]; acc2 += dp[i + 2]; acc3 += dp[i + 3];
            acc4 += dp[i + 4]; acc5 += dp[i + 5]; acc6 += dp[i + 6]; acc7 += dp[i + 7];
        }
        float total = ((acc0 + acc1) + (acc2 + acc3)) + ((acc4 + acc5) + (acc6 + acc7));
        for (; i < n; ++i) total += dp[i];
        grand += double(total);
    }
    uint64_t h = 1469598103934665603ULL;
    for (int64_t i = 0; i < n; i += 64) {
        h = (h ^ uint64_t(f32_to_u32(dp[i]))) * 1099511628211ULL;
    }
    uint64_t gb;
    std::memcpy(&gb, &grand, 8);
    return h ^ gb;
}
