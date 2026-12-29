; v3 Soundness Test #2:
; Hardware 32/64-bit rotates (ror/rol imm & variable, fshr/fshl funnel shifts),
; byte-swap (bswap i16/i32/i64 & manual 4-lane OR tree), bit counts (ctlz/cttz/ctpop),
; and unsigned division/remainder (udiv/urem i8/i16/i32/i64 with high-bit operands)!
target triple = "x86_64-pc-windows-msvc"

declare void @thea_ll_print_i64(i64)
declare i16 @llvm.bswap.i16(i16)
declare i32 @llvm.bswap.i32(i32)
declare i64 @llvm.bswap.i64(i64)
declare i32 @llvm.fshr.i32(i32, i32, i32)
declare i64 @llvm.fshr.i64(i64, i64, i64)
declare i32 @llvm.fshl.i32(i32, i32, i32)
declare i64 @llvm.fshl.i64(i64, i64, i64)
declare i32 @llvm.ctlz.i32(i32, i1)
declare i64 @llvm.ctlz.i64(i64, i1)
declare i32 @llvm.cttz.i32(i32, i1)
declare i64 @llvm.cttz.i64(i64, i1)
declare i32 @llvm.ctpop.i32(i32)
declare i64 @llvm.ctpop.i64(i64)

define internal i32 @rotr32_imm(i32 %x) {
entry:
  %a = lshr i32 %x, 7
  %b = shl i32 %x, 25
  %r = or i32 %a, %b
  ret i32 %r
}

define internal i32 @rotl32_imm(i32 %x) {
entry:
  %a = shl i32 %x, 13
  %b = lshr i32 %x, 19
  %r = or i32 %a, %b
  ret i32 %r
}

define internal i32 @rotr32_var(i32 %x, i32 %n) {
entry:
  %a = lshr i32 %x, %n
  %c = sub i32 32, %n
  %b = shl i32 %x, %c
  %r = or i32 %a, %b
  ret i32 %r
}

define internal i64 @rotr64_var(i64 %x, i64 %n) {
entry:
  %a = lshr i64 %x, %n
  %c = sub i64 64, %n
  %b = shl i64 %x, %c
  %r = or i64 %a, %b
  ret i64 %r
}

define internal i32 @manual_bswap32(i32 %x) {
entry:
  %b0 = and i32 %x, 255
  %s0 = shl i32 %b0, 24
  %b1 = and i32 %x, 65280
  %s1 = shl i32 %b1, 8
  %s2t = lshr i32 %x, 8
  %s2 = and i32 %s2t, 65280
  %s3 = lshr i32 %x, 24
  %o0 = or i32 %s0, %s1
  %o1 = or i32 %s2, %s3
  %r = or i32 %o0, %o1
  ret i32 %r
}

define internal i64 @test_udiv_urem(i64 %a64, i64 %b64, i32 %a32, i32 %b32, i16 %a16, i16 %b16, i8 %a8, i8 %b8) {
entry:
  %q64 = udiv i64 %a64, %b64
  %r64 = urem i64 %a64, %b64
  %q32 = udiv i32 %a32, %b32
  %r32 = urem i32 %a32, %b32
  %q16 = udiv i16 %a16, %b16
  %r16 = urem i16 %a16, %b16
  %q8  = udiv i8 %a8, %b8
  %r8  = urem i8 %a8, %b8
  call void @thea_ll_print_i64(i64 %q64)
  call void @thea_ll_print_i64(i64 %r64)
  %zq32 = zext i32 %q32 to i64
  %zr32 = zext i32 %r32 to i64
  call void @thea_ll_print_i64(i64 %zq32)
  call void @thea_ll_print_i64(i64 %zr32)
  %zq16 = zext i16 %q16 to i64
  %zr16 = zext i16 %r16 to i64
  call void @thea_ll_print_i64(i64 %zq16)
  call void @thea_ll_print_i64(i64 %zr16)
  %zq8 = zext i8 %q8 to i64
  %zr8 = zext i8 %r8 to i64
  call void @thea_ll_print_i64(i64 %zq8)
  call void @thea_ll_print_i64(i64 %zr8)
  ret i64 0
}

