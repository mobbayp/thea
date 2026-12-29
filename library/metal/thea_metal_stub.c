// Portable C11 Metal runtime stub for non-Apple platforms (Windows, Linux) and
// cross-platform link testing of dual-import (`import metal` + `import cuda`) programs.
//
// Defines every `thea_metal_*` extern symbol exported by
// `library/metal/thea_metal_runtime.m` so portable dispatchers such as:
//   if metal.available() ... elif cuda.available() ...
// link cleanly on non-macOS hosts and report Metal unavailable at runtime.
#include <stddef.h>
#include <stdint.h>

static const char k_thea_metal_unavail_msg[] =
    "Metal is only available on Apple Silicon / macOS";

const char *thea_metal_last_error(void) {
    return k_thea_metal_unavail_msg;
}

int64_t thea_metal_last_error_len(void) {
    return (int64_t)(sizeof(k_thea_metal_unavail_msg) - 1u);
}

const char *thea_metal_str_data(void *s) {
    (void)s;
    return "";
}

int64_t thea_metal_str_len(void *s) {
    (void)s;
    return 0;
}

void thea_metal_str_free(void *s) {
    (void)s;
}

int32_t thea_metal_available(void) {
    return 0;
}

void *thea_metal_open(void) {
    return NULL;
}

int32_t thea_metal_begin_batch(void *dev_ptr) {
    (void)dev_ptr;
    return -1;
}

int32_t thea_metal_end_batch(void *dev_ptr) {
    (void)dev_ptr;
    return -1;
}

int32_t thea_metal_batch_depth(void *dev_ptr) {
    (void)dev_ptr;
    return 0;
}

void thea_metal_close(void *dev_ptr) {
    (void)dev_ptr;
}

void *thea_metal_device_name_buf(void *dev_ptr) {
    (void)dev_ptr;
    return NULL;
}

int64_t thea_metal_max_working_set(void *dev_ptr) {
    (void)dev_ptr;
    return 0;
}

int32_t thea_metal_has_unified_memory(void *dev_ptr) {
    (void)dev_ptr;
    return 0;
}

int64_t thea_metal_max_tg_mem(void *dev_ptr) {
    (void)dev_ptr;
    return 0;
}

double thea_metal_last_gpu_ms(void *dev_ptr) {
    (void)dev_ptr;
    return 0.0;
}

int32_t thea_metal_sync(void *dev_ptr) {
    (void)dev_ptr;
    return -1;
}

void *thea_metal_alloc(void *dev_ptr, int64_t nbytes) {
    (void)dev_ptr;
    (void)nbytes;
    return NULL;
}

void thea_metal_free(void *buf_ptr) {
    (void)buf_ptr;
}

void *thea_metal_buf_contents(void *buf_ptr) {
    (void)buf_ptr;
    return NULL;
}

int64_t thea_metal_buf_length(void *buf_ptr) {
    (void)buf_ptr;
    return 0;
}

int32_t thea_metal_buf_zero(void *buf_ptr) {
    (void)buf_ptr;
    return -1;
}

int32_t thea_metal_buf_copy(void *src_ptr, void *dst_ptr, int64_t nbytes) {
    (void)src_ptr;
    (void)dst_ptr;
    (void)nbytes;
    return -1;
}

int32_t thea_metal_write_f32_from_f64(void *buf_ptr, const double *src, int64_t count) {
    (void)buf_ptr;
    (void)src;
    (void)count;
    return -1;
}

void *thea_metal_read_f32_to_f64(void *buf_ptr, int64_t count) {
    (void)buf_ptr;
    (void)count;
    return NULL;
}

int32_t thea_metal_set_f32(void *buf_ptr, int64_t index, double val) {
    (void)buf_ptr;
    (void)index;
    (void)val;
    return -1;
}

double thea_metal_get_f32(void *buf_ptr, int64_t index) {
    (void)buf_ptr;
    (void)index;
    return 0.0;
}

int32_t thea_metal_set_u32(void *buf_ptr, int64_t index, int64_t val) {
    (void)buf_ptr;
    (void)index;
    (void)val;
    return -1;
}

int64_t thea_metal_get_u32(void *buf_ptr, int64_t index) {
    (void)buf_ptr;
    (void)index;
    return 0;
}

void *thea_metal_compile_msl(void *dev_ptr, const char *entry_name, const char *msl_src) {
    (void)dev_ptr;
    (void)entry_name;
    (void)msl_src;
    return NULL;
}

void thea_metal_free_kernel(void *kern_ptr) {
    (void)kern_ptr;
}

int64_t thea_metal_kernel_max_threads(void *kern_ptr) {
    (void)kern_ptr;
    return 0;
}

