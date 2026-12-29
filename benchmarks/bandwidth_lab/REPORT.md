# Hardware Memory-Bandwidth Exploration Lab: Deconstructing "1,381 GB/s on 150 GB/s Apple Silicon"

## Executive Summary

Can software squeeze **>1 TB/s** out of a **~150 GB/s** Apple Silicon unified memory bus?

**No — and Yes**, depending on what is actually being measured:

1. **Physics is undefeated:** On **cold 512 MB–1,024 MB buffers** explicitly evicted from L2/L3/SLC with non-zero random-patterned data, verified checksums, and anti-DCE sinks, the true physical DRAM bandwidth ceiling is:
   - **Apple M6 CPU (12-core NEON, dynamic work-stealing):** **135.26 GB/s** Read (8T) / **130.48 GB/s** Read (1024 MB, 12T) / **121.81 GB/s** Copy / **121.33 GB/s** Triad
   - **Apple M6 Metal GPU (12-core Metal 4):** **139.38 GB/s** Read (1024 MB) / **131.14 GB/s** Copy / **131.21 GB/s** Triad
   - **NVIDIA RTX 5090 (Blackwell `sm_120`, 512-bit GDDR7):** **1,618.72 GB/s** Read (1024 MB, best **1,626.96 GB/s**) / **1,492.70 GB/s** Copy / **1,545.46 GB/s** Triad
   - **Intel Core i7-13700K DDR5 (Pure Thea LLVM 23 `-O3` AVX2 `F32x8`, 16T):** **52.38 GB/s** Read / **47.91 GB/s** Copy / **48.33 GB/s** Triad

2. **Three classic measurement mirages** routinely create bogus **1–5+ TB/s** readings on naive benchmarks (all three reproduced and detected empirically below):
   - **Mirage A — L1/L2/SLC Cache Residency:** Sweeping working set from 256 KB to 512 MB shows Apple M6 CPU hitting **1,194 GB/s** in L1/L2 before plunging off the **64 MB SLC cliff** down to **125–148 GB/s** DRAM, and RTX 5090 hitting **5,443 GB/s** in its **96 MB L2** before dropping sharply at **128 MB** to **1,586 GB/s** GDDR7.
   - **Mirage B — Zero-Page Copy-on-Write (CoW) Aliasing:** Reading untouched `mmap`/`calloc` virtual pages aliases every page to a single shared OS zero page in cache — jumping a 64 MB scan on Apple M6 from **98.73 GB/s** (dirtied) to **218.83 GB/s** (untouched, checksum `0x0`, `0/1024` non-zero samples).
   - **Mirage C — GPU In-Kernel Repetition Loops (Compiler Hoist & Threadgroup-Wave L2 Locality):** Repeating a buffer read `reps=16` times *inside* a GPU kernel lets the compiler hoist loads (`stride=0`) or keeps active blocks' tiles hot in L2 (`stride=256`), inflating a 256 MB M6 Metal read from **145.19 GB/s** (16 honest sequential dispatches) to **862.69–1,274.33 GB/s**, and inflating a 512 MB RTX 5090 read from **1,660.40 GB/s** to **4,525–5,493 GB/s**!