define dso_local i32 @main(i32 %argc, ptr %argv) {
entry:
  ; 1. Rotates: 0x12345678 = 305419896
  %r1 = call i32 @rotr32_imm(i32 305419896)
  %z1 = zext i32 %r1 to i64
  call void @thea_ll_print_i64(i64 %z1)

  %r2 = call i32 @rotl32_imm(i32 305419896)
  %z2 = zext i32 %r2 to i64
  call void @thea_ll_print_i64(i64 %z2)

  %r3 = call i32 @rotr32_var(i32 -286331154, i32 11)
  %z3 = zext i32 %r3 to i64
  call void @thea_ll_print_i64(i64 %z3)

  %r4 = call i64 @rotr64_var(i64 81985529216486895, i64 17)
  call void @thea_ll_print_i64(i64 %r4)

  ; 2. Funnel shifts (a != b and a == b)
  %f1 = call i32 @llvm.fshr.i32(i32 305419896, i32 -1698898192, i32 8)
  %zf1 = zext i32 %f1 to i64
  call void @thea_ll_print_i64(i64 %zf1)

  %f2 = call i32 @llvm.fshl.i32(i32 305419896, i32 -1698898192, i32 12)
  %zf2 = zext i32 %f2 to i64
  call void @thea_ll_print_i64(i64 %zf2)

  %f3 = call i64 @llvm.fshr.i64(i64 81985529216486895, i64 81985529216486895, i64 24)
  call void @thea_ll_print_i64(i64 %f3)

  ; 3. Byte swaps (intrinsic i16/i32/i64 + manual 4-lane OR tree!)
  %bs16 = call i16 @llvm.bswap.i16(i16 4660)
  %zbs16 = zext i16 %bs16 to i64
  call void @thea_ll_print_i64(i64 %zbs16)

  %bs32a = call i32 @llvm.bswap.i32(i32 305419896)
  %zbs32a = zext i32 %bs32a to i64
  call void @thea_ll_print_i64(i64 %zbs32a)

  %bs32b = call i32 @manual_bswap32(i32 -559038737)
  %zbs32b = zext i32 %bs32b to i64
  call void @thea_ll_print_i64(i64 %zbs32b)

  %bs64 = call i64 @llvm.bswap.i64(i64 81985529216486895)
  call void @thea_ll_print_i64(i64 %bs64)

  ; 4. Bit counts (ctlz / cttz / ctpop including 0!)
  %lz0 = call i64 @llvm.ctlz.i64(i64 0, i1 false)
  %lz1 = call i32 @llvm.ctlz.i32(i32 16, i1 false)
  %tz0 = call i64 @llvm.cttz.i64(i64 0, i1 false)
  %tz1 = call i32 @llvm.cttz.i32(i32 48, i1 false)
  %pc1 = call i64 @llvm.ctpop.i64(i64 -1)
  %pc2 = call i32 @llvm.ctpop.i32(i32 305419896)
  call void @thea_ll_print_i64(i64 %lz0)
  %zlz1 = zext i32 %lz1 to i64
  call void @thea_ll_print_i64(i64 %zlz1)
  call void @thea_ll_print_i64(i64 %tz0)
  %ztz1 = zext i32 %tz1 to i64
  call void @thea_ll_print_i64(i64 %ztz1)
  call void @thea_ll_print_i64(i64 %pc1)
  %zpc2 = zext i32 %pc2 to i64
  call void @thea_ll_print_i64(i64 %zpc2)

  ; 5. Unsigned div/rem with high-bit operands:
  ;    u64: 0xFFFFFFFFFFFFFFFB / 7  (and % 7)
  ;    u32: 0xFFFFFFFD / 5          (and % 5)
  ;    u16: 0xFFFF / 257            (and % 257)
  ;    u8:  255 / 13                (and % 13)
  %_ = call i64 @test_udiv_urem(i64 -5, i64 7, i32 -3, i32 5, i16 -1, i16 257, i8 -1, i8 13)
  ret i32 0
}