int64_t thea_metal_kernel_simd_width(void *kern_ptr) {
    (void)kern_ptr;
    return 0;
}

int32_t thea_metal_launch_1d(
    void *dev_ptr, void *kern_ptr,
    int64_t n, int64_t block_size, int64_t shared_bytes,
    const uint64_t *buf_handles, const int64_t *buf_elem_lens, int64_t buf_count,
    const int64_t *ints, int64_t int_count,
    const double *floats, int64_t float_count
) {
    (void)dev_ptr;
    (void)kern_ptr;
    (void)n;
    (void)block_size;
    (void)shared_bytes;
    (void)buf_handles;
    (void)buf_elem_lens;
    (void)buf_count;
    (void)ints;
    (void)int_count;
    (void)floats;
    (void)float_count;
    return -1;
}

int32_t thea_metal_launch_groups(
    void *dev_ptr, void *kern_ptr,
    int64_t gx, int64_t gy, int64_t gz,
    int64_t bx, int64_t by, int64_t bz,
    int64_t shared_bytes,
    const uint64_t *buf_handles, const int64_t *buf_elem_lens, int64_t buf_count,
    const int64_t *ints, int64_t int_count,
    const double *floats, int64_t float_count
) {
    (void)dev_ptr;
    (void)kern_ptr;
    (void)gx;
    (void)gy;
    (void)gz;
    (void)bx;
    (void)by;
    (void)bz;
    (void)shared_bytes;
    (void)buf_handles;
    (void)buf_elem_lens;
    (void)buf_count;
    (void)ints;
    (void)int_count;
    (void)floats;
    (void)float_count;
    return -1;
}

void *thea_metal_launch_1d_async(
    void *dev_ptr, void *kern_ptr,
    int64_t n, int64_t block_size, int64_t shared_bytes,
    const uint64_t *buf_handles, const int64_t *buf_elem_lens, int64_t buf_count,
    const int64_t *ints, int64_t int_count,
    const double *floats, int64_t float_count
) {
    (void)dev_ptr;
    (void)kern_ptr;
    (void)n;
    (void)block_size;
    (void)shared_bytes;
    (void)buf_handles;
    (void)buf_elem_lens;
    (void)buf_count;
    (void)ints;
    (void)int_count;
    (void)floats;
    (void)float_count;
    return NULL;
}

int32_t thea_metal_cmd_wait(void *cmd_ptr) {
    (void)cmd_ptr;
    return -1;
}

double thea_metal_cmd_elapsed_ms(void *cmd_ptr) {
    (void)cmd_ptr;
    return 0.0;
}

void thea_metal_cmd_free(void *cmd_ptr) {
    (void)cmd_ptr;
}

int64_t thea_metal_current_allocated_bytes(void *dev_ptr) {
    (void)dev_ptr;
    return 0;
}

int32_t thea_metal_mem_info(void *dev_ptr, int64_t *allocated_out, int64_t *recommended_max_out) {
    (void)dev_ptr;
    if (allocated_out) *allocated_out = 0;
    if (recommended_max_out) *recommended_max_out = 0;
    return -1;
}

int32_t thea_metal_vram_info(void *dev_ptr, int64_t *free_out, int64_t *total_out, int64_t *used_out) {
    (void)dev_ptr;
    if (free_out) *free_out = 0;
    if (total_out) *total_out = 0;
    if (used_out) *used_out = 0;
    return -1;
}

void *thea_metal_alloc_typed(void *dev_ptr, int64_t nbytes, int64_t elem_count) {
    (void)dev_ptr;
    (void)nbytes;
    (void)elem_count;
    return NULL;
}

void *thea_metal_alloc_f32_from_f64(void *dev_ptr, const double *src, int64_t count) {
    (void)dev_ptr;
    (void)src;
    (void)count;
    return NULL;
}

int32_t thea_metal_buf_copy_offset(void *src_ptr, int64_t src_off, void *dst_ptr, int64_t dst_off, int64_t nbytes) {
    (void)src_ptr;
    (void)src_off;
    (void)dst_ptr;
    (void)dst_off;
    (void)nbytes;
    return -1;
}

int32_t thea_metal_read_f32_checked(void *buf_ptr, int64_t index, double *out_val) {
    (void)buf_ptr;
    (void)index;
    if (out_val) *out_val = 0.0;
    return -1;
}

void *thea_metal_compile_msl_opts(void *dev_ptr, const char *entry_name, const char *msl_src, int32_t fast_math) {
    (void)dev_ptr;
    (void)entry_name;
    (void)msl_src;
    (void)fast_math;
    return NULL;
}

