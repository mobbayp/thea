#ifndef _WIN32
#define _POSIX_C_SOURCE 200809L
#endif
#include "ir.h"

#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#ifdef _MSC_VER
#include <intrin.h>
#endif
#else
#include <errno.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#ifdef __APPLE__
#include <mach-o/dyld.h>
#endif
#endif

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* ============================================================================
 * High-Resolution Timer
 * ============================================================================ */

double now_ms(void) {
#ifdef _WIN32
    static double inv_freq = 0.0;
    if (inv_freq == 0.0) {
        LARGE_INTEGER f;
        QueryPerformanceFrequency(&f);
        inv_freq = 1000.0 / (double)f.QuadPart;
    }
    LARGE_INTEGER t;
    QueryPerformanceCounter(&t);
    return (double)t.QuadPart * inv_freq;
#else
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec * 1000.0 + (double)ts.tv_nsec / 1000000.0;
#endif
}

/* ============================================================================
 * Relative <exe_dir> Path Resolution (Zero Hardcoded Repo Paths!)
 * ============================================================================ */

#ifdef _WIN32
static bool win_path_exists(const char *path) {
    return GetFileAttributesA(path) != INVALID_FILE_ATTRIBUTES;
}

static bool win_dir_exists(const char *path) {
    DWORD a = GetFileAttributesA(path);
    return (a != INVALID_FILE_ATTRIBUTES) && ((a & FILE_ATTRIBUTE_DIRECTORY) != 0);
}

static void resolve_default_thea_paths(char *compiler_buf, size_t compiler_cap,
                                       char *library_buf, size_t library_cap) {
    char exe_dir[MAX_PATH];
    exe_dir[0] = '\0';
    DWORD n = GetModuleFileNameA(NULL, exe_dir, MAX_PATH);
    if (n > 0 && n < MAX_PATH) {
        char *slash = strrchr(exe_dir, '\\');
        if (!slash) slash = strrchr(exe_dir, '/');
        if (slash) *slash = '\0';
        else exe_dir[0] = '\0';
    }

    if (exe_dir[0]) {
        snprintf(compiler_buf, compiler_cap, "%s\\thea-compiler.exe", exe_dir);
        if (!win_path_exists(compiler_buf) && win_path_exists("build\\win\\thea-compiler.exe")) {
            snprintf(compiler_buf, compiler_cap, "build\\win\\thea-compiler.exe");
        }
    } else {
        snprintf(compiler_buf, compiler_cap, "build\\win\\thea-compiler.exe");
    }

    bool lib_found = false;
    if (exe_dir[0]) {
        snprintf(library_buf, library_cap, "%s\\..\\..\\library", exe_dir);
        if (win_dir_exists(library_buf)) lib_found = true;
    }
    if (!lib_found && win_dir_exists("library")) {
        snprintf(library_buf, library_cap, "library");
        lib_found = true;
    }
    if (!lib_found && exe_dir[0]) {
        snprintf(library_buf, library_cap, "%s\\library", exe_dir);
        if (win_dir_exists(library_buf)) lib_found = true;
    }
    if (!lib_found) {
        snprintf(library_buf, library_cap, "library");
    }
}
#endif

/* ============================================================================
 * File Reading & In-Memory Pipe from real thea-compiler.exe (.th -> RAM .ll!)
 * ============================================================================ */

static bool ends_with_ci(const char *s, const char *suf) {
    size_t sl = strlen(s), fl = strlen(suf);
    if (sl < fl) return false;
    for (size_t i = 0; i < fl; i++) {
        char a = s[sl - fl + i], b = suf[i];
        if (a >= 'A' && a <= 'Z') a = (char)(a + 32);
        if (b >= 'A' && b <= 'Z') b = (char)(b + 32);
        if (a != b) return false;
    }
    return true;
}

static char *read_file_all(const char *path, size_t *out_len) {
    FILE *fp = fopen(path, "rb");
    if (!fp) return NULL;
    fseek(fp, 0, SEEK_END);
    long sz = ftell(fp);
    if (sz < 0) { fclose(fp); return NULL; }
    fseek(fp, 0, SEEK_SET);
    char *buf = (char *)malloc((size_t)sz + 1u);
    if (!buf) { fclose(fp); return NULL; }
    size_t rd = fread(buf, 1, (size_t)sz, fp);
    buf[rd] = '\0';
    fclose(fp);
    if (out_len) *out_len = rd;
    return buf;
}

