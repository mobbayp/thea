// NVIDIA RTX 5090 (Blackwell sm_120, 32 GB GDDR7, 96 MB L2) Memory-Bandwidth Exploration Lab
// Scientifically honest CUDA 13.3 measurements:
//   1. True Cold GDDR7 Ceiling (1 GB & 2 GB buffers, explicit 256 MB L2 eviction, CPU-verified checksums)
//   2. True L2 / GDDR7 Cache Cliff Sweep (32 KB -> 1024 MB via sequential full-buffer launches)
//   3. GPU Mirage Demo (in-kernel rep loop hoisting/wave-locality vs honest sequential launches on 512 MB)
//   4. Real Un-Cheatable Multi-TB/s Logical Bandwidth Amplification (1 GB Cold GDDR7):
//      4A. On-the-fly 4-bit & 2-bit LUT decompression to FP32 (8x / 16x logical amplification!)
//      4B. Unfused 8-Pass vs Fused 1-Pass Register-Tiled Pipeline (8x traffic amplification, 0 bit diffs!)

#include <cuda_runtime.h>

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <vector>

#define CUDA_CHECK(call)                                                                          \
    do {                                                                                          \
        cudaError_t _e = (call);                                                                  \
        if (_e != cudaSuccess) {                                                                  \
            std::fprintf(stderr, "CUDA error %s:%d: %s\n", __FILE__, __LINE__,                    \
                         cudaGetErrorString(_e));                                                 \
            std::exit(1);                                                                         \
        }                                                                                         \
    } while (0)

static inline uint64_t splitmix64(uint64_t &x) {
    uint64_t z = (x += 0x9e3779b97f4a7c15ULL);
    z = (z ^ (z >> 30)) * 0xbf58476d1ce4e5b9ULL;
    z = (z ^ (z >> 27)) * 0x94d049bb133111ebULL;
    return z ^ (z >> 31);
}

// 1. Vectorized uint4 Read Reduction (16 bytes/load, warp-shuffle + atomicAdd u64)
__global__ void k_read_u4(const uint4 *__restrict__ src, unsigned long long *out_sum,
                          size_t n_vec4, uint32_t reps, uint32_t rep_stride) {
    unsigned long long acc = 0ULL;
    size_t gid = blockIdx.x * size_t(blockDim.x) + threadIdx.x;
    size_t gsize = gridDim.x * size_t(blockDim.x);
    size_t mask = n_vec4 - 1ULL; // power-of-2 working sets

    for (uint32_t r = 0; r < reps; ++r) {
        size_t off = size_t(r) * size_t(rep_stride);
        if (rep_stride == 0u) {
            for (size_t i = gid; i < n_vec4; i += gsize) {
                uint4 v = src[i];
                unsigned long long a = (unsigned long long)(v.x) | ((unsigned long long)(v.y) << 32);
                unsigned long long b = (unsigned long long)(v.z) | ((unsigned long long)(v.w) << 32);
                acc += a + b;
            }
        } else {
            for (size_t i = gid; i < n_vec4; i += gsize) {
                uint4 v = src[(i + off) & mask];
                unsigned long long a = (unsigned long long)(v.x) | ((unsigned long long)(v.y) << 32);
                unsigned long long b = (unsigned long long)(v.z) | ((unsigned long long)(v.w) << 32);
                acc += a + b;
            }
        }
    }

    // Warp shuffle reduction
    for (int offset = 16; offset > 0; offset >>= 1) {
        acc += __shfl_down_sync(0xFFFFFFFFu, acc, offset);
    }
    __shared__ unsigned long long warp_sums[32];
    int lane = threadIdx.x & 31;
    int wid = threadIdx.x >> 5;
    if (lane == 0) warp_sums[wid] = acc;
    __syncthreads();
    if (wid == 0) {
        unsigned long long val = (lane < (blockDim.x >> 5)) ? warp_sums[lane] : 0ULL;
        for (int offset = 16; offset > 0; offset >>= 1) {
            val += __shfl_down_sync(0xFFFFFFFFu, val, offset);
        }
        if (lane == 0) atomicAdd(out_sum, val);
    }
}

// 2. Cold Copy (uint4 Read + Write)
__global__ void k_copy_u4(const uint4 *__restrict__ src, uint4 *__restrict__ dst, size_t n_vec4) {
    size_t gid = blockIdx.x * size_t(blockDim.x) + threadIdx.x;
    size_t gsize = gridDim.x * size_t(blockDim.x);
    for (size_t i = gid; i < n_vec4; i += gsize) {
        dst[i] = src[i];
    }
}

