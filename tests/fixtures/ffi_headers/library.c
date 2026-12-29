#include "library.h"
HeaderPair header_pair_add(HeaderPair left, HeaderPair right) {
    return (HeaderPair){left.code + right.code, left.value + right.value};
}
HeaderNested header_nested_update(HeaderNested value, int64_t delta) {
    value.pair.code += (int32_t)delta;
    value.pair.value *= 2;
    value.token += 7;
    value.scale += 0.5f;
    return value;
}
HeaderLarge header_large_scale(HeaderLarge value, double scale) {
    return (HeaderLarge){value.a * scale, value.b * scale, value.c * scale,
                         value.d * scale, value.e * scale};
}
HeaderPacked header_packed_update(HeaderPacked value) {
    value.tag += 1;
    value.value += 0.25;
    value.delta -= 3;
    return value;
}
int64_t header_apply(HeaderCallback callback, int32_t code, double value) {
    return callback(code, value) + callback(code + 1, value + 0.5);
}
int32_t header_scalar(int16_t value, uint8_t amount) { return value + amount; }
float header_float(float value) { return value * 0.5f; }
