#include "ir.h"
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <mach-o/dyld.h>
#include <pthread.h>
#include <pthread/qos.h>
#include <spawn.h>
#include <stdarg.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

extern char **environ;

static const char *input;
static bool allow_fallback;
static const char *fallback_bin;
static const char *fallback_compiler;
static const char *fallback_library;
static int fallback_prog_argc;
static char **fallback_prog_argv;

[[noreturn]] void fail(int line, const char *fmt, ...) {
    if (allow_fallback && fallback_bin && input) {
        int nprog = fallback_prog_argc > 0 ? fallback_prog_argc : 0;
        char **fb = calloc((size_t)(10 + nprog), sizeof(char *));
        if (fb) {
            int k = 0;
            fb[k++] = (char *)fallback_bin;
            fb[k++] = "--dev";
            if (fallback_compiler && *fallback_compiler) {
                fb[k++] = "--compiler";
                fb[k++] = (char *)fallback_compiler;
            }
            if (fallback_library && *fallback_library) {
                fb[k++] = "--library";
                fb[k++] = (char *)fallback_library;
            }
            fb[k++] = "--";
            fb[k++] = (char *)input;
            for (int i = 0; i < nprog; i++)
                fb[k++] = fallback_prog_argv[i];
            fb[k] = NULL;
            execv(fallback_bin, fb);
        }
    }
    fprintf(stderr, "%s", input ? input : "thea-direct-a64");
    if (line)
        fprintf(stderr, ":%d", line);
    fprintf(stderr, ": error: ");
    va_list ap;
    va_start(ap, fmt);
    vfprintf(stderr, fmt, ap);
    va_end(ap);
    fputc('\n', stderr);
    exit(1);
}
// Single compilation lifetime. Use zero-filled chunks and leave unused pages
// untouched. No malloc or per-instruction destructor in the parser hot path.
void *alloc_bytes(size_t n) {
    static size_t left, total;
    static u8 *p;
    if (n > (256u << 20))
        fail(0, "allocation too large");
    n = (n + 15) & ~(size_t)15;
    if (n > left) {
        left = n > 262144 ? n : 262144;
        total += left;
        if (total > (512u << 20))
            fail(0, "module needs more than 512 MiB of arena space");
        p = calloc(1, left);
        if (!p)
            fail(0, "out of memory");
    }
    u8 *result = p;
    p += n;
    left -= n;
    return result;
}
void *grow(void *a, int *cap, size_t item) {
    int next = *cap ? 2 * (*cap) : 4;
    void *mem = alloc_bytes((size_t)next * item);
    if (*cap)
        memcpy(mem, a, (size_t)*cap * item);
    *cap = next;
    return mem;
}
static bool is_reg_file(const char *path) {
    struct stat st;
    return path && stat(path, &st) == 0 && S_ISREG(st.st_mode);
}
static bool is_dir_path(const char *path) {
    struct stat st;
    return path && stat(path, &st) == 0 && S_ISDIR(st.st_mode);
}
static bool ends_with_ci(const char *s, const char *suf) {
    size_t sl = strlen(s), fl = strlen(suf);
    if (sl < fl)
        return false;
    for (size_t i = 0; i < fl; i++) {
        char a = s[sl - fl + i], b = suf[i];
        if (a >= 'A' && a <= 'Z')
            a = (char)(a + 32);
        if (b >= 'A' && b <= 'Z')
            b = (char)(b + 32);
        if (a != b)
            return false;
    }
    return true;
}
static char *exe_directory(void) {
    static char dir[PATH_MAX];
    if (dir[0])
        return dir;
    char exe[PATH_MAX], absolute[PATH_MAX];
    u32 n = sizeof(exe);
    if (_NSGetExecutablePath(exe, &n) || !realpath(exe, absolute))
        fail(0, "cannot locate executable");
    char *slash = strrchr(absolute, '/');
    if (!slash)
        fail(0, "cannot locate executable directory");
    *slash = 0;
    memcpy(dir, absolute, strlen(absolute) + 1);
    return dir;
}
static void resolve_default_thea_paths(char *compiler_buf, size_t compiler_cap,
                                       char *library_buf, size_t library_cap) {
    const char *dir = exe_directory();
    snprintf(compiler_buf, compiler_cap, "%s/thea-compiler", dir);
    if (!is_reg_file(compiler_buf) && is_reg_file("build/mac/thea-compiler"))
        snprintf(compiler_buf, compiler_cap, "build/mac/thea-compiler");

    const char *env_lib = getenv("THEA_LIBRARY_ROOT");
    if (env_lib && *env_lib) {
        snprintf(library_buf, library_cap, "%s", env_lib);
        return;
    }
    snprintf(library_buf, library_cap, "%s/../library", dir);
    if (is_dir_path(library_buf))
        return;
    snprintf(library_buf, library_cap, "%s/../../library", dir);
    if (is_dir_path(library_buf))
        return;
    snprintf(library_buf, library_cap, "library");
}
static char *read_source(const char *out) {
    FILE *fp = fopen(input, "rb");
    if (!fp)
        fail(0, "%s", strerror(errno));
    struct stat info, dest;
    if (fstat(fileno(fp), &info) || !S_ISREG(info.st_mode) || info.st_size < 1 ||
        info.st_size > (32 << 20))
        fail(0, "expected nonempty IR file up to 32 MiB");
    if (out && !stat(out, &dest) && dest.st_dev == info.st_dev && dest.st_ino == info.st_ino)
        fail(0, "refusing to replace input");
    size_t n = (size_t)info.st_size;
    char *p = alloc_bytes(n + 1);
    if (fread(p, 1, n, fp) != n || fclose(fp))
        fail(0, "read failed");
    if (memchr(p, 0, n))
        fail(0, "embedded NUL");
    return p;
}
/* Stream LLVM IR directly from `thea-compiler` over an in-memory Darwin pipe
 * (`/dev/fd/<w>`), overlapping runtime dylib preloading on Core 2 while the
 * compiler emits IR on Core 1 (zero temp `.ll` disk I/O). */