3. **Real, un-cheatable >1 TB/s (and >25 TB/s on RTX 5090!) Logical & Effective Bandwidth Amplification:** On **cold 512 MB–1,024 MB buffers** with **0-ULP / `diff=0.0000` CPU-verified outputs**, you *can* genuinely deliver **multi-TB/s of logical FP32 data and effective memory traffic** without violating physics:
   - **On-the-fly 4-bit & 2-bit LUT decompression to FP32** (every physical DRAM byte expands to 8–16 bytes of FP32 inside NEON / Metal / CUDA registers):
     - **Apple M6 CPU (512 MB cold):** **906.61 GB/s** (Q4, 8×) and **1,557.95 GB/s** (Q2, 16×) logical FP32 — **11.5× the physical DRAM ceiling!**
     - **Apple M6 Metal GPU (512 MB cold):** **1,126.81 GB/s** (Q4, 8×) and **2,311.14 GB/s** (Q2, 16×) logical FP32 — **16.6× the physical DRAM ceiling!**
     - **NVIDIA RTX 5090 (1024 MB cold, `__shfl_sync` warp-register Q4 + register-select Q2):** **12,517.97 GB/s (12.52 TB/s)** (Q4, 8×) and **25,228.90 GB/s (25.23 TB/s)** (Q2, 16×) logical FP32 at **97–99% of physical GDDR7 peak**, `diff=0.0000`!
     - **Pure Thea LLVM 23 `-O3` AVX2 CPU (512 MB cold, i7-13700K):** **146.32 GB/s** (Q4, 8×) and **128.22 GB/s** (Q2, 16×) logical FP32 (**2.8× physical DDR5 ceiling**).
   - **Fused 1-Pass Register-Tiled Pipeline vs. Unfused 8-Pass Pipeline** (bit-identical `0` bit differences across 134M–268M floats):
     - **Apple M6 CPU (512 MB):** `77.95 ms -> 13.03 ms` (**5.98× speedup**, **659.30 GB/s** effective)
     - **Apple M6 Metal GPU (512 MB):** `65.21 ms -> 8.00 ms` (**8.15× speedup**, **1,073.78 GB/s** effective)
     - **NVIDIA RTX 5090 (1024 MB):** `12.12 ms -> 1.48 ms` (**8.18× speedup**, **11,592.23 GB/s = 11.59 TB/s** effective)
     - **Pure Thea LLVM 23 `-O3` AVX2 CPU (512 MB):** `174.40 ms -> 22.74 ms` (**7.67× speedup**, **377.83 GB/s** effective, **0 bit diffs**)

---

## Hardware Testbeds & Scientific Methodology

| Platform | Compute Units | Cache Hierarchy | Physical Memory | Kernel / Toolchain |
| :--- | :--- | :--- | :--- | :--- |
| **Apple M6 CPU** (Mac mini) | 12 cores (2 Super + 4 Perf + 6 Eff), 128-bit NEON | Per-core L1/L2 + ~16–32 MB SLC | 16 GB Unified LPDDR5X | Apple Clang `-O3 -std=c++20`, 2 MB dynamic work-stealing |
| **Apple M6 GPU** (Mac mini) | 12-Core Metal 4 GPU | GPU L1/L2 + Unified SLC | 16 GB Unified LPDDR5X | Objective-C++ Metal 4 (`MTLStorageModeShared`) |
| **NVIDIA RTX 5090** (Windows 11 x64 host, RTX 5090 + RTX 4070) | 170 SMs (21,760 FP32 cores), Blackwell `sm_120` | **96 MB L2** | 32 GB GDDR7 (512-bit) | CUDA 13.3 `nvcc -std=c++20 -O3 -arch=sm_120` |
| **Intel i7-13700K** (Windows 11 x64 host, RTX 5090 + RTX 4070) | 16C/24T (8P + 8E), 256-bit AVX2 | 30 MB L3 | 128 GB Dual-Channel DDR5 | **Pure Thea LLVM 23** (`thea.cmd compile --release --cpu native`) |

### Anti-Mirage Verification Rules Enforced in Every Kernel
1. **Cold Buffer Size:** `512 MB` (M6 & i7-13700K) and `1,024 MB` (M6 Read & RTX 5090), far exceeding total on-chip cache/SLC (`<= 32 MB` on M6, `30 MB` on i7-13700K, `96 MB` on RTX 5090).
2. **Explicit Cache Eviction:** Before every timed trial, a separate **128 MB** (M6 / i7-13700K) or **256 MB** (RTX 5090) eviction buffer is streamed through memory to flush L2/L3/SLC completely.
3. **Pre-Dirtied Non-Zero Pages:** Every input byte is initialized with deterministic SplitMix64/modular non-zero data prior to timing (except during the explicit Zero-Page CoW Mirage experiment).
4. **End-to-End Verification & Anti-DCE Sinks:** Every read/copy/triad/LUT/fusion kernel computes an exact 64-bit XOR/sum or full element-wise bit comparison against an independent reference, printing `EXACT` / `diff=0.0000` / `0 bit diffs`.
5. **Heterogeneous Core Balance (Apple M6 CPU):** Naive static `N/12` partitioning on Apple M6 (2 Super + 4 Perf + 6 Eff) dropped 1024 MB 12-thread read bandwidth to **50.03 GB/s** due to Efficiency-core stragglers; switching to a **2 MB atomic work-stealing queue** immediately restored the true **130.48 GB/s** bus ceiling!

---

## Experiment 1: True Cold Physical DRAM Ceilings