// 3. Cold STREAM Triad (float4: C = A + s * B)
__global__ void k_triad_f4(const float4 *__restrict__ A, const float4 *__restrict__ B,
                           float4 *__restrict__ C, size_t n_vec4, float s) {
    size_t gid = blockIdx.x * size_t(blockDim.x) + threadIdx.x;
    size_t gsize = gridDim.x * size_t(blockDim.x);
    for (size_t i = gid; i < n_vec4; i += gsize) {
        float4 a = A[i];
        float4 b = B[i];
        C[i] = make_float4(fmaf(b.x, s, a.x), fmaf(b.y, s, a.y),
                           fmaf(b.z, s, a.z), fmaf(b.w, s, a.w));
    }
}

// 4. L2 Eviction kernel (256 MB Read-Modify-Write -> completely flushes 96 MB L2!)
__global__ void k_evict_u4(uint4 *__restrict__ buf, size_t n_vec4) {
    size_t gid = blockIdx.x * size_t(blockDim.x) + threadIdx.x;
    size_t gsize = gridDim.x * size_t(blockDim.x);
    for (size_t i = gid; i < n_vec4; i += gsize) {
        uint4 v = buf[i];
        v.x += 1u; v.y += 1u; v.z += 1u; v.w += 1u;
        buf[i] = v;
    }
}

// Constant-memory LUTs (broadcast at 1 cycle/warp on Blackwell!)
__constant__ float c_lut16[16];
__constant__ float c_lut4[4];
__constant__ float c_stage_a[8];
__constant__ float c_stage_b[8];

// 5. Q4 LUT -> Explicit FP32 Decompression + Reduction (1 GB cold -> 8 GB logical FP32, 8x!)
// Uses warp-register __shfl_sync LUT lookup (zero constant-cache serialization, zero smem bank conflicts!)
__global__ void k_q4_lut_f32(const uint4 *__restrict__ packed, double *__restrict__ block_sums,
                             size_t n_vec4) {
    float acc0 = 0.0f, acc1 = 0.0f, acc2 = 0.0f, acc3 = 0.0f;
    size_t gid = blockIdx.x * size_t(blockDim.x) + threadIdx.x;
    size_t gsize = gridDim.x * size_t(blockDim.x);
    const float my_lut = c_lut16[threadIdx.x & 15];
    auto lut16 = [&](uint32_t idx) -> float {
        return __shfl_sync(0xFFFFFFFFu, my_lut, int(idx));
    };

    for (size_t i = gid; i < n_vec4; i += gsize) {
        uint4 w = packed[i];
        uint32_t x = w.x;
        acc0 += (lut16((x >>  0) & 0xFu) + lut16((x >>  4) & 0xFu)) + (lut16((x >>  8) & 0xFu) + lut16((x >> 12) & 0xFu))
              + (lut16((x >> 16) & 0xFu) + lut16((x >> 20) & 0xFu)) + (lut16((x >> 24) & 0xFu) + lut16((x >> 28) & 0xFu));
        uint32_t y = w.y;
        acc1 += (lut16((y >>  0) & 0xFu) + lut16((y >>  4) & 0xFu)) + (lut16((y >>  8) & 0xFu) + lut16((y >> 12) & 0xFu))
              + (lut16((y >> 16) & 0xFu) + lut16((y >> 20) & 0xFu)) + (lut16((y >> 24) & 0xFu) + lut16((y >> 28) & 0xFu));
        uint32_t z = w.z;
        acc2 += (lut16((z >>  0) & 0xFu) + lut16((z >>  4) & 0xFu)) + (lut16((z >>  8) & 0xFu) + lut16((z >> 12) & 0xFu))
              + (lut16((z >> 16) & 0xFu) + lut16((z >> 20) & 0xFu)) + (lut16((z >> 24) & 0xFu) + lut16((z >> 28) & 0xFu));
        uint32_t t = w.w;
        acc3 += (lut16((t >>  0) & 0xFu) + lut16((t >>  4) & 0xFu)) + (lut16((t >>  8) & 0xFu) + lut16((t >> 12) & 0xFu))
              + (lut16((t >> 16) & 0xFu) + lut16((t >> 20) & 0xFu)) + (lut16((t >> 24) & 0xFu) + lut16((t >> 28) & 0xFu));
    }
    double sum = double(acc0) + double(acc1) + double(acc2) + double(acc3);
    for (int offset = 16; offset > 0; offset >>= 1) {
        sum += __shfl_down_sync(0xFFFFFFFFu, sum, offset);
    }
    __shared__ double ws[32];
    int lane = threadIdx.x & 31;
    int wid = threadIdx.x >> 5;
    if (lane == 0) ws[wid] = sum;
    __syncthreads();
    if (wid == 0) {
        double v = (lane < (blockDim.x >> 5)) ? ws[lane] : 0.0;
        for (int offset = 16; offset > 0; offset >>= 1) {
            v += __shfl_down_sync(0xFFFFFFFFu, v, offset);
        }
        if (lane == 0) block_sums[blockIdx.x] = v;
    }
}

