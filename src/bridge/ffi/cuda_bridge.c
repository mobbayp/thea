// Dynamic NVIDIA CUDA Driver + NVRTC + cuBLAS C11 bridge for Thea's unified LLVM 23 backend.
// Loads nvcuda.dll / libcuda.so.1, nvrtc64_130_0.dll / libnvrtc.so, and cublas64_13.dll / libcublas.so
// at runtime with ZERO hard link dependencies on non-CUDA hosts.
// Thread-safe dynamic loaders, per-device NVRTC kernel cache & cuBLAS handle locking, and automatic
// CUcontext binding on every call for rock-solid multi-GPU & multi-thread concurrency.

#ifdef _WIN32
#ifndef _CRT_SECURE_NO_WARNINGS
#define _CRT_SECURE_NO_WARNINGS
#endif
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
#else
#include <dlfcn.h>
#include <pthread.h>
#endif

#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(_MSC_VER) && !defined(__clang__)
#define THEA_CUDA_TLS __declspec(thread)
#else
#define THEA_CUDA_TLS _Thread_local
#endif

// --- Cross-platform mutex (SRWLOCK on Windows, pthread_mutex_t on POSIX) ---
#ifdef _WIN32
typedef SRWLOCK TheaCudaMutex;
#define THEA_CUDA_MUTEX_INIT SRWLOCK_INIT
static inline void thea_cuda_mutex_init(TheaCudaMutex *m) { InitializeSRWLock(m); }
static inline void thea_cuda_mutex_destroy(TheaCudaMutex *m) { (void)m; }
static inline void thea_cuda_mutex_lock(TheaCudaMutex *m) { AcquireSRWLockExclusive(m); }
static inline void thea_cuda_mutex_unlock(TheaCudaMutex *m) { ReleaseSRWLockExclusive(m); }
#else
typedef pthread_mutex_t TheaCudaMutex;
#define THEA_CUDA_MUTEX_INIT PTHREAD_MUTEX_INITIALIZER
static inline void thea_cuda_mutex_init(TheaCudaMutex *m) { pthread_mutex_init(m, NULL); }
static inline void thea_cuda_mutex_destroy(TheaCudaMutex *m) { pthread_mutex_destroy(m); }
static inline void thea_cuda_mutex_lock(TheaCudaMutex *m) { pthread_mutex_lock(m); }
static inline void thea_cuda_mutex_unlock(TheaCudaMutex *m) { pthread_mutex_unlock(m); }
#endif

// --- Minimal CUDA Driver / NVRTC / cuBLAS ABI types (header-free) ---
typedef int CUresult;
typedef int CUdevice;
typedef void *CUcontext;
typedef void *CUmodule;
typedef void *CUfunction;
typedef void *CUstream;
typedef void *CUevent;
typedef uint64_t CUdeviceptr;

typedef int nvrtcResult;
typedef void *nvrtcProgram;

typedef int cublasStatus_t;
typedef void *cublasHandle_t;

enum {
    THEA_CU_SUCCESS = 0,
    THEA_CU_DEVICE_ATTR_MP_COUNT = 16,
    THEA_CU_DEVICE_ATTR_CC_MAJOR = 75,
    THEA_CU_DEVICE_ATTR_CC_MINOR = 76,
    THEA_CU_STREAM_NON_BLOCKING = 1,
    THEA_CU_JIT_INFO_LOG_BUFFER = 3,
    THEA_CU_JIT_INFO_LOG_BUFFER_SIZE_BYTES = 4,
    THEA_CU_JIT_ERROR_LOG_BUFFER = 5,
    THEA_CU_JIT_ERROR_LOG_BUFFER_SIZE_BYTES = 6,
    THEA_CUBLAS_OP_N = 0,
    THEA_CUBLAS_OP_T = 1
};

typedef struct TheaCudaApi {
    int tried;
    int loaded;
    void *lib;
    CUresult (*cuInit)(unsigned int);
    CUresult (*cuDeviceGetCount)(int *);
    CUresult (*cuDeviceGet)(CUdevice *, int);
    CUresult (*cuDeviceGetName)(char *, int, CUdevice);
    CUresult (*cuDeviceTotalMem_v2)(size_t *, CUdevice);
    CUresult (*cuDeviceGetAttribute)(int *, int, CUdevice);
    CUresult (*cuCtxCreate_v2)(CUcontext *, unsigned int, CUdevice);
    CUresult (*cuCtxDestroy_v2)(CUcontext);
    CUresult (*cuCtxSetCurrent)(CUcontext);
    CUresult (*cuCtxSynchronize)(void);
    CUresult (*cuMemAlloc_v2)(CUdeviceptr *, size_t);
    CUresult (*cuMemFree_v2)(CUdeviceptr);
    CUresult (*cuMemGetInfo_v2)(size_t *, size_t *);
    CUresult (*cuMemHostAlloc)(void **, size_t, unsigned int);
    CUresult (*cuMemFreeHost)(void *);
    CUresult (*cuMemsetD8_v2)(CUdeviceptr, unsigned char, size_t);
    CUresult (*cuMemsetD8Async)(CUdeviceptr, unsigned char, size_t, CUstream);
    CUresult (*cuMemcpyHtoD_v2)(CUdeviceptr, const void *, size_t);
    CUresult (*cuMemcpyHtoDAsync_v2)(CUdeviceptr, const void *, size_t, CUstream);
    CUresult (*cuMemcpyDtoH_v2)(void *, CUdeviceptr, size_t);
    CUresult (*cuMemcpyDtoHAsync_v2)(void *, CUdeviceptr, size_t, CUstream);
    CUresult (*cuMemcpyDtoD_v2)(CUdeviceptr, CUdeviceptr, size_t);
    CUresult (*cuMemcpyDtoDAsync_v2)(CUdeviceptr, CUdeviceptr, size_t, CUstream);
    CUresult (*cuModuleLoadData)(CUmodule *, const void *);
    CUresult (*cuModuleLoadDataEx)(CUmodule *, const void *, unsigned int, int *, void **);
    CUresult (*cuModuleUnload)(CUmodule);
    CUresult (*cuModuleGetFunction)(CUfunction *, CUmodule, const char *);
    CUresult (*cuLaunchKernel)(CUfunction, unsigned int, unsigned int, unsigned int,
                               unsigned int, unsigned int, unsigned int,
                               unsigned int, CUstream, void **, void **);
    CUresult (*cuStreamCreate)(CUstream *, unsigned int);
    CUresult (*cuStreamDestroy_v2)(CUstream);
    CUresult (*cuStreamSynchronize)(CUstream);
    CUresult (*cuStreamWaitEvent)(CUstream, CUevent, unsigned int);
    CUresult (*cuEventCreate)(CUevent *, unsigned int);
    CUresult (*cuEventDestroy_v2)(CUevent);
    CUresult (*cuEventRecord)(CUevent, CUstream);
    CUresult (*cuEventSynchronize)(CUevent);
    CUresult (*cuEventElapsedTime)(float *, CUevent, CUevent);
} TheaCudaApi;

typedef struct TheaNvrtcApi {
    int tried;
    int loaded;
    void *lib;
    nvrtcResult (*nvrtcCreateProgram)(nvrtcProgram *, const char *, const char *, int, const char *const *, const char *const *);
    nvrtcResult (*nvrtcDestroyProgram)(nvrtcProgram *);
    nvrtcResult (*nvrtcCompileProgram)(nvrtcProgram, int, const char *const *);
    nvrtcResult (*nvrtcGetPTXSize)(nvrtcProgram, size_t *);
    nvrtcResult (*nvrtcGetPTX)(nvrtcProgram, char *);
    nvrtcResult (*nvrtcGetProgramLogSize)(nvrtcProgram, size_t *);
    nvrtcResult (*nvrtcGetProgramLog)(nvrtcProgram, char *);
    const char *(*nvrtcGetErrorString)(nvrtcResult);
} TheaNvrtcApi;

typedef struct TheaCublasApi {
    int tried;
    int loaded;
    void *lib;
    cublasStatus_t (*cublasCreate_v2)(cublasHandle_t *);
    cublasStatus_t (*cublasDestroy_v2)(cublasHandle_t);
    cublasStatus_t (*cublasSetStream_v2)(cublasHandle_t, CUstream);
    cublasStatus_t (*cublasSgemm_v2)(cublasHandle_t, int, int, int, int, int,
                                     const float *, const float *, int,
                                     const float *, int,
                                     const float *, float *, int);
    cublasStatus_t (*cublasDgemm_v2)(cublasHandle_t, int, int, int, int, int,
                                     const double *, const double *, int,
                                     const double *, int,
                                     const double *, double *, int);
} TheaCublasApi;

static TheaCudaMutex g_loader_lock = THEA_CUDA_MUTEX_INIT;
static TheaCudaApi g_cu = {0};
static TheaNvrtcApi g_nvrtc = {0};
static TheaCublasApi g_cublas = {0};

static THEA_CUDA_TLS char g_err_buf[2048];
static THEA_CUDA_TLS int64_t g_err_len = 0;

static void cuda_set_err(const char *msg) {
    if (!msg) {
        g_err_buf[0] = '\0';
        g_err_len = 0;
        return;
    }
    size_t n = strlen(msg);
    if (n >= sizeof(g_err_buf)) n = sizeof(g_err_buf) - 1;
    memcpy(g_err_buf, msg, n);
    g_err_buf[n] = '\0';
    g_err_len = (int64_t)n;
}

static void cuda_set_rc_err(const char *op, int rc) {
    char tmp[256];
    snprintf(tmp, sizeof(tmp), "%s failed (CUDA status %d)", op, rc);
    cuda_set_err(tmp);
}

static char *cuda_strdup(const char *s) {
    size_t n = s ? strlen(s) : 0;
    char *copy = (char *)malloc(n + 1);
    if (!copy) return NULL;
    if (n > 0) memcpy(copy, s, n);
    copy[n] = '\0';
    return copy;
}

const char *thea_cuda_last_error(void) { return g_err_buf; }
int64_t thea_cuda_last_error_len(void) { return g_err_len; }

// --- Self-contained owned byte/string buffer for FFI returns ---
typedef struct TheaCudaBuf {
    char *data;
    int64_t len;
} TheaCudaBuf;

static TheaCudaBuf *cuda_buf_new(const char *src, int64_t len) {
    TheaCudaBuf *b = (TheaCudaBuf *)calloc(1, sizeof(TheaCudaBuf));
    if (!b) return NULL;
    b->data = (char *)malloc((size_t)(len > 0 ? len : 0) + 1);
    if (!b->data) {
        free(b);
        return NULL;
    }
    if (src && len > 0) memcpy(b->data, src, (size_t)len);
    b->data[len > 0 ? len : 0] = '\0';
    b->len = len > 0 ? len : 0;
    return b;
}

const char *thea_cuda_buf_data(void *ptr) {
    TheaCudaBuf *b = (TheaCudaBuf *)ptr;
    return (b && b->data) ? b->data : "";
}

int64_t thea_cuda_buf_len(void *ptr) {
    TheaCudaBuf *b = (TheaCudaBuf *)ptr;
    return b ? b->len : 0;
}

