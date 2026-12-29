// Test-only interposition; never linked into the normal compiler/runtime.
#define _GNU_SOURCE
#include <errno.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <sys/types.h>

#if defined(__APPLE__)
#define actual_read read
#define actual_write write
#define actual_close close
#else
#include <dlfcn.h>
static ssize_t actual_read(int fd, void *buffer, size_t size) {
  static ssize_t (*operation)(int, void *, size_t);
  if (!operation) operation = (ssize_t (*)(int, void *, size_t))dlsym(RTLD_NEXT, "read");
  if (!operation) { errno = ENOSYS; return -1; }
  return operation(fd, buffer, size);
}
static ssize_t actual_write(int fd, const void *buffer, size_t size) {
  static ssize_t (*operation)(int, const void *, size_t);
  if (!operation) operation = (ssize_t (*)(int, const void *, size_t))dlsym(RTLD_NEXT, "write");
  if (!operation) { errno = ENOSYS; return -1; }
  return operation(fd, buffer, size);
}
static int actual_close(int fd) {
  static int (*operation)(int);
  if (!operation) operation = (int (*)(int))dlsym(RTLD_NEXT, "close");
  if (!operation) { errno = ENOSYS; return -1; }
  return operation(fd);
}
#endif

static unsigned read_calls, write_calls;
static int enabled(const char *name) {
  const char *mode = getenv("THEA_IO_FAULT");
  return mode && strcmp(mode, name) == 0;
}
static ssize_t test_read(int fd, void *buffer, size_t size) {
  if (fd >= 3 && size) {
    ++read_calls;
    if (enabled("read_eintr") && read_calls % 2 == 1) { errno = EINTR; return -1; }
    if (enabled("read_eof")) return 0;
    if (enabled("read_error")) { errno = EIO; return -1; }
    if (enabled("read_short") || enabled("read_eintr")) { if (size > 3) size = 3; }
  }
  return actual_read(fd, buffer, size);
}
static ssize_t test_write(int fd, const void *buffer, size_t size) {
  if (fd >= 3 && size) {
    ++write_calls;
    if (enabled("write_eintr") && write_calls % 2 == 1) { errno = EINTR; return -1; }
    if (enabled("write_error") && write_calls > 1) { errno = ENOSPC; return -1; }
    if (enabled("write_zero")) return 0;
    if (enabled("write_short") || enabled("write_eintr") || enabled("write_error")) { if (size > 3) size = 3; }
  }
  return actual_write(fd, buffer, size);
}
static int test_close(int fd) {
  int result = actual_close(fd);
  if (fd >= 3 && enabled("close_error")) { errno = EIO; return -1; }
  return result;
}
#if defined(__APPLE__)
#define INTERPOSE(replacement, target) \
  __attribute__((used)) static struct { const void *new_function; const void *old_function; } \
  interpose_##target __attribute__((section("__DATA,__interpose"))) = { (const void *)replacement, (const void *)target }
INTERPOSE(test_read, read);
INTERPOSE(test_write, write);
INTERPOSE(test_close, close);
#else
ssize_t read(int fd, void *buffer, size_t size) { return test_read(fd, buffer, size); }
// glibc fortification can call this entry point instead of read.
// Keep its real bounds guard before applying the same transfer faults.
ssize_t __read_chk(int fd, void *buffer, size_t size, size_t buffer_size) {
  if (size > buffer_size) {
    static ssize_t (*operation)(int, void *, size_t, size_t);
    if (!operation) operation = (ssize_t (*)(int, void *, size_t, size_t))dlsym(RTLD_NEXT, "__read_chk");
    if (!operation) { errno = ENOSYS; return -1; }
    return operation(fd, buffer, size, buffer_size);
  }
  return test_read(fd, buffer, size);
}

ssize_t write(int fd, const void *buffer, size_t size) { return test_write(fd, buffer, size); }
int close(int fd) { return test_close(fd); }
#endif
