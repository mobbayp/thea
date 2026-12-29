// Auditable reference assembly for the machine words embedded by runtime.thea.
// This file is not part of the build; Thea emits the instructions directly.

.text
.p2align 2
.globl _thea_array_from_list
_thea_array_from_list:
  stp x29, x30, [sp, #-64]!
  mov x29, sp
  stp x19, x20, [sp, #16]
  stp x21, x22, [sp, #32]
  str x23, [sp, #48]
  mov x19, x0
  ldr x20, [x19]
  add x0, x20, #1
  lsl x0, x0, #3
  bl _thea_managed_allocate
  mov x21, x0
  str x20, [x21]
  add x23, x21, #8
  mov x22, #0
Larray_copy_loop:
  cmp x22, x20
  b.ge Larray_copy_done
  mov x0, x22
  mov x1, x19
  bl _thea_index_list
  str x0, [x23, x22, lsl #3]
  add x22, x22, #1
  b Larray_copy_loop
Larray_copy_done:
  mov x0, x21
  ldr x23, [sp, #48]
  ldp x21, x22, [sp, #32]
  ldp x19, x20, [sp, #16]
  ldp x29, x30, [sp], #64
  ret

.p2align 2
.globl _thea_index_array
_thea_index_array:
  stp x29, x30, [sp, #-16]!
  mov x29, sp
  ldr x2, [x1]
  cmp x0, #0
  b.ge Larray_index_nonnegative
  add x0, x0, x2
Larray_index_nonnegative:
  cmp x0, #0
  b.lt Larray_index_failure
  cmp x0, x2
  b.ge Larray_index_failure
  add x1, x1, #8
  ldr x0, [x1, x0, lsl #3]
  ldp x29, x30, [sp], #16
  ret
Larray_index_failure:
  mov x0, #1
  bl _exit
  mov x0, #0
  ldp x29, x30, [sp], #16
  ret

.p2align 2
.globl _thea_array_filled
_thea_array_filled:
  stp x29, x30, [sp, #-48]!
  mov x29, sp
  stp x19, x20, [sp, #16]
  str x21, [sp, #32]
  tbnz x0, #63, Lfilled_failure
  lsr x2, x0, #61
  cbnz x2, Lfilled_failure
  mov x19, x0
  mov x20, x1
  add x0, x19, #1
  lsl x0, x0, #3
  bl _thea_managed_allocate
  mov x21, x0
  str x19, [x21]
  add x3, x21, #8
  mov x2, #0
Lfilled_loop:
  cmp x2, x19
  b.ge Lfilled_done
  str x20, [x3, x2, lsl #3]
  add x2, x2, #1
  b Lfilled_loop
Lfilled_done:
  mov x0, x21
  ldr x21, [sp, #32]
  ldp x19, x20, [sp, #16]
  ldp x29, x30, [sp], #48
  ret
Lfilled_failure:
  mov x0, #1
  bl _exit
  mov x0, #0
  ldr x21, [sp, #32]
  ldp x19, x20, [sp, #16]
  ldp x29, x30, [sp], #48
  ret

.p2align 2
.globl _thea_array_set
_thea_array_set:
  stp x29, x30, [sp, #-16]!
  mov x29, sp
  ldr x3, [x0]
  cmp x1, #0
  b.ge Lset_nonnegative
  add x1, x1, x3
Lset_nonnegative:
  cmp x1, #0
  b.lt Lset_failure
  cmp x1, x3
  b.ge Lset_failure
  add x4, x0, #8
  str x2, [x4, x1, lsl #3]
  ldp x29, x30, [sp], #16
  ret
Lset_failure:
  mov x0, #1
  bl _exit
  mov x0, #0
  ldp x29, x30, [sp], #16
  ret

.p2align 2
.globl _thea_array_matmul
_thea_array_matmul:
  stp x29, x30, [sp, #-64]!
  mov x29, sp
  stp x19, x20, [sp, #16]
  stp x21, x22, [sp, #32]
  str x23, [sp, #48]
  mov x19, x0
  mov x20, x1
  mov x21, x2
  mov x22, x3
  mov x23, x4
  tbnz x20, #63, Lmatmul_failure
  tbnz x21, #63, Lmatmul_failure
  tbnz x23, #63, Lmatmul_failure
  mul x5, x20, x21
  umulh x6, x20, x21
  cbnz x6, Lmatmul_failure
  ldr x6, [x19]
  cmp x6, x5
  b.ne Lmatmul_failure
  mul x5, x21, x23
  umulh x6, x21, x23
  cbnz x6, Lmatmul_failure
  ldr x6, [x22]
  cmp x6, x5
  b.ne Lmatmul_failure
  mul x5, x20, x23
  umulh x6, x20, x23
  cbnz x6, Lmatmul_failure
  lsr x6, x5, #61
  cbnz x6, Lmatmul_failure
  add x0, x5, #1
  lsl x0, x0, #3
  bl _thea_managed_allocate
  mov x5, x0
  mul x4, x20, x23
  str x4, [x5]
  add x9, x19, #8
  add x10, x22, #8
  add x11, x5, #8
  // Large aligned matrices use 64-wide K panels. This changes loop order from
  // row/column/K to K-panel/row/column/K so the right panel is reused from
  // cache across row tiles. Small or ragged matrices retain the lean path.
  cmp x21, #64
  b.le Lmatmul_row_start
  and x8, x20, #3
  cbnz x8, Lmatmul_row_start
  and x8, x23, #7
  cbnz x8, Lmatmul_row_start
  mov x0, #0
Lmatmul_k_block:
  cmp x0, x21
  b.ge Lmatmul_done
  add x1, x0, #64
  cmp x1, x21
  csel x1, x1, x21, le
  mov x6, #0
Lmatmul_k_block_row:
  cmp x6, x20
  b.ge Lmatmul_k_block_next
  mov x7, #0
Lmatmul_k_block_column:
  cmp x7, x23
  b.ge Lmatmul_k_block_next_rows
  mul x16, x6, x23
  add x16, x11, x16, lsl #3
  add x16, x16, x7, lsl #3
  cbnz x0, Lmatmul_k_block_load
  eor v0.16b, v0.16b, v0.16b
  eor v1.16b, v1.16b, v1.16b
  eor v2.16b, v2.16b, v2.16b
  eor v3.16b, v3.16b, v3.16b
  eor v4.16b, v4.16b, v4.16b
  eor v5.16b, v5.16b, v5.16b
  eor v6.16b, v6.16b, v6.16b
  eor v7.16b, v7.16b, v7.16b
  eor v16.16b, v16.16b, v16.16b
  eor v17.16b, v17.16b, v17.16b
  eor v18.16b, v18.16b, v18.16b
  eor v19.16b, v19.16b, v19.16b
  eor v20.16b, v20.16b, v20.16b
  eor v21.16b, v21.16b, v21.16b
  eor v22.16b, v22.16b, v22.16b
  eor v23.16b, v23.16b, v23.16b
  b Lmatmul_k_block_ready
Lmatmul_k_block_load:
  ldr q0, [x16]
  ldr q1, [x16, #16]
  ldr q2, [x16, #32]
  ldr q3, [x16, #48]
  add x17, x16, x23, lsl #3
  ldr q4, [x17]
  ldr q5, [x17, #16]
  ldr q6, [x17, #32]
  ldr q7, [x17, #48]
  add x17, x17, x23, lsl #3
  ldr q16, [x17]
  ldr q17, [x17, #16]
  ldr q18, [x17, #32]
  ldr q19, [x17, #48]
  add x17, x17, x23, lsl #3
  ldr q20, [x17]
  ldr q21, [x17, #16]
  ldr q22, [x17, #32]
  ldr q23, [x17, #48]
Lmatmul_k_block_ready:
  mul x12, x6, x21
  add x12, x9, x12, lsl #3
  add x12, x12, x0, lsl #3
  add x13, x12, x21, lsl #3
  add x14, x13, x21, lsl #3
  add x15, x14, x21, lsl #3
  mul x17, x0, x23
  add x17, x10, x17, lsl #3
  add x17, x17, x7, lsl #3
  sub x8, x1, x0
Lmatmul_k_block_inner:
  cbz x8, Lmatmul_k_block_store
  ldr d24, [x12], #8
  ldr d25, [x13], #8
  ldr d26, [x14], #8
  ldr d27, [x15], #8
  ldr q28, [x17]
  ldr q29, [x17, #16]
  ldr q30, [x17, #32]
  ldr q31, [x17, #48]
  fmla v0.2d, v28.2d, v24.d[0]
  fmla v1.2d, v29.2d, v24.d[0]
  fmla v2.2d, v30.2d, v24.d[0]
  fmla v3.2d, v31.2d, v24.d[0]
  fmla v4.2d, v28.2d, v25.d[0]
  fmla v5.2d, v29.2d, v25.d[0]
  fmla v6.2d, v30.2d, v25.d[0]
  fmla v7.2d, v31.2d, v25.d[0]
  fmla v16.2d, v28.2d, v26.d[0]
  fmla v17.2d, v29.2d, v26.d[0]
  fmla v18.2d, v30.2d, v26.d[0]
  fmla v19.2d, v31.2d, v26.d[0]
  fmla v20.2d, v28.2d, v27.d[0]
  fmla v21.2d, v29.2d, v27.d[0]
  fmla v22.2d, v30.2d, v27.d[0]
  fmla v23.2d, v31.2d, v27.d[0]
  add x17, x17, x23, lsl #3
  sub x8, x8, #1
  b Lmatmul_k_block_inner
Lmatmul_k_block_store:
  str q0, [x16]
  str q1, [x16, #16]
  str q2, [x16, #32]
  str q3, [x16, #48]
  add x17, x16, x23, lsl #3
  str q4, [x17]
  str q5, [x17, #16]
  str q6, [x17, #32]
  str q7, [x17, #48]
  add x17, x17, x23, lsl #3
  str q16, [x17]
  str q17, [x17, #16]
  str q18, [x17, #32]
  str q19, [x17, #48]
  add x17, x17, x23, lsl #3
  str q20, [x17]
  str q21, [x17, #16]
  str q22, [x17, #32]
  str q23, [x17, #48]
  add x7, x7, #8
  b Lmatmul_k_block_column
Lmatmul_k_block_next_rows:
  add x6, x6, #4
  b Lmatmul_k_block_row
Lmatmul_k_block_next:
  mov x0, x1
  b Lmatmul_k_block
Lmatmul_row_start:
  mov x6, #0
Lmatmul_row:
  cmp x6, x20
  b.ge Lmatmul_done
  add x8, x6, #3
  cmp x8, x20
  b.ge Lmatmul_single_row
  and x8, x23, #7
  cbnz x8, Lmatmul_single_row
  mov x7, #0
Lmatmul_four_rows_eight:
  cmp x7, x23
  b.ge Lmatmul_next_four_rows
  eor v0.16b, v0.16b, v0.16b
  eor v1.16b, v1.16b, v1.16b
  eor v2.16b, v2.16b, v2.16b
  eor v3.16b, v3.16b, v3.16b
  eor v4.16b, v4.16b, v4.16b
  eor v5.16b, v5.16b, v5.16b
  eor v6.16b, v6.16b, v6.16b
  eor v7.16b, v7.16b, v7.16b
  eor v16.16b, v16.16b, v16.16b
  eor v17.16b, v17.16b, v17.16b
  eor v18.16b, v18.16b, v18.16b
  eor v19.16b, v19.16b, v19.16b
  eor v20.16b, v20.16b, v20.16b
  eor v21.16b, v21.16b, v21.16b
  eor v22.16b, v22.16b, v22.16b
  eor v23.16b, v23.16b, v23.16b
  mul x12, x6, x21
  add x12, x9, x12, lsl #3
  add x13, x12, x21, lsl #3
  add x14, x13, x21, lsl #3
  add x15, x14, x21, lsl #3
  add x17, x10, x7, lsl #3
  mov x8, x21
Lmatmul_four_rows_inner:
  cbz x8, Lmatmul_four_rows_store
  ldr d24, [x12], #8
  ldr d25, [x13], #8
  ldr d26, [x14], #8
  ldr d27, [x15], #8
  ldr q28, [x17]
  ldr q29, [x17, #16]
  ldr q30, [x17, #32]
  ldr q31, [x17, #48]
  fmla v0.2d, v28.2d, v24.d[0]
  fmla v1.2d, v29.2d, v24.d[0]
  fmla v2.2d, v30.2d, v24.d[0]
  fmla v3.2d, v31.2d, v24.d[0]
  fmla v4.2d, v28.2d, v25.d[0]
  fmla v5.2d, v29.2d, v25.d[0]
  fmla v6.2d, v30.2d, v25.d[0]
  fmla v7.2d, v31.2d, v25.d[0]
  fmla v16.2d, v28.2d, v26.d[0]
  fmla v17.2d, v29.2d, v26.d[0]
  fmla v18.2d, v30.2d, v26.d[0]
  fmla v19.2d, v31.2d, v26.d[0]
  fmla v20.2d, v28.2d, v27.d[0]
  fmla v21.2d, v29.2d, v27.d[0]
  fmla v22.2d, v30.2d, v27.d[0]
  fmla v23.2d, v31.2d, v27.d[0]
  add x17, x17, x23, lsl #3
  sub x8, x8, #1
  b Lmatmul_four_rows_inner
Lmatmul_four_rows_store:
  mul x12, x6, x23
  add x12, x11, x12, lsl #3
  add x12, x12, x7, lsl #3
  str q0, [x12]
  str q1, [x12, #16]
  str q2, [x12, #32]
  str q3, [x12, #48]
  add x12, x12, x23, lsl #3
  str q4, [x12]
  str q5, [x12, #16]
  str q6, [x12, #32]
  str q7, [x12, #48]
  add x12, x12, x23, lsl #3
  str q16, [x12]
  str q17, [x12, #16]
  str q18, [x12, #32]
  str q19, [x12, #48]
  add x12, x12, x23, lsl #3
  str q20, [x12]
  str q21, [x12, #16]
  str q22, [x12, #32]
  str q23, [x12, #48]
  add x7, x7, #8
  b Lmatmul_four_rows_eight
Lmatmul_next_four_rows:
  add x6, x6, #4
  b Lmatmul_row
Lmatmul_single_row:
  mul x12, x6, x21
  add x12, x9, x12, lsl #3
  mul x13, x6, x23
  add x13, x11, x13, lsl #3
  mov x7, #0
Lmatmul_eight:
  add x14, x7, #7
  cmp x14, x23
  b.ge Lmatmul_four
  eor v0.16b, v0.16b, v0.16b
  eor v1.16b, v1.16b, v1.16b
  eor v2.16b, v2.16b, v2.16b
  eor v3.16b, v3.16b, v3.16b
  mov x14, x12
  add x15, x10, x7, lsl #3
  mov x8, x21
Lmatmul_eight_inner:
  cbz x8, Lmatmul_eight_store
  ldr d4, [x14], #8
  ldr q5, [x15]
  ldr q6, [x15, #16]
  ldr q7, [x15, #32]
  ldr q8, [x15, #48]
  fmla v0.2d, v5.2d, v4.d[0]
  fmla v1.2d, v6.2d, v4.d[0]
  fmla v2.2d, v7.2d, v4.d[0]
  fmla v3.2d, v8.2d, v4.d[0]
  add x15, x15, x23, lsl #3
  sub x8, x8, #1
  b Lmatmul_eight_inner
Lmatmul_eight_store:
  add x16, x13, x7, lsl #3
  str q0, [x16]
  str q1, [x16, #16]
  str q2, [x16, #32]
  str q3, [x16, #48]
  add x7, x7, #8
  b Lmatmul_eight
Lmatmul_four:
  add x14, x7, #3
  cmp x14, x23
  b.ge Lmatmul_pair
  eor v0.16b, v0.16b, v0.16b
  eor v1.16b, v1.16b, v1.16b
  mov x14, x12
  add x15, x10, x7, lsl #3
  mov x8, x21
Lmatmul_four_inner:
  cbz x8, Lmatmul_four_store
  ldr d4, [x14], #8
  ldr q5, [x15]
  ldr q6, [x15, #16]
  fmla v0.2d, v5.2d, v4.d[0]
  fmla v1.2d, v6.2d, v4.d[0]
  add x15, x15, x23, lsl #3
  sub x8, x8, #1
  b Lmatmul_four_inner
Lmatmul_four_store:
  add x16, x13, x7, lsl #3
  str q0, [x16]
  str q1, [x16, #16]
  add x7, x7, #4
Lmatmul_pair:
  add x14, x7, #1
  cmp x14, x23
  b.ge Lmatmul_odd
  eor v0.16b, v0.16b, v0.16b
  mov x14, x12
  add x15, x10, x7, lsl #3
  mov x8, x21
Lmatmul_pair_inner:
  cbz x8, Lmatmul_pair_store
  ldr d4, [x14], #8
  ldr q5, [x15]
  fmla v0.2d, v5.2d, v4.d[0]
  add x15, x15, x23, lsl #3
  sub x8, x8, #1
  b Lmatmul_pair_inner
Lmatmul_pair_store:
  add x16, x13, x7, lsl #3
  str q0, [x16]
  add x7, x7, #2
Lmatmul_odd:
  cmp x7, x23
  b.ge Lmatmul_next_row
  eor v0.16b, v0.16b, v0.16b
  mov x14, x12
  add x15, x10, x7, lsl #3
  mov x8, x21
Lmatmul_odd_inner:
  cbz x8, Lmatmul_odd_store
  ldr d4, [x14], #8
  ldr d5, [x15]
  fmadd d0, d5, d4, d0
  add x15, x15, x23, lsl #3
  sub x8, x8, #1
  b Lmatmul_odd_inner
Lmatmul_odd_store:
  str d0, [x13, x7, lsl #3]
Lmatmul_next_row:
  add x6, x6, #1
  b Lmatmul_row
Lmatmul_done:
  mov x0, x5
  ldr x23, [sp, #48]
  ldp x21, x22, [sp, #32]
  ldp x19, x20, [sp, #16]
  ldp x29, x30, [sp], #64
  ret
Lmatmul_failure:
  mov x0, #1
  bl _exit
  mov x0, #0
  ldr x23, [sp, #48]
  ldp x21, x22, [sp, #32]
  ldp x19, x20, [sp, #16]
  ldp x29, x30, [sp], #64
  ret