void thea_cuda_buf_free(void *ptr) {
    TheaCudaBuf *b = (TheaCudaBuf *)ptr;
    if (!b) return;
    free(b->data);
    free(b);
}

// --- Dynamic library loading helpers ---
#if !defined(__APPLE__)
static void *thea_dl_open(const char *path) {
#ifdef _WIN32
    HMODULE h = LoadLibraryExA(path, NULL, LOAD_WITH_ALTERED_SEARCH_PATH);
    if (!h) h = LoadLibraryA(path);
    return (void *)h;
#else
    return dlopen(path, RTLD_LAZY | RTLD_LOCAL);
#endif
}

static void thea_dl_close(void *lib) {
    if (!lib) return;
#ifdef _WIN32
    FreeLibrary((HMODULE)lib);
#else
    dlclose(lib);
#endif
}
#endif

static void *thea_dl_sym(void *lib, const char *name) {
    if (!lib) return NULL;
#ifdef _WIN32
    union { FARPROC p; void *v; } u;
    u.p = GetProcAddress((HMODULE)lib, name);
    return u.v;
#else
    return dlsym(lib, name);
#endif
}

#if !defined(__APPLE__)
static void *thea_dl_open_cuda_toolkit_dll(const char *const *names, int count) {
    for (int i = 0; i < count; i++) {
        void *h = thea_dl_open(names[i]);
        if (h) return h;
    }
#ifdef _WIN32
    const char *cuda_path = getenv("CUDA_PATH");
    const char *sub_dirs[2] = {"\\bin\\x64\\", "\\bin\\"};
    char full[4096];
    if (cuda_path && cuda_path[0]) {
        for (int s = 0; s < 2; s++) {
            for (int i = 0; i < count; i++) {
                int n = snprintf(full, sizeof(full), "%s%s%s", cuda_path, sub_dirs[s], names[i]);
                if (n < 0 || (size_t)n >= sizeof(full)) continue;
                void *h = thea_dl_open(full);
                if (h) return h;
            }
        }
    }
    const char *fallbacks[4] = {
        "C:\\Program Files\\NVIDIA GPU Computing Toolkit\\CUDA\\v13.3\\bin\\x64\\",
        "C:\\Program Files\\NVIDIA GPU Computing Toolkit\\CUDA\\v13.0\\bin\\x64\\",
        "C:\\Program Files\\NVIDIA GPU Computing Toolkit\\CUDA\\v12.8\\bin\\",
        "C:\\Program Files\\NVIDIA GPU Computing Toolkit\\CUDA\\v12.6\\bin\\"
    };
    for (int f = 0; f < 4; f++) {
        for (int i = 0; i < count; i++) {
            int n = snprintf(full, sizeof(full), "%s%s", fallbacks[f], names[i]);
            if (n < 0 || (size_t)n >= sizeof(full)) continue;
            void *h = thea_dl_open(full);
            if (h) return h;
        }
    }
#else
    char full[4096];
    const char *env_vars[2] = {"CUDA_PATH", "CUDA_HOME"};
#if defined(__aarch64__)
    const char *env_subs[4] = {"/lib64/", "/targets/sbsa-linux/lib/", "/lib/", "/targets/x86_64-linux/lib/"};
#else
    const char *env_subs[4] = {"/lib64/", "/targets/x86_64-linux/lib/", "/lib/", "/targets/sbsa-linux/lib/"};
#endif
    for (int e = 0; e < 2; e++) {
        const char *base = getenv(env_vars[e]);
        if (!base || !base[0]) continue;
        for (int s = 0; s < 4; s++) {
            for (int i = 0; i < count; i++) {
                int n = snprintf(full, sizeof(full), "%s%s%s", base, env_subs[s], names[i]);
                if (n < 0 || (size_t)n >= sizeof(full)) continue;
                void *h = thea_dl_open(full);
                if (h) return h;
            }
        }
    }
    const char *fallbacks[] = {
#if defined(__aarch64__)
        "/usr/local/cuda/targets/sbsa-linux/lib/",
        "/usr/local/cuda/lib64/",
        "/usr/local/cuda-13.3/targets/sbsa-linux/lib/",
        "/usr/local/cuda-13/targets/sbsa-linux/lib/",
        "/usr/local/cuda-12/targets/sbsa-linux/lib/",
        "/usr/local/cuda-13/lib64/",
        "/usr/local/cuda-12/lib64/",
        "/opt/cuda/targets/sbsa-linux/lib/",
        "/opt/cuda/lib64/",
        "/usr/lib/aarch64-linux-gnu/",
        "/usr/lib64/"
#else
        "/usr/local/cuda/targets/x86_64-linux/lib/",
        "/usr/local/cuda/lib64/",
        "/usr/local/cuda-13.3/targets/x86_64-linux/lib/",
        "/usr/local/cuda-13/targets/x86_64-linux/lib/",
        "/usr/local/cuda-12/targets/x86_64-linux/lib/",
        "/usr/local/cuda-13/lib64/",
        "/usr/local/cuda-12/lib64/",
        "/opt/cuda/targets/x86_64-linux/lib/",
        "/opt/cuda/lib64/",
        "/usr/lib/x86_64-linux-gnu/",
        "/usr/lib64/"
#endif
    };
    for (size_t f = 0; f < sizeof(fallbacks) / sizeof(fallbacks[0]); f++) {
        for (int i = 0; i < count; i++) {
            int n = snprintf(full, sizeof(full), "%s%s", fallbacks[f], names[i]);
            if (n < 0 || (size_t)n >= sizeof(full)) continue;
            void *h = thea_dl_open(full);
            if (h) return h;
        }
    }
#endif
    return NULL;
}
#endif

#define LOAD_SYM(api, lib, field, sym) \
    do { void *_p = thea_dl_sym((lib), (sym)); memcpy(&(api).field, &_p, sizeof(_p)); } while (0)

static int ensure_cuda_driver(void) {
    thea_cuda_mutex_lock(&g_loader_lock);
    if (g_cu.tried) {
        int ok = g_cu.loaded;
        thea_cuda_mutex_unlock(&g_loader_lock);
        return ok;
    }
    g_cu.tried = 1;
#ifdef _WIN32
    g_cu.lib = thea_dl_open("nvcuda.dll");
#elif defined(__APPLE__)
    g_cu.lib = NULL;
#else
    const char *driver_candidates[] = {
        "libcuda.so.1",
        "libcuda.so",
        "/usr/lib/wsl/lib/libcuda.so.1",
#if defined(__aarch64__)
        "/usr/lib/aarch64-linux-gnu/libcuda.so.1",
#else
        "/usr/lib/x86_64-linux-gnu/libcuda.so.1",
#endif
        "/usr/lib64/libcuda.so.1"
    };
    for (size_t i = 0; i < sizeof(driver_candidates) / sizeof(driver_candidates[0]); i++) {
        g_cu.lib = thea_dl_open(driver_candidates[i]);
        if (g_cu.lib) break;
    }
#endif
    if (!g_cu.lib) {
        thea_cuda_mutex_unlock(&g_loader_lock);
        cuda_set_err("CUDA driver (nvcuda.dll / libcuda.so.1) not available");
        return 0;
    }
    LOAD_SYM(g_cu, g_cu.lib, cuInit, "cuInit");
    LOAD_SYM(g_cu, g_cu.lib, cuDeviceGetCount, "cuDeviceGetCount");
    LOAD_SYM(g_cu, g_cu.lib, cuDeviceGet, "cuDeviceGet");
    LOAD_SYM(g_cu, g_cu.lib, cuDeviceGetName, "cuDeviceGetName");
    LOAD_SYM(g_cu, g_cu.lib, cuDeviceTotalMem_v2, "cuDeviceTotalMem_v2");
    LOAD_SYM(g_cu, g_cu.lib, cuDeviceGetAttribute, "cuDeviceGetAttribute");
    LOAD_SYM(g_cu, g_cu.lib, cuCtxCreate_v2, "cuCtxCreate_v2");
    LOAD_SYM(g_cu, g_cu.lib, cuCtxDestroy_v2, "cuCtxDestroy_v2");
    LOAD_SYM(g_cu, g_cu.lib, cuCtxSetCurrent, "cuCtxSetCurrent");
    LOAD_SYM(g_cu, g_cu.lib, cuCtxSynchronize, "cuCtxSynchronize");
    LOAD_SYM(g_cu, g_cu.lib, cuMemAlloc_v2, "cuMemAlloc_v2");
    LOAD_SYM(g_cu, g_cu.lib, cuMemFree_v2, "cuMemFree_v2");
    LOAD_SYM(g_cu, g_cu.lib, cuMemGetInfo_v2, "cuMemGetInfo_v2");
    LOAD_SYM(g_cu, g_cu.lib, cuMemHostAlloc, "cuMemHostAlloc");
    LOAD_SYM(g_cu, g_cu.lib, cuMemFreeHost, "cuMemFreeHost");
    LOAD_SYM(g_cu, g_cu.lib, cuMemsetD8_v2, "cuMemsetD8_v2");
    LOAD_SYM(g_cu, g_cu.lib, cuMemsetD8Async, "cuMemsetD8Async");
    LOAD_SYM(g_cu, g_cu.lib, cuMemcpyHtoD_v2, "cuMemcpyHtoD_v2");
    LOAD_SYM(g_cu, g_cu.lib, cuMemcpyHtoDAsync_v2, "cuMemcpyHtoDAsync_v2");
    LOAD_SYM(g_cu, g_cu.lib, cuMemcpyDtoH_v2, "cuMemcpyDtoH_v2");
    LOAD_SYM(g_cu, g_cu.lib, cuMemcpyDtoHAsync_v2, "cuMemcpyDtoHAsync_v2");
    LOAD_SYM(g_cu, g_cu.lib, cuMemcpyDtoD_v2, "cuMemcpyDtoD_v2");
    LOAD_SYM(g_cu, g_cu.lib, cuMemcpyDtoDAsync_v2, "cuMemcpyDtoDAsync_v2");
    LOAD_SYM(g_cu, g_cu.lib, cuModuleLoadData, "cuModuleLoadData");
    LOAD_SYM(g_cu, g_cu.lib, cuModuleLoadDataEx, "cuModuleLoadDataEx");
    LOAD_SYM(g_cu, g_cu.lib, cuModuleUnload, "cuModuleUnload");
    LOAD_SYM(g_cu, g_cu.lib, cuModuleGetFunction, "cuModuleGetFunction");
    LOAD_SYM(g_cu, g_cu.lib, cuLaunchKernel, "cuLaunchKernel");
    LOAD_SYM(g_cu, g_cu.lib, cuStreamCreate, "cuStreamCreate");
    LOAD_SYM(g_cu, g_cu.lib, cuStreamDestroy_v2, "cuStreamDestroy_v2");
    LOAD_SYM(g_cu, g_cu.lib, cuStreamSynchronize, "cuStreamSynchronize");
    LOAD_SYM(g_cu, g_cu.lib, cuStreamWaitEvent, "cuStreamWaitEvent");
    LOAD_SYM(g_cu, g_cu.lib, cuEventCreate, "cuEventCreate");
    LOAD_SYM(g_cu, g_cu.lib, cuEventDestroy_v2, "cuEventDestroy_v2");
    LOAD_SYM(g_cu, g_cu.lib, cuEventRecord, "cuEventRecord");
    LOAD_SYM(g_cu, g_cu.lib, cuEventSynchronize, "cuEventSynchronize");
    LOAD_SYM(g_cu, g_cu.lib, cuEventElapsedTime, "cuEventElapsedTime");

    if (!g_cu.cuInit || !g_cu.cuDeviceGetCount || !g_cu.cuDeviceGet || !g_cu.cuCtxCreate_v2 || !g_cu.cuCtxSetCurrent) {
#if !defined(__APPLE__)
        thea_dl_close(g_cu.lib);
#endif
        g_cu.lib = NULL;
        thea_cuda_mutex_unlock(&g_loader_lock);
        cuda_set_err("CUDA driver missing required entry points");
        return 0;
    }
    CUresult rc = g_cu.cuInit(0);
    if (rc != THEA_CU_SUCCESS) {
        thea_cuda_mutex_unlock(&g_loader_lock);
        cuda_set_rc_err("cuInit", rc);
        return 0;
    }
    g_cu.loaded = 1;
    thea_cuda_mutex_unlock(&g_loader_lock);
    return 1;
}