#ifdef _WIN32
typedef struct PipeReadCtx {
    HANDLE hRead;
    char *data;
    size_t len;
    size_t cap;
    bool ok;
} PipeReadCtx;

static DWORD WINAPI pipe_reader_proc(LPVOID arg) {
    PipeReadCtx *ctx = (PipeReadCtx *)arg;
    ctx->cap = 65536;
    ctx->data = (char *)malloc(ctx->cap);
    ctx->len = 0;
    if (!ctx->data) {
        ctx->ok = false;
        CloseHandle(ctx->hRead);
        return 1;
    }
    ctx->ok = true;
    for (;;) {
        if (ctx->len + 16384 + 1 > ctx->cap) {
            if (ctx->cap > SIZE_MAX / 2) {
                free(ctx->data);
                ctx->data = NULL;
                ctx->len = 0;
                ctx->ok = false;
                CloseHandle(ctx->hRead);
                return 1;
            }
            size_t next_cap = ctx->cap * 2;
            char *grown = (char *)realloc(ctx->data, next_cap);
            if (!grown) {
                free(ctx->data);
                ctx->data = NULL;
                ctx->len = 0;
                ctx->ok = false;
                CloseHandle(ctx->hRead);
                return 1;
            }
            ctx->data = grown;
            ctx->cap = next_cap;
        }
        DWORD got = 0;
        BOOL r = ReadFile(ctx->hRead, ctx->data + ctx->len, 16384, &got, NULL);
        if (!r || got == 0) break;
        ctx->len += got;
    }
    ctx->data[ctx->len] = '\0';
    CloseHandle(ctx->hRead);
    return 0;
}

static bool append_arg_quoted(char *dst, size_t cap, size_t *pos, const char *arg) {
    if (*pos > 0) {
        if (*pos + 1 >= cap) return false;
        dst[(*pos)++] = ' ';
    }
    bool need_q = (arg[0] == '\0' || strchr(arg, ' ') != NULL ||
                   strchr(arg, '\t') != NULL || strchr(arg, '"') != NULL);
    if (need_q) {
        if (*pos + 1 >= cap) return false;
        dst[(*pos)++] = '"';
    }
    const char *p = arg;
    while (*p) {
        size_t nbs = 0;
        while (*p == '\\') {
            nbs++;
            p++;
        }
        if (*p == '\0') {
            size_t emit_bs = need_q ? (nbs * 2) : nbs;
            if (*pos + emit_bs >= cap) return false;
            for (size_t k = 0; k < emit_bs; k++) dst[(*pos)++] = '\\';
            break;
        }
        if (*p == '"') {
            size_t emit_bs = nbs * 2 + 1;
            if (*pos + emit_bs + 1 >= cap) return false;
            for (size_t k = 0; k < emit_bs; k++) dst[(*pos)++] = '\\';
            dst[(*pos)++] = '"';
            p++;
            continue;
        }
        if (*pos + nbs + 1 >= cap) return false;
        for (size_t k = 0; k < nbs; k++) dst[(*pos)++] = '\\';
        dst[(*pos)++] = *p++;
    }
    if (need_q) {
        if (*pos + 1 >= cap) return false;
        dst[(*pos)++] = '"';
    }
    dst[*pos] = '\0';
    return true;
}