| Platform | Cold Buffer | Eviction | Read BW | Copy BW (R+W) | Triad BW (2R+W) | Checksum |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **Apple M6 CPU** (NEON, work-stealing) | 512 MB / 1024 MB | 128 MB | **135.26 GB/s** (8T, 512M)<br>**130.48 GB/s** (12T, 1G) | **121.81 GB/s** (4T) | **121.33 GB/s** (6T) | EXACT |
| **Apple M6 Metal GPU** (12-Core) | 512 MB / 1024 MB | 128 MB | **139.38 GB/s** (1G) | **131.14 GB/s** (512M) | **131.21 GB/s** (512M) | EXACT |
| **NVIDIA RTX 5090** (Blackwell GDDR7) | 1024 MB | 256 MB | **1,618.72 GB/s** (best 1,626.96) | **1,492.70 GB/s** | **1,545.46 GB/s** | EXACT `0x6d97e676ed3373a6` |
| **Pure Thea LLVM -O3 CPU** (i7-13700K, 16T AVX2) | 512 MB | 128 MB | **52.38 GB/s** | **47.91 GB/s** | **48.33 GB/s** | Verified (`sum=-32768`) |

> **Takeaway:** On Apple M6, both CPU (NEON) and Metal GPU converge tightly to the exact same **~130–140 GB/s** unified memory physical ceiling. On RTX 5090, cold 1 GB GDDR7 peaks at **1,619–1,627 GB/s** (~91% of 1,792 GB/s theoretical pin bandwidth).

---

## Experiment 2: Cache / SLC / On-Chip SRAM Cliff Sweep (Mirage A)

### Apple M6 CPU (12-Thread NEON) vs. Apple M6 Metal GPU (Sequential Full-Buffer Dispatches)

| Working Set | M6 CPU (12T NEON) | M6 CPU Regime | M6 Metal GPU (Seq. Dispatches) | M6 GPU Regime |
| :---: | :---: | :--- | :---: | :--- |
| **256 KB** | **1,194.21 GB/s** | L1 Cache (>1 TB/s mirage!) | — | Dispatch-overhead bound |
| **1 MB** | **1,123.56 GB/s** | L1/L2 Cache (>1 TB/s mirage!) | — | Dispatch-overhead bound |
| **2 MB** | — | — | **239.0–263.0 GB/s** | GPU L2 / SLC Resident |
| **8 MB** | **725.67 GB/s** | Shared L2 Cache | **250+ GB/s** | GPU L2 / SLC Resident |
| **12 MB** | — | — | **~240 GB/s** | Edge of GPU L2 / SLC |
| **16 MB** | **660.87 GB/s** | L2 -> SLC Transition | **139–143 GB/s** | **Sharp cliff to Unified DRAM!** |
| **32 MB** | **433.70 GB/s** | SLC Resident | **139–143 GB/s** | Unified DRAM Floor |
| **64 MB** | **204.35 GB/s** | SLC Spill Transition | **139–143 GB/s** | Unified DRAM Floor |
| **128–512 MB** | **124.88–148.02 GB/s** | **True Unified DRAM Floor** | **139–143 GB/s** | **True Unified DRAM Floor** |

### NVIDIA RTX 5090 (Blackwell `sm_120`, 96 MB L2 — Sequential Full-Buffer Launches)

| Working Set | RTX 5090 Read BW (Steady P0) | Regime |
| :---: | :---: | :--- |
| **32 MB** | **4,019 GB/s** | On-Chip 96 MB L2 Cache |
| **64 MB** | **4,640 GB/s** | On-Chip 96 MB L2 Cache |
| **80 MB** | **5,443.14 GB/s** | Peak 96 MB L2 Cache (**3.4× GDDR7!**) |
| **96 MB** | **4,156–5,424 GB/s** | Edge of 96 MB L2 Cache |
| **128 MB** | **1,585.97–1,594.98 GB/s** | **Sharp cliff to Physical GDDR7!** |
| **1024 MB** | **1,618.72–1,672.85 GB/s** | **True Physical GDDR7 Floor** |

> **Takeaway:** Any benchmark on Apple Silicon whose working set fits in L1/L2 (<= 1 MB on M6 CPU) effortlessly reports **1,100–1,400+ GB/s** ("1,381 GB/s on a 150 GB/s bus!"). On RTX 5090, staying inside the 96 MB L2 effortlessly reports **5.4 TB/s** — a **3.4× mirage** over true GDDR7 bandwidth!

---

## Experiment 3: Zero-Page CoW & GPU In-Kernel Loop Mirages (Mirages B & C)