static int ensure_nvrtc(void) {
    thea_cuda_mutex_lock(&g_loader_lock);
    if (g_nvrtc.tried) {
        int ok = g_nvrtc.loaded;
        thea_cuda_mutex_unlock(&g_loader_lock);
        return ok;
    }
    g_nvrtc.tried = 1;
#ifdef _WIN32
    const char *names[] = {"nvrtc64_130_0.dll", "nvrtc64_120_0.dll", "nvrtc64_112_0.dll"};
    g_nvrtc.lib = thea_dl_open_cuda_toolkit_dll(names, 3);
#elif defined(__APPLE__)
    g_nvrtc.lib = NULL;
#else
    const char *names[] = {"libnvrtc.so.13", "libnvrtc.so.13.0", "libnvrtc.so.12", "libnvrtc.so.11.2", "libnvrtc.so"};
    g_nvrtc.lib = thea_dl_open_cuda_toolkit_dll(names, 5);
#endif
    if (!g_nvrtc.lib) {
        thea_cuda_mutex_unlock(&g_loader_lock);
        cuda_set_err("NVRTC library (nvrtc64_130_0.dll / libnvrtc.so) not found");
        return 0;
    }
    LOAD_SYM(g_nvrtc, g_nvrtc.lib, nvrtcCreateProgram, "nvrtcCreateProgram");
    LOAD_SYM(g_nvrtc, g_nvrtc.lib, nvrtcDestroyProgram, "nvrtcDestroyProgram");
    LOAD_SYM(g_nvrtc, g_nvrtc.lib, nvrtcCompileProgram, "nvrtcCompileProgram");
    LOAD_SYM(g_nvrtc, g_nvrtc.lib, nvrtcGetPTXSize, "nvrtcGetPTXSize");
    LOAD_SYM(g_nvrtc, g_nvrtc.lib, nvrtcGetPTX, "nvrtcGetPTX");
    LOAD_SYM(g_nvrtc, g_nvrtc.lib, nvrtcGetProgramLogSize, "nvrtcGetProgramLogSize");
    LOAD_SYM(g_nvrtc, g_nvrtc.lib, nvrtcGetProgramLog, "nvrtcGetProgramLog");
    LOAD_SYM(g_nvrtc, g_nvrtc.lib, nvrtcGetErrorString, "nvrtcGetErrorString");
    if (!g_nvrtc.nvrtcCreateProgram || !g_nvrtc.nvrtcDestroyProgram ||
        !g_nvrtc.nvrtcCompileProgram || !g_nvrtc.nvrtcGetPTXSize || !g_nvrtc.nvrtcGetPTX) {
#if !defined(__APPLE__)
        thea_dl_close(g_nvrtc.lib);
#endif
        g_nvrtc.lib = NULL;
        thea_cuda_mutex_unlock(&g_loader_lock);
        cuda_set_err("NVRTC missing required entry points");
        return 0;
    }
    g_nvrtc.loaded = 1;
    thea_cuda_mutex_unlock(&g_loader_lock);
    return 1;
}

static int ensure_cublas(void) {
    thea_cuda_mutex_lock(&g_loader_lock);
    if (g_cublas.tried) {
        int ok = g_cublas.loaded;
        thea_cuda_mutex_unlock(&g_loader_lock);
        return ok;
    }
    g_cublas.tried = 1;
#ifdef _WIN32
    const char *names[] = {"cublas64_13.dll", "cublas64_12.dll", "cublas64_11.dll"};
    g_cublas.lib = thea_dl_open_cuda_toolkit_dll(names, 3);
#elif defined(__APPLE__)
    g_cublas.lib = NULL;
#else
    const char *names[] = {"libcublas.so.13", "libcublas.so.12", "libcublas.so.11", "libcublas.so"};
    g_cublas.lib = thea_dl_open_cuda_toolkit_dll(names, 4);
#endif
    if (!g_cublas.lib) {
        thea_cuda_mutex_unlock(&g_loader_lock);
        cuda_set_err("cuBLAS library (cublas64_13.dll / libcublas.so) not found");
        return 0;
    }
    LOAD_SYM(g_cublas, g_cublas.lib, cublasCreate_v2, "cublasCreate_v2");
    LOAD_SYM(g_cublas, g_cublas.lib, cublasDestroy_v2, "cublasDestroy_v2");
    LOAD_SYM(g_cublas, g_cublas.lib, cublasSetStream_v2, "cublasSetStream_v2");
    LOAD_SYM(g_cublas, g_cublas.lib, cublasSgemm_v2, "cublasSgemm_v2");
    LOAD_SYM(g_cublas, g_cublas.lib, cublasDgemm_v2, "cublasDgemm_v2");
    if (!g_cublas.cublasCreate_v2 || !g_cublas.cublasSgemm_v2) {
#if !defined(__APPLE__)
        thea_dl_close(g_cublas.lib);
#endif
        g_cublas.lib = NULL;
        thea_cuda_mutex_unlock(&g_loader_lock);
        cuda_set_err("cuBLAS missing required entry points");
        return 0;
    }
    g_cublas.loaded = 1;
    thea_cuda_mutex_unlock(&g_loader_lock);
    return 1;
}

// --- Per-device state & dynamically growing thread-safe NVRTC kernel cache ---

typedef struct TheaCudaKernel {
    void *dev;
    CUmodule mod;
    CUfunction fn;
    int cached;
} TheaCudaKernel;

typedef struct TheaCudaCacheEntry {
    uint64_t hash;
    size_t src_len;
    char *entry_name;
    char *src_copy;
    TheaCudaKernel *kern;
} TheaCudaCacheEntry;

typedef struct TheaCudaDevice {
    int ordinal;
    CUdevice cu_dev;
    CUcontext ctx;
    int cc_major;
    int cc_minor;
    int sm_count;
    size_t total_mem;
    char name[256];
    TheaCudaMutex lock;
    cublasHandle_t cublas;
    TheaCudaCacheEntry *cache;
    int cache_len;
    int cache_cap;
    float *f32_stage;
    size_t f32_stage_cap;
    int f32_stage_pinned;
} TheaCudaDevice;

static uint64_t cuda_fnv1a(const char *a, const char *b) {
    uint64_t h = 14695981039346656037ULL;
    if (a) {
        for (const unsigned char *p = (const unsigned char *)a; *p; p++) {
            h ^= (uint64_t)(*p);
            h *= 1099511628211ULL;
        }
    }
    h ^= 0xFFULL;
    h *= 1099511628211ULL;
    if (b) {
        for (const unsigned char *p = (const unsigned char *)b; *p; p++) {
            h ^= (uint64_t)(*p);
            h *= 1099511628211ULL;
        }
    }
    return h;
}

int32_t thea_cuda_available(void) {
    if (!ensure_cuda_driver()) return 0;
    int count = 0;
    if (g_cu.cuDeviceGetCount(&count) != THEA_CU_SUCCESS) return 0;
    return count > 0 ? 1 : 0;
}

int32_t thea_cuda_nvrtc_available(void) {
    return ensure_nvrtc() ? 1 : 0;
}

int32_t thea_cuda_cublas_available(void) {
    return ensure_cublas() ? 1 : 0;
}

int32_t thea_cuda_device_count(void) {
    if (!ensure_cuda_driver()) return 0;
    int count = 0;
    if (g_cu.cuDeviceGetCount(&count) != THEA_CU_SUCCESS) return 0;
    return (int32_t)count;
}

void *thea_cuda_device_name_buf(int32_t ordinal) {
    if (!ensure_cuda_driver()) return cuda_buf_new("", 0);
    CUdevice dev = 0;
    if (g_cu.cuDeviceGet(&dev, (int)ordinal) != THEA_CU_SUCCESS) return cuda_buf_new("", 0);
    char name[256];
    memset(name, 0, sizeof(name));
    if (g_cu.cuDeviceGetName(name, (int)sizeof(name) - 1, dev) != THEA_CU_SUCCESS) return cuda_buf_new("", 0);
    return cuda_buf_new(name, (int64_t)strlen(name));
}

int32_t thea_cuda_device_cc_major(int32_t ordinal) {
    if (!ensure_cuda_driver()) return 0;
    CUdevice dev = 0;
    int val = 0;
    if (g_cu.cuDeviceGet(&dev, (int)ordinal) != THEA_CU_SUCCESS) return 0;
    if (g_cu.cuDeviceGetAttribute(&val, THEA_CU_DEVICE_ATTR_CC_MAJOR, dev) != THEA_CU_SUCCESS) return 0;
    return (int32_t)val;
}

int32_t thea_cuda_device_cc_minor(int32_t ordinal) {
    if (!ensure_cuda_driver()) return 0;
    CUdevice dev = 0;
    int val = 0;
    if (g_cu.cuDeviceGet(&dev, (int)ordinal) != THEA_CU_SUCCESS) return 0;
    if (g_cu.cuDeviceGetAttribute(&val, THEA_CU_DEVICE_ATTR_CC_MINOR, dev) != THEA_CU_SUCCESS) return 0;
    return (int32_t)val;
}

int32_t thea_cuda_device_sm_count(int32_t ordinal) {
    if (!ensure_cuda_driver()) return 0;
    CUdevice dev = 0;
    int val = 0;
    if (g_cu.cuDeviceGet(&dev, (int)ordinal) != THEA_CU_SUCCESS) return 0;
    if (g_cu.cuDeviceGetAttribute(&val, THEA_CU_DEVICE_ATTR_MP_COUNT, dev) != THEA_CU_SUCCESS) return 0;
    return (int32_t)val;
}

int64_t thea_cuda_device_total_mem(int32_t ordinal) {
    if (!ensure_cuda_driver()) return 0;
    CUdevice dev = 0;
    size_t bytes = 0;
    if (g_cu.cuDeviceGet(&dev, (int)ordinal) != THEA_CU_SUCCESS) return 0;
    if (g_cu.cuDeviceTotalMem_v2(&bytes, dev) != THEA_CU_SUCCESS) return 0;
    return (int64_t)bytes;
}

