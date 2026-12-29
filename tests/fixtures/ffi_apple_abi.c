/* Apple-specific scalar stack layouts; independent Clang-compiled callees. */
#include <stdint.h>
#include <stdarg.h>

int64_t ffi_apple_packed_i32(int32_t a0, int32_t a1, int32_t a2,
    int32_t a3, int32_t a4, int32_t a5, int32_t a6, int32_t a7,
    int32_t a8, int32_t a9, int32_t a10, uint32_t a11, uint64_t a12) {
    return a0 + 2LL*a1 + 3LL*a2 + 4LL*a3 + 5LL*a4 + 6LL*a5
        + 7LL*a6 + 8LL*a7 + 9LL*a8 + 10LL*a9 + 11LL*a10
        + 12LL*a11 + 13LL*(int64_t)a12;
}
double ffi_apple_va_packed(int32_t a0, int32_t a1, int32_t a2,
    int32_t a3, int32_t a4, int32_t a5, int32_t a6, int32_t a7,
    int32_t a8, ...) {
    va_list args;
    va_start(args, a8);
    int32_t integer = va_arg(args, int32_t);
    double real = va_arg(args, double);
    va_end(args);
    return a0+2.0*a1+3.0*a2+4.0*a3+5.0*a4+6.0*a5+7.0*a6+8.0*a7+9.0*a8
        + 10.0*integer + 11.0*real;
}
double ffi_apple_va_fixed_float(double a0, double a1, double a2,
    double a3, double a4, double a5, double a6, double a7, double a8, ...) {
    va_list args;
    va_start(args, a8);
    int64_t integer = va_arg(args, int64_t);
    double real = va_arg(args, double);
    va_end(args);
    return a0+2*a1+3*a2+4*a3+5*a4+6*a5+7*a6+8*a7+9*a8
        + 10*(double)integer + 11*real;
}
uint64_t ffi_apple_stack_alignment(void) {
#if defined(__aarch64__) || defined(__arm64__)
    uintptr_t stack;
    __asm__ volatile("mov %0, sp" : "=r"(stack));
    return stack & 15;
#else
    return 0;
#endif
}
uint64_t ffi_apple_va_alignment(int32_t marker, ...) {
    (void)marker;
    return ffi_apple_stack_alignment();
}