### Mirage B — Untouched Zero-Page Copy-on-Write (`mmap` / `calloc`) on Apple M6 CPU

| Buffer Size | Untouched `mmap` (Pass 2, Zero-Page CoW) | Dirtied Random Pages (Pass 3, True DRAM) | Bogus Speedup | Anti-Mirage Detector |
| :---: | :---: | :---: | :---: | :--- |
| **64 MB** | **218.83 GB/s** (`chk=0x0`) | **98.73 GB/s** (non-zero) | **2.22× mirage** | CAUGHT: `0/1024` non-zero samples! |
| **1024 MB** | **117.09 GB/s** (`chk=0x0`, TLB-walk bound across 65,536 16 KB pages!) | **139.99 GB/s** (non-zero) | 0.84× (TLB miss bottleneck) | CAUGHT: `0/1024` non-zero samples! |

### Mirage C — GPU In-Kernel Repetition Loop vs. Honest Sequential Dispatches

| Platform & Buffer | In-Kernel `reps=16` (`stride=0`, Compiler/Reg Hoist) | In-Kernel `reps=16` (`stride=256`, Wave L2 Locality) | **16 Honest Sequential Launches (True DRAM Floor)** | Bogus Amplification |
| :--- | :---: | :---: | :---: | :---: |
| **Apple M6 Metal (256 MB)** | **1,274.33 GB/s** | **862.69 GB/s** | **145.19 GB/s** | **8.78× / 5.94× MIRAGE!** |
| **NVIDIA RTX 5090 (512 MB)** | **4,525.44–4,943.38 GB/s** | **4,923.52–5,492.51 GB/s** | **1,660.40 GB/s** | **2.98× / 3.31× MIRAGE!** |

> **Why Mirage C is so dangerous:** Putting `for (int r = 0; r < 16; ++r)` *inside* a GPU kernel looks harmless, yet even with `stride=256` to foil register hoisting, each threadblock/wave finishes all 16 passes over its tiny slice before moving on — keeping its working slice hot in L2 cache and reporting **863–1,274 GB/s** on a 145 GB/s M6 bus! Only **separate sequential dispatches** across a >2×-L2/SLC buffer measure true DRAM traffic.

---

## Experiment 4: Real, Un-Cheatable >1 TB/s Logical & Effective Bandwidth Amplification

All measurements below run on **cold 512 MB (M6 / i7-13700K) or 1,024 MB (RTX 5090) buffers** after explicit cache/SLC eviction, with **independent CPU reference verification** (`diff=0.0000` or `0 bit diffs`).

### 4A. On-the-Fly 4-Bit (Q4) & 2-Bit (Q2) LUT Decompression to FP32

Every 1 byte read from cold DRAM is decoded on-the-fly in SIMD/GPU registers via a 16-entry (Q4) or 4-entry (Q2) lookup table into **8 bytes (2× FP32)** or **16 bytes (4× FP32)** of logical floating-point values, then reduced and verified against an exact integer/FP64 scalar reference:

| Platform (Cold Buffer) | Format | Expansion | Physical DRAM BW | **Logical FP32 BW** | Ratio vs. Phys Ceiling | Accuracy |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **Apple M6 CPU** (512 MB, NEON) | Q4 LUT -> FP32 | 8× | 113.33 GB/s | **906.61 GB/s** | **6.70×** | Exact match |
| **Apple M6 CPU** (512 MB, NEON) | Q2 LUT -> FP32 | 16× | 97.37 GB/s | **1,557.95 GB/s (1.56 TB/s)** | **11.52×** | Exact match |
| **Apple M6 Metal GPU** (512 MB) | Q4 LUT -> FP32 | 8× | 140.85 GB/s | **1,126.81 GB/s (1.13 TB/s)** | **8.08×** | `diff=0.0000` |
| **Apple M6 Metal GPU** (512 MB) | Q2 LUT -> FP32 | 16× | 144.45 GB/s | **2,311.14 GB/s (2.31 TB/s)** | **16.58×** | `diff=0.0000` |
| **NVIDIA RTX 5090** (1024 MB, `__shfl_sync` warp LUT) | Q4 LUT -> FP32 | 8× | **1,564.75 GB/s** | **12,517.97 GB/s (12.52 TB/s)** | **7.73×** | `diff=0.0000` |
| **NVIDIA RTX 5090** (1024 MB, reg-select LUT) | Q2 LUT -> FP32 | 16× | **1,576.81 GB/s** | **25,228.90 GB/s (25.23 TB/s)** | **15.59×** | `diff=0.0000` |
| **Pure Thea LLVM -O3 CPU** (512 MB, i7-13700K 16T) | Q4 LUT -> FP32 | 8× | 18.29 GB/s | **146.32 GB/s** | **2.79×** | Exact (`-11352.875`) |
| **Pure Thea LLVM -O3 CPU** (512 MB, i7-13700K 16T) | Q2 LUT -> FP32 | 16× | 8.01 GB/s | **128.22 GB/s** | **2.45×** | Exact (`133.734375`) |

