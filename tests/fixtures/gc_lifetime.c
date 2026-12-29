// Test-only observer: identify one deliberately distinctive managed allocation.
// The observer itself never exposes addresses to the language or roots a value.
#include <stdlib.h>
#include <unistd.h>
static void *watched;
static void *observe_malloc(size_t bytes) {
  void *value = malloc(bytes);
  if (bytes == 123457 * 8 + 8 + 16) watched = value;
  return value;
}
static void observe_free(void *value) {
  if (value && value == watched) {
    watched = NULL;
    (void)write(1, "reclaimed\n", 10);
  }
  free(value);
}
#define INTERPOSE(replacement, target) \
  __attribute__((used)) static struct { const void *new_function; const void *old_function; } \
  interpose_##target __attribute__((section("__DATA,__interpose"))) = { (const void *)replacement, (const void *)target }
INTERPOSE(observe_malloc, malloc);
INTERPOSE(observe_free, free);
