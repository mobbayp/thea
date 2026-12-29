/* Monolithic OS, filesystem, stdio, env, time, CSPRNG, process capture,
 * TCP/UDP/DNS/poll networking, and optional TLS adapter for Thea stdlib.
 * No managed Thea pointers cross this boundary. */
#ifdef _WIN32
#ifndef _CRT_SECURE_NO_WARNINGS
#define _CRT_SECURE_NO_WARNINGS
#endif
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef SECURITY_WIN32
#define SECURITY_WIN32
#endif
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#include <winioctl.h>
#include <bcrypt.h>
#include <sspi.h>
#include <schannel.h>
#include <wincrypt.h>
#include <io.h>
#include <fcntl.h>
#include <sys/stat.h>
#include <limits.h>
#else
#if defined(__APPLE__)
#ifndef _DARWIN_C_SOURCE
#define _DARWIN_C_SOURCE
#endif
#else
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#endif
#endif

#include <stdint.h>
#include <stddef.h>
#include <stdlib.h>
#include <stdio.h>
#include <string.h>
#include <errno.h>
#include <limits.h>
#include <time.h>

#ifndef _WIN32
#include <stdatomic.h>
#include <unistd.h>
#include <fcntl.h>
#include <dirent.h>
#include <signal.h>
#include <poll.h>
#include <termios.h>
#include <sys/ioctl.h>
#include <sys/types.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <sys/socket.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <arpa/inet.h>
#include <netdb.h>
#include <pthread.h>
#include <dlfcn.h>

#if defined(__APPLE__)
#include <crt_externs.h>
#include <mach-o/dyld.h>
#include <sys/event.h>
#include <sys/time.h>
#else
#include <sys/random.h>
#if defined(__linux__)
#include <sys/epoll.h>
#endif
extern char **environ;
#endif
#endif

#if defined(_MSC_VER) && !defined(__clang__)
#define THEA_SYS_NORETURN __declspec(noreturn)
#else
#define THEA_SYS_NORETURN _Noreturn
#endif

/* ============================================================================
 * Shared result buffer object (returned as opaque pointer to Thea)
 * ============================================================================ */
struct thea_sys_buf {
    char *data;
    int64_t len;
    int32_t status;
    char *extra;
    int64_t extra_len;
    int32_t code;
    int32_t sig;
    int32_t capture_end;
};

static THEA_SYS_NORETURN void thea_sys_oom(void) {
    fputs("Thea sys: out of memory\n", stderr);
    fflush(stderr);
    _exit(1);
}

static struct thea_sys_buf *sys_buf_new(int32_t status) {
    struct thea_sys_buf *b = calloc(1, sizeof(*b));
    if (!b) thea_sys_oom();
    b->status = status;
    return b;
}
static struct thea_sys_buf *sys_buf_from_bytes(const char *data, int64_t len, int32_t status) {
    struct thea_sys_buf *b = sys_buf_new(status);
    if (len > 0) {
        b->data = malloc((size_t)len + 1);
        if (!b->data) thea_sys_oom();
        if (data) memcpy(b->data, data, (size_t)len);
        b->data[len] = '\0';
        b->len = len;
    } else {
        b->data = calloc(1, 1);
        b->len = 0;
    }
    return b;
}
void *thea_sys_buf_data(void *ptr) {
    struct thea_sys_buf *b = ptr;
    return (b && b->data) ? (void *)b->data : (void *)"";
}
int64_t thea_sys_buf_len(void *ptr) {
    struct thea_sys_buf *b = ptr;
    return b ? b->len : 0;
}
int32_t thea_sys_buf_status(void *ptr) {
    struct thea_sys_buf *b = ptr;
    return b ? b->status : -EINVAL;
}
void *thea_sys_buf_extra_data(void *ptr) {
    struct thea_sys_buf *b = ptr;
    return (b && b->extra) ? (void *)b->extra : (void *)"";
}
int64_t thea_sys_buf_extra_len(void *ptr) {
    struct thea_sys_buf *b = ptr;
    return b ? b->extra_len : 0;
}
int32_t thea_sys_buf_code(void *ptr) {
    struct thea_sys_buf *b = ptr;
    return b ? b->code : 0;
}
int32_t thea_sys_buf_sig(void *ptr) {
    struct thea_sys_buf *b = ptr;
    return b ? b->sig : 0;
}
int32_t thea_sys_proc_capture_end(void *ptr) {
    struct thea_sys_buf *b = ptr;
    return b ? b->capture_end : 0;
}
void thea_sys_buf_free(void *ptr) {
    struct thea_sys_buf *b = ptr;
    if (!b) return;
    free(b->data);
    free(b->extra);
    free(b);
}
void *thea_sys_errno_text(int32_t err) {
    int e = err < 0 ? -err : err;
    const char *msg = strerror(e);
    if (!msg) msg = "unknown OS error";
    return sys_buf_from_bytes(msg, (int64_t)strlen(msg), 0);
}
void *thea_sys_host_os(void) {
#if defined(_WIN32)
    const char *os = "windows";
#elif defined(__APPLE__)
    const char *os = "darwin";
#elif defined(__linux__)
    const char *os = "linux";
#else
    const char *os = "unknown";
#endif
    return sys_buf_from_bytes(os, (int64_t)strlen(os), 0);
}
void *thea_sys_host_arch(void) {
#if defined(__aarch64__) || defined(_M_ARM64)
    const char *arch = "arm64";
#elif defined(__x86_64__) || defined(_M_X64) || defined(__amd64__)
    const char *arch = "x86_64";
#else
    const char *arch = "unknown";
#endif
    return sys_buf_from_bytes(arch, (int64_t)strlen(arch), 0);
}

#ifdef _WIN32

static char *thea_sys_strdup(const char *s) {
    size_t n = strlen(s);
    char *copy = malloc(n + 1);
    if (!copy) thea_sys_oom();
    memcpy(copy, s, n + 1);
    return copy;
}

static int win_err_to_errno(DWORD err) {
    switch (err) {
        case ERROR_SUCCESS: return 0;
        case ERROR_FILE_NOT_FOUND:
        case ERROR_PATH_NOT_FOUND:
        case ERROR_INVALID_DRIVE: return ENOENT;
        case ERROR_ACCESS_DENIED:
        case ERROR_SHARING_VIOLATION:
        case ERROR_LOCK_VIOLATION: return EACCES;
        case ERROR_TOO_MANY_OPEN_FILES: return EMFILE;
        case ERROR_NOT_ENOUGH_MEMORY:
        case ERROR_OUTOFMEMORY: return ENOMEM;
        case ERROR_FILE_EXISTS:
        case ERROR_ALREADY_EXISTS: return EEXIST;
        case ERROR_DIR_NOT_EMPTY: return ENOTEMPTY;
        case ERROR_DIRECTORY: return ENOTDIR;
        case ERROR_INVALID_PARAMETER:
        case ERROR_INVALID_NAME:
        case ERROR_BAD_PATHNAME:
        case ERROR_NOT_A_REPARSE_POINT: return EINVAL;
        case ERROR_PRIVILEGE_NOT_HELD: return EPERM;
        case ERROR_BROKEN_PIPE:
        case ERROR_NO_DATA: return EPIPE;
        case ERROR_BAD_EXE_FORMAT: return ENOEXEC;
        default: return EIO;
    }
}

static int wsa_err_to_errno(int err) {
    switch (err) {
        case 0: return 0;
        case WSAEINTR: return EINTR;
        case WSAEBADF: return EBADF;
        case WSAEACCES: return EACCES;
        case WSAEINVAL: return EINVAL;
        case WSAEMFILE: return EMFILE;
        case WSAEWOULDBLOCK: return EAGAIN;
        case WSAEINPROGRESS: return EINPROGRESS;
        case WSAEADDRINUSE: return EADDRINUSE;
        case WSAEADDRNOTAVAIL: return EADDRNOTAVAIL;
        case WSAENETUNREACH: return ENETUNREACH;
        case WSAECONNABORTED: return ECONNABORTED;
        case WSAECONNRESET: return ECONNRESET;
        case WSAENOTCONN: return ENOTCONN;
        case WSAETIMEDOUT: return ETIMEDOUT;
        case WSAECONNREFUSED: return ECONNREFUSED;
        case WSAEHOSTUNREACH: return EHOSTUNREACH;
        case WSAEAFNOSUPPORT: return EAFNOSUPPORT;
#ifdef ENOBUFS
        case WSAENOBUFS: return ENOBUFS;
#endif
#ifdef ENOTSOCK
        case WSAENOTSOCK: return ENOTSOCK;
#endif
#ifdef EOPNOTSUPP
        case WSAEOPNOTSUPP: return EOPNOTSUPP;
#endif
        case WSAESHUTDOWN: return EPIPE;
        default: return EIO;
    }
}

static void append_grow(char **buf, size_t *len, size_t *cap, const char *src, size_t n) {
    if (n == 0) return;
    while (*len + n + 1 > *cap) {
        *cap = (*cap == 0) ? 4096 : (*cap * 2);
        char *next = realloc(*buf, *cap);
        if (!next) thea_sys_oom();
        *buf = next;
    }
    memcpy(*buf + *len, src, n);
    *len += n;
    (*buf)[*len] = '\0';
}

static int write_all_fd(int fd, const char *data, int64_t len) {
    int64_t off = 0;
    while (off < len) {
        int64_t rem = len - off;
        unsigned int chunk = rem > (int64_t)INT_MAX ? (unsigned int)INT_MAX : (unsigned int)rem;
        int n = _write(fd, data + off, chunk);
        if (n < 0) {
            if (errno == EINTR) continue;
            return -errno;
        }
        if (n == 0) return -EIO;
        off += (int64_t)n;
    }
    return 0;
}

/* ============================================================================
 * Stdio (Windows)
 * ============================================================================ */
int32_t thea_sys_eprint(const char *data, int64_t len) {
    if (len < 0) return -EINVAL;
    int rc = write_all_fd(2, data, len);
    if (rc < 0) return rc;
    return write_all_fd(2, "\n", 1);
}
int32_t thea_sys_eprint_raw(const char *data, int64_t len) {
    if (len < 0) return -EINVAL;
    return write_all_fd(2, data, len);
}
int32_t thea_sys_print_raw(const char *data, int64_t len) {
    if (len < 0) return -EINVAL;
    return write_all_fd(1, data, len);
}
void *thea_sys_read_stdin_line(void) {
    size_t cap = 256, len = 0;
    char *buf = malloc(cap);
    if (!buf) thea_sys_oom();
    for (;;) {
        char ch = 0;
        int n = _read(0, &ch, 1);
        if (n < 0) {
            if (errno == EINTR) continue;
            int e = errno;
            free(buf);
            return sys_buf_new(-e);
        }
        if (n == 0) {
            if (len == 0) {
                free(buf);
                return sys_buf_new(0);
            }
            break;
        }
        if (ch == '\n') {
            if (len > 0 && buf[len - 1] == '\r') len--;
            break;
        }
        if (len + 1 >= cap) {
            cap *= 2;
            char *next = realloc(buf, cap);
            if (!next) thea_sys_oom();
            buf = next;
        }
        buf[len++] = ch;
    }
    buf[len] = '\0';
    struct thea_sys_buf *res = sys_buf_new(1);
    res->data = buf;
    res->len = (int64_t)len;
    return res;
}
void *thea_sys_read_stdin_all(int64_t max_bytes) {
    if (max_bytes < 0) max_bytes = 64 * 1024 * 1024;
    size_t cap = 4096, len = 0;
    char *buf = malloc(cap);
    if (!buf) thea_sys_oom();
    for (;;) {
        if ((int64_t)len >= max_bytes) break;
        if (len + 4096 > cap) {
            cap *= 2;
            char *next = realloc(buf, cap);
            if (!next) thea_sys_oom();
            buf = next;
        }
        int64_t want64 = (int64_t)cap - (int64_t)len;
        if (want64 > max_bytes - (int64_t)len) want64 = max_bytes - (int64_t)len;
        unsigned int want = want64 > (int64_t)INT_MAX ? (unsigned int)INT_MAX : (unsigned int)want64;
        int n = _read(0, buf + len, want);
        if (n < 0) {
            if (errno == EINTR) continue;
            int e = errno;
            free(buf);
            return sys_buf_new(-e);
        }
        if (n == 0) break;
        len += (size_t)n;
    }
    struct thea_sys_buf *res = sys_buf_from_bytes(buf, (int64_t)len, 0);
    free(buf);
    return res;
}

void thea_sys_stdio_set_binary(void) {
    fflush(stdout);
    (void)_setmode(_fileno(stdin), _O_BINARY);
    (void)_setmode(_fileno(stdout), _O_BINARY);
}

int64_t thea_sys_stdio_write(int32_t fd, const char *data, int64_t len) {
    if (fd < 0 || len < 0 || (len > 0 && !data)) return -EINVAL;
    int64_t off = 0;
    while (off < len) {
        int64_t rem = len - off;
        unsigned int chunk = rem > (int64_t)INT_MAX ? (unsigned int)INT_MAX : (unsigned int)rem;
        int n = _write((int)fd, data + off, chunk);
        if (n < 0) {
            if (errno == EINTR) continue;
            return -errno;
        }
        if (n == 0) return -EIO;
        off += (int64_t)n;
    }
    return len;
}

void *thea_sys_stdio_read_exact(int64_t count) {
    if (count < 0 || count > 256 * 1024 * 1024) return sys_buf_new(-EINVAL);
    if (count == 0) return sys_buf_from_bytes("", 0, 0);
    char *buf = malloc((size_t)count + 1);
    if (!buf) thea_sys_oom();
    int64_t total = 0;
    while (total < count) {
        int64_t rem = count - total;
        unsigned int chunk = rem > (int64_t)INT_MAX ? (unsigned int)INT_MAX : (unsigned int)rem;
        int got = _read(0, buf + total, chunk);
        if (got < 0) {
            if (errno == EINTR) continue;
            int e = errno;
            free(buf);
            return sys_buf_new(-e);
        }
        if (got == 0) break;
        total += (int64_t)got;
    }
    buf[total] = '\0';
    struct thea_sys_buf *res = sys_buf_new(0);
    res->data = buf;
    res->len = total;
    return res;
}

void *thea_sys_stdio_read_line(void) {
    const size_t max_line = 16u * 1024u * 1024u;
    size_t cap = 256, len = 0;
    char *buf = malloc(cap);
    if (!buf) thea_sys_oom();
    int any = 0;
    for (;;) {
        char ch = 0;
        int got = _read(0, &ch, 1);
        if (got < 0) {
            if (errno == EINTR) continue;
            int e = errno;
            free(buf);
            return sys_buf_new(-e);
        }
        if (got == 0) break;
        any = 1;
        if (ch == '\n') break;
        if (len >= max_line) {
            free(buf);
            return sys_buf_new(-EOVERFLOW);
        }
        if (len + 2 > cap) {
            cap *= 2;
            char *next = realloc(buf, cap);
            if (!next) thea_sys_oom();
            buf = next;
        }
        buf[len++] = ch;
    }
    buf[len] = '\0';
    struct thea_sys_buf *res = sys_buf_new(any ? 1 : 0);
    res->data = buf;
    res->len = (int64_t)len;
    return res;
}

int64_t thea_sys_getpid(void) {
    return (int64_t)GetCurrentProcessId();
}

int32_t thea_sys_path_access(const char *path, int32_t mode) {
    if (!path || !path[0]) return -EINVAL;
    if (mode == 0) {
        return _access(path, 0) == 0 ? 0 : -errno;
    }
    if (mode == 1) {
        DWORD attr = GetFileAttributesA(path);
        if (attr == INVALID_FILE_ATTRIBUTES || (attr & FILE_ATTRIBUTE_DIRECTORY))
            return -ENOENT;
        return 0;
    }
    if (mode == 2) {
        return _access(path, 2) == 0 ? 0 : -errno;
    }
    return -EINVAL;
}

static wchar_t *win_utf8_to_wide(const char *s);
static char *win_wide_to_utf8(const wchar_t *w);

void *thea_sys_realpath(const char *path) {
    if (!path || !path[0]) return sys_buf_from_bytes("", 0, -EINVAL);
    wchar_t *wpath = win_utf8_to_wide(path);
    if (!wpath) return sys_buf_from_bytes("", 0, -EINVAL);
    HANDLE h = CreateFileW(
        wpath, 0, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        NULL, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, NULL);
    DWORD err = (h == INVALID_HANDLE_VALUE) ? GetLastError() : 0;
    free(wpath);
    if (h == INVALID_HANDLE_VALUE) {
        return sys_buf_from_bytes("", 0, -win_err_to_errno(err));
    }
    DWORD cap = 1024;
    wchar_t *wout = malloc((size_t)cap * sizeof(wchar_t));
    if (!wout) { CloseHandle(h); thea_sys_oom(); }
    DWORD n = 0;
    for (;;) {
        n = GetFinalPathNameByHandleW(h, wout, cap, FILE_NAME_NORMALIZED | VOLUME_NAME_DOS);
        if (n == 0) {
            err = GetLastError();
            free(wout);
            CloseHandle(h);
            return sys_buf_from_bytes("", 0, -win_err_to_errno(err));
        }
        if (n < cap) break;
        if (n >= (1u << 20)) {
            free(wout);
            CloseHandle(h);
            return sys_buf_from_bytes("", 0, -ENAMETOOLONG);
        }
        cap = n + 1u;
        wchar_t *next = realloc(wout, (size_t)cap * sizeof(wchar_t));
        if (!next) {
            free(wout);
            CloseHandle(h);
            thea_sys_oom();
        }
        wout = next;
    }
    CloseHandle(h);
    const wchar_t *src = wout;
    wchar_t *unc_buf = NULL;
    if (n >= 8 &&
        src[0] == L'\\' && src[1] == L'\\' && src[2] == L'?' && src[3] == L'\\' &&
        (src[4] == L'U' || src[4] == L'u') && (src[5] == L'N' || src[5] == L'n') &&
        (src[6] == L'C' || src[6] == L'c') && src[7] == L'\\') {
        size_t rest_len = (size_t)n - 8u;
        unc_buf = malloc((rest_len + 3u) * sizeof(wchar_t));
        if (!unc_buf) { free(wout); thea_sys_oom(); }
        unc_buf[0] = L'\\';
        unc_buf[1] = L'\\';
        memcpy(unc_buf + 2, src + 8, (rest_len + 1u) * sizeof(wchar_t));
        src = unc_buf;
    } else if (n >= 4 && src[0] == L'\\' && src[1] == L'\\' && src[2] == L'?' && src[3] == L'\\') {
        src += 4;
    }
    char *utf8 = win_wide_to_utf8(src);
    free(unc_buf);
    free(wout);
    if (!utf8) return sys_buf_from_bytes("", 0, -EIO);
    struct thea_sys_buf *res = sys_buf_from_bytes(utf8, (int64_t)strlen(utf8), 0);
    free(utf8);
    return res;
}

void *thea_sys_self_exe(void) {
    DWORD cap = 1024;
    wchar_t *wbuf = malloc((size_t)cap * sizeof(wchar_t));
    if (!wbuf) thea_sys_oom();
    for (;;) {
        SetLastError(ERROR_SUCCESS);
        DWORD n = GetModuleFileNameW(NULL, wbuf, cap);
        DWORD err = GetLastError();
        if (n == 0) {
            free(wbuf);
            return sys_buf_new(-win_err_to_errno(err));
        }
        if (n < cap && err != ERROR_INSUFFICIENT_BUFFER) {
            wbuf[n] = L'\0';
            char *utf8 = win_wide_to_utf8(wbuf);
            free(wbuf);
            if (!utf8) return sys_buf_new(-EIO);
            struct thea_sys_buf *res = sys_buf_from_bytes(utf8, (int64_t)strlen(utf8), 0);
            free(utf8);
            return res;
        }
        if (cap >= (1u << 20)) {
            free(wbuf);
            return sys_buf_new(-ENAMETOOLONG);
        }
        cap *= 2;
        wchar_t *next = realloc(wbuf, (size_t)cap * sizeof(wchar_t));
        if (!next) {
            free(wbuf);
            thea_sys_oom();
        }
        wbuf = next;
    }
}

int32_t thea_sys_stdio_redirect_stdout_to_stderr(void) {
    fflush(stdout);
    int saved = _dup(1);
    if (saved < 0) return -errno;
    intptr_t osfh = _get_osfhandle(saved);
    if (osfh != -1) {
        (void)SetHandleInformation((HANDLE)osfh, HANDLE_FLAG_INHERIT, 0);
    }
    if (_dup2(2, 1) < 0) {
        int e = errno;
        _close(saved);
        return -e;
    }
    return (int32_t)saved;
}

int32_t thea_sys_stdio_restore_stdout(int32_t saved_fd) {
    if (saved_fd < 0) return -EINVAL;
    if (saved_fd == 1) return 0;
    fflush(stdout);
    int e = 0;
    if (_dup2((int)saved_fd, 1) < 0) e = errno;
    if (_close((int)saved_fd) < 0 && !e) e = errno;
    return e ? -e : 0;
}

/* ============================================================================
 * Filesystem & Streaming File Handles (Windows)
 * ============================================================================ */
static int64_t win_filetime_to_unix_ns(FILETIME ft) {
    uint64_t ticks = ((uint64_t)ft.dwHighDateTime << 32) | (uint64_t)ft.dwLowDateTime;
    const uint64_t epoch_diff = 116444736000000000ULL;
    if (ticks < epoch_diff) return 0;
    return (int64_t)((ticks - epoch_diff) * 100ULL);
}

int32_t thea_sys_fs_exists(const char *path) {
    if (!path || !path[0]) return 0;
    return GetFileAttributesA(path) != INVALID_FILE_ATTRIBUTES ? 1 : 0;
}
static wchar_t *win_utf8_to_wide(const char *s) {
    if (!s) return NULL;
    int needed = MultiByteToWideChar(CP_UTF8, 0, s, -1, NULL, 0);
    if (needed <= 0) return NULL;
    wchar_t *w = malloc((size_t)needed * sizeof(wchar_t));
    if (!w) thea_sys_oom();
    if (MultiByteToWideChar(CP_UTF8, 0, s, -1, w, needed) <= 0) {
        free(w);
        return NULL;
    }
    return w;
}

static char *win_wide_to_utf8(const wchar_t *w) {
    if (!w) return NULL;
    int needed = WideCharToMultiByte(CP_UTF8, 0, w, -1, NULL, 0, NULL, NULL);
    if (needed <= 0) return NULL;
    char *s = malloc((size_t)needed);
    if (!s) thea_sys_oom();
    if (WideCharToMultiByte(CP_UTF8, 0, w, -1, s, needed, NULL, NULL) <= 0) {
        free(s);
        return NULL;
    }
    return s;
}

static int thea_valid_temp_prefix(const char *prefix) {
    if (!prefix || !prefix[0]) return 1;
    size_t len = strlen(prefix);
    if (len > 128) return 0;
    if (strcmp(prefix, ".") == 0 || strstr(prefix, "..") != NULL) return 0;
    for (size_t i = 0; i < len; ++i) {
        unsigned char c = (unsigned char)prefix[i];
        if (c == '/' || c == '\\' || c == ':' || c == '<' || c == '>' ||
            c == '"' || c == '|' || c == '?' || c == '*' || c < 32 || c == 127) return 0;
    }
    return 1;
}

void *thea_sys_fs_stat(const char *path) {
    if (!path || !path[0]) return sys_buf_new(-EINVAL);
    WIN32_FILE_ATTRIBUTE_DATA fad;
    if (!GetFileAttributesExA(path, GetFileExInfoStandard, &fad))
        return sys_buf_new(-win_err_to_errno(GetLastError()));
    struct thea_sys_buf *b = sys_buf_new(0);
    int is_dir = (fad.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) != 0;
    b->code = is_dir ? 2 : 1;
    b->len = ((int64_t)fad.nFileSizeHigh << 32) | (int64_t)fad.nFileSizeLow;
    b->extra_len = win_filetime_to_unix_ns(fad.ftLastWriteTime);
    b->sig = is_dir ? 0755 : ((fad.dwFileAttributes & FILE_ATTRIBUTE_READONLY) ? 0444 : 0644);
    return b;
}

void *thea_sys_lstat(const char *path) {
    if (!path || !path[0]) return sys_buf_new(-EINVAL);
    wchar_t *wpath = win_utf8_to_wide(path);
    if (!wpath) return sys_buf_new(-EINVAL);
    WIN32_FILE_ATTRIBUTE_DATA fad;
    BOOL ok = GetFileAttributesExW(wpath, GetFileExInfoStandard, &fad);
    DWORD err = ok ? 0 : GetLastError();
    free(wpath);
    if (!ok) return sys_buf_new(-win_err_to_errno(err));
    struct thea_sys_buf *b = sys_buf_new(0);
    int is_reparse = (fad.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0;
    int is_dir = (fad.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) != 0;
    b->code = is_reparse ? 4 : (is_dir ? 2 : 1);
    b->len = ((int64_t)fad.nFileSizeHigh << 32) | (int64_t)fad.nFileSizeLow;
    b->extra_len = win_filetime_to_unix_ns(fad.ftLastWriteTime);
    b->sig = is_dir ? 0755 : ((fad.dwFileAttributes & FILE_ATTRIBUTE_READONLY) ? 0444 : 0644);
    return b;
}

void *thea_sys_mkdtemp(const char *prefix) {
    if (!thea_valid_temp_prefix(prefix)) return sys_buf_new(-EINVAL);
    const char *pref = (prefix && prefix[0]) ? prefix : "thea-";
    wchar_t *wpref = win_utf8_to_wide(pref);
    if (!wpref) return sys_buf_new(-EINVAL);
    wchar_t wtmp[MAX_PATH + 2];
    DWORD tn = GetTempPathW((DWORD)(sizeof(wtmp) / sizeof(wtmp[0])), wtmp);
    if (tn == 0 || tn >= (DWORD)(sizeof(wtmp) / sizeof(wtmp[0]))) {
        free(wpref);
        return sys_buf_new(-EIO);
    }
    while (tn > 1 && (wtmp[tn - 1] == L'\\' || wtmp[tn - 1] == L'/')) {
        if (tn == 3 && wtmp[1] == L':') break;
        wtmp[--tn] = L'\0';
    }
    size_t wpref_len = wcslen(wpref);
    size_t full_cap = (size_t)tn + 1 + wpref_len + 24;
    wchar_t *wfull = malloc(full_cap * sizeof(wchar_t));
    if (!wfull) { free(wpref); thea_sys_oom(); }
    int last_err = EEXIST;
    for (int attempt = 0; attempt < 64; ++attempt) {
        uint64_t nonce = 0;
        if (BCryptGenRandom(NULL, (PUCHAR)&nonce, (ULONG)sizeof(nonce), BCRYPT_USE_SYSTEM_PREFERRED_RNG) != 0) {
            last_err = EIO;
            break;
        }
        wchar_t hex[17];
        static const wchar_t digits[] = L"0123456789abcdef";
        for (int k = 15; k >= 0; --k) {
            hex[k] = digits[nonce & 0xFu];
            nonce >>= 4;
        }
        hex[16] = L'\0';
        size_t pos = 0;
        memcpy(wfull + pos, wtmp, (size_t)tn * sizeof(wchar_t));
        pos += (size_t)tn;
        if (pos > 0 && wfull[pos - 1] != L'\\' && wfull[pos - 1] != L'/') wfull[pos++] = L'\\';
        memcpy(wfull + pos, wpref, wpref_len * sizeof(wchar_t));
        pos += wpref_len;
        memcpy(wfull + pos, hex, 17 * sizeof(wchar_t));
        if (CreateDirectoryW(wfull, NULL)) {
            char *utf8 = win_wide_to_utf8(wfull);
            free(wfull);
            free(wpref);
            if (!utf8) return sys_buf_new(-EIO);
            struct thea_sys_buf *res = sys_buf_from_bytes(utf8, (int64_t)strlen(utf8), 0);
            free(utf8);
            return res;
        }
        DWORD err = GetLastError();
        if (err == ERROR_ALREADY_EXISTS) {
            last_err = EEXIST;
            continue;
        }
        last_err = win_err_to_errno(err);
        break;
    }
    free(wfull);
    free(wpref);
    return sys_buf_new(-last_err);
}
int32_t thea_sys_fs_mkdir(const char *path, int32_t recursive) {
    if (!path || !path[0]) return -EINVAL;
    if (!recursive) {
        if (CreateDirectoryA(path, NULL)) return 0;
        return -win_err_to_errno(GetLastError());
    }
    size_t len = strlen(path);
    char *tmp = malloc(len + 1);
    if (!tmp) thea_sys_oom();
    memcpy(tmp, path, len + 1);
    while (len > 1 && (tmp[len - 1] == '/' || tmp[len - 1] == '\\')) {
        if (len == 3 && tmp[1] == ':') break;
        tmp[--len] = '\0';
    }
    size_t start = 1;
    if (len >= 2 && tmp[1] == ':') start = 3;
    for (size_t i = start; i < len; ++i) {
        if (tmp[i] == '/' || tmp[i] == '\\') {
            char saved = tmp[i];
            tmp[i] = '\0';
            if (!CreateDirectoryA(tmp, NULL)) {
                DWORD err = GetLastError();
                if (err != ERROR_ALREADY_EXISTS) {
                    free(tmp);
                    return -win_err_to_errno(err);
                }
            }
            tmp[i] = saved;
        }
    }
    int rc = 0;
    if (!CreateDirectoryA(tmp, NULL)) {
        DWORD err = GetLastError();
        if (err != ERROR_ALREADY_EXISTS) rc = -win_err_to_errno(err);
    }
    free(tmp);
    return rc;
}
int32_t thea_sys_fs_remove(const char *path) {
    if (!path || !path[0]) return -EINVAL;
    DWORD attr = GetFileAttributesA(path);
    if (attr == INVALID_FILE_ATTRIBUTES) return -win_err_to_errno(GetLastError());
    if (attr & FILE_ATTRIBUTE_DIRECTORY) {
        if (attr & FILE_ATTRIBUTE_READONLY) SetFileAttributesA(path, attr & ~(DWORD)FILE_ATTRIBUTE_READONLY);
        return RemoveDirectoryA(path) ? 0 : -win_err_to_errno(GetLastError());
    }
    if (attr & FILE_ATTRIBUTE_READONLY) SetFileAttributesA(path, attr & ~(DWORD)FILE_ATTRIBUTE_READONLY);
    return DeleteFileA(path) ? 0 : -win_err_to_errno(GetLastError());
}
static int win_remove_all_rec(const char *path) {
    DWORD attr = GetFileAttributesA(path);
    if (attr == INVALID_FILE_ATTRIBUTES) return -win_err_to_errno(GetLastError());
    if (!(attr & FILE_ATTRIBUTE_DIRECTORY)) {
        if (attr & FILE_ATTRIBUTE_READONLY) SetFileAttributesA(path, attr & ~FILE_ATTRIBUTE_READONLY);
        return DeleteFileA(path) ? 0 : -win_err_to_errno(GetLastError());
    }
    if (attr & FILE_ATTRIBUTE_REPARSE_POINT) {
        return RemoveDirectoryA(path) ? 0 : -win_err_to_errno(GetLastError());
    }
    size_t plen = strlen(path);
    char *pattern = malloc(plen + 3);
    if (!pattern) thea_sys_oom();
    memcpy(pattern, path, plen);
    if (plen > 0 && path[plen - 1] != '/' && path[plen - 1] != '\\') {
        pattern[plen] = '\\';
        pattern[plen + 1] = '*';
        pattern[plen + 2] = '\0';
    } else {
        pattern[plen] = '*';
        pattern[plen + 1] = '\0';
    }
    WIN32_FIND_DATAA fd;
    HANDLE h = FindFirstFileA(pattern, &fd);
    free(pattern);
    int rc = 0;
    if (h != INVALID_HANDLE_VALUE) {
        do {
            if (strcmp(fd.cFileName, ".") == 0 || strcmp(fd.cFileName, "..") == 0) continue;
            size_t nlen = strlen(fd.cFileName);
            char *child = malloc(plen + nlen + 2);
            if (!child) thea_sys_oom();
            memcpy(child, path, plen);
            size_t off = plen;
            if (off > 0 && child[off - 1] != '/' && child[off - 1] != '\\') child[off++] = '\\';
            memcpy(child + off, fd.cFileName, nlen + 1);
            rc = win_remove_all_rec(child);
            free(child);
            if (rc != 0) break;
        } while (FindNextFileA(h, &fd));
        FindClose(h);
    }
    if (rc != 0) return rc;
    if (attr & FILE_ATTRIBUTE_READONLY) SetFileAttributesA(path, attr & ~(DWORD)FILE_ATTRIBUTE_READONLY);
    return RemoveDirectoryA(path) ? 0 : -win_err_to_errno(GetLastError());
}
int32_t thea_sys_fs_remove_all(const char *path) {
    if (!path || !path[0]) return -EINVAL;
    return win_remove_all_rec(path);
}
int32_t thea_sys_fs_rename(const char *old_path, const char *new_path) {
    if (!old_path || !new_path) return -EINVAL;
    return MoveFileExA(old_path, new_path, MOVEFILE_REPLACE_EXISTING) ? 0 : -win_err_to_errno(GetLastError());
}
#ifndef SYMBOLIC_LINK_FLAG_DIRECTORY
#define SYMBOLIC_LINK_FLAG_DIRECTORY 0x1u
#endif
#ifndef SYMBOLIC_LINK_FLAG_ALLOW_UNPRIVILEGED_CREATE
#define SYMBOLIC_LINK_FLAG_ALLOW_UNPRIVILEGED_CREATE 0x2u
#endif
int32_t thea_sys_fs_symlink(const char *target, const char *link_path, int32_t is_dir) {
    if (!target || !target[0] || !link_path || !link_path[0]) return -EINVAL;
    wchar_t *wtarget = win_utf8_to_wide(target);
    wchar_t *wlink = win_utf8_to_wide(link_path);
    if (!wtarget || !wlink) {
        free(wtarget);
        free(wlink);
        return -EINVAL;
    }
    DWORD flags = (is_dir ? (DWORD)SYMBOLIC_LINK_FLAG_DIRECTORY : 0u) |
                  (DWORD)SYMBOLIC_LINK_FLAG_ALLOW_UNPRIVILEGED_CREATE;
    BOOL ok = CreateSymbolicLinkW(wlink, wtarget, flags);
    DWORD err = ok ? 0 : GetLastError();
    if (!ok && err == ERROR_INVALID_PARAMETER) {
        DWORD fallback = is_dir ? (DWORD)SYMBOLIC_LINK_FLAG_DIRECTORY : 0u;
        ok = CreateSymbolicLinkW(wlink, wtarget, fallback);
        err = ok ? 0 : GetLastError();
    }
    free(wtarget);
    free(wlink);
    return ok ? 0 : -win_err_to_errno(err);
}
#ifndef IO_REPARSE_TAG_SYMLINK
#define IO_REPARSE_TAG_SYMLINK 0xA000000CUL
#endif
#ifndef IO_REPARSE_TAG_MOUNT_POINT
#define IO_REPARSE_TAG_MOUNT_POINT 0xA0000003UL
#endif
typedef struct {
    DWORD ReparseTag;
    WORD ReparseDataLength;
    WORD Reserved;
    union {
        struct {
            WORD SubstituteNameOffset;
            WORD SubstituteNameLength;
            WORD PrintNameOffset;
            WORD PrintNameLength;
            ULONG Flags;
            WCHAR PathBuffer[1];
        } SymbolicLinkReparseBuffer;
        struct {
            WORD SubstituteNameOffset;
            WORD SubstituteNameLength;
            WORD PrintNameOffset;
            WORD PrintNameLength;
            WCHAR PathBuffer[1];
        } MountPointReparseBuffer;
        struct {
            BYTE DataBuffer[1];
        } GenericReparseBuffer;
    } u;
} THEA_REPARSE_DATA_BUFFER;
void *thea_sys_fs_readlink(const char *path) {
    if (!path || !path[0]) return sys_buf_new(-EINVAL);
    wchar_t *wpath = win_utf8_to_wide(path);
    if (!wpath) return sys_buf_new(-EINVAL);
    HANDLE h = CreateFileW(
        wpath, 0, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        NULL, OPEN_EXISTING,
        FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS, NULL);
    DWORD err = (h == INVALID_HANDLE_VALUE) ? GetLastError() : 0;
    free(wpath);
    if (h == INVALID_HANDLE_VALUE) return sys_buf_new(-win_err_to_errno(err));

    const DWORD buf_sz = 16384u;
    void *raw = malloc((size_t)buf_sz);
    if (!raw) { CloseHandle(h); thea_sys_oom(); }
    DWORD returned = 0;
    BOOL ok = DeviceIoControl(h, FSCTL_GET_REPARSE_POINT, NULL, 0, raw, buf_sz, &returned, NULL);
    err = ok ? 0 : GetLastError();
    CloseHandle(h);
    if (!ok) {
        free(raw);
        return sys_buf_new(-win_err_to_errno(err));
    }
    if ((size_t)returned < offsetof(THEA_REPARSE_DATA_BUFFER, u)) {
        free(raw);
        return sys_buf_new(-EINVAL);
    }
    const unsigned char *raw_bytes = (const unsigned char *)raw;
    const THEA_REPARSE_DATA_BUFFER *rdb = (const THEA_REPARSE_DATA_BUFFER *)raw;
    size_t reparse_end = offsetof(THEA_REPARSE_DATA_BUFFER, u) + (size_t)rdb->ReparseDataLength;
    if (reparse_end > (size_t)returned) {
        free(raw);
        return sys_buf_new(-EINVAL);
    }
    const unsigned char *pbuf = NULL;
    size_t name_off = 0, name_len = 0;
    int strip_nt_prefix = 0;
    if (rdb->ReparseTag == IO_REPARSE_TAG_SYMLINK) {
        size_t hdr_sz = offsetof(THEA_REPARSE_DATA_BUFFER, u.SymbolicLinkReparseBuffer.PathBuffer);
        if (reparse_end < hdr_sz) { free(raw); return sys_buf_new(-EINVAL); }
        pbuf = raw_bytes + hdr_sz;
        if (rdb->u.SymbolicLinkReparseBuffer.PrintNameLength > 0) {
            name_off = rdb->u.SymbolicLinkReparseBuffer.PrintNameOffset;
            name_len = rdb->u.SymbolicLinkReparseBuffer.PrintNameLength;
        } else {
            name_off = rdb->u.SymbolicLinkReparseBuffer.SubstituteNameOffset;
            name_len = rdb->u.SymbolicLinkReparseBuffer.SubstituteNameLength;
            strip_nt_prefix = 1;
        }
        if (hdr_sz + name_off + name_len > reparse_end || (name_len & 1u) != 0) {
            free(raw);
            return sys_buf_new(-EINVAL);
        }
    } else if (rdb->ReparseTag == IO_REPARSE_TAG_MOUNT_POINT) {
        size_t hdr_sz = offsetof(THEA_REPARSE_DATA_BUFFER, u.MountPointReparseBuffer.PathBuffer);
        if (reparse_end < hdr_sz) { free(raw); return sys_buf_new(-EINVAL); }
        pbuf = raw_bytes + hdr_sz;
        if (rdb->u.MountPointReparseBuffer.PrintNameLength > 0) {
            name_off = rdb->u.MountPointReparseBuffer.PrintNameOffset;
            name_len = rdb->u.MountPointReparseBuffer.PrintNameLength;
        } else {
            name_off = rdb->u.MountPointReparseBuffer.SubstituteNameOffset;
            name_len = rdb->u.MountPointReparseBuffer.SubstituteNameLength;
            strip_nt_prefix = 1;
        }
        if (hdr_sz + name_off + name_len > reparse_end || (name_len & 1u) != 0) {
            free(raw);
            return sys_buf_new(-EINVAL);
        }
    } else {
        free(raw);
        return sys_buf_new(-EINVAL);
    }
    size_t wchars = name_len / sizeof(wchar_t);
    wchar_t *wtarget = malloc((wchars + 1u) * sizeof(wchar_t));
    if (!wtarget) { free(raw); thea_sys_oom(); }
    if (name_len > 0) memcpy(wtarget, pbuf + name_off, name_len);
    wtarget[wchars] = L'\0';
    free(raw);
    const wchar_t *src = wtarget;
    wchar_t *unc_buf = NULL;
    if (strip_nt_prefix && wchars >= 8 &&
        src[0] == L'\\' && src[1] == L'?' && src[2] == L'?' && src[3] == L'\\' &&
        (src[4] == L'U' || src[4] == L'u') && (src[5] == L'N' || src[5] == L'n') &&
        (src[6] == L'C' || src[6] == L'c') && src[7] == L'\\') {
        size_t rest_len = wchars - 8u;
        unc_buf = malloc((rest_len + 3u) * sizeof(wchar_t));
        if (!unc_buf) { free(wtarget); thea_sys_oom(); }
        unc_buf[0] = L'\\';
        unc_buf[1] = L'\\';
        memcpy(unc_buf + 2, src + 8, (rest_len + 1u) * sizeof(wchar_t));
        src = unc_buf;
    } else if (strip_nt_prefix && wchars >= 4 &&
        src[0] == L'\\' && src[1] == L'?' && src[2] == L'?' && src[3] == L'\\') {
        src += 4;
    }
    char *utf8 = win_wide_to_utf8(src);
    free(unc_buf);
    free(wtarget);
    if (!utf8) return sys_buf_new(-EIO);
    struct thea_sys_buf *res = sys_buf_from_bytes(utf8, (int64_t)strlen(utf8), 0);
    free(utf8);
    return res;
}
int32_t thea_sys_fs_samefile(const char *a, const char *b) {
    if (!a || !a[0] || !b || !b[0]) return -EINVAL;
    wchar_t *wa = win_utf8_to_wide(a);
    wchar_t *wb = win_utf8_to_wide(b);
    if (!wa || !wb) {
        free(wa);
        free(wb);
        return -EINVAL;
    }
    HANDLE ha = CreateFileW(
        wa, 0, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        NULL, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, NULL);
    free(wa);
    if (ha == INVALID_HANDLE_VALUE) {
        free(wb);
        return 0;
    }
    HANDLE hb = CreateFileW(
        wb, 0, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        NULL, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, NULL);
    free(wb);
    if (hb == INVALID_HANDLE_VALUE) {
        CloseHandle(ha);
        return 0;
    }
    BY_HANDLE_FILE_INFORMATION ia, ib;
    BOOL oka = GetFileInformationByHandle(ha, &ia);
    BOOL okb = GetFileInformationByHandle(hb, &ib);
    CloseHandle(ha);
    CloseHandle(hb);
    if (!oka || !okb) return 0;
    return (ia.dwVolumeSerialNumber == ib.dwVolumeSerialNumber &&
            ia.nFileIndexHigh == ib.nFileIndexHigh &&
            ia.nFileIndexLow == ib.nFileIndexLow) ? 1 : 0;
}
int32_t thea_sys_fs_make_writable(const char *path) {
    if (!path || !path[0]) return -EINVAL;
    wchar_t *wpath = win_utf8_to_wide(path);
    if (!wpath) return -EINVAL;
    DWORD attrs = GetFileAttributesW(wpath);
    if (attrs == INVALID_FILE_ATTRIBUTES) {
        DWORD err = GetLastError();
        free(wpath);
        return -win_err_to_errno(err);
    }
    int rc = 0;
    if (attrs & FILE_ATTRIBUTE_READONLY) {
        if (!SetFileAttributesW(wpath, attrs & ~(DWORD)FILE_ATTRIBUTE_READONLY))
            rc = -win_err_to_errno(GetLastError());
    }
    free(wpath);
    return rc;
}
int32_t thea_sys_fs_chmod_exec(const char *path) {
    if (!path || !path[0]) return -EINVAL;
    wchar_t *wpath = win_utf8_to_wide(path);
    if (!wpath) return -EINVAL;
    DWORD attrs = GetFileAttributesW(wpath);
    DWORD err = (attrs == INVALID_FILE_ATTRIBUTES) ? GetLastError() : 0;
    free(wpath);
    return (attrs == INVALID_FILE_ATTRIBUTES) ? -win_err_to_errno(err) : 0;
}
void *thea_sys_fs_list_dir(const char *path) {
    if (!path || !path[0]) return sys_buf_new(-EINVAL);
    DWORD attr = GetFileAttributesA(path);
    if (attr == INVALID_FILE_ATTRIBUTES) return sys_buf_new(-win_err_to_errno(GetLastError()));
    if (!(attr & FILE_ATTRIBUTE_DIRECTORY)) return sys_buf_new(-ENOTDIR);
    size_t plen = strlen(path);
    char *pattern = malloc(plen + 3);
    if (!pattern) thea_sys_oom();
    memcpy(pattern, path, plen);
    if (plen > 0 && path[plen - 1] != '/' && path[plen - 1] != '\\') {
        pattern[plen] = '\\';
        pattern[plen + 1] = '*';
        pattern[plen + 2] = '\0';
    } else {
        pattern[plen] = '*';
        pattern[plen + 1] = '\0';
    }
    WIN32_FIND_DATAA fd;
    HANDLE h = FindFirstFileA(pattern, &fd);
    free(pattern);
    if (h == INVALID_HANDLE_VALUE) {
        DWORD err = GetLastError();
        if (err == ERROR_FILE_NOT_FOUND) return sys_buf_from_bytes("", 0, 0);
        return sys_buf_new(-win_err_to_errno(err));
    }
    size_t cap = 512, len = 0;
    char *buf = malloc(cap);
    if (!buf) thea_sys_oom();
    do {
        if (strcmp(fd.cFileName, ".") == 0 || strcmp(fd.cFileName, "..") == 0) continue;
        size_t nlen = strlen(fd.cFileName);
        while (len + nlen + 2 > cap) {
            cap *= 2;
            char *next = realloc(buf, cap);
            if (!next) thea_sys_oom();
            buf = next;
        }
        memcpy(buf + len, fd.cFileName, nlen);
        len += nlen;
        buf[len++] = '\0';
    } while (FindNextFileA(h, &fd));
    FindClose(h);
    struct thea_sys_buf *res = sys_buf_from_bytes(buf, (int64_t)len, 0);
    free(buf);
    return res;
}
void *thea_sys_fs_cwd(void) {
    DWORD needed = GetCurrentDirectoryA(0, NULL);
    if (needed == 0) return sys_buf_new(-win_err_to_errno(GetLastError()));
    char *buf = malloc((size_t)needed + 1);
    if (!buf) thea_sys_oom();
    DWORD got = GetCurrentDirectoryA(needed + 1, buf);
    if (got == 0 || got > needed) {
        DWORD err = GetLastError();
        free(buf);
        return sys_buf_new(-win_err_to_errno(err));
    }
    struct thea_sys_buf *res = sys_buf_from_bytes(buf, (int64_t)got, 0);
    free(buf);
    return res;
}
int32_t thea_sys_fs_chdir(const char *path) {
    if (!path || !path[0]) return -EINVAL;
    return SetCurrentDirectoryA(path) ? 0 : -win_err_to_errno(GetLastError());
}
void *thea_sys_fs_temp_dir(void) {
    char buf[MAX_PATH + 2];
    DWORD n = GetTempPathA((DWORD)sizeof(buf), buf);
    if (n == 0 || n >= sizeof(buf)) {
        const char *fallback = ".";
        return sys_buf_from_bytes(fallback, 1, 0);
    }
    size_t len = (size_t)n;
    while (len > 1 && (buf[len - 1] == '\\' || buf[len - 1] == '/')) {
        if (len == 3 && buf[1] == ':') break;
        len--;
    }
    return sys_buf_from_bytes(buf, (int64_t)len, 0);
}

/* Streaming file descriptors (Windows) */
int64_t thea_sys_file_open(const char *path, int32_t mode) {
    if (!path) return -EINVAL;
    int flags = _O_RDONLY | _O_BINARY;
    if (mode == 1) flags = _O_WRONLY | _O_CREAT | _O_TRUNC | _O_BINARY;
    else if (mode == 2) flags = _O_WRONLY | _O_CREAT | _O_APPEND | _O_BINARY;
    else if (mode == 3) flags = _O_RDWR | _O_CREAT | _O_BINARY;
    else if (mode == 4) flags = _O_RDONLY | _O_BINARY;
    int fd = _open(path, flags, _S_IREAD | _S_IWRITE);
    if (fd < 0) return -errno;
    return (int64_t)fd;
}
int64_t thea_sys_file_size(int64_t fd) {
    if (fd < 0 || fd > INT32_MAX) return -EINVAL;
    struct _stat64 st;
    if (_fstati64((int)fd, &st) != 0) return -errno;
    if ((st.st_mode & _S_IFREG) == 0) return -ESPIPE;
    return st.st_size < 0 ? -EOVERFLOW : (int64_t)st.st_size;
}
static void *sys_file_read_part(int64_t fd, int64_t offset, int64_t count, int positional) {
    if (fd < 0 || fd > INT32_MAX || offset < 0 || count < 0) return sys_buf_new(-EINVAL);
    if (positional) {
        if (count > 64 * 1024 * 1024) return sys_buf_new(-EFBIG);
        int64_t size = thea_sys_file_size(fd);
        if (size < 0) return sys_buf_new((int32_t)size);
        if (offset >= size) count = 0;
        else if (count > size - offset) count = size - offset;
    }
    struct thea_sys_buf *out = sys_buf_new(0);
    if (!count) return out;
    out->data = malloc((size_t)count + 1);
    if (!out->data) { out->status = -ENOMEM; return out; }
    if (positional) {
        intptr_t osf = _get_osfhandle((int)fd);
        if (osf == -1) { out->status = -EBADF; out->len = 0; out->data[0] = '\0'; return out; }
        HANDLE h = (HANDLE)osf;
        LARGE_INTEGER zero = {0}, saved = {0}, target;
        if (!SetFilePointerEx(h, zero, &saved, FILE_CURRENT)) {
            out->status = -win_err_to_errno(GetLastError());
            out->len = 0; out->data[0] = '\0';
            return out;
        }
        target.QuadPart = offset;
        if (!SetFilePointerEx(h, target, NULL, FILE_BEGIN)) {
            out->status = -win_err_to_errno(GetLastError());
            out->len = 0; out->data[0] = '\0';
            return out;
        }
        while (out->len < count) {
            int64_t rem = count - out->len;
            DWORD want = rem > (int64_t)INT_MAX ? (DWORD)INT_MAX : (DWORD)rem;
            DWORD got = 0;
            if (!ReadFile(h, out->data + out->len, want, &got, NULL)) {
                out->status = -win_err_to_errno(GetLastError());
                out->len = 0;
                break;
            }
            if (got == 0) {
                out->status = -EIO;
                out->len = 0;
                break;
            }
            out->len += (int64_t)got;
        }
        (void)SetFilePointerEx(h, saved, NULL, FILE_BEGIN);
    } else {
        int64_t rem = count;
        unsigned int want = rem > (int64_t)INT_MAX ? (unsigned int)INT_MAX : (unsigned int)rem;
        int n = _read((int)fd, out->data, want);
        if (n < 0) {
            out->status = -errno;
            out->len = 0;
        } else {
            out->len = (int64_t)n;
        }
    }
    out->data[out->len] = '\0';
    return out;
}
void *thea_sys_file_read(int64_t fd, int64_t max_bytes) {
    return sys_file_read_part(fd, 0, max_bytes, 0);
}
void *thea_sys_file_read_at(int64_t fd, int64_t offset, int64_t max_bytes) {
    return sys_file_read_part(fd, offset, max_bytes, 1);
}
int64_t thea_sys_file_write(int64_t fd, const char *data, int64_t len) {
    if (fd < 0 || len < 0) return -EINVAL;
    int rc = write_all_fd((int)fd, data, len);
    return rc < 0 ? (int64_t)rc : len;
}
int64_t thea_sys_file_write_atomic(const char *path, const char *data, int64_t len) {
    if (!path || !*path || len < 0 || (len && !data)) return -EINVAL;
    const char *slash = NULL;
    for (const char *p = path; *p; ++p) {
        if (*p == '/' || *p == '\\') slash = p;
    }
    const char *name = slash ? slash + 1 : path;
    if (!*name || !strcmp(name, ".") || !strcmp(name, "..")) return -EINVAL;
    DWORD existing = GetFileAttributesA(path);
    if (existing != INVALID_FILE_ATTRIBUTES && (existing & FILE_ATTRIBUTE_DIRECTORY))
        return -EISDIR;
    size_t dir_len = slash ? (size_t)(name - path) : 0;
    char *tmp_path = malloc(dir_len + 40);
    if (!tmp_path) return -ENOMEM;
    if (dir_len) memcpy(tmp_path, path, dir_len);
    HANDLE fh = INVALID_HANDLE_VALUE;
    int error = 0;
    for (int attempt = 0; attempt < 16; ++attempt) {
        uint64_t nonce = 0;
        if (BCryptGenRandom(NULL, (PUCHAR)&nonce, (ULONG)sizeof(nonce), BCRYPT_USE_SYSTEM_PREFERRED_RNG) != 0) {
            nonce = ((uint64_t)GetTickCount64() << 32) ^ (uint64_t)GetCurrentProcessId() ^ (uint64_t)attempt;
        }
        snprintf(tmp_path + dir_len, 40, ".thea-%016llx", (unsigned long long)nonce);
        if (!strcmp(tmp_path + dir_len, name)) continue;
        fh = CreateFileA(tmp_path, GENERIC_WRITE, 0, NULL, CREATE_NEW, FILE_ATTRIBUTE_NORMAL, NULL);
        if (fh != INVALID_HANDLE_VALUE) break;
        DWORD err = GetLastError();
        if (err != ERROR_FILE_EXISTS && err != ERROR_ALREADY_EXISTS) {
            error = win_err_to_errno(err);
            break;
        }
    }
    if (fh == INVALID_HANDLE_VALUE) {
        free(tmp_path);
        return error ? -error : -EEXIST;
    }
    int64_t off = 0;
    while (off < len) {
        int64_t rem = len - off;
        DWORD want = rem > (int64_t)INT_MAX ? (DWORD)INT_MAX : (DWORD)rem;
        DWORD written = 0;
        if (!WriteFile(fh, data + off, want, &written, NULL)) {
            error = win_err_to_errno(GetLastError());
            break;
        }
        if (written == 0) { error = EIO; break; }
        off += (int64_t)written;
    }
    if (!error && !FlushFileBuffers(fh)) error = win_err_to_errno(GetLastError());
    if (!CloseHandle(fh) && !error) error = win_err_to_errno(GetLastError());
    if (!error && !MoveFileExA(tmp_path, path, MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH))
        error = win_err_to_errno(GetLastError());
    if (error) DeleteFileA(tmp_path);
    free(tmp_path);
    return error ? -error : len;
}
int64_t thea_sys_file_seek(int64_t fd, int64_t offset, int32_t whence) {
    if (fd < 0) return -EINVAL;
    int w = whence == 1 ? SEEK_CUR : (whence == 2 ? SEEK_END : SEEK_SET);
    int64_t pos = _lseeki64((int)fd, offset, w);
    if (pos < 0) return -errno;
    return pos;
}
int32_t thea_sys_file_flush(int64_t fd) {
    if (fd < 0) return -EINVAL;
    return _commit((int)fd) == 0 ? 0 : -errno;
}
int32_t thea_sys_file_close(int64_t fd) {
    if (fd < 0) return -EINVAL;
    return _close((int)fd) == 0 ? 0 : -errno;
}

/* ============================================================================
 * Environment (Windows)
 * ============================================================================ */
void *thea_sys_env_get(const char *name) {
    if (!name || !name[0]) return sys_buf_new(0);
    DWORD needed = GetEnvironmentVariableA(name, NULL, 0);
    if (needed == 0) {
        DWORD err = GetLastError();
        if (err == ERROR_ENVVAR_NOT_FOUND) return sys_buf_new(0);
        return sys_buf_from_bytes("", 0, 1);
    }
    char *buf = malloc((size_t)needed + 1);
    if (!buf) thea_sys_oom();
    DWORD got = GetEnvironmentVariableA(name, buf, needed + 1);
    struct thea_sys_buf *res = sys_buf_from_bytes(buf, (int64_t)got, 1);
    free(buf);
    return res;
}
int32_t thea_sys_env_set(const char *name, const char *value) {
    if (!name || !name[0] || !value) return -EINVAL;
    if (!SetEnvironmentVariableA(name, value)) return -win_err_to_errno(GetLastError());
    (void)_putenv_s(name, value);
    return 0;
}
int32_t thea_sys_env_unset(const char *name) {
    if (!name || !name[0]) return -EINVAL;
    if (!SetEnvironmentVariableA(name, NULL)) {
        DWORD err = GetLastError();
        if (err != ERROR_ENVVAR_NOT_FOUND) return -win_err_to_errno(err);
    }
    (void)_putenv_s(name, "");
    return 0;
}
void *thea_sys_env_all(void) {
    LPCH block = GetEnvironmentStringsA();
    if (!block) return sys_buf_from_bytes("", 0, 0);
    size_t cap = 1024, len = 0;
    char *buf = malloc(cap);
    if (!buf) { FreeEnvironmentStringsA(block); thea_sys_oom(); }
    for (const char *p = block; *p; p += strlen(p) + 1) {
        if (*p == '=') continue; /* Skip Windows internal drive CWD entries (=C:=...) */
        size_t elen = strlen(p);
        while (len + elen + 2 > cap) {
            cap *= 2;
            char *next = realloc(buf, cap);
            if (!next) { FreeEnvironmentStringsA(block); thea_sys_oom(); }
            buf = next;
        }
        memcpy(buf + len, p, elen);
        len += elen;
        buf[len++] = '\0';
    }
    FreeEnvironmentStringsA(block);
    struct thea_sys_buf *res = sys_buf_from_bytes(buf, (int64_t)len, 0);
    free(buf);
    return res;
}

/* ============================================================================
 * Time & CSPRNG (Windows)
 * ============================================================================ */
int64_t thea_sys_time_unix_ns(void) {
    FILETIME ft;
    GetSystemTimePreciseAsFileTime(&ft);
    return win_filetime_to_unix_ns(ft);
}
int64_t thea_sys_time_monotonic_ns(void) {
    LARGE_INTEGER freq, ctr;
    QueryPerformanceFrequency(&freq);
    QueryPerformanceCounter(&ctr);
    int64_t sec = ctr.QuadPart / freq.QuadPart;
    int64_t rem = ctr.QuadPart % freq.QuadPart;
    return sec * 1000000000LL + (rem * 1000000000LL) / freq.QuadPart;
}
int32_t thea_sys_time_sleep_ms(int64_t ms) {
    while (ms > 0) {
        DWORD chunk = ms > 0x7FFFFFFFLL ? 0x7FFFFFFFu : (DWORD)ms;
        Sleep(chunk);
        ms -= (int64_t)chunk;
    }
    return 0;
}
void *thea_sys_rand_bytes(int64_t count) {
    if (count < 0 || count > 64 * 1024 * 1024) return sys_buf_new(-EINVAL);
    struct thea_sys_buf *b = sys_buf_new(0);
    b->data = malloc((size_t)count + 1);
    if (!b->data) thea_sys_oom();
    b->len = count;
    b->data[count] = '\0';
    if (count > 0) {
        if (BCryptGenRandom(NULL, (PUCHAR)b->data, (ULONG)count, BCRYPT_USE_SYSTEM_PREFERRED_RNG) != 0) {
            b->status = -EIO;
        }
    }
    return b;
}

/* ============================================================================
 * Subprocess capture / env / cwd / kill (Windows)
 * ============================================================================ */
static char **split_nul_vector(const char *buf, int64_t len, const char *prepend_exe) {
    size_t count = prepend_exe ? 1 : 0;
    int64_t pos = 0;
    while (pos < len) {
        count++;
        while (pos < len && buf[pos] != '\0') pos++;
        pos++;
    }
    char **vec = calloc(count + 1, sizeof(char *));
    if (!vec) thea_sys_oom();
    size_t idx = 0;
    if (prepend_exe) vec[idx++] = thea_sys_strdup(prepend_exe);
    pos = 0;
    while (pos < len) {
        const char *start = buf + pos;
        int64_t end = pos;
        while (end < len && buf[end] != '\0') end++;
        size_t slen = (size_t)(end - pos);
        char *copy = malloc(slen + 1);
        if (!copy) thea_sys_oom();
        memcpy(copy, start, slen);
        copy[slen] = '\0';
        vec[idx++] = copy;
        pos = end + 1;
    }
    vec[idx] = NULL;
    return vec;
}
static void free_str_vec(char **vec) {
    if (!vec) return;
    for (size_t i = 0; vec[i]; ++i) free(vec[i]);
    free(vec);
}
static char *win_build_cmdline(char **argv) {
    char *out = NULL;
    size_t len = 0, cap = 0;
    for (size_t i = 0; argv[i]; ++i) {
        const char *arg = argv[i];
        if (i > 0) append_grow(&out, &len, &cap, " ", 1);
        int quote = (arg[0] == '\0');
        for (const char *p = arg; *p && !quote; ++p) {
            if (*p == ' ' || *p == '\t' || *p == '\n' || *p == '\v' || *p == '"') quote = 1;
        }
        if (!quote) {
            append_grow(&out, &len, &cap, arg, strlen(arg));
        } else {
            append_grow(&out, &len, &cap, "\"", 1);
            for (const char *p = arg; *p; ) {
                size_t slashes = 0;
                while (*p == '\\') { ++slashes; ++p; }
                if (*p == '\0') {
                    for (size_t k = 0; k < slashes * 2; ++k) append_grow(&out, &len, &cap, "\\", 1);
                    break;
                } else if (*p == '"') {
                    for (size_t k = 0; k < slashes * 2 + 1; ++k) append_grow(&out, &len, &cap, "\\", 1);
                    append_grow(&out, &len, &cap, "\"", 1);
                    ++p;
                } else {
                    for (size_t k = 0; k < slashes; ++k) append_grow(&out, &len, &cap, "\\", 1);
                    append_grow(&out, &len, &cap, p++, 1);
                }
            }
            append_grow(&out, &len, &cap, "\"", 1);
        }
    }
    if (!out) out = calloc(1, 1);
    return out;
}
static char *win_build_env_block(const char *env_buf, int64_t env_len) {
    size_t alloc_len = (size_t)env_len + 2;
    char *block = calloc(1, alloc_len);
    if (!block) thea_sys_oom();
    if (env_len > 0) memcpy(block, env_buf, (size_t)env_len);
    return block;
}

struct win_pipe_reader {
    HANDLE pipe;
    char *data;
    size_t used;
    size_t capacity;
    size_t limit;
    int exceeded;
    int error;
    HANDLE limit_event;
};
static DWORD WINAPI win_pipe_reader_thread(LPVOID arg) {
    struct win_pipe_reader *r = (struct win_pipe_reader *)arg;
    char chunk[4096];
    for (;;) {
        DWORD got = 0;
        if (!ReadFile(r->pipe, chunk, sizeof(chunk), &got, NULL)) {
            DWORD err = GetLastError();
            if (err != ERROR_BROKEN_PIPE && err != ERROR_PIPE_NOT_CONNECTED)
                r->error = win_err_to_errno(err);
            break;
        }
        if (got == 0) break;
        size_t avail = r->limit > r->used ? r->limit - r->used : 0;
        size_t keep = (size_t)got > avail ? avail : (size_t)got;
        if (keep > 0) {
            size_t needed = r->used + keep + 1;
            if (needed > r->capacity) {
                size_t next = r->capacity ? r->capacity : 4096;
                while (next < needed) next *= 2;
                if (next > r->limit + 1) next = r->limit + 1;
                char *grown = realloc(r->data, next);
                if (!grown) { r->error = ENOMEM; break; }
                r->data = grown;
                r->capacity = next;
            }
            memcpy(r->data + r->used, chunk, keep);
            r->used += keep;
            r->data[r->used] = '\0';
        }
        if ((size_t)got > keep) {
            r->exceeded = 1;
            if (r->limit_event) SetEvent(r->limit_event);
            break;
        }
    }
    CloseHandle(r->pipe);
    r->pipe = NULL;
    return 0;
}

struct win_pipe_writer {
    HANDLE pipe;
    const char *data;
    int64_t len;
};
static DWORD WINAPI win_pipe_writer_thread(LPVOID arg) {
    struct win_pipe_writer *w = (struct win_pipe_writer *)arg;
    int64_t off = 0;
    while (off < w->len) {
        int64_t rem = w->len - off;
        DWORD want = rem > 4096 ? 4096 : (DWORD)rem;
        DWORD written = 0;
        if (!WriteFile(w->pipe, w->data + off, want, &written, NULL) || written == 0) break;
        off += (int64_t)written;
    }
    CloseHandle(w->pipe);
    w->pipe = NULL;
    return 0;
}

static struct thea_sys_buf *proc_run(const char *exe, const char *argv_buf, int64_t argv_len,
                        const char *env_buf, int64_t env_len, int32_t has_env,
                        const char *cwd, const char *stdin_data, int64_t stdin_len,
                        int64_t timeout_ms, size_t stdout_limit, size_t stderr_limit) {
    if (!exe || !exe[0] || stdin_len < 0) return sys_buf_new(-EINVAL);
    SECURITY_ATTRIBUTES sa;
    sa.nLength = sizeof(sa);
    sa.lpSecurityDescriptor = NULL;
    sa.bInheritHandle = TRUE;

    HANDLE in_r = NULL, in_w = NULL, out_r = NULL, out_w = NULL, err_r = NULL, err_w = NULL;
    if (!CreatePipe(&in_r, &in_w, &sa, 0) ||
        !CreatePipe(&out_r, &out_w, &sa, 0) ||
        !CreatePipe(&err_r, &err_w, &sa, 0)) {
        DWORD err = GetLastError();
        if (in_r) CloseHandle(in_r);
        if (in_w) CloseHandle(in_w);
        if (out_r) CloseHandle(out_r);
        if (out_w) CloseHandle(out_w);
        if (err_r) CloseHandle(err_r);
        if (err_w) CloseHandle(err_w);
        return sys_buf_new(-win_err_to_errno(err));
    }
    SetHandleInformation(in_w, HANDLE_FLAG_INHERIT, 0);
    SetHandleInformation(out_r, HANDLE_FLAG_INHERIT, 0);
    SetHandleInformation(err_r, HANDLE_FLAG_INHERIT, 0);

    char **argv = split_nul_vector(argv_buf, argv_len, exe);
    char *cmdline = win_build_cmdline(argv);
    free_str_vec(argv);
    char *env_block = has_env ? win_build_env_block(env_buf, env_len) : NULL;

    STARTUPINFOA si;
    PROCESS_INFORMATION pi;
    memset(&si, 0, sizeof(si));
    memset(&pi, 0, sizeof(pi));
    si.cb = sizeof(si);
    si.dwFlags = STARTF_USESTDHANDLES;
    si.hStdInput = in_r;
    si.hStdOutput = out_w;
    si.hStdError = err_w;

    const char *work_dir = (cwd && cwd[0]) ? cwd : NULL;
    BOOL ok = CreateProcessA(exe, cmdline, NULL, NULL, TRUE, CREATE_NO_WINDOW, env_block, work_dir, &si, &pi);
    DWORD create_err = ok ? 0 : GetLastError();
    free(cmdline);
    free(env_block);
    CloseHandle(in_r);
    CloseHandle(out_w);
    CloseHandle(err_w);
    if (!ok) {
        CloseHandle(in_w);
        CloseHandle(out_r);
        CloseHandle(err_r);
        return sys_buf_new(-win_err_to_errno(create_err));
    }
    CloseHandle(pi.hThread);

    HANDLE limit_event = CreateEventA(NULL, TRUE, FALSE, NULL);
    struct win_pipe_reader rd_out = {out_r, NULL, 0, 0, stdout_limit, 0, 0, limit_event};
    struct win_pipe_reader rd_err = {err_r, NULL, 0, 0, stderr_limit, 0, 0, limit_event};
    struct win_pipe_writer wr_in = {in_w, stdin_data, stdin_len};

    HANDLE h_out = CreateThread(NULL, 0, win_pipe_reader_thread, &rd_out, 0, NULL);
    HANDLE h_err = CreateThread(NULL, 0, win_pipe_reader_thread, &rd_err, 0, NULL);
    HANDLE h_in = NULL;
    if (stdin_len > 0) {
        h_in = CreateThread(NULL, 0, win_pipe_writer_thread, &wr_in, 0, NULL);
    } else {
        CloseHandle(in_w);
    }

    int stop = 0;
    HANDLE waits[2] = {pi.hProcess, limit_event};
    DWORD nwaits = limit_event ? 2 : 1;
    DWORD wait_timeout = timeout_ms > 0 ? (DWORD)timeout_ms : INFINITE;
    DWORD wr = WaitForMultipleObjects(nwaits, waits, FALSE, wait_timeout);
    if (wr == WAIT_TIMEOUT) {
        stop = 1;
        TerminateProcess(pi.hProcess, 1);
        WaitForSingleObject(pi.hProcess, INFINITE);
    } else if (wr == WAIT_OBJECT_0 + 1) {
        stop = 2;
        TerminateProcess(pi.hProcess, 1);
        WaitForSingleObject(pi.hProcess, INFINITE);
    }

    DWORD exit_code = 0;
    GetExitCodeProcess(pi.hProcess, &exit_code);
    CloseHandle(pi.hProcess);

    if (h_in) { WaitForSingleObject(h_in, INFINITE); CloseHandle(h_in); }
    if (h_out) { WaitForSingleObject(h_out, INFINITE); CloseHandle(h_out); }
    if (h_err) { WaitForSingleObject(h_err, INFINITE); CloseHandle(h_err); }
    if (limit_event) CloseHandle(limit_event);

    if (!stop && (rd_out.exceeded || rd_err.exceeded)) stop = 2;
    if (rd_out.error || rd_err.error) {
        int e = rd_out.error ? rd_out.error : rd_err.error;
        free(rd_out.data);
        free(rd_err.data);
        return sys_buf_new(-e);
    }

    struct thea_sys_buf *result = sys_buf_new(1);
    result->code = (int32_t)exit_code;
    result->sig = 0;
    result->capture_end = stop;
    result->data = rd_out.data ? rd_out.data : calloc(1, 1);
    result->len = (int64_t)rd_out.used;
    result->extra = rd_err.data ? rd_err.data : calloc(1, 1);
    result->extra_len = (int64_t)rd_err.used;
    return result;
}

void *thea_sys_proc_run(const char *exe, const char *argv, int64_t argv_len,
                        const char *env, int64_t env_len, int32_t has_env,
                        const char *cwd, const char *input, int64_t input_len) {
    return proc_run(exe, argv, argv_len, env, env_len, has_env, cwd, input, input_len,
                    0, (size_t)64 * 1024 * 1024, (size_t)64 * 1024 * 1024);
}

void *thea_sys_proc_run_bounded(const char *exe, const char *argv, int64_t argv_len,
                        const char *env, int64_t env_len, int32_t has_env,
                        const char *cwd, const char *input, int64_t input_len,
                        int64_t timeout_ms, int64_t stdout_limit, int64_t stderr_limit) {
    if (timeout_ms < 1 || timeout_ms > INT32_MAX ||
        stdout_limit < 0 || stdout_limit > 64 * 1024 * 1024 ||
        stderr_limit < 0 || stderr_limit > 64 * 1024 * 1024)
        return sys_buf_new(-EINVAL);
    return proc_run(exe, argv, argv_len, env, env_len, has_env, cwd, input, input_len,
                    timeout_ms, (size_t)stdout_limit, (size_t)stderr_limit);
}

struct win_spawned_proc {
    DWORD pid;
    HANDLE handle;
    struct win_spawned_proc *next;
};
static SRWLOCK win_spawned_lock = SRWLOCK_INIT;
static struct win_spawned_proc *win_spawned_list = NULL;

int64_t thea_sys_proc_spawn_pid(const char *exe, const char *argv_buf, int64_t argv_len,
                                const char *env_buf, int64_t env_len, int32_t has_env,
                                const char *cwd) {
    if (!exe || !exe[0]) return -EINVAL;
    char **argv = split_nul_vector(argv_buf, argv_len, exe);
    char *cmdline = win_build_cmdline(argv);
    free_str_vec(argv);
    char *env_block = has_env ? win_build_env_block(env_buf, env_len) : NULL;

    STARTUPINFOA si;
    PROCESS_INFORMATION pi;
    memset(&si, 0, sizeof(si));
    memset(&pi, 0, sizeof(pi));
    si.cb = sizeof(si);
    const char *work_dir = (cwd && cwd[0]) ? cwd : NULL;
    BOOL ok = CreateProcessA(exe, cmdline, NULL, NULL, TRUE, 0, env_block, work_dir, &si, &pi);
    DWORD err = ok ? 0 : GetLastError();
    free(cmdline);
    free(env_block);
    if (!ok) return -win_err_to_errno(err);
    CloseHandle(pi.hThread);

    struct win_spawned_proc *node = malloc(sizeof(*node));
    if (!node) {
        TerminateProcess(pi.hProcess, 1);
        CloseHandle(pi.hProcess);
        return -ENOMEM;
    }
    node->pid = pi.dwProcessId;
    node->handle = pi.hProcess;
    AcquireSRWLockExclusive(&win_spawned_lock);
    node->next = win_spawned_list;
    win_spawned_list = node;
    ReleaseSRWLockExclusive(&win_spawned_lock);
    return (int64_t)pi.dwProcessId;
}

int32_t thea_sys_proc_kill_pid(int64_t pid, int32_t sig) {
    if (pid <= 0 || pid > (int64_t)UINT32_MAX) return -EINVAL;
    UINT exit_code = (UINT)(128 + (sig & 127));
    AcquireSRWLockExclusive(&win_spawned_lock);
    for (struct win_spawned_proc *n = win_spawned_list; n; n = n->next) {
        if ((int64_t)n->pid == pid) {
            /* Terminate while holding win_spawned_lock so concurrent wait_pid cannot CloseHandle(n->handle). */
            BOOL ok = TerminateProcess(n->handle, exit_code);
            DWORD err = ok ? 0 : GetLastError();
            ReleaseSRWLockExclusive(&win_spawned_lock);
            return ok ? 0 : -win_err_to_errno(err);
        }
    }
    ReleaseSRWLockExclusive(&win_spawned_lock);
    HANDLE h = OpenProcess(PROCESS_TERMINATE, FALSE, (DWORD)pid);
    if (!h) return -ESRCH;
    BOOL ok = TerminateProcess(h, exit_code);
    DWORD err = ok ? 0 : GetLastError();
    CloseHandle(h);
    return ok ? 0 : -win_err_to_errno(err);
}

void *thea_sys_proc_wait_pid(int64_t pid, int32_t nohang) {
    if (pid <= 0) return sys_buf_new(-EINVAL);
    HANDLE h = NULL;
    AcquireSRWLockExclusive(&win_spawned_lock);
    struct win_spawned_proc **link = &win_spawned_list;
    while (*link && (int64_t)(*link)->pid != pid) link = &(*link)->next;
    struct win_spawned_proc *node = *link;
    if (node) h = node->handle;
    ReleaseSRWLockExclusive(&win_spawned_lock);
    if (!h) return sys_buf_new(-ECHILD);

    DWORD wr = WaitForSingleObject(h, nohang ? 0 : INFINITE);
    if (wr == WAIT_TIMEOUT) return sys_buf_new(0);
    if (wr != WAIT_OBJECT_0) return sys_buf_new(-win_err_to_errno(GetLastError()));
    DWORD exit_code = 0;
    GetExitCodeProcess(h, &exit_code);

    AcquireSRWLockExclusive(&win_spawned_lock);
    link = &win_spawned_list;
    while (*link && (int64_t)(*link)->pid != pid) link = &(*link)->next;
    if (*link) {
        struct win_spawned_proc *done = *link;
        *link = done->next;
        CloseHandle(done->handle);
        free(done);
    }
    ReleaseSRWLockExclusive(&win_spawned_lock);

    struct thea_sys_buf *res = sys_buf_new(1);
    res->code = (int32_t)exit_code;
    return res;
}

int32_t thea_sys_proc_exec(const char *exe, const char *argv_buf, int64_t argv_len) {
    if (!exe || !exe[0] || argv_len < 0 || (argv_len > 0 && !argv_buf)) return -EINVAL;
    fflush(NULL);
    char **argv = split_nul_vector(argv_buf, argv_len, exe);
    char *cmdline = win_build_cmdline(argv);
    free_str_vec(argv);

    STARTUPINFOA si;
    PROCESS_INFORMATION pi;
    memset(&si, 0, sizeof(si));
    memset(&pi, 0, sizeof(pi));
    si.cb = sizeof(si);
    BOOL ok = CreateProcessA(exe, cmdline, NULL, NULL, TRUE, 0, NULL, NULL, &si, &pi);
    DWORD err = ok ? 0 : GetLastError();
    free(cmdline);
    if (!ok) return -win_err_to_errno(err);
    CloseHandle(pi.hThread);
    DWORD wr = WaitForSingleObject(pi.hProcess, INFINITE);
    DWORD exit_code = 1;
    if (wr == WAIT_OBJECT_0) {
        if (!GetExitCodeProcess(pi.hProcess, &exit_code)) exit_code = 1;
    }
    CloseHandle(pi.hProcess);
    ExitProcess((UINT)exit_code);
    return 0;
}

int64_t thea_sys_proc_run_inherit(const char *exe, const char *argv_buf, int64_t argv_len,
                                  const char *cwd) {
    if (!exe || !exe[0] || argv_len < 0 || (argv_len > 0 && !argv_buf)) return -EINVAL;
    fflush(NULL);
    char **argv = split_nul_vector(argv_buf, argv_len, exe);
    char *cmdline = win_build_cmdline(argv);
    free_str_vec(argv);

    STARTUPINFOA si;
    PROCESS_INFORMATION pi;
    memset(&si, 0, sizeof(si));
    memset(&pi, 0, sizeof(pi));
    si.cb = sizeof(si);
    const char *work_dir = (cwd && cwd[0]) ? cwd : NULL;
    BOOL ok = CreateProcessA(exe, cmdline, NULL, NULL, TRUE, 0, NULL, work_dir, &si, &pi);
    DWORD err = ok ? 0 : GetLastError();
    free(cmdline);
    if (!ok) return -win_err_to_errno(err);
    CloseHandle(pi.hThread);
    DWORD wr = WaitForSingleObject(pi.hProcess, INFINITE);
    if (wr != WAIT_OBJECT_0) {
        err = GetLastError();
        CloseHandle(pi.hProcess);
        return -256 - win_err_to_errno(err);
    }
    DWORD exit_code = 0;
    if (!GetExitCodeProcess(pi.hProcess, &exit_code)) {
        err = GetLastError();
        CloseHandle(pi.hProcess);
        return -256 - win_err_to_errno(err);
    }
    CloseHandle(pi.hProcess);
    uint32_t code = (uint32_t)(exit_code & 0xFFu);
    if (exit_code != 0 && code == 0) code = 1u;
    return (int64_t)(code << 8);
}

/* ============================================================================
 * Networking: DNS, TCP, UDP, Poll (Windows / Winsock2)
 * ============================================================================ */
static INIT_ONCE thea_wsa_once = INIT_ONCE_STATIC_INIT;
static BOOL CALLBACK thea_wsa_init_cb(PINIT_ONCE once, PVOID param, PVOID *ctx) {
    (void)once; (void)param; (void)ctx;
    WSADATA wsa;
    return WSAStartup(MAKEWORD(2, 2), &wsa) == 0;
}
static int thea_wsa_ensure(void) {
    return InitOnceExecuteOnce(&thea_wsa_once, thea_wsa_init_cb, NULL, NULL) ? 0 : -EIO;
}

void *thea_sys_net_resolve(const char *host) {
    if (!host || !host[0]) return sys_buf_new(-EINVAL);
    if (thea_wsa_ensure() < 0) return sys_buf_new(-EIO);
    struct addrinfo hints, *res = NULL;
    memset(&hints, 0, sizeof(hints));
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;
    int rc = getaddrinfo(host, NULL, &hints, &res);
    if (rc != 0) {
        const char *msg = "DNS resolution failed";
        return sys_buf_from_bytes(msg, (int64_t)strlen(msg), -EHOSTUNREACH);
    }
    char *out = NULL;
    size_t len = 0, cap = 0;
    for (struct addrinfo *p = res; p; p = p->ai_next) {
        char ip[INET6_ADDRSTRLEN];
        const void *addr = NULL;
        if (p->ai_family == AF_INET) addr = &((struct sockaddr_in *)p->ai_addr)->sin_addr;
        else if (p->ai_family == AF_INET6) addr = &((struct sockaddr_in6 *)p->ai_addr)->sin6_addr;
        if (addr && inet_ntop(p->ai_family, addr, ip, sizeof(ip))) {
            append_grow(&out, &len, &cap, ip, strlen(ip));
            char nul = '\0';
            append_grow(&out, &len, &cap, &nul, 1);
        }
    }
    freeaddrinfo(res);
    struct thea_sys_buf *b = sys_buf_from_bytes(out ? out : "", (int64_t)len, 0);
    free(out);
    return b;
}

int64_t thea_sys_tcp_connect(const char *host, int32_t port, int32_t timeout_ms) {
    if (!host || !host[0] || port < 1 || port > 65535) return -EINVAL;
    if (thea_wsa_ensure() < 0) return -EIO;
    char port_str[16];
    snprintf(port_str, sizeof(port_str), "%d", port);
    struct addrinfo hints, *res = NULL;
    memset(&hints, 0, sizeof(hints));
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;
    int rc = getaddrinfo(host, port_str, &hints, &res);
    if (rc != 0 || !res) return -EHOSTUNREACH;
    int last_err = ECONNREFUSED;
    SOCKET s = INVALID_SOCKET;
    for (struct addrinfo *p = res; p; p = p->ai_next) {
        s = socket(p->ai_family, p->ai_socktype, p->ai_protocol);
        if (s == INVALID_SOCKET) { last_err = wsa_err_to_errno(WSAGetLastError()); continue; }
        if (timeout_ms > 0) {
            u_long nb = 1;
            ioctlsocket(s, FIONBIO, &nb);
        }
        int cr = connect(s, p->ai_addr, (int)p->ai_addrlen);
        if (cr == 0) {
            if (timeout_ms > 0) {
                u_long nb = 0;
                ioctlsocket(s, FIONBIO, &nb);
            }
            break;
        }
        int werr = WSAGetLastError();
        if ((werr == WSAEWOULDBLOCK || werr == WSAEINPROGRESS) && timeout_ms > 0) {
            fd_set wfds, efds;
            FD_ZERO(&wfds); FD_ZERO(&efds);
            FD_SET(s, &wfds); FD_SET(s, &efds);
            struct timeval tv;
            tv.tv_sec = timeout_ms / 1000;
            tv.tv_usec = (timeout_ms % 1000) * 1000;
            int sr = select(0, NULL, &wfds, &efds, &tv);
            if (sr > 0) {
                int so_err = 0;
                int slen = (int)sizeof(so_err);
                getsockopt(s, SOL_SOCKET, SO_ERROR, (char *)&so_err, &slen);
                if (so_err == 0 && FD_ISSET(s, &wfds)) {
                    u_long nb = 0;
                    ioctlsocket(s, FIONBIO, &nb);
                    break;
                }
                last_err = wsa_err_to_errno(so_err ? so_err : WSAECONNREFUSED);
            } else if (sr == 0) {
                last_err = ETIMEDOUT;
            } else {
                last_err = wsa_err_to_errno(WSAGetLastError());
            }
        } else {
            last_err = wsa_err_to_errno(werr);
        }
        closesocket(s);
        s = INVALID_SOCKET;
    }
    freeaddrinfo(res);
    if (s == INVALID_SOCKET) return -last_err;
    return (int64_t)s;
}

int64_t thea_sys_tcp_listen(const char *host, int32_t port, int32_t backlog) {
    if (port < 0 || port > 65535) return -EINVAL;
    if (thea_wsa_ensure() < 0) return -EIO;
    if (backlog <= 0) backlog = 128;
    const char *bind_host = (host && host[0]) ? host : "127.0.0.1";
    char port_str[16];
    snprintf(port_str, sizeof(port_str), "%d", port);
    struct addrinfo hints, *res = NULL;
    memset(&hints, 0, sizeof(hints));
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;
    hints.ai_flags = AI_PASSIVE;
    int rc = getaddrinfo(bind_host, port_str, &hints, &res);
    if (rc != 0 || !res) return -EINVAL;
    SOCKET s = INVALID_SOCKET;
    int last_err = EADDRINUSE;
    for (struct addrinfo *p = res; p; p = p->ai_next) {
        s = socket(p->ai_family, p->ai_socktype, p->ai_protocol);
        if (s == INVALID_SOCKET) { last_err = wsa_err_to_errno(WSAGetLastError()); continue; }
        int one = 1;
        setsockopt(s, SOL_SOCKET, SO_REUSEADDR, (const char *)&one, (int)sizeof(one));
        if (bind(s, p->ai_addr, (int)p->ai_addrlen) == 0 && listen(s, backlog) == 0) break;
        last_err = wsa_err_to_errno(WSAGetLastError());
        closesocket(s);
        s = INVALID_SOCKET;
    }
    freeaddrinfo(res);
    return s == INVALID_SOCKET ? -last_err : (int64_t)s;
}

int32_t thea_sys_sock_local_port(int64_t fd) {
    if (fd < 0) return -EINVAL;
    struct sockaddr_storage ss;
    int slen = (int)sizeof(ss);
    if (getsockname((SOCKET)fd, (struct sockaddr *)&ss, &slen) != 0)
        return -wsa_err_to_errno(WSAGetLastError());
    if (ss.ss_family == AF_INET) return (int32_t)ntohs(((struct sockaddr_in *)&ss)->sin_port);
    if (ss.ss_family == AF_INET6) return (int32_t)ntohs(((struct sockaddr_in6 *)&ss)->sin6_port);
    return -EAFNOSUPPORT;
}

int64_t thea_sys_tcp_accept(int64_t listener_fd, int32_t timeout_ms) {
    if (listener_fd < 0) return -EINVAL;
    if (timeout_ms >= 0) {
        WSAPOLLFD pfd;
        pfd.fd = (SOCKET)listener_fd;
        pfd.events = POLLRDNORM;
        pfd.revents = 0;
        int pr = WSAPoll(&pfd, 1, timeout_ms);
        if (pr < 0) return -wsa_err_to_errno(WSAGetLastError());
        if (pr == 0) return -ETIMEDOUT;
    }
    SOCKET c = accept((SOCKET)listener_fd, NULL, NULL);
    if (c == INVALID_SOCKET) return -wsa_err_to_errno(WSAGetLastError());
    return (int64_t)c;
}

void *thea_sys_tcp_read(int64_t fd, int64_t max_bytes, int32_t timeout_ms) {
    if (fd < 0 || max_bytes < 0) return sys_buf_new(-EINVAL);
    if (max_bytes == 0) return sys_buf_from_bytes("", 0, 0);
    if (max_bytes > (int64_t)INT_MAX) max_bytes = (int64_t)INT_MAX;
    if (timeout_ms >= 0) {
        WSAPOLLFD pfd;
        pfd.fd = (SOCKET)fd;
        pfd.events = POLLRDNORM;
        pfd.revents = 0;
        int pr = WSAPoll(&pfd, 1, timeout_ms);
        if (pr < 0) return sys_buf_new(-wsa_err_to_errno(WSAGetLastError()));
        if (pr == 0) return sys_buf_new(-ETIMEDOUT);
    }
    int want = max_bytes > (int64_t)INT_MAX ? INT_MAX : (int)max_bytes;
    char *buf = malloc((size_t)want + 1);
    if (!buf) thea_sys_oom();
    int n;
    for (;;) {
        n = recv((SOCKET)fd, buf, want, 0);
        if (n < 0 && WSAGetLastError() == WSAEINTR) continue;
        break;
    }
    if (n < 0) {
        int e = wsa_err_to_errno(WSAGetLastError());
        free(buf);
        return sys_buf_new(-e);
    }
    if (n > 0 && n >= want / 2) {
        struct thea_sys_buf *res = sys_buf_new(0);
        buf[n] = '\0';
        res->data = buf;
        res->len = (int64_t)n;
        return res;
    }
    struct thea_sys_buf *res = sys_buf_from_bytes(buf, (int64_t)n, 0);
    free(buf);
    return res;
}

void *thea_sys_tcp_read_some(int64_t fd, int64_t max_bytes) {
    if (fd < 0 || max_bytes < 0) return sys_buf_new(-EINVAL);
    if (max_bytes == 0) return sys_buf_from_bytes("", 0, 0);
    int want = max_bytes > (int64_t)INT_MAX ? INT_MAX : (int)max_bytes;
    char *buf = malloc((size_t)want + 1);
    if (!buf) thea_sys_oom();
    int n;
    for (;;) {
        n = recv((SOCKET)fd, buf, want, 0);
        if (n < 0 && WSAGetLastError() == WSAEINTR) continue;
        break;
    }
    if (n < 0) {
        int werr = WSAGetLastError();
        free(buf);
        if (werr == WSAEWOULDBLOCK) {
            struct thea_sys_buf *res = sys_buf_new(0);
            res->code = 1;
            return res;
        }
        return sys_buf_new(-wsa_err_to_errno(werr));
    }
    if (n > 0 && n >= want / 2) {
        struct thea_sys_buf *res = sys_buf_new(0);
        buf[n] = '\0';
        res->data = buf;
        res->len = (int64_t)n;
        return res;
    }
    struct thea_sys_buf *res = sys_buf_from_bytes(buf, (int64_t)n, 0);
    free(buf);
    return res;
}

int64_t thea_sys_tcp_write_some(int64_t fd, const char *data, int64_t len) {
    if (fd < 0 || len < 0 || (len > 0 && !data)) return -EINVAL;
    if (len == 0) return 0;
    int chunk = len > (int64_t)INT_MAX ? INT_MAX : (int)len;
    int n;
    for (;;) {
        n = send((SOCKET)fd, data, chunk, 0);
        if (n < 0 && WSAGetLastError() == WSAEINTR) continue;
        break;
    }
    if (n < 0) {
        int werr = WSAGetLastError();
        if (werr == WSAEWOULDBLOCK) return 0;
        return -wsa_err_to_errno(werr);
    }
    if (n == 0) return -ECONNRESET;
    return (int64_t)n;
}

int64_t thea_sys_tcp_write(int64_t fd, const char *data, int64_t len) {
    if (fd < 0 || len < 0 || (len > 0 && !data)) return -EINVAL;
    int64_t off = 0;
    while (off < len) {
        int64_t rem = len - off;
        int chunk = rem > (int64_t)INT_MAX ? INT_MAX : (int)rem;
        int n = send((SOCKET)fd, data + off, chunk, 0);
        if (n < 0) {
            int werr = WSAGetLastError();
            if (werr == WSAEINTR) continue;
            return -wsa_err_to_errno(werr);
        }
        if (n == 0) return -ECONNRESET;
        off += (int64_t)n;
    }
    return len;
}

int32_t thea_sys_sock_set_nodelay(int64_t fd, int32_t enabled) {
    if (fd < 0) return -EINVAL;
    BOOL val = enabled ? TRUE : FALSE;
    return setsockopt((SOCKET)fd, IPPROTO_TCP, TCP_NODELAY, (const char *)&val, (int)sizeof(val)) == 0
        ? 0
        : -wsa_err_to_errno(WSAGetLastError());
}

int32_t thea_sys_sock_get_nodelay(int64_t fd) {
    if (fd < 0) return -EINVAL;
    BOOL val = FALSE;
    int len = (int)sizeof(val);
    if (getsockopt((SOCKET)fd, IPPROTO_TCP, TCP_NODELAY, (char *)&val, &len) != 0)
        return -wsa_err_to_errno(WSAGetLastError());
    return val ? 1 : 0;
}

int32_t thea_sys_sock_set_buf_sizes(int64_t fd, int32_t rcvbuf, int32_t sndbuf) {
    if (fd < 0 || rcvbuf < 0 || sndbuf < 0 || (rcvbuf == 0 && sndbuf == 0)) return -EINVAL;
    if (rcvbuf > 0) {
        int rv = (int)rcvbuf;
        if (setsockopt((SOCKET)fd, SOL_SOCKET, SO_RCVBUF, (const char *)&rv, (int)sizeof(rv)) != 0)
            return -wsa_err_to_errno(WSAGetLastError());
    }
    if (sndbuf > 0) {
        int sv = (int)sndbuf;
        if (setsockopt((SOCKET)fd, SOL_SOCKET, SO_SNDBUF, (const char *)&sv, (int)sizeof(sv)) != 0)
            return -wsa_err_to_errno(WSAGetLastError());
    }
    return 0;
}

int32_t thea_sys_sock_get_buf_size(int64_t fd, int32_t is_send) {
    if (fd < 0) return -EINVAL;
    int val = 0;
    int len = (int)sizeof(val);
    int opt = is_send ? SO_SNDBUF : SO_RCVBUF;
    if (getsockopt((SOCKET)fd, SOL_SOCKET, opt, (char *)&val, &len) != 0)
        return -wsa_err_to_errno(WSAGetLastError());
    return (int32_t)val;
}

int32_t thea_sys_sock_set_nonblocking(int64_t fd, int32_t enable) {
    if (fd < 0) return -EINVAL;
    u_long mode = enable ? 1u : 0u;
    return ioctlsocket((SOCKET)fd, FIONBIO, &mode) == 0 ? 0 : -wsa_err_to_errno(WSAGetLastError());
}

int32_t thea_sys_sock_close(int64_t fd) {
    if (fd < 0) return -EINVAL;
    return closesocket((SOCKET)fd) == 0 ? 0 : -wsa_err_to_errno(WSAGetLastError());
}

int64_t thea_sys_udp_bind(const char *host, int32_t port) {
    if (port < 0 || port > 65535) return -EINVAL;
    if (thea_wsa_ensure() < 0) return -EIO;
    const char *bind_host = (host && host[0]) ? host : "127.0.0.1";
    char port_str[16];
    snprintf(port_str, sizeof(port_str), "%d", port);
    struct addrinfo hints, *res = NULL;
    memset(&hints, 0, sizeof(hints));
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_DGRAM;
    hints.ai_flags = AI_PASSIVE;
    if (getaddrinfo(bind_host, port_str, &hints, &res) != 0 || !res) return -EINVAL;
    SOCKET s = INVALID_SOCKET;
    int last_err = EADDRINUSE;
    for (struct addrinfo *p = res; p; p = p->ai_next) {
        s = socket(p->ai_family, p->ai_socktype, p->ai_protocol);
        if (s == INVALID_SOCKET) { last_err = wsa_err_to_errno(WSAGetLastError()); continue; }
        int one = 1;
        setsockopt(s, SOL_SOCKET, SO_REUSEADDR, (const char *)&one, (int)sizeof(one));
        if (bind(s, p->ai_addr, (int)p->ai_addrlen) == 0) break;
        last_err = wsa_err_to_errno(WSAGetLastError());
        closesocket(s);
        s = INVALID_SOCKET;
    }
    freeaddrinfo(res);
    return s == INVALID_SOCKET ? -last_err : (int64_t)s;
}

int64_t thea_sys_udp_send_to(int64_t fd, const char *host, int32_t port, const char *data, int64_t len) {
    if (fd < 0 || !host || port < 1 || port > 65535 || len < 0 || len > INT_MAX) return -EINVAL;
    if (thea_wsa_ensure() < 0) return -EIO;
    char port_str[16];
    snprintf(port_str, sizeof(port_str), "%d", port);
    struct addrinfo hints, *res = NULL;
    memset(&hints, 0, sizeof(hints));
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_DGRAM;
    if (getaddrinfo(host, port_str, &hints, &res) != 0 || !res) return -EHOSTUNREACH;
    int n = sendto((SOCKET)fd, data, (int)len, 0, res->ai_addr, (int)res->ai_addrlen);
    int e = n < 0 ? wsa_err_to_errno(WSAGetLastError()) : 0;
    freeaddrinfo(res);
    return n < 0 ? -e : (int64_t)n;
}

void *thea_sys_udp_recv_from(int64_t fd, int64_t max_bytes, int32_t timeout_ms) {
    if (fd < 0 || max_bytes <= 0) return sys_buf_new(-EINVAL);
    if (max_bytes > (int64_t)INT_MAX) max_bytes = (int64_t)INT_MAX;
    if (timeout_ms >= 0) {
        WSAPOLLFD pfd;
        pfd.fd = (SOCKET)fd;
        pfd.events = POLLRDNORM;
        pfd.revents = 0;
        int pr = WSAPoll(&pfd, 1, timeout_ms);
        if (pr < 0) return sys_buf_new(-wsa_err_to_errno(WSAGetLastError()));
        if (pr == 0) return sys_buf_new(-ETIMEDOUT);
    }
    int want = max_bytes > (int64_t)INT_MAX ? INT_MAX : (int)max_bytes;
    char *buf = malloc((size_t)want + 1);
    if (!buf) thea_sys_oom();
    struct sockaddr_storage peer;
    int plen = (int)sizeof(peer);
    int n = recvfrom((SOCKET)fd, buf, want, 0, (struct sockaddr *)&peer, &plen);
    if (n < 0) {
        int e = wsa_err_to_errno(WSAGetLastError());
        free(buf);
        return sys_buf_new(-e);
    }
    char ip[INET6_ADDRSTRLEN] = "";
    int32_t pport = 0;
    if (peer.ss_family == AF_INET) {
        struct sockaddr_in *s4 = (struct sockaddr_in *)&peer;
        inet_ntop(AF_INET, &s4->sin_addr, ip, sizeof(ip));
        pport = (int32_t)ntohs(s4->sin_port);
    } else if (peer.ss_family == AF_INET6) {
        struct sockaddr_in6 *s6 = (struct sockaddr_in6 *)&peer;
        inet_ntop(AF_INET6, &s6->sin6_addr, ip, sizeof(ip));
        pport = (int32_t)ntohs(s6->sin6_port);
    }
    struct thea_sys_buf *res = sys_buf_from_bytes(buf, (int64_t)n, 0);
    free(buf);
    res->extra = thea_sys_strdup(ip);
    res->extra_len = (int64_t)strlen(ip);
    res->code = pport;
    return res;
}

int32_t thea_sys_net_poll_one(int64_t fd, int32_t want_events, int32_t timeout_ms) {
    if (fd < 0) return -EINVAL;
    WSAPOLLFD pfd;
    pfd.fd = (SOCKET)fd;
    pfd.events = 0;
    if (want_events & 1) pfd.events |= POLLRDNORM;
    if (want_events & 2) pfd.events |= POLLWRNORM;
    pfd.revents = 0;
    int pr = WSAPoll(&pfd, 1, timeout_ms);
    if (pr < 0) return -wsa_err_to_errno(WSAGetLastError());
    if (pr == 0) return 0;
    int32_t mask = 0;
    if (pfd.revents & (POLLRDNORM | POLLIN)) mask |= 1;
    if (pfd.revents & (POLLWRNORM | POLLOUT)) mask |= 2;
    if (pfd.revents & (POLLERR | POLLHUP | POLLNVAL)) mask |= 4;
    return mask;
}

#define THEA_POLL_MAX_FDS 65536

int32_t thea_sys_poll_many(const int64_t *fds, const int32_t *events, int64_t count, int32_t timeout_ms, int32_t *revents_out) {
    if (count < 0 || count > THEA_POLL_MAX_FDS || timeout_ms < -1) return -EINVAL;
    if (count == 0) return 0;
    if (!fds || !events || !revents_out) return -EINVAL;
    if (thea_wsa_ensure() < 0) return -EIO;
    memset(revents_out, 0, (size_t)count * sizeof(int32_t));
    WSAPOLLFD *pfds = calloc((size_t)count, sizeof(WSAPOLLFD));
    if (!pfds) return -ENOMEM;
    for (int64_t i = 0; i < count; ++i) {
        if (fds[i] < 0) {
            free(pfds);
            return -EINVAL;
        }
        pfds[i].fd = (SOCKET)fds[i];
        pfds[i].events = 0;
        if (events[i] & 1) pfds[i].events |= POLLRDNORM;
        if (events[i] & 2) pfds[i].events |= POLLWRNORM;
        pfds[i].revents = 0;
    }
    int pr = WSAPoll(pfds, (ULONG)count, timeout_ms);
    if (pr < 0) {
        int e = wsa_err_to_errno(WSAGetLastError());
        free(pfds);
        return -e;
    }
    int32_t ready = 0;
    if (pr > 0) {
        for (int64_t i = 0; i < count; ++i) {
            if (pfds[i].revents & POLLNVAL) {
                free(pfds);
                return -EBADF;
            }
            int32_t m = 0;
            if (pfds[i].revents & (POLLRDNORM | POLLIN)) m |= 1;
            if (pfds[i].revents & (POLLWRNORM | POLLOUT)) m |= 2;
            if (pfds[i].revents & POLLERR) m |= 4;
            if (pfds[i].revents & POLLHUP) m |= 8;
            revents_out[i] = m;
            if (m != 0) ready++;
        }
    }
    free(pfds);
    return ready;
}

struct thea_win_poller_entry {
    int64_t fd;
    int32_t want;
};
struct thea_win_poller {
    struct thea_win_poller_entry *entries;
    size_t count;
    size_t cap;
};
struct thea_win_poller_slot {
    int64_t id;
    int active;
    struct thea_win_poller *p;
};

static SRWLOCK thea_win_poller_lock = SRWLOCK_INIT;
static struct thea_win_poller_slot *thea_win_poller_slots = NULL;
static size_t thea_win_poller_slots_len = 0;
static size_t thea_win_poller_slots_cap = 0;
static int64_t thea_win_poller_next_id = 1;

static struct thea_win_poller_slot *thea_win_poller_find_locked(int64_t id) {
    if (id <= 0) return NULL;
    for (size_t i = 0; i < thea_win_poller_slots_len; ++i) {
        if (thea_win_poller_slots[i].active && thea_win_poller_slots[i].id == id) {
            return &thea_win_poller_slots[i];
        }
    }
    return NULL;
}

int64_t thea_sys_poller_new(void) {
    if (thea_wsa_ensure() < 0) return -EIO;
    struct thea_win_poller *p = calloc(1, sizeof(*p));
    if (!p) return -ENOMEM;
    AcquireSRWLockExclusive(&thea_win_poller_lock);
    if (thea_win_poller_next_id == INT64_MAX) {
        ReleaseSRWLockExclusive(&thea_win_poller_lock);
        free(p);
        return -ENOSPC;
    }
    struct thea_win_poller_slot *slot = NULL;
    for (size_t i = 0; i < thea_win_poller_slots_len; ++i) {
        if (!thea_win_poller_slots[i].active) { slot = &thea_win_poller_slots[i]; break; }
    }
    if (!slot) {
        if (thea_win_poller_slots_len == thea_win_poller_slots_cap) {
            size_t ncap = thea_win_poller_slots_cap ? thea_win_poller_slots_cap * 2 : 8;
            struct thea_win_poller_slot *ns = realloc(thea_win_poller_slots, ncap * sizeof(*ns));
            if (!ns) {
                ReleaseSRWLockExclusive(&thea_win_poller_lock);
                free(p);
                return -ENOMEM;
            }
            thea_win_poller_slots = ns;
            thea_win_poller_slots_cap = ncap;
        }
        slot = &thea_win_poller_slots[thea_win_poller_slots_len++];
    }
    int64_t id = thea_win_poller_next_id++;
    slot->id = id;
    slot->active = 1;
    slot->p = p;
    ReleaseSRWLockExclusive(&thea_win_poller_lock);
    return id;
}

int32_t thea_sys_poller_set(int64_t handle, int64_t fd, int32_t want_events) {
    if (handle <= 0 || fd < 0) return -EINVAL;
    AcquireSRWLockExclusive(&thea_win_poller_lock);
    struct thea_win_poller_slot *slot = thea_win_poller_find_locked(handle);
    if (!slot || !slot->p) {
        ReleaseSRWLockExclusive(&thea_win_poller_lock);
        return -EBADF;
    }
    struct thea_win_poller *p = slot->p;
    for (size_t i = 0; i < p->count; ++i) {
        if (p->entries[i].fd == fd) {
            if (want_events == 0) {
                p->entries[i] = p->entries[--p->count];
            } else {
                p->entries[i].want = want_events;
            }
            ReleaseSRWLockExclusive(&thea_win_poller_lock);
            return 0;
        }
    }
    if (want_events == 0) {
        ReleaseSRWLockExclusive(&thea_win_poller_lock);
        return 0;
    }
    if (p->count >= THEA_POLL_MAX_FDS) {
        ReleaseSRWLockExclusive(&thea_win_poller_lock);
        return -ENOMEM;
    }
    if (p->count == p->cap) {
        size_t ncap = p->cap ? p->cap * 2 : 16;
        if (ncap > THEA_POLL_MAX_FDS) ncap = THEA_POLL_MAX_FDS;
        struct thea_win_poller_entry *ne = realloc(p->entries, ncap * sizeof(*ne));
        if (!ne) {
            ReleaseSRWLockExclusive(&thea_win_poller_lock);
            return -ENOMEM;
        }
        p->entries = ne;
        p->cap = ncap;
    }
    p->entries[p->count].fd = fd;
    p->entries[p->count].want = want_events;
    p->count++;
    ReleaseSRWLockExclusive(&thea_win_poller_lock);
    return 0;
}

int32_t thea_sys_poller_remove(int64_t handle, int64_t fd) {
    return thea_sys_poller_set(handle, fd, 0);
}

int32_t thea_sys_poller_wait(int64_t handle, int32_t timeout_ms, int64_t *fds_out, int32_t *revents_out, int64_t max_events) {
    if (handle <= 0 || timeout_ms < -1 || max_events < 0 || max_events > THEA_POLL_MAX_FDS ||
        (max_events > 0 && (!fds_out || !revents_out))) return -EINVAL;
    AcquireSRWLockExclusive(&thea_win_poller_lock);
    struct thea_win_poller_slot *slot = thea_win_poller_find_locked(handle);
    if (!slot || !slot->p) {
        ReleaseSRWLockExclusive(&thea_win_poller_lock);
        return -EBADF;
    }
    struct thea_win_poller *p = slot->p;
    size_t n = p->count;
    if (n == 0 || max_events == 0) {
        ReleaseSRWLockExclusive(&thea_win_poller_lock);
        if (timeout_ms > 0) Sleep((DWORD)timeout_ms);
        return 0;
    }
    int64_t *fds = malloc(n * sizeof(int64_t));
    int32_t *wants = malloc(n * sizeof(int32_t));
    int32_t *revs = malloc(n * sizeof(int32_t));
    if (!fds || !wants || !revs) {
        ReleaseSRWLockExclusive(&thea_win_poller_lock);
        free(fds); free(wants); free(revs);
        return -ENOMEM;
    }
    for (size_t i = 0; i < n; ++i) {
        fds[i] = p->entries[i].fd;
        wants[i] = p->entries[i].want;
    }
    ReleaseSRWLockExclusive(&thea_win_poller_lock);
    int32_t rc = thea_sys_poll_many(fds, wants, (int64_t)n, timeout_ms, revs);
    if (rc < 0) { free(fds); free(wants); free(revs); return rc; }
    int32_t out_n = 0;
    for (size_t i = 0; i < n && (int64_t)out_n < max_events; ++i) {
        if (revs[i] != 0) {
            fds_out[out_n] = fds[i];
            revents_out[out_n] = revs[i];
            out_n++;
        }
    }
    free(fds); free(wants); free(revs);
    return out_n;
}

int32_t thea_sys_poller_close(int64_t handle) {
    if (handle <= 0) return -EINVAL;
    AcquireSRWLockExclusive(&thea_win_poller_lock);
    struct thea_win_poller_slot *slot = thea_win_poller_find_locked(handle);
    if (!slot) {
        ReleaseSRWLockExclusive(&thea_win_poller_lock);
        return -EBADF;
    }
    struct thea_win_poller *p = slot->p;
    slot->p = NULL;
    slot->active = 0;
    slot->id = 0;
    ReleaseSRWLockExclusive(&thea_win_poller_lock);
    if (p) {
        free(p->entries);
        free(p);
    }
    return 0;
}

#else /* POSIX */

int32_t thea_sys_fs_chdir(const char *path) {
    if (!path || !path[0]) return -EINVAL;
    return chdir(path) == 0 ? 0 : -errno;
}

static int write_all_fd(int fd, const char *data, int64_t len) {
    int64_t off = 0;
    while (off < len) {
        ssize_t n = write(fd, data + off, (size_t)(len - off));
        if (n < 0) {
            if (errno == EINTR) continue;
            return -errno;
        }
        if (n == 0) return -EIO; /* A zero-length write cannot make progress. */
        off += (int64_t)n;
    }
    return 0;
}

/* ============================================================================
 * Stdio
 * ============================================================================ */
int32_t thea_sys_eprint(const char *data, int64_t len) {
    if (len < 0) return -EINVAL;
    int rc = write_all_fd(STDERR_FILENO, data, len);
    if (rc < 0) return rc;
    return write_all_fd(STDERR_FILENO, "\n", 1);
}
int32_t thea_sys_eprint_raw(const char *data, int64_t len) {
    if (len < 0) return -EINVAL;
    return write_all_fd(STDERR_FILENO, data, len);
}
int32_t thea_sys_print_raw(const char *data, int64_t len) {
    if (len < 0) return -EINVAL;
    return write_all_fd(STDOUT_FILENO, data, len);
}
void *thea_sys_read_stdin_line(void) {
    size_t cap = 256, len = 0;
    char *buf = malloc(cap);
    if (!buf) thea_sys_oom();
    for (;;) {
        char ch = 0;
        ssize_t n = read(STDIN_FILENO, &ch, 1);
        if (n < 0) {
            if (errno == EINTR) continue;
            int e = errno;
            free(buf);
            return sys_buf_new(-e);
        }
        if (n == 0) {
            if (len == 0) {
                free(buf);
                return sys_buf_new(0); /* status 0 = EOF */
            }
            break;
        }
        if (ch == '\n') {
            if (len > 0 && buf[len - 1] == '\r') len--;
            break;
        }
        if (len + 1 >= cap) {
            cap *= 2;
            char *next = realloc(buf, cap);
            if (!next) thea_sys_oom();
            buf = next;
        }
        buf[len++] = ch;
    }
    buf[len] = '\0';
    struct thea_sys_buf *res = sys_buf_new(1); /* status 1 = got line */
    res->data = buf;
    res->len = (int64_t)len;
    return res;
}
void *thea_sys_read_stdin_all(int64_t max_bytes) {
    if (max_bytes < 0) max_bytes = 64 * 1024 * 1024;
    size_t cap = 4096, len = 0;
    char *buf = malloc(cap);
    if (!buf) thea_sys_oom();
    for (;;) {
        if ((int64_t)len >= max_bytes) break;
        if (len + 4096 > cap) {
            cap *= 2;
            char *next = realloc(buf, cap);
            if (!next) thea_sys_oom();
            buf = next;
        }
        size_t want = (size_t)((int64_t)cap - (int64_t)len);
        if ((int64_t)want > max_bytes - (int64_t)len) want = (size_t)(max_bytes - (int64_t)len);
        ssize_t n = read(STDIN_FILENO, buf + len, want);
        if (n < 0) {
            if (errno == EINTR) continue;
            int e = errno;
            free(buf);
            return sys_buf_new(-e);
        }
        if (n == 0) break;
        len += (size_t)n;
    }
    struct thea_sys_buf *res = sys_buf_from_bytes(buf, (int64_t)len, 0);
    free(buf);
    return res;
}

void thea_sys_stdio_set_binary(void) {
    /* POSIX stdio is always binary. */
}

int64_t thea_sys_stdio_write(int32_t fd, const char *data, int64_t len) {
    if (fd < 0 || len < 0 || (len > 0 && !data)) return -EINVAL;
    int64_t off = 0;
    while (off < len) {
        ssize_t n = write((int)fd, data + off, (size_t)(len - off));
        if (n < 0) {
            if (errno == EINTR) continue;
            return -errno;
        }
        if (n == 0) return -EIO;
        off += (int64_t)n;
    }
    return len;
}

void *thea_sys_stdio_read_exact(int64_t count) {
    if (count < 0 || count > 256 * 1024 * 1024) return sys_buf_new(-EINVAL);
    if (count == 0) return sys_buf_from_bytes("", 0, 0);
    char *buf = malloc((size_t)count + 1);
    if (!buf) thea_sys_oom();
    int64_t total = 0;
    while (total < count) {
        ssize_t got = read(STDIN_FILENO, buf + total, (size_t)(count - total));
        if (got < 0) {
            if (errno == EINTR) continue;
            int e = errno;
            free(buf);
            return sys_buf_new(-e);
        }
        if (got == 0) break;
        total += (int64_t)got;
    }
    buf[total] = '\0';
    struct thea_sys_buf *res = sys_buf_new(0);
    res->data = buf;
    res->len = total;
    return res;
}

void *thea_sys_stdio_read_line(void) {
    const size_t max_line = 16u * 1024u * 1024u;
    size_t cap = 256, len = 0;
    char *buf = malloc(cap);
    if (!buf) thea_sys_oom();
    int any = 0;
    for (;;) {
        char ch = 0;
        ssize_t got = read(STDIN_FILENO, &ch, 1);
        if (got < 0) {
            if (errno == EINTR) continue;
            int e = errno;
            free(buf);
            return sys_buf_new(-e);
        }
        if (got == 0) break;
        any = 1;
        if (ch == '\n') break;
        if (len >= max_line) {
            free(buf);
            return sys_buf_new(-EOVERFLOW);
        }
        if (len + 2 > cap) {
            cap *= 2;
            char *next = realloc(buf, cap);
            if (!next) thea_sys_oom();
            buf = next;
        }
        buf[len++] = ch;
    }
    buf[len] = '\0';
    struct thea_sys_buf *res = sys_buf_new(any ? 1 : 0);
    res->data = buf;
    res->len = (int64_t)len;
    return res;
}

int64_t thea_sys_getpid(void) {
    return (int64_t)getpid();
}

int32_t thea_sys_path_access(const char *path, int32_t mode) {
    if (!path || !path[0]) return -EINVAL;
    if (mode == 1) {
        struct stat st;
        if (stat(path, &st) != 0) return -errno;
        if (!S_ISREG(st.st_mode)) return -EACCES;
        return access(path, X_OK) == 0 ? 0 : -errno;
    }
    int amode = (mode == 0) ? F_OK : (mode == 2) ? W_OK : -1;
    if (amode < 0) return -EINVAL;
    return access(path, amode) == 0 ? 0 : -errno;
}

void *thea_sys_realpath(const char *path) {
    if (!path || !path[0]) return sys_buf_from_bytes("", 0, -EINVAL);
    char *owned = realpath(path, NULL);
    if (!owned) return sys_buf_from_bytes(path, (int64_t)strlen(path), -errno);
    struct thea_sys_buf *res = sys_buf_from_bytes(owned, (int64_t)strlen(owned), 0);
    free(owned);
    return res;
}

void *thea_sys_self_exe(void) {
#if defined(__APPLE__)
    uint32_t cap = 1024;
    char *raw = malloc((size_t)cap + 1u);
    if (!raw) thea_sys_oom();
    for (;;) {
        uint32_t sz = cap;
        if (_NSGetExecutablePath(raw, &sz) == 0) {
            raw[cap] = '\0';
            break;
        }
        uint32_t next_cap = sz > cap ? sz : (cap * 2u);
        if (next_cap > 64u * 1024u * 1024u) {
            free(raw);
            return sys_buf_new(-ENAMETOOLONG);
        }
        char *next = realloc(raw, (size_t)next_cap + 1u);
        if (!next) {
            free(raw);
            thea_sys_oom();
        }
        raw = next;
        cap = next_cap;
    }
    char *resolved = realpath(raw, NULL);
    if (resolved) {
        struct thea_sys_buf *res = sys_buf_from_bytes(resolved, (int64_t)strlen(resolved), 0);
        free(resolved);
        free(raw);
        return res;
    }
    int e = errno;
    free(raw);
    return sys_buf_new(-e);
#else
    size_t cap = 1024;
    char *buf = malloc(cap);
    if (!buf) thea_sys_oom();
    for (;;) {
        ssize_t n = readlink("/proc/self/exe", buf, cap);
        if (n < 0) {
            int e = errno;
            free(buf);
            return sys_buf_new(-e);
        }
        if ((size_t)n < cap) {
            buf[n] = '\0';
            struct thea_sys_buf *res = sys_buf_from_bytes(buf, (int64_t)n, 0);
            free(buf);
            return res;
        }
        if (cap >= 64u * 1024u * 1024u) {
            free(buf);
            return sys_buf_new(-ENAMETOOLONG);
        }
        cap *= 2;
        char *next = realloc(buf, cap);
        if (!next) {
            free(buf);
            thea_sys_oom();
        }
        buf = next;
    }
#endif
}

int32_t thea_sys_stdio_redirect_stdout_to_stderr(void) {
    fflush(stdout);
    int saved = fcntl(STDOUT_FILENO, F_DUPFD_CLOEXEC, STDERR_FILENO + 1);
    if (saved < 0) return -errno;
    int rc;
    do { rc = dup2(STDERR_FILENO, STDOUT_FILENO); } while (rc < 0 && errno == EINTR);
    if (rc < 0) {
        int e = errno;
        close(saved);
        return -e;
    }
    return (int32_t)saved;
}

int32_t thea_sys_stdio_restore_stdout(int32_t saved_fd) {
    if (saved_fd < 0) return -EINVAL;
    if (saved_fd == STDOUT_FILENO) return 0;
    fflush(stdout);
    int rc;
    do { rc = dup2((int)saved_fd, STDOUT_FILENO); } while (rc < 0 && errno == EINTR);
    int e = rc < 0 ? errno : 0;
    if (close((int)saved_fd) < 0 && !e) e = errno;
    return e ? -e : 0;
}

/* ============================================================================
 * Filesystem & Streaming File Handles
 * ============================================================================ */
int32_t thea_sys_fs_exists(const char *path) {
    struct stat st;
    return (path && stat(path, &st) == 0) ? 1 : 0;
}
static int thea_valid_temp_prefix(const char *prefix) {
    if (!prefix || !prefix[0]) return 1;
    size_t len = strlen(prefix);
    if (len > 128) return 0;
    if (strcmp(prefix, ".") == 0 || strstr(prefix, "..") != NULL) return 0;
    for (size_t i = 0; i < len; ++i) {
        unsigned char c = (unsigned char)prefix[i];
        if (c == '/' || c == '\\' || c < 32 || c == 127) return 0;
    }
    return 1;
}

void *thea_sys_fs_stat(const char *path) {
    struct stat st;
    if (!path) return sys_buf_new(-EINVAL);
    if (stat(path, &st) != 0) return sys_buf_new(-errno);
    struct thea_sys_buf *b = sys_buf_new(0);
    b->code = S_ISREG(st.st_mode) ? 1 : (S_ISDIR(st.st_mode) ? 2 : 3);
    b->len = (int64_t)st.st_size;
#if defined(__APPLE__)
    b->extra_len = (int64_t)st.st_mtimespec.tv_sec * 1000000000LL + (int64_t)st.st_mtimespec.tv_nsec;
#else
    b->extra_len = (int64_t)st.st_mtim.tv_sec * 1000000000LL + (int64_t)st.st_mtim.tv_nsec;
#endif
    b->sig = (int32_t)(st.st_mode & 07777);
    return b;
}

void *thea_sys_lstat(const char *path) {
    struct stat st;
    if (!path || !path[0]) return sys_buf_new(-EINVAL);
    if (lstat(path, &st) != 0) return sys_buf_new(-errno);
    struct thea_sys_buf *b = sys_buf_new(0);
    b->code = S_ISLNK(st.st_mode) ? 4 : (S_ISREG(st.st_mode) ? 1 : (S_ISDIR(st.st_mode) ? 2 : 3));
    b->len = (int64_t)st.st_size;
#if defined(__APPLE__)
    b->extra_len = (int64_t)st.st_mtimespec.tv_sec * 1000000000LL + (int64_t)st.st_mtimespec.tv_nsec;
#else
    b->extra_len = (int64_t)st.st_mtim.tv_sec * 1000000000LL + (int64_t)st.st_mtim.tv_nsec;
#endif
    b->sig = (int32_t)(st.st_mode & 07777);
    return b;
}

void *thea_sys_mkdtemp(const char *prefix) {
    if (!thea_valid_temp_prefix(prefix)) return sys_buf_new(-EINVAL);
    const char *pref = (prefix && prefix[0]) ? prefix : "thea-";
    const char *tmp = getenv("TMPDIR");
    if (!tmp || !tmp[0]) tmp = "/tmp";
    size_t tlen = strlen(tmp);
    while (tlen > 1 && tmp[tlen - 1] == '/') tlen--;
    size_t plen = strlen(pref);
    size_t cap = tlen + 1 + plen + 7;
    char *tmpl = malloc(cap);
    if (!tmpl) thea_sys_oom();
    if (tlen == 1 && tmp[0] == '/') {
        snprintf(tmpl, cap, "/%sXXXXXX", pref);
    } else {
        snprintf(tmpl, cap, "%.*s/%sXXXXXX", (int)tlen, tmp, pref);
    }
    if (!mkdtemp(tmpl)) {
        int e = errno;
        free(tmpl);
        return sys_buf_new(-e);
    }
    struct thea_sys_buf *res = sys_buf_from_bytes(tmpl, (int64_t)strlen(tmpl), 0);
    free(tmpl);
    return res;
}
int32_t thea_sys_fs_mkdir(const char *path, int32_t recursive) {
    if (!path || !path[0]) return -EINVAL;
    if (!recursive) {
        if (mkdir(path, 0755) == 0) return 0;
        return -errno;
    }
    size_t len = strlen(path);
    char *tmp = malloc(len + 1);
    if (!tmp) thea_sys_oom();
    memcpy(tmp, path, len + 1);
    while (len > 1 && tmp[len - 1] == '/') tmp[--len] = '\0';
    for (char *p = tmp + 1; *p; ++p) {
        if (*p == '/') {
            *p = '\0';
            if (mkdir(tmp, 0755) != 0 && errno != EEXIST) {
                int e = errno;
                free(tmp);
                return -e;
            }
            *p = '/';
        }
    }
    int rc = 0;
    if (mkdir(tmp, 0755) != 0 && errno != EEXIST) rc = -errno;
    free(tmp);
    return rc;
}
int32_t thea_sys_fs_remove(const char *path) {
    if (!path) return -EINVAL;
    if (unlink(path) == 0) return 0;
    if (errno == EISDIR || errno == EPERM) {
        if (rmdir(path) == 0) return 0;
    }
    return -errno;
}
static int remove_all_rec(const char *path) {
    struct stat st;
    if (lstat(path, &st) != 0) return -errno;
    if (!S_ISDIR(st.st_mode)) {
        return unlink(path) == 0 ? 0 : -errno;
    }
    DIR *dir = opendir(path);
    if (!dir) return -errno;
    struct dirent *ent;
    int rc = 0;
    while ((ent = readdir(dir)) != NULL) {
        if (strcmp(ent->d_name, ".") == 0 || strcmp(ent->d_name, "..") == 0) continue;
        size_t plen = strlen(path);
        size_t nlen = strlen(ent->d_name);
        char *child = malloc(plen + nlen + 2);
        if (!child) thea_sys_oom();
        memcpy(child, path, plen);
        child[plen] = '/';
        memcpy(child + plen + 1, ent->d_name, nlen + 1);
        rc = remove_all_rec(child);
        free(child);
        if (rc != 0) break;
    }
    closedir(dir);
    if (rc != 0) return rc;
    return rmdir(path) == 0 ? 0 : -errno;
}
int32_t thea_sys_fs_remove_all(const char *path) {
    if (!path) return -EINVAL;
    return remove_all_rec(path);
}
int32_t thea_sys_fs_rename(const char *old_path, const char *new_path) {
    if (!old_path || !new_path) return -EINVAL;
    return rename(old_path, new_path) == 0 ? 0 : -errno;
}
int32_t thea_sys_fs_symlink(const char *target, const char *link_path, int32_t is_dir) {
    (void)is_dir;
    if (!target || !target[0] || !link_path || !link_path[0]) return -EINVAL;
    return symlink(target, link_path) == 0 ? 0 : -errno;
}
void *thea_sys_fs_readlink(const char *path) {
    if (!path || !path[0]) return sys_buf_new(-EINVAL);
    size_t cap = 1024;
    char *buf = malloc(cap);
    if (!buf) thea_sys_oom();
    for (;;) {
        ssize_t n = readlink(path, buf, cap);
        if (n < 0) {
            int e = errno;
            free(buf);
            return sys_buf_new(-e);
        }
        if ((size_t)n < cap) {
            buf[n] = '\0';
            struct thea_sys_buf *res = sys_buf_from_bytes(buf, (int64_t)n, 0);
            free(buf);
            return res;
        }
        if (cap >= 64u * 1024u * 1024u) {
            free(buf);
            return sys_buf_new(-ENAMETOOLONG);
        }
        cap *= 2;
        char *next = realloc(buf, cap);
        if (!next) {
            free(buf);
            thea_sys_oom();
        }
        buf = next;
    }
}
int32_t thea_sys_fs_samefile(const char *a, const char *b) {
    if (!a || !a[0] || !b || !b[0]) return -EINVAL;
    struct stat sa, sb;
    if (stat(a, &sa) != 0 || stat(b, &sb) != 0) return 0;
    return (sa.st_dev == sb.st_dev && sa.st_ino == sb.st_ino) ? 1 : 0;
}
int32_t thea_sys_fs_make_writable(const char *path) {
    if (!path || !path[0]) return -EINVAL;
    struct stat st;
    if (lstat(path, &st) != 0) return -errno;
    if (S_ISLNK(st.st_mode)) return 0;
    mode_t add = S_ISDIR(st.st_mode) ? (mode_t)0700 : (mode_t)0200;
    return chmod(path, (st.st_mode & 07777) | add) == 0 ? 0 : -errno;
}
int32_t thea_sys_fs_chmod_exec(const char *path) {
    if (!path || !path[0]) return -EINVAL;
    struct stat st;
    if (stat(path, &st) != 0) return -errno;
    return chmod(path, (st.st_mode & 07777) | (mode_t)0111) == 0 ? 0 : -errno;
}
void *thea_sys_fs_list_dir(const char *path) {
    if (!path) return sys_buf_new(-EINVAL);
    DIR *dir = opendir(path);
    if (!dir) return sys_buf_new(-errno);
    size_t cap = 512, len = 0;
    char *buf = malloc(cap);
    if (!buf) thea_sys_oom();
    struct dirent *ent;
    while ((ent = readdir(dir)) != NULL) {
        if (strcmp(ent->d_name, ".") == 0 || strcmp(ent->d_name, "..") == 0) continue;
        size_t nlen = strlen(ent->d_name);
        while (len + nlen + 2 > cap) {
            cap *= 2;
            char *next = realloc(buf, cap);
            if (!next) thea_sys_oom();
            buf = next;
        }
        memcpy(buf + len, ent->d_name, nlen);
        len += nlen;
        buf[len++] = '\0';
    }
    closedir(dir);
    struct thea_sys_buf *res = sys_buf_from_bytes(buf, (int64_t)len, 0);
    free(buf);
    return res;
}
void *thea_sys_fs_cwd(void) {
    size_t cap = 1024;
    char *buf = malloc(cap);
    if (!buf) thea_sys_oom();
    while (!getcwd(buf, cap)) {
        if (errno == ERANGE) {
            cap *= 2;
            char *next = realloc(buf, cap);
            if (!next) thea_sys_oom();
            buf = next;
        } else {
            int e = errno;
            free(buf);
            return sys_buf_new(-e);
        }
    }
    struct thea_sys_buf *res = sys_buf_from_bytes(buf, (int64_t)strlen(buf), 0);
    free(buf);
    return res;
}
void *thea_sys_fs_temp_dir(void) {
    const char *t = getenv("TMPDIR");
    if (!t || !t[0]) t = "/tmp";
    size_t len = strlen(t);
    while (len > 1 && t[len - 1] == '/') len--;
    return sys_buf_from_bytes(t, (int64_t)len, 0);
}

/* Streaming file descriptors */
int64_t thea_sys_file_open(const char *path, int32_t mode) {
    if (!path) return -EINVAL;
    int flags = O_RDONLY;
    if (mode == 1) flags = O_WRONLY | O_CREAT | O_TRUNC;
    else if (mode == 2) flags = O_WRONLY | O_CREAT | O_APPEND;
    else if (mode == 3) flags = O_RDWR | O_CREAT;
    else if (mode == 4) flags = O_RDONLY | O_NONBLOCK;
    int fd;
    do { fd = open(path, flags | O_CLOEXEC, 0644); } while (fd < 0 && errno == EINTR);
    if (fd < 0) return -errno;
    return (int64_t)fd;
}
int64_t thea_sys_file_size(int64_t fd) {
    if (fd < 0 || fd > INT32_MAX) return -EINVAL;
    struct stat st;
    int rc;
    do { rc = fstat((int)fd, &st); } while (rc < 0 && errno == EINTR);
    if (rc < 0) return -errno;
    if (!S_ISREG(st.st_mode)) return -ESPIPE;
    return st.st_size < 0 ? -EOVERFLOW : (int64_t)st.st_size;
}

/* A sequential stream can return a short chunk; a positional read fills
 * its captured regular-file range or fails. Neither copies the payload
 * through a second native staging allocation before Thea takes its copy. */
static void *sys_file_read_part(int64_t fd, int64_t offset, int64_t count, int positional) {
    if (fd < 0 || fd > INT32_MAX || offset < 0 || count < 0) return sys_buf_new(-EINVAL);
    if (positional) {
        if (count > 64 * 1024 * 1024) return sys_buf_new(-EFBIG);
        int64_t size = thea_sys_file_size(fd);
        if (size < 0) return sys_buf_new((int32_t)size);
        if (offset >= size) count = 0;
        else if (count > size - offset) count = size - offset;
    }
    struct thea_sys_buf *out = sys_buf_new(0);
    if (!count) return out;
    out->data = malloc((size_t)count + 1);
    if (!out->data) { out->status = -ENOMEM; return out; }
    while (out->len < count) {
        size_t remaining = (size_t)(count - out->len);
        char *dest = out->data + out->len;
        ssize_t n = positional ? pread((int)fd, dest, remaining, (off_t)(offset + out->len))
                               : read((int)fd, dest, remaining);
        if (n < 0 && errno == EINTR) continue;
        if (n < 0 || (positional && n == 0)) {
            out->status = n < 0 ? -errno : -EIO;
            out->len = 0;
            break;
        }
        out->len += (int64_t)n;
        if (!positional) break;
    }
    out->data[out->len] = '\0';
    return out;
}
void *thea_sys_file_read(int64_t fd, int64_t max_bytes) {
    return sys_file_read_part(fd, 0, max_bytes, 0);
}
void *thea_sys_file_read_at(int64_t fd, int64_t offset, int64_t max_bytes) {
    return sys_file_read_part(fd, offset, max_bytes, 1);
}
int64_t thea_sys_file_write(int64_t fd, const char *data, int64_t len) {
    if (fd < 0 || len < 0) return -EINVAL;
    int rc = write_all_fd((int)fd, data, len);
    return rc < 0 ? (int64_t)rc : len;
}
/* Pin the destination directory once. The private temporary name is
 * exclusive, independent of basename length and never opened via symlinks.
 * All fallible payload operations finish before the single publication point.
 * Success promises atomic visibility, not directory durability after a crash. */
int64_t thea_sys_file_write_atomic(const char *path, const char *data, int64_t len) {
    if (!path || !*path || len < 0 || (len && !data)) return -EINVAL;
    const char *slash = strrchr(path, '/');
    const char *name = slash ? slash + 1 : path;
    if (!*name || !strcmp(name, ".") || !strcmp(name, "..")) return -EINVAL;
    char *parent = slash ? strndup(path, (size_t)(name - path)) : strdup(".");
    if (!parent) return -ENOMEM;
    int dir = open(parent, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    int error = dir < 0 ? errno : 0;
    free(parent);
    if (dir < 0) return -error;

    /* Do not replace a device, pipe or socket with a regular file. As for
     * rename itself, callers must control writers in the parent directory. */
    struct stat existing;
    if (fstatat(dir, name, &existing, AT_SYMLINK_NOFOLLOW) == 0) {
        if (!S_ISREG(existing.st_mode) && !S_ISLNK(existing.st_mode))
            error = S_ISDIR(existing.st_mode) ? EISDIR : EINVAL;
    } else if (errno != ENOENT) {
        error = errno;
    }
    if (error) { close(dir); return -error; }

    char temp[32];
    int fd = -1;
    for (int attempt = 0; attempt < 16; ++attempt) {
        uint64_t nonce;
#ifdef __APPLE__
        arc4random_buf(&nonce, sizeof nonce);
#else
        if (getentropy(&nonce, sizeof nonce) < 0) { error = errno; break; }
#endif
        snprintf(temp, sizeof temp, ".thea-%016llx", (unsigned long long)nonce);
        if (!strcmp(temp, name)) continue;
        fd = openat(dir, temp, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0600);
        if (fd >= 0) break;
        if (errno != EEXIST) { error = errno; break; }
    }
    if (fd < 0) {
        close(dir);
        return error ? -error : -EEXIST;
    }
    error = -write_all_fd(fd, data, len);
    if (!error) {
        int rc;
        do { rc = fsync(fd); } while (rc < 0 && errno == EINTR);
        if (rc < 0) error = errno;
    }
    /* Never retry close: another thread may already have reused the fd. */
    if (close(fd) < 0 && !error) error = errno;
    if (!error && renameat(dir, temp, dir, name) < 0) error = errno;
    if (error) unlinkat(dir, temp, 0);
    close(dir);
    return error ? -error : len;
}
int64_t thea_sys_file_seek(int64_t fd, int64_t offset, int32_t whence) {
    if (fd < 0) return -EINVAL;
    int w = whence == 1 ? SEEK_CUR : (whence == 2 ? SEEK_END : SEEK_SET);
    off_t pos = lseek((int)fd, (off_t)offset, w);
    if (pos < 0) return -errno;
    return (int64_t)pos;
}
int32_t thea_sys_file_flush(int64_t fd) {
    if (fd < 0) return -EINVAL;
    return fsync((int)fd) == 0 ? 0 : -errno;
}
int32_t thea_sys_file_close(int64_t fd) {
    if (fd < 0) return -EINVAL;
    return close((int)fd) == 0 ? 0 : -errno;
}

/* ============================================================================
 * Environment
 * ============================================================================ */
void *thea_sys_env_get(const char *name) {
    if (!name || !name[0]) return sys_buf_new(0);
    const char *val = getenv(name);
    if (!val) return sys_buf_new(0); /* status 0 = missing */
    return sys_buf_from_bytes(val, (int64_t)strlen(val), 1); /* status 1 = present */
}
int32_t thea_sys_env_set(const char *name, const char *value) {
    if (!name || !name[0] || !value) return -EINVAL;
    return setenv(name, value, 1) == 0 ? 0 : -errno;
}
int32_t thea_sys_env_unset(const char *name) {
    if (!name || !name[0]) return -EINVAL;
    return unsetenv(name) == 0 ? 0 : -errno;
}
void *thea_sys_env_all(void) {
#if defined(__APPLE__)
    char **envp = *_NSGetEnviron();
#else
    char **envp = environ;
#endif
    size_t cap = 1024, len = 0;
    char *buf = malloc(cap);
    if (!buf) thea_sys_oom();
    if (envp) {
        for (size_t i = 0; envp[i]; ++i) {
            size_t elen = strlen(envp[i]);
            while (len + elen + 2 > cap) {
                cap *= 2;
                char *next = realloc(buf, cap);
                if (!next) thea_sys_oom();
                buf = next;
            }
            memcpy(buf + len, envp[i], elen);
            len += elen;
            buf[len++] = '\0';
        }
    }
    struct thea_sys_buf *res = sys_buf_from_bytes(buf, (int64_t)len, 0);
    free(buf);
    return res;
}

/* ============================================================================
 * Time & CSPRNG
 * ============================================================================ */
int64_t thea_sys_time_unix_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    return (int64_t)ts.tv_sec * 1000000000LL + (int64_t)ts.tv_nsec;
}
int64_t thea_sys_time_monotonic_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (int64_t)ts.tv_sec * 1000000000LL + (int64_t)ts.tv_nsec;
}
int32_t thea_sys_time_sleep_ms(int64_t ms) {
    if (ms <= 0) return 0;
    struct timespec req, rem;
    req.tv_sec = (time_t)(ms / 1000);
    req.tv_nsec = (long)((ms % 1000) * 1000000L);
    while (nanosleep(&req, &rem) == -1 && errno == EINTR) {
        req = rem;
    }
    return 0;
}
void *thea_sys_rand_bytes(int64_t count) {
    if (count < 0 || count > 64 * 1024 * 1024) return sys_buf_new(-EINVAL);
    struct thea_sys_buf *b = sys_buf_new(0);
    b->data = malloc((size_t)count + 1);
    if (!b->data) thea_sys_oom();
    b->len = count;
    b->data[count] = '\0';
    if (count > 0) {
#if defined(__APPLE__)
        arc4random_buf(b->data, (size_t)count);
#else
        int64_t off = 0;
        int err = 0;
        while (off < count) {
            ssize_t n = getrandom(b->data + off, (size_t)(count - off), 0);
            if (n > 0) {
                off += (int64_t)n;
                continue;
            }
            if (n < 0 && errno == EINTR) continue;
            err = (n < 0 && errno != 0) ? errno : EIO;
            int fd = open("/dev/urandom", O_RDONLY | O_CLOEXEC);
            if (fd < 0) {
                err = errno ? errno : err;
                break;
            }
            err = 0;
            while (off < count) {
                n = read(fd, b->data + off, (size_t)(count - off));
                if (n > 0) {
                    off += (int64_t)n;
                    continue;
                }
                if (n < 0 && errno == EINTR) continue;
                err = (n < 0 && errno != 0) ? errno : EIO;
                break;
            }
            close(fd);
            break;
        }
        if (off < count) {
            free(b->data);
            b->data = NULL;
            b->len = 0;
            b->status = -(err ? err : EIO);
            return b;
        }
#endif
    }
    return b;
}

/* ============================================================================
 * Subprocess capture / env / cwd / kill
 * ============================================================================ */
static char **split_nul_vector(const char *buf, int64_t len, const char *prepend_exe) {
    size_t count = prepend_exe ? 1 : 0;
    int64_t pos = 0;
    while (pos < len) {
        count++;
        while (pos < len && buf[pos] != '\0') pos++;
        pos++;
    }
    char **vec = calloc(count + 1, sizeof(char *));
    if (!vec) thea_sys_oom();
    size_t idx = 0;
    if (prepend_exe) {
        vec[idx++] = strdup(prepend_exe);
    }
    pos = 0;
    while (pos < len) {
        const char *start = buf + pos;
        int64_t end = pos;
        while (end < len && buf[end] != '\0') end++;
        size_t slen = (size_t)(end - pos);
        char *copy = malloc(slen + 1);
        if (!copy) thea_sys_oom();
        memcpy(copy, start, slen);
        copy[slen] = '\0';
        vec[idx++] = copy;
        pos = end + 1;
    }
    vec[idx] = NULL;
    return vec;
}
static void free_str_vec(char **vec) {
    if (!vec) return;
    for (size_t i = 0; vec[i]; ++i) free(vec[i]);
    free(vec);
}
static void append_grow(char **buf, size_t *len, size_t *cap, const char *src, size_t n) {
    if (n == 0) return;
    while (*len + n + 1 > *cap) {
        *cap = (*cap == 0) ? 4096 : (*cap * 2);
        char *next = realloc(*buf, *cap);
        if (!next) thea_sys_oom();
        *buf = next;
    }
    memcpy(*buf + *len, src, n);
    *len += n;
    (*buf)[*len] = '\0';
}

/* All capture pipe ends are private to the exec. O_CLOEXEC is atomic on
 * Linux. Keep the Darwin fallback serialized against our other fork paths. */
#if defined(__APPLE__)
static pthread_mutex_t proc_fork_lock = PTHREAD_MUTEX_INITIALIZER;
#endif

static void proc_close(int *fd) {
    if (*fd >= 0) {
        close(*fd);
        *fd = -1;
    }
}

static int proc_pipe(int ends[2]) {
#if defined(__APPLE__)
    if (pipe(ends) != 0) return errno;
#else
    if (pipe2(ends, O_CLOEXEC) != 0) return errno;
#endif
    for (int i = 0; i < 2; ++i) {
        /* dup2 below must not overwrite another pipe's original descriptor
         * when the caller closed one or more standard descriptors. */
        if (ends[i] <= STDERR_FILENO) {
            int fd = fcntl(ends[i], F_DUPFD_CLOEXEC, STDERR_FILENO + 1);
            if (fd < 0) break;
            close(ends[i]);
            ends[i] = fd;
        } else if (fcntl(ends[i], F_SETFD, FD_CLOEXEC) < 0) {
            break;
        }
        if (i == 1) return 0;
    }
    int e = errno;
    proc_close(&ends[0]);
    proc_close(&ends[1]);
    return e;
}

static int proc_nonblocking(int fd) {
    int flags = fcntl(fd, F_GETFL);
    return flags >= 0 && fcntl(fd, F_SETFL, flags | O_NONBLOCK) == 0 ? 0 : errno;
}

static void proc_exec_failure(int fd, int e) {
    ssize_t n;
    do { n = write(fd, &e, sizeof(e)); } while (n < 0 && errno == EINTR);
    _exit(127);
}

static pid_t proc_wait(pid_t pid, int *status, int options) {
    pid_t result;
    do { result = waitpid(pid, status, options); } while (result < 0 && errno == EINTR);
    return result;
}

static void proc_stop(pid_t pid, int grouped) {
    /* Probe without reaping: a retained child PID cannot get reused before
     * the signals. Do not signal if another host wait already consumed it. */
    siginfo_t info;
    int rc;
    do { rc = waitid(P_PID, (id_t)pid, &info, WEXITED | WNOHANG | WNOWAIT); }
    while (rc < 0 && errno == EINTR);
    if (rc != 0) return;
    if (grouped) (void)kill(-pid, SIGKILL);
    (void)kill(pid, SIGKILL);
}

struct capture_stream {
    int fd;
    char *data;
    size_t used;
    size_t capacity;
    size_t limit;
};

/* Preserve each stream's byte prefix and check one byte beyond the limit.
 * No growth of the retained allocation beyond limit + one NUL byte. */
static int proc_read_output(struct capture_stream *s, int *exceeded) {
    char bytes[4096];
    size_t available = s->limit - s->used;
    size_t wanted = available < sizeof(bytes) ? available + 1 : sizeof(bytes);
    ssize_t n = read(s->fd, bytes, wanted);
    if (n == 0) {
        proc_close(&s->fd);
        return 0;
    }
    if (n < 0)
        return errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR ? 0 : errno;
    size_t keep = (size_t)n > available ? available : (size_t)n;
    if (keep) {
        size_t needed = s->used + keep + 1, max = s->limit + 1;
        if (needed > s->capacity) {
            size_t next = s->capacity ? s->capacity : (max < 4096 ? max : 4096);
            while (next < needed) next = next > max / 2 ? max : next * 2;
            char *data = realloc(s->data, next);
            if (!data) return ENOMEM;
            s->data = data;
            s->capacity = next;
        }
        memcpy(s->data + s->used, bytes, keep);
        s->used += keep;
        s->data[s->used] = '\0';
    }
    if ((size_t)n > keep) *exceeded = 1;
    return 0;
}

static int64_t proc_clock_ms(void) {
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) < 0) return -1;
    return (int64_t)now.tv_sec * INT64_C(1000) + now.tv_nsec / 1000000;
}

/* Return negative errno on setup/IO failure, 1/2 for exit/signal, and an
 * independent capture reason (0 complete, 1 deadline, 2 output limit). */
static struct thea_sys_buf *proc_run(const char *exe, const char *argv_buf, int64_t argv_len,
                        const char *env_buf, int64_t env_len, int32_t has_env,
                        const char *cwd, const char *stdin_data, int64_t stdin_len,
                        int64_t timeout_ms, size_t stdout_limit, size_t stderr_limit) {
    if (!exe || !exe[0] || stdin_len < 0) return sys_buf_new(-EINVAL);
    int64_t deadline = 0;
    if (timeout_ms) {
        int64_t now = proc_clock_ms();
        if (now < 0) return sys_buf_new(-errno);
        deadline = now + timeout_ms;
    }
    int in[2] = {-1, -1}, out[2] = {-1, -1}, err[2] = {-1, -1}, exec[2] = {-1, -1};
    char **argv = split_nul_vector(argv_buf, argv_len, exe);
    char **envp = has_env ? split_nul_vector(env_buf, env_len, NULL) : NULL;
    pid_t pid = -1;
    int error;
#if defined(__APPLE__)
    pthread_mutex_lock(&proc_fork_lock);
#endif
    if ((error = proc_pipe(in)) == 0 &&
        (error = proc_pipe(out)) == 0 &&
        (error = proc_pipe(err)) == 0 &&
        (error = proc_pipe(exec)) == 0 &&
        (error = proc_nonblocking(in[1])) == 0 &&
        (error = proc_nonblocking(out[0])) == 0 &&
        (error = proc_nonblocking(err[0])) == 0 &&
        (error = proc_nonblocking(exec[0])) == 0) {
#ifdef F_SETNOSIGPIPE
        if (fcntl(in[1], F_SETNOSIGPIPE, 1) < 0) error = errno;
#endif
        if (!error && (pid = fork()) < 0) error = errno;
    }
    if (pid == 0) {
        if (timeout_ms && setpgid(0, 0) < 0) proc_exec_failure(exec[1], errno);
        if (dup2(in[0], STDIN_FILENO) < 0 ||
            dup2(out[1], STDOUT_FILENO) < 0 ||
            dup2(err[1], STDERR_FILENO) < 0)
            proc_exec_failure(exec[1], errno);
        close(in[0]); close(in[1]); close(out[0]); close(out[1]);
        close(err[0]); close(err[1]); close(exec[0]);
        if (cwd && cwd[0] && chdir(cwd) < 0) proc_exec_failure(exec[1], errno);
        if (has_env) execve(exe, argv, envp); else execv(exe, argv);
        proc_exec_failure(exec[1], errno);
    }
#if defined(__APPLE__)
    pthread_mutex_unlock(&proc_fork_lock);
#endif
    free_str_vec(argv);
    free_str_vec(envp);
    proc_close(&in[0]); proc_close(&out[1]); proc_close(&err[1]); proc_close(&exec[1]);
    if (pid < 0) {
        proc_close(&in[1]); proc_close(&out[0]); proc_close(&err[0]); proc_close(&exec[0]);
        return sys_buf_new(-error);
    }

    /* Parent and child may race to isolate the group; the child's own
     * setpgid failure still travels over the exec error pipe. */
    int grouped = timeout_ms && (setpgid(pid, pid) == 0 || getpgid(pid) == pid);
    if (!stdin_len) proc_close(&in[1]);
#ifndef F_SETNOSIGPIPE
    sigset_t pipe_set, old_set, pending;
    int masked = 0, consume_pipe = 0, got_epipe = 0;
    if (in[1] >= 0) {
        sigemptyset(&pipe_set);
        sigaddset(&pipe_set, SIGPIPE);
        error = pthread_sigmask(SIG_BLOCK, &pipe_set, &old_set);
        masked = !error;
        if (masked && !sigismember(&old_set, SIGPIPE) &&
            sigpending(&pending) == 0 && !sigismember(&pending, SIGPIPE))
            consume_pipe = 1;
    }
#endif
    struct capture_stream streams[2] = {
        {.fd = out[0], .limit = stdout_limit},
        {.fd = err[0], .limit = stderr_limit},
    };
    int stop = 0, reaped = 0, wstatus = 0;
    size_t exec_seen = 0;
    int exec_error = 0;
    int64_t in_offset = 0;
    while (!error && !stop && !reaped) {
        int wait_ms = -1;
        if (timeout_ms) {
            int64_t now = proc_clock_ms();
            if (now < 0) { error = errno; break; }
            if (now >= deadline) { stop = 1; break; }
            wait_ms = (int)(deadline - now);
        }
        struct pollfd fds[4] = {
            {.fd = in[1], .events = POLLOUT},
            {.fd = streams[0].fd, .events = POLLIN},
            {.fd = streams[1].fd, .events = POLLIN},
            {.fd = exec[0], .events = POLLIN},
        };
        int open = 0;
        for (int i = 0; i < 4; ++i) open |= fds[i].fd >= 0;
        if (!open) {
            pid_t waited;
            if (timeout_ms) {
                /* Retry EINTR against the outer absolute deadline, not an
                 * unbounded retry loop. */
                waited = waitpid(pid, &wstatus, WNOHANG);
                if (waited < 0 && errno == EINTR) continue;
            } else {
                waited = proc_wait(pid, &wstatus, 0);
            }
            if (waited < 0) { error = errno; break; }
            if (waited != 0) { reaped = 1; break; }
            /* POSIX has no portable waitable child FD. Bound this sleep
             * rather than doing a blocking wait after the streams close. */
            if (wait_ms > 8) wait_ms = 8;
        }
        int ready = poll(fds, 4, wait_ms);
        if (ready < 0) {
            if (errno == EINTR) continue;
            error = errno;
            break;
        }
        if (!ready) continue;
        if (fds[3].revents & (POLLIN | POLLHUP | POLLERR | POLLNVAL)) {
            ssize_t n = read(exec[0], (char *)&exec_error + exec_seen, sizeof(exec_error) - exec_seen);
            if (n > 0) exec_seen += (size_t)n;
            if (exec_seen == sizeof(exec_error)) {
                error = exec_error ? exec_error : EIO;
                break;
            }
            if (n == 0) {
                if (exec_seen) { error = EIO; break; }
                proc_close(&exec[0]);
            } else if (n < 0 && errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR) {
                error = errno;
                break;
            }
        }
        if (fds[0].revents & (POLLERR | POLLHUP | POLLNVAL)) {
            proc_close(&in[1]);
        } else if (fds[0].revents & POLLOUT) {
            size_t left = (size_t)(stdin_len - in_offset);
            size_t count = left < 4096 ? left : 4096;
            ssize_t n = write(in[1], stdin_data + in_offset, count);
            if (n > 0) {
                in_offset += n;
                if (in_offset == stdin_len) proc_close(&in[1]);
            } else if (n < 0 && errno == EPIPE) {
#ifndef F_SETNOSIGPIPE
                got_epipe = 1;
#endif
                proc_close(&in[1]);
            } else if (n < 0 && errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR) {
                error = errno;
                break;
            }
        }
        int exceeded = 0;
        for (int i = 0; i < 2 && !error; ++i)
            if (fds[i + 1].revents & (POLLIN | POLLHUP | POLLERR | POLLNVAL))
                error = proc_read_output(&streams[i], &exceeded);
        if (exceeded) stop = 2;
    }
#ifndef F_SETNOSIGPIPE
    if (masked) {
        if (consume_pipe && got_epipe) {
            const struct timespec zero = {0, 0};
            int signal;
            do { signal = sigtimedwait(&pipe_set, NULL, &zero); } while (signal < 0 && errno == EINTR);
        }
        (void)pthread_sigmask(SIG_SETMASK, &old_set, NULL);
    }
#endif
    proc_close(&in[1]); proc_close(&exec[0]);
    proc_close(&streams[0].fd); proc_close(&streams[1].fd);
    if (!reaped) {
        if (error || stop) proc_stop(pid, grouped);
        if (proc_wait(pid, &wstatus, 0) < 0 && !error) error = errno;
    }
    if (error) {
        free(streams[0].data); free(streams[1].data);
        return sys_buf_new(-error);
    }
    struct thea_sys_buf *result = sys_buf_new(WIFEXITED(wstatus) ? 1 : 2);
    result->code = WIFEXITED(wstatus) ? WEXITSTATUS(wstatus) : -1;
    result->sig = WIFSIGNALED(wstatus) ? WTERMSIG(wstatus) : 0;
    result->capture_end = stop;
    result->data = streams[0].data;
    result->len = (int64_t)streams[0].used;
    result->extra = streams[1].data;
    result->extra_len = (int64_t)streams[1].used;
    return result;
}

void *thea_sys_proc_run(const char *exe, const char *argv, int64_t argv_len,
                        const char *env, int64_t env_len, int32_t has_env,
                        const char *cwd, const char *input, int64_t input_len) {
    return proc_run(exe, argv, argv_len, env, env_len, has_env, cwd, input, input_len,
                    0, (size_t)INT64_MAX - 1, (size_t)INT64_MAX - 1);
}

void *thea_sys_proc_run_bounded(const char *exe, const char *argv, int64_t argv_len,
                        const char *env, int64_t env_len, int32_t has_env,
                        const char *cwd, const char *input, int64_t input_len,
                        int64_t timeout_ms, int64_t stdout_limit, int64_t stderr_limit) {
    if (timeout_ms < 1 || timeout_ms > INT32_MAX ||
        stdout_limit < 0 || stdout_limit > 64 * 1024 * 1024 ||
        stderr_limit < 0 || stderr_limit > 64 * 1024 * 1024)
        return sys_buf_new(-EINVAL);
    return proc_run(exe, argv, argv_len, env, env_len, has_env, cwd, input, input_len,
                    timeout_ms, (size_t)stdout_limit, (size_t)stderr_limit);
}

int64_t thea_sys_proc_spawn_pid(const char *exe, const char *argv_buf, int64_t argv_len,
                                const char *env_buf, int64_t env_len, int32_t has_env,
                                const char *cwd) {
    if (!exe || !exe[0]) return -EINVAL;
    int exec_pipe[2] = {-1, -1};
    char **argv = split_nul_vector(argv_buf, argv_len, exe);
    char **envp = has_env ? split_nul_vector(env_buf, env_len, NULL) : NULL;
#if defined(__APPLE__)
    pthread_mutex_lock(&proc_fork_lock);
#endif
    int error = proc_pipe(exec_pipe);
    pid_t pid = error ? -1 : fork();
    if (!error && pid < 0) error = errno;
    if (pid == 0) {
        close(exec_pipe[0]);
        if (cwd && cwd[0] && chdir(cwd) != 0) proc_exec_failure(exec_pipe[1], errno);
        if (has_env) execve(exe, argv, envp); else execv(exe, argv);
        proc_exec_failure(exec_pipe[1], errno);
    }
#if defined(__APPLE__)
    pthread_mutex_unlock(&proc_fork_lock);
#endif
    free_str_vec(argv); free_str_vec(envp);
    if (error) {
        proc_close(&exec_pipe[0]); proc_close(&exec_pipe[1]);
        return -error;
    }
    close(exec_pipe[1]);
    int exec_err = 0;
    ssize_t er;
    do { er = read(exec_pipe[0], &exec_err, sizeof(exec_err)); } while (er < 0 && errno == EINTR);
    close(exec_pipe[0]);
    if (er == (ssize_t)sizeof(exec_err) && exec_err != 0) {
        int st = 0;
        while (waitpid(pid, &st, 0) < 0 && errno == EINTR) {}
        return -exec_err;
    }
    return (int64_t)pid;
}
int32_t thea_sys_proc_kill_pid(int64_t pid, int32_t sig) {
    if (pid <= 0 || (int64_t)(pid_t)pid != pid) return -EINVAL;
    return kill((pid_t)pid, sig) == 0 ? 0 : -errno;
}
void *thea_sys_proc_wait_pid(int64_t pid, int32_t nohang) {
    if (pid <= 0) return sys_buf_new(-EINVAL);
    int wstatus = 0;
    pid_t rc;
    do {
        rc = waitpid((pid_t)pid, &wstatus, nohang ? WNOHANG : 0);
    } while (rc < 0 && errno == EINTR);
    if (rc < 0) return sys_buf_new(-errno);
    if (rc == 0) return sys_buf_new(0); /* still running */
    struct thea_sys_buf *res = sys_buf_new(0);
    if (WIFEXITED(wstatus)) {
        res->status = 1;
        res->code = WEXITSTATUS(wstatus);
    } else if (WIFSIGNALED(wstatus)) {
        res->status = 2;
        res->code = -1;
        res->sig = WTERMSIG(wstatus);
    }
    return res;
}

int32_t thea_sys_proc_exec(const char *exe, const char *argv_buf, int64_t argv_len) {
    if (!exe || !exe[0] || argv_len < 0 || (argv_len > 0 && !argv_buf)) return -EINVAL;
    fflush(NULL);
    char **argv = split_nul_vector(argv_buf, argv_len, exe);
    execv(exe, argv);
    int e = errno;
    free_str_vec(argv);
    return -e;
}

int64_t thea_sys_proc_run_inherit(const char *exe, const char *argv_buf, int64_t argv_len,
                                  const char *cwd) {
    if (!exe || !exe[0] || argv_len < 0 || (argv_len > 0 && !argv_buf)) return -EINVAL;
    fflush(NULL);
    int exec_pipe[2] = {-1, -1};
    char **argv = split_nul_vector(argv_buf, argv_len, exe);
#if defined(__APPLE__)
    pthread_mutex_lock(&proc_fork_lock);
#endif
    int error = proc_pipe(exec_pipe);
    pid_t pid = error ? -1 : fork();
    if (!error && pid < 0) error = errno;
    if (pid == 0) {
        close(exec_pipe[0]);
        if (cwd && cwd[0] && chdir(cwd) != 0) proc_exec_failure(exec_pipe[1], errno);
        execv(exe, argv);
        proc_exec_failure(exec_pipe[1], errno);
    }
#if defined(__APPLE__)
    pthread_mutex_unlock(&proc_fork_lock);
#endif
    free_str_vec(argv);
    if (error) {
        proc_close(&exec_pipe[0]);
        proc_close(&exec_pipe[1]);
        return -error;
    }
    close(exec_pipe[1]);
    int exec_err = 0;
    ssize_t er;
    do { er = read(exec_pipe[0], &exec_err, sizeof(exec_err)); } while (er < 0 && errno == EINTR);
    close(exec_pipe[0]);
    if (er == (ssize_t)sizeof(exec_err) && exec_err != 0) {
        int st = 0;
        while (waitpid(pid, &st, 0) < 0 && errno == EINTR) {}
        return -exec_err;
    }
    int wstatus = 0;
    pid_t waited;
    do { waited = waitpid(pid, &wstatus, 0); } while (waited < 0 && errno == EINTR);
    if (waited < 0) return -256 - errno;
    if (WIFEXITED(wstatus)) return (int64_t)((WEXITSTATUS(wstatus) & 0xFF) << 8);
    if (WIFSIGNALED(wstatus)) return (int64_t)(WTERMSIG(wstatus) & 0x7F);
    return -256 - EIO;
}

/* ============================================================================
 * Networking: DNS, TCP, UDP, Poll
 * ============================================================================ */
static void set_nosigpipe(int fd) {
#if defined(__APPLE__) && defined(SO_NOSIGPIPE)
    int one = 1;
    setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, sizeof(one));
#else
    (void)fd;
#endif
}

void *thea_sys_net_resolve(const char *host) {
    if (!host || !host[0]) return sys_buf_new(-EINVAL);
    struct addrinfo hints, *res = NULL;
    memset(&hints, 0, sizeof(hints));
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;
    int rc = getaddrinfo(host, NULL, &hints, &res);
    if (rc != 0) {
        const char *msg = gai_strerror(rc);
        return sys_buf_from_bytes(msg ? msg : "DNS resolution failed", (int64_t)strlen(msg ? msg : "DNS resolution failed"), -EHOSTUNREACH);
    }
    char *out = NULL;
    size_t len = 0, cap = 0;
    for (struct addrinfo *p = res; p; p = p->ai_next) {
        char ip[INET6_ADDRSTRLEN];
        const void *addr = NULL;
        if (p->ai_family == AF_INET) addr = &((struct sockaddr_in *)p->ai_addr)->sin_addr;
        else if (p->ai_family == AF_INET6) addr = &((struct sockaddr_in6 *)p->ai_addr)->sin6_addr;
        if (addr && inet_ntop(p->ai_family, addr, ip, sizeof(ip))) {
            size_t ilen = strlen(ip);
            append_grow(&out, &len, &cap, ip, ilen);
            char nul = '\0';
            append_grow(&out, &len, &cap, &nul, 1);
        }
    }
    freeaddrinfo(res);
    struct thea_sys_buf *b = sys_buf_from_bytes(out ? out : "", (int64_t)len, 0);
    free(out);
    return b;
}

int64_t thea_sys_tcp_connect(const char *host, int32_t port, int32_t timeout_ms) {
    if (!host || !host[0] || port < 1 || port > 65535) return -EINVAL;
    char port_str[16];
    snprintf(port_str, sizeof(port_str), "%d", port);
    struct addrinfo hints, *res = NULL;
    memset(&hints, 0, sizeof(hints));
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;
    int rc = getaddrinfo(host, port_str, &hints, &res);
    if (rc != 0 || !res) return -EHOSTUNREACH;
    int last_err = ECONNREFUSED;
    int fd = -1;
    for (struct addrinfo *p = res; p; p = p->ai_next) {
        fd = socket(p->ai_family, p->ai_socktype, p->ai_protocol);
        if (fd < 0) { last_err = errno; continue; }
        set_nosigpipe(fd);
        int flags = fcntl(fd, F_GETFL, 0);
        if (timeout_ms > 0 && flags >= 0) fcntl(fd, F_SETFL, flags | O_NONBLOCK);
        int cr = connect(fd, p->ai_addr, p->ai_addrlen);
        if (cr == 0) {
            if (timeout_ms > 0 && flags >= 0) fcntl(fd, F_SETFL, flags);
            break;
        }
        if (errno == EINPROGRESS && timeout_ms > 0) {
            struct pollfd pfd;
            pfd.fd = fd;
            pfd.events = POLLOUT;
            pfd.revents = 0;
            int pr;
            do { pr = poll(&pfd, 1, timeout_ms); } while (pr < 0 && errno == EINTR);
            if (pr > 0) {
                int so_err = 0;
                socklen_t slen = sizeof(so_err);
                getsockopt(fd, SOL_SOCKET, SO_ERROR, &so_err, &slen);
                if (so_err == 0) {
                    if (flags >= 0) fcntl(fd, F_SETFL, flags);
                    break;
                }
                last_err = so_err;
            } else if (pr == 0) {
                last_err = ETIMEDOUT;
            } else {
                last_err = errno;
            }
        } else {
            last_err = errno;
        }
        close(fd);
        fd = -1;
    }
    freeaddrinfo(res);
    if (fd < 0) return -last_err;
    return (int64_t)fd;
}

int64_t thea_sys_tcp_listen(const char *host, int32_t port, int32_t backlog) {
    if (port < 0 || port > 65535) return -EINVAL;
    if (backlog <= 0) backlog = 128;
    const char *bind_host = (host && host[0]) ? host : "127.0.0.1";
    char port_str[16];
    snprintf(port_str, sizeof(port_str), "%d", port);
    struct addrinfo hints, *res = NULL;
    memset(&hints, 0, sizeof(hints));
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;
    hints.ai_flags = AI_PASSIVE;
    int rc = getaddrinfo(bind_host, port_str, &hints, &res);
    if (rc != 0 || !res) return -EINVAL;
    int fd = -1, last_err = EADDRINUSE;
    for (struct addrinfo *p = res; p; p = p->ai_next) {
        fd = socket(p->ai_family, p->ai_socktype, p->ai_protocol);
        if (fd < 0) { last_err = errno; continue; }
        int one = 1;
        setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
        set_nosigpipe(fd);
        if (bind(fd, p->ai_addr, p->ai_addrlen) == 0 && listen(fd, backlog) == 0) {
            break;
        }
        last_err = errno;
        close(fd);
        fd = -1;
    }
    freeaddrinfo(res);
    return fd < 0 ? -last_err : (int64_t)fd;
}

int32_t thea_sys_sock_local_port(int64_t fd) {
    if (fd < 0) return -EINVAL;
    struct sockaddr_storage ss;
    socklen_t slen = sizeof(ss);
    if (getsockname((int)fd, (struct sockaddr *)&ss, &slen) != 0) return -errno;
    if (ss.ss_family == AF_INET) return (int32_t)ntohs(((struct sockaddr_in *)&ss)->sin_port);
    if (ss.ss_family == AF_INET6) return (int32_t)ntohs(((struct sockaddr_in6 *)&ss)->sin6_port);
    return -EAFNOSUPPORT;
}

int64_t thea_sys_tcp_accept(int64_t listener_fd, int32_t timeout_ms) {
    if (listener_fd < 0) return -EINVAL;
    if (timeout_ms >= 0) {
        struct pollfd pfd;
        pfd.fd = (int)listener_fd;
        pfd.events = POLLIN;
        pfd.revents = 0;
        int pr;
        do { pr = poll(&pfd, 1, timeout_ms); } while (pr < 0 && errno == EINTR);
        if (pr < 0) return -errno;
        if (pr == 0) return -ETIMEDOUT;
    }
    int cfd;
    do { cfd = accept((int)listener_fd, NULL, NULL); } while (cfd < 0 && errno == EINTR);
    if (cfd < 0) return -errno;
    set_nosigpipe(cfd);
    return (int64_t)cfd;
}

void *thea_sys_tcp_read(int64_t fd, int64_t max_bytes, int32_t timeout_ms) {
    if (fd < 0 || fd > (int64_t)INT_MAX || max_bytes < 0) return sys_buf_new(-EINVAL);
    if (max_bytes == 0) return sys_buf_from_bytes("", 0, 0);
    if (max_bytes > (int64_t)INT_MAX) max_bytes = (int64_t)INT_MAX;
    if (timeout_ms >= 0) {
        struct pollfd pfd;
        pfd.fd = (int)fd;
        pfd.events = POLLIN;
        pfd.revents = 0;
        int pr;
        do { pr = poll(&pfd, 1, timeout_ms); } while (pr < 0 && errno == EINTR);
        if (pr < 0) return sys_buf_new(-errno);
        if (pr == 0) return sys_buf_new(-ETIMEDOUT);
    }
    char *buf = malloc((size_t)max_bytes + 1);
    if (!buf) thea_sys_oom();
    ssize_t n;
    do { n = recv((int)fd, buf, (size_t)max_bytes, 0); } while (n < 0 && errno == EINTR);
    if (n < 0) {
        int e = errno;
        free(buf);
        return sys_buf_new(-e);
    }
    if (n > 0 && (int64_t)n >= max_bytes / 2) {
        struct thea_sys_buf *res = sys_buf_new(0);
        buf[n] = '\0';
        res->data = buf;
        res->len = (int64_t)n;
        return res;
    }
    struct thea_sys_buf *res = sys_buf_from_bytes(buf, (int64_t)n, 0);
    free(buf);
    return res;
}

void *thea_sys_tcp_read_some(int64_t fd, int64_t max_bytes) {
    if (fd < 0 || fd > (int64_t)INT_MAX || max_bytes < 0) return sys_buf_new(-EINVAL);
    if (max_bytes == 0) return sys_buf_from_bytes("", 0, 0);
    if (max_bytes > (int64_t)INT_MAX) max_bytes = (int64_t)INT_MAX;
    char *buf = malloc((size_t)max_bytes + 1);
    if (!buf) thea_sys_oom();
    ssize_t n;
    do { n = recv((int)fd, buf, (size_t)max_bytes, 0); } while (n < 0 && errno == EINTR);
    if (n < 0) {
        int e = errno;
        free(buf);
        if (e == EAGAIN || e == EWOULDBLOCK) {
            struct thea_sys_buf *res = sys_buf_new(0);
            res->code = 1;
            return res;
        }
        return sys_buf_new(-e);
    }
    if (n > 0 && (int64_t)n >= max_bytes / 2) {
        struct thea_sys_buf *res = sys_buf_new(0);
        buf[n] = '\0';
        res->data = buf;
        res->len = (int64_t)n;
        return res;
    }
    struct thea_sys_buf *res = sys_buf_from_bytes(buf, (int64_t)n, 0);
    free(buf);
    return res;
}

int64_t thea_sys_tcp_write_some(int64_t fd, const char *data, int64_t len) {
    if (fd < 0 || fd > (int64_t)INT_MAX || len < 0 || (len > 0 && !data)) return -EINVAL;
    if (len == 0) return 0;
    int flags = 0;
#ifdef MSG_NOSIGNAL
    flags = MSG_NOSIGNAL;
#endif
    ssize_t n;
    do {
        n = send((int)fd, data, (size_t)len, flags);
    } while (n < 0 && errno == EINTR);
    if (n < 0) {
        int e = errno;
        if (e == EAGAIN || e == EWOULDBLOCK) return 0;
        return -e;
    }
    if (n == 0) return -EPIPE;
    return (int64_t)n;
}

int64_t thea_sys_tcp_write(int64_t fd, const char *data, int64_t len) {
    if (fd < 0 || len < 0 || (len > 0 && !data)) return -EINVAL;
    int64_t off = 0;
    int flags = 0;
#ifdef MSG_NOSIGNAL
    flags = MSG_NOSIGNAL;
#endif
    while (off < len) {
        ssize_t n = send((int)fd, data + off, (size_t)(len - off), flags);
        if (n < 0) {
            if (errno == EINTR) continue;
            return -errno;
        }
        if (n == 0) return -EPIPE;
        off += (int64_t)n;
    }
    return len;
}

int32_t thea_sys_sock_set_nodelay(int64_t fd, int32_t enabled) {
    if (fd < 0 || fd > (int64_t)INT_MAX) return -EINVAL;
    int val = enabled ? 1 : 0;
    return setsockopt((int)fd, IPPROTO_TCP, TCP_NODELAY, &val, (socklen_t)sizeof(val)) == 0 ? 0 : -errno;
}

int32_t thea_sys_sock_get_nodelay(int64_t fd) {
    if (fd < 0 || fd > (int64_t)INT_MAX) return -EINVAL;
    int val = 0;
    socklen_t len = (socklen_t)sizeof(val);
    if (getsockopt((int)fd, IPPROTO_TCP, TCP_NODELAY, &val, &len) != 0) return -errno;
    return val ? 1 : 0;
}

int32_t thea_sys_sock_set_buf_sizes(int64_t fd, int32_t rcvbuf, int32_t sndbuf) {
    if (fd < 0 || fd > (int64_t)INT_MAX || rcvbuf < 0 || sndbuf < 0 || (rcvbuf == 0 && sndbuf == 0)) return -EINVAL;
    if (rcvbuf > 0) {
        int rv = (int)rcvbuf;
        if (setsockopt((int)fd, SOL_SOCKET, SO_RCVBUF, &rv, (socklen_t)sizeof(rv)) != 0)
            return -errno;
    }
    if (sndbuf > 0) {
        int sv = (int)sndbuf;
        if (setsockopt((int)fd, SOL_SOCKET, SO_SNDBUF, &sv, (socklen_t)sizeof(sv)) != 0)
            return -errno;
    }
    return 0;
}

int32_t thea_sys_sock_get_buf_size(int64_t fd, int32_t is_send) {
    if (fd < 0 || fd > (int64_t)INT_MAX) return -EINVAL;
    int val = 0;
    socklen_t len = (socklen_t)sizeof(val);
    int opt = is_send ? SO_SNDBUF : SO_RCVBUF;
    if (getsockopt((int)fd, SOL_SOCKET, opt, &val, &len) != 0) return -errno;
    return (int32_t)val;
}

int32_t thea_sys_sock_set_nonblocking(int64_t fd, int32_t enable) {
    if (fd < 0) return -EINVAL;
    int flags = fcntl((int)fd, F_GETFL, 0);
    if (flags < 0) return -errno;
    if (enable) flags |= O_NONBLOCK; else flags &= ~O_NONBLOCK;
    return fcntl((int)fd, F_SETFL, flags) == 0 ? 0 : -errno;
}

int32_t thea_sys_sock_close(int64_t fd) {
    if (fd < 0) return -EINVAL;
    return close((int)fd) == 0 ? 0 : -errno;
}

int64_t thea_sys_udp_bind(const char *host, int32_t port) {
    if (port < 0 || port > 65535) return -EINVAL;
    const char *bind_host = (host && host[0]) ? host : "127.0.0.1";
    char port_str[16];
    snprintf(port_str, sizeof(port_str), "%d", port);
    struct addrinfo hints, *res = NULL;
    memset(&hints, 0, sizeof(hints));
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_DGRAM;
    hints.ai_flags = AI_PASSIVE;
    if (getaddrinfo(bind_host, port_str, &hints, &res) != 0 || !res) return -EINVAL;
    int fd = -1, last_err = EADDRINUSE;
    for (struct addrinfo *p = res; p; p = p->ai_next) {
        fd = socket(p->ai_family, p->ai_socktype, p->ai_protocol);
        if (fd < 0) { last_err = errno; continue; }
        int one = 1;
        setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
        if (bind(fd, p->ai_addr, p->ai_addrlen) == 0) break;
        last_err = errno;
        close(fd);
        fd = -1;
    }
    freeaddrinfo(res);
    return fd < 0 ? -last_err : (int64_t)fd;
}

int64_t thea_sys_udp_send_to(int64_t fd, const char *host, int32_t port, const char *data, int64_t len) {
    if (fd < 0 || !host || port < 1 || port > 65535 || len < 0) return -EINVAL;
    char port_str[16];
    snprintf(port_str, sizeof(port_str), "%d", port);
    struct addrinfo hints, *res = NULL;
    memset(&hints, 0, sizeof(hints));
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_DGRAM;
    if (getaddrinfo(host, port_str, &hints, &res) != 0 || !res) return -EHOSTUNREACH;
    ssize_t n;
    do {
        n = sendto((int)fd, data, (size_t)len, 0, res->ai_addr, res->ai_addrlen);
    } while (n < 0 && errno == EINTR);
    int e = errno;
    freeaddrinfo(res);
    return n < 0 ? -e : (int64_t)n;
}

void *thea_sys_udp_recv_from(int64_t fd, int64_t max_bytes, int32_t timeout_ms) {
    if (fd < 0 || fd > (int64_t)INT_MAX || max_bytes <= 0) return sys_buf_new(-EINVAL);
    if (max_bytes > (int64_t)INT_MAX) max_bytes = (int64_t)INT_MAX;
    if (timeout_ms >= 0) {
        struct pollfd pfd;
        pfd.fd = (int)fd;
        pfd.events = POLLIN;
        pfd.revents = 0;
        int pr;
        do { pr = poll(&pfd, 1, timeout_ms); } while (pr < 0 && errno == EINTR);
        if (pr < 0) return sys_buf_new(-errno);
        if (pr == 0) return sys_buf_new(-ETIMEDOUT);
    }
    char *buf = malloc((size_t)max_bytes + 1);
    if (!buf) thea_sys_oom();
    struct sockaddr_storage peer;
    socklen_t plen = sizeof(peer);
    ssize_t n;
    do {
        n = recvfrom((int)fd, buf, (size_t)max_bytes, 0, (struct sockaddr *)&peer, &plen);
    } while (n < 0 && errno == EINTR);
    if (n < 0) {
        int e = errno;
        free(buf);
        return sys_buf_new(-e);
    }
    char ip[INET6_ADDRSTRLEN] = "";
    int32_t pport = 0;
    if (peer.ss_family == AF_INET) {
        struct sockaddr_in *s4 = (struct sockaddr_in *)&peer;
        inet_ntop(AF_INET, &s4->sin_addr, ip, sizeof(ip));
        pport = (int32_t)ntohs(s4->sin_port);
    } else if (peer.ss_family == AF_INET6) {
        struct sockaddr_in6 *s6 = (struct sockaddr_in6 *)&peer;
        inet_ntop(AF_INET6, &s6->sin6_addr, ip, sizeof(ip));
        pport = (int32_t)ntohs(s6->sin6_port);
    }
    struct thea_sys_buf *res = sys_buf_from_bytes(buf, (int64_t)n, 0);
    free(buf);
    res->extra = strdup(ip);
    if (!res->extra) thea_sys_oom();
    res->extra_len = (int64_t)strlen(ip);
    res->code = pport;
    return res;
}

int32_t thea_sys_net_poll_one(int64_t fd, int32_t want_events, int32_t timeout_ms) {
    if (fd < 0) return -EINVAL;
    struct pollfd pfd;
    pfd.fd = (int)fd;
    pfd.events = 0;
    if (want_events & 1) pfd.events |= POLLIN;
    if (want_events & 2) pfd.events |= POLLOUT;
    pfd.revents = 0;
    int pr;
    do { pr = poll(&pfd, 1, timeout_ms); } while (pr < 0 && errno == EINTR);
    if (pr < 0) return -errno;
    if (pr == 0) return 0;
    int32_t mask = 0;
    if (pfd.revents & POLLIN) mask |= 1;
    if (pfd.revents & POLLOUT) mask |= 2;
    if (pfd.revents & (POLLERR | POLLHUP | POLLNVAL)) mask |= 4;
    return mask;
}

#define THEA_POLL_MAX_FDS 65536

static int64_t thea_poll_now_ms(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) return -1;
    return (int64_t)ts.tv_sec * 1000LL + (int64_t)(ts.tv_nsec / 1000000L);
}

#if defined(__APPLE__) || defined(__linux__)
/* Strictly O(N) fd deduplication for kqueue/epoll poll_many (immune to duplicate-fd O(N^2) DoS). */
struct thea_poll_dedup {
    int *uniq_fd;
    int32_t *uniq_want;
    int32_t *uniq_head;
    int32_t *next_same;
    size_t uniq_n;
};

static int thea_poll_dedup_build(const int64_t *fds, const int32_t *events, int64_t count, struct thea_poll_dedup *d) {
    memset(d, 0, sizeof(*d));
    size_t n = (size_t)count;
    size_t cap = 16;
    while (cap < n * 2u) cap <<= 1;
    int32_t *ht = malloc(cap * sizeof(int32_t));
    d->uniq_fd = malloc(n * sizeof(int));
    d->uniq_want = malloc(n * sizeof(int32_t));
    d->uniq_head = malloc(n * sizeof(int32_t));
    d->next_same = malloc(n * sizeof(int32_t));
    if (!ht || !d->uniq_fd || !d->uniq_want || !d->uniq_head || !d->next_same) {
        free(ht);
        free(d->uniq_fd); free(d->uniq_want); free(d->uniq_head); free(d->next_same);
        memset(d, 0, sizeof(*d));
        return -ENOMEM;
    }
    for (size_t i = 0; i < cap; ++i) ht[i] = -1;
    size_t mask = cap - 1;
    for (int64_t i = 0; i < count; ++i) {
        int fd = (int)fds[i];
        int32_t want = events[i] & 3;
        size_t slot = (size_t)((uint64_t)(uint32_t)fd * 2654435761ULL) & mask;
        int32_t u = -1;
        while (ht[slot] != -1) {
            if (d->uniq_fd[ht[slot]] == fd) { u = ht[slot]; break; }
            slot = (slot + 1) & mask;
        }
        if (u < 0) {
            u = (int32_t)d->uniq_n++;
            ht[slot] = u;
            d->uniq_fd[u] = fd;
            d->uniq_want[u] = want;
            d->uniq_head[u] = (int32_t)i;
            d->next_same[i] = -1;
        } else {
            d->uniq_want[u] |= want;
            d->next_same[i] = d->uniq_head[u];
            d->uniq_head[u] = (int32_t)i;
        }
    }
    free(ht);
    return 0;
}

static void thea_poll_dedup_free(struct thea_poll_dedup *d) {
    free(d->uniq_fd);
    free(d->uniq_want);
    free(d->uniq_head);
    free(d->next_same);
    memset(d, 0, sizeof(*d));
}

/* Thread-safe generation-checked Poller handle table (prevents double-close / fd reuse / UAF). */
struct thea_posix_poller_slot {
    int64_t id;
    int active;
    int closing;
    int in_flight;
    int fd;
};

static pthread_mutex_t thea_posix_poller_lock = PTHREAD_MUTEX_INITIALIZER;
static struct thea_posix_poller_slot *thea_posix_poller_slots = NULL;
static size_t thea_posix_poller_slots_len = 0;
static size_t thea_posix_poller_slots_cap = 0;
static int64_t thea_posix_poller_next_id = 1;

static int64_t thea_posix_poller_register(int fd) {
    pthread_mutex_lock(&thea_posix_poller_lock);
    if (thea_posix_poller_next_id == INT64_MAX) {
        pthread_mutex_unlock(&thea_posix_poller_lock);
        return -ENOSPC;
    }
    struct thea_posix_poller_slot *slot = NULL;
    for (size_t i = 0; i < thea_posix_poller_slots_len; ++i) {
        if (!thea_posix_poller_slots[i].active) { slot = &thea_posix_poller_slots[i]; break; }
    }
    if (!slot) {
        if (thea_posix_poller_slots_len == thea_posix_poller_slots_cap) {
            size_t ncap = thea_posix_poller_slots_cap ? thea_posix_poller_slots_cap * 2 : 8;
            struct thea_posix_poller_slot *ns = realloc(thea_posix_poller_slots, ncap * sizeof(*ns));
            if (!ns) {
                pthread_mutex_unlock(&thea_posix_poller_lock);
                return -ENOMEM;
            }
            thea_posix_poller_slots = ns;
            thea_posix_poller_slots_cap = ncap;
        }
        slot = &thea_posix_poller_slots[thea_posix_poller_slots_len++];
    }
    int64_t id = thea_posix_poller_next_id++;
    slot->id = id;
    slot->active = 1;
    slot->closing = 0;
    slot->in_flight = 0;
    slot->fd = fd;
    pthread_mutex_unlock(&thea_posix_poller_lock);
    return id;
}

static int thea_posix_poller_acquire(int64_t handle, int *fd_out) {
    if (handle <= 0) return -EINVAL;
    pthread_mutex_lock(&thea_posix_poller_lock);
    for (size_t i = 0; i < thea_posix_poller_slots_len; ++i) {
        struct thea_posix_poller_slot *s = &thea_posix_poller_slots[i];
        if (s->active && !s->closing && s->id == handle) {
            s->in_flight++;
            *fd_out = s->fd;
            pthread_mutex_unlock(&thea_posix_poller_lock);
            return 0;
        }
    }
    pthread_mutex_unlock(&thea_posix_poller_lock);
    return -EBADF;
}

static void thea_posix_poller_release(int64_t handle) {
    int close_fd = -1;
    pthread_mutex_lock(&thea_posix_poller_lock);
    for (size_t i = 0; i < thea_posix_poller_slots_len; ++i) {
        struct thea_posix_poller_slot *s = &thea_posix_poller_slots[i];
        if (s->active && s->id == handle) {
            if (s->in_flight > 0) s->in_flight--;
            if (s->closing && s->in_flight == 0) {
                close_fd = s->fd;
                s->fd = -1;
                s->active = 0;
                s->closing = 0;
                s->id = 0;
            }
            break;
        }
    }
    pthread_mutex_unlock(&thea_posix_poller_lock);
    if (close_fd >= 0) (void)close(close_fd);
}

int32_t thea_sys_poller_close(int64_t handle) {
    if (handle <= 0) return -EINVAL;
    int close_fd = -1;
    pthread_mutex_lock(&thea_posix_poller_lock);
    int found = 0;
    for (size_t i = 0; i < thea_posix_poller_slots_len; ++i) {
        struct thea_posix_poller_slot *s = &thea_posix_poller_slots[i];
        if (s->active && !s->closing && s->id == handle) {
            found = 1;
            s->closing = 1;
            if (s->in_flight == 0) {
                close_fd = s->fd;
                s->fd = -1;
                s->active = 0;
                s->closing = 0;
                s->id = 0;
            }
            break;
        }
    }
    pthread_mutex_unlock(&thea_posix_poller_lock);
    if (!found) return -EBADF;
    if (close_fd >= 0) return close(close_fd) == 0 ? 0 : -errno;
    return 0;
}
#endif

#if defined(__APPLE__)
int32_t thea_sys_poll_many(const int64_t *fds, const int32_t *events, int64_t count, int32_t timeout_ms, int32_t *revents_out) {
    if (count < 0 || count > THEA_POLL_MAX_FDS || timeout_ms < -1) return -EINVAL;
    if (count == 0) return 0;
    if (!fds || !events || !revents_out) return -EINVAL;
    memset(revents_out, 0, (size_t)count * sizeof(int32_t));
    for (int64_t i = 0; i < count; ++i) {
        if (fds[i] < 0 || fds[i] > (int64_t)INT_MAX) return -EINVAL;
    }
    struct thea_poll_dedup dedup;
    int drc = thea_poll_dedup_build(fds, events, count, &dedup);
    if (drc < 0) return drc;
    int kq = kqueue();
    if (kq < 0) {
        int e = errno;
        thea_poll_dedup_free(&dedup);
        return -e;
    }
    size_t max_ev = dedup.uniq_n * 2u;
    struct kevent *changes = calloc(max_ev, sizeof(struct kevent));
    struct kevent *outlist = calloc(max_ev, sizeof(struct kevent));
    if (!changes || !outlist) {
        free(changes); free(outlist); close(kq); thea_poll_dedup_free(&dedup);
        return -ENOMEM;
    }
    size_t nchanges = 0;
    for (size_t u = 0; u < dedup.uniq_n; ++u) {
        int fd = dedup.uniq_fd[u];
        int32_t w = dedup.uniq_want[u];
        if (w == 0) {
            if (fcntl(fd, F_GETFD) < 0) {
                int e = errno;
                free(changes); free(outlist); close(kq); thea_poll_dedup_free(&dedup);
                return -e;
            }
            continue;
        }
        if (w & 1) {
            EV_SET(&changes[nchanges], (uintptr_t)fd, EVFILT_READ, EV_ADD | EV_RECEIPT, 0, 0, (void *)(uintptr_t)u);
            nchanges++;
        }
        if (w & 2) {
            EV_SET(&changes[nchanges], (uintptr_t)fd, EVFILT_WRITE, EV_ADD | EV_RECEIPT, 0, 0, (void *)(uintptr_t)u);
            nchanges++;
        }
    }
    if (nchanges > 0) {
        struct timespec zero = {0, 0};
        int reg;
        do {
            reg = kevent(kq, changes, (int)nchanges, outlist, (int)nchanges, &zero);
        } while (reg < 0 && errno == EINTR);
        if (reg < 0) {
            int e = errno;
            free(changes); free(outlist); close(kq); thea_poll_dedup_free(&dedup);
            return -e;
        }
        for (int i = 0; i < reg; ++i) {
            if ((outlist[i].flags & EV_ERROR) && outlist[i].data != 0) {
                int e = (int)outlist[i].data;
                free(changes); free(outlist); close(kq); thea_poll_dedup_free(&dedup);
                return -e;
            }
        }
    }
    int64_t deadline = (timeout_ms > 0) ? (thea_poll_now_ms() + (int64_t)timeout_ms) : 0;
    int nready = 0;
    for (;;) {
        struct timespec ts;
        const struct timespec *tsp = NULL;
        if (timeout_ms == 0) {
            ts.tv_sec = 0;
            ts.tv_nsec = 0;
            tsp = &ts;
        } else if (timeout_ms > 0) {
            int64_t now = thea_poll_now_ms();
            int64_t rem = deadline - now;
            if (rem < 0) rem = 0;
            ts.tv_sec = (time_t)(rem / 1000LL);
            ts.tv_nsec = (long)((rem % 1000LL) * 1000000LL);
            tsp = &ts;
        }
        nready = kevent(kq, NULL, 0, outlist, (int)max_ev, tsp);
        if (nready < 0 && errno == EINTR) continue;
        break;
    }
    if (nready < 0) {
        int e = errno;
        free(changes); free(outlist); close(kq); thea_poll_dedup_free(&dedup);
        return -e;
    }
    for (int i = 0; i < nready; ++i) {
        struct kevent *ev = &outlist[i];
        int32_t m = 0;
        if (ev->filter == EVFILT_READ) m |= 1;
        else if (ev->filter == EVFILT_WRITE) m |= 2;
        if (ev->flags & EV_EOF) m |= 8;
        if (ev->fflags != 0 || (ev->flags & EV_ERROR)) m |= 4;
        size_t u = (size_t)(uintptr_t)ev->udata;
        if (u < dedup.uniq_n) {
            for (int32_t idx = dedup.uniq_head[u]; idx >= 0; idx = dedup.next_same[idx]) {
                int32_t filtered = (m & (4 | 8)) | (m & (events[idx] & 3));
                revents_out[idx] |= filtered;
            }
        }
    }
    free(changes);
    free(outlist);
    close(kq);
    thea_poll_dedup_free(&dedup);
    int32_t ready_slots = 0;
    for (int64_t i = 0; i < count; ++i) {
        if (revents_out[i] != 0) ready_slots++;
    }
    return ready_slots;
}

int64_t thea_sys_poller_new(void) {
    int kq = kqueue();
    if (kq < 0) return -errno;
    (void)fcntl(kq, F_SETFD, FD_CLOEXEC);
    int64_t id = thea_posix_poller_register(kq);
    if (id < 0) { close(kq); return id; }
    return id;
}

int32_t thea_sys_poller_set(int64_t handle, int64_t fd, int32_t want_events) {
    if (fd < 0 || fd > (int64_t)INT_MAX) return -EINVAL;
    int kq = -1;
    int arc = thea_posix_poller_acquire(handle, &kq);
    if (arc < 0) return arc;
    struct kevent ch[2];
    struct kevent rc[2];
    struct timespec zero = {0, 0};
    EV_SET(&ch[0], (uintptr_t)fd, EVFILT_READ, (want_events & 1) ? (EV_ADD | EV_RECEIPT) : (EV_DELETE | EV_RECEIPT), 0, 0, NULL);
    EV_SET(&ch[1], (uintptr_t)fd, EVFILT_WRITE, (want_events & 2) ? (EV_ADD | EV_RECEIPT) : (EV_DELETE | EV_RECEIPT), 0, 0, NULL);
    int n;
    do { n = kevent(kq, ch, 2, rc, 2, &zero); } while (n < 0 && errno == EINTR);
    int32_t ret = 0;
    if (n < 0) {
        ret = -errno;
    } else {
        for (int i = 0; i < n; ++i) {
            if ((rc[i].flags & EV_ERROR) && rc[i].data != 0) {
                int adding = (rc[i].filter == EVFILT_READ) ? ((want_events & 1) != 0) : ((want_events & 2) != 0);
                if (adding || rc[i].data != ENOENT) { ret = -(int32_t)rc[i].data; break; }
            }
        }
    }
    thea_posix_poller_release(handle);
    return ret;
}

int32_t thea_sys_poller_remove(int64_t handle, int64_t fd) {
    return thea_sys_poller_set(handle, fd, 0);
}

int32_t thea_sys_poller_wait(int64_t handle, int32_t timeout_ms, int64_t *fds_out, int32_t *revents_out, int64_t max_events) {
    if (timeout_ms < -1 || max_events < 0 || max_events > THEA_POLL_MAX_FDS) return -EINVAL;
    if (max_events > 0 && (!fds_out || !revents_out)) return -EINVAL;
    int kq = -1;
    int arc = thea_posix_poller_acquire(handle, &kq);
    if (arc < 0) return arc;
    if (max_events == 0) {
        thea_posix_poller_release(handle);
        return 0;
    }
    int kmax = max_events > 32768 ? 32768 : (int)max_events;
    struct kevent *evs = calloc((size_t)kmax, sizeof(struct kevent));
    if (!evs) { thea_posix_poller_release(handle); return -ENOMEM; }
    int64_t deadline = (timeout_ms > 0) ? (thea_poll_now_ms() + (int64_t)timeout_ms) : 0;
    int nready = 0;
    for (;;) {
        struct timespec ts;
        const struct timespec *tsp = NULL;
        if (timeout_ms == 0) {
            ts.tv_sec = 0; ts.tv_nsec = 0; tsp = &ts;
        } else if (timeout_ms > 0) {
            int64_t rem = deadline - thea_poll_now_ms();
            if (rem < 0) rem = 0;
            ts.tv_sec = (time_t)(rem / 1000LL);
            ts.tv_nsec = (long)((rem % 1000LL) * 1000000LL);
            tsp = &ts;
        }
        nready = kevent(kq, NULL, 0, evs, kmax, tsp);
        if (nready < 0 && errno == EINTR) continue;
        break;
    }
    if (nready < 0) {
        int e = errno;
        free(evs);
        thea_posix_poller_release(handle);
        return -e;
    }
    int32_t out_n = 0;
    for (int i = 0; i < nready; ++i) {
        int64_t fd_val = (int64_t)evs[i].ident;
        int32_t m = 0;
        if (evs[i].filter == EVFILT_READ) m |= 1;
        else if (evs[i].filter == EVFILT_WRITE) m |= 2;
        if (evs[i].flags & EV_EOF) m |= 8;
        if (evs[i].fflags != 0 || (evs[i].flags & EV_ERROR)) m |= 4;
        int merged = 0;
        for (int32_t j = 0; j < out_n; ++j) {
            if (fds_out[j] == fd_val) {
                revents_out[j] |= m;
                merged = 1;
                break;
            }
        }
        if (!merged && (int64_t)out_n < max_events) {
            fds_out[out_n] = fd_val;
            revents_out[out_n] = m;
            out_n++;
        }
    }
    free(evs);
    thea_posix_poller_release(handle);
    return out_n;
}
#elif defined(__linux__)
int32_t thea_sys_poll_many(const int64_t *fds, const int32_t *events, int64_t count, int32_t timeout_ms, int32_t *revents_out) {
    if (count < 0 || count > THEA_POLL_MAX_FDS || timeout_ms < -1) return -EINVAL;
    if (count == 0) return 0;
    if (!fds || !events || !revents_out) return -EINVAL;
    memset(revents_out, 0, (size_t)count * sizeof(int32_t));
    for (int64_t i = 0; i < count; ++i) {
        if (fds[i] < 0 || fds[i] > (int64_t)INT_MAX) return -EINVAL;
    }
    struct thea_poll_dedup dedup;
    int drc = thea_poll_dedup_build(fds, events, count, &dedup);
    if (drc < 0) return drc;
    int ep = epoll_create1(EPOLL_CLOEXEC);
    if (ep < 0) {
        int e = errno;
        thea_poll_dedup_free(&dedup);
        return -e;
    }
    for (size_t u = 0; u < dedup.uniq_n; ++u) {
        struct epoll_event ev;
        memset(&ev, 0, sizeof(ev));
        ev.events = EPOLLRDHUP;
        if (dedup.uniq_want[u] & 1) ev.events |= EPOLLIN;
        if (dedup.uniq_want[u] & 2) ev.events |= EPOLLOUT;
        ev.data.u64 = (uint64_t)u;
        if (epoll_ctl(ep, EPOLL_CTL_ADD, dedup.uniq_fd[u], &ev) != 0) {
            int e = errno;
            close(ep);
            thea_poll_dedup_free(&dedup);
            return -e;
        }
    }
    struct epoll_event *out_evs = calloc(dedup.uniq_n, sizeof(struct epoll_event));
    if (!out_evs) { close(ep); thea_poll_dedup_free(&dedup); return -ENOMEM; }
    int64_t deadline = (timeout_ms > 0) ? (thea_poll_now_ms() + (int64_t)timeout_ms) : 0;
    int nready = 0;
    for (;;) {
        int wait_ms = timeout_ms;
        if (timeout_ms > 0) {
            int64_t rem = deadline - thea_poll_now_ms();
            if (rem < 0) rem = 0;
            wait_ms = (int)rem;
        }
        nready = epoll_wait(ep, out_evs, (int)dedup.uniq_n, wait_ms);
        if (nready < 0 && errno == EINTR) continue;
        break;
    }
    if (nready < 0) {
        int e = errno;
        free(out_evs);
        close(ep);
        thea_poll_dedup_free(&dedup);
        return -e;
    }
    for (int i = 0; i < nready; ++i) {
        uint32_t e = out_evs[i].events;
        int32_t m = 0;
        if (e & EPOLLIN) m |= 1;
        if (e & EPOLLOUT) m |= 2;
        if (e & EPOLLERR) m |= 4;
        if (e & (EPOLLHUP | EPOLLRDHUP)) m |= 8;
        size_t u = (size_t)out_evs[i].data.u64;
        if (u < dedup.uniq_n) {
            for (int32_t idx = dedup.uniq_head[u]; idx >= 0; idx = dedup.next_same[idx]) {
                int32_t filtered = (m & (4 | 8)) | (m & (events[idx] & 3));
                revents_out[idx] |= filtered;
            }
        }
    }
    free(out_evs);
    close(ep);
    thea_poll_dedup_free(&dedup);
    int32_t ready_slots = 0;
    for (int64_t i = 0; i < count; ++i) {
        if (revents_out[i] != 0) ready_slots++;
    }
    return ready_slots;
}

int64_t thea_sys_poller_new(void) {
    int ep = epoll_create1(EPOLL_CLOEXEC);
    if (ep < 0) return -errno;
    int64_t id = thea_posix_poller_register(ep);
    if (id < 0) { close(ep); return id; }
    return id;
}

int32_t thea_sys_poller_set(int64_t handle, int64_t fd, int32_t want_events) {
    if (fd < 0 || fd > (int64_t)INT_MAX) return -EINVAL;
    int ep = -1;
    int arc = thea_posix_poller_acquire(handle, &ep);
    if (arc < 0) return arc;
    int32_t ret = 0;
    if (want_events == 0) {
        if (epoll_ctl(ep, EPOLL_CTL_DEL, (int)fd, NULL) != 0 && errno != ENOENT)
            ret = -errno;
    } else {
        struct epoll_event ev;
        memset(&ev, 0, sizeof(ev));
        ev.events = EPOLLRDHUP;
        if (want_events & 1) ev.events |= EPOLLIN;
        if (want_events & 2) ev.events |= EPOLLOUT;
        ev.data.u64 = (uint64_t)fd;
        if (epoll_ctl(ep, EPOLL_CTL_MOD, (int)fd, &ev) != 0) {
            if (errno == ENOENT) {
                if (epoll_ctl(ep, EPOLL_CTL_ADD, (int)fd, &ev) != 0) ret = -errno;
            } else {
                ret = -errno;
            }
        }
    }
    thea_posix_poller_release(handle);
    return ret;
}

int32_t thea_sys_poller_remove(int64_t handle, int64_t fd) {
    return thea_sys_poller_set(handle, fd, 0);
}

int32_t thea_sys_poller_wait(int64_t handle, int32_t timeout_ms, int64_t *fds_out, int32_t *revents_out, int64_t max_events) {
    if (timeout_ms < -1 || max_events < 0 || max_events > THEA_POLL_MAX_FDS) return -EINVAL;
    if (max_events > 0 && (!fds_out || !revents_out)) return -EINVAL;
    int ep = -1;
    int arc = thea_posix_poller_acquire(handle, &ep);
    if (arc < 0) return arc;
    if (max_events == 0) {
        thea_posix_poller_release(handle);
        return 0;
    }
    int emax = max_events > 32768 ? 32768 : (int)max_events;
    struct epoll_event *evs = calloc((size_t)emax, sizeof(struct epoll_event));
    if (!evs) { thea_posix_poller_release(handle); return -ENOMEM; }
    int64_t deadline = (timeout_ms > 0) ? (thea_poll_now_ms() + (int64_t)timeout_ms) : 0;
    int nready = 0;
    for (;;) {
        int wait_ms = timeout_ms;
        if (timeout_ms > 0) {
            int64_t rem = deadline - thea_poll_now_ms();
            if (rem < 0) rem = 0;
            wait_ms = (int)rem;
        }
        nready = epoll_wait(ep, evs, emax, wait_ms);
        if (nready < 0 && errno == EINTR) continue;
        break;
    }
    if (nready < 0) {
        int e = errno;
        free(evs);
        thea_posix_poller_release(handle);
        return -e;
    }
    for (int i = 0; i < nready; ++i) {
        fds_out[i] = (int64_t)evs[i].data.u64;
        uint32_t e = evs[i].events;
        int32_t m = 0;
        if (e & EPOLLIN) m |= 1;
        if (e & EPOLLOUT) m |= 2;
        if (e & EPOLLERR) m |= 4;
        if (e & (EPOLLHUP | EPOLLRDHUP)) m |= 8;
        revents_out[i] = m;
    }
    free(evs);
    thea_posix_poller_release(handle);
    return (int32_t)nready;
}
#else
int32_t thea_sys_poll_many(const int64_t *fds, const int32_t *events, int64_t count, int32_t timeout_ms, int32_t *revents_out) {
    if (count < 0 || count > THEA_POLL_MAX_FDS || timeout_ms < -1) return -EINVAL;
    if (count == 0) return 0;
    if (!fds || !events || !revents_out) return -EINVAL;
    memset(revents_out, 0, (size_t)count * sizeof(int32_t));
    struct pollfd *pfds = calloc((size_t)count, sizeof(struct pollfd));
    if (!pfds) return -ENOMEM;
    for (int64_t i = 0; i < count; ++i) {
        if (fds[i] < 0 || fds[i] > (int64_t)INT_MAX) { free(pfds); return -EINVAL; }
        pfds[i].fd = (int)fds[i];
        pfds[i].events = 0;
        if (events[i] & 1) pfds[i].events |= POLLIN;
        if (events[i] & 2) pfds[i].events |= POLLOUT;
    }
    int pr;
    do { pr = poll(pfds, (nfds_t)count, timeout_ms); } while (pr < 0 && errno == EINTR);
    if (pr < 0) { int e = errno; free(pfds); return -e; }
    int32_t ready = 0;
    if (pr > 0) {
        for (int64_t i = 0; i < count; ++i) {
            if (pfds[i].revents & POLLNVAL) { free(pfds); return -EBADF; }
            int32_t m = 0;
            if (pfds[i].revents & POLLIN) m |= 1;
            if (pfds[i].revents & POLLOUT) m |= 2;
            if (pfds[i].revents & POLLERR) m |= 4;
            if (pfds[i].revents & POLLHUP) m |= 8;
            revents_out[i] = m;
            if (m != 0) ready++;
        }
    }
    free(pfds);
    return ready;
}

int64_t thea_sys_poller_new(void) { return -ENOSYS; }
int32_t thea_sys_poller_set(int64_t handle, int64_t fd, int32_t want_events) { (void)handle; (void)fd; (void)want_events; return -ENOSYS; }
int32_t thea_sys_poller_remove(int64_t handle, int64_t fd) { (void)handle; (void)fd; return -ENOSYS; }
int32_t thea_sys_poller_wait(int64_t handle, int32_t timeout_ms, int64_t *fds_out, int32_t *revents_out, int64_t max_events) {
    (void)handle; (void)timeout_ms; (void)fds_out; (void)revents_out; (void)max_events; return -ENOSYS;
}
int32_t thea_sys_poller_close(int64_t handle) { (void)handle; return -ENOSYS; }
#endif
#endif /* _WIN32 / POSIX core */

/* ============================================================================
 * Default Turnkey Dynamic TLS (Zero Extra Linker Flags!)
 *   - macOS:   dlopen(Security.framework + CoreFoundation.framework) Client & Server
 *   - Linux:   dlopen(libssl.so.3/.1.1/.so + libcrypto.so.3/.1.1/.so) Client & Server
 *   - Windows: LoadLibraryA(secur32.dll + crypt32.dll) Native Schannel TLS Client
 * ============================================================================ */
#define THEA_TLS_MAX_READ_CHUNK (16 * 1024 * 1024)

static void thea_tls_conn_destroy(void *ptr);

/* Shared IPv6 bracket stripper & IP-literal classifier (RFC 6066 SNI compliance). */
static int thea_tls_normalize_host(const char *host, char *out, size_t out_cap, int *is_ip_out) {
    if (!host || !host[0] || !out || out_cap < 2) return -EINVAL;
    size_t hlen = strlen(host);
    const char *src = host;
    size_t slen = hlen;
    int had_brackets = 0;
    if (hlen >= 3 && host[0] == '[' && host[hlen - 1] == ']') {
        src = host + 1;
        slen = hlen - 2;
        had_brackets = 1;
    }
    if (slen == 0 || slen >= out_cap) return -EINVAL;
    memcpy(out, src, slen);
    out[slen] = '\0';
    struct in_addr a4;
    struct in6_addr a6;
    int is_v6 = (inet_pton(AF_INET6, out, &a6) == 1);
    int is_v4 = (!is_v6) && (inet_pton(AF_INET, out, &a4) == 1);
    if (had_brackets && !is_v6) return -EINVAL;
    if (is_ip_out) *is_ip_out = (is_v4 || is_v6) ? 1 : 0;
    return 0;
}

/* Thread-safe generation-checked TLS handle table (prevents double-free, UAF, forged ptrs). */
struct thea_tls_slot {
    uint64_t id;
    int active;
    int closing;
    int in_flight;
    void *conn;
};

#ifdef _WIN32
static SRWLOCK thea_tls_tbl_lock = SRWLOCK_INIT;
static void thea_tls_tbl_enter(void) { AcquireSRWLockExclusive(&thea_tls_tbl_lock); }
static void thea_tls_tbl_leave(void) { ReleaseSRWLockExclusive(&thea_tls_tbl_lock); }
#else
static pthread_mutex_t thea_tls_tbl_lock = PTHREAD_MUTEX_INITIALIZER;
static void thea_tls_tbl_enter(void) { pthread_mutex_lock(&thea_tls_tbl_lock); }
static void thea_tls_tbl_leave(void) { pthread_mutex_unlock(&thea_tls_tbl_lock); }
#endif

static struct thea_tls_slot *thea_tls_slots = NULL;
static size_t thea_tls_slots_len = 0;
static size_t thea_tls_slots_cap = 0;
static uint64_t thea_tls_next_id = 1;

static uint64_t thea_tls_handle_register(void *conn) {
    if (!conn) return 0;
    thea_tls_tbl_enter();
    if (thea_tls_next_id == UINT64_MAX) {
        thea_tls_tbl_leave();
        return 0;
    }
    struct thea_tls_slot *slot = NULL;
    for (size_t i = 0; i < thea_tls_slots_len; ++i) {
        if (!thea_tls_slots[i].active) { slot = &thea_tls_slots[i]; break; }
    }
    if (!slot) {
        if (thea_tls_slots_len == thea_tls_slots_cap) {
            size_t ncap = thea_tls_slots_cap ? thea_tls_slots_cap * 2 : 16;
            struct thea_tls_slot *ns = realloc(thea_tls_slots, ncap * sizeof(*ns));
            if (!ns) {
                thea_tls_tbl_leave();
                return 0;
            }
            thea_tls_slots = ns;
            thea_tls_slots_cap = ncap;
        }
        slot = &thea_tls_slots[thea_tls_slots_len++];
    }
    uint64_t id = thea_tls_next_id++;
    slot->id = id;
    slot->active = 1;
    slot->closing = 0;
    slot->in_flight = 0;
    slot->conn = conn;
    thea_tls_tbl_leave();
    return id;
}

static void *thea_tls_handle_acquire(uint64_t id) {
    if (id == 0) return NULL;
    thea_tls_tbl_enter();
    void *conn = NULL;
    for (size_t i = 0; i < thea_tls_slots_len; ++i) {
        struct thea_tls_slot *s = &thea_tls_slots[i];
        if (s->active && !s->closing && s->id == id) {
            s->in_flight++;
            conn = s->conn;
            break;
        }
    }
    thea_tls_tbl_leave();
    return conn;
}

static void thea_tls_handle_release(uint64_t id) {
    void *destroy_ptr = NULL;
    thea_tls_tbl_enter();
    for (size_t i = 0; i < thea_tls_slots_len; ++i) {
        struct thea_tls_slot *s = &thea_tls_slots[i];
        if (s->active && s->id == id) {
            if (s->in_flight > 0) s->in_flight--;
            if (s->closing && s->in_flight == 0) {
                destroy_ptr = s->conn;
                s->conn = NULL;
                s->active = 0;
                s->closing = 0;
                s->id = 0;
            }
            break;
        }
    }
    thea_tls_tbl_leave();
    if (destroy_ptr) thea_tls_conn_destroy(destroy_ptr);
}

static int32_t thea_tls_handle_close(uint64_t id) {
    if (id == 0) return -EINVAL;
    void *destroy_ptr = NULL;
    int found = 0;
    thea_tls_tbl_enter();
    for (size_t i = 0; i < thea_tls_slots_len; ++i) {
        struct thea_tls_slot *s = &thea_tls_slots[i];
        if (s->active && !s->closing && s->id == id) {
            found = 1;
            s->closing = 1;
            if (s->in_flight == 0) {
                destroy_ptr = s->conn;
                s->conn = NULL;
                s->active = 0;
                s->closing = 0;
                s->id = 0;
            }
            break;
        }
    }
    thea_tls_tbl_leave();
    if (!found) return -EBADF;
    if (destroy_ptr) thea_tls_conn_destroy(destroy_ptr);
    return 0;
}

#if defined(__APPLE__)
typedef const void *thea_cf_ref_t;
typedef void *thea_ssl_ctx_t;
typedef const void *thea_ssl_conn_t;
typedef int32_t thea_osstatus_t;
typedef intptr_t thea_cf_index_t;
typedef uint8_t thea_bool_t;
typedef thea_osstatus_t (*thea_ssl_read_fn_t)(thea_ssl_conn_t, void *, size_t *);
typedef thea_osstatus_t (*thea_ssl_write_fn_t)(thea_ssl_conn_t, const void *, size_t *);

enum {
    THEA_SSL_SERVER_SIDE = 0,
    THEA_SSL_CLIENT_SIDE = 1,
    THEA_SSL_STREAM_TYPE = 0,
    THEA_TLS_PROTOCOL_12 = 8,
    THEA_SSL_OPT_BREAK_ON_SERVER_AUTH = 0,
    THEA_ERR_SSL_WOULD_BLOCK = -9803,
    THEA_ERR_SSL_CLOSED_GRACEFUL = -9805,
    THEA_ERR_SSL_CLOSED_ABORT = -9806,
    THEA_ERR_SSL_XCERT_CHAIN_INVALID = -9807,
    THEA_ERR_SSL_CLOSED_NO_NOTIFY = -9816,
    THEA_ERR_SSL_SERVER_AUTH_COMPLETED = -9841,
    THEA_SEC_FORMAT_PEM_SEQUENCE = 10,
    THEA_SEC_ITEM_TYPE_CERTIFICATE = 4,
    THEA_CF_STRING_UTF8 = 0x08000100
};

struct thea_mac_tls_api {
    int ready;
    void (*CFRelease)(thea_cf_ref_t);
    thea_cf_ref_t (*CFDataCreate)(thea_cf_ref_t, const uint8_t *, thea_cf_index_t);
    thea_cf_ref_t (*CFStringCreateWithCString)(thea_cf_ref_t, const char *, uint32_t);
    thea_cf_ref_t (*CFArrayCreate)(thea_cf_ref_t, const void **, thea_cf_index_t, const void *);
    thea_cf_index_t (*CFArrayGetCount)(thea_cf_ref_t);
    const void *(*CFArrayGetValueAtIndex)(thea_cf_ref_t, thea_cf_index_t);
    thea_cf_ref_t (*CFDictionaryCreate)(thea_cf_ref_t, const void **, const void **, thea_cf_index_t, const void *, const void *);
    const void *(*CFDictionaryGetValue)(thea_cf_ref_t, const void *);
    const void *cf_array_cbs;
    const void *cf_dict_key_cbs;
    const void *cf_dict_val_cbs;

    thea_ssl_ctx_t (*SSLCreateContext)(thea_cf_ref_t, int32_t, int32_t);
    thea_osstatus_t (*SSLSetIOFuncs)(thea_ssl_ctx_t, thea_ssl_read_fn_t, thea_ssl_write_fn_t);
    thea_osstatus_t (*SSLSetConnection)(thea_ssl_ctx_t, thea_ssl_conn_t);
    thea_osstatus_t (*SSLSetPeerDomainName)(thea_ssl_ctx_t, const char *, size_t);
    thea_osstatus_t (*SSLSetProtocolVersionMin)(thea_ssl_ctx_t, int32_t);
    thea_osstatus_t (*SSLSetSessionOption)(thea_ssl_ctx_t, int32_t, thea_bool_t);
    thea_osstatus_t (*SSLHandshake)(thea_ssl_ctx_t);
    thea_osstatus_t (*SSLCopyPeerTrust)(thea_ssl_ctx_t, thea_cf_ref_t *);
    thea_osstatus_t (*SSLRead)(thea_ssl_ctx_t, void *, size_t, size_t *);
    thea_osstatus_t (*SSLWrite)(thea_ssl_ctx_t, const void *, size_t, size_t *);
    thea_osstatus_t (*SSLClose)(thea_ssl_ctx_t);
    thea_osstatus_t (*SSLSetCertificate)(thea_ssl_ctx_t, thea_cf_ref_t);

    thea_osstatus_t (*SecItemImport)(thea_cf_ref_t, thea_cf_ref_t, int32_t *, int32_t *, uint32_t, const void *, thea_cf_ref_t, thea_cf_ref_t *);
    thea_osstatus_t (*SecPKCS12Import)(thea_cf_ref_t, thea_cf_ref_t, thea_cf_ref_t *);
    thea_osstatus_t (*SecTrustSetAnchorCertificates)(thea_cf_ref_t, thea_cf_ref_t);
    thea_osstatus_t (*SecTrustSetAnchorCertificatesOnly)(thea_cf_ref_t, thea_bool_t);
    thea_osstatus_t (*SecTrustSetPolicies)(thea_cf_ref_t, thea_cf_ref_t);
    bool (*SecTrustEvaluateWithError)(thea_cf_ref_t, thea_cf_ref_t *);
    thea_cf_ref_t (*SecPolicyCreateSSL)(thea_bool_t, thea_cf_ref_t);
    thea_cf_ref_t kSecImportExportPassphrase;
    thea_cf_ref_t kSecImportItemIdentity;
};

static struct thea_mac_tls_api thea_mac_tls;
static pthread_once_t thea_mac_tls_once = PTHREAD_ONCE_INIT;

#define THEA_LOAD_SYM(lib, field, sym_name) do { \
    void *_s = dlsym((lib), (sym_name)); \
    if (!_s) return; \
    memcpy(&(field), &_s, sizeof(field)); \
} while (0)

static void thea_mac_tls_init_once(void) {
    void *cf = dlopen("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation", RTLD_LAZY | RTLD_LOCAL);
    void *sec = dlopen("/System/Library/Frameworks/Security.framework/Security", RTLD_LAZY | RTLD_LOCAL);
    if (!cf || !sec) return;

    THEA_LOAD_SYM(cf, thea_mac_tls.CFRelease, "CFRelease");
    THEA_LOAD_SYM(cf, thea_mac_tls.CFDataCreate, "CFDataCreate");
    THEA_LOAD_SYM(cf, thea_mac_tls.CFStringCreateWithCString, "CFStringCreateWithCString");
    THEA_LOAD_SYM(cf, thea_mac_tls.CFArrayCreate, "CFArrayCreate");
    THEA_LOAD_SYM(cf, thea_mac_tls.CFArrayGetCount, "CFArrayGetCount");
    THEA_LOAD_SYM(cf, thea_mac_tls.CFArrayGetValueAtIndex, "CFArrayGetValueAtIndex");
    THEA_LOAD_SYM(cf, thea_mac_tls.CFDictionaryCreate, "CFDictionaryCreate");
    THEA_LOAD_SYM(cf, thea_mac_tls.CFDictionaryGetValue, "CFDictionaryGetValue");
    thea_mac_tls.cf_array_cbs = dlsym(cf, "kCFTypeArrayCallBacks");
    thea_mac_tls.cf_dict_key_cbs = dlsym(cf, "kCFTypeDictionaryKeyCallBacks");
    thea_mac_tls.cf_dict_val_cbs = dlsym(cf, "kCFTypeDictionaryValueCallBacks");
    if (!thea_mac_tls.cf_array_cbs || !thea_mac_tls.cf_dict_key_cbs || !thea_mac_tls.cf_dict_val_cbs) return;

    THEA_LOAD_SYM(sec, thea_mac_tls.SSLCreateContext, "SSLCreateContext");
    THEA_LOAD_SYM(sec, thea_mac_tls.SSLSetIOFuncs, "SSLSetIOFuncs");
    THEA_LOAD_SYM(sec, thea_mac_tls.SSLSetConnection, "SSLSetConnection");
    THEA_LOAD_SYM(sec, thea_mac_tls.SSLSetPeerDomainName, "SSLSetPeerDomainName");
    THEA_LOAD_SYM(sec, thea_mac_tls.SSLSetProtocolVersionMin, "SSLSetProtocolVersionMin");
    THEA_LOAD_SYM(sec, thea_mac_tls.SSLSetSessionOption, "SSLSetSessionOption");
    THEA_LOAD_SYM(sec, thea_mac_tls.SSLHandshake, "SSLHandshake");
    THEA_LOAD_SYM(sec, thea_mac_tls.SSLCopyPeerTrust, "SSLCopyPeerTrust");
    THEA_LOAD_SYM(sec, thea_mac_tls.SSLRead, "SSLRead");
    THEA_LOAD_SYM(sec, thea_mac_tls.SSLWrite, "SSLWrite");
    THEA_LOAD_SYM(sec, thea_mac_tls.SSLClose, "SSLClose");
    THEA_LOAD_SYM(sec, thea_mac_tls.SSLSetCertificate, "SSLSetCertificate");

    THEA_LOAD_SYM(sec, thea_mac_tls.SecItemImport, "SecItemImport");
    THEA_LOAD_SYM(sec, thea_mac_tls.SecPKCS12Import, "SecPKCS12Import");
    THEA_LOAD_SYM(sec, thea_mac_tls.SecTrustSetAnchorCertificates, "SecTrustSetAnchorCertificates");
    THEA_LOAD_SYM(sec, thea_mac_tls.SecTrustSetAnchorCertificatesOnly, "SecTrustSetAnchorCertificatesOnly");
    THEA_LOAD_SYM(sec, thea_mac_tls.SecTrustSetPolicies, "SecTrustSetPolicies");
    THEA_LOAD_SYM(sec, thea_mac_tls.SecTrustEvaluateWithError, "SecTrustEvaluateWithError");
    THEA_LOAD_SYM(sec, thea_mac_tls.SecPolicyCreateSSL, "SecPolicyCreateSSL");

    const void *const *p_pass = (const void *const *)dlsym(sec, "kSecImportExportPassphrase");
    const void *const *p_id = (const void *const *)dlsym(sec, "kSecImportItemIdentity");
    if (!p_pass || !p_id) return;
    thea_mac_tls.kSecImportExportPassphrase = *p_pass;
    thea_mac_tls.kSecImportItemIdentity = *p_id;
    thea_mac_tls.ready = 1;
}
#undef THEA_LOAD_SYM

static int thea_mac_tls_ensure(void) {
    pthread_once(&thea_mac_tls_once, thea_mac_tls_init_once);
    return thea_mac_tls.ready;
}

struct thea_tls_conn {
    int fd;
    int32_t timeout_ms;
    int64_t op_deadline_ms;
    int timed_out;
    int eof;
    int fatal_err;
    thea_ssl_ctx_t ssl;
    thea_cf_ref_t custom_anchors;
};

static void thea_tls_conn_destroy(void *ptr) {
    struct thea_tls_conn *c = (struct thea_tls_conn *)ptr;
    if (!c) return;
    c->timed_out = 0;
    c->op_deadline_ms = thea_poll_now_ms() + 500LL;
    if (c->ssl) {
        (void)thea_mac_tls.SSLClose(c->ssl);
        thea_mac_tls.CFRelease(c->ssl);
    }
    if (c->custom_anchors) thea_mac_tls.CFRelease(c->custom_anchors);
    if (c->fd >= 0) close(c->fd);
    free(c);
}

static thea_osstatus_t tls_read_cb(thea_ssl_conn_t conn_ref, void *data, size_t *data_len) {
    struct thea_tls_conn *c = (struct thea_tls_conn *)(uintptr_t)conn_ref;
    size_t want = *data_len;
    size_t got = 0;
    while (got < want) {
        if (c->op_deadline_ms > 0) {
            for (;;) {
                int64_t rem = c->op_deadline_ms - thea_poll_now_ms();
                if (rem <= 0) {
                    c->timed_out = 1;
                    *data_len = got;
                    return THEA_ERR_SSL_CLOSED_ABORT;
                }
                int wait_ms = rem > (int64_t)INT_MAX ? INT_MAX : (int)rem;
                struct pollfd pfd;
                pfd.fd = c->fd;
                pfd.events = POLLIN;
                pfd.revents = 0;
                int pr = poll(&pfd, 1, wait_ms);
                if (pr < 0 && errno == EINTR) continue;
                if (pr == 0) {
                    c->timed_out = 1;
                    *data_len = got;
                    return THEA_ERR_SSL_CLOSED_ABORT;
                }
                if (pr < 0) {
                    *data_len = got;
                    return THEA_ERR_SSL_CLOSED_ABORT;
                }
                break;
            }
        }
        ssize_t n = recv(c->fd, (char *)data + got, want - got, 0);
        if (n < 0) {
            if (errno == EINTR) continue;
            *data_len = got;
            if (errno == EAGAIN || errno == EWOULDBLOCK) return THEA_ERR_SSL_WOULD_BLOCK;
            return THEA_ERR_SSL_CLOSED_ABORT;
        }
        if (n == 0) {
            *data_len = got;
            /* Partial record read hitting EOF is an abrupt truncation, never graceful. */
            return got > 0 ? THEA_ERR_SSL_CLOSED_ABORT : THEA_ERR_SSL_CLOSED_GRACEFUL;
        }
        got += (size_t)n;
    }
    *data_len = got;
    return 0;
}

static thea_osstatus_t tls_write_cb(thea_ssl_conn_t conn_ref, const void *data, size_t *data_len) {
    struct thea_tls_conn *c = (struct thea_tls_conn *)(uintptr_t)conn_ref;
    size_t want = *data_len;
    size_t sent = 0;
    while (sent < want) {
        if (c->op_deadline_ms > 0) {
            for (;;) {
                int64_t rem = c->op_deadline_ms - thea_poll_now_ms();
                if (rem <= 0) {
                    c->timed_out = 1;
                    *data_len = sent;
                    return THEA_ERR_SSL_CLOSED_ABORT;
                }
                int wait_ms = rem > (int64_t)INT_MAX ? INT_MAX : (int)rem;
                struct pollfd pfd;
                pfd.fd = c->fd;
                pfd.events = POLLOUT;
                pfd.revents = 0;
                int pr = poll(&pfd, 1, wait_ms);
                if (pr < 0 && errno == EINTR) continue;
                if (pr == 0) {
                    c->timed_out = 1;
                    *data_len = sent;
                    return THEA_ERR_SSL_CLOSED_ABORT;
                }
                if (pr < 0) {
                    *data_len = sent;
                    return THEA_ERR_SSL_CLOSED_ABORT;
                }
                break;
            }
        }
        ssize_t n = send(c->fd, (const char *)data + sent, want - sent, 0);
        if (n < 0) {
            if (errno == EINTR) continue;
            *data_len = sent;
            if (errno == EAGAIN || errno == EWOULDBLOCK) return THEA_ERR_SSL_WOULD_BLOCK;
            return THEA_ERR_SSL_CLOSED_ABORT;
        }
        if (n == 0) {
            *data_len = sent;
            return THEA_ERR_SSL_CLOSED_ABORT;
        }
        sent += (size_t)n;
    }
    *data_len = sent;
    return 0;
}

static thea_cf_ref_t load_pem_certs(const char *ca_path) {
    FILE *f = fopen(ca_path, "rb");
    if (!f) return NULL;
    if (fseek(f, 0, SEEK_END) != 0) { fclose(f); return NULL; }
    long sz = ftell(f);
    if (fseek(f, 0, SEEK_SET) != 0 || sz <= 0 || sz > 4 * 1024 * 1024) { fclose(f); return NULL; }
    uint8_t *raw = malloc((size_t)sz);
    if (!raw) { fclose(f); return NULL; }
    if (fread(raw, 1, (size_t)sz, f) != (size_t)sz) { free(raw); fclose(f); return NULL; }
    fclose(f);
    thea_cf_ref_t cf_data = thea_mac_tls.CFDataCreate(NULL, raw, (thea_cf_index_t)sz);
    free(raw);
    if (!cf_data) return NULL;
    int32_t fmt = THEA_SEC_FORMAT_PEM_SEQUENCE;
    int32_t itype = THEA_SEC_ITEM_TYPE_CERTIFICATE;
    thea_cf_ref_t items = NULL;
    thea_osstatus_t st = thea_mac_tls.SecItemImport(cf_data, NULL, &fmt, &itype, 0, NULL, NULL, &items);
    thea_mac_tls.CFRelease(cf_data);
    if (st != 0 || !items || thea_mac_tls.CFArrayGetCount(items) == 0) {
        if (items) thea_mac_tls.CFRelease(items);
        return NULL;
    }
    return items;
}

void *thea_sys_tls_connect(const char *host, int32_t port, int32_t timeout_ms, const char *ca_path) {
    if (!host || !host[0] || port < 1 || port > 65535 || timeout_ms < 0)
        return sys_buf_from_bytes("invalid TLS arguments", 21, -EINVAL);
    char norm_host[256];
    int is_ip = 0;
    if (thea_tls_normalize_host(host, norm_host, sizeof(norm_host), &is_ip) != 0)
        return sys_buf_from_bytes("invalid TLS host", 16, -EINVAL);
    if (!thea_mac_tls_ensure())
        return sys_buf_from_bytes("macOS Security.framework unavailable", 36, -ENOSYS);
    int64_t fd = thea_sys_tcp_connect(norm_host, port, timeout_ms);
    if (fd < 0) return sys_buf_new((int32_t)fd);
    struct thea_tls_conn *c = calloc(1, sizeof(*c));
    if (!c) { close((int)fd); thea_sys_oom(); }
    c->fd = (int)fd;
    c->timeout_ms = timeout_ms > 0 ? timeout_ms : 10000;
    c->ssl = thea_mac_tls.SSLCreateContext(NULL, THEA_SSL_CLIENT_SIDE, THEA_SSL_STREAM_TYPE);
    if (!c->ssl) {
        close(c->fd); free(c);
        return sys_buf_new(-ENOMEM);
    }
    thea_mac_tls.SSLSetIOFuncs(c->ssl, tls_read_cb, tls_write_cb);
    thea_mac_tls.SSLSetConnection(c->ssl, c);
    /* RFC 6066: send SNI only for DNS hostnames, never IP address literals. */
    if (!is_ip) {
        thea_mac_tls.SSLSetPeerDomainName(c->ssl, norm_host, strlen(norm_host));
    }
    thea_mac_tls.SSLSetProtocolVersionMin(c->ssl, THEA_TLS_PROTOCOL_12);
    if (ca_path && ca_path[0]) {
        c->custom_anchors = load_pem_certs(ca_path);
        if (!c->custom_anchors) {
            thea_mac_tls.CFRelease(c->ssl); close(c->fd); free(c);
            return sys_buf_from_bytes("failed to load CA bundle", 24, -EINVAL);
        }
    }
    /* Always manually evaluate peer trust via SecPolicyCreateSSL + SecTrustEvaluateWithError
     * so BOTH system roots and custom CA paths enforce chain + hostname/IP verification. */
    if (thea_mac_tls.SSLSetSessionOption(c->ssl, THEA_SSL_OPT_BREAK_ON_SERVER_AUTH, 1) != 0) {
        thea_mac_tls.CFRelease(c->ssl);
        if (c->custom_anchors) thea_mac_tls.CFRelease(c->custom_anchors);
        close(c->fd); free(c);
        return sys_buf_from_bytes("failed to configure TLS auth", 28, -EIO);
    }
    c->op_deadline_ms = thea_poll_now_ms() + (int64_t)c->timeout_ms;
    thea_osstatus_t st;
    int auth_verified = 0;
    for (;;) {
        if (thea_poll_now_ms() >= c->op_deadline_ms) {
            c->timed_out = 1;
            st = THEA_ERR_SSL_CLOSED_ABORT;
            break;
        }
        st = thea_mac_tls.SSLHandshake(c->ssl);
        if (st == THEA_ERR_SSL_SERVER_AUTH_COMPLETED) {
            thea_cf_ref_t trust = NULL;
            if (thea_mac_tls.SSLCopyPeerTrust(c->ssl, &trust) != 0 || !trust) {
                st = THEA_ERR_SSL_XCERT_CHAIN_INVALID;
                break;
            }
            thea_cf_ref_t cf_host = thea_mac_tls.CFStringCreateWithCString(NULL, norm_host, THEA_CF_STRING_UTF8);
            thea_cf_ref_t policy = cf_host ? thea_mac_tls.SecPolicyCreateSSL(1, cf_host) : NULL;
            if (cf_host) thea_mac_tls.CFRelease(cf_host);
            if (!policy || thea_mac_tls.SecTrustSetPolicies(trust, policy) != 0) {
                if (policy) thea_mac_tls.CFRelease(policy);
                thea_mac_tls.CFRelease(trust);
                st = THEA_ERR_SSL_XCERT_CHAIN_INVALID;
                break;
            }
            thea_mac_tls.CFRelease(policy);
            if (c->custom_anchors) {
                if (thea_mac_tls.SecTrustSetAnchorCertificates(trust, c->custom_anchors) != 0 ||
                    thea_mac_tls.SecTrustSetAnchorCertificatesOnly(trust, 1) != 0) {
                    thea_mac_tls.CFRelease(trust);
                    st = THEA_ERR_SSL_XCERT_CHAIN_INVALID;
                    break;
                }
            }
            thea_cf_ref_t err_ref = NULL;
            bool ok = thea_mac_tls.SecTrustEvaluateWithError(trust, &err_ref);
            if (err_ref) thea_mac_tls.CFRelease(err_ref);
            thea_mac_tls.CFRelease(trust);
            if (!ok) {
                st = THEA_ERR_SSL_XCERT_CHAIN_INVALID;
                break;
            }
            auth_verified = 1;
            continue;
        }
        if (st != THEA_ERR_SSL_WOULD_BLOCK || c->timed_out) break;
    }
    if (st == 0 && !auth_verified) {
        st = THEA_ERR_SSL_XCERT_CHAIN_INVALID;
    }
    if (st != 0) {
        int timed_out = c->timed_out;
        thea_tls_conn_destroy(c);
        if (timed_out) return sys_buf_from_bytes("TLS handshake timed out", 23, -ETIMEDOUT);
        char msg[96];
        snprintf(msg, sizeof(msg), "TLS handshake failed (OSStatus %d)", (int)st);
        return sys_buf_from_bytes(msg, (int64_t)strlen(msg), -ECONNABORTED);
    }
    uint64_t hid = thea_tls_handle_register(c);
    if (hid == 0) {
        thea_tls_conn_destroy(c);
        return sys_buf_new(-ENOMEM);
    }
    struct thea_sys_buf *res = sys_buf_new(0);
    res->extra_len = (int64_t)hid;
    return res;
}

static void *thea_mac_tls_read_conn(struct thea_tls_conn *c, int64_t max_bytes) {
    if (max_bytes < 0) return sys_buf_new(-EINVAL);
    if (max_bytes == 0) return sys_buf_from_bytes("", 0, 0);
    if (c->fatal_err != 0) return sys_buf_new(c->fatal_err);
    if (c->eof) return sys_buf_from_bytes("", 0, 0);
    size_t want = max_bytes > (int64_t)THEA_TLS_MAX_READ_CHUNK ? (size_t)THEA_TLS_MAX_READ_CHUNK : (size_t)max_bytes;
    char *buf = malloc(want + 1);
    if (!buf) thea_sys_oom();
    size_t processed = 0;
    thea_osstatus_t st = 0;
    c->timed_out = 0;
    c->op_deadline_ms = c->timeout_ms > 0 ? (thea_poll_now_ms() + (int64_t)c->timeout_ms) : 0;
    for (;;) {
        if (c->op_deadline_ms > 0 && thea_poll_now_ms() >= c->op_deadline_ms) {
            c->timed_out = 1;
            st = THEA_ERR_SSL_CLOSED_ABORT;
            break;
        }
        processed = 0;
        st = thea_mac_tls.SSLRead(c->ssl, buf, want, &processed);
        if (st == THEA_ERR_SSL_WOULD_BLOCK && processed == 0 && !c->timed_out) continue;
        break;
    }
    if (st == THEA_ERR_SSL_CLOSED_GRACEFUL) {
        c->eof = 1;
        struct thea_sys_buf *res = sys_buf_from_bytes(buf, (int64_t)processed, 0);
        free(buf);
        return res;
    }
    if (st == 0) {
        struct thea_sys_buf *res = sys_buf_from_bytes(buf, (int64_t)processed, 0);
        free(buf);
        return res;
    }
    int32_t err_code = c->timed_out ? -ETIMEDOUT
        : ((st == THEA_ERR_SSL_CLOSED_NO_NOTIFY || st == THEA_ERR_SSL_CLOSED_ABORT) ? -ECONNRESET : -EIO);
    if (processed > 0) {
        if (!c->timed_out) c->fatal_err = err_code;
        struct thea_sys_buf *res = sys_buf_from_bytes(buf, (int64_t)processed, 0);
        free(buf);
        return res;
    }
    free(buf);
    return sys_buf_new(err_code);
}

void *thea_sys_tls_read(uint64_t handle, int64_t max_bytes) {
    struct thea_tls_conn *c = (struct thea_tls_conn *)thea_tls_handle_acquire(handle);
    if (!c) return sys_buf_new(-EBADF);
    void *res = thea_mac_tls_read_conn(c, max_bytes);
    thea_tls_handle_release(handle);
    return res;
}

static int64_t thea_mac_tls_write_conn(struct thea_tls_conn *c, const char *data, int64_t len) {
    if (len < 0 || (len > 0 && !data)) return -EINVAL;
    if (len == 0) return 0;
    int64_t off = 0;
    c->timed_out = 0;
    c->op_deadline_ms = c->timeout_ms > 0 ? (thea_poll_now_ms() + (int64_t)c->timeout_ms) : 0;
    while (off < len) {
        if (c->op_deadline_ms > 0 && thea_poll_now_ms() >= c->op_deadline_ms) {
            c->timed_out = 1;
            return -ETIMEDOUT;
        }
        size_t processed = 0;
        thea_osstatus_t st = thea_mac_tls.SSLWrite(c->ssl, data + off, (size_t)(len - off), &processed);
        off += (int64_t)processed;
        if (st == THEA_ERR_SSL_WOULD_BLOCK && !c->timed_out) continue;
        if (st != 0) return c->timed_out ? -ETIMEDOUT : -EIO;
    }
    return len;
}

int64_t thea_sys_tls_write(uint64_t handle, const char *data, int64_t len) {
    struct thea_tls_conn *c = (struct thea_tls_conn *)thea_tls_handle_acquire(handle);
    if (!c) return -EBADF;
    int64_t rc = thea_mac_tls_write_conn(c, data, len);
    thea_tls_handle_release(handle);
    return rc;
}

void *thea_sys_tls_accept(int64_t fd, const char *cert_path, const char *key_or_pass) {
    if (fd < 0 || fd > (int64_t)INT_MAX || !cert_path || !cert_path[0])
        return sys_buf_from_bytes("invalid tls accept args", 23, -EINVAL);
    if (!thea_mac_tls_ensure())
        return sys_buf_from_bytes("macOS Security.framework unavailable", 36, -ENOSYS);
    FILE *f = fopen(cert_path, "rb");
    if (!f) return sys_buf_from_bytes("cannot open PKCS12 identity file", 32, -ENOENT);
    if (fseek(f, 0, SEEK_END) != 0) { fclose(f); return sys_buf_from_bytes("invalid PKCS12 size", 19, -EINVAL); }
    long sz = ftell(f);
    if (fseek(f, 0, SEEK_SET) != 0 || sz <= 0 || sz > 4 * 1024 * 1024) {
        fclose(f);
        return sys_buf_from_bytes("invalid PKCS12 size", 19, -EINVAL);
    }
    uint8_t *raw = malloc((size_t)sz);
    if (!raw) { fclose(f); thea_sys_oom(); }
    if (fread(raw, 1, (size_t)sz, f) != (size_t)sz) {
        free(raw); fclose(f);
        return sys_buf_from_bytes("read PKCS12 failed", 18, -EIO);
    }
    fclose(f);
    thea_cf_ref_t p12_data = thea_mac_tls.CFDataCreate(NULL, raw, (thea_cf_index_t)sz);
    free(raw);
    if (!p12_data) return sys_buf_from_bytes("CFDataCreate failed", 19, -ENOMEM);
    thea_cf_ref_t pass_str = thea_mac_tls.CFStringCreateWithCString(NULL, key_or_pass ? key_or_pass : "", THEA_CF_STRING_UTF8);
    if (!pass_str) {
        thea_mac_tls.CFRelease(p12_data);
        return sys_buf_from_bytes("invalid PKCS12 passphrase encoding", 34, -EINVAL);
    }
    const void *keys[] = { thea_mac_tls.kSecImportExportPassphrase };
    const void *vals[] = { pass_str };
    thea_cf_ref_t opts = thea_mac_tls.CFDictionaryCreate(NULL, keys, vals, 1, thea_mac_tls.cf_dict_key_cbs, thea_mac_tls.cf_dict_val_cbs);
    if (!opts) {
        thea_mac_tls.CFRelease(pass_str);
        thea_mac_tls.CFRelease(p12_data);
        return sys_buf_from_bytes("CFDictionaryCreate failed", 25, -ENOMEM);
    }
    thea_cf_ref_t items = NULL;
    thea_osstatus_t st = thea_mac_tls.SecPKCS12Import(p12_data, opts, &items);
    thea_mac_tls.CFRelease(opts);
    thea_mac_tls.CFRelease(pass_str);
    thea_mac_tls.CFRelease(p12_data);
    if (st != 0 || !items || thea_mac_tls.CFArrayGetCount(items) == 0) {
        if (items) thea_mac_tls.CFRelease(items);
        return sys_buf_from_bytes("SecPKCS12Import failed", 22, -EINVAL);
    }
    thea_cf_ref_t dict = thea_mac_tls.CFArrayGetValueAtIndex(items, 0);
    const void *identity = dict ? thea_mac_tls.CFDictionaryGetValue(dict, thea_mac_tls.kSecImportItemIdentity) : NULL;
    if (!identity) {
        thea_mac_tls.CFRelease(items);
        return sys_buf_from_bytes("PKCS12 missing identity", 23, -EINVAL);
    }
    const void *cert_arr_vals[] = { identity };
    thea_cf_ref_t cert_arr = thea_mac_tls.CFArrayCreate(NULL, cert_arr_vals, 1, thea_mac_tls.cf_array_cbs);
    if (!cert_arr) {
        thea_mac_tls.CFRelease(items);
        return sys_buf_new(-ENOMEM);
    }
    struct thea_tls_conn *c = calloc(1, sizeof(*c));
    if (!c) { thea_mac_tls.CFRelease(cert_arr); thea_mac_tls.CFRelease(items); thea_sys_oom(); }
    c->fd = (int)fd;
    set_nosigpipe(c->fd);
    c->timeout_ms = 10000;
    c->ssl = thea_mac_tls.SSLCreateContext(NULL, THEA_SSL_SERVER_SIDE, THEA_SSL_STREAM_TYPE);
    if (!c->ssl) {
        thea_mac_tls.CFRelease(cert_arr); thea_mac_tls.CFRelease(items); free(c);
        return sys_buf_new(-ENOMEM);
    }
    thea_mac_tls.SSLSetIOFuncs(c->ssl, tls_read_cb, tls_write_cb);
    thea_mac_tls.SSLSetConnection(c->ssl, c);
    thea_mac_tls.SSLSetProtocolVersionMin(c->ssl, THEA_TLS_PROTOCOL_12);
    st = thea_mac_tls.SSLSetCertificate(c->ssl, cert_arr);
    thea_mac_tls.CFRelease(cert_arr);
    thea_mac_tls.CFRelease(items);
    if (st != 0) {
        thea_mac_tls.CFRelease(c->ssl); free(c);
        return sys_buf_from_bytes("SSLSetCertificate failed", 24, -EINVAL);
    }
    c->op_deadline_ms = thea_poll_now_ms() + (int64_t)c->timeout_ms;
    do {
        if (thea_poll_now_ms() >= c->op_deadline_ms) {
            c->timed_out = 1;
            st = THEA_ERR_SSL_CLOSED_ABORT;
            break;
        }
        st = thea_mac_tls.SSLHandshake(c->ssl);
    } while (st == THEA_ERR_SSL_WOULD_BLOCK && !c->timed_out);
    if (st != 0) {
        int timed_out = c->timed_out;
        c->op_deadline_ms = thea_poll_now_ms() + 200LL;
        (void)thea_mac_tls.SSLClose(c->ssl);
        thea_mac_tls.CFRelease(c->ssl);
        free(c);
        if (timed_out) return sys_buf_from_bytes("TLS server handshake timed out", 30, -ETIMEDOUT);
        char msg[96];
        snprintf(msg, sizeof(msg), "TLS server handshake failed (OSStatus %d)", (int)st);
        return sys_buf_from_bytes(msg, (int64_t)strlen(msg), -ECONNABORTED);
    }
    uint64_t hid = thea_tls_handle_register(c);
    if (hid == 0) {
        thea_mac_tls.CFRelease(c->ssl);
        free(c);
        return sys_buf_new(-ENOMEM);
    }
    struct thea_sys_buf *res = sys_buf_new(0);
    res->extra_len = (int64_t)hid;
    return res;
}
#elif defined(_WIN32)
typedef SECURITY_STATUS (WINAPI *thea_acq_cred_fn_t)(LPSTR, LPSTR, ULONG, void *, void *, SEC_GET_KEY_FN, void *, PCredHandle, PTimeStamp);
typedef SECURITY_STATUS (WINAPI *thea_init_sec_fn_t)(PCredHandle, PCtxtHandle, LPSTR, ULONG, ULONG, ULONG, PSecBufferDesc, ULONG, PCtxtHandle, PSecBufferDesc, PULONG, PTimeStamp);
typedef SECURITY_STATUS (WINAPI *thea_encrypt_fn_t)(PCtxtHandle, ULONG, PSecBufferDesc, ULONG);
typedef SECURITY_STATUS (WINAPI *thea_decrypt_fn_t)(PCtxtHandle, PSecBufferDesc, ULONG, PULONG);
typedef SECURITY_STATUS (WINAPI *thea_query_ctx_fn_t)(PCtxtHandle, ULONG, void *);
typedef SECURITY_STATUS (WINAPI *thea_del_ctx_fn_t)(PCtxtHandle);
typedef SECURITY_STATUS (WINAPI *thea_free_cred_fn_t)(PCredHandle);
typedef SECURITY_STATUS (WINAPI *thea_free_buf_fn_t)(PVOID);
typedef SECURITY_STATUS (WINAPI *thea_apply_tok_fn_t)(PCtxtHandle, PSecBufferDesc);

typedef BOOL (WINAPI *thea_cert_get_chain_fn_t)(HCERTCHAINENGINE, PCCERT_CONTEXT, LPFILETIME, HCERTSTORE, PCERT_CHAIN_PARA, DWORD, LPVOID, PCCERT_CHAIN_CONTEXT *);
typedef BOOL (WINAPI *thea_cert_verify_pol_fn_t)(LPCSTR, PCCERT_CHAIN_CONTEXT, PCERT_CHAIN_POLICY_PARA, PCERT_CHAIN_POLICY_STATUS);
typedef VOID (WINAPI *thea_cert_free_chain_fn_t)(PCCERT_CHAIN_CONTEXT);
typedef BOOL (WINAPI *thea_cert_free_ctx_fn_t)(PCCERT_CONTEXT);
typedef HCERTSTORE (WINAPI *thea_cert_open_store_fn_t)(LPCSTR, DWORD, HCRYPTPROV_LEGACY, DWORD, const void *);
typedef BOOL (WINAPI *thea_cert_close_store_fn_t)(HCERTSTORE, DWORD);
typedef BOOL (WINAPI *thea_cert_add_enc_fn_t)(HCERTSTORE, DWORD, const BYTE *, DWORD, DWORD, PCCERT_CONTEXT *);
typedef BOOL (WINAPI *thea_crypt_str_bin_fn_t)(LPCSTR, DWORD, DWORD, BYTE *, DWORD *, DWORD *, DWORD *);
typedef BOOL (WINAPI *thea_cert_create_eng_fn_t)(PCERT_CHAIN_ENGINE_CONFIG, HCERTCHAINENGINE *);
typedef VOID (WINAPI *thea_cert_free_eng_fn_t)(HCERTCHAINENGINE);

struct thea_win_tls_api {
    int ready;
    thea_acq_cred_fn_t AcquireCredentialsHandleA;
    thea_init_sec_fn_t InitializeSecurityContextA;
    thea_encrypt_fn_t EncryptMessage;
    thea_decrypt_fn_t DecryptMessage;
    thea_query_ctx_fn_t QueryContextAttributesA;
    thea_del_ctx_fn_t DeleteSecurityContext;
    thea_free_cred_fn_t FreeCredentialsHandle;
    thea_free_buf_fn_t FreeContextBuffer;
    thea_apply_tok_fn_t ApplyControlToken;

    thea_cert_get_chain_fn_t CertGetCertificateChain;
    thea_cert_verify_pol_fn_t CertVerifyCertificateChainPolicy;
    thea_cert_free_chain_fn_t CertFreeCertificateChain;
    thea_cert_free_ctx_fn_t CertFreeCertificateContext;
    thea_cert_open_store_fn_t CertOpenStore;
    thea_cert_close_store_fn_t CertCloseStore;
    thea_cert_add_enc_fn_t CertAddEncodedCertificateToStore;
    thea_crypt_str_bin_fn_t CryptStringToBinaryA;
    thea_cert_create_eng_fn_t CertCreateCertificateChainEngine;
    thea_cert_free_eng_fn_t CertFreeCertificateChainEngine;
};

static struct thea_win_tls_api thea_win_tls;
static INIT_ONCE thea_win_tls_once = INIT_ONCE_STATIC_INIT;

#define THEA_WIN_SYM(mod, field, name) do { \
    FARPROC _p = GetProcAddress((mod), (name)); \
    if (!_p) return TRUE; \
    memcpy(&(field), &_p, sizeof(field)); \
} while (0)

static BOOL CALLBACK thea_win_tls_init_cb(PINIT_ONCE once, PVOID param, PVOID *ctx) {
    (void)once; (void)param; (void)ctx;
    HMODULE sec = LoadLibraryA("secur32.dll");
    HMODULE cry = LoadLibraryA("crypt32.dll");
    if (!sec || !cry) return TRUE;
    THEA_WIN_SYM(sec, thea_win_tls.AcquireCredentialsHandleA, "AcquireCredentialsHandleA");
    THEA_WIN_SYM(sec, thea_win_tls.InitializeSecurityContextA, "InitializeSecurityContextA");
    THEA_WIN_SYM(sec, thea_win_tls.EncryptMessage, "EncryptMessage");
    THEA_WIN_SYM(sec, thea_win_tls.DecryptMessage, "DecryptMessage");
    THEA_WIN_SYM(sec, thea_win_tls.QueryContextAttributesA, "QueryContextAttributesA");
    THEA_WIN_SYM(sec, thea_win_tls.DeleteSecurityContext, "DeleteSecurityContext");
    THEA_WIN_SYM(sec, thea_win_tls.FreeCredentialsHandle, "FreeCredentialsHandle");
    THEA_WIN_SYM(sec, thea_win_tls.FreeContextBuffer, "FreeContextBuffer");
    THEA_WIN_SYM(sec, thea_win_tls.ApplyControlToken, "ApplyControlToken");

    THEA_WIN_SYM(cry, thea_win_tls.CertGetCertificateChain, "CertGetCertificateChain");
    THEA_WIN_SYM(cry, thea_win_tls.CertVerifyCertificateChainPolicy, "CertVerifyCertificateChainPolicy");
    THEA_WIN_SYM(cry, thea_win_tls.CertFreeCertificateChain, "CertFreeCertificateChain");
    THEA_WIN_SYM(cry, thea_win_tls.CertFreeCertificateContext, "CertFreeCertificateContext");
    THEA_WIN_SYM(cry, thea_win_tls.CertOpenStore, "CertOpenStore");
    THEA_WIN_SYM(cry, thea_win_tls.CertCloseStore, "CertCloseStore");
    THEA_WIN_SYM(cry, thea_win_tls.CertAddEncodedCertificateToStore, "CertAddEncodedCertificateToStore");
    THEA_WIN_SYM(cry, thea_win_tls.CryptStringToBinaryA, "CryptStringToBinaryA");
    THEA_WIN_SYM(cry, thea_win_tls.CertCreateCertificateChainEngine, "CertCreateCertificateChainEngine");
    THEA_WIN_SYM(cry, thea_win_tls.CertFreeCertificateChainEngine, "CertFreeCertificateChainEngine");

    thea_win_tls.ready = 1;
    return TRUE;
}
#undef THEA_WIN_SYM

static int thea_win_tls_ensure(void) {
    InitOnceExecuteOnce(&thea_win_tls_once, thea_win_tls_init_cb, NULL, NULL);
    return thea_win_tls.ready;
}

struct thea_tls_conn {
    SOCKET sock;
    int32_t timeout_ms;
    uint64_t op_deadline_ms;
    char *host;
    int is_ip;
    CredHandle cred;
    CtxtHandle ctx;
    int has_cred;
    int has_ctx;
    SecPkgContext_StreamSizes sizes;
    HCERTSTORE custom_store;
    HCERTCHAINENGINE custom_engine;
    char *enc_buf;
    size_t enc_len;
    size_t enc_cap;
    char *plain_buf;
    size_t plain_off;
    size_t plain_len;
    size_t plain_cap;
    int eof;
};

static uint64_t thea_win_now_ms(void) {
    return (uint64_t)GetTickCount64();
}

static int win_tls_send_all(SOCKET s, const char *data, size_t len, uint64_t deadline_ms) {
    size_t off = 0;
    while (off < len) {
        if (deadline_ms > 0) {
            uint64_t now = thea_win_now_ms();
            if (now >= deadline_ms) return -ETIMEDOUT;
            uint64_t rem_ms = deadline_ms - now;
            int wait_ms = rem_ms > (uint64_t)INT_MAX ? INT_MAX : (int)rem_ms;
            WSAPOLLFD pfd;
            pfd.fd = s;
            pfd.events = POLLWRNORM;
            pfd.revents = 0;
            int pr = WSAPoll(&pfd, 1, wait_ms);
            if (pr == 0) return -ETIMEDOUT;
            if (pr < 0) return -wsa_err_to_errno(WSAGetLastError());
        }
        size_t rem = len - off;
        int chunk = rem > (size_t)INT_MAX ? INT_MAX : (int)rem;
        int n = send(s, data + off, chunk, 0);
        if (n < 0) {
            int werr = WSAGetLastError();
            if (werr == WSAEINTR) continue;
            return -wsa_err_to_errno(werr);
        }
        if (n == 0) return -ECONNRESET;
        off += (size_t)n;
    }
    return 0;
}

static int win_tls_recv_more(struct thea_tls_conn *c) {
    if (c->op_deadline_ms > 0) {
        uint64_t now = thea_win_now_ms();
        if (now >= c->op_deadline_ms) return -ETIMEDOUT;
        uint64_t rem_ms = c->op_deadline_ms - now;
        int wait_ms = rem_ms > (uint64_t)INT_MAX ? INT_MAX : (int)rem_ms;
        WSAPOLLFD pfd;
        pfd.fd = c->sock;
        pfd.events = POLLRDNORM;
        pfd.revents = 0;
        int pr = WSAPoll(&pfd, 1, wait_ms);
        if (pr == 0) return -ETIMEDOUT;
        if (pr < 0) return -wsa_err_to_errno(WSAGetLastError());
    }
    if (c->enc_len + 16384 > c->enc_cap) {
        size_t ncap = c->enc_cap ? c->enc_cap * 2 : 32768;
        while (ncap < c->enc_len + 16384) ncap *= 2;
        if (ncap > 32u * 1024u * 1024u) return -ENOMEM;
        char *nb = realloc(c->enc_buf, ncap);
        if (!nb) thea_sys_oom();
        c->enc_buf = nb;
        c->enc_cap = ncap;
    }
    int n;
    for (;;) {
        n = recv(c->sock, c->enc_buf + c->enc_len, (int)(c->enc_cap - c->enc_len), 0);
        if (n < 0 && WSAGetLastError() == WSAEINTR) continue;
        break;
    }
    if (n < 0) return -wsa_err_to_errno(WSAGetLastError());
    if (n == 0) return 0;
    c->enc_len += (size_t)n;
    return n;
}

static int win_load_custom_ca(const char *ca_path, HCERTSTORE *store_out, HCERTCHAINENGINE *engine_out) {
    FILE *f = fopen(ca_path, "rb");
    if (!f) return -ENOENT;
    if (fseek(f, 0, SEEK_END) != 0) { fclose(f); return -EINVAL; }
    long sz = ftell(f);
    if (fseek(f, 0, SEEK_SET) != 0 || sz <= 0 || sz > 4 * 1024 * 1024) { fclose(f); return -EINVAL; }
    char *pem = malloc((size_t)sz + 1);
    if (!pem) { fclose(f); thea_sys_oom(); }
    if (fread(pem, 1, (size_t)sz, f) != (size_t)sz) { free(pem); fclose(f); return -EIO; }
    fclose(f);
    pem[sz] = '\0';

    HCERTSTORE store = thea_win_tls.CertOpenStore(CERT_STORE_PROV_MEMORY, 0, 0, CERT_STORE_CREATE_NEW_FLAG, NULL);
    if (!store) { free(pem); return -ENOMEM; }

    int count = 0;
    const char *cur = pem;
    const char *begin_tag = "-----BEGIN CERTIFICATE-----";
    const char *end_tag = "-----END CERTIFICATE-----";
    size_t end_len = strlen(end_tag);
    while ((cur = strstr(cur, begin_tag)) != NULL) {
        const char *endp = strstr(cur, end_tag);
        if (!endp) break;
        size_t block_len = (size_t)((endp + end_len) - cur);
        DWORD der_len = 0;
        if (thea_win_tls.CryptStringToBinaryA(cur, (DWORD)block_len, CRYPT_STRING_BASE64HEADER, NULL, &der_len, NULL, NULL) && der_len > 0) {
            BYTE *der = malloc(der_len);
            if (!der) { thea_win_tls.CertCloseStore(store, 0); free(pem); thea_sys_oom(); }
            if (thea_win_tls.CryptStringToBinaryA(cur, (DWORD)block_len, CRYPT_STRING_BASE64HEADER, der, &der_len, NULL, NULL) &&
                thea_win_tls.CertAddEncodedCertificateToStore(store, X509_ASN_ENCODING | PKCS_7_ASN_ENCODING, der, der_len, CERT_STORE_ADD_ALWAYS, NULL)) {
                count++;
            }
            free(der);
        }
        cur = endp + end_len;
    }
    free(pem);
    if (count == 0) {
        thea_win_tls.CertCloseStore(store, 0);
        return -EINVAL;
    }

    CERT_CHAIN_ENGINE_CONFIG cfg;
    memset(&cfg, 0, sizeof(cfg));
    cfg.cbSize = sizeof(cfg);
    cfg.hExclusiveRoot = store;
    HCERTCHAINENGINE engine = NULL;
    if (!thea_win_tls.CertCreateCertificateChainEngine(&cfg, &engine) || !engine) {
        thea_win_tls.CertCloseStore(store, 0);
        return -EIO;
    }
    *store_out = store;
    *engine_out = engine;
    return 0;
}

static int win_verify_server_cert(struct thea_tls_conn *c, const char *host) {
    if (!host || !host[0]) return -EINVAL;
    PCCERT_CONTEXT cert = NULL;
    SECURITY_STATUS st = thea_win_tls.QueryContextAttributesA(&c->ctx, SECPKG_ATTR_REMOTE_CERT_CONTEXT, &cert);
    if (st != SEC_E_OK || !cert) return -ECONNABORTED;

    CERT_CHAIN_PARA chain_para;
    memset(&chain_para, 0, sizeof(chain_para));
    chain_para.cbSize = sizeof(chain_para);
    PCCERT_CHAIN_CONTEXT chain = NULL;
    HCERTCHAINENGINE eng = c->custom_engine ? c->custom_engine : HCCE_CURRENT_USER;
    if (!thea_win_tls.CertGetCertificateChain(eng, cert, NULL, cert->hCertStore, &chain_para, 0, NULL, &chain) || !chain) {
        thea_win_tls.CertFreeCertificateContext(cert);
        return -ECONNABORTED;
    }

    wchar_t *whost = win_utf8_to_wide(host);
    if (!whost || !whost[0]) {
        free(whost);
        thea_win_tls.CertFreeCertificateChain(chain);
        thea_win_tls.CertFreeCertificateContext(cert);
        return -EINVAL;
    }

    SSL_EXTRA_CERT_CHAIN_POLICY_PARA ssl_pol;
    memset(&ssl_pol, 0, sizeof(ssl_pol));
    ssl_pol.cbSize = sizeof(ssl_pol);
    ssl_pol.dwAuthType = AUTHTYPE_SERVER;
    ssl_pol.pwszServerName = whost;

    CERT_CHAIN_POLICY_PARA pol_para;
    memset(&pol_para, 0, sizeof(pol_para));
    pol_para.cbSize = sizeof(pol_para);
    pol_para.pvExtraPolicyPara = &ssl_pol;

    CERT_CHAIN_POLICY_STATUS pol_status;
    memset(&pol_status, 0, sizeof(pol_status));
    pol_status.cbSize = sizeof(pol_status);

    BOOL ok = thea_win_tls.CertVerifyCertificateChainPolicy(CERT_CHAIN_POLICY_SSL, chain, &pol_para, &pol_status);
    DWORD perr = pol_status.dwError;
    free(whost);
    thea_win_tls.CertFreeCertificateChain(chain);
    thea_win_tls.CertFreeCertificateContext(cert);
    return (ok && perr == 0) ? 0 : -ECONNABORTED;
}

static void win_tls_destroy_conn(struct thea_tls_conn *c) {
    if (!c) return;
    if (c->has_ctx) thea_win_tls.DeleteSecurityContext(&c->ctx);
    if (c->has_cred) thea_win_tls.FreeCredentialsHandle(&c->cred);
    if (c->custom_engine) thea_win_tls.CertFreeCertificateChainEngine(c->custom_engine);
    if (c->custom_store) thea_win_tls.CertCloseStore(c->custom_store, 0);
    if (c->sock != INVALID_SOCKET) closesocket(c->sock);
    free(c->host);
    free(c->enc_buf);
    free(c->plain_buf);
    free(c);
}

static void thea_tls_conn_destroy(void *ptr) {
    struct thea_tls_conn *c = (struct thea_tls_conn *)ptr;
    if (!c) return;
    if (c->has_ctx && c->sock != INVALID_SOCKET) {
        DWORD shut = SCHANNEL_SHUTDOWN;
        SecBuffer tok = {sizeof(shut), SECBUFFER_TOKEN, &shut};
        SecBufferDesc desc = {SECBUFFER_VERSION, 1, &tok};
        if (thea_win_tls.ApplyControlToken(&c->ctx, &desc) == SEC_E_OK) {
            SecBuffer out_buf = {0, SECBUFFER_TOKEN, NULL};
            SecBufferDesc out_desc = {SECBUFFER_VERSION, 1, &out_buf};
            ULONG out_flags = 0;
            SECURITY_STATUS st = thea_win_tls.InitializeSecurityContextA(
                &c->cred, &c->ctx, NULL,
                ISC_REQ_SEQUENCE_DETECT | ISC_REQ_REPLAY_DETECT | ISC_REQ_CONFIDENTIALITY | ISC_REQ_ALLOCATE_MEMORY | ISC_REQ_STREAM,
                0, 0, NULL, 0, NULL, &out_desc, &out_flags, NULL);
            if ((st == SEC_E_OK || st == SEC_I_CONTEXT_EXPIRED || st == SEC_I_CONTINUE_NEEDED) &&
                out_buf.cbBuffer > 0 && out_buf.pvBuffer) {
                (void)win_tls_send_all(c->sock, (const char *)out_buf.pvBuffer, out_buf.cbBuffer, thea_win_now_ms() + 500ULL);
            }
            if (out_buf.pvBuffer) thea_win_tls.FreeContextBuffer(out_buf.pvBuffer);
        }
    }
    win_tls_destroy_conn(c);
}

static int win_tls_handshake_loop(struct thea_tls_conn *c, int initial) {
    ULONG flags = ISC_REQ_SEQUENCE_DETECT | ISC_REQ_REPLAY_DETECT |
                  ISC_REQ_CONFIDENTIALITY | ISC_REQ_ALLOCATE_MEMORY |
                  ISC_REQ_STREAM | ISC_REQ_MANUAL_CRED_VALIDATION;
    ULONG out_flags = 0;
    SECURITY_STATUS st = SEC_I_CONTINUE_NEEDED;
    /* RFC 6066: do not send SNI for IP literals. */
    LPSTR target = (c->host && !c->is_ip) ? (LPSTR)c->host : NULL;

    if (initial) {
        SecBuffer out_buf = {0, SECBUFFER_TOKEN, NULL};
        SecBufferDesc out_desc = {SECBUFFER_VERSION, 1, &out_buf};
        st = thea_win_tls.InitializeSecurityContextA(
            &c->cred, NULL, target, flags, 0, 0,
            NULL, 0, &c->ctx, &out_desc, &out_flags, NULL);
        if (st != SEC_I_CONTINUE_NEEDED && st != SEC_E_OK) {
            if (out_buf.pvBuffer) thea_win_tls.FreeContextBuffer(out_buf.pvBuffer);
            return -ECONNABORTED;
        }
        c->has_ctx = 1;
        if (out_buf.cbBuffer > 0 && out_buf.pvBuffer) {
            int srx = win_tls_send_all(c->sock, (const char *)out_buf.pvBuffer, out_buf.cbBuffer, c->op_deadline_ms);
            thea_win_tls.FreeContextBuffer(out_buf.pvBuffer);
            if (srx < 0) return srx;
        } else if (out_buf.pvBuffer) {
            thea_win_tls.FreeContextBuffer(out_buf.pvBuffer);
        }
    }

    while (st == SEC_I_CONTINUE_NEEDED || st == SEC_E_INCOMPLETE_MESSAGE) {
        if (c->op_deadline_ms > 0 && thea_win_now_ms() >= c->op_deadline_ms) return -ETIMEDOUT;
        if (c->enc_len == 0 || st == SEC_E_INCOMPLETE_MESSAGE) {
            int got = win_tls_recv_more(c);
            if (got < 0) return got;
            if (got == 0) return -ECONNRESET;
        }
        SecBuffer in_bufs[2];
        in_bufs[0].pvBuffer = c->enc_buf;
        in_bufs[0].cbBuffer = (unsigned long)c->enc_len;
        in_bufs[0].BufferType = SECBUFFER_TOKEN;
        in_bufs[1].pvBuffer = NULL;
        in_bufs[1].cbBuffer = 0;
        in_bufs[1].BufferType = SECBUFFER_EMPTY;
        SecBufferDesc in_desc = {SECBUFFER_VERSION, 2, in_bufs};

        SecBuffer out_bufs[2];
        out_bufs[0].pvBuffer = NULL;
        out_bufs[0].cbBuffer = 0;
        out_bufs[0].BufferType = SECBUFFER_TOKEN;
        out_bufs[1].pvBuffer = NULL;
        out_bufs[1].cbBuffer = 0;
        out_bufs[1].BufferType = SECBUFFER_ALERT;
        SecBufferDesc out_desc = {SECBUFFER_VERSION, 2, out_bufs};

        st = thea_win_tls.InitializeSecurityContextA(
            &c->cred, &c->ctx, target, flags, 0, 0,
            &in_desc, 0, NULL, &out_desc, &out_flags, NULL);

        int send_rc = 0;
        if (st == SEC_E_OK || st == SEC_I_CONTINUE_NEEDED || (FAILED(st) && (out_flags & ISC_RET_EXTENDED_ERROR))) {
            if (out_bufs[0].cbBuffer > 0 && out_bufs[0].pvBuffer) {
                send_rc = win_tls_send_all(c->sock, (const char *)out_bufs[0].pvBuffer, out_bufs[0].cbBuffer, c->op_deadline_ms);
            }
        }
        if (out_bufs[0].pvBuffer) thea_win_tls.FreeContextBuffer(out_bufs[0].pvBuffer);
        if (out_bufs[1].pvBuffer) thea_win_tls.FreeContextBuffer(out_bufs[1].pvBuffer);
        if (send_rc < 0) return send_rc;

        if (st == SEC_E_INCOMPLETE_MESSAGE) continue;
        if (in_bufs[1].BufferType == SECBUFFER_EXTRA && in_bufs[1].cbBuffer > 0) {
            size_t extra = in_bufs[1].cbBuffer;
            if (extra > c->enc_len) return -EIO;
            memmove(c->enc_buf, c->enc_buf + (c->enc_len - extra), extra);
            c->enc_len = extra;
        } else {
            c->enc_len = 0;
        }
        if (st == SEC_I_INCOMPLETE_CREDENTIALS) return -ECONNABORTED;
        if (st != SEC_E_OK && st != SEC_I_CONTINUE_NEEDED) return -ECONNABORTED;
    }
    return 0;
}

void *thea_sys_tls_connect(const char *host, int32_t port, int32_t timeout_ms, const char *ca_path) {
    if (!host || !host[0] || port < 1 || port > 65535 || timeout_ms < 0)
        return sys_buf_from_bytes("invalid TLS arguments", 21, -EINVAL);
    if (thea_wsa_ensure() < 0)
        return sys_buf_from_bytes("Winsock initialization failed", 29, -EIO);
    char norm_host[256];
    int is_ip = 0;
    if (thea_tls_normalize_host(host, norm_host, sizeof(norm_host), &is_ip) != 0)
        return sys_buf_from_bytes("invalid TLS host", 16, -EINVAL);
    if (!thea_win_tls_ensure())
        return sys_buf_from_bytes("Windows Schannel unavailable", 28, -ENOSYS);
    int64_t fd = thea_sys_tcp_connect(norm_host, port, timeout_ms);
    if (fd < 0) return sys_buf_new((int32_t)fd);

    struct thea_tls_conn *c = calloc(1, sizeof(*c));
    if (!c) { closesocket((SOCKET)fd); thea_sys_oom(); }
    c->sock = (SOCKET)fd;
    c->timeout_ms = timeout_ms > 0 ? timeout_ms : 10000;
    c->is_ip = is_ip;
    size_t nh_len = strlen(norm_host);
    c->host = malloc(nh_len + 1);
    if (!c->host) { win_tls_destroy_conn(c); thea_sys_oom(); }
    memcpy(c->host, norm_host, nh_len + 1);

    if (ca_path && ca_path[0]) {
        int crc = win_load_custom_ca(ca_path, &c->custom_store, &c->custom_engine);
        if (crc < 0) {
            win_tls_destroy_conn(c);
            return sys_buf_from_bytes("failed to load CA bundle", 24, -EINVAL);
        }
    }

    SCHANNEL_CRED cred_cfg;
    memset(&cred_cfg, 0, sizeof(cred_cfg));
    cred_cfg.dwVersion = SCHANNEL_CRED_VERSION;
#ifdef SP_PROT_TLS1_3_CLIENT
    cred_cfg.grbitEnabledProtocols = SP_PROT_TLS1_2_CLIENT | SP_PROT_TLS1_3_CLIENT;
#else
    cred_cfg.grbitEnabledProtocols = SP_PROT_TLS1_2_CLIENT | 0x00002000u;
#endif
    cred_cfg.dwFlags = SCH_CRED_NO_DEFAULT_CREDS | SCH_CRED_MANUAL_CRED_VALIDATION | SCH_USE_STRONG_CRYPTO;

    char pkg_name[] = UNISP_NAME_A;
    SECURITY_STATUS st = thea_win_tls.AcquireCredentialsHandleA(
        NULL, pkg_name, SECPKG_CRED_OUTBOUND, NULL, &cred_cfg, NULL, NULL, &c->cred, NULL);
    if (st != SEC_E_OK) {
        cred_cfg.grbitEnabledProtocols = SP_PROT_TLS1_2_CLIENT;
        st = thea_win_tls.AcquireCredentialsHandleA(
            NULL, pkg_name, SECPKG_CRED_OUTBOUND, NULL, &cred_cfg, NULL, NULL, &c->cred, NULL);
    }
    if (st != SEC_E_OK) {
        win_tls_destroy_conn(c);
        return sys_buf_from_bytes("Schannel AcquireCredentialsHandleA failed", 41, -ECONNABORTED);
    }
    c->has_cred = 1;

    c->op_deadline_ms = thea_win_now_ms() + (uint64_t)c->timeout_ms;
    int hrc = win_tls_handshake_loop(c, 1);
    if (hrc < 0) {
        win_tls_destroy_conn(c);
        return sys_buf_from_bytes(hrc == -ETIMEDOUT ? "TLS handshake timed out" : "TLS handshake failed",
                                  hrc == -ETIMEDOUT ? 23 : 20, hrc);
    }
    if (win_verify_server_cert(c, c->host) != 0) {
        win_tls_destroy_conn(c);
        return sys_buf_from_bytes("TLS certificate verification failed", 35, -ECONNABORTED);
    }
    if (thea_win_tls.QueryContextAttributesA(&c->ctx, SECPKG_ATTR_STREAM_SIZES, &c->sizes) != SEC_E_OK) {
        win_tls_destroy_conn(c);
        return sys_buf_from_bytes("Schannel QueryContextAttributesA failed", 39, -EIO);
    }

    uint64_t hid = thea_tls_handle_register(c);
    if (hid == 0) {
        win_tls_destroy_conn(c);
        return sys_buf_new(-ENOMEM);
    }
    struct thea_sys_buf *res = sys_buf_new(0);
    res->extra_len = (int64_t)hid;
    return res;
}

static void *thea_win_tls_read_conn(struct thea_tls_conn *c, int64_t max_bytes) {
    if (max_bytes < 0) return sys_buf_new(-EINVAL);
    if (max_bytes == 0) return sys_buf_from_bytes("", 0, 0);

    if (c->plain_off < c->plain_len) {
        size_t avail = c->plain_len - c->plain_off;
        size_t take = avail < (size_t)max_bytes ? avail : (size_t)max_bytes;
        struct thea_sys_buf *res = sys_buf_from_bytes(c->plain_buf + c->plain_off, (int64_t)take, 0);
        c->plain_off += take;
        if (c->plain_off == c->plain_len) { c->plain_off = 0; c->plain_len = 0; }
        return res;
    }
    if (c->eof) return sys_buf_from_bytes("", 0, 0);

    c->op_deadline_ms = c->timeout_ms > 0 ? (thea_win_now_ms() + (uint64_t)c->timeout_ms) : 0;
    for (;;) {
        if (c->op_deadline_ms > 0 && thea_win_now_ms() >= c->op_deadline_ms) {
            return sys_buf_new(-ETIMEDOUT);
        }
        if (c->enc_len == 0) {
            int got = win_tls_recv_more(c);
            if (got < 0) return sys_buf_new(got);
            if (got == 0) {
                /* Peer closed TCP without TLS close_notify: reject truncation fail-closed. */
                return sys_buf_new(-ECONNRESET);
            }
        }
        SecBuffer bufs[4];
        memset(bufs, 0, sizeof(bufs));
        bufs[0].pvBuffer = c->enc_buf;
        bufs[0].cbBuffer = (unsigned long)c->enc_len;
        bufs[0].BufferType = SECBUFFER_DATA;
        bufs[1].BufferType = SECBUFFER_EMPTY;
        bufs[2].BufferType = SECBUFFER_EMPTY;
        bufs[3].BufferType = SECBUFFER_EMPTY;
        SecBufferDesc desc = {SECBUFFER_VERSION, 4, bufs};

        SECURITY_STATUS st = thea_win_tls.DecryptMessage(&c->ctx, &desc, 0, NULL);
        if (st == SEC_E_INCOMPLETE_MESSAGE) {
            int got = win_tls_recv_more(c);
            if (got < 0) return sys_buf_new(got);
            if (got == 0) {
                /* Mid-record truncation attack / abrupt disconnect: fail closed. */
                return sys_buf_new(-ECONNRESET);
            }
            continue;
        }
        if (st == SEC_I_CONTEXT_EXPIRED) {
            c->eof = 1;
            return sys_buf_from_bytes("", 0, 0);
        }
        if (st != SEC_E_OK && st != SEC_I_RENEGOTIATE) {
            return sys_buf_new(-EIO);
        }
        SecBuffer *data_buf = NULL;
        SecBuffer *extra_buf = NULL;
        for (int i = 0; i < 4; ++i) {
            if (!data_buf && bufs[i].BufferType == SECBUFFER_DATA) data_buf = &bufs[i];
            if (!extra_buf && bufs[i].BufferType == SECBUFFER_EXTRA) extra_buf = &bufs[i];
        }
        if (data_buf && data_buf->cbBuffer > 0) {
            size_t dlen = data_buf->cbBuffer;
            if (dlen > c->plain_cap) {
                char *np = realloc(c->plain_buf, dlen + 1);
                if (!np) thea_sys_oom();
                c->plain_buf = np;
                c->plain_cap = dlen;
            }
            memcpy(c->plain_buf, data_buf->pvBuffer, dlen);
            c->plain_off = 0;
            c->plain_len = dlen;
        }
        if (extra_buf && extra_buf->cbBuffer > 0) {
            const char *ep = (const char *)extra_buf->pvBuffer;
            size_t elen = extra_buf->cbBuffer;
            if (ep < c->enc_buf || elen > c->enc_len || (size_t)(ep - c->enc_buf) > c->enc_len - elen) {
                return sys_buf_new(-EIO);
            }
            memmove(c->enc_buf, ep, elen);
            c->enc_len = elen;
        } else {
            c->enc_len = 0;
        }
        if (st == SEC_I_RENEGOTIATE) {
            int rrc = win_tls_handshake_loop(c, 0);
            if (rrc < 0) return sys_buf_new(rrc);
            if (win_verify_server_cert(c, c->host) != 0) return sys_buf_new(-ECONNABORTED);
            if (thea_win_tls.QueryContextAttributesA(&c->ctx, SECPKG_ATTR_STREAM_SIZES, &c->sizes) != SEC_E_OK) {
                return sys_buf_new(-EIO);
            }
        }
        if (c->plain_off < c->plain_len) {
            size_t avail = c->plain_len - c->plain_off;
            size_t take = avail < (size_t)max_bytes ? avail : (size_t)max_bytes;
            struct thea_sys_buf *res = sys_buf_from_bytes(c->plain_buf + c->plain_off, (int64_t)take, 0);
            c->plain_off += take;
            if (c->plain_off == c->plain_len) { c->plain_off = 0; c->plain_len = 0; }
            return res;
        }
    }
}

void *thea_sys_tls_read(uint64_t handle, int64_t max_bytes) {
    struct thea_tls_conn *c = (struct thea_tls_conn *)thea_tls_handle_acquire(handle);
    if (!c) return sys_buf_new(-EBADF);
    void *res = thea_win_tls_read_conn(c, max_bytes);
    thea_tls_handle_release(handle);
    return res;
}

static int64_t thea_win_tls_write_conn(struct thea_tls_conn *c, const char *data, int64_t len) {
    if (len < 0 || (len > 0 && !data)) return -EINVAL;
    if (len == 0) return 0;
    size_t max_msg = c->sizes.cbMaximumMessage ? (size_t)c->sizes.cbMaximumMessage : 16384u;
    if (max_msg > 65536u) max_msg = 65536u;
    size_t rec_cap = (size_t)c->sizes.cbHeader + max_msg + (size_t)c->sizes.cbTrailer;
    char *rec = malloc(rec_cap);
    if (!rec) thea_sys_oom();

    uint64_t deadline = c->timeout_ms > 0 ? (thea_win_now_ms() + (uint64_t)c->timeout_ms) : 0;
    int64_t off = 0;
    while (off < len) {
        size_t rem = (size_t)(len - off);
        size_t chunk = rem < max_msg ? rem : max_msg;
        memcpy(rec + c->sizes.cbHeader, data + off, chunk);

        SecBuffer bufs[4];
        memset(bufs, 0, sizeof(bufs));
        bufs[0].pvBuffer = rec;
        bufs[0].cbBuffer = c->sizes.cbHeader;
        bufs[0].BufferType = SECBUFFER_STREAM_HEADER;
        bufs[1].pvBuffer = rec + c->sizes.cbHeader;
        bufs[1].cbBuffer = (unsigned long)chunk;
        bufs[1].BufferType = SECBUFFER_DATA;
        bufs[2].pvBuffer = rec + c->sizes.cbHeader + chunk;
        bufs[2].cbBuffer = c->sizes.cbTrailer;
        bufs[2].BufferType = SECBUFFER_STREAM_TRAILER;
        bufs[3].BufferType = SECBUFFER_EMPTY;
        SecBufferDesc desc = {SECBUFFER_VERSION, 4, bufs};

        SECURITY_STATUS st = thea_win_tls.EncryptMessage(&c->ctx, 0, &desc, 0);
        if (st != SEC_E_OK) { free(rec); return -EIO; }
        for (int i = 0; i < 3; ++i) {
            if (bufs[i].cbBuffer > 0 && bufs[i].pvBuffer) {
                int srx = win_tls_send_all(c->sock, (const char *)bufs[i].pvBuffer, bufs[i].cbBuffer, deadline);
                if (srx < 0) { free(rec); return srx; }
            }
        }
        off += (int64_t)chunk;
    }
    free(rec);
    return len;
}

int64_t thea_sys_tls_write(uint64_t handle, const char *data, int64_t len) {
    struct thea_tls_conn *c = (struct thea_tls_conn *)thea_tls_handle_acquire(handle);
    if (!c) return -EBADF;
    int64_t rc = thea_win_tls_write_conn(c, data, len);
    thea_tls_handle_release(handle);
    return rc;
}

void *thea_sys_tls_accept(int64_t fd, const char *cert_path, const char *key_path) {
    (void)fd; (void)cert_path; (void)key_path;
    return sys_buf_from_bytes("TLS server accept not implemented on Windows Schannel", 53, -ENOSYS);
}
#else /* Linux / other POSIX: dynamic OpenSSL dlopen */
enum {
    THEA_OSSL_VERIFY_PEER = 1,
    THEA_OSSL_CTRL_SET_TLSEXT_HOSTNAME = 55,
    THEA_OSSL_TLSEXT_NAMETYPE_HOST_NAME = 0,
    THEA_OSSL_CTRL_SET_MIN_PROTO_VERSION = 123,
    THEA_OSSL_TLS1_2_VERSION = 0x0303,
    THEA_OSSL_FILETYPE_PEM = 1,
    THEA_OSSL_ERROR_NONE = 0,
    THEA_OSSL_ERROR_WANT_READ = 2,
    THEA_OSSL_ERROR_WANT_WRITE = 3,
    THEA_OSSL_ERROR_SYSCALL = 5,
    THEA_OSSL_ERROR_ZERO_RETURN = 6
};

struct thea_ossl_api {
    int ready;
    const void *(*TLS_client_method)(void);
    const void *(*TLS_server_method)(void);
    void *(*SSL_CTX_new)(const void *);
    void (*SSL_CTX_free)(void *);
    long (*SSL_CTX_ctrl)(void *, int, long, void *);
    void (*SSL_CTX_set_verify)(void *, int, void *);
    int (*SSL_CTX_set_default_verify_paths)(void *);
    int (*SSL_CTX_load_verify_locations)(void *, const char *, const char *);
    int (*SSL_CTX_use_certificate_chain_file)(void *, const char *);
    int (*SSL_CTX_use_PrivateKey_file)(void *, const char *, int);
    void *(*SSL_new)(void *);
    void (*SSL_free)(void *);
    int (*SSL_set_fd)(void *, int);
    long (*SSL_ctrl)(void *, int, long, void *);
    int (*SSL_set1_host)(void *, const char *);
    void *(*SSL_get0_param)(const void *);
    int (*SSL_connect)(void *);
    int (*SSL_accept)(void *);
    int (*SSL_read)(void *, void *, int);
    int (*SSL_write)(void *, const void *, int);
    int (*SSL_shutdown)(void *);
    int (*SSL_get_error)(const void *, int);
    long (*SSL_get_verify_result)(const void *);
    void *(*SSL_get_peer_cert)(const void *);
    void (*X509_free)(void *);
    int (*X509_VERIFY_PARAM_set1_ip_asc)(void *, const char *);
    unsigned long (*ERR_get_error)(void);
    void (*ERR_error_string_n)(unsigned long, char *, size_t);
    void (*ERR_clear_error)(void);
};

static struct thea_ossl_api thea_ossl;
static pthread_once_t thea_ossl_once = PTHREAD_ONCE_INIT;

#define THEA_OSSL_SYM(lib, field, sym_name) do { \
    void *_s = dlsym((lib), (sym_name)); \
    if (!_s) return; \
    memcpy(&(field), &_s, sizeof(field)); \
} while (0)

static void thea_ossl_init_once(void) {
    static const char *const pairs[][2] = {
        {"libcrypto.so.3", "libssl.so.3"},
        {"libcrypto.so.1.1", "libssl.so.1.1"},
        {"libcrypto.so", "libssl.so"},
    };
    void *libcrypto = NULL;
    void *libssl = NULL;
    for (size_t i = 0; i < sizeof(pairs) / sizeof(pairs[0]); ++i) {
        void *c = dlopen(pairs[i][0], RTLD_LAZY | RTLD_LOCAL);
        void *s = dlopen(pairs[i][1], RTLD_LAZY | RTLD_LOCAL);
        if (c && s) {
            libcrypto = c;
            libssl = s;
            break;
        }
        if (s) dlclose(s);
        if (c) dlclose(c);
    }
    if (!libcrypto || !libssl) return;

    THEA_OSSL_SYM(libssl, thea_ossl.TLS_client_method, "TLS_client_method");
    THEA_OSSL_SYM(libssl, thea_ossl.TLS_server_method, "TLS_server_method");
    THEA_OSSL_SYM(libssl, thea_ossl.SSL_CTX_new, "SSL_CTX_new");
    THEA_OSSL_SYM(libssl, thea_ossl.SSL_CTX_free, "SSL_CTX_free");
    THEA_OSSL_SYM(libssl, thea_ossl.SSL_CTX_ctrl, "SSL_CTX_ctrl");
    THEA_OSSL_SYM(libssl, thea_ossl.SSL_CTX_set_verify, "SSL_CTX_set_verify");
    THEA_OSSL_SYM(libssl, thea_ossl.SSL_CTX_set_default_verify_paths, "SSL_CTX_set_default_verify_paths");
    THEA_OSSL_SYM(libssl, thea_ossl.SSL_CTX_load_verify_locations, "SSL_CTX_load_verify_locations");
    THEA_OSSL_SYM(libssl, thea_ossl.SSL_CTX_use_certificate_chain_file, "SSL_CTX_use_certificate_chain_file");
    THEA_OSSL_SYM(libssl, thea_ossl.SSL_CTX_use_PrivateKey_file, "SSL_CTX_use_PrivateKey_file");
    THEA_OSSL_SYM(libssl, thea_ossl.SSL_new, "SSL_new");
    THEA_OSSL_SYM(libssl, thea_ossl.SSL_free, "SSL_free");
    THEA_OSSL_SYM(libssl, thea_ossl.SSL_set_fd, "SSL_set_fd");
    THEA_OSSL_SYM(libssl, thea_ossl.SSL_ctrl, "SSL_ctrl");
    THEA_OSSL_SYM(libssl, thea_ossl.SSL_set1_host, "SSL_set1_host");
    THEA_OSSL_SYM(libssl, thea_ossl.SSL_get0_param, "SSL_get0_param");
    THEA_OSSL_SYM(libssl, thea_ossl.SSL_connect, "SSL_connect");
    THEA_OSSL_SYM(libssl, thea_ossl.SSL_accept, "SSL_accept");
    THEA_OSSL_SYM(libssl, thea_ossl.SSL_read, "SSL_read");
    THEA_OSSL_SYM(libssl, thea_ossl.SSL_write, "SSL_write");
    THEA_OSSL_SYM(libssl, thea_ossl.SSL_shutdown, "SSL_shutdown");
    THEA_OSSL_SYM(libssl, thea_ossl.SSL_get_error, "SSL_get_error");
    THEA_OSSL_SYM(libssl, thea_ossl.SSL_get_verify_result, "SSL_get_verify_result");

    void *s_peer = dlsym(libssl, "SSL_get1_peer_certificate");
    if (!s_peer) s_peer = dlsym(libssl, "SSL_get_peer_certificate");
    if (!s_peer) return;
    memcpy(&thea_ossl.SSL_get_peer_cert, &s_peer, sizeof(thea_ossl.SSL_get_peer_cert));

    THEA_OSSL_SYM(libcrypto, thea_ossl.X509_free, "X509_free");
    THEA_OSSL_SYM(libcrypto, thea_ossl.X509_VERIFY_PARAM_set1_ip_asc, "X509_VERIFY_PARAM_set1_ip_asc");
    void *s_err = dlsym(libcrypto, "ERR_get_error");
    if (s_err) memcpy(&thea_ossl.ERR_get_error, &s_err, sizeof(thea_ossl.ERR_get_error));
    void *s_str = dlsym(libcrypto, "ERR_error_string_n");
    if (s_str) memcpy(&thea_ossl.ERR_error_string_n, &s_str, sizeof(thea_ossl.ERR_error_string_n));
    void *s_clr = dlsym(libcrypto, "ERR_clear_error");
    if (s_clr) memcpy(&thea_ossl.ERR_clear_error, &s_clr, sizeof(thea_ossl.ERR_clear_error));

    thea_ossl.ready = 1;
}
#undef THEA_OSSL_SYM

static int thea_ossl_ensure(void) {
    pthread_once(&thea_ossl_once, thea_ossl_init_once);
    return thea_ossl.ready;
}

/* Thread-safe SIGPIPE suppression around OpenSSL BIO_s_socket I/O on Linux. */
struct thea_sigpipe_guard {
    sigset_t pipe_set;
    sigset_t old_set;
    int masked;
    int consume;
};

static void thea_sigpipe_enter(struct thea_sigpipe_guard *g) {
    memset(g, 0, sizeof(*g));
    sigemptyset(&g->pipe_set);
    sigaddset(&g->pipe_set, SIGPIPE);
    if (pthread_sigmask(SIG_BLOCK, &g->pipe_set, &g->old_set) == 0) {
        g->masked = 1;
        sigset_t pending;
        if (!sigismember(&g->old_set, SIGPIPE) &&
            sigpending(&pending) == 0 && !sigismember(&pending, SIGPIPE)) {
            g->consume = 1;
        }
    }
}

static void thea_sigpipe_leave(struct thea_sigpipe_guard *g) {
    if (!g->masked) return;
    if (g->consume) {
        const struct timespec zero = {0, 0};
        int sig;
        do { sig = sigtimedwait(&g->pipe_set, NULL, &zero); } while (sig < 0 && errno == EINTR);
    }
    (void)pthread_sigmask(SIG_SETMASK, &g->old_set, NULL);
}

struct thea_tls_conn {
    int fd;
    int32_t timeout_ms;
    void *ctx;
    void *ssl;
};

static void thea_tls_conn_destroy(void *ptr) {
    struct thea_tls_conn *c = (struct thea_tls_conn *)ptr;
    if (!c) return;
    if (c->ssl) {
        struct thea_sigpipe_guard sg;
        thea_sigpipe_enter(&sg);
        if (thea_ossl.ERR_clear_error) thea_ossl.ERR_clear_error();
        (void)thea_ossl.SSL_shutdown(c->ssl);
        thea_sigpipe_leave(&sg);
        thea_ossl.SSL_free(c->ssl);
    }
    if (c->ctx) thea_ossl.SSL_CTX_free(c->ctx);
    if (c->fd >= 0) close(c->fd);
    free(c);
}

static int thea_ossl_wait(int fd, int ssl_err, int64_t deadline_ms) {
    short ev = (ssl_err == THEA_OSSL_ERROR_WANT_WRITE) ? POLLOUT : POLLIN;
    for (;;) {
        int wait_ms = -1;
        if (deadline_ms > 0) {
            int64_t rem = deadline_ms - thea_poll_now_ms();
            if (rem <= 0) return -ETIMEDOUT;
            wait_ms = rem > (int64_t)INT_MAX ? INT_MAX : (int)rem;
        }
        struct pollfd pfd;
        pfd.fd = fd;
        pfd.events = ev;
        pfd.revents = 0;
        int pr = poll(&pfd, 1, wait_ms);
        if (pr < 0) {
            if (errno == EINTR) continue;
            return -errno;
        }
        if (pr == 0) return -ETIMEDOUT;
        return 0;
    }
}

static void thea_ossl_format_err(const char *prefix, char *out, size_t out_cap) {
    unsigned long code = thea_ossl.ERR_get_error ? thea_ossl.ERR_get_error() : 0;
    if (code != 0 && thea_ossl.ERR_error_string_n) {
        char detail[192];
        thea_ossl.ERR_error_string_n(code, detail, sizeof(detail));
        snprintf(out, out_cap, "%s: %s", prefix, detail);
    } else {
        snprintf(out, out_cap, "%s", prefix);
    }
}

void *thea_sys_tls_connect(const char *host, int32_t port, int32_t timeout_ms, const char *ca_path) {
    if (!host || !host[0] || port < 1 || port > 65535 || timeout_ms < 0)
        return sys_buf_from_bytes("invalid TLS arguments", 21, -EINVAL);
    char norm_host[256];
    int is_ip = 0;
    if (thea_tls_normalize_host(host, norm_host, sizeof(norm_host), &is_ip) != 0)
        return sys_buf_from_bytes("invalid TLS host", 16, -EINVAL);
    if (!thea_ossl_ensure())
        return sys_buf_from_bytes("OpenSSL runtime (libssl) not available", 38, -ENOSYS);
    int64_t fd = thea_sys_tcp_connect(norm_host, port, timeout_ms);
    if (fd < 0) return sys_buf_new((int32_t)fd);

    void *ctx = thea_ossl.SSL_CTX_new(thea_ossl.TLS_client_method());
    if (!ctx) { close((int)fd); return sys_buf_new(-ENOMEM); }
    if (thea_ossl.SSL_CTX_ctrl(ctx, THEA_OSSL_CTRL_SET_MIN_PROTO_VERSION, THEA_OSSL_TLS1_2_VERSION, NULL) != 1) {
        thea_ossl.SSL_CTX_free(ctx); close((int)fd);
        return sys_buf_from_bytes("failed to set TLS 1.2 minimum", 29, -EIO);
    }
    thea_ossl.SSL_CTX_set_verify(ctx, THEA_OSSL_VERIFY_PEER, NULL);
    if (ca_path && ca_path[0]) {
        if (thea_ossl.SSL_CTX_load_verify_locations(ctx, ca_path, NULL) != 1) {
            thea_ossl.SSL_CTX_free(ctx); close((int)fd);
            return sys_buf_from_bytes("failed to load CA bundle", 24, -EINVAL);
        }
    } else {
        if (thea_ossl.SSL_CTX_set_default_verify_paths(ctx) != 1) {
            thea_ossl.SSL_CTX_free(ctx); close((int)fd);
            return sys_buf_from_bytes("failed to load system CA store", 30, -EIO);
        }
    }

    void *ssl = thea_ossl.SSL_new(ctx);
    if (!ssl) { thea_ossl.SSL_CTX_free(ctx); close((int)fd); return sys_buf_new(-ENOMEM); }
    if (thea_ossl.SSL_set_fd(ssl, (int)fd) != 1) {
        thea_ossl.SSL_free(ssl); thea_ossl.SSL_CTX_free(ctx); close((int)fd);
        return sys_buf_new(-EIO);
    }

    if (is_ip) {
        void *param = thea_ossl.SSL_get0_param(ssl);
        if (!param || thea_ossl.X509_VERIFY_PARAM_set1_ip_asc(param, norm_host) != 1) {
            thea_ossl.SSL_free(ssl); thea_ossl.SSL_CTX_free(ctx); close((int)fd);
            return sys_buf_from_bytes("failed to set TLS IP verification", 33, -EINVAL);
        }
    } else {
        (void)thea_ossl.SSL_ctrl(ssl, THEA_OSSL_CTRL_SET_TLSEXT_HOSTNAME, THEA_OSSL_TLSEXT_NAMETYPE_HOST_NAME, (void *)(uintptr_t)norm_host);
        if (thea_ossl.SSL_set1_host(ssl, norm_host) != 1) {
            thea_ossl.SSL_free(ssl); thea_ossl.SSL_CTX_free(ctx); close((int)fd);
            return sys_buf_from_bytes("failed to set TLS hostname verification", 39, -EINVAL);
        }
    }

    int flags = fcntl((int)fd, F_GETFL, 0);
    if (flags >= 0) (void)fcntl((int)fd, F_SETFL, flags | O_NONBLOCK);

    int32_t eff_timeout = timeout_ms > 0 ? timeout_ms : 10000;
    int64_t deadline = thea_poll_now_ms() + (int64_t)eff_timeout;
    for (;;) {
        struct thea_sigpipe_guard sg;
        thea_sigpipe_enter(&sg);
        if (thea_ossl.ERR_clear_error) thea_ossl.ERR_clear_error();
        int rc = thea_ossl.SSL_connect(ssl);
        int err = (rc == 1) ? THEA_OSSL_ERROR_NONE : thea_ossl.SSL_get_error(ssl, rc);
        thea_sigpipe_leave(&sg);
        if (rc == 1) break;
        if (err == THEA_OSSL_ERROR_WANT_READ || err == THEA_OSSL_ERROR_WANT_WRITE) {
            int wrc = thea_ossl_wait((int)fd, err, deadline);
            if (wrc < 0) {
                thea_ossl.SSL_free(ssl); thea_ossl.SSL_CTX_free(ctx); close((int)fd);
                return sys_buf_from_bytes("TLS handshake timed out", 23, wrc);
            }
            continue;
        }
        char msg[256];
        thea_ossl_format_err("TLS handshake failed", msg, sizeof(msg));
        thea_ossl.SSL_free(ssl); thea_ossl.SSL_CTX_free(ctx); close((int)fd);
        return sys_buf_from_bytes(msg, (int64_t)strlen(msg), -ECONNABORTED);
    }

    /* Fail closed if peer presented no certificate (blocks anonymous ciphers) or verify failed. */
    void *peer_cert = thea_ossl.SSL_get_peer_cert(ssl);
    long vr = thea_ossl.SSL_get_verify_result(ssl);
    if (peer_cert) thea_ossl.X509_free(peer_cert);
    if (!peer_cert || vr != 0) {
        thea_ossl.SSL_free(ssl); thea_ossl.SSL_CTX_free(ctx); close((int)fd);
        return sys_buf_from_bytes("TLS peer certificate verification failed", 40, -ECONNABORTED);
    }

    struct thea_tls_conn *c = calloc(1, sizeof(*c));
    if (!c) { thea_ossl.SSL_free(ssl); thea_ossl.SSL_CTX_free(ctx); close((int)fd); thea_sys_oom(); }
    c->fd = (int)fd;
    c->timeout_ms = eff_timeout;
    c->ctx = ctx;
    c->ssl = ssl;
    uint64_t hid = thea_tls_handle_register(c);
    if (hid == 0) {
        thea_tls_conn_destroy(c);
        return sys_buf_new(-ENOMEM);
    }
    struct thea_sys_buf *res = sys_buf_new(0);
    res->extra_len = (int64_t)hid;
    return res;
}

static void *thea_ossl_tls_read_conn(struct thea_tls_conn *c, int64_t max_bytes) {
    if (max_bytes < 0) return sys_buf_new(-EINVAL);
    if (max_bytes == 0) return sys_buf_from_bytes("", 0, 0);
    int want = max_bytes > (int64_t)THEA_TLS_MAX_READ_CHUNK ? THEA_TLS_MAX_READ_CHUNK : (int)max_bytes;
    char *buf = malloc((size_t)want + 1);
    if (!buf) thea_sys_oom();
    int64_t deadline = c->timeout_ms > 0 ? (thea_poll_now_ms() + (int64_t)c->timeout_ms) : 0;
    for (;;) {
        struct thea_sigpipe_guard sg;
        thea_sigpipe_enter(&sg);
        if (thea_ossl.ERR_clear_error) thea_ossl.ERR_clear_error();
        int n = thea_ossl.SSL_read(c->ssl, buf, want);
        int err = (n > 0) ? THEA_OSSL_ERROR_NONE : thea_ossl.SSL_get_error(c->ssl, n);
        thea_sigpipe_leave(&sg);
        if (n > 0) {
            struct thea_sys_buf *res = sys_buf_from_bytes(buf, (int64_t)n, 0);
            free(buf);
            return res;
        }
        if (err == THEA_OSSL_ERROR_WANT_READ || err == THEA_OSSL_ERROR_WANT_WRITE) {
            int wrc = thea_ossl_wait(c->fd, err, deadline);
            if (wrc < 0) { free(buf); return sys_buf_new(wrc); }
            continue;
        }
        free(buf);
        /* ONLY authenticated TLS close_notify (SSL_ERROR_ZERO_RETURN) is a clean EOF.
         * Unexpected TCP EOF / SSL_R_UNEXPECTED_EOF_WHILE_READING fails closed (-ECONNRESET)
         * to prevent silent TLS truncation attacks. */
        if (err == THEA_OSSL_ERROR_ZERO_RETURN) {
            return sys_buf_from_bytes("", 0, 0);
        }
        if (err == THEA_OSSL_ERROR_SYSCALL && n == 0) {
            return sys_buf_new(-ECONNRESET);
        }
        if (err == 1 /* SSL_ERROR_SSL */ && n <= 0 && thea_ossl.ERR_get_error) {
            unsigned long ec = thea_ossl.ERR_get_error();
            if (ec == 0x0A000126UL /* SSL_R_UNEXPECTED_EOF_WHILE_READING */) {
                return sys_buf_new(-ECONNRESET);
            }
        }
        return sys_buf_new(-EIO);
    }
}

void *thea_sys_tls_read(uint64_t handle, int64_t max_bytes) {
    struct thea_tls_conn *c = (struct thea_tls_conn *)thea_tls_handle_acquire(handle);
    if (!c) return sys_buf_new(-EBADF);
    void *res = thea_ossl_tls_read_conn(c, max_bytes);
    thea_tls_handle_release(handle);
    return res;
}

static int64_t thea_ossl_tls_write_conn(struct thea_tls_conn *c, const char *data, int64_t len) {
    if (len < 0 || (len > 0 && !data)) return -EINVAL;
    if (len == 0) return 0;
    int64_t off = 0;
    int64_t deadline = c->timeout_ms > 0 ? (thea_poll_now_ms() + (int64_t)c->timeout_ms) : 0;
    while (off < len) {
        int64_t rem = len - off;
        int chunk = rem > (int64_t)INT_MAX ? INT_MAX : (int)rem;
        struct thea_sigpipe_guard sg;
        thea_sigpipe_enter(&sg);
        if (thea_ossl.ERR_clear_error) thea_ossl.ERR_clear_error();
        int n = thea_ossl.SSL_write(c->ssl, data + off, chunk);
        int err = (n > 0) ? THEA_OSSL_ERROR_NONE : thea_ossl.SSL_get_error(c->ssl, n);
        thea_sigpipe_leave(&sg);
        if (n > 0) {
            off += (int64_t)n;
            continue;
        }
        if (err == THEA_OSSL_ERROR_WANT_READ || err == THEA_OSSL_ERROR_WANT_WRITE) {
            int wrc = thea_ossl_wait(c->fd, err, deadline);
            if (wrc < 0) return wrc;
            continue;
        }
        return -EIO;
    }
    return len;
}

int64_t thea_sys_tls_write(uint64_t handle, const char *data, int64_t len) {
    struct thea_tls_conn *c = (struct thea_tls_conn *)thea_tls_handle_acquire(handle);
    if (!c) return -EBADF;
    int64_t rc = thea_ossl_tls_write_conn(c, data, len);
    thea_tls_handle_release(handle);
    return rc;
}

void *thea_sys_tls_accept(int64_t fd, const char *cert_path, const char *key_path) {
    if (fd < 0 || fd > (int64_t)INT_MAX || !cert_path || !cert_path[0])
        return sys_buf_from_bytes("invalid tls accept args", 23, -EINVAL);
    if (!thea_ossl_ensure())
        return sys_buf_from_bytes("OpenSSL runtime (libssl) not available", 38, -ENOSYS);
    void *ctx = thea_ossl.SSL_CTX_new(thea_ossl.TLS_server_method());
    if (!ctx) return sys_buf_new(-ENOMEM);
    if (thea_ossl.SSL_CTX_ctrl(ctx, THEA_OSSL_CTRL_SET_MIN_PROTO_VERSION, THEA_OSSL_TLS1_2_VERSION, NULL) != 1) {
        thea_ossl.SSL_CTX_free(ctx);
        return sys_buf_from_bytes("failed to set TLS 1.2 minimum", 29, -EIO);
    }
    const char *key = (key_path && key_path[0]) ? key_path : cert_path;
    if (thea_ossl.SSL_CTX_use_certificate_chain_file(ctx, cert_path) != 1 ||
        thea_ossl.SSL_CTX_use_PrivateKey_file(ctx, key, THEA_OSSL_FILETYPE_PEM) != 1) {
        thea_ossl.SSL_CTX_free(ctx);
        return sys_buf_from_bytes("failed to load server certificate/key", 37, -EINVAL);
    }
    void *ssl = thea_ossl.SSL_new(ctx);
    if (!ssl) { thea_ossl.SSL_CTX_free(ctx); return sys_buf_new(-ENOMEM); }
    if (thea_ossl.SSL_set_fd(ssl, (int)fd) != 1) {
        thea_ossl.SSL_free(ssl); thea_ossl.SSL_CTX_free(ctx);
        return sys_buf_new(-EIO);
    }
    int flags = fcntl((int)fd, F_GETFL, 0);
    if (flags >= 0) (void)fcntl((int)fd, F_SETFL, flags | O_NONBLOCK);
    int64_t deadline = thea_poll_now_ms() + 10000LL;
    for (;;) {
        struct thea_sigpipe_guard sg;
        thea_sigpipe_enter(&sg);
        if (thea_ossl.ERR_clear_error) thea_ossl.ERR_clear_error();
        int rc = thea_ossl.SSL_accept(ssl);
        int err = (rc == 1) ? THEA_OSSL_ERROR_NONE : thea_ossl.SSL_get_error(ssl, rc);
        thea_sigpipe_leave(&sg);
        if (rc == 1) break;
        if (err == THEA_OSSL_ERROR_WANT_READ || err == THEA_OSSL_ERROR_WANT_WRITE) {
            int wrc = thea_ossl_wait((int)fd, err, deadline);
            if (wrc < 0) {
                thea_ossl.SSL_free(ssl); thea_ossl.SSL_CTX_free(ctx);
                return sys_buf_from_bytes("TLS server handshake timed out", 30, wrc);
            }
            continue;
        }
        char msg[256];
        thea_ossl_format_err("TLS server handshake failed", msg, sizeof(msg));
        thea_ossl.SSL_free(ssl); thea_ossl.SSL_CTX_free(ctx);
        return sys_buf_from_bytes(msg, (int64_t)strlen(msg), -ECONNABORTED);
    }
    struct thea_tls_conn *c = calloc(1, sizeof(*c));
    if (!c) { thea_ossl.SSL_free(ssl); thea_ossl.SSL_CTX_free(ctx); thea_sys_oom(); }
    c->fd = (int)fd;
    c->timeout_ms = 10000;
    c->ctx = ctx;
    c->ssl = ssl;
    uint64_t hid = thea_tls_handle_register(c);
    if (hid == 0) {
        thea_ossl.SSL_free(ssl);
        thea_ossl.SSL_CTX_free(ctx);
        free(c);
        return sys_buf_new(-ENOMEM);
    }
    struct thea_sys_buf *res = sys_buf_new(0);
    res->extra_len = (int64_t)hid;
    return res;
}
#endif

int32_t thea_sys_tls_close(uint64_t handle) {
    return thea_tls_handle_close(handle);
}

/* =========================================================================
 * Dynamic FFI (dlopen / dlsym / dlclose / dynamic C function pointer calls)
 * ========================================================================= */
#ifdef _WIN32
void *thea_sys_dlopen(const char *path, int64_t flags) {
    (void)flags;
    HMODULE h = (path && path[0]) ? LoadLibraryA(path) : GetModuleHandleA(NULL);
    if (!h) {
        char msg[256];
        DWORD err = GetLastError();
        DWORD n = FormatMessageA(FORMAT_MESSAGE_FROM_SYSTEM | FORMAT_MESSAGE_IGNORE_INSERTS,
                                 NULL, err, 0, msg, (DWORD)sizeof(msg), NULL);
        while (n > 0 && (msg[n - 1] == '\r' || msg[n - 1] == '\n')) msg[--n] = '\0';
        if (n == 0) snprintf(msg, sizeof(msg), "LoadLibraryA failed (error %lu)", (unsigned long)err);
        return sys_buf_from_bytes(msg, (int64_t)strlen(msg), -ENOENT);
    }
    struct thea_sys_buf *res = sys_buf_new(0);
    res->extra_len = (int64_t)(uintptr_t)h;
    return res;
}

void *thea_sys_dlsym(uint64_t handle, const char *symbol) {
    if (!symbol || !symbol[0]) return sys_buf_from_bytes("empty symbol", 12, -EINVAL);
    HMODULE mod = handle ? (HMODULE)(uintptr_t)handle : GetModuleHandleA(NULL);
    FARPROC sym = mod ? GetProcAddress(mod, symbol) : NULL;
    if (!sym && !handle) {
        static const char *const defaults[] = {"ucrtbase.dll", "kernel32.dll", "msvcrt.dll"};
        for (size_t i = 0; i < sizeof(defaults) / sizeof(defaults[0]) && !sym; ++i) {
            HMODULE m = GetModuleHandleA(defaults[i]);
            if (m) sym = GetProcAddress(m, symbol);
        }
    }
    if (!sym) {
        char msg[256];
        snprintf(msg, sizeof(msg), "symbol not found: %s", symbol);
        return sys_buf_from_bytes(msg, (int64_t)strlen(msg), -ENOENT);
    }
    uintptr_t addr = 0;
    memcpy(&addr, &sym, sizeof(addr));
    struct thea_sys_buf *res = sys_buf_new(0);
    res->extra_len = (int64_t)addr;
    return res;
}

int64_t thea_sys_dlclose(uint64_t handle) {
    if (!handle) return 0;
    HMODULE mod = (HMODULE)(uintptr_t)handle;
    if (mod == GetModuleHandleA(NULL)) return 0;
    return FreeLibrary(mod) ? 0 : -EINVAL;
}
#else
void *thea_sys_dlopen(const char *path, int64_t flags) {
    int mode = (flags & 1) ? RTLD_LAZY : RTLD_NOW;
    if (flags & 2) mode |= RTLD_GLOBAL; else mode |= RTLD_LOCAL;
    (void)dlerror();
    void *h = dlopen((path && path[0]) ? path : NULL, mode);
    if (!h) {
        const char *err = dlerror();
        const char *msg = err ? err : "dlopen failed";
        return sys_buf_from_bytes(msg, (int64_t)strlen(msg), -ENOENT);
    }
    struct thea_sys_buf *res = sys_buf_new(0);
    res->extra_len = (int64_t)(uintptr_t)h;
    return res;
}

void *thea_sys_dlsym(uint64_t handle, const char *symbol) {
    if (!symbol || !symbol[0]) return sys_buf_from_bytes("empty symbol", 12, -EINVAL);
    void *h = handle ? (void *)(uintptr_t)handle : RTLD_DEFAULT;
    (void)dlerror();
    void *sym = dlsym(h, symbol);
    const char *err = dlerror();
    if (!sym && err) {
        return sys_buf_from_bytes(err, (int64_t)strlen(err), -ENOENT);
    }
    struct thea_sys_buf *res = sys_buf_new(0);
    res->extra_len = (int64_t)(uintptr_t)sym;
    return res;
}

int64_t thea_sys_dlclose(uint64_t handle) {
    if (!handle) return 0;
    return dlclose((void *)(uintptr_t)handle) == 0 ? 0 : -EINVAL;
}
#endif

int64_t thea_sys_call_i64(uint64_t fn_ptr, int64_t argc, int64_t a0, int64_t a1, int64_t a2, int64_t a3, int64_t a4, int64_t a5) {
    if (!fn_ptr) return 0;
    switch (argc) {
        case 0: return ((int64_t (*)(void))(uintptr_t)fn_ptr)();
        case 1: return ((int64_t (*)(int64_t))(uintptr_t)fn_ptr)(a0);
        case 2: return ((int64_t (*)(int64_t, int64_t))(uintptr_t)fn_ptr)(a0, a1);
        case 3: return ((int64_t (*)(int64_t, int64_t, int64_t))(uintptr_t)fn_ptr)(a0, a1, a2);
        case 4: return ((int64_t (*)(int64_t, int64_t, int64_t, int64_t))(uintptr_t)fn_ptr)(a0, a1, a2, a3);
        case 5: return ((int64_t (*)(int64_t, int64_t, int64_t, int64_t, int64_t))(uintptr_t)fn_ptr)(a0, a1, a2, a3, a4);
        default: return ((int64_t (*)(int64_t, int64_t, int64_t, int64_t, int64_t, int64_t))(uintptr_t)fn_ptr)(a0, a1, a2, a3, a4, a5);
    }
}

double thea_sys_call_f64(uint64_t fn_ptr, int64_t argc, double d0, double d1, double d2, double d3) {
    if (!fn_ptr) return 0.0;
    switch (argc) {
        case 0: return ((double (*)(void))(uintptr_t)fn_ptr)();
        case 1: return ((double (*)(double))(uintptr_t)fn_ptr)(d0);
        case 2: return ((double (*)(double, double))(uintptr_t)fn_ptr)(d0, d1);
        case 3: return ((double (*)(double, double, double))(uintptr_t)fn_ptr)(d0, d1, d2);
        default: return ((double (*)(double, double, double, double))(uintptr_t)fn_ptr)(d0, d1, d2, d3);
    }
}

int64_t thea_sys_call_str1_i64(uint64_t fn_ptr, const char *s0) {
    if (!fn_ptr) return 0;
    return ((int64_t (*)(const char *))(uintptr_t)fn_ptr)(s0);
}

int64_t thea_sys_call_str2_i64(uint64_t fn_ptr, const char *s0, const char *s1) {
    if (!fn_ptr) return 0;
    return ((int64_t (*)(const char *, const char *))(uintptr_t)fn_ptr)(s0, s1);
}

struct thea_async_cb_job {
    int64_t (*cb)(uint64_t, uint64_t, uint64_t, uint64_t);
    uint64_t a0, a1, a2, a3;
    int64_t result;
};

#ifdef _WIN32
static DWORD WINAPI thea_async_cb_worker(LPVOID arg) {
    struct thea_async_cb_job *job = (struct thea_async_cb_job *)arg;
    job->result = job->cb(job->a0, job->a1, job->a2, job->a3);
    return 0;
}

int64_t thea_sys_invoke_cb_async(uint64_t fn_ptr, uint64_t a0, uint64_t a1, uint64_t a2, uint64_t a3) {
    if (!fn_ptr) return 0;
    struct thea_async_cb_job job;
    job.cb = (int64_t (*)(uint64_t, uint64_t, uint64_t, uint64_t))(uintptr_t)fn_ptr;
    job.a0 = a0; job.a1 = a1; job.a2 = a2; job.a3 = a3; job.result = 0;
    HANDLE th = CreateThread(NULL, 0, thea_async_cb_worker, &job, 0, NULL);
    if (!th) return -1;
    WaitForSingleObject(th, INFINITE);
    CloseHandle(th);
    return job.result;
}
#else
static void *thea_async_cb_worker(void *arg) {
    struct thea_async_cb_job *job = arg;
    job->result = job->cb(job->a0, job->a1, job->a2, job->a3);
    return NULL;
}

/* Invokes a C callback function pointer asynchronously on a separate pthread and joins it. */
int64_t thea_sys_invoke_cb_async(uint64_t fn_ptr, uint64_t a0, uint64_t a1, uint64_t a2, uint64_t a3) {
    if (!fn_ptr) return 0;
    struct thea_async_cb_job job;
    job.cb = (int64_t (*)(uint64_t, uint64_t, uint64_t, uint64_t))(uintptr_t)fn_ptr;
    job.a0 = a0; job.a1 = a1; job.a2 = a2; job.a3 = a3; job.result = 0;
    pthread_t th;
    if (pthread_create(&th, NULL, thea_async_cb_worker, &job) != 0) return -1;
    pthread_join(th, NULL);
    return job.result;
}
#endif

/* =========================================================================
 * Live CUDA / HIP Driver ABI Marshaling (out-ptr, memcpy, 11-arg launch)
 * ========================================================================= */
void *thea_sys_gpu_alloc(uint64_t fn_ptr, int64_t nbytes) {
    if (!fn_ptr || nbytes < 0) return sys_buf_new(-EINVAL);
    uint64_t dev_ptr = 0;
    int32_t rc = ((int32_t (*)(uint64_t *, size_t))(uintptr_t)fn_ptr)(&dev_ptr, (size_t)nbytes);
    if (rc != 0) return sys_buf_new(rc > 0 ? -rc : rc);
    struct thea_sys_buf *res = sys_buf_new(0);
    res->extra_len = (int64_t)dev_ptr;
    return res;
}

// CUDA's stream-ordered allocations outlive a context unless freed explicitly.
// This small table is local to one serial Device and contains no managed values.
// Track only live pointers. CUDA owns the pool and its reuse/release policy.
struct thea_gpu_ordered {
    int32_t (*alloc)(uint64_t *, size_t, void *);
    int32_t (*release)(uint64_t, void *);
    uint64_t *live;
    size_t count, capacity;
    int32_t error;
};

void *thea_sys_gpu_ordered_open(uint64_t fn_device, uint64_t fn_attribute, uint64_t fn_alloc, uint64_t fn_free) {
    if (!fn_device || !fn_attribute || !fn_alloc || !fn_free) return NULL;
    enum { CU_DEVICE_ATTRIBUTE_MEMORY_POOLS_SUPPORTED = 115 };
    int32_t device = 0, supported = 0;
    if (((int32_t (*)(int32_t *))(uintptr_t)fn_device)(&device) != 0) return NULL;
    if (((int32_t (*)(int32_t *, int32_t, int32_t))(uintptr_t)fn_attribute)(
            &supported, CU_DEVICE_ATTRIBUTE_MEMORY_POOLS_SUPPORTED, device) != 0 || !supported) return NULL;
    struct thea_gpu_ordered *state = calloc(1, sizeof(*state));
    if (!state) return NULL;
    state->alloc = (int32_t (*)(uint64_t *, size_t, void *))(uintptr_t)fn_alloc;
    state->release = (int32_t (*)(uint64_t, void *))(uintptr_t)fn_free;
    return state;
}

void *thea_sys_gpu_ordered_alloc(struct thea_gpu_ordered *state, int64_t nbytes) {
    if (!state || nbytes < 0) return sys_buf_new(-EINVAL);
    if (state->error) return sys_buf_new(-state->error);
    if (state->count == state->capacity) {
        if (state->capacity > SIZE_MAX / sizeof(uint64_t) / 2) return sys_buf_new(-ENOMEM);
        size_t capacity = state->capacity ? 2 * state->capacity : 32;
        uint64_t *live = realloc(state->live, capacity * sizeof(*live));
        if (!live) return sys_buf_new(-ENOMEM);
        state->live = live;
        state->capacity = capacity;
    }
    uint64_t ptr = 0;
    int32_t rc = state->alloc(&ptr, (size_t)nbytes, NULL);
    if (rc) return sys_buf_new(-rc);
    state->live[state->count++] = ptr;
    struct thea_sys_buf *res = sys_buf_new(0);
    res->extra_len = (int64_t)ptr;
    return res;
}

void thea_sys_gpu_ordered_free(struct thea_gpu_ordered *state, uint64_t ptr) {
    if (!state) return;
    // Most recent temporary buffers come off the end in constant time.
    for (size_t i = state->count; i > 0; --i) {
        if (state->live[i - 1] != ptr) continue;
        int32_t rc = state->release(ptr, NULL);
        if (rc) {
            // Keep the allocation for cleanup and surface the failure at sync.
            if (!state->error) state->error = rc;
        } else {
            state->live[i - 1] = state->live[--state->count];
        }
        return;
    }
}

int32_t thea_sys_gpu_ordered_error(const struct thea_gpu_ordered *state) {
    return state ? state->error : -EINVAL;
}

void thea_sys_gpu_ordered_close(struct thea_gpu_ordered *state) {
    if (!state) return;
    while (state->count) state->release(state->live[--state->count], NULL);
    free(state->live);
    free(state);
}

void *thea_sys_gpu_device_ctx(uint64_t fn_dev_get, uint64_t fn_ctx_create, int64_t device_index) {
    int32_t dev = (int32_t)device_index;
    if (fn_dev_get) {
        int32_t rc = ((int32_t (*)(int32_t *, int32_t))(uintptr_t)fn_dev_get)(&dev, (int32_t)device_index);
        if (rc != 0) return sys_buf_new(rc > 0 ? -rc : rc);
    }
    uint64_t ctx = 0;
    if (fn_ctx_create) {
        int32_t rc = ((int32_t (*)(uint64_t *, uint32_t, int32_t))(uintptr_t)fn_ctx_create)(&ctx, 0u, dev);
        if (rc != 0) return sys_buf_new(rc > 0 ? -rc : rc);
    }
    struct thea_sys_buf *res = sys_buf_new(0);
    res->extra_len = (int64_t)ctx;
    return res;
}

// Ending an active capture must not depend on allocating a handle cell.
// Use a stack output and only package the result once the driver returns.
void *thea_sys_gpu_end_capture(uint64_t fn_ptr, uint64_t stream) {
    if (!fn_ptr || !stream) return sys_buf_new(-EINVAL);
    void *graph = NULL;
    int32_t rc = ((int32_t (*)(void *, void **))(uintptr_t)fn_ptr)((void *)(uintptr_t)stream, &graph);
    struct thea_sys_buf *res = sys_buf_new(rc);
    res->extra_len = (int64_t)(uintptr_t)graph;
    return res;
}

void *thea_sys_gpu_mod_load(uint64_t fn_ptr, const char *image) {
    if (!fn_ptr || !image) return sys_buf_new(-EINVAL);
    uint64_t mod = 0;
    int32_t rc = ((int32_t (*)(uint64_t *, const void *))(uintptr_t)fn_ptr)(&mod, (const void *)image);
    if (rc != 0) return sys_buf_new(rc > 0 ? -rc : rc);
    struct thea_sys_buf *res = sys_buf_new(0);
    res->extra_len = (int64_t)mod;
    return res;
}

void *thea_sys_gpu_mod_get_fn(uint64_t fn_ptr, uint64_t mod, const char *name) {
    if (!fn_ptr || !name) return sys_buf_new(-EINVAL);
    uint64_t kfn = 0;
    int32_t rc = ((int32_t (*)(uint64_t *, uint64_t, const char *))(uintptr_t)fn_ptr)(&kfn, mod, name);
    if (rc != 0) return sys_buf_new(rc > 0 ? -rc : rc);
    struct thea_sys_buf *res = sys_buf_new(0);
    res->extra_len = (int64_t)kfn;
    return res;
}

int64_t thea_sys_gpu_memcpy_htod(uint64_t fn_ptr, uint64_t dst_dev, const char *src_bytes, int64_t nbytes, int64_t hip_kind) {
    if (!fn_ptr || nbytes < 0 || (nbytes > 0 && !src_bytes)) return -EINVAL;
    int32_t rc;
    if (hip_kind >= 0) {
        rc = ((int32_t (*)(uint64_t, const void *, size_t, int32_t))(uintptr_t)fn_ptr)(dst_dev, (const void *)src_bytes, (size_t)nbytes, (int32_t)hip_kind);
    } else {
        rc = ((int32_t (*)(uint64_t, const void *, size_t))(uintptr_t)fn_ptr)(dst_dev, (const void *)src_bytes, (size_t)nbytes);
    }
    return (int64_t)rc;
}

// The FFI gives packed Float arrays and byte strings distinct signatures.
int64_t thea_sys_gpu_upload_f64(uint64_t fn_ptr, uint64_t dst, const double *src, int64_t nbytes) {
    return thea_sys_gpu_memcpy_htod(fn_ptr, dst, (const char *)src, nbytes, -1);
}

void *thea_sys_gpu_memcpy_dtoh(uint64_t fn_ptr, uint64_t src_dev, int64_t nbytes, int64_t hip_kind) {
    if (!fn_ptr || nbytes < 0 || (uint64_t)nbytes > SIZE_MAX - 1u) return sys_buf_new(-EINVAL);
    struct thea_sys_buf *res = sys_buf_new(0);
    res->data = malloc((size_t)nbytes + 1);
    if (!res->data) thea_sys_oom();
    int32_t rc;
    if (hip_kind >= 0) {
        rc = ((int32_t (*)(void *, uint64_t, size_t, int32_t))(uintptr_t)fn_ptr)(res->data, src_dev, (size_t)nbytes, (int32_t)hip_kind);
    } else {
        rc = ((int32_t (*)(void *, uint64_t, size_t))(uintptr_t)fn_ptr)(res->data, src_dev, (size_t)nbytes);
    }
    if (rc != 0) {
        res->status = rc > 0 ? -rc : rc;
        res->len = 0;
        return res;
    }
    res->data[nbytes] = '\0';
    res->len = nbytes;
    return res;
}

// CUDA launch frames have 64 eight-byte slots for device pointers and scalars.
void thea_sys_gpu_arg_i64(void *frame, int64_t slot, int64_t value) {
    if (frame && slot >= 0 && slot < 64)
        memcpy((char *)frame + slot * 8, &value, 8);
}

int64_t thea_sys_gpu_launch_stream(uint64_t fn_launch, uint64_t kfn, uint64_t dims_packed, uint64_t block_packed, int64_t shared_bytes, const void *args_bytes, int64_t arg_count, uint64_t stream) {
    if (!fn_launch || !kfn || arg_count < 0 || arg_count > 64 || (arg_count && !args_bytes)) return -EINVAL;
    uint32_t gx = (uint32_t)(dims_packed & 0xFFFFFu);
    uint32_t gy = (uint32_t)((dims_packed >> 20) & 0xFFFFFu);
    uint32_t gz = (uint32_t)((dims_packed >> 40) & 0xFFFFFu);
    uint32_t bx = (uint32_t)(block_packed & 0xFFFFFu);
    uint32_t by = (uint32_t)((block_packed >> 20) & 0xFFFFFu);
    uint32_t bz = (uint32_t)((block_packed >> 40) & 0xFFFFFu);
    uint64_t storage[64];
    void *ptrs[64];
    for (int64_t i = 0; i < arg_count; i++) {
        memcpy(&storage[i], (const char *)args_bytes + i * 8, 8);
        ptrs[i] = &storage[i];
    }
    typedef int32_t (*launch_fn_t)(void *, uint32_t, uint32_t, uint32_t, uint32_t, uint32_t, uint32_t, uint32_t, void *, void **, void **);
    return ((launch_fn_t)(uintptr_t)fn_launch)((void *)(uintptr_t)kfn, gx, gy, gz, bx, by, bz,
        (uint32_t)shared_bytes, (void *)(uintptr_t)stream, arg_count > 0 ? ptrs : NULL, NULL);
}

// Legacy CUDA and HIP callers submit to their default stream.
int64_t thea_sys_gpu_launch(uint64_t fn_launch, uint64_t kfn, uint64_t dims_packed, uint64_t block_packed, int64_t shared_bytes, const char *args_bytes, int64_t arg_count) {
    return thea_sys_gpu_launch_stream(fn_launch, kfn, dims_packed, block_packed, shared_bytes, args_bytes, arg_count, 0);
}

// Unpacked full-width 32-bit grid/block launcher (zero 20-bit truncation).
int64_t thea_sys_gpu_launch_dims(uint64_t fn_launch, uint64_t kfn,
                                 uint32_t gx, uint32_t gy, uint32_t gz,
                                 uint32_t bx, uint32_t by, uint32_t bz,
                                 uint32_t shared_bytes, const char *args_bytes, int64_t arg_count) {
    if (!fn_launch || !kfn || gx == 0 || gy == 0 || gz == 0 || bx == 0 || by == 0 || bz == 0 ||
        arg_count < 0 || arg_count > 64 || (arg_count > 0 && !args_bytes))
        return -EINVAL;
    uint64_t storage[64];
    void *ptrs[64];
    for (int64_t i = 0; i < arg_count; i++) {
        memcpy(&storage[i], args_bytes + i * 8, 8);
        ptrs[i] = &storage[i];
    }
    typedef int32_t (*launch_fn_t)(void *, uint32_t, uint32_t, uint32_t, uint32_t, uint32_t, uint32_t, uint32_t, void *, void **, void **);
    return ((launch_fn_t)(uintptr_t)fn_launch)((void *)(uintptr_t)kfn, gx, gy, gz, bx, by, bz,
        shared_bytes, NULL, arg_count > 0 ? ptrs : NULL, NULL);
}

// HIPRTC runtime compilation bridge: compiles HIP C++ source into raw HSACO bytes.
void *thea_sys_hiprtc_compile(uint64_t fn_create, uint64_t fn_compile,
                              uint64_t fn_code_size, uint64_t fn_get_code,
                              uint64_t fn_destroy, uint64_t fn_log_size, uint64_t fn_get_log,
                              const char *name, const char *source,
                              const char *options_nul, int64_t options_len) {
    if (!fn_create || !fn_compile || !fn_code_size || !fn_get_code || !fn_destroy ||
        !name || !name[0] || !source || !source[0] ||
        options_len < 0 || options_len > 16 * 1024 * 1024 ||
        (options_len > 0 && !options_nul))
        return sys_buf_from_bytes("invalid HIPRTC compile arguments", 32, -EINVAL);

    typedef int32_t (*create_fn_t)(void **, const char *, const char *, int32_t, const char *const *, const char *const *);
    typedef int32_t (*compile_fn_t)(void *, int32_t, const char *const *);
    typedef int32_t (*size_fn_t)(void *, size_t *);
    typedef int32_t (*get_fn_t)(void *, char *);
    typedef int32_t (*destroy_fn_t)(void **);

    create_fn_t f_create = (create_fn_t)(uintptr_t)fn_create;
    compile_fn_t f_compile = (compile_fn_t)(uintptr_t)fn_compile;
    size_fn_t f_code_size = (size_fn_t)(uintptr_t)fn_code_size;
    get_fn_t f_get_code = (get_fn_t)(uintptr_t)fn_get_code;
    destroy_fn_t f_destroy = (destroy_fn_t)(uintptr_t)fn_destroy;
    size_fn_t f_log_size = (size_fn_t)(uintptr_t)fn_log_size;
    get_fn_t f_get_log = (get_fn_t)(uintptr_t)fn_get_log;

    char **opts = (options_len > 0 && options_nul) ? split_nul_vector(options_nul, options_len, NULL) : NULL;
    int32_t nopts = 0;
    if (opts) {
        while (opts[nopts]) nopts++;
    }

    void *prog = NULL;
    int32_t rc = f_create(&prog, source, name, 0, NULL, NULL);
    if (rc != 0 || !prog) {
        free_str_vec(opts);
        char msg[96];
        snprintf(msg, sizeof(msg), "hiprtcCreateProgram failed (code %d)", (int)rc);
        return sys_buf_from_bytes(msg, (int64_t)strlen(msg), -EINVAL);
    }

    rc = f_compile(prog, nopts, (const char *const *)opts);
    free_str_vec(opts);
    if (rc != 0) {
        char *log_buf = NULL;
        size_t log_sz = 0;
        if (f_log_size && f_get_log && f_log_size(prog, &log_sz) == 0 && log_sz > 1 && log_sz <= 4u * 1024u * 1024u) {
            log_buf = calloc(1, log_sz + 1);
            if (log_buf && f_get_log(prog, log_buf) != 0) {
                free(log_buf);
                log_buf = NULL;
            }
        }
        (void)f_destroy(&prog);
        if (log_buf && log_buf[0]) {
            struct thea_sys_buf *errb = sys_buf_from_bytes(log_buf, (int64_t)strlen(log_buf), -EINVAL);
            free(log_buf);
            return errb;
        }
        free(log_buf);
        char msg[96];
        snprintf(msg, sizeof(msg), "hiprtcCompileProgram failed (code %d)", (int)rc);
        return sys_buf_from_bytes(msg, (int64_t)strlen(msg), -EINVAL);
    }

    size_t code_sz = 0;
    rc = f_code_size(prog, &code_sz);
    if (rc != 0 || code_sz == 0 || code_sz > 256u * 1024u * 1024u) {
        (void)f_destroy(&prog);
        char msg[96];
        snprintf(msg, sizeof(msg), "hiprtcGetCodeSize failed (code %d)", (int)rc);
        return sys_buf_from_bytes(msg, (int64_t)strlen(msg), -EIO);
    }

    char *code = malloc(code_sz + 1);
    if (!code) { (void)f_destroy(&prog); thea_sys_oom(); }
    rc = f_get_code(prog, code);
    (void)f_destroy(&prog);
    if (rc != 0) {
        free(code);
        char msg[96];
        snprintf(msg, sizeof(msg), "hiprtcGetCode failed (code %d)", (int)rc);
        return sys_buf_from_bytes(msg, (int64_t)strlen(msg), -EIO);
    }
    struct thea_sys_buf *res = sys_buf_from_bytes(code, (int64_t)code_sz, 0);
    free(code);
    return res;
}

// Thread-safe HIP device & buffer ownership / freed-handle tracker.
struct thea_hip_dev_slot {
    int64_t id;
    int alive;
    int64_t *ptrs;
    size_t count;
    size_t cap;
};

#ifdef _WIN32
static SRWLOCK thea_hip_reg_lock = SRWLOCK_INIT;
static void thea_hip_lock(void) { AcquireSRWLockExclusive(&thea_hip_reg_lock); }
static void thea_hip_unlock(void) { ReleaseSRWLockExclusive(&thea_hip_reg_lock); }
#else
static pthread_mutex_t thea_hip_reg_lock = PTHREAD_MUTEX_INITIALIZER;
static void thea_hip_lock(void) { pthread_mutex_lock(&thea_hip_reg_lock); }
static void thea_hip_unlock(void) { pthread_mutex_unlock(&thea_hip_reg_lock); }
#endif

static struct thea_hip_dev_slot *thea_hip_slots = NULL;
static size_t thea_hip_slots_len = 0;
static size_t thea_hip_slots_cap = 0;
static int64_t thea_hip_next_id = 1;

static struct thea_hip_dev_slot *thea_hip_find_locked(int64_t id) {
    for (size_t i = 0; i < thea_hip_slots_len; ++i) {
        if (thea_hip_slots[i].id == id) return &thea_hip_slots[i];
    }
    return NULL;
}

int64_t thea_sys_hip_tracker_new(void) {
    thea_hip_lock();
    if (thea_hip_next_id == INT64_MAX) { thea_hip_unlock(); return -ENOSPC; }
    struct thea_hip_dev_slot *slot = NULL;
    for (size_t i = 0; i < thea_hip_slots_len; ++i) {
        if (!thea_hip_slots[i].alive) { slot = &thea_hip_slots[i]; break; }
    }
    if (!slot) {
        if (thea_hip_slots_len == thea_hip_slots_cap) {
            size_t ncap = thea_hip_slots_cap ? thea_hip_slots_cap * 2 : 8;
            struct thea_hip_dev_slot *ns = realloc(thea_hip_slots, ncap * sizeof(*ns));
            if (!ns) { thea_hip_unlock(); return -ENOMEM; }
            thea_hip_slots = ns;
            thea_hip_slots_cap = ncap;
        }
        slot = &thea_hip_slots[thea_hip_slots_len++];
        memset(slot, 0, sizeof(*slot));
    }
    int64_t id = thea_hip_next_id++;
    slot->id = id;
    slot->alive = 1;
    slot->count = 0;
    thea_hip_unlock();
    return id;
}

int32_t thea_sys_hip_tracker_alive(int64_t dev_id) {
    if (dev_id <= 0) return 0;
    thea_hip_lock();
    struct thea_hip_dev_slot *s = thea_hip_find_locked(dev_id);
    int alive = (s && s->alive) ? 1 : 0;
    thea_hip_unlock();
    return alive;
}

int32_t thea_sys_hip_tracker_add(int64_t dev_id, int64_t ptr) {
    if (dev_id <= 0 || ptr == 0) return -EINVAL;
    thea_hip_lock();
    struct thea_hip_dev_slot *s = thea_hip_find_locked(dev_id);
    if (!s || !s->alive) { thea_hip_unlock(); return -EINVAL; }
    if (s->count == s->cap) {
        size_t ncap = s->cap ? s->cap * 2 : 16;
        int64_t *np = realloc(s->ptrs, ncap * sizeof(*np));
        if (!np) { thea_hip_unlock(); return -ENOMEM; }
        s->ptrs = np;
        s->cap = ncap;
    }
    s->ptrs[s->count++] = ptr;
    thea_hip_unlock();
    return 0;
}

/* Returns: 1 = live & owned, 0 = already freed / unknown, -1 = device closed */
int32_t thea_sys_hip_tracker_check(int64_t dev_id, int64_t ptr) {
    if (dev_id <= 0) return -1;
    thea_hip_lock();
    struct thea_hip_dev_slot *s = thea_hip_find_locked(dev_id);
    if (!s || !s->alive) { thea_hip_unlock(); return -1; }
    int32_t found = 0;
    for (size_t i = s->count; i > 0; --i) {
        if (s->ptrs[i - 1] == ptr) { found = 1; break; }
    }
    thea_hip_unlock();
    return found;
}

/* Returns: 1 = removed (safe to free), 0 = already freed / not owned, -1 = device closed */
int32_t thea_sys_hip_tracker_remove(int64_t dev_id, int64_t ptr) {
    if (dev_id <= 0) return -1;
    thea_hip_lock();
    struct thea_hip_dev_slot *s = thea_hip_find_locked(dev_id);
    if (!s || !s->alive) { thea_hip_unlock(); return -1; }
    int32_t removed = 0;
    for (size_t i = s->count; i > 0; --i) {
        if (s->ptrs[i - 1] == ptr) {
            s->ptrs[i - 1] = s->ptrs[--s->count];
            removed = 1;
            break;
        }
    }
    thea_hip_unlock();
    return removed;
}

/* Marks device closed; returns 1 if closed now, 0 if already closed. */
int32_t thea_sys_hip_tracker_close(int64_t dev_id) {
    if (dev_id <= 0) return 0;
    thea_hip_lock();
    struct thea_hip_dev_slot *s = thea_hip_find_locked(dev_id);
    if (!s || !s->alive) { thea_hip_unlock(); return 0; }
    s->alive = 0;
    s->count = 0;
    free(s->ptrs);
    s->ptrs = NULL;
    s->cap = 0;
    thea_hip_unlock();
    return 1;
}

/* =========================================================================
 * Zlib / Gzip / Deflate Compression (dynamic libz, zero extra link flags)
 * ========================================================================= */
struct thea_z_stream {
    const unsigned char *next_in;
    unsigned int avail_in;
    unsigned long total_in;
    unsigned char *next_out;
    unsigned int avail_out;
    unsigned long total_out;
    const char *msg;
    void *state;
    void *zalloc;
    void *zfree;
    void *opaque;
    int data_type;
    unsigned long adler;
    unsigned long reserved;
};

static void *thea_libz_handle = NULL;
#ifdef _WIN32
static INIT_ONCE thea_libz_once = INIT_ONCE_STATIC_INIT;
static BOOL CALLBACK thea_libz_init_cb(PINIT_ONCE once, PVOID param, PVOID *ctx) {
    (void)once; (void)param; (void)ctx;
    void *lib = (void *)LoadLibraryA("zlib1.dll");
    if (!lib) lib = (void *)LoadLibraryA("zlib.dll");
    if (!lib) lib = (void *)LoadLibraryA("zlibwapi.dll");
    thea_libz_handle = lib;
    return TRUE;
}
static void *thea_load_libz(void) {
    InitOnceExecuteOnce(&thea_libz_once, thea_libz_init_cb, NULL, NULL);
    return thea_libz_handle;
}
#else
static pthread_once_t thea_libz_once = PTHREAD_ONCE_INIT;
static void thea_libz_init_cb(void) {
#if defined(__APPLE__)
    void *lib = dlopen("/usr/lib/libz.dylib", RTLD_LAZY);
    if (!lib) lib = dlopen("libz.dylib", RTLD_LAZY);
#else
    void *lib = dlopen("libz.so.1", RTLD_LAZY);
    if (!lib) lib = dlopen("libz.so", RTLD_LAZY);
#endif
    thea_libz_handle = lib;
}
static void *thea_load_libz(void) {
    pthread_once(&thea_libz_once, thea_libz_init_cb);
    return thea_libz_handle;
}
#endif

static uintptr_t thea_libz_sym(void *lib, const char *name) {
#ifdef _WIN32
    FARPROC p = GetProcAddress((HMODULE)lib, name);
    uintptr_t addr = 0;
    memcpy(&addr, &p, sizeof(addr));
    return addr;
#else
    return (uintptr_t)dlsym(lib, name);
#endif
}

void *thea_sys_zlib_compress(const char *data, int64_t len, int32_t mode, int32_t level) {
    if (len < 0 || (len > 0 && !data)) return sys_buf_new(-EINVAL);
    if ((uint64_t)len > (uint64_t)UINT_MAX) return sys_buf_from_bytes("input exceeds zlib limit", 24, -EFBIG);
    void *lib = thea_load_libz();
    if (!lib) return sys_buf_from_bytes("libz unavailable", 16, -ENOENT);
    typedef int (*def_init2_t)(struct thea_z_stream *, int, int, int, int, int, const char *, int);
    typedef int (*def_t)(struct thea_z_stream *, int);
    typedef int (*def_end_t)(struct thea_z_stream *);
    def_init2_t fn_init2 = (def_init2_t)thea_libz_sym(lib, "deflateInit2_");
    def_t fn_def = (def_t)thea_libz_sym(lib, "deflate");
    def_end_t fn_end = (def_end_t)thea_libz_sym(lib, "deflateEnd");
    if (!fn_init2 || !fn_def || !fn_end) return sys_buf_from_bytes("libz symbols missing", 20, -ENOENT);
    int wbits = (mode == 0) ? -15 : ((mode == 2) ? (15 + 16) : 15);
    struct thea_z_stream st;
    memset(&st, 0, sizeof(st));
    if (fn_init2(&st, level, 8 /* Z_DEFLATED */, wbits, 8, 0, "1.2.11", (int)sizeof(st)) != 0) {
        return sys_buf_from_bytes("deflateInit2 failed", 19, -EINVAL);
    }
    if ((size_t)len > SIZE_MAX - 128u) { fn_end(&st); return sys_buf_from_bytes("compressed size exceeds limit", 29, -EFBIG); }
    size_t cap = (size_t)len + 128u;
    unsigned char *out = malloc(cap);
    if (!out) { fn_end(&st); thea_sys_oom(); }
    st.next_in = (const unsigned char *)(len > 0 ? data : "");
    st.avail_in = (unsigned int)len;
    size_t out_used = 0;
    int rc = 0;
    for (;;) {
        if (out_used >= cap) {
            if (cap > (SIZE_MAX - 256u) / 2u) {
                fn_end(&st); free(out);
                return sys_buf_from_bytes("compressed size exceeds limit", 29, -EFBIG);
            }
            size_t next_cap = cap * 2u + 256u;
            unsigned char *grown = realloc(out, next_cap);
            if (!grown) { fn_end(&st); free(out); thea_sys_oom(); }
            out = grown;
            cap = next_cap;
        }
        size_t rem = cap - out_used;
        unsigned int avail_before = rem > (size_t)UINT_MAX ? UINT_MAX : (unsigned int)rem;
        st.next_out = out + out_used;
        st.avail_out = avail_before;
        rc = fn_def(&st, 4 /* Z_FINISH */);
        out_used += (size_t)(avail_before - st.avail_out);
        if (rc == 1 /* Z_STREAM_END */) break;
        if (rc != 0 /* Z_OK */ && rc != -5 /* Z_BUF_ERROR */) {
            fn_end(&st); free(out);
            return sys_buf_from_bytes("deflate failed", 14, -EINVAL);
        }
    }
    fn_end(&st);
    if (out_used > (size_t)INT64_MAX - 1u) {
        free(out);
        return sys_buf_from_bytes("compressed size exceeds limit", 29, -EFBIG);
    }
    struct thea_sys_buf *res = sys_buf_from_bytes((const char *)out, (int64_t)out_used, 0);
    free(out);
    return res;
}

void *thea_sys_zlib_decompress(const char *data, int64_t len, int32_t mode) {
    if (len < 0 || (len > 0 && !data)) return sys_buf_new(-EINVAL);
    if ((uint64_t)len > (uint64_t)UINT_MAX) return sys_buf_from_bytes("input exceeds zlib limit", 24, -EFBIG);
    void *lib = thea_load_libz();
    if (!lib) return sys_buf_from_bytes("libz unavailable", 16, -ENOENT);
    typedef int (*inf_init2_t)(struct thea_z_stream *, int, const char *, int);
    typedef int (*inf_t)(struct thea_z_stream *, int);
    typedef int (*inf_end_t)(struct thea_z_stream *);
    inf_init2_t fn_init2 = (inf_init2_t)thea_libz_sym(lib, "inflateInit2_");
    inf_t fn_inf = (inf_t)thea_libz_sym(lib, "inflate");
    inf_end_t fn_end = (inf_end_t)thea_libz_sym(lib, "inflateEnd");
    if (!fn_init2 || !fn_inf || !fn_end) return sys_buf_from_bytes("libz symbols missing", 20, -ENOENT);
    int wbits = (mode == 0) ? -15 : ((mode == 2) ? (15 + 16) : 15);
    struct thea_z_stream st;
    memset(&st, 0, sizeof(st));
    if (fn_init2(&st, wbits, "1.2.11", (int)sizeof(st)) != 0) {
        return sys_buf_from_bytes("inflateInit2 failed", 19, -EINVAL);
    }
    const size_t max_out = 256u * 1024u * 1024u;
    size_t cap = ((size_t)len > (max_out - 256u) / 4u) ? max_out : ((size_t)len * 4u + 256u);
    if (cap < 256u) cap = 256u;
    unsigned char *out = malloc(cap);
    if (!out) { fn_end(&st); thea_sys_oom(); }
    st.next_in = (const unsigned char *)(len > 0 ? data : "");
    st.avail_in = (unsigned int)len;
    size_t out_used = 0;
    int rc = 0;
    for (;;) {
        if (out_used >= cap) {
            if (cap >= max_out) {
                fn_end(&st); free(out);
                return sys_buf_from_bytes("decompressed size exceeds limit", 31, -EFBIG);
            }
            size_t next_cap = (cap > (max_out - 1024u) / 2u) ? max_out : (cap * 2u + 1024u);
            unsigned char *grown = realloc(out, next_cap);
            if (!grown) { fn_end(&st); free(out); thea_sys_oom(); }
            out = grown;
            cap = next_cap;
        }
        size_t rem = cap - out_used;
        unsigned int avail_before = rem > (size_t)UINT_MAX ? UINT_MAX : (unsigned int)rem;
        st.next_out = out + out_used;
        st.avail_out = avail_before;
        rc = fn_inf(&st, 0 /* Z_NO_FLUSH */);
        out_used += (size_t)(avail_before - st.avail_out);
        if (rc == 1 /* Z_STREAM_END */) break;
        if (rc != 0 /* Z_OK */) {
            fn_end(&st); free(out);
            return sys_buf_from_bytes("inflate failed", 14, -EINVAL);
        }
    }
    fn_end(&st);
    struct thea_sys_buf *res = sys_buf_from_bytes((const char *)out, (int64_t)out_used, 0);
    free(out);
    return res;
}

/* TLS server accept is implemented alongside the dynamic TLS client above. */

/* =========================================================================
 * Interactive Terminal (TTY Detection, Dimensions, Safe Raw Mode & Keys)
 * ========================================================================= */
#ifdef _WIN32
static DWORD thea_win_saved_in_mode = 0;
static int thea_win_raw_mode_active = 0;
static int thea_win_paste_mode_active = 0;
static int thea_win_term_atexit_registered = 0;

static void thea_win_term_restore(void) {
    if (thea_win_paste_mode_active) {
        (void)_write(1, "\x1b[?2004l", 8);
        thea_win_paste_mode_active = 0;
    }
    if (thea_win_raw_mode_active) {
        HANDLE hin = GetStdHandle(STD_INPUT_HANDLE);
        if (hin != INVALID_HANDLE_VALUE) SetConsoleMode(hin, thea_win_saved_in_mode);
        thea_win_raw_mode_active = 0;
    }
}

static void thea_win_term_install_guard(void) {
    if (!thea_win_term_atexit_registered) {
        thea_win_term_atexit_registered = 1;
        atexit(thea_win_term_restore);
    }
}

int32_t thea_sys_term_bracketed_paste(int32_t enable) {
    if (!_isatty(1)) return -1;
    thea_win_term_install_guard();
    HANDLE hout = GetStdHandle(STD_OUTPUT_HANDLE);
    DWORD mode = 0;
    if (hout != INVALID_HANDLE_VALUE && GetConsoleMode(hout, &mode)) {
        SetConsoleMode(hout, mode | ENABLE_VIRTUAL_TERMINAL_PROCESSING);
    }
    if (enable) {
        if (!thea_win_paste_mode_active) {
            (void)_write(1, "\x1b[?2004h", 8);
            thea_win_paste_mode_active = 1;
        }
    } else if (thea_win_paste_mode_active) {
        (void)_write(1, "\x1b[?2004l", 8);
        thea_win_paste_mode_active = 0;
    }
    return 0;
}

int32_t thea_sys_term_is_tty(int32_t fd) {
    if (fd < 0) return 0;
    return _isatty((int)fd) ? 1 : 0;
}

int32_t thea_sys_term_cols(void) {
    CONSOLE_SCREEN_BUFFER_INFO csbi;
    HANDLE hout = GetStdHandle(STD_OUTPUT_HANDLE);
    if (hout != INVALID_HANDLE_VALUE && GetConsoleScreenBufferInfo(hout, &csbi)) {
        int cols = (int)(csbi.srWindow.Right - csbi.srWindow.Left + 1);
        if (cols > 0) return (int32_t)cols;
    }
    return 80;
}

int32_t thea_sys_term_rows(void) {
    CONSOLE_SCREEN_BUFFER_INFO csbi;
    HANDLE hout = GetStdHandle(STD_OUTPUT_HANDLE);
    if (hout != INVALID_HANDLE_VALUE && GetConsoleScreenBufferInfo(hout, &csbi)) {
        int rows = (int)(csbi.srWindow.Bottom - csbi.srWindow.Top + 1);
        if (rows > 0) return (int32_t)rows;
    }
    return 24;
}

int32_t thea_sys_term_raw_mode(int32_t enable) {
    if (!_isatty(0)) return -1;
    HANDLE hin = GetStdHandle(STD_INPUT_HANDLE);
    if (hin == INVALID_HANDLE_VALUE) return -1;
    if (enable) {
        if (thea_win_raw_mode_active) return 0;
        if (!GetConsoleMode(hin, &thea_win_saved_in_mode)) return -1;
        thea_win_term_install_guard();
        DWORD raw = thea_win_saved_in_mode;
        raw &= ~(DWORD)(ENABLE_LINE_INPUT | ENABLE_ECHO_INPUT | ENABLE_PROCESSED_INPUT);
        raw |= ENABLE_VIRTUAL_TERMINAL_INPUT;
        if (!SetConsoleMode(hin, raw)) return -1;
        thea_win_raw_mode_active = 1;
        return 0;
    } else {
        if (!thea_win_raw_mode_active) return 0;
        BOOL ok = SetConsoleMode(hin, thea_win_saved_in_mode);
        thea_win_raw_mode_active = 0;
        return ok ? 0 : -1;
    }
}

int32_t thea_sys_term_read_byte(int32_t timeout_ms) {
    if (timeout_ms >= 0) {
        HANDLE hin = GetStdHandle(STD_INPUT_HANDLE);
        if (hin != INVALID_HANDLE_VALUE) {
            DWORD wr = WaitForSingleObject(hin, (DWORD)timeout_ms);
            if (wr == WAIT_TIMEOUT) return -2;
            if (wr != WAIT_OBJECT_0) return -1;
        }
    }
    unsigned char ch = 0;
    int n = _read(0, &ch, 1);
    if (n <= 0) return -1;
    return (int32_t)ch;
}
#else
static struct termios thea_saved_termios;
static volatile sig_atomic_t thea_raw_mode_active = 0;
static volatile sig_atomic_t thea_paste_mode_active = 0;
static int thea_raw_atexit_registered = 0;

static void thea_sys_term_write_seq(const char *seq, size_t len) {
    /* async-signal-safe: write(2) only */
    ssize_t w = write(STDOUT_FILENO, seq, len);
    (void)w;
}

static void thea_sys_term_restore_now(void) {
    if (thea_paste_mode_active) {
        thea_sys_term_write_seq("\x1b[?2004l", 8);
        thea_paste_mode_active = 0;
    }
    if (thea_raw_mode_active) {
        tcsetattr(STDIN_FILENO, TCSAFLUSH, &thea_saved_termios);
        thea_raw_mode_active = 0;
    }
}

static void thea_sys_term_restore_atexit(void) {
    thea_sys_term_restore_now();
}

static void thea_sys_term_restore_signal(int sig) {
    thea_sys_term_restore_now();
    signal(sig, SIG_DFL);
    raise(sig);
}

/* Registers the exit/signal guards once so a killed or exiting process never
 * leaves the user's terminal in raw mode or bracketed-paste mode. */
static void thea_sys_term_install_guards(void) {
    if (thea_raw_atexit_registered) return;
    thea_raw_atexit_registered = 1;
    atexit(thea_sys_term_restore_atexit);
    const int sigs[3] = { SIGTERM, SIGHUP, SIGQUIT };
    for (int k = 0; k < 3; k++) {
        struct sigaction old_sa;
        memset(&old_sa, 0, sizeof(old_sa));
        if (sigaction(sigs[k], NULL, &old_sa) == 0 && old_sa.sa_handler == SIG_DFL) {
            struct sigaction sa;
            memset(&sa, 0, sizeof(sa));
            sa.sa_handler = thea_sys_term_restore_signal;
            sigemptyset(&sa.sa_mask);
            sa.sa_flags = 0;
            sigaction(sigs[k], &sa, NULL);
        }
    }
}

/* Enables/disables terminal bracketed paste (`ESC[?2004h` / `ESC[?2004l`).
 * Tracked so the atexit/signal guards always disable it again. */
int32_t thea_sys_term_bracketed_paste(int32_t enable) {
    if (!isatty(STDOUT_FILENO)) return -1;
    thea_sys_term_install_guards();
    if (enable) {
        if (!thea_paste_mode_active) {
            thea_sys_term_write_seq("\x1b[?2004h", 8);
            thea_paste_mode_active = 1;
        }
    } else if (thea_paste_mode_active) {
        thea_sys_term_write_seq("\x1b[?2004l", 8);
        thea_paste_mode_active = 0;
    }
    return 0;
}

int32_t thea_sys_term_is_tty(int32_t fd) {
    if (fd < 0) return 0;
    return isatty((int)fd) ? 1 : 0;
}

int32_t thea_sys_term_cols(void) {
    struct winsize ws;
    memset(&ws, 0, sizeof(ws));
    if (ioctl(STDOUT_FILENO, TIOCGWINSZ, &ws) == 0 && ws.ws_col > 0) {
        return (int32_t)ws.ws_col;
    }
    if (ioctl(STDIN_FILENO, TIOCGWINSZ, &ws) == 0 && ws.ws_col > 0) {
        return (int32_t)ws.ws_col;
    }
    return 80;
}

int32_t thea_sys_term_rows(void) {
    struct winsize ws;
    memset(&ws, 0, sizeof(ws));
    if (ioctl(STDOUT_FILENO, TIOCGWINSZ, &ws) == 0 && ws.ws_row > 0) {
        return (int32_t)ws.ws_row;
    }
    if (ioctl(STDIN_FILENO, TIOCGWINSZ, &ws) == 0 && ws.ws_row > 0) {
        return (int32_t)ws.ws_row;
    }
    return 24;
}

int32_t thea_sys_term_raw_mode(int32_t enable) {
    if (!isatty(STDIN_FILENO)) return -1;
    if (enable) {
        if (thea_raw_mode_active) return 0;
        if (tcgetattr(STDIN_FILENO, &thea_saved_termios) != 0) return -1;
        thea_sys_term_install_guards();
        struct termios raw = thea_saved_termios;
        raw.c_iflag &= (tcflag_t)~(IXON | ICRNL | BRKINT | INPCK | ISTRIP);
        raw.c_lflag &= (tcflag_t)~(ECHO | ICANON | IEXTEN | ISIG);
        raw.c_cflag |= (tcflag_t)(CS8);
        raw.c_cc[VMIN] = 1;
        raw.c_cc[VTIME] = 0;
        if (tcsetattr(STDIN_FILENO, TCSADRAIN, &raw) != 0) return -1;
        thea_raw_mode_active = 1;
        return 0;
    } else {
        if (!thea_raw_mode_active) return 0;
        int rc = tcsetattr(STDIN_FILENO, TCSADRAIN, &thea_saved_termios);
        thea_raw_mode_active = 0;
        return rc == 0 ? 0 : -1;
    }
}

int32_t thea_sys_term_read_byte(int32_t timeout_ms) {
    if (timeout_ms >= 0) {
        struct pollfd pfd;
        pfd.fd = STDIN_FILENO;
        pfd.events = POLLIN;
        pfd.revents = 0;
        int prc = poll(&pfd, 1, (int)timeout_ms);
        if (prc == 0) return -2; /* timeout */
        if (prc < 0) return -1;
    }
    unsigned char ch = 0;
    ssize_t n = read(STDIN_FILENO, &ch, 1);
    if (n <= 0) return -1;
    return (int32_t)ch;
}
#endif /* _WIN32 / POSIX terminal */

/* =========================================================================
 * Bulk IEEE-754 / Integer Binary Codecs (safetensors, .npy, GPU staging)
 * ========================================================================= */

void *thea_sys_f64_to_f32(const double *src, int64_t count) {
    if (count < 0 || (count > 0 && !src) || (uint64_t)count > SIZE_MAX / sizeof(double)) return NULL;
    size_t n = (size_t)count;
    float *dst = (float *)malloc(n > 0 ? n * sizeof(float) : 1);
    if (!dst) thea_sys_oom();
    for (size_t i = 0; i < n; i++) {
        dst[i] = (float)src[i];
    }
    return dst;
}

void *thea_sys_f32_to_f64(const char *src, int64_t count) {
    if (count < 0 || (count > 0 && !src) || (uint64_t)count > SIZE_MAX / sizeof(double)) return NULL;
    size_t n = (size_t)count;
    double *dst = (double *)malloc(n > 0 ? n * sizeof(double) : 1);
    if (!dst) thea_sys_oom();
    for (size_t i = 0; i < n; i++) {
        float v;
        memcpy(&v, src + i * 4, 4);
        dst[i] = (double)v;
    }
    return dst;
}

void *thea_sys_bf16_to_f64(const char *src, int64_t count) {
    if (count < 0 || (count > 0 && !src) || (uint64_t)count > SIZE_MAX / sizeof(double)) return NULL;
    size_t n = (size_t)count;
    double *dst = (double *)malloc(n > 0 ? n * sizeof(double) : 1);
    if (!dst) thea_sys_oom();
    for (size_t i = 0; i < n; i++) {
        uint16_t h;
        memcpy(&h, src + i * 2, 2);
        uint32_t u = ((uint32_t)h) << 16;
        float f;
        memcpy(&f, &u, 4);
        dst[i] = (double)f;
    }
    return dst;
}

void *thea_sys_f16_to_f64(const char *src, int64_t count) {
    if (count < 0 || (count > 0 && !src) || (uint64_t)count > SIZE_MAX / sizeof(double)) return NULL;
    size_t n = (size_t)count;
    double *dst = (double *)malloc(n > 0 ? n * sizeof(double) : 1);
    if (!dst) thea_sys_oom();
    for (size_t i = 0; i < n; i++) {
        uint16_t h;
        memcpy(&h, src + i * 2, 2);
        uint32_t sign = ((uint32_t)(h >> 15)) << 31;
        uint32_t exp16 = (uint32_t)((h >> 10) & 0x1Fu);
        uint32_t frac16 = (uint32_t)(h & 0x3FFu);
        uint32_t u;
        if (exp16 == 0x1Fu) {
            u = sign | (0xFFu << 23) | (frac16 << 13);
        } else if (exp16 == 0u) {
            if (frac16 == 0u) {
                u = sign;
            } else {
                uint32_t m = frac16;
                int32_t e = -14;
                while ((m & 0x400u) == 0u) {
                    m <<= 1;
                    e--;
                }
                u = sign | ((uint32_t)(e + 127) << 23) | ((m & 0x3FFu) << 13);
            }
        } else {
            u = sign | ((exp16 + 112u) << 23) | (frac16 << 13);
        }
        float f;
        memcpy(&f, &u, 4);
        dst[i] = (double)f;
    }
    return dst;
}

void *thea_sys_i64_to_f64(const char *src, int64_t count) {
    if (count < 0 || (count > 0 && !src) || (uint64_t)count > SIZE_MAX / sizeof(double)) return NULL;
    size_t n = (size_t)count;
    double *dst = (double *)malloc(n > 0 ? n * sizeof(double) : 1);
    if (!dst) thea_sys_oom();
    for (size_t i = 0; i < n; i++) {
        int64_t v;
        memcpy(&v, src + i * 8, 8);
        dst[i] = (double)v;
    }
    return dst;
}

void *thea_sys_i32_to_f64(const char *src, int64_t count) {
    if (count < 0 || (count > 0 && !src) || (uint64_t)count > SIZE_MAX / sizeof(double)) return NULL;
    size_t n = (size_t)count;
    double *dst = (double *)malloc(n > 0 ? n * sizeof(double) : 1);
    if (!dst) thea_sys_oom();
    for (size_t i = 0; i < n; i++) {
        int32_t v;
        memcpy(&v, src + i * 4, 4);
        dst[i] = (double)v;
    }
    return dst;
}

/* Hosted crash breadcrumbs. One atomic word publishes an entire record so
 * a signal never needs a lock, allocator, formatted I/O or a torn payload.
 * Process signal dispositions are owned cooperatively by the caller. */
#if defined(__linux__) && (defined(__x86_64__) || defined(__aarch64__)) && \
    ATOMIC_LLONG_LOCK_FREE == 2 && ATOMIC_INT_LOCK_FREE == 2
enum { THEA_CRASH_SLOTS = 256, THEA_CRASH_IDLE = 0, THEA_CRASH_ARMING,
       THEA_CRASH_LIVE, THEA_CRASH_DUMPING, THEA_CRASH_STOPPED };
static atomic_int thea_crash_state;
static atomic_int thea_crash_fd;
static atomic_int thea_crash_owner;
static atomic_ullong thea_crash_ticket;
static atomic_ullong thea_crash_slots[THEA_CRASH_SLOTS];
static const int thea_crash_signals[] = { SIGABRT, SIGSEGV, SIGBUS, SIGILL, SIGFPE };
static struct sigaction thea_crash_previous[sizeof(thea_crash_signals) / sizeof(thea_crash_signals[0])];

static size_t thea_crash_number(char *dst, unsigned long long n) {
    size_t length = 0;
    do {
        dst[length++] = (char)('0' + n % 10);
        n /= 10;
    } while (n);
    for (size_t i = 0; i < length / 2; ++i) {
        char tmp = dst[i];
        dst[i] = dst[length - i - 1];
        dst[length - i - 1] = tmp;
    }
    return length;
}

/* Limit retries even under unusual I/O failures. Only the explicit file is
 * written. No descriptor is opened, closed, synced or allocated here. */
static int thea_crash_write(int fd, const char *buf, size_t n) {
    size_t used = 0;
    for (unsigned tries = 0; used < n && tries < 16; ++tries) {
        ssize_t result = write(fd, buf + used, n - used);
        if (result > 0) used += (size_t)result;
        else if (result == 0 || errno != EINTR) break;
    }
    return used == n;
}

static void thea_crash_signal(int signum) {
    int saved = errno;
    int expected = THEA_CRASH_LIVE;
    if (getpid() == atomic_load_explicit(&thea_crash_owner, memory_order_relaxed) &&
        atomic_compare_exchange_strong_explicit(&thea_crash_state, &expected,
                                                THEA_CRASH_DUMPING,
                                                memory_order_acquire, memory_order_relaxed)) {
        int fd = atomic_load_explicit(&thea_crash_fd, memory_order_relaxed);
        char header[48] = "thea-crash-v1 signal=";
        size_t h = sizeof("thea-crash-v1 signal=") - 1;
        h += thea_crash_number(header + h, (unsigned)signum);
        header[h++] = '\n';
        if (thea_crash_write(fd, header, h)) {
            unsigned long long end = atomic_load_explicit(&thea_crash_ticket, memory_order_relaxed);
            if (end > UINT32_MAX) end = UINT32_MAX;
            unsigned long long begin = end > THEA_CRASH_SLOTS ? end - THEA_CRASH_SLOTS + 1 : 1;
            for (unsigned long long seq = begin; seq <= end; ++seq) {
                unsigned long long packed = atomic_load_explicit(
                    &thea_crash_slots[(seq - 1) % THEA_CRASH_SLOTS], memory_order_acquire);
                if (packed >> 32 != seq) continue;
                char line[32];
                size_t length = thea_crash_number(line, seq);
                line[length++] = ' ';
                length += thea_crash_number(line + length, (packed >> 16) & 65535);
                line[length++] = ' ';
                length += thea_crash_number(line + length, packed & 65535);
                line[length++] = '\n';
                if (!thea_crash_write(fd, line, length)) break;
            }
        }
    }
    /* SA_RESETHAND has restored default disposition. The same signal is
     * blocked on this thread until handler return, retaining normal death. */
    errno = saved;
    if (raise(signum) != 0) _exit(128 + signum);
}

static int thea_crash_restore(unsigned count) {
    int failure = 0;
    for (unsigned i = 0; i < count; ++i) {
        struct sigaction current;
        int sig = thea_crash_signals[i];
        if (sigaction(sig, NULL, &current) < 0) failure = -errno;
        else if (current.sa_handler == thea_crash_signal) {
            if (sigaction(sig, &thea_crash_previous[i], NULL) < 0) failure = -errno;
        }
    }
    return failure;
}

int32_t thea_sys_crash_arm(const char *path) {
    int expected = THEA_CRASH_IDLE;
    if (!path || !*path) return -EINVAL;
    if (!atomic_compare_exchange_strong(&thea_crash_state, &expected, THEA_CRASH_ARMING)) return -EBUSY;
    unsigned count = sizeof(thea_crash_signals) / sizeof(thea_crash_signals[0]);
    int failure = 0;
    int fd = -1;
    unsigned installed = 0;
    for (unsigned i = 0; i < count; ++i) {
        struct sigaction current;
        if (sigaction(thea_crash_signals[i], NULL, &current) < 0) { failure = -errno; goto fail; }
        if (current.sa_handler != SIG_DFL || (current.sa_flags & SA_SIGINFO)) { failure = -EBUSY; goto fail; }
    }
    fd = open(path, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK, 0600);
    if (fd < 0) { failure = -errno; goto fail; }
    atomic_store_explicit(&thea_crash_owner, getpid(), memory_order_relaxed);
    atomic_store_explicit(&thea_crash_fd, fd, memory_order_relaxed);
    struct sigaction action = {0};
    action.sa_handler = thea_crash_signal;
    action.sa_flags = SA_RESETHAND;
    sigfillset(&action.sa_mask);
    for (; installed < count; ++installed) {
        struct sigaction original;
        int sig = thea_crash_signals[installed];
        if (sigaction(sig, &action, &original) < 0) { failure = -errno; goto fail; }
        if (original.sa_handler != SIG_DFL || (original.sa_flags & SA_SIGINFO)) {
            (void)sigaction(sig, &original, NULL);
            failure = -EBUSY;
            goto fail;
        }
        thea_crash_previous[installed] = original;
    }
    atomic_store_explicit(&thea_crash_state, THEA_CRASH_LIVE, memory_order_release);
    return 0;
fail:
    (void)thea_crash_restore(installed);
    if (fd >= 0) (void)close(fd);
    atomic_store_explicit(&thea_crash_state, THEA_CRASH_IDLE, memory_order_release);
    return failure;
}

int32_t thea_sys_crash_disarm(void) {
    int expected = THEA_CRASH_LIVE;
    if (!atomic_compare_exchange_strong(&thea_crash_state, &expected, THEA_CRASH_STOPPED)) return -EBUSY;
    int rc = thea_crash_restore(sizeof(thea_crash_signals) / sizeof(thea_crash_signals[0]));
    if (close(atomic_load_explicit(&thea_crash_fd, memory_order_relaxed)) < 0 && rc == 0) return -errno;
    return rc;
}

int32_t thea_sys_crash_mark(int64_t event, int64_t detail) {
    if (event < 0 || event > 65535 || detail < 0 || detail > 65535) return -EINVAL;
    if (atomic_load_explicit(&thea_crash_state, memory_order_acquire) != THEA_CRASH_LIVE) return 0;
    if (atomic_load_explicit(&thea_crash_ticket, memory_order_relaxed) >= UINT32_MAX) return 0;
    unsigned long long seq = atomic_fetch_add_explicit(&thea_crash_ticket, 1, memory_order_relaxed) + 1;
    if (seq > UINT32_MAX) return 0;
    unsigned long long packed = (seq << 32) | ((unsigned long long)event << 16) | (unsigned long long)detail;
    atomic_ullong *slot = &thea_crash_slots[(seq - 1) % THEA_CRASH_SLOTS];
    unsigned long long old = atomic_load_explicit(slot, memory_order_relaxed);
    while ((old >> 32) < seq) {
        if (atomic_compare_exchange_weak_explicit(slot, &old, packed,
                                                  memory_order_release, memory_order_relaxed)) return 1;
    }
    return 0;
}
#else
int32_t thea_sys_crash_arm(const char *path) { (void)path; return -1000; }
int32_t thea_sys_crash_disarm(void) { return -1000; }
int32_t thea_sys_crash_mark(int64_t event, int64_t detail) { (void)event; (void)detail; return -1000; }
#endif