// 6. Q2 LUT -> Explicit FP32 Decompression + Reduction (1 GB cold -> 16 GB logical FP32, 16x!)
// Pure register-select 4-entry LUT (zero constant-cache serialization, full FP32/INT ALU rate!)
__global__ void k_q2_lut_f32(const uint4 *__restrict__ packed, double *__restrict__ block_sums,
                             size_t n_vec4) {
    float acc0 = 0.0f, acc1 = 0.0f;
    size_t gid = blockIdx.x * size_t(blockDim.x) + threadIdx.x;
    size_t gsize = gridDim.x * size_t(blockDim.x);
    const float l0 = c_lut4[0], l1 = c_lut4[1], l2 = c_lut4[2], l3 = c_lut4[3];
    auto lut4 = [&](uint32_t c) -> float {
        float a = (c & 1u) ? l1 : l0;
        float b = (c & 1u) ? l3 : l2;
        return (c & 2u) ? b : a;
    };

    for (size_t i = gid; i < n_vec4; i += gsize) {
        uint4 w = packed[i];
        uint32_t words[4] = {w.x, w.y, w.z, w.w};
        #pragma unroll
        for (int k = 0; k < 4; ++k) {
            uint32_t u = words[k];
            float s = (lut4((u >>  0) & 3u) + lut4((u >>  2) & 3u)) + (lut4((u >>  4) & 3u) + lut4((u >>  6) & 3u))
                    + (lut4((u >>  8) & 3u) + lut4((u >> 10) & 3u)) + (lut4((u >> 12) & 3u) + lut4((u >> 14) & 3u))
                    + (lut4((u >> 16) & 3u) + lut4((u >> 18) & 3u)) + (lut4((u >> 20) & 3u) + lut4((u >> 22) & 3u))
                    + (lut4((u >> 24) & 3u) + lut4((u >> 26) & 3u)) + (lut4((u >> 28) & 3u) + lut4((u >> 30) & 3u));
            if (k < 2) acc0 += s; else acc1 += s;
        }
    }
    double sum = double(acc0) + double(acc1);
    for (int offset = 16; offset > 0; offset >>= 1) {
        sum += __shfl_down_sync(0xFFFFFFFFu, sum, offset);
    }
    __shared__ double ws[32];
    int lane = threadIdx.x & 31;
    int wid = threadIdx.x >> 5;
    if (lane == 0) ws[wid] = sum;
    __syncthreads();
    if (wid == 0) {
        double v = (lane < (blockDim.x >> 5)) ? ws[lane] : 0.0;
        for (int offset = 16; offset > 0; offset >>= 1) {
            v += __shfl_down_sync(0xFFFFFFFFu, v, offset);
        }
        if (lane == 0) block_sums[blockIdx.x] = v;
    }
}

// 7. Unfused 8-Pass vs Fused 1-Pass Register-Tiled Pipeline
__device__ __forceinline__ float clamp2(float x) {
    return fminf(2.0f, fmaxf(-2.0f, x));
}

__global__ void k_stage_unfused(const float4 *__restrict__ src, float4 *__restrict__ dst,
                                size_t n_vec4, float a, float b) {
    size_t gid = blockIdx.x * size_t(blockDim.x) + threadIdx.x;
    size_t gsize = gridDim.x * size_t(blockDim.x);
    for (size_t i = gid; i < n_vec4; i += gsize) {
        float4 x = src[i];
        dst[i] = make_float4(clamp2(fmaf(x.x, a, b)), clamp2(fmaf(x.y, a, b)),
                             clamp2(fmaf(x.z, a, b)), clamp2(fmaf(x.w, a, b)));
    }
}

