// Independent LLVM reference for the named instruction and label gate.
.text
.p2align 2
stp x29, x30, [sp, #-0x10]!
mov x29, sp
sub sp, sp, #0x1, lsl #12
mov w8, #0xa
strb w8, [sp]
ldr x2, [x0]
mov x0, #0x2
add sp, sp, #0x1, lsl #12
ldp x29, x30, [sp], #0x10
sub x8, x27, #0x1
str x8, [sp]
lsl x9, x8, #3
cmp x8, x9
ldr x11, [x10, x8, lsl #3]
mov x0, x11
str x0, [x9, x8, lsl #3]
stp x19, x20, [sp, #0x10]
ldp x19, x20, [sp, #0x10]
mul x5, x20, x21
umulh x6, x20, x21
cmp x21, #0x40
and x8, x20, #0x3
and x8, x23, #0x7
csel x1, x1, x21, le
add x16, x11, x16, lsl #3
eor.16b v0, v0, v0
ldr q0, [x16]
sub x8, x1, x0
ldr d24, [x12], #0x8
fmla.2d v0, v28, v24[0]
str q0, [x16]
ldr d5, [x15]
fmadd d0, d5, d4, d0
str d0, [x13, x7, lsl #3]
add x1, x1, x3
ldrb w0, [x9, x1]
ldrb w0, [x0, #0x8]
cmp w0, #0x0
cset x0, eq
fmov d1, x1
fcmp d1, d0
scvtf d0, x0
fmov x0, d0
sxtw x0, w0
udiv x7, x5, x6
msub x8, x7, x6, x5
add w12, w12, #0x30
str wzr, [sp, #0x8]
ldr w19, [sp, #0x8]
strb wzr, [x0, x20]
adds x0, x19, #0x8
movz x5, #65535
movk x5, #65535, lsl #16
movk x5, #65535, lsl #32
movk x5, #65535, lsl #48
mov x3, x4
add x3, x4, x5
sub x3, x4, x5
mul x3, x4, x5
add x3, x4, #17
sub x3, x4, #17
cmp x3, x4
cmp x3, #17
ldr x3, [x4, #24]
str x3, [x4, #24]
ldr w3, [x4, #12]
ldrb w3, [x4, #11]
strb w3, [x4, #11]
and x3, x4, x5
orr x3, x4, x5
lsl x3, x4, #17
lsr x3, x4, #17
brk #17
Lback:
b Lforward
b.ne Lforward
adr x12, Lforward
cbnz x12, Lback
cbz w12, Lforward
tbnz x12, #63, Lback
tbz x12, #4, Lforward
bl Lback
bl _fixture_external
b _fixture_external
Lforward:
brk #0