int32_t thea_cuda_make_current(void *dev_ptr) {
    TheaCudaDevice *d = (TheaCudaDevice *)dev_ptr;
    if (!d || !d->ctx || !g_cu.cuCtxSetCurrent) {
        cuda_set_err("invalid CUDA device handle");
        return -1;
    }
    CUresult rc = g_cu.cuCtxSetCurrent(d->ctx);
    if (rc != THEA_CU_SUCCESS) {
        cuda_set_rc_err("cuCtxSetCurrent", rc);
        return (int32_t)rc;
    }
    return 0;
}

void *thea_cuda_open(int32_t ordinal) {
    cuda_set_err(NULL);
    if (!ensure_cuda_driver()) return NULL;
    CUdevice cu_dev = 0;
    CUresult rc = g_cu.cuDeviceGet(&cu_dev, (int)ordinal);
    if (rc != THEA_CU_SUCCESS) {
        cuda_set_rc_err("cuDeviceGet", rc);
        return NULL;
    }
    CUcontext ctx = NULL;
    rc = g_cu.cuCtxCreate_v2(&ctx, 0, cu_dev);
    if (rc != THEA_CU_SUCCESS) {
        cuda_set_rc_err("cuCtxCreate_v2", rc);
        return NULL;
    }
    TheaCudaDevice *d = (TheaCudaDevice *)calloc(1, sizeof(TheaCudaDevice));
    if (!d) {
        g_cu.cuCtxDestroy_v2(ctx);
        cuda_set_err("CUDA host OOM");
        return NULL;
    }
    d->ordinal = (int)ordinal;
    d->cu_dev = cu_dev;
    d->ctx = ctx;
    thea_cuda_mutex_init(&d->lock);
    g_cu.cuDeviceGetName(d->name, (int)sizeof(d->name) - 1, cu_dev);
    g_cu.cuDeviceTotalMem_v2(&d->total_mem, cu_dev);
    g_cu.cuDeviceGetAttribute(&d->cc_major, THEA_CU_DEVICE_ATTR_CC_MAJOR, cu_dev);
    g_cu.cuDeviceGetAttribute(&d->cc_minor, THEA_CU_DEVICE_ATTR_CC_MINOR, cu_dev);
    g_cu.cuDeviceGetAttribute(&d->sm_count, THEA_CU_DEVICE_ATTR_MP_COUNT, cu_dev);
    return d;
}

void thea_cuda_close(void *dev_ptr) {
    TheaCudaDevice *d = (TheaCudaDevice *)dev_ptr;
    if (!d) return;
    if (d->ctx && g_cu.cuCtxSetCurrent) {
        g_cu.cuCtxSetCurrent(d->ctx);
    }
    thea_cuda_mutex_lock(&d->lock);
    for (int i = 0; i < d->cache_len; i++) {
        free(d->cache[i].entry_name);
        free(d->cache[i].src_copy);
        TheaCudaKernel *k = d->cache[i].kern;
        if (k) {
            if (k->mod && g_cu.cuModuleUnload) g_cu.cuModuleUnload(k->mod);
            free(k);
        }
    }
    free(d->cache);
    d->cache = NULL;
    d->cache_len = 0;
    d->cache_cap = 0;
    if (d->f32_stage) {
        if (d->f32_stage_pinned && g_cu.cuMemFreeHost) {
            g_cu.cuMemFreeHost(d->f32_stage);
        } else {
            free(d->f32_stage);
        }
        d->f32_stage = NULL;
        d->f32_stage_cap = 0;
        d->f32_stage_pinned = 0;
    }
    if (d->cublas && g_cublas.cublasDestroy_v2) {
        g_cublas.cublasDestroy_v2(d->cublas);
        d->cublas = NULL;
    }
    thea_cuda_mutex_unlock(&d->lock);
    thea_cuda_mutex_destroy(&d->lock);
    if (d->ctx && g_cu.cuCtxDestroy_v2) {
        g_cu.cuCtxDestroy_v2(d->ctx);
        d->ctx = NULL;
    }
    free(d);
}

int32_t thea_cuda_dev_cc_major(void *dev_ptr) {
    TheaCudaDevice *d = (TheaCudaDevice *)dev_ptr;
    return d ? (int32_t)d->cc_major : 0;
}

int32_t thea_cuda_dev_cc_minor(void *dev_ptr) {
    TheaCudaDevice *d = (TheaCudaDevice *)dev_ptr;
    return d ? (int32_t)d->cc_minor : 0;
}

int32_t thea_cuda_dev_sm_count(void *dev_ptr) {
    TheaCudaDevice *d = (TheaCudaDevice *)dev_ptr;
    return d ? (int32_t)d->sm_count : 0;
}

int64_t thea_cuda_dev_total_mem(void *dev_ptr) {
    TheaCudaDevice *d = (TheaCudaDevice *)dev_ptr;
    return d ? (int64_t)d->total_mem : 0;
}

int32_t thea_cuda_mem_info(void *dev_ptr, int64_t *free_out, int64_t *total_out) {
    if (thea_cuda_make_current(dev_ptr) != 0) return -1;
    if (!g_cu.cuMemGetInfo_v2) {
        cuda_set_err("cuMemGetInfo_v2 not available in CUDA driver");
        return -1;
    }
    size_t free_b = 0;
    size_t total_b = 0;
    CUresult rc = g_cu.cuMemGetInfo_v2(&free_b, &total_b);
    if (rc != THEA_CU_SUCCESS) {
        cuda_set_rc_err("cuMemGetInfo_v2", rc);
        return (int32_t)rc;
    }
    if (free_out) *free_out = (int64_t)free_b;
    if (total_out) *total_out = (int64_t)total_b;
    return 0;
}

int64_t thea_cuda_mem_free_bytes(void *dev_ptr) {
    int64_t free_b = 0;
    if (thea_cuda_mem_info(dev_ptr, &free_b, NULL) != 0) return -1;
    return free_b;
}

int64_t thea_cuda_mem_total_bytes(void *dev_ptr) {
    int64_t total_b = 0;
    if (thea_cuda_mem_info(dev_ptr, NULL, &total_b) != 0) return -1;
    return total_b;
}

void *thea_cuda_dev_name_buf(void *dev_ptr) {
    TheaCudaDevice *d = (TheaCudaDevice *)dev_ptr;
    if (!d) return cuda_buf_new("", 0);
    return cuda_buf_new(d->name, (int64_t)strlen(d->name));
}

int32_t thea_cuda_sync(void *dev_ptr) {
    if (thea_cuda_make_current(dev_ptr) != 0) return -1;
    CUresult rc = g_cu.cuCtxSynchronize();
    if (rc != THEA_CU_SUCCESS) {
        cuda_set_rc_err("cuCtxSynchronize", rc);
        return (int32_t)rc;
    }
    return 0;
}

// --- Memory Allocation & Fast Bulk Transfers ---

uint64_t thea_cuda_alloc(void *dev_ptr, int64_t nbytes) {
    if (nbytes < 0) {
        cuda_set_err("negative byte count in thea_cuda_alloc");
        return 0;
    }
    if (thea_cuda_make_current(dev_ptr) != 0) return 0;
    size_t sz = nbytes > 0 ? (size_t)nbytes : 16;
    CUdeviceptr dptr = 0;
    CUresult rc = g_cu.cuMemAlloc_v2(&dptr, sz);
    if (rc != THEA_CU_SUCCESS) {
        cuda_set_rc_err("cuMemAlloc_v2", rc);
        return 0;
    }
    return (uint64_t)dptr;
}

void thea_cuda_free(void *dev_ptr, uint64_t dptr) {
    if (!dptr || !dev_ptr) return;
    if (thea_cuda_make_current(dev_ptr) != 0) return;
    g_cu.cuMemFree_v2((CUdeviceptr)dptr);
}

int32_t thea_cuda_memset_zero(void *dev_ptr, uint64_t dptr, int64_t nbytes) {
    if (nbytes < 0) { cuda_set_err("negative byte count in memset_zero"); return -1; }
    if (nbytes == 0) return 0;
    if (!dptr) { cuda_set_err("null device pointer in memset_zero"); return -1; }
    if (thea_cuda_make_current(dev_ptr) != 0) return -1;
    CUresult rc = g_cu.cuMemsetD8_v2((CUdeviceptr)dptr, 0, (size_t)nbytes);
    if (rc != THEA_CU_SUCCESS) {
        cuda_set_rc_err("cuMemsetD8_v2", rc);
        return (int32_t)rc;
    }
    return 0;
}

int32_t thea_cuda_memset_zero_async(void *dev_ptr, void *stream_ptr, uint64_t dptr, int64_t nbytes) {
    if (nbytes < 0) { cuda_set_err("negative byte count in memset_zero_async"); return -1; }
    if (nbytes == 0) return 0;
    if (!dptr) { cuda_set_err("null device pointer in memset_zero_async"); return -1; }
    if (thea_cuda_make_current(dev_ptr) != 0) return -1;
    if (g_cu.cuMemsetD8Async) {
        CUresult rc = g_cu.cuMemsetD8Async((CUdeviceptr)dptr, 0, (size_t)nbytes, (CUstream)stream_ptr);
        if (rc != THEA_CU_SUCCESS) {
            cuda_set_rc_err("cuMemsetD8Async", rc);
            return (int32_t)rc;
        }
        return 0;
    }
    CUresult rc = g_cu.cuMemsetD8_v2((CUdeviceptr)dptr, 0, (size_t)nbytes);
    if (rc != THEA_CU_SUCCESS) {
        cuda_set_rc_err("cuMemsetD8_v2", rc);
        return (int32_t)rc;
    }
    return 0;
}

int32_t thea_cuda_memcpy_dtod(void *dev_ptr, uint64_t dst, uint64_t src, int64_t nbytes) {
    if (nbytes < 0) { cuda_set_err("negative byte count in memcpy_dtod"); return -1; }
    if (nbytes == 0) return 0;
    if (!dst || !src) { cuda_set_err("null device pointer in memcpy_dtod"); return -1; }
    if (thea_cuda_make_current(dev_ptr) != 0) return -1;
    CUresult rc = g_cu.cuMemcpyDtoD_v2((CUdeviceptr)dst, (CUdeviceptr)src, (size_t)nbytes);
    if (rc != THEA_CU_SUCCESS) {
        cuda_set_rc_err("cuMemcpyDtoD_v2", rc);
        return (int32_t)rc;
    }
    return 0;
}

