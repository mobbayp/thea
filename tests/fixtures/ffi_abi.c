/* Independent C callees for Thea's explicit, synchronous C ABI gate. */
#include <math.h>
#include <stdint.h>
#include <stdarg.h>
#include <stdlib.h>
#include <string.h>

static int32_t live_allocations;
static int64_t evaluation_order;

int64_t ffi_test_i64_echo(int64_t value) { return value; }
int32_t ffi_test_i32_echo(int32_t value) { return value; }
int32_t ffi_test_i32_min(void) { return INT32_MIN; }
uint64_t ffi_test_u64_echo(uint64_t value) { return value; }
uint64_t ffi_test_u32_widen(uint32_t value) { return value; }
int64_t ffi_test_i32_widen(int32_t value) { return value; }
double ffi_test_f64_echo(double value) { return value; }
double ffi_test_negative_zero(void) { return -0.0; }
double ffi_test_nan(void) { return NAN; }
int32_t ffi_test_is_negative_zero(double value) { return value == 0.0 && signbit(value) ? 1 : 0; }
int32_t ffi_test_is_nan(double value) { return isnan(value) ? 1 : 0; }

int64_t ffi_test_i64_8(int64_t a, int64_t b, int64_t c, int64_t d,
                       int64_t e, int64_t f, int64_t g, int64_t h) {
    return a + 2*b + 3*c + 4*d + 5*e + 6*f + 7*g + 8*h;
}

double ffi_test_f64_10(double a, double b, double c, double d, double e,
                        double f, double g, double h, double i, double j) {
    return a + 2*b + 3*c + 4*d + 5*e + 6*f + 7*g + 8*h + 9*i + 10*j;
}
int64_t ffi_test_i64_24(int64_t a0,int64_t a1,int64_t a2,int64_t a3,
    int64_t a4,int64_t a5,int64_t a6,int64_t a7,int64_t a8,int64_t a9,
    int64_t a10,int64_t a11,int64_t a12,int64_t a13,int64_t a14,int64_t a15,
    int64_t a16,int64_t a17,int64_t a18,int64_t a19,int64_t a20,int64_t a21,
    int64_t a22,int64_t a23) {
    int64_t values[24] = {a0,a1,a2,a3,a4,a5,a6,a7,a8,a9,a10,a11,
                         a12,a13,a14,a15,a16,a17,a18,a19,a20,a21,a22,a23};
    int64_t result = 0;
    for (int64_t index = 0; index < 24; ++index) result += (index+1)*values[index];
    return result;
}
double ffi_test_f64_24(double a0,double a1,double a2,double a3,
    double a4,double a5,double a6,double a7,double a8,double a9,
    double a10,double a11,double a12,double a13,double a14,double a15,
    double a16,double a17,double a18,double a19,double a20,double a21,
    double a22,double a23) {
    double values[24] = {a0,a1,a2,a3,a4,a5,a6,a7,a8,a9,a10,a11,
                        a12,a13,a14,a15,a16,a17,a18,a19,a20,a21,a22,a23};
    double result = 0.0;
    for (int index = 0; index < 24; ++index) result += (index+1)*values[index];
    return result;
}
double ffi_test_float_first(double d0,double d1,double d2,double d3,double d4,
    double d5,double d6,double d7,double d8,double d9,
    int64_t a0,int64_t a1,int64_t a2,int64_t a3,int64_t a4,int64_t a5) {
    return d0+2*d1+3*d2+4*d3+5*d4+6*d5+7*d6+8*d7+9*d8+10*d9
           +11*a0+12*a1+13*a2+14*a3+15*a4+16*a5;
}

/* Both independent register banks overflow. Stack arguments must retain
 * source order even when one bank still has registers and the other does not. */
double ffi_test_mixed_24(
    int64_t a0, double d0, int32_t a1, double d1,
    uint64_t a2, double d2, uint32_t a3, double d3,
    int64_t a4, double d4, int32_t a5, double d5,
    uint64_t a6, double d6, uint32_t a7, double d7,
    int64_t a8, double d8, int32_t a9, double d9,
    uint64_t a10, double d10, uint32_t a11, double d11) {
    double result = 0.0;
    result += (double)a0; result += 2*d0;
    result += 3*(double)a1; result += 4*d1;
    result += 5*(double)a2; result += 6*d2;
    result += 7*(double)a3; result += 8*d3;
    result += 9*(double)a4; result += 10*d4;
    result += 11*(double)a5; result += 12*d5;
    result += 13*(double)a6; result += 14*d6;
    result += 15*(double)a7; result += 16*d7;
    result += 17*(double)a8; result += 18*d8;
    result += 19*(double)a9; result += 20*d9;
    result += 21*(double)a10; result += 22*d10;
    result += 23*(double)a11; result += 24*d11;
    return result;
}

/* GCC emits this leaf without a frame; confirm with objdump in the gate.
 * SysV x86-64 requires RSP % 16 == 8 after the return address is pushed. */
