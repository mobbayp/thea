#ifndef THEA_FFI_HEADER_FIXTURE_H
#define THEA_FFI_HEADER_FIXTURE_H
#include <stdint.h>

typedef struct HeaderPair { int32_t code; double value; } HeaderPair;
typedef struct HeaderNested { HeaderPair pair; uint64_t token; float scale; } HeaderNested;
typedef struct HeaderLarge { double a, b, c, d, e; } HeaderLarge;
typedef struct __attribute__((packed)) HeaderPacked { uint8_t tag; double value; int16_t delta; } HeaderPacked;
typedef int64_t (*HeaderCallback)(int32_t code, double value);

HeaderPair header_pair_add(HeaderPair left, HeaderPair right);
HeaderNested header_nested_update(HeaderNested value, int64_t delta);
HeaderLarge header_large_scale(HeaderLarge value, double scale);
HeaderPacked header_packed_update(HeaderPacked value);
int64_t header_apply(HeaderCallback callback, int32_t code, double value);
int32_t header_scalar(int16_t value, uint8_t amount);
float header_float(float value);

#endif