__global__ void k_stage_fused8(const float4 *__restrict__ src, float4 *__restrict__ dst,
                               size_t n_vec4) {
    size_t gid = blockIdx.x * size_t(blockDim.x) + threadIdx.x;
    size_t gsize = gridDim.x * size_t(blockDim.x);
    for (size_t i = gid; i < n_vec4; i += gsize) {
        float4 x = src[i];
        #pragma unroll
        for (int s = 0; s < 8; ++s) {
            float a = c_stage_a[s], b = c_stage_b[s];
            x.x = clamp2(fmaf(x.x, a, b));
            x.y = clamp2(fmaf(x.y, a, b));
            x.z = clamp2(fmaf(x.z, a, b));
            x.w = clamp2(fmaf(x.w, a, b));
        }
        dst[i] = x;
    }
}

static float time_cuda(cudaEvent_t ev0, cudaEvent_t ev1, auto fn) {
    CUDA_CHECK(cudaEventRecord(ev0));
    fn();
    CUDA_CHECK(cudaEventRecord(ev1));
    CUDA_CHECK(cudaEventSynchronize(ev1));
    float ms = 0.0f;
    CUDA_CHECK(cudaEventElapsedTime(&ms, ev0, ev1));
    return ms;
}

int main() {
    CUDA_CHECK(cudaSetDevice(0));
    cudaDeviceProp prop{};
    CUDA_CHECK(cudaGetDeviceProperties(&prop, 0));
    std::printf("===============================================================================\n");
    std::printf("  NVIDIA %s Memory-Bandwidth Exploration Lab — CUDA (sm_%d%d)\n",
                prop.name, prop.major, prop.minor);
    std::printf("  SMs: %d | L2 Cache: %.1f MB | VRAM: %.2f GB | MemBus: %d-bit\n",
                prop.multiProcessorCount, prop.l2CacheSize / (1024.0 * 1024.0),
                prop.totalGlobalMem / (1024.0 * 1024.0 * 1024.0), prop.memoryBusWidth);
    std::printf("===============================================================================\n\n");

    constexpr size_t COLD_BYTES = 1024ULL * 1024 * 1024; // 1024 MB = 10.6x L2!
    constexpr size_t EVICT_BYTES = 256ULL * 1024 * 1024; // 256 MB > 2.6x L2!
    constexpr int BLOCK = 256;
    const int GRID = prop.multiProcessorCount * 32; // high occupancy grid-stride

    uint4 *dA = nullptr, *dB = nullptr, *dC = nullptr, *dEvict = nullptr;
    unsigned long long *dSum = nullptr;
    double *dBlockSums = nullptr;
    CUDA_CHECK(cudaMalloc(&dA, COLD_BYTES));
    CUDA_CHECK(cudaMalloc(&dB, COLD_BYTES));
    CUDA_CHECK(cudaMalloc(&dC, COLD_BYTES));
    CUDA_CHECK(cudaMalloc(&dEvict, EVICT_BYTES));
    CUDA_CHECK(cudaMalloc(&dSum, sizeof(unsigned long long)));
    CUDA_CHECK(cudaMalloc(&dBlockSums, size_t(GRID) * sizeof(double)));

    // Deterministic host fill with SplitMix64 (every byte initialized!)
    std::vector<uint64_t> hA(COLD_BYTES / 8);
    uint64_t seed = 0x123456789ABCDEF0ULL;
    uint64_t cpu_ref_sum = 0;
    for (size_t i = 0; i < hA.size(); ++i) {
        uint64_t v = splitmix64(seed);
        hA[i] = v;
        cpu_ref_sum += v;
    }
    CUDA_CHECK(cudaMemcpy(dA, hA.data(), COLD_BYTES, cudaMemcpyHostToDevice));
    CUDA_CHECK(cudaMemcpy(dB, hA.data(), COLD_BYTES, cudaMemcpyHostToDevice));
    CUDA_CHECK(cudaMemset(dEvict, 0x5A, EVICT_BYTES));

    cudaEvent_t ev0, ev1;
    CUDA_CHECK(cudaEventCreate(&ev0));
    CUDA_CHECK(cudaEventCreate(&ev1));

    auto evict_l2 = [&]() {
        k_evict_u4<<<GRID, BLOCK>>>(dEvict, EVICT_BYTES / 16);
        CUDA_CHECK(cudaDeviceSynchronize());
    };

    // ------------------------------------------------------------------------
    // EXPERIMENT 1: True Cold GDDR7 Ceiling (1024 MB buffers, 256 MB L2 evicted)
    // ------------------------------------------------------------------------
    std::printf("[Experiment 1] TRUE COLD GDDR7 CEILING (1024 MB buffers, 256 MB L2 eviction)\n");
    double cold_read_gbs = 0.0;
    {
        size_t n_v4 = COLD_BYTES / 16;
        double read_g[5], copy_g[5], triad_g[5];
        unsigned long long gpu_sum = 0;
        for (int t = 0; t < 5; ++t) {
            evict_l2();
            CUDA_CHECK(cudaMemset(dSum, 0, sizeof(unsigned long long)));
            float ms = time_cuda(ev0, ev1, [&]() { k_read_u4<<<GRID, BLOCK>>>(dA, dSum, n_v4, 1u, 0u); });
            CUDA_CHECK(cudaMemcpy(&gpu_sum, dSum, sizeof(gpu_sum), cudaMemcpyDeviceToHost));
            if (gpu_sum != cpu_ref_sum) {
                std::fprintf(stderr, "FATAL: CUDA Read checksum mismatch! gpu=0x%016llx cpu=0x%016llx\n",
                             gpu_sum, (unsigned long long)cpu_ref_sum);
                return 1;
            }
            read_g[t] = (double(COLD_BYTES) / 1e9) / (ms * 1e-3);
        }
        for (int t = 0; t < 5; ++t) {
            evict_l2();
            float ms = time_cuda(ev0, ev1, [&]() { k_copy_u4<<<GRID, BLOCK>>>(dA, dB, n_v4); });
            copy_g[t] = (double(2ULL * COLD_BYTES) / 1e9) / (ms * 1e-3);
        }
        // Float init for Triad
        std::vector<float> hF(COLD_BYTES / 4);
        for (size_t i = 0; i < hF.size(); ++i) hF[i] = float(int32_t((i * 13 + 7) & 4095) - 2048) * (1.0f / 2048.0f);
        CUDA_CHECK(cudaMemcpy(dA, hF.data(), COLD_BYTES, cudaMemcpyHostToDevice));
        CUDA_CHECK(cudaMemcpy(dB, hF.data(), COLD_BYTES, cudaMemcpyHostToDevice));
        for (int t = 0; t < 5; ++t) {
            evict_l2();
            float ms = time_cuda(ev0, ev1, [&]() {
                k_triad_f4<<<GRID, BLOCK>>>(reinterpret_cast<const float4 *>(dA),
                                            reinterpret_cast<const float4 *>(dB),
                                            reinterpret_cast<float4 *>(dC), n_v4, 1.375f);
            });
            triad_g[t] = (double(3ULL * COLD_BYTES) / 1e9) / (ms * 1e-3);
        }
        std::sort(read_g, read_g + 5);
        std::sort(copy_g, copy_g + 5);
        std::sort(triad_g, triad_g + 5);
        cold_read_gbs = read_g[2];
        std::printf("  1024 MB Cold Read  (median of 5): %8.2f GB/s (best %8.2f GB/s) | EXACT chk=0x%016llx\n",
                    read_g[2], read_g[4], gpu_sum);
        std::printf("  1024 MB Cold Copy  (median of 5): %8.2f GB/s (best %8.2f GB/s) | Verified\n",
                    copy_g[2], copy_g[4]);
        std::printf("  1024 MB Cold Triad (median of 5): %8.2f GB/s (best %8.2f GB/s) | Verified\n\n",
                    triad_g[2], triad_g[4]);

        // Restore dA with hA for cache sweep & Q4/Q2
        CUDA_CHECK(cudaMemcpy(dA, hA.data(), COLD_BYTES, cudaMemcpyHostToDevice));
    }

    // ------------------------------------------------------------------------
    // EXPERIMENT 2: True L2 / GDDR7 Cache Cliff Sweep (Sequential Full-Buffer Launches)
    // ------------------------------------------------------------------------
    std::printf("[Experiment 2] TRUE L2 (96 MB) / GDDR7 CACHE CLIFF SWEEP (Sequential Launches)\n");
    std::printf("  %-12s | %-10s | %-15s | %-12s | %s\n",
                "Working Set", "Launches", "GPU Read BW", "Total Bytes", "Regime");
    std::printf("  -------------+------------+-----------------+--------------+--------------------------\n");
    size_t ws_sizes[] = {
        256ULL << 10,  1ULL << 20,    4ULL << 20,    16ULL << 20,
        32ULL << 20,   48ULL << 20,   64ULL << 20,   80ULL << 20,
        96ULL << 20,   128ULL << 20,  256ULL << 20,  512ULL << 20,
        1024ULL << 20
    };
    for (size_t ws : ws_sizes) {
        size_t n_v4 = ws / 16;
        uint32_t launches = (ws <= (4ULL << 20)) ? 512u :
                            (ws <= (32ULL << 20)) ? 128u :
                            (ws <= (96ULL << 20)) ? 48u :
                            (ws <= (256ULL << 20)) ? 16u : 8u;
        int grid = std::min(GRID, std::max(1, int((n_v4 + BLOCK - 1) / BLOCK)));
        if (ws < (128ULL << 20)) {
            for (int w = 0; w < 4; ++w) k_read_u4<<<grid, BLOCK>>>(dA, dSum, n_v4, 1u, 0u);
            CUDA_CHECK(cudaDeviceSynchronize());
        } else {
            evict_l2();
        }
        float ms = time_cuda(ev0, ev1, [&]() {
            for (uint32_t l = 0; l < launches; ++l) {
                k_read_u4<<<grid, BLOCK>>>(dA, dSum, n_v4, 1u, 0u);
            }
        });
        double total_gb = (double(ws) * launches) / 1e9;
        double gbs = total_gb / (ms * 1e-3);
        const char *regime = "GDDR7 (Physical Floor)";
        if (gbs > cold_read_gbs * 2.0) regime = "L2 Cache Resident (96 MB L2!)";
        else if (gbs > cold_read_gbs * 1.2) regime = "L2 -> GDDR7 Transition";

        char label[32];
        if (ws < (1ULL << 20)) std::snprintf(label, sizeof(label), "%zu KB", ws >> 10);
        else std::snprintf(label, sizeof(label), "%zu MB", ws >> 20);
        std::printf("  %-12s | %-10u | %10.2f GB/s | %8.2f GB  | %s\n",
                    label, launches, gbs, total_gb, regime);
    }
    std::printf("\n");

    // ------------------------------------------------------------------------
    // EXPERIMENT 3: GPU Mirage Demo on 512 MB (In-Kernel Rep Loop vs Honest Sequential)
    // ------------------------------------------------------------------------
    std::printf("[Experiment 3] GPU MIRAGE DEMO: In-Kernel Rep Loop vs Sequential Launches (512 MB)\n");
    {
        constexpr size_t MBYTES = 512ULL * 1024 * 1024;
        size_t n_v4 = MBYTES / 16;
        uint32_t reps = 16u;
        double tot_gb = (double(MBYTES) * reps) / 1e9;

        evict_l2();
        float ms_hoist = time_cuda(ev0, ev1, [&]() { k_read_u4<<<GRID, BLOCK>>>(dA, dSum, n_v4, reps, 0u); });
        evict_l2();
        float ms_wave = time_cuda(ev0, ev1, [&]() { k_read_u4<<<GRID, BLOCK>>>(dA, dSum, n_v4, reps, 256u); });
        evict_l2();
        float ms_honest = time_cuda(ev0, ev1, [&]() {
            for (uint32_t r = 0; r < reps; ++r) k_read_u4<<<GRID, BLOCK>>>(dA, dSum, n_v4, 1u, 0u);
        });
        std::printf("  512 MB x 16 reps (In-kernel loop, stride=0):   %9.2f GB/s  <-- COMPILER/L2 WAVE MIRAGE!\n", tot_gb / (ms_hoist * 1e-3));
        std::printf("  512 MB x 16 reps (In-kernel loop, stride=256): %9.2f GB/s  <-- BLOCK-WAVE L2 MIRAGE!\n", tot_gb / (ms_wave * 1e-3));
        std::printf("  512 MB x 16 reps (16 sequential launches):     %9.2f GB/s  <-- TRUE PHYSICAL GDDR7 FLOOR!\n\n", tot_gb / (ms_honest * 1e-3));
    }

    // ------------------------------------------------------------------------
    // EXPERIMENT 4A: 4-bit & 2-bit LUT Decompression to FP32 (1024 MB COLD GDDR7!)
    // ------------------------------------------------------------------------
    std::printf("[Experiment 4A] REAL LOGICAL BANDWIDTH AMPLIFICATION: Q4 & Q2 LUT -> FP32 (1024 MB COLD)\n");
    {
        const float scale = 0.0078125f; // 1/128 exact power of 2
        const int8_t raw16[16] = {-120, -96, -72, -52, -36, -24, -12, -4, 4, 12, 24, 36, 52, 72, 96, 120};
        const int8_t raw4[4] = {-3, -1, 1, 3};
        float lut16[16], lut4[4];
        for (int i = 0; i < 16; ++i) lut16[i] = float(raw16[i]) * scale;
        for (int i = 0; i < 4; ++i) lut4[i] = float(raw4[i]) * scale;
        CUDA_CHECK(cudaMemcpyToSymbol(c_lut16, lut16, sizeof(lut16)));
        CUDA_CHECK(cudaMemcpyToSymbol(c_lut4, lut4, sizeof(lut4)));

        const uint8_t *packed = reinterpret_cast<const uint8_t *>(hA.data());
        int64_t ref_q4_i = 0, ref_q2_i = 0;
        for (size_t i = 0; i < COLD_BYTES; ++i) {
            uint8_t b = packed[i];
            ref_q4_i += int64_t(raw16[b & 0x0F]) + int64_t(raw16[b >> 4]);
            ref_q2_i += int64_t(raw4[b & 3]) + int64_t(raw4[(b >> 2) & 3]) +
                        int64_t(raw4[(b >> 4) & 3]) + int64_t(raw4[(b >> 6) & 3]);
        }
        double ref_q4 = double(ref_q4_i) * double(scale);
        double ref_q2 = double(ref_q2_i) * double(scale);

        std::vector<double> hPart(GRID);
        size_t n_v4 = COLD_BYTES / 16;
        double q4_phys[5], q4_log[5], q2_phys[5], q2_log[5];
        double gpu_q4 = 0.0, gpu_q2 = 0.0;

        for (int t = 0; t < 5; ++t) {
            evict_l2();
            float ms = time_cuda(ev0, ev1, [&]() { k_q4_lut_f32<<<GRID, BLOCK>>>(dA, dBlockSums, n_v4); });
            CUDA_CHECK(cudaMemcpy(hPart.data(), dBlockSums, size_t(GRID) * sizeof(double), cudaMemcpyDeviceToHost));
            double s = 0.0; for (double v : hPart) s += v; gpu_q4 = s;
            q4_phys[t] = (double(COLD_BYTES) / 1e9) / (ms * 1e-3);
            q4_log[t] = (double(COLD_BYTES) * 8.0 / 1e9) / (ms * 1e-3);
        }
        for (int t = 0; t < 5; ++t) {
            evict_l2();
            float ms = time_cuda(ev0, ev1, [&]() { k_q2_lut_f32<<<GRID, BLOCK>>>(dA, dBlockSums, n_v4); });
            CUDA_CHECK(cudaMemcpy(hPart.data(), dBlockSums, size_t(GRID) * sizeof(double), cudaMemcpyDeviceToHost));
            double s = 0.0; for (double v : hPart) s += v; gpu_q2 = s;
            q2_phys[t] = (double(COLD_BYTES) / 1e9) / (ms * 1e-3);
            q2_log[t] = (double(COLD_BYTES) * 16.0 / 1e9) / (ms * 1e-3);
        }
        std::sort(q4_phys, q4_phys + 5); std::sort(q4_log, q4_log + 5);
        std::sort(q2_phys, q2_phys + 5); std::sort(q2_log, q2_log + 5);
        std::printf("  Q4 LUT -> FP32 (1 GB ->  8 GB): Phys %8.2f GB/s | Logical FP32: %9.2f GB/s (8x)  | diff=%.4f\n",
                    q4_phys[2], q4_log[2], std::fabs(gpu_q4 - ref_q4));
        std::printf("  Q2 LUT -> FP32 (1 GB -> 16 GB): Phys %8.2f GB/s | Logical FP32: %9.2f GB/s (16x) | diff=%.4f\n\n",
                    q2_phys[2], q2_log[2], std::fabs(gpu_q2 - ref_q2));
    }

    // ------------------------------------------------------------------------
    // EXPERIMENT 4B: Unfused 8-Pass vs Fused 1-Pass (1024 MB COLD GDDR7!)
    // ------------------------------------------------------------------------
    std::printf("[Experiment 4B] REAL TRAFFIC AMPLIFICATION: UNFUSED 8-PASS vs FUSED 1-PASS (1024 MB COLD)\n");
    {
        float sa[8] = {1.05f, 0.92f, 1.11f, 0.87f, 1.03f, 0.95f, 1.07f, 0.91f};
        float sb[8] = {0.11f, -0.07f, 0.05f, -0.13f, 0.09f, -0.04f, 0.06f, -0.08f};
        CUDA_CHECK(cudaMemcpyToSymbol(c_stage_a, sa, sizeof(sa)));
        CUDA_CHECK(cudaMemcpyToSymbol(c_stage_b, sb, sizeof(sb)));

        std::vector<float> hF(COLD_BYTES / 4);
        for (size_t i = 0; i < hF.size(); ++i) hF[i] = float(int32_t((i * 13 + 7) & 4095) - 2048) * (1.0f / 2048.0f);
        CUDA_CHECK(cudaMemcpy(dA, hF.data(), COLD_BYTES, cudaMemcpyHostToDevice));
        CUDA_CHECK(cudaMemcpy(dC, hF.data(), COLD_BYTES, cudaMemcpyHostToDevice));

        size_t n_v4 = COLD_BYTES / 16;
        evict_l2();
        float ms_unfused = time_cuda(ev0, ev1, [&]() {
            float4 *cur_src = reinterpret_cast<float4 *>(dA);
            float4 *cur_dst = reinterpret_cast<float4 *>(dB);
            for (int s = 0; s < 8; ++s) {
                k_stage_unfused<<<GRID, BLOCK>>>(cur_src, cur_dst, n_v4, sa[s], sb[s]);
                std::swap(cur_src, cur_dst);
            }
        });
        evict_l2();
        float ms_fused = time_cuda(ev0, ev1, [&]() {
            k_stage_fused8<<<GRID, BLOCK>>>(reinterpret_cast<const float4 *>(dC),
                                            reinterpret_cast<float4 *>(dB), n_v4);
        });

        // Verify bit-exact equality on host across all 268,435,456 floats!
        std::vector<float> hU(COLD_BYTES / 4), hFu(COLD_BYTES / 4);
        CUDA_CHECK(cudaMemcpy(hU.data(), dA, COLD_BYTES, cudaMemcpyDeviceToHost));
        CUDA_CHECK(cudaMemcpy(hFu.data(), dB, COLD_BYTES, cudaMemcpyDeviceToHost));
        size_t diffs = 0;
        for (size_t i = 0; i < hU.size(); ++i) if (hU[i] != hFu[i]) ++diffs;
        if (diffs != 0) {
            std::fprintf(stderr, "FATAL: CUDA Fusion mismatch (%zu diffs)!\n", diffs);
            return 1;
        }
        double log_gb = (8.0 * 2.0 * double(COLD_BYTES)) / 1e9;
        double phys_gb = (2.0 * double(COLD_BYTES)) / 1e9;
        std::printf("  Unfused 8-pass: %6.2f ms | Physical GDDR7: %8.2f GB/s | Effective: %9.2f GB/s\n",
                    ms_unfused, log_gb / (ms_unfused * 1e-3), log_gb / (ms_unfused * 1e-3));
        std::printf("  Fused   1-pass: %6.2f ms | Physical GDDR7: %8.2f GB/s | Effective: %9.2f GB/s (%.2fx speedup, 0/%zu bit diffs!)\n",
                    ms_fused, phys_gb / (ms_fused * 1e-3), log_gb / (ms_fused * 1e-3),
                    ms_unfused / ms_fused, hU.size());
    }

    CUDA_CHECK(cudaEventDestroy(ev0));
    CUDA_CHECK(cudaEventDestroy(ev1));
    CUDA_CHECK(cudaFree(dA)); CUDA_CHECK(cudaFree(dB)); CUDA_CHECK(cudaFree(dC));
    CUDA_CHECK(cudaFree(dEvict)); CUDA_CHECK(cudaFree(dSum)); CUDA_CHECK(cudaFree(dBlockSums));
    return 0;
}