int32_t thea_cuda_memcpy_dtod_async(void *dev_ptr, void *stream_ptr, uint64_t dst, uint64_t src, int64_t nbytes) {
    if (nbytes < 0) { cuda_set_err("negative byte count in memcpy_dtod_async"); return -1; }
    if (nbytes == 0) return 0;
    if (!dst || !src) { cuda_set_err("null device pointer in memcpy_dtod_async"); return -1; }
    if (thea_cuda_make_current(dev_ptr) != 0) return -1;
    if (g_cu.cuMemcpyDtoDAsync_v2) {
        CUresult rc = g_cu.cuMemcpyDtoDAsync_v2((CUdeviceptr)dst, (CUdeviceptr)src, (size_t)nbytes, (CUstream)stream_ptr);
        if (rc != THEA_CU_SUCCESS) {
            cuda_set_rc_err("cuMemcpyDtoDAsync_v2", rc);
            return (int32_t)rc;
        }
        return 0;
    }
    CUresult rc = g_cu.cuMemcpyDtoD_v2((CUdeviceptr)dst, (CUdeviceptr)src, (size_t)nbytes);
    if (rc != THEA_CU_SUCCESS) {
        cuda_set_rc_err("cuMemcpyDtoD_v2", rc);
        return (int32_t)rc;
    }
    return 0;
}

int32_t thea_cuda_memcpy_htod_async(void *dev_ptr, void *stream_ptr, uint64_t dst, const void *src, int64_t nbytes) {
    if (nbytes < 0) { cuda_set_err("negative byte count in memcpy_htod_async"); return -1; }
    if (nbytes == 0) return 0;
    if (!dst || !src) { cuda_set_err("null pointer in memcpy_htod_async"); return -1; }
    if (thea_cuda_make_current(dev_ptr) != 0) return -1;
    if (g_cu.cuMemcpyHtoDAsync_v2) {
        CUresult rc = g_cu.cuMemcpyHtoDAsync_v2((CUdeviceptr)dst, src, (size_t)nbytes, (CUstream)stream_ptr);
        if (rc != THEA_CU_SUCCESS) {
            cuda_set_rc_err("cuMemcpyHtoDAsync_v2", rc);
            return (int32_t)rc;
        }
        return 0;
    }
    CUresult rc = g_cu.cuMemcpyHtoD_v2((CUdeviceptr)dst, src, (size_t)nbytes);
    if (rc != THEA_CU_SUCCESS) {
        cuda_set_rc_err("cuMemcpyHtoD_v2", rc);
        return (int32_t)rc;
    }
    return 0;
}

int32_t thea_cuda_memcpy_dtoh_async(void *dev_ptr, void *stream_ptr, void *dst, uint64_t src, int64_t nbytes) {
    if (nbytes < 0) { cuda_set_err("negative byte count in memcpy_dtoh_async"); return -1; }
    if (nbytes == 0) return 0;
    if (!dst || !src) { cuda_set_err("null pointer in memcpy_dtoh_async"); return -1; }
    if (thea_cuda_make_current(dev_ptr) != 0) return -1;
    if (g_cu.cuMemcpyDtoHAsync_v2) {
        CUresult rc = g_cu.cuMemcpyDtoHAsync_v2(dst, (CUdeviceptr)src, (size_t)nbytes, (CUstream)stream_ptr);
        if (rc != THEA_CU_SUCCESS) {
            cuda_set_rc_err("cuMemcpyDtoHAsync_v2", rc);
            return (int32_t)rc;
        }
        return 0;
    }
    CUresult rc = g_cu.cuMemcpyDtoH_v2(dst, (CUdeviceptr)src, (size_t)nbytes);
    if (rc != THEA_CU_SUCCESS) {
        cuda_set_rc_err("cuMemcpyDtoH_v2", rc);
        return (int32_t)rc;
    }
    return 0;
}

int32_t thea_cuda_upload_bytes(void *dev_ptr, uint64_t dptr, const char *src, int64_t nbytes) {
    if (nbytes < 0) { cuda_set_err("negative byte count in upload_bytes"); return -1; }
    if (nbytes == 0) return 0;
    if (!dptr || !src) { cuda_set_err("null pointer in upload_bytes"); return -1; }
    if (thea_cuda_make_current(dev_ptr) != 0) return -1;
    CUresult rc = g_cu.cuMemcpyHtoD_v2((CUdeviceptr)dptr, (const void *)src, (size_t)nbytes);
    if (rc != THEA_CU_SUCCESS) {
        cuda_set_rc_err("cuMemcpyHtoD_v2", rc);
        return (int32_t)rc;
    }
    return 0;
}

void *thea_cuda_download_buf(void *dev_ptr, uint64_t dptr, int64_t nbytes) {
    if (nbytes < 0) { cuda_set_err("negative byte count in download_buf"); return NULL; }
    if (nbytes > 0 && !dptr) { cuda_set_err("null device pointer in download_buf"); return NULL; }
    if (thea_cuda_make_current(dev_ptr) != 0) return NULL;
    TheaCudaBuf *b = cuda_buf_new(NULL, nbytes);
    if (!b) {
        cuda_set_err("CUDA download host OOM");
        return NULL;
    }
    if (nbytes > 0) {
        CUresult rc = g_cu.cuMemcpyDtoH_v2(b->data, (CUdeviceptr)dptr, (size_t)nbytes);
        if (rc != THEA_CU_SUCCESS) {
            thea_cuda_buf_free(b);
            cuda_set_rc_err("cuMemcpyDtoH_v2", rc);
            return NULL;
        }
    }
    return b;
}

static float *cuda_ensure_f32_stage_locked(TheaCudaDevice *d, size_t count) {
    if (!d) return NULL;
    if (d->f32_stage && d->f32_stage_cap >= count) return d->f32_stage;
    size_t next_cap = d->f32_stage_cap > 0 ? d->f32_stage_cap : 1024;
    while (next_cap < count) {
        if (next_cap > (SIZE_MAX / (2 * sizeof(float)))) {
            next_cap = count;
            break;
        }
        next_cap *= 2;
    }
    float *new_buf = NULL;
    int pinned = 0;
    if (g_cu.cuMemHostAlloc && g_cu.cuMemFreeHost) {
        void *p = NULL;
        if (g_cu.cuMemHostAlloc(&p, next_cap * sizeof(float), 0) == THEA_CU_SUCCESS && p) {
            new_buf = (float *)p;
            pinned = 1;
        }
    }
    if (!new_buf) {
        new_buf = (float *)malloc(next_cap * sizeof(float));
        if (!new_buf) return NULL;
    }
    if (d->f32_stage) {
        if (d->f32_stage_pinned && g_cu.cuMemFreeHost) {
            g_cu.cuMemFreeHost(d->f32_stage);
        } else {
            free(d->f32_stage);
        }
    }
    d->f32_stage = new_buf;
    d->f32_stage_cap = next_cap;
    d->f32_stage_pinned = pinned;
    return d->f32_stage;
}

int32_t thea_cuda_upload_f32_from_f64(void *dev_ptr, uint64_t dptr, const double *src, int64_t count) {
    if (count < 0 || count > (INT64_MAX / 4)) { cuda_set_err("invalid count in upload_f32"); return -1; }
    if (count == 0) return 0;
    if (!dptr || !src) { cuda_set_err("null pointer in upload_f32"); return -1; }
    if (thea_cuda_make_current(dev_ptr) != 0) return -1;
    TheaCudaDevice *d = (TheaCudaDevice *)dev_ptr;
    thea_cuda_mutex_lock(&d->lock);
    float *tmp = cuda_ensure_f32_stage_locked(d, (size_t)count);
    if (!tmp) {
        thea_cuda_mutex_unlock(&d->lock);
        cuda_set_err("CUDA f32 staging OOM");
        return -1;
    }
    for (int64_t i = 0; i < count; i++) tmp[i] = (float)src[i];
    CUresult rc = g_cu.cuMemcpyHtoD_v2((CUdeviceptr)dptr, tmp, (size_t)count * sizeof(float));
    thea_cuda_mutex_unlock(&d->lock);
    if (rc != THEA_CU_SUCCESS) {
        cuda_set_rc_err("cuMemcpyHtoD_v2(f32)", rc);
        return (int32_t)rc;
    }
    return 0;
}

void *thea_cuda_download_f32_to_f64(void *dev_ptr, uint64_t dptr, int64_t count) {
    if (count < 0 || count > (INT64_MAX / 8)) { cuda_set_err("invalid count in download_f32"); return NULL; }
    if (count > 0 && !dptr) { cuda_set_err("null device pointer in download_f32"); return NULL; }
    if (thea_cuda_make_current(dev_ptr) != 0) return NULL;
    double *out = (double *)malloc((size_t)(count > 0 ? count : 1) * sizeof(double));
    if (!out) {
        cuda_set_err("CUDA f32 download OOM");
        return NULL;
    }
    if (count > 0) {
        TheaCudaDevice *d = (TheaCudaDevice *)dev_ptr;
        thea_cuda_mutex_lock(&d->lock);
        float *tmp = cuda_ensure_f32_stage_locked(d, (size_t)count);
        if (!tmp) {
            thea_cuda_mutex_unlock(&d->lock);
            free(out);
            cuda_set_err("CUDA f32 staging OOM");
            return NULL;
        }
        CUresult rc = g_cu.cuMemcpyDtoH_v2(tmp, (CUdeviceptr)dptr, (size_t)count * sizeof(float));
        if (rc != THEA_CU_SUCCESS) {
            thea_cuda_mutex_unlock(&d->lock);
            free(out);
            cuda_set_rc_err("cuMemcpyDtoH_v2(f32)", rc);
            return NULL;
        }
        for (int64_t i = 0; i < count; i++) out[i] = (double)tmp[i];
        thea_cuda_mutex_unlock(&d->lock);
    }
    return out;
}

int32_t thea_cuda_upload_f64(void *dev_ptr, uint64_t dptr, const double *src, int64_t count) {
    if (count < 0 || count > (INT64_MAX / 8)) { cuda_set_err("invalid count in upload_f64"); return -1; }
    if (count == 0) return 0;
    if (!dptr || !src) { cuda_set_err("null pointer in upload_f64"); return -1; }
    if (thea_cuda_make_current(dev_ptr) != 0) return -1;
    CUresult rc = g_cu.cuMemcpyHtoD_v2((CUdeviceptr)dptr, src, (size_t)count * sizeof(double));
    if (rc != THEA_CU_SUCCESS) {
        cuda_set_rc_err("cuMemcpyHtoD_v2(f64)", rc);
        return (int32_t)rc;
    }
    return 0;
}

void *thea_cuda_download_f64(void *dev_ptr, uint64_t dptr, int64_t count) {
    if (count < 0 || count > (INT64_MAX / 8)) { cuda_set_err("invalid count in download_f64"); return NULL; }
    if (count > 0 && !dptr) { cuda_set_err("null device pointer in download_f64"); return NULL; }
    if (thea_cuda_make_current(dev_ptr) != 0) return NULL;
    double *out = (double *)malloc((size_t)(count > 0 ? count : 1) * sizeof(double));
    if (!out) {
        cuda_set_err("CUDA f64 download OOM");
        return NULL;
    }
    if (count > 0) {
        CUresult rc = g_cu.cuMemcpyDtoH_v2(out, (CUdeviceptr)dptr, (size_t)count * sizeof(double));
        if (rc != THEA_CU_SUCCESS) {
            free(out);
            cuda_set_rc_err("cuMemcpyDtoH_v2(f64)", rc);
            return NULL;
        }
    }
    return out;
}