/* Stream LLVM IR directly from real thea-compiler.exe over anonymous Win32 pipe (zero .ll disk I/O!) */
static char *emit_ir_from_thea_pipe(const char *compiler_path, const char *library_path,
                                    const char *th_path, const char *triple,
                                    size_t *out_len, int *out_compiler_rc) {
    if (out_compiler_rc) *out_compiler_rc = 1;
    SECURITY_ATTRIBUTES sa;
    memset(&sa, 0, sizeof(sa));
    sa.nLength = sizeof(sa);
    sa.bInheritHandle = TRUE;

    HANDLE hRead = NULL, hWrite = NULL;
    if (!CreatePipe(&hRead, &hWrite, &sa, 1u << 20)) {
        fprintf(stderr, "thea-direct-x64: CreatePipe failed (%lu)\n", (unsigned long)GetLastError());
        return NULL;
    }
    SetHandleInformation(hRead, HANDLE_FLAG_INHERIT, 0);

    PipeReadCtx rctx;
    memset(&rctx, 0, sizeof(rctx));
    rctx.hRead = hRead;
    HANDLE hThread = CreateThread(NULL, 0, pipe_reader_proc, &rctx, 0, NULL);
    if (!hThread) {
        CloseHandle(hRead);
        CloseHandle(hWrite);
        return NULL;
    }

    char fd_path[64];
    snprintf(fd_path, sizeof(fd_path), "\\\\.\\thea-fd\\%llu", (unsigned long long)(uintptr_t)hWrite);

    char cmdline[16384];
    size_t cpos = 0;
    cmdline[0] = '\0';
    const char *args[] = {
        compiler_path, "llvm", th_path, fd_path, library_path,
        triple, "speed", "none"
    };
    for (size_t i = 0; i < sizeof(args) / sizeof(args[0]); i++) {
        if (!append_arg_quoted(cmdline, sizeof(cmdline), &cpos, args[i])) {
            CloseHandle(hWrite);
            WaitForSingleObject(hThread, INFINITE);
            CloseHandle(hThread);
            free(rctx.data);
            return NULL;
        }
    }

    STARTUPINFOA si;
    PROCESS_INFORMATION pi;
    memset(&si, 0, sizeof(si));
    memset(&pi, 0, sizeof(pi));
    si.cb = sizeof(si);

    BOOL spawned = CreateProcessA(compiler_path, cmdline, NULL, NULL, TRUE, 0, NULL, NULL, &si, &pi);
    CloseHandle(hWrite);
    if (!spawned) {
        fprintf(stderr, "thea-direct-x64: failed to launch '%s' (err=%lu)\n",
                compiler_path, (unsigned long)GetLastError());
        WaitForSingleObject(hThread, INFINITE);
        CloseHandle(hThread);
        free(rctx.data);
        return NULL;
    }

    WaitForSingleObject(hThread, INFINITE);
    CloseHandle(hThread);
    WaitForSingleObject(pi.hProcess, INFINITE);
    DWORD exit_code = 1;
    GetExitCodeProcess(pi.hProcess, &exit_code);
    CloseHandle(pi.hProcess);
    CloseHandle(pi.hThread);

    if (exit_code != 0 || !rctx.ok || !rctx.data) {
        if (out_compiler_rc) *out_compiler_rc = exit_code != 0 ? (int)exit_code : 1;
        free(rctx.data);
        return NULL;
    }
    if (out_compiler_rc) *out_compiler_rc = 0;
    if (out_len) *out_len = rctx.len;
    return rctx.data;
}
#else
static void resolve_default_thea_paths(char *compiler, size_t cc_cap,
                                       char *library, size_t lib_cap) {
    char exe[4096] = {0};
#if defined(__linux__)
    ssize_t n = readlink("/proc/self/exe", exe, sizeof(exe) - 1);
    if (n < 0 || (size_t)n == sizeof(exe) - 1) exe[0] = '\0';
#elif defined(__APPLE__)
    uint32_t size = sizeof(exe);
    if (_NSGetExecutablePath(exe, &size)) exe[0] = '\0';
#endif
    char *slash = strrchr(exe, '/');
    if (slash) *slash = '\0';
#ifdef __APPLE__
    const char *fallback = "build/mac";
#else
    const char *fallback = "build/linux";
#endif
    snprintf(compiler, cc_cap, "%s/thea-compiler", slash ? exe : fallback);
    snprintf(library, lib_cap, "%s/../../library", slash ? exe : fallback);
    if (access(compiler, X_OK)) snprintf(compiler, cc_cap, "%s/thea-compiler", fallback);
    if (access(library, R_OK)) snprintf(library, lib_cap, "library");
}

