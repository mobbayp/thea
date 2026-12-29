#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

int thea_metal_map_bytes(const uint8_t *, size_t, const uint8_t *, size_t, uint8_t *);

static uint8_t *read_bytes(const char *path, size_t *size) {
  FILE *file = fopen(path, "rb");
  if (!file || fseek(file, 0, SEEK_END) || ftell(file) < 0) exit(2);
  *size = (size_t)ftell(file);
  rewind(file);
  uint8_t *bytes = malloc(*size);
  if (!bytes || fread(bytes, 1, *size, file) != *size || fclose(file)) exit(2);
  return bytes;
}

int main(int argc, char **argv) {
  if (argc != 2) return 2;
  size_t size;
  uint8_t *library = read_bytes(argv[1], &size);
  const size_t lengths[] = {0, 1, 255, 256, 257, 4097};
  for (unsigned repetition = 0; repetition < 3; ++repetition) {
    for (unsigned test = 0; test < sizeof(lengths) / sizeof(lengths[0]); ++test) {
      size_t count = lengths[test];
      uint8_t *source = malloc(count + 64), *result = malloc(count + 64);
      if (!source || !result) return 2;
      memset(source, 0xa5, count + 64);
      memset(result, 0xa5, count + 64);
      for (size_t i = 0; i < count; ++i) source[i + 32] = (uint8_t)i;
      if (thea_metal_map_bytes(library, size, source + 32, count, result + 32)) return 3;
      for (size_t i = 0; i < count; ++i) {
        if (result[i + 32] != (uint8_t)(source[i + 32] ^ 255)) return 4;
        if (source[i + 32] != (uint8_t)i) return 5;
      }
      for (size_t i = 0; i < 32; ++i)
        if (source[i] != 0xa5 || result[i] != 0xa5 ||
            source[count + 32 + i] != 0xa5 || result[count + 32 + i] != 0xa5) return 6;
      free(source);
      free(result);
    }
  }
  uint8_t byte = 0;
  if (thea_metal_map_bytes(NULL, 0, NULL, 0, NULL)) return 7;
  if (!thea_metal_map_bytes(library, size, &byte, (size_t)UINT32_MAX + 1, &byte)) return 8;
  if (!thea_metal_map_bytes(library, size, NULL, 1, &byte)) return 9;
  if (!thea_metal_map_bytes((const uint8_t *)"bad", 3, &byte, 1, &byte)) return 10;
  free(library);
  puts("Metal SDK adapter: guarded buffers and repeated cleanup pass");
  return 0;
}