int32_t thea_cuda_upload_raw_ptr(void *dev_ptr, uint64_t dptr, const void *src, int64_t nbytes) {
    if (nbytes < 0) { cuda_set_err("negative byte count in upload_raw_ptr"); return -1; }
    if (nbytes == 0) return 0;
    if (!dptr || !src) { cuda_set_err("null pointer in upload_raw_ptr"); return -1; }
    if (thea_cuda_make_current(dev_ptr) != 0) return -1;
    CUresult rc = g_cu.cuMemcpyHtoD_v2((CUdeviceptr)dptr, src, (size_t)nbytes);
    if (rc != THEA_CU_SUCCESS) {
        cuda_set_rc_err("cuMemcpyHtoD_v2(raw)", rc);
        return (int32_t)rc;
    }
    return 0;
}

int32_t thea_cuda_download_raw_ptr(void *dev_ptr, uint64_t dptr, void *dst, int64_t nbytes) {
    if (nbytes < 0) { cuda_set_err("negative byte count in download_raw_ptr"); return -1; }
    if (nbytes == 0) return 0;
    if (!dptr || !dst) { cuda_set_err("null pointer in download_raw_ptr"); return -1; }
    if (thea_cuda_make_current(dev_ptr) != 0) return -1;
    CUresult rc = g_cu.cuMemcpyDtoH_v2(dst, (CUdeviceptr)dptr, (size_t)nbytes);
    if (rc != THEA_CU_SUCCESS) {
        cuda_set_rc_err("cuMemcpyDtoH_v2(raw)", rc);
        return (int32_t)rc;
    }
    return 0;
}

double thea_cuda_read_f32_at(void *dev_ptr, uint64_t dptr, int64_t index) {
    cuda_set_err(NULL);
    if (!dev_ptr || !dptr || index < 0 || index > (INT64_MAX / 4)) {
        cuda_set_err("invalid index or pointer in read_f32_at");
        return 0.0;
    }
    if (thea_cuda_make_current(dev_ptr) != 0) return 0.0;
    float v = 0.0f;
    CUresult rc = g_cu.cuMemcpyDtoH_v2(&v, (CUdeviceptr)(dptr + (uint64_t)index * 4ULL), 4);
    if (rc != THEA_CU_SUCCESS) {
        cuda_set_rc_err("cuMemcpyDtoH_v2(read_f32_at)", rc);
        return 0.0;
    }
    return (double)v;
}

int32_t thea_cuda_write_f32_at(void *dev_ptr, uint64_t dptr, int64_t index, double val) {
    if (!dev_ptr || !dptr || index < 0 || index > (INT64_MAX / 4)) {
        cuda_set_err("invalid index or pointer in write_f32_at");
        return -1;
    }
    if (thea_cuda_make_current(dev_ptr) != 0) return -1;
    float v = (float)val;
    CUresult rc = g_cu.cuMemcpyHtoD_v2((CUdeviceptr)(dptr + (uint64_t)index * 4ULL), &v, 4);
    if (rc != THEA_CU_SUCCESS) {
        cuda_set_rc_err("cuMemcpyHtoD_v2(write_f32_at)", rc);
        return (int32_t)rc;
    }
    return 0;
}

// --- PTX Module Loading & Thread-Safe NVRTC Live Compilation ---

void *thea_cuda_load_ptx(void *dev_ptr, const char *entry_name, const char *ptx_src) {
    cuda_set_err(NULL);
    if (!dev_ptr || !entry_name || !ptx_src) {
        cuda_set_err("invalid PTX load arguments");
        return NULL;
    }
    if (thea_cuda_make_current(dev_ptr) != 0) return NULL;
    CUmodule mod = NULL;
    CUresult rc = THEA_CU_SUCCESS;
    if (g_cu.cuModuleLoadDataEx) {
        char err_log[1536];
        memset(err_log, 0, sizeof(err_log));
        int opts[2] = {THEA_CU_JIT_ERROR_LOG_BUFFER, THEA_CU_JIT_ERROR_LOG_BUFFER_SIZE_BYTES};
        void *opt_vals[2] = {err_log, (void *)(uintptr_t)(sizeof(err_log) - 1)};
        rc = g_cu.cuModuleLoadDataEx(&mod, ptx_src, 2, opts, opt_vals);
        if (rc != THEA_CU_SUCCESS) {
            if (err_log[0]) {
                char msg[1800];
                snprintf(msg, sizeof(msg), "cuModuleLoadDataEx(%d): %s", rc, err_log);
                cuda_set_err(msg);
            } else {
                cuda_set_rc_err("cuModuleLoadDataEx", rc);
            }
            return NULL;
        }
    } else {
        rc = g_cu.cuModuleLoadData(&mod, ptx_src);
        if (rc != THEA_CU_SUCCESS) {
            cuda_set_rc_err("cuModuleLoadData", rc);
            return NULL;
        }
    }
    CUfunction fn = NULL;
    rc = g_cu.cuModuleGetFunction(&fn, mod, entry_name);
    if (rc != THEA_CU_SUCCESS) {
        g_cu.cuModuleUnload(mod);
        cuda_set_rc_err("cuModuleGetFunction", rc);
        return NULL;
    }
    TheaCudaKernel *k = (TheaCudaKernel *)calloc(1, sizeof(TheaCudaKernel));
    if (!k) {
        g_cu.cuModuleUnload(mod);
        cuda_set_err("CUDA kernel OOM");
        return NULL;
    }
    k->dev = dev_ptr;
    k->mod = mod;
    k->fn = fn;
    k->cached = 0;
    return k;
}

void *thea_cuda_nvrtc_to_ptx(void *dev_ptr, const char *cuda_c_src) {
    cuda_set_err(NULL);
    TheaCudaDevice *d = (TheaCudaDevice *)dev_ptr;
    if (!d || !cuda_c_src) {
        cuda_set_err("invalid NVRTC arguments");
        return NULL;
    }
    if (!ensure_nvrtc()) return NULL;
    nvrtcProgram prog = NULL;
    nvrtcResult nrc = g_nvrtc.nvrtcCreateProgram(&prog, cuda_c_src, "thea_kernel.cu", 0, NULL, NULL);
    if (nrc != 0) {
        cuda_set_err(g_nvrtc.nvrtcGetErrorString ? g_nvrtc.nvrtcGetErrorString(nrc) : "nvrtcCreateProgram failed");
        return NULL;
    }
    char arch_flag[64];
    snprintf(arch_flag, sizeof(arch_flag), "--gpu-architecture=compute_%d%d", d->cc_major, d->cc_minor);
    const char *opts[1] = {arch_flag};
    nrc = g_nvrtc.nvrtcCompileProgram(prog, 1, opts);
    if (nrc != 0) {
        size_t log_sz = 0;
        if (g_nvrtc.nvrtcGetProgramLogSize && g_nvrtc.nvrtcGetProgramLog &&
            g_nvrtc.nvrtcGetProgramLogSize(prog, &log_sz) == 0 && log_sz > 1) {
            char *log = (char *)malloc(log_sz + 1);
            if (log) {
                g_nvrtc.nvrtcGetProgramLog(prog, log);
                log[log_sz] = '\0';
                cuda_set_err(log);
                free(log);
            }
        } else {
            cuda_set_err(g_nvrtc.nvrtcGetErrorString ? g_nvrtc.nvrtcGetErrorString(nrc) : "nvrtcCompileProgram failed");
        }
        g_nvrtc.nvrtcDestroyProgram(&prog);
        return NULL;
    }
    size_t ptx_sz = 0;
    nrc = g_nvrtc.nvrtcGetPTXSize(prog, &ptx_sz);
    if (nrc != 0 || ptx_sz == 0) {
        g_nvrtc.nvrtcDestroyProgram(&prog);
        cuda_set_err("nvrtcGetPTXSize failed");
        return NULL;
    }
    TheaCudaBuf *buf = cuda_buf_new(NULL, (int64_t)ptx_sz);
    if (!buf) {
        g_nvrtc.nvrtcDestroyProgram(&prog);
        cuda_set_err("NVRTC PTX OOM");
        return NULL;
    }
    nrc = g_nvrtc.nvrtcGetPTX(prog, buf->data);
    g_nvrtc.nvrtcDestroyProgram(&prog);
    if (nrc != 0) {
        thea_cuda_buf_free(buf);
        cuda_set_err("nvrtcGetPTX failed");
        return NULL;
    }
    buf->len = (int64_t)strlen(buf->data);
    return buf;
}

void *thea_cuda_compile_nvrtc(void *dev_ptr, const char *entry_name, const char *cuda_c_src) {
    TheaCudaDevice *d = (TheaCudaDevice *)dev_ptr;
    if (!d || !entry_name || !cuda_c_src) {
        cuda_set_err("invalid NVRTC compile arguments");
        return NULL;
    }
    uint64_t h = cuda_fnv1a(entry_name, cuda_c_src);
    size_t slen = strlen(cuda_c_src);

    // 1. Check cache under per-device lock with exact source-string match
    thea_cuda_mutex_lock(&d->lock);
    for (int i = 0; i < d->cache_len; i++) {
        if (d->cache[i].hash == h && d->cache[i].src_len == slen &&
            d->cache[i].entry_name && strcmp(d->cache[i].entry_name, entry_name) == 0 &&
            d->cache[i].src_copy && memcmp(d->cache[i].src_copy, cuda_c_src, slen) == 0) {
            TheaCudaKernel *hit = d->cache[i].kern;
            thea_cuda_mutex_unlock(&d->lock);
            return hit;
        }
    }
    thea_cuda_mutex_unlock(&d->lock);

    // 2. Compile PTX & load module outside lock
    TheaCudaBuf *ptx = (TheaCudaBuf *)thea_cuda_nvrtc_to_ptx(dev_ptr, cuda_c_src);
    if (!ptx) return NULL;
    TheaCudaKernel *k = (TheaCudaKernel *)thea_cuda_load_ptx(dev_ptr, entry_name, ptx->data);
    thea_cuda_buf_free(ptx);
    if (!k) return NULL;

    // 3. Insert into dynamically growing cache under lock (check duplicate race)
    thea_cuda_mutex_lock(&d->lock);
    for (int i = 0; i < d->cache_len; i++) {
        if (d->cache[i].hash == h && d->cache[i].src_len == slen &&
            d->cache[i].entry_name && strcmp(d->cache[i].entry_name, entry_name) == 0 &&
            d->cache[i].src_copy && memcmp(d->cache[i].src_copy, cuda_c_src, slen) == 0) {
            TheaCudaKernel *existing = d->cache[i].kern;
            thea_cuda_mutex_unlock(&d->lock);
            if (thea_cuda_make_current(d) == 0 && k->mod && g_cu.cuModuleUnload) {
                g_cu.cuModuleUnload(k->mod);
            }
            free(k);
            return existing;
        }
    }
    if (d->cache_len >= d->cache_cap) {
        int next_cap = d->cache_cap > 0 ? d->cache_cap * 2 : 32;
        TheaCudaCacheEntry *grown = (TheaCudaCacheEntry *)realloc(
            d->cache, (size_t)next_cap * sizeof(TheaCudaCacheEntry));
        if (!grown) {
            thea_cuda_mutex_unlock(&d->lock);
            if (thea_cuda_make_current(d) == 0 && k->mod && g_cu.cuModuleUnload) {
                g_cu.cuModuleUnload(k->mod);
            }
            free(k);
            cuda_set_err("CUDA kernel cache OOM");
            return NULL;
        }
        d->cache = grown;
        d->cache_cap = next_cap;
    }
    char *name_copy = cuda_strdup(entry_name);
    char *src_copy = cuda_strdup(cuda_c_src);
    if (!name_copy || !src_copy) {
        free(name_copy);
        free(src_copy);
        thea_cuda_mutex_unlock(&d->lock);
        if (thea_cuda_make_current(d) == 0 && k->mod && g_cu.cuModuleUnload) {
            g_cu.cuModuleUnload(k->mod);
        }
        free(k);
        cuda_set_err("CUDA kernel cache name/source OOM");
        return NULL;
    }
    TheaCudaCacheEntry *e = &d->cache[d->cache_len++];
    e->hash = h;
    e->src_len = slen;
    e->entry_name = name_copy;
    e->src_copy = src_copy;
    e->kern = k;
    k->cached = 1;
    thea_cuda_mutex_unlock(&d->lock);
    return k;
}