void *thea_metal_compile_msl_fast(void *dev_ptr, const char *entry_name, const char *msl_src) {
    (void)dev_ptr;
    (void)entry_name;
    (void)msl_src;
    return NULL;
}

int32_t thea_metal_dispatch_4b_4i_2f(
    void *dev_ptr, void *kern_ptr, int64_t counts_flags,
    int64_t gx, int64_t gy_gz, int64_t bx_by_bz, int64_t shared_bytes,
    uint64_t b0, uint64_t b1, uint64_t b2, uint64_t b3,
    int64_t i0, int64_t i1, int64_t i2, int64_t i3,
    double f0, double f1
) {
    (void)dev_ptr; (void)kern_ptr; (void)counts_flags;
    (void)gx; (void)gy_gz; (void)bx_by_bz; (void)shared_bytes;
    (void)b0; (void)b1; (void)b2; (void)b3;
    (void)i0; (void)i1; (void)i2; (void)i3;
    (void)f0; (void)f1;
    return -1;
}

int32_t thea_metal_dispatch_6b_4i_2f(
    void *dev_ptr, void *kern_ptr, int64_t counts_flags,
    int64_t gx, int64_t gy_gz, int64_t bx_by_bz, int64_t shared_bytes,
    uint64_t b0, uint64_t b1, uint64_t b2, uint64_t b3, uint64_t b4, uint64_t b5,
    int64_t i0, int64_t i1, int64_t i2, int64_t i3,
    double f0, double f1
) {
    (void)dev_ptr; (void)kern_ptr; (void)counts_flags;
    (void)gx; (void)gy_gz; (void)bx_by_bz; (void)shared_bytes;
    (void)b0; (void)b1; (void)b2; (void)b3; (void)b4; (void)b5;
    (void)i0; (void)i1; (void)i2; (void)i3;
    (void)f0; (void)f1;
    return -1;
}

int32_t thea_metal_dispatch_8b_4i_2f(
    void *dev_ptr, void *kern_ptr, int64_t counts_flags,
    int64_t gx, int64_t gy_gz, int64_t bx_by_bz, int64_t shared_bytes,
    uint64_t b0, uint64_t b1, uint64_t b2, uint64_t b3, uint64_t b4, uint64_t b5, uint64_t b6, uint64_t b7,
    int64_t i0, int64_t i1, int64_t i2, int64_t i3,
    double f0, double f1
) {
    (void)dev_ptr; (void)kern_ptr; (void)counts_flags;
    (void)gx; (void)gy_gz; (void)bx_by_bz; (void)shared_bytes;
    (void)b0; (void)b1; (void)b2; (void)b3; (void)b4; (void)b5; (void)b6; (void)b7;
    (void)i0; (void)i1; (void)i2; (void)i3;
    (void)f0; (void)f1;
    return -1;
}

int32_t thea_metal_dispatch_9b_4i_2f(
    void *dev_ptr, void *kern_ptr, int64_t counts_flags,
    int64_t gx, int64_t gy_gz, int64_t bx_by_bz, int64_t shared_bytes,
    uint64_t b0, uint64_t b1, uint64_t b2, uint64_t b3, uint64_t b4, uint64_t b5, uint64_t b6, uint64_t b7, uint64_t b8,
    int64_t i0, int64_t i1, int64_t i2, int64_t i3,
    double f0, double f1
) {
    (void)dev_ptr; (void)kern_ptr; (void)counts_flags;
    (void)gx; (void)gy_gz; (void)bx_by_bz; (void)shared_bytes;
    (void)b0; (void)b1; (void)b2; (void)b3; (void)b4; (void)b5; (void)b6; (void)b7; (void)b8;
    (void)i0; (void)i1; (void)i2; (void)i3;
    (void)f0; (void)f1;
    return -1;
}

int32_t thea_metal_dispatch_msl_4b_4i_2f(
    void *dev_ptr, const char *entry_name, const char *msl_src, int64_t counts_flags,
    int64_t gx, int64_t gy_gz, int64_t bx_by_bz, int64_t shared_bytes,
    uint64_t b0, uint64_t b1, uint64_t b2, uint64_t b3,
    int64_t i0, int64_t i1, int64_t i2, int64_t i3,
    double f0, double f1
) {
    (void)dev_ptr; (void)entry_name; (void)msl_src; (void)counts_flags;
    (void)gx; (void)gy_gz; (void)bx_by_bz; (void)shared_bytes;
    (void)b0; (void)b1; (void)b2; (void)b3;
    (void)i0; (void)i1; (void)i2; (void)i3;
    (void)f0; (void)f1;
    return -1;
}