static char *emit_ir_from_thea_pipe(const char *compiler, const char *library,
                                    const char *source, const char *triple,
                                    size_t *out_len, int *out_compiler_rc) {
    *out_compiler_rc = 1;
#ifdef __linux__
    int fd[2];
    if (pipe(fd)) { perror("thea-direct-x64: pipe"); return NULL; }
    const char *output = "/dev/fd/1";
#else
    /* A Darwin sandbox can disallow opening /dev/fd/1 for truncation. */
    char output[4096];
    const char *tmp = getenv("TMPDIR");
    int len = snprintf(output, sizeof(output), "%s/thea-x64-XXXXXX", tmp ? tmp : "/tmp");
    if (len < 0 || (size_t)len >= sizeof(output)) return NULL;
    int file = mkstemp(output);
    if (file < 0) { perror("thea-direct-x64: mkstemp"); return NULL; }
    close(file);
#endif
    pid_t pid = fork();
    if (pid == 0) {
#ifdef __linux__
        close(fd[0]);
        if (dup2(fd[1], STDOUT_FILENO) < 0) _exit(126);
        if (fd[1] != STDOUT_FILENO) close(fd[1]);
#endif
        execlp(compiler, compiler, "llvm", source, output, library, triple, "speed", "none", (char *)NULL);
        perror(compiler);
        _exit(127);
    }
    if (pid < 0) perror("thea-direct-x64: fork");
    char *buf = NULL;
#ifdef __linux__
    close(fd[1]);
    size_t size = 0, cap = 65536;
    if (pid > 0) buf = malloc(cap + 1);
    while (buf) {
        if (size == cap) {
            cap *= 2;
            char *larger = realloc(buf, cap + 1);
            if (!larger) { free(buf); buf = NULL; break; }
            buf = larger;
        }
        ssize_t n = read(fd[0], buf + size, cap - size);
        if (n < 0 && errno == EINTR) continue;
        if (n < 0) { perror("thea-direct-x64: read"); free(buf); buf = NULL; break; }
        if (!n) break;
        size += (size_t)n;
    }
    close(fd[0]);
    if (buf) { buf[size] = '\0'; *out_len = size; }
#endif
    if (pid > 0) {
        int status;
        pid_t done;
        do { done = waitpid(pid, &status, 0); } while (done < 0 && errno == EINTR);
        if (done == pid && WIFEXITED(status)) *out_compiler_rc = WEXITSTATUS(status);
    }
#ifndef __linux__
    if (!*out_compiler_rc) buf = read_file_all(output, out_len);
    unlink(output);
#endif
    if (*out_compiler_rc) { free(buf); return NULL; }
    if (!buf) fprintf(stderr, "thea-direct-x64: cannot read compiler output\n");
    return buf;
}
#endif

/* ============================================================================
 * Host x86-64 CPUID + XGETBV Feature Detection (for safe --jit execution)
 * ============================================================================ */

#if defined(__x86_64__) || defined(_M_X64)
static void x64_cpuid_leaf(uint32_t leaf, uint32_t subleaf, uint32_t out[4]) {
#if defined(_MSC_VER)
    int regs[4];
    __cpuidex(regs, (int)leaf, (int)subleaf);
    for (int i = 0; i < 4; i++) out[i] = (uint32_t)regs[i];
#else
    uint32_t a, b, c, d;
    __asm__ __volatile__("cpuid" : "=a"(a), "=b"(b), "=c"(c), "=d"(d) : "a"(leaf), "c"(subleaf));
    out[0] = a; out[1] = b; out[2] = c; out[3] = d;
#endif
}

static uint64_t x64_read_xcr0(void) {
#if defined(_MSC_VER)
    return (uint64_t)_xgetbv(0);
#else
    uint32_t lo = 0, hi = 0;
    __asm__ __volatile__(".byte 0x0f, 0x01, 0xd0" : "=a"(lo), "=d"(hi) : "c"(0));
    return ((uint64_t)hi << 32) | (uint64_t)lo;
#endif
}