void thea_cuda_unload_kernel(void *kern_ptr) {
    TheaCudaKernel *k = (TheaCudaKernel *)kern_ptr;
    if (!k || k->cached) return;
    if (k->dev) thea_cuda_make_current(k->dev);
    if (k->mod && g_cu.cuModuleUnload) g_cu.cuModuleUnload(k->mod);
    free(k);
}

// --- Kernel Launch, Streams, Events & Timing ---

int32_t thea_cuda_launch(
    void *dev_ptr, void *kern_ptr,
    int64_t gx, int64_t gy, int64_t gz,
    int64_t bx, int64_t by, int64_t bz,
    int64_t shared_bytes, void *stream_ptr,
    const void *arg_slots, int64_t arg_count
) {
    TheaCudaKernel *k = (TheaCudaKernel *)kern_ptr;
    if (!dev_ptr || !k || !k->fn || k->dev != dev_ptr || arg_count < 0 || arg_count > 64) {
        cuda_set_err("invalid CUDA kernel launch arguments");
        return -1;
    }
    if (gx <= 0 || gy <= 0 || gz <= 0 || bx <= 0 || by <= 0 || bz <= 0 || shared_bytes < 0 ||
        (uint64_t)gx > (uint64_t)UINT32_MAX || (uint64_t)gy > (uint64_t)UINT32_MAX || (uint64_t)gz > (uint64_t)UINT32_MAX ||
        (uint64_t)bx > (uint64_t)UINT32_MAX || (uint64_t)by > (uint64_t)UINT32_MAX || (uint64_t)bz > (uint64_t)UINT32_MAX ||
        (uint64_t)shared_bytes > (uint64_t)UINT32_MAX) {
        cuda_set_err("invalid CUDA grid, block, or shared memory dimensions");
        return -1;
    }
    if (arg_count > 0 && !arg_slots) {
        cuda_set_err("null CUDA launch argument buffer");
        return -1;
    }
    if (thea_cuda_make_current(dev_ptr) != 0) return -1;
    uint64_t storage[64];
    void *ptrs[64];
    for (int64_t i = 0; i < arg_count; i++) {
        memcpy(&storage[i], (const char *)arg_slots + i * 8, 8);
        ptrs[i] = &storage[i];
    }
    CUresult rc = g_cu.cuLaunchKernel(
        k->fn,
        (unsigned int)gx, (unsigned int)gy, (unsigned int)gz,
        (unsigned int)bx, (unsigned int)by, (unsigned int)bz,
        (unsigned int)shared_bytes,
        (CUstream)stream_ptr,
        arg_count > 0 ? ptrs : NULL,
        NULL
    );
    if (rc != THEA_CU_SUCCESS) {
        cuda_set_rc_err("cuLaunchKernel", rc);
        return (int32_t)rc;
    }
    return 0;
}

// --- Zero-malloc by-value fixed-arity CUDA direct launchers (4/6/8/9 bufs + 4 ints + 2 floats!) ---
// counts_flags packs: (n_bufs << 8) | (n_ints << 16) | (n_floats << 24)
// gy_gz packs: (gy & 0xFFFFFFFF) | (gz << 32)
// bx_by_bz packs: (bx & 0xFFFF) | ((by & 0xFFFF) << 16) | ((bz & 0xFFFF) << 32)

static inline void thea_cuda_unpack_dims(
    int64_t counts_flags, int64_t gy_gz, int64_t bx_by_bz,
    int64_t *n_bufs, int64_t *n_ints, int64_t *n_floats,
    int64_t *gy, int64_t *gz, int64_t *bx, int64_t *by, int64_t *bz
) {
    uint64_t cf = (uint64_t)counts_flags;
    *n_bufs = (int64_t)((cf >> 8) & 0xFFULL);
    *n_ints = (int64_t)((cf >> 16) & 0xFFULL);
    *n_floats = (int64_t)((cf >> 24) & 0xFFULL);
    uint64_t yg = (uint64_t)gy_gz;
    *gy = (int64_t)(yg & 0xFFFFFFFFULL);
    *gz = (int64_t)((yg >> 32) & 0xFFFFFFFFULL);
    uint64_t bg = (uint64_t)bx_by_bz;
    *bx = (int64_t)(bg & 0xFFFFULL);
    *by = (int64_t)((bg >> 16) & 0xFFFFULL);
    *bz = (int64_t)((bg >> 32) & 0xFFFFULL);
}

static int32_t thea_cuda_launch_packed_stack(
    void *dev_ptr, void *kern_ptr,
    int64_t gx, int64_t gy, int64_t gz,
    int64_t bx, int64_t by, int64_t bz,
    int64_t shared_bytes, void *stream_ptr,
    const uint64_t *bufs, int64_t n_bufs,
    const int64_t *ints, int64_t n_ints,
    const double *floats, int64_t n_floats
) {
    int64_t total = n_bufs + n_ints + n_floats;
    if (total > 64) {
        cuda_set_err("CUDA direct launch exceeds 64 arguments");
        return -1;
    }
    uint64_t slots[64];
    int64_t p = 0;
    for (int64_t i = 0; i < n_bufs; i++) slots[p++] = bufs[i];
    for (int64_t i = 0; i < n_ints; i++) {
        uint64_t u = 0;
        memcpy(&u, &ints[i], 8);
        slots[p++] = u;
    }
    for (int64_t i = 0; i < n_floats; i++) {
        uint64_t u = 0;
        memcpy(&u, &floats[i], 8);
        slots[p++] = u;
    }
    return thea_cuda_launch(
        dev_ptr, kern_ptr, gx, gy, gz, bx, by, bz, shared_bytes, stream_ptr, slots, total);
}

int32_t thea_cuda_launch_4b_4i_2f(
    void *dev_ptr, void *kern_ptr, void *stream_ptr, int64_t counts_flags,
    int64_t gx, int64_t gy_gz, int64_t bx_by_bz, int64_t shared_bytes,
    uint64_t b0, uint64_t b1, uint64_t b2, uint64_t b3,
    int64_t i0, int64_t i1, int64_t i2, int64_t i3,
    double f0, double f1
) {
    int64_t n_bufs = 0, n_ints = 0, n_floats = 0, gy = 0, gz = 0, bx = 0, by = 0, bz = 0;
    thea_cuda_unpack_dims(counts_flags, gy_gz, bx_by_bz, &n_bufs, &n_ints, &n_floats, &gy, &gz, &bx, &by, &bz);
    if (n_bufs < 0 || n_bufs > 4 || n_ints < 0 || n_ints > 4 || n_floats < 0 || n_floats > 2) {
        cuda_set_err("CUDA launch_4b_4i_2f arg count out of range");
        return -1;
    }
    uint64_t bufs[4] = {b0, b1, b2, b3};
    int64_t ints[4] = {i0, i1, i2, i3};
    double floats[2] = {f0, f1};
    return thea_cuda_launch_packed_stack(
        dev_ptr, kern_ptr, gx, gy, gz, bx, by, bz, shared_bytes, stream_ptr,
        bufs, n_bufs, ints, n_ints, floats, n_floats);
}

int32_t thea_cuda_launch_6b_4i_2f(
    void *dev_ptr, void *kern_ptr, void *stream_ptr, int64_t counts_flags,
    int64_t gx, int64_t gy_gz, int64_t bx_by_bz, int64_t shared_bytes,
    uint64_t b0, uint64_t b1, uint64_t b2, uint64_t b3, uint64_t b4, uint64_t b5,
    int64_t i0, int64_t i1, int64_t i2, int64_t i3,
    double f0, double f1
) {
    int64_t n_bufs = 0, n_ints = 0, n_floats = 0, gy = 0, gz = 0, bx = 0, by = 0, bz = 0;
    thea_cuda_unpack_dims(counts_flags, gy_gz, bx_by_bz, &n_bufs, &n_ints, &n_floats, &gy, &gz, &bx, &by, &bz);
    if (n_bufs < 0 || n_bufs > 6 || n_ints < 0 || n_ints > 4 || n_floats < 0 || n_floats > 2) {
        cuda_set_err("CUDA launch_6b_4i_2f arg count out of range");
        return -1;
    }
    uint64_t bufs[6] = {b0, b1, b2, b3, b4, b5};
    int64_t ints[4] = {i0, i1, i2, i3};
    double floats[2] = {f0, f1};
    return thea_cuda_launch_packed_stack(
        dev_ptr, kern_ptr, gx, gy, gz, bx, by, bz, shared_bytes, stream_ptr,
        bufs, n_bufs, ints, n_ints, floats, n_floats);
}

int32_t thea_cuda_launch_8b_4i_2f(
    void *dev_ptr, void *kern_ptr, void *stream_ptr, int64_t counts_flags,
    int64_t gx, int64_t gy_gz, int64_t bx_by_bz, int64_t shared_bytes,
    uint64_t b0, uint64_t b1, uint64_t b2, uint64_t b3, uint64_t b4, uint64_t b5, uint64_t b6, uint64_t b7,
    int64_t i0, int64_t i1, int64_t i2, int64_t i3,
    double f0, double f1
) {
    int64_t n_bufs = 0, n_ints = 0, n_floats = 0, gy = 0, gz = 0, bx = 0, by = 0, bz = 0;
    thea_cuda_unpack_dims(counts_flags, gy_gz, bx_by_bz, &n_bufs, &n_ints, &n_floats, &gy, &gz, &bx, &by, &bz);
    if (n_bufs < 0 || n_bufs > 8 || n_ints < 0 || n_ints > 4 || n_floats < 0 || n_floats > 2) {
        cuda_set_err("CUDA launch_8b_4i_2f arg count out of range");
        return -1;
    }
    uint64_t bufs[8] = {b0, b1, b2, b3, b4, b5, b6, b7};
    int64_t ints[4] = {i0, i1, i2, i3};
    double floats[2] = {f0, f1};
    return thea_cuda_launch_packed_stack(
        dev_ptr, kern_ptr, gx, gy, gz, bx, by, bz, shared_bytes, stream_ptr,
        bufs, n_bufs, ints, n_ints, floats, n_floats);
}