static char *emit_ir_from_thea_pipe(const char *compiler_path, const char *library_path,
                                    const char *th_path, const char *runtime_dylib,
                                    bool do_preload, int *out_compiler_rc,
                                    bool *out_ir_too_large) {
    *out_compiler_rc = 1;
    *out_ir_too_large = false;
    if (!is_reg_file(compiler_path)) {
        fprintf(stderr, "thea-direct-a64: compiler not found at '%s'\n", compiler_path);
        return NULL;
    }
    int pipe_fds[2];
    if (pipe(pipe_fds) != 0) {
        perror("thea-direct-a64: pipe");
        return NULL;
    }
    fcntl(pipe_fds[0], F_SETFD, FD_CLOEXEC);
    int wflags = fcntl(pipe_fds[1], F_GETFD);
    if (wflags >= 0)
        fcntl(pipe_fds[1], F_SETFD, wflags & ~FD_CLOEXEC);

    char dev_fd_path[64];
    snprintf(dev_fd_path, sizeof(dev_fd_path), "/dev/fd/%d", pipe_fds[1]);
    char *spawn_argv[] = {
        (char *)compiler_path,
        (char *)"llvm",
        (char *)th_path,
        dev_fd_path,
        (char *)library_path,
        (char *)"aarch64-apple-darwin",
        (char *)"speed",
        (char *)"none",
        NULL,
    };

    pid_t child_pid = -1;
    int sp_rc = posix_spawn(&child_pid, compiler_path, NULL, NULL, spawn_argv, environ);
    close(pipe_fds[1]);
    if (sp_rc != 0) {
        close(pipe_fds[0]);
        fprintf(stderr, "thea-direct-a64: posix_spawn(%s) failed: %s\n", compiler_path,
                strerror(sp_rc));
        return NULL;
    }

    if (do_preload)
        preload_runtime(runtime_dylib);

    size_t cap = 65536;
    size_t len = 0;
    const size_t max_ir = 32u << 20;
    char *buf = malloc(cap);
    if (!buf) {
        close(pipe_fds[0]);
        int st = 0;
        while (waitpid(child_pid, &st, 0) < 0 && errno == EINTR) {}
        fail(0, "out of memory");
    }
    bool read_err = false;
    bool too_large = false;
    for (;;) {
        if (cap - len < 16384) {
            size_t next = cap * 2;
            if (next > max_ir + 1)
                next = max_ir + 1;
            if (next <= cap) {
                too_large = true;
                break;
            }
            char *grown = realloc(buf, next);
            if (!grown) {
                read_err = true;
                break;
            }
            buf = grown;
            cap = next;
        }
        ssize_t got = read(pipe_fds[0], buf + len, cap - len - 1);
        if (got < 0) {
            if (errno == EINTR)
                continue;
            read_err = true;
            break;
        }
        if (got == 0)
            break;
        len += (size_t)got;
        if (len > max_ir) {
            too_large = true;
            break;
        }
    }
    close(pipe_fds[0]);

    int status = 0;
    pid_t wr = -1;
    while ((wr = waitpid(child_pid, &status, 0)) < 0) {
        if (errno != EINTR)
            break;
    }
    if (wr == child_pid) {
        if (WIFEXITED(status))
            *out_compiler_rc = WEXITSTATUS(status);
        else if (WIFSIGNALED(status))
            *out_compiler_rc = 128 + WTERMSIG(status);
    } else {
        *out_compiler_rc = 1;
    }

    if (too_large) {
        free(buf);
        *out_ir_too_large = true;
        return NULL;
    }
    if (*out_compiler_rc != 0) {
        free(buf);
        return NULL;
    }
    if (read_err || len < 1 || memchr(buf, 0, len)) {
        free(buf);
        fail(0, "expected nonempty IR up to 32 MiB without embedded NUL");
    }
    buf[len] = '\0';
    return buf;
}
static char *runtime_path(const char *arg) {
    char *path = alloc_bytes(PATH_MAX);
    if (arg) {
        if (!realpath(arg, path))
            fail(0, "runtime '%s': %s", arg, strerror(errno));
    } else {
        const char *dir = exe_directory();
        char fallback[PATH_MAX];
        if (snprintf(path, PATH_MAX, "%s/libthea_runtime_mac.dylib", dir) >= PATH_MAX ||
            snprintf(fallback, sizeof(fallback), "%s/build/libthea_runtime_mac.dylib", dir) >=
                (int)sizeof(fallback))
            fail(0, "runtime path too long");
        if (!is_reg_file(path) && is_reg_file(fallback))
            memcpy(path, fallback, strlen(fallback) + 1);
    }
    return path;
}
static u64 now(void) {
    return clock_gettime_nsec_np(CLOCK_MONOTONIC_RAW);
}
static int usage(int status) {
    fprintf(status ? stderr : stdout,
            "usage: thea-direct-a64 [--time|--timing] [--scalar] [--fma] [--runtime PATH]\n"
            "                       [--compiler PATH] [--library DIR] [--fallback PATH]\n"
            "                       [-o FILE | --jit | --run] INPUT.(ll|th) [-- ARGS...]\n");
    return status;
}
int main(int argc, char **argv) {
    (void)pthread_set_qos_class_self_np(QOS_CLASS_USER_INTERACTIVE, 0);
    const char *out = NULL, *lib = NULL;
    const char *compiler_opt = NULL, *library_opt = NULL, *fallback_opt = NULL;
    bool jit = false, timing_json = false, timing_line = false, scalar = false, fma = false;
    int j = 1;
    for (; j < argc; j++) {
        if (!strcmp(argv[j], "--")) {
            j++;
            break;
        }
        if (!strcmp(argv[j], "--jit") || !strcmp(argv[j], "--run"))
            jit = true;
        else if (!strcmp(argv[j], "--scalar"))
            scalar = true;
        else if (!strcmp(argv[j], "--fma"))
            fma = true;
        else if (!strcmp(argv[j], "--time"))
            timing_json = true;
        else if (!strcmp(argv[j], "--timing"))
            timing_line = true;
        else if (!strcmp(argv[j], "--help") || !strcmp(argv[j], "-h"))
            return usage(0);
        else if (!strcmp(argv[j], "--runtime") && j + 1 < argc)
            lib = argv[++j];
        else if (!strcmp(argv[j], "--compiler") && j + 1 < argc)
            compiler_opt = argv[++j];
        else if (!strcmp(argv[j], "--library") && j + 1 < argc)
            library_opt = argv[++j];
        else if (!strcmp(argv[j], "--fallback") && j + 1 < argc)
            fallback_opt = argv[++j];
        else if (!strcmp(argv[j], "-o") && j + 1 < argc)
            out = argv[++j];
        else if (*argv[j] == '-' || input)
            return usage(2);
        else
            input = argv[j];
    }
    if (!input || (out && jit) || (!jit && j < argc))
        return usage(2);
    if (!out && !jit)
        out = "a.out";

    u64 start = now();
    Module m = {.scalar = scalar, .fma = fma};
    m.runtime = runtime_path(lib);

    bool from_source = ends_with_ci(input, ".th") || ends_with_ci(input, ".thea") ||
                       (compiler_opt != NULL && !ends_with_ci(input, ".ll"));
    char default_compiler[PATH_MAX], default_library[PATH_MAX];
    const char *compiler_path = compiler_opt;
    const char *library_path = library_opt;
    if (from_source && (!compiler_path || !library_path)) {
        resolve_default_thea_paths(default_compiler, sizeof(default_compiler),
                                   default_library, sizeof(default_library));
        if (!compiler_path)
            compiler_path = default_compiler;
        if (!library_path)
            library_path = default_library;
    }

    fallback_bin = fallback_opt;
    fallback_compiler = compiler_path;
    fallback_library = library_path;
    fallback_prog_argc = argc - j;
    fallback_prog_argv = argv + j;

    char *source = NULL;
    char *pipe_buf = NULL;
    if (from_source) {
        int comp_rc = 1;
        bool ir_too_large = false;
        pipe_buf = emit_ir_from_thea_pipe(compiler_path, library_path, input, m.runtime, jit,
                                          &comp_rc, &ir_too_large);
        if (ir_too_large) {
            allow_fallback = (jit && fallback_bin != NULL);
            fail(0, "IR exceeds 32 MiB direct-a64 limit");
        }
        if (!pipe_buf)
            return comp_rc ? comp_rc : 1;
        source = pipe_buf;
    } else {
        source = read_source(out);
    }
    u64 read_done = now();

    allow_fallback = (jit && from_source && fallback_bin != NULL);

    parse(&m, source);
    u64 parsed = now();
    resolve(&m);
    select_code(&m);
    u64 generated = now();
    Entry entry = NULL;
    if (jit)
        entry = map_jit(&m);
    else
        write_macho(&m, out);
    allow_fallback = false;
    if (pipe_buf)
        free(pipe_buf);
    u64 ready = now();
    int rc = 0;
    u64 returned = ready;
    if (entry) {
        int pargc = 1 + (argc - j);
        char **pargv = alloc_bytes((size_t)(pargc + 1) * sizeof(char *));
        pargv[0] = (char *)input;
        for (int k = j; k < argc; k++)
            pargv[1 + (k - j)] = argv[k];
        pargv[pargc] = NULL;
        rc = entry(pargc, pargv);
        returned = now();
        fflush(stdout);
        fflush(stderr);
    }
    u64 end = now();
    if (timing_json)
        fprintf(
            stderr,
            "{\"read_ns\":%llu,\"parse_ns\":%llu,\"emit_ns\":%llu,\"publish_ns\":%llu,"
            "\"ready_ns\":%llu,\"entry_ns\":%llu,\"exec_ns\":%llu,\"total_ns\":%llu,"
            "\"definitions\":%d,"
            "\"emitted\":%d,\"code_bytes\":%d,\"data_bytes\":%d,\"imports\":%d,\"spills\":%d,"
            "\"phis\":%d,\"promoted\":%d,\"max_frame\":%d,"
            "\"indirect\":%d,\"switches\":%d,\"record_phis\":%d,\"loops\":%d,\"loop_spills\":%d,"
            "\"cross_bank\":%d,\"hoisted\":%d,\"forwarded\":%d,\"reduced\":%d,\"bounds\":%d,"
            "\"vectorized\":%d,\"fma\":%d,\"fsqrt\":%d,\"ror\":%d,\"jump_tables\":%d}\n",
            read_done - start, parsed - read_done, generated - parsed, ready - generated,
            ready - start, returned - ready, end - ready, end - start, m.functions, m.emitted,
            4 * m.words, m.data_size, m.imports.n, m.spills, m.phis, m.promoted, m.max_frame,
            m.indirect, m.switches, m.record_phis, m.loops, m.loop_spills, m.cross_bank, m.hoisted,
            m.forwarded, m.reduced, m.bounds, m.vectorized, m.fma_ops, m.fsqrt_ops, m.ror_ops,
            m.jump_tables);
    else if (timing_line)
        fprintf(
            stderr,
            "[thea-direct-a64] mode=%s ir=%.3fms parse=%.3fms emit=%.3fms pub=%.3fms "
            "exec=%.3fms total=%.3fms code=%dB imports=%d\n",
            jit ? "jit" : "aot", (double)(read_done - start) / 1e6,
            (double)(parsed - read_done) / 1e6, (double)(generated - parsed) / 1e6,
            (double)(ready - generated) / 1e6, (double)(end - ready) / 1e6,
            (double)(end - start) / 1e6, 4 * m.words, m.imports.n);
    return rc;
}