uint64_t ffi_test_stack_alignment(void) {
#if defined(__x86_64__) && defined(__GNUC__)
    uintptr_t stack;
    __asm__ volatile ("mov %%rsp, %0" : "=r"(stack));
    return stack & 15;
#else
    return 8;
#endif
}

void ffi_test_order_reset(void) { evaluation_order = 0; }
int64_t ffi_test_mark(int64_t value) {
    evaluation_order = evaluation_order * 10 + value;
    return value;
}
int64_t ffi_test_order(void) { return evaluation_order; }

uint64_t ffi_test_string_length(const char *text) { return (uint64_t)strlen(text); }
uint64_t ffi_test_string_pair(const char *left, const char *right) {
    return (uint64_t)strlen(left) * 1000 + (uint64_t)strlen(right);
}
double ffi_test_string_f64(const char *text, double bias) {
    return (double)strlen(text) * 0.25 + bias;
}
int32_t ffi_test_string_terminated(const char *text, uint64_t length) {
    return text[length] == '\0' ? 1 : 0;
}
uint64_t ffi_test_bytes_hash(const uint8_t *bytes, uint64_t length) {
    uint64_t result = UINT64_C(1469598103934665603);
    for (uint64_t index = 0; index < length; ++index)
        result = (result ^ bytes[index]) * UINT64_C(1099511628211);
    return result;
}
double ffi_test_f64_sum(const double *values, uint64_t length) {
    double result = 0.0;
    for (uint64_t index = 0; index < length; ++index)
        result += values[index] * (double)(index + 1);
    return result;
}
double ffi_test_dual_borrow(const uint8_t *bytes, const double *values, uint64_t length) {
    double result = 0.0;
    for (uint64_t index = 0; index < length; ++index)
        result += ((double)bytes[index] + values[index]) * (double)(index + 1);
    return result;
}
uint64_t ffi_test_borrow_stack(int64_t a, int64_t b, int64_t c, int64_t d,
    int64_t e, int64_t f, const char *text, const uint8_t *bytes,
    const double *values, uint64_t length) {
    uint64_t result = (uint64_t)(a+b+c+d+e+f) + (uint64_t)strlen(text) * 100000;
    if (length != 0) result += (uint64_t)bytes[0] * 100 + (uint64_t)(values[0] * 2.0);
    return result;
}

void *ffi_test_null(void) { return NULL; }
void *ffi_test_pointer_identity(void *value) { return value; }
int32_t ffi_test_is_null(void *value) { return value == NULL ? 1 : 0; }
void *ffi_test_allocate(uint64_t bytes) {
    void *pointer = malloc((size_t)bytes);
    if (pointer != NULL) ++live_allocations;
    return pointer;
}
void ffi_test_store(void *pointer, uint64_t value) {
    if (pointer != NULL) memcpy(pointer, &value, sizeof(value));
}
uint64_t ffi_test_load(const void *pointer) {
    uint64_t value = 0;
    if (pointer != NULL) memcpy(&value, pointer, sizeof(value));
    return value;
}
void ffi_test_release(void *pointer) {
    if (pointer != NULL) { --live_allocations; free(pointer); }
}
int32_t ffi_test_live_allocations(void) { return live_allocations; }

static unsigned char binary_data[9] = {0,65,255,0,90,128,1,127,0};
_Alignas(8) static unsigned char pointer_cell[9];
void *ffi_test_binary_data(void) { return binary_data; }
void *ffi_test_pointer_cell(void) {
    void *pointer = binary_data;
    memcpy(pointer_cell + 1, &pointer, sizeof(pointer));
    return pointer_cell + 1;
}
void *ffi_test_highbits_cell(void) {
    uint64_t value = UINT64_MAX;
    memcpy(pointer_cell + 1, &value, sizeof(value));
    return pointer_cell + 1;
}
void ffi_test_store_pointer(void *cell, void *pointer) { memcpy(cell, &pointer, sizeof(pointer)); }
void ffi_test_mutate_binary(uint64_t index, uint32_t value) {
    if (index < sizeof(binary_data)) binary_data[index] = (unsigned char)value;
}
uint64_t ffi_test_raw_hash(const char *data, uint64_t length) {
    return ffi_test_bytes_hash((const uint8_t *)data, length);
}
uint64_t ffi_test_raw_endpoints(const char *data, uint64_t length) {
    if (length == 0) return 0;
    return length + (uint64_t)(unsigned char)data[0] * 256 + (unsigned char)data[length - 1];
}