int32_t thea_cuda_launch_9b_4i_2f(
    void *dev_ptr, void *kern_ptr, void *stream_ptr, int64_t counts_flags,
    int64_t gx, int64_t gy_gz, int64_t bx_by_bz, int64_t shared_bytes,
    uint64_t b0, uint64_t b1, uint64_t b2, uint64_t b3, uint64_t b4, uint64_t b5, uint64_t b6, uint64_t b7, uint64_t b8,
    int64_t i0, int64_t i1, int64_t i2, int64_t i3,
    double f0, double f1
) {
    int64_t n_bufs = 0, n_ints = 0, n_floats = 0, gy = 0, gz = 0, bx = 0, by = 0, bz = 0;
    thea_cuda_unpack_dims(counts_flags, gy_gz, bx_by_bz, &n_bufs, &n_ints, &n_floats, &gy, &gz, &bx, &by, &bz);
    if (n_bufs < 0 || n_bufs > 9 || n_ints < 0 || n_ints > 4 || n_floats < 0 || n_floats > 2) {
        cuda_set_err("CUDA launch_9b_4i_2f arg count out of range");
        return -1;
    }
    uint64_t bufs[9] = {b0, b1, b2, b3, b4, b5, b6, b7, b8};
    int64_t ints[4] = {i0, i1, i2, i3};
    double floats[2] = {f0, f1};
    return thea_cuda_launch_packed_stack(
        dev_ptr, kern_ptr, gx, gy, gz, bx, by, bz, shared_bytes, stream_ptr,
        bufs, n_bufs, ints, n_ints, floats, n_floats);
}

int32_t thea_cuda_launch_nvrtc_4b_4i_2f(
    void *dev_ptr, const char *entry_name, const char *cuda_c_src, void *stream_ptr, int64_t counts_flags,
    int64_t gx, int64_t gy_gz, int64_t bx_by_bz, int64_t shared_bytes,
    uint64_t b0, uint64_t b1, uint64_t b2, uint64_t b3,
    int64_t i0, int64_t i1, int64_t i2, int64_t i3,
    double f0, double f1
) {
    void *kern_ptr = thea_cuda_compile_nvrtc(dev_ptr, entry_name, cuda_c_src);
    if (!kern_ptr) return -1;
    return thea_cuda_launch_4b_4i_2f(
        dev_ptr, kern_ptr, stream_ptr, counts_flags, gx, gy_gz, bx_by_bz, shared_bytes,
        b0, b1, b2, b3, i0, i1, i2, i3, f0, f1);
}

void *thea_cuda_stream_create(void *dev_ptr) {
    if (thea_cuda_make_current(dev_ptr) != 0) return NULL;
    CUstream s = NULL;
    CUresult rc = g_cu.cuStreamCreate(&s, THEA_CU_STREAM_NON_BLOCKING);
    if (rc != THEA_CU_SUCCESS) {
        cuda_set_rc_err("cuStreamCreate", rc);
        return NULL;
    }
    return s;
}

int32_t thea_cuda_stream_sync(void *dev_ptr, void *stream_ptr) {
    if (thea_cuda_make_current(dev_ptr) != 0) return -1;
    CUresult rc = g_cu.cuStreamSynchronize((CUstream)stream_ptr);
    if (rc != THEA_CU_SUCCESS) {
        cuda_set_rc_err("cuStreamSynchronize", rc);
        return (int32_t)rc;
    }
    return 0;
}

void thea_cuda_stream_destroy(void *dev_ptr, void *stream_ptr) {
    if (!stream_ptr) return;
    if (thea_cuda_make_current(dev_ptr) != 0) return;
    g_cu.cuStreamDestroy_v2((CUstream)stream_ptr);
}

int32_t thea_cuda_stream_wait_event(void *dev_ptr, void *stream_ptr, void *ev_ptr) {
    if (thea_cuda_make_current(dev_ptr) != 0) return -1;
    CUresult rc = g_cu.cuStreamWaitEvent((CUstream)stream_ptr, (CUevent)ev_ptr, 0);
    if (rc != THEA_CU_SUCCESS) {
        cuda_set_rc_err("cuStreamWaitEvent", rc);
        return (int32_t)rc;
    }
    return 0;
}

void *thea_cuda_event_create(void *dev_ptr) {
    if (thea_cuda_make_current(dev_ptr) != 0) return NULL;
    CUevent ev = NULL;
    CUresult rc = g_cu.cuEventCreate(&ev, 0);
    if (rc != THEA_CU_SUCCESS) {
        cuda_set_rc_err("cuEventCreate", rc);
        return NULL;
    }
    return ev;
}

int32_t thea_cuda_event_record(void *dev_ptr, void *ev_ptr, void *stream_ptr) {
    if (thea_cuda_make_current(dev_ptr) != 0) return -1;
    CUresult rc = g_cu.cuEventRecord((CUevent)ev_ptr, (CUstream)stream_ptr);
    if (rc != THEA_CU_SUCCESS) {
        cuda_set_rc_err("cuEventRecord", rc);
        return (int32_t)rc;
    }
    return 0;
}

int32_t thea_cuda_event_sync(void *dev_ptr, void *ev_ptr) {
    if (thea_cuda_make_current(dev_ptr) != 0) return -1;
    CUresult rc = g_cu.cuEventSynchronize((CUevent)ev_ptr);
    if (rc != THEA_CU_SUCCESS) {
        cuda_set_rc_err("cuEventSynchronize", rc);
        return (int32_t)rc;
    }
    return 0;
}

double thea_cuda_event_elapsed_ms(void *dev_ptr, void *start_ev, void *stop_ev) {
    if (thea_cuda_make_current(dev_ptr) != 0) return -1.0;
    float ms = 0.0f;
    CUresult rc = g_cu.cuEventElapsedTime(&ms, (CUevent)start_ev, (CUevent)stop_ev);
    if (rc != THEA_CU_SUCCESS) {
        cuda_set_rc_err("cuEventElapsedTime", rc);
        return -1.0;
    }
    return (double)ms;
}

void thea_cuda_event_destroy(void *dev_ptr, void *ev_ptr) {
    if (!ev_ptr) return;
    if (thea_cuda_make_current(dev_ptr) != 0) return;
    g_cu.cuEventDestroy_v2((CUevent)ev_ptr);
}

// --- Thread-Safe cuBLAS Row-Major SGEMM / DGEMM ---
// Caller must hold d->lock while mutating/enqueuing on d->cublas.
// Row-major C[m, n] = alpha * A[m, k] * B[k, n] + beta * C[m, n]
// maps directly to column-major C^T[n, m] = alpha * B^T[n, k] * A^T[k, m] + beta * C^T[n, m].

static int ensure_dev_cublas_locked(TheaCudaDevice *d) {
    if (!d) return 0;
    if (d->cublas) return 1;
    if (!ensure_cublas()) return 0;
    if (thea_cuda_make_current(d) != 0) return 0;
    cublasStatus_t st = g_cublas.cublasCreate_v2(&d->cublas);
    if (st != 0) {
        cuda_set_rc_err("cublasCreate_v2", st);
        d->cublas = NULL;
        return 0;
    }
    return 1;
}

int32_t thea_cuda_sgemm(
    void *dev_ptr, void *stream_ptr,
    int32_t m, int32_t n, int32_t k,
    double alpha, uint64_t a_dptr, uint64_t b_dptr,
    double beta, uint64_t c_dptr
) {
    TheaCudaDevice *d = (TheaCudaDevice *)dev_ptr;
    if (!d || m <= 0 || n <= 0 || k <= 0 || !a_dptr || !b_dptr || !c_dptr) {
        cuda_set_err("invalid cuBLAS sgemm arguments");
        return -1;
    }
    if (thea_cuda_make_current(d) != 0) return -1;
    thea_cuda_mutex_lock(&d->lock);
    if (!ensure_dev_cublas_locked(d)) {
        thea_cuda_mutex_unlock(&d->lock);
        return -2;
    }
    if (g_cublas.cublasSetStream_v2) {
        cublasStatus_t sst = g_cublas.cublasSetStream_v2(d->cublas, (CUstream)stream_ptr);
        if (sst != 0) {
            thea_cuda_mutex_unlock(&d->lock);
            cuda_set_rc_err("cublasSetStream_v2", sst);
            return (int32_t)sst;
        }
    }
    float fa = (float)alpha;
    float fb = (float)beta;
    cublasStatus_t st = g_cublas.cublasSgemm_v2(
        d->cublas,
        THEA_CUBLAS_OP_N, THEA_CUBLAS_OP_N,
        n, m, k,
        &fa,
        (const float *)(uintptr_t)b_dptr, n,
        (const float *)(uintptr_t)a_dptr, k,
        &fb,
        (float *)(uintptr_t)c_dptr, n
    );
    thea_cuda_mutex_unlock(&d->lock);
    if (st != 0) {
        cuda_set_rc_err("cublasSgemm_v2", st);
        return (int32_t)st;
    }
    return 0;
}

int32_t thea_cuda_dgemm(
    void *dev_ptr, void *stream_ptr,
    int32_t m, int32_t n, int32_t k,
    double alpha, uint64_t a_dptr, uint64_t b_dptr,
    double beta, uint64_t c_dptr
) {
    TheaCudaDevice *d = (TheaCudaDevice *)dev_ptr;
    if (!d || m <= 0 || n <= 0 || k <= 0 || !a_dptr || !b_dptr || !c_dptr) {
        cuda_set_err("invalid cuBLAS dgemm arguments");
        return -1;
    }
    if (thea_cuda_make_current(d) != 0) return -1;
    thea_cuda_mutex_lock(&d->lock);
    if (!ensure_dev_cublas_locked(d)) {
        thea_cuda_mutex_unlock(&d->lock);
        return -2;
    }
    if (!g_cublas.cublasDgemm_v2) {
        thea_cuda_mutex_unlock(&d->lock);
        cuda_set_err("cuBLAS cublasDgemm_v2 entry point unavailable");
        return -2;
    }
    if (g_cublas.cublasSetStream_v2) {
        cublasStatus_t sst = g_cublas.cublasSetStream_v2(d->cublas, (CUstream)stream_ptr);
        if (sst != 0) {
            thea_cuda_mutex_unlock(&d->lock);
            cuda_set_rc_err("cublasSetStream_v2", sst);
            return (int32_t)sst;
        }
    }
    cublasStatus_t st = g_cublas.cublasDgemm_v2(
        d->cublas,
        THEA_CUBLAS_OP_N, THEA_CUBLAS_OP_N,
        n, m, k,
        &alpha,
        (const double *)(uintptr_t)b_dptr, n,
        (const double *)(uintptr_t)a_dptr, k,
        &beta,
        (double *)(uintptr_t)c_dptr, n
    );
    thea_cuda_mutex_unlock(&d->lock);
    if (st != 0) {
        cuda_set_rc_err("cublasDgemm_v2", st);
        return (int32_t)st;
    }
    return 0;
}