static void apply_host_jit_isa(IrModule *m) {
    uint32_t r0[4] = {0}, r1[4] = {0}, r7[4] = {0}, rx0[4] = {0}, rx1[4] = {0};
    x64_cpuid_leaf(0, 0, r0);
    uint32_t max_leaf = r0[0];
    if (max_leaf >= 1) x64_cpuid_leaf(1, 0, r1);
    if (max_leaf >= 7) x64_cpuid_leaf(7, 0, r7);
    x64_cpuid_leaf(0x80000000u, 0, rx0);
    if (rx0[0] >= 0x80000001u) x64_cpuid_leaf(0x80000001u, 0, rx1);

    bool osxsave = (r1[2] & (1u << 27)) != 0;
    bool os_avx = osxsave && ((x64_read_xcr0() & 0x6u) == 0x6u);

    m->allow_sse41  = (r1[2] & (1u << 19)) != 0;
    m->allow_popcnt = (r1[2] & (1u << 23)) != 0;
    m->allow_avx    = os_avx && ((r1[2] & (1u << 28)) != 0);
    m->allow_fma3   = os_avx && ((r1[2] & (1u << 12)) != 0);
    m->allow_bmi1   = (max_leaf >= 7) && ((r7[1] & (1u << 3)) != 0);
    m->allow_avx2   = os_avx && (max_leaf >= 7) && ((r7[1] & (1u << 5)) != 0);
    m->allow_lzcnt  = (rx0[0] >= 0x80000001u) && ((rx1[2] & (1u << 5)) != 0);
}
#endif

/* ============================================================================
 * Transparent Fallback Helper (Direct-IR -> LLJIT / `thea run --dev`)
 * ============================================================================ */

#ifdef _WIN32
static bool run_fallback_process_win(const char *exe, const char *const *args, int nargs, int *out_rc) {
    size_t cap = 4096;
    for (int i = 0; i < nargs; i++) cap += strlen(args[i]) * 2 + 4;
    char *cmdline = (char *)malloc(cap);
    if (!cmdline) return false;
    size_t pos = 0;
    cmdline[0] = '\0';
    for (int i = 0; i < nargs; i++) {
        if (!append_arg_quoted(cmdline, cap, &pos, args[i])) {
            free(cmdline);
            return false;
        }
    }
    STARTUPINFOA si;
    PROCESS_INFORMATION pi;
    memset(&si, 0, sizeof(si));
    memset(&pi, 0, sizeof(pi));
    si.cb = sizeof(si);
    BOOL ok = CreateProcessA(exe, cmdline, NULL, NULL, TRUE, 0, NULL, NULL, &si, &pi);
    free(cmdline);
    if (!ok) return false;
    WaitForSingleObject(pi.hProcess, INFINITE);
    DWORD exit_code = 1;
    GetExitCodeProcess(pi.hProcess, &exit_code);
    CloseHandle(pi.hProcess);
    CloseHandle(pi.hThread);
    if (out_rc) *out_rc = (int)exit_code;
    return true;
}
#endif

static bool try_run_fallback(const char *fallback_bin, const char *fallback_dev_bin,
                             const char *compiler_path, const char *library_path,
                             const char *input_path, int prog_argc, char **prog_argv,
                             int *out_rc) {
#ifndef _WIN32
    (void)out_rc;
#endif
    int nprog = prog_argc > 0 ? prog_argc : 0;
    if (fallback_bin && *fallback_bin && input_path) {
        const char **fb = (const char **)calloc((size_t)(10 + nprog), sizeof(const char *));
        if (fb) {
            int k = 0;
            fb[k++] = fallback_bin;
            fb[k++] = "--dev";
            if (compiler_path && *compiler_path) {
                fb[k++] = "--compiler";
                fb[k++] = compiler_path;
            }
            if (library_path && *library_path) {
                fb[k++] = "--library";
                fb[k++] = library_path;
            }
            fb[k++] = "--";
            fb[k++] = input_path;
            for (int i = 0; i < nprog; i++) fb[k++] = prog_argv[i];
            fb[k] = NULL;
#ifdef _WIN32
            bool launched = run_fallback_process_win(fallback_bin, fb, k, out_rc);
            free(fb);
            if (launched) return true;
#else
            execv(fallback_bin, (char *const *)fb);
            free(fb);
#endif
        }
    }
    if (fallback_dev_bin && *fallback_dev_bin && input_path) {
        const char **fb = (const char **)calloc((size_t)(8 + nprog), sizeof(const char *));
        if (fb) {
            int k = 0;
            fb[k++] = fallback_dev_bin;
            fb[k++] = "run";
            fb[k++] = "--dev";
            fb[k++] = "--";
            fb[k++] = input_path;
            for (int i = 0; i < nprog; i++) fb[k++] = prog_argv[i];
            fb[k] = NULL;
#ifdef _WIN32
            bool launched = run_fallback_process_win(fallback_dev_bin, fb, k, out_rc);
            free(fb);
            if (launched) return true;
#else
            execv(fallback_dev_bin, (char *const *)fb);
            free(fb);
#endif
        }
    }
    return false;
}