> **Engineering insight on Blackwell (`sm_120`):** Initial RTX 5090 Q4/Q2 kernels indexed `__constant__ float c_lut16[16]`, which serialized warp lookups down to `266 GB/s` physical (`2.13 TB/s` logical). Replacing constant-cache indexing with a **warp-register `__shfl_sync(0xFFFFFFFFu, my_lut, nibble)` LUT** for Q4 and **pure register `selp` LUT** for Q2 lifted physical throughput **5.88×** right to the GDDR7 wire limit (**1,565–1,577 GB/s**), unlocking **12.52 TB/s (Q4)** and **25.23 TB/s (Q2)** of verified FP32 throughput!

### 4B. Fused 1-Pass Register-Tiled Pipeline vs. Unfused 8-Pass Pipeline

Eight sequential affine-clamp stages (`x = clamp(fma(x, a_k, b_k), -2, 2)`) executed either as 8 separate DRAM read+write passes (16× buffer traffic) or fused into registers in 1 single DRAM read+write pass (2× buffer traffic), verified **bit-for-bit identical (`0` ULP differences across every single float)**:

| Platform (Cold Buffer) | Unfused 8-Pass | Fused 1-Pass | Wall-Clock Speedup | Physical DRAM BW | **Effective Memory BW** | Bit Verification |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **Apple M6 CPU** (512 MB, 134.2M F32) | 77.95 ms | **13.03 ms** | **5.98×** | 82.41 GB/s | **659.30 GB/s** | **0 / 134,217,728 diffs** |
| **Apple M6 Metal GPU** (512 MB, 134.2M F32) | 65.21 ms | **8.00 ms** | **8.15×** | 134.22 GB/s | **1,073.78 GB/s (1.07 TB/s)** | **0 / 134,217,728 diffs** |
| **NVIDIA RTX 5090** (1024 MB, 268.4M F32) | 12.12 ms | **1.48 ms** | **8.18×** | 1,449.03 GB/s | **11,592.23 GB/s (11.59 TB/s)** | **0 / 268,435,456 diffs** |
| **Pure Thea LLVM -O3 CPU** (512 MB, i7-13700K 16T) | 174.40 ms | **22.74 ms** | **7.67×** | 47.23 GB/s | **377.83 GB/s** | **0 / 134,217,728 diffs** |

---

## Reproducible Build & Run Commands

### 1. Apple M6 CPU (macOS arm64, NEON)
```bash
clang++ -std=c++20 -O3 -mcpu=native -pthread benchmarks/bandwidth_lab/m6_cpu_bw.cpp -o /tmp/m6_cpu_bw
/tmp/m6_cpu_bw
```

### 2. Apple M6 Metal GPU (macOS arm64, Metal 4)
```bash
clang++ -std=c++20 -O3 -fobjc-arc -framework Metal -framework Foundation \
    benchmarks/bandwidth_lab/m6_metal_bw.mm -o /tmp/m6_metal_bw
/tmp/m6_metal_bw
```

### 3. NVIDIA RTX 5090 (Windows x64, CUDA 13.3, Blackwell `sm_120`)
```bat
call "C:\BuildTools\VC\Auxiliary\Build\vcvars64.bat"
nvcc -std=c++20 -O3 -arch=sm_120 benchmarks\bandwidth_lab\rtx5090_bw.cu -o rtx5090_bw.exe
rtx5090_bw.exe
```

### 4. Pure Thea LLVM 23 `-O3` Multi-Threaded AVX2 CPU (Windows x64, i7-13700K DDR5)
```bat
bin\thea.cmd compile benchmarks\bandwidth_lab\thea_cpu_bw.th thea_cpu_bw.exe --release --cpu native
thea_cpu_bw.exe
```
