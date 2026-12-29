; Regression #6: indirect calls returning structs
; Indirect calls returning structs across all internal Win64 struct ABIs:
;   1) 2-field GPR pair { i64, i64 } (RAX/RDX)
;   2) 3-field struct { i64, i64, i64 } (hidden sret arg 0) + struct-by-value arg
;   3) 2-field FP64 struct { double, double } (hidden sret arg 0)
target triple = "x86_64-pc-windows-msvc"

%Pair = type { i64, i64 }
%Triple = type { i64, i64, i64 }
%Vec2 = type { double, double }

declare void @thea_ll_print_i64(i64)
declare void @thea_ll_print_f64(double)

@g_pair_fn = internal global ptr @make_pair
@g_triple_fn = internal global ptr @bump_triple
@g_vec2_fn = internal global ptr @make_vec2

define internal %Pair @make_pair(i64 %a, i64 %b) {
entry:
  %s = add i64 %a, %b
  %d = sub i64 %a, %b
  %r0 = insertvalue %Pair undef, i64 %s, 0
  %r1 = insertvalue %Pair %r0, i64 %d, 1
  ret %Pair %r1
}

define internal %Triple @bump_triple(%Pair %p, i64 %k) {
entry:
  %x = extractvalue %Pair %p, 0
  %y = extractvalue %Pair %p, 1
  %a = add i64 %x, %k
  %b = add i64 %y, %k
  %c = mul i64 %a, %b
  %t0 = insertvalue %Triple undef, i64 %a, 0
  %t1 = insertvalue %Triple %t0, i64 %b, 1
  %t2 = insertvalue %Triple %t1, i64 %c, 2
  ret %Triple %t2
}

define internal %Vec2 @make_vec2(double %u, double %v) {
entry:
  %x = fadd double %u, %v
  %y = fmul double %u, %v
  %r0 = insertvalue %Vec2 undef, double %x, 0
  %r1 = insertvalue %Vec2 %r0, double %y, 1
  ret %Vec2 %r1
}

define dso_local i32 @main(i32 %argc, ptr %argv) {
entry:
  ; Indirect call returning 2-field GPR pair: (30+12=42, 30-12=18)
  %fp1 = load ptr, ptr @g_pair_fn, align 8
  %p = call %Pair %fp1(i64 30, i64 12)
  %p0 = extractvalue %Pair %p, 0
  %p1 = extractvalue %Pair %p, 1
  call void @thea_ll_print_i64(i64 %p0)
  call void @thea_ll_print_i64(i64 %p1)

  ; Indirect call taking %Pair by value & returning 3-field sret %Triple: (42+8=50, 18+8=26, 50*26=1300)
  %fp2 = load ptr, ptr @g_triple_fn, align 8
  %t = call %Triple %fp2(%Pair %p, i64 8)
  %t0 = extractvalue %Triple %t, 0
  %t1 = extractvalue %Triple %t, 1
  %t2 = extractvalue %Triple %t, 2
  call void @thea_ll_print_i64(i64 %t0)
  call void @thea_ll_print_i64(i64 %t1)
  call void @thea_ll_print_i64(i64 %t2)

  ; Indirect call returning 2-field FP64 sret %Vec2: (2.5+4.0=6.5, 2.5*4.0=10)
  %fp3 = load ptr, ptr @g_vec2_fn, align 8
  %v = call %Vec2 %fp3(double 2.5, double 4.0)
  %v0 = extractvalue %Vec2 %v, 0
  %v1 = extractvalue %Vec2 %v, 1
  call void @thea_ll_print_f64(double %v0)
  call void @thea_ll_print_f64(double %v1)

  ; Void-ignored indirect sret call (must not crash or corrupt stack!)
  call %Triple %fp2(%Pair %p, i64 1)
  ret i32 0
}
