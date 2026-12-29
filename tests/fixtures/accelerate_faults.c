// Test-only macOS interposition. Production objects never contain this shim.
#include <dlfcn.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static int mode(const char *name) {
  const char *value = getenv("THEA_ACCELERATE_TEST");
  return value && strcmp(value, name) == 0;
}

static void inspect_dgemm(int order, int transa, int transb, int m, int n, int k,
                          double alpha, const double *a, int lda,
                          const double *b, int ldb, double beta, double *c, int ldc) {
  if (order != 101 || transa != 111 || transb != 111 || m != 2 || n != 2 || k != 3 ||
      alpha != 1.0 || beta != 0.0 || lda != 3 || ldb != 2 || ldc != 2 ||
      !a || !b || !c || c == a || c == b ||
      a[0] != 1.0 || a[5] != 6.0 || b[0] != 7.0 || b[5] != 12.0)
    _exit(89);
  for (int i = 0; i < 4; ++i) c[i] = 1337.0 + i;
}

static void *test_dlopen(const char *path, int flags) {
  if (strcmp(path, "/System/Library/Frameworks/Accelerate.framework/Accelerate") == 0) {
    if (mode("missing_library")) return NULL;
    if (flags != (RTLD_LAZY | RTLD_LOCAL)) _exit(88);
  }
  return dlopen(path, flags);
}

static void *test_dlsym(void *handle, const char *name) {
  if (strcmp(name, "cblas_dgemm") == 0) {
    if (mode("missing_symbol")) return NULL;
    if (mode("inspect_abi")) return (void *)inspect_dgemm;
  }
  return dlsym(handle, name);
}

#define INTERPOSE(replacement, target) \
  __attribute__((used)) static struct { const void *new_function; const void *old_function; } \
  interpose_##target __attribute__((section("__DATA,__interpose"))) = { (const void *)replacement, (const void *)target }
INTERPOSE(test_dlopen, dlopen);
INTERPOSE(test_dlsym, dlsym);