int32_t ffi_test_va_kinds(int32_t mode, ...) {
    if (mode == 0) return 1;
    va_list args; va_start(args, mode);
    int64_t i = va_arg(args, int64_t);
    int I = va_arg(args, int);
    uint64_t u = va_arg(args, uint64_t);
    unsigned int U = va_arg(args, unsigned int);
    double d = va_arg(args, double);
    const char *s = va_arg(args, const char *);
    const uint8_t *b = va_arg(args, const uint8_t *);
    const double *f = va_arg(args, const double *);
    void *p = va_arg(args, void *);
    va_end(args);
    return i == -99999999 && I == -42 && u == UINT64_C(18446744073709551600)
        && U == UINT32_MAX && d == 1.25 && strcmp(s, "abc") == 0
        && b[0] == 1 && b[1] == 0 && b[2] == 255
        && f[0] == 1.5 && f[1] == -2.0 && p == binary_data;
}
int32_t ffi_test_va_i32(int32_t count, ...) {
    va_list args; va_start(args, count); int32_t result = 0;
    for (int32_t index = 0; index < count; ++index) result += va_arg(args, int);
    va_end(args); return result;
}
int64_t ffi_test_va_i64(int32_t count, ...) {
    va_list args; va_start(args, count); int64_t result = 0;
    for (int32_t index = 0; index < count; ++index) result += (index + 1) * va_arg(args, int64_t);
    va_end(args); return result;
}
uint64_t ffi_test_va_u64(uint64_t first, ...) {
    va_list args; va_start(args, first); uint64_t result = first ^ va_arg(args, uint64_t);
    va_end(args); return result;
}
double ffi_test_va_f64(double first, ...) {
    va_list args; va_start(args, first); double result = first;
    for (int index = 2; index <= 24; ++index) result += index * va_arg(args, double);
    va_end(args); return result;
}
double ffi_test_va_mixed(int32_t count, ...) {
    va_list args; va_start(args, count); double result = 0.0;
    for (int32_t index = 0; index < count; ++index) {
        double value = index % 2 == 0 ? (double)va_arg(args, int64_t) : va_arg(args, double);
        result += (index + 1) * value;
    }
    va_end(args); return result;
}
double ffi_test_va_float_first(int32_t count, ...) {
    va_list args; va_start(args, count); double result = 0.0;
    for (int32_t index = 0; index < count; ++index) {
        double value = index < 10 ? va_arg(args, double) : (double)va_arg(args, int64_t);
        result += (index + 1) * value;
    }
    va_end(args); return result;
}
void ffi_test_va_void(int32_t first, ...) {
    va_list args; va_start(args, first); evaluation_order = first + va_arg(args, int);
    va_end(args);
}
void *ffi_test_va_ptr(const char *label, ...) {
    va_list args; va_start(args, label); void *pointer = va_arg(args, void *);
    va_end(args); return pointer;
}
double ffi_test_va_string(const char *label, ...) {
    va_list args; va_start(args, label); double result = va_arg(args, double) + strlen(label) * 0.25;
    va_end(args); return result;
}
uint64_t ffi_test_va_raw(const char *data, ...) {
    va_list args; va_start(args, data); uint64_t length = va_arg(args, uint64_t);
    va_end(args); return ffi_test_raw_hash(data, length);
}
uint64_t ffi_test_va_raw_tail(int32_t marker, ...) {
    (void)marker; va_list args; va_start(args, marker);
    const char *data = va_arg(args, const char *); uint64_t length = va_arg(args, uint64_t);
    va_end(args); return ffi_test_raw_hash(data, length);
}
#if defined(__x86_64__) && defined(__GNUC__) && defined(__ELF__)
/* Read incoming SysV AMD64 varargs %al before any C prologue (e.g.
 * -fstack-protector-strong) can clobber %rax. */
__asm__(
    ".text\n"
    ".globl ffi_test_va_al\n"
    ".type ffi_test_va_al, @function\n"
    "ffi_test_va_al:\n"
#ifdef __CET__
    "  endbr64\n"
#endif
    "  movzbl %al, %eax\n"
    "  ret\n"
    ".size ffi_test_va_al, .-ffi_test_va_al\n"
    ".globl ffi_test_va_al_fixed\n"
    ".type ffi_test_va_al_fixed, @function\n"
    "ffi_test_va_al_fixed:\n"
#ifdef __CET__
    "  endbr64\n"
#endif
    "  movzbl %al, %eax\n"
    "  ret\n"
    ".size ffi_test_va_al_fixed, .-ffi_test_va_al_fixed\n"
);
#else
uint64_t ffi_test_va_al(int32_t marker, ...) {
    (void)marker;
#if defined(__x86_64__) && defined(__GNUC__)
    unsigned char count;
    __asm__ volatile ("movb %%al, %0" : "=r"(count));
    return count;
#else
    return 0;
#endif
}
uint64_t ffi_test_va_al_fixed(double first, int32_t marker, ...) {
    (void)first; (void)marker;
#if defined(__x86_64__) && defined(__GNUC__)
    unsigned char count;
    __asm__ volatile ("movb %%al, %0" : "=r"(count));
    return count;
#else
    return 0;
#endif
}
#endif

#ifdef FFI_CLOBBER_FREE
/* A conforming free may destroy caller-saved SIMD registers. Force that case
 * so CString cleanup must preserve the preceding foreign Float result. */
void __real_free(void *pointer);
void __wrap_free(void *pointer) {
    __real_free(pointer);
#if defined(__x86_64__) && defined(__GNUC__)
    __asm__ volatile ("xor %%eax, %%eax; pxor %%xmm0, %%xmm0" ::: "rax", "xmm0");
#endif
}
#endif