static void print_usage(void) {
    fprintf(stderr,
        "usage: thea-direct-x64 [--target linux|win64] <input.ll|input.th>\n"
        "       (-o <linux.o|win.exe> | --jit | --run) [--no-opt] [--fma|--no-fma]\n"
        "       [--compiler <path>] [--library <dir>] [--fallback <path>] [--fallback-dev <path>]\n"
        "       [--timing] [-- prog-args...]\n");
}

int main(int argc, char **argv) {
    const char *input_path = NULL;
    const char *output_path = NULL;
    const char *fallback_bin = NULL;
    const char *fallback_dev_bin = NULL;
    TargetABI target = DEFAULT_TARGET;
    char default_compiler[4096 + 32], default_library[4096 + 32];
    resolve_default_thea_paths(default_compiler, sizeof(default_compiler),
                               default_library, sizeof(default_library));
    const char *compiler_path = default_compiler;
    const char *library_path = default_library;
    bool jit_mode = false;
    bool enable_opt = true;
    bool allow_fma = false;
    bool show_timing = false;
    int prog_arg_start = argc;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--") == 0) {
            prog_arg_start = i + 1;
            break;
        } else if (strcmp(argv[i], "--target") == 0 || strncmp(argv[i], "--target=", 9) == 0) {
            const char *name = argv[i][8] == '=' ? argv[i] + 9 : (i + 1 < argc ? argv[++i] : "");
            if (strcmp(name, "linux") == 0) target = TARGET_SYSV_LINUX;
            else if (strcmp(name, "win64") == 0) target = TARGET_WIN64;
            else {
                fprintf(stderr, "thea-direct-x64: expected --target linux|win64, got '%s'\n", name);
                return 1;
            }
        } else if (strcmp(argv[i], "--jit") == 0 || strcmp(argv[i], "--run") == 0) {
            jit_mode = true;
        } else if (strcmp(argv[i], "--no-opt") == 0 || strcmp(argv[i], "-O0") == 0) {
            enable_opt = false;
        } else if (strcmp(argv[i], "-O2") == 0 || strcmp(argv[i], "-O3") == 0) {
            enable_opt = true;
        } else if (strcmp(argv[i], "--fma") == 0 || strcmp(argv[i], "-ffp-contract=fast") == 0) {
            allow_fma = true;
        } else if (strcmp(argv[i], "--no-fma") == 0 || strcmp(argv[i], "-ffp-contract=off") == 0) {
            allow_fma = false;
        } else if (strcmp(argv[i], "--timing") == 0) {
            show_timing = true;
        } else if ((strcmp(argv[i], "-o") == 0 || strcmp(argv[i], "--output") == 0) && i + 1 < argc) {
            output_path = argv[++i];
        } else if (strcmp(argv[i], "--compiler") == 0 && i + 1 < argc) {
            compiler_path = argv[++i];
        } else if (strcmp(argv[i], "--library") == 0 && i + 1 < argc) {
            library_path = argv[++i];
        } else if (strcmp(argv[i], "--fallback") == 0 && i + 1 < argc) {
            fallback_bin = argv[++i];
        } else if (strcmp(argv[i], "--fallback-dev") == 0 && i + 1 < argc) {
            fallback_dev_bin = argv[++i];
        } else if (strcmp(argv[i], "-h") == 0 || strcmp(argv[i], "--help") == 0) {
            print_usage();
            return 0;
        } else if (argv[i][0] == '-') {
            fprintf(stderr, "thea-direct-x64: unknown option '%s'\n", argv[i]);
            print_usage();
            return 1;
        } else if (!input_path) {
            input_path = argv[i];
        } else if (!output_path && !jit_mode) {
            output_path = argv[i];
        } else {
            print_usage();
            return 1;
        }
    }

    if (!input_path || (jit_mode ? output_path != NULL : !output_path || prog_arg_start < argc)) {
        print_usage();
        return 1;
    }

    bool linux_target = target == TARGET_SYSV_LINUX;
    if (jit_mode) {
#if defined(__linux__) && defined(__x86_64__)
        bool native = linux_target;
#elif defined(_WIN32) && (defined(_M_X64) || defined(__x86_64__))
        bool native = !linux_target;
#else
        bool native = false;
#endif
        if (!native) {
            fprintf(stderr, "thea-direct-x64: --jit requires a matching native x86-64 host\n");
            return 1;
        }
    }

    double t_start = now_ms();
    size_t ir_len = 0;
    char *ir_src = NULL;
    bool from_source = ends_with_ci(input_path, ".th") || ends_with_ci(input_path, ".thea");
    if (from_source) {
        int comp_rc = 1;
        const char *triple = linux_target ? "x86_64-unknown-linux-gnu" : "x86_64-pc-windows-msvc";
        ir_src = emit_ir_from_thea_pipe(compiler_path, library_path, input_path, triple, &ir_len, &comp_rc);
        if (!ir_src) return comp_rc ? comp_rc : 1;
    } else {
        ir_src = read_file_all(input_path, &ir_len);
        if (!ir_src) {
            fprintf(stderr, "thea-direct-x64: cannot open '%s'\n", input_path);
            return 1;
        }
    }
    double t_ir_ready = now_ms();

    bool can_fallback = jit_mode && from_source && (fallback_bin != NULL || fallback_dev_bin != NULL);
    int fb_rc = 1;

    IrModule mod;
    module_init(&mod);
    mod.target = target;
    mod.allow_fp_contract = allow_fma;
#if defined(__x86_64__) || defined(_M_X64)
    if (jit_mode) apply_host_jit_isa(&mod);
#endif
    if (!ir_parse_module(&mod, ir_src, ir_len)) {
        int err_line = mod.err.line;
        char err_msg[512];
        snprintf(err_msg, sizeof(err_msg), "%s", mod.err.message);
        module_free(&mod);
        free(ir_src);
        if (can_fallback && try_run_fallback(fallback_bin, fallback_dev_bin, compiler_path,
                                             library_path, input_path, argc - prog_arg_start,
                                             argv + prog_arg_start, &fb_rc)) {
            return fb_rc;
        }
        fprintf(stderr, "thea-direct-x64: parse error (line %d): %s\n", err_line, err_msg);
        return 1;
    }
    if (jit_mode && mod.main_func_idx < 0) {
        module_free(&mod);
        free(ir_src);
        if (can_fallback && try_run_fallback(fallback_bin, fallback_dev_bin, compiler_path,
                                             library_path, input_path, argc - prog_arg_start,
                                             argv + prog_arg_start, &fb_rc)) {
            return fb_rc;
        }
        fprintf(stderr, "thea-direct-x64: --jit requires a definition of @main\n");
        return 1;
    }
    double t_parsed = now_ms();

    if (!ir_optimize_module(&mod, enable_opt)) {
        int err_line = mod.err.line;
        char err_msg[512];
        snprintf(err_msg, sizeof(err_msg), "%s", mod.err.message);
        module_free(&mod);
        free(ir_src);
        if (can_fallback && try_run_fallback(fallback_bin, fallback_dev_bin, compiler_path,
                                             library_path, input_path, argc - prog_arg_start,
                                             argv + prog_arg_start, &fb_rc)) {
            return fb_rc;
        }
        fprintf(stderr, "thea-direct-x64: lowering/opt error (line %d): %s\n", err_line, err_msg);
        return 1;
    }
    double t_opt = now_ms();

    CompiledImage img;
    compiled_image_init(&img);
    if (!x64_emit_module(&mod, &img)) {
        int err_line = mod.err.line;
        char err_msg[512];
        snprintf(err_msg, sizeof(err_msg), "%s", mod.err.message);
        compiled_image_free(&img);
        module_free(&mod);
        free(ir_src);
        if (can_fallback && try_run_fallback(fallback_bin, fallback_dev_bin, compiler_path,
                                             library_path, input_path, argc - prog_arg_start,
                                             argv + prog_arg_start, &fb_rc)) {
            return fb_rc;
        }
        fprintf(stderr, "thea-direct-x64: x64 codegen error (line %d): %s\n", err_line, err_msg);
        return 1;
    }
    double t_codegen = now_ms();

    int rc = 0;
    if (jit_mode) {
        int pargc = 1 + (argc - prog_arg_start);
        char **pargv = (char **)malloc((size_t)(pargc + 1) * sizeof(char *));
        if (!pargv) {
            fprintf(stderr, "thea-direct-x64: out of memory allocating argv\n");
            compiled_image_free(&img);
            module_free(&mod);
            free(ir_src);
            return 1;
        }
        pargv[0] = (char *)input_path;
        for (int i = prog_arg_start; i < argc; i++) pargv[1 + (i - prog_arg_start)] = argv[i];
        pargv[pargc] = NULL;

        double jit_load_ms = 0.0, exec_ms = 0.0;
        if (!(linux_target ? linux_jit_execute : jit_execute_module)(
                &mod, &img, pargc, pargv, &rc, &jit_load_ms, &exec_ms)) {
            char err_msg[512];
            snprintf(err_msg, sizeof(err_msg), "%s", mod.err.message);
            free(pargv);
            compiled_image_free(&img);
            module_free(&mod);
            free(ir_src);
            if (can_fallback && try_run_fallback(fallback_bin, fallback_dev_bin, compiler_path,
                                                 library_path, input_path, argc - prog_arg_start,
                                                 argv + prog_arg_start, &fb_rc)) {
                return fb_rc;
            }
            fprintf(stderr, "thea-direct-x64: JIT error: %s\n", err_msg);
            return 1;
        }
        free(pargv);
        double t_end = now_ms();
        if (show_timing) {
            double backend_ms = (t_codegen - t_ir_ready) + jit_load_ms;
            fprintf(stderr,
                    "[thea-direct-x64] mode=jit ir=%.3fms parse=%.3fms opt=%.3fms codegen=%.3fms "
                    "jit_load=%.3fms backend_total=%.3fms exec=%.3fms total=%.3fms text=%uB imports=%u\n",
                    t_ir_ready - t_start, t_parsed - t_ir_ready, t_opt - t_parsed,
                    t_codegen - t_opt, jit_load_ms, backend_ms, exec_ms, t_end - t_start,
                    img.text_len, img.nimports);
        }
    } else {
        uint32_t bytes = 0;
        const char *format = linux_target ? "elf" : "pe";
        if (!(linux_target ? elf_write_object : pe_write_executable)(&mod, &img, output_path, &bytes)) {
            fprintf(stderr, "thea-direct-x64: %s write error: %s\n", format, mod.err.message);
            compiled_image_free(&img);
            module_free(&mod);
            free(ir_src);
            return 1;
        }
        double t_end = now_ms();
        if (show_timing) {
            double backend_ms = t_end - t_ir_ready;
            fprintf(stderr,
                    "[thea-direct-x64] mode=aot ir=%.3fms parse=%.3fms opt=%.3fms codegen=%.3fms "
                    "%s_write=%.3fms backend_total=%.3fms total=%.3fms text=%uB %s=%uB imports=%u\n",
                    t_ir_ready - t_start, t_parsed - t_ir_ready, t_opt - t_parsed,
                    t_codegen - t_opt, format, t_end - t_codegen, backend_ms, t_end - t_start,
                    img.text_len, format, bytes, img.nimports);
        }
    }

    compiled_image_free(&img);
    module_free(&mod);
    free(ir_src);
    return rc;
}
