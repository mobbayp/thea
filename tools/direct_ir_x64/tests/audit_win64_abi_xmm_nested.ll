; v3 Soundness Test #3:
; Win64 ABI Hardening:
;   1) 12 live doubles surviving across a callee that uses XMM6..XMM15 + external calls
;   2) >4096-byte stack frame (`[1024 x i64]` = 8192 bytes) touching guard pages cleanly
;   3) Recursive nested structs `{ { i64, double }, ptr, i32 }` passed/returned via direct & indirect calls!
target triple = "x86_64-pc-windows-msvc"

%Inner = type { i64, double }
%Outer = type { %Inner, ptr, i32 }

declare void @thea_ll_print_i64(i64)
declare void @thea_ll_print_f64(double)

@g_nested_fn = internal global ptr @transform_outer
@g_tag = internal global i64 777

; Clobbers all callee-saved XMM6..XMM15 (by holding 10 live doubles across a print call)
define internal double @clobber_all_xmms(double %seed) {
entry:
  %d0 = fadd double %seed, 1.0
  %d1 = fadd double %seed, 2.0
  %d2 = fadd double %seed, 3.0
  %d3 = fadd double %seed, 4.0
  %d4 = fadd double %seed, 5.0
  %d5 = fadd double %seed, 6.0
  %d6 = fadd double %seed, 7.0
  %d7 = fadd double %seed, 8.0
  %d8 = fadd double %seed, 9.0
  %d9 = fadd double %seed, 10.0
  %d10 = fadd double %seed, 11.0
  %d11 = fadd double %seed, 12.0
  ; Force all 12 values to survive a Win64 ABI call!
  call void @thea_ll_print_i64(i64 9999)
  %s0 = fadd double %d0, %d1
  %s1 = fadd double %d2, %d3
  %s2 = fadd double %d4, %d5
  %s3 = fadd double %d6, %d7
  %s4 = fadd double %d8, %d9
  %s5 = fadd double %d10, %d11
  %t0 = fadd double %s0, %s1
  %t1 = fadd double %s2, %s3
  %t2 = fadd double %s4, %s5
  %u0 = fadd double %t0, %t1
  %res = fadd double %u0, %t2
  ret double %res
}

; Large stack frame (> 2 pages = 8192+ bytes) to test Win64 stack probe loop + final partial page
define internal i64 @big_stack_frame(i64 %v) {
entry:
  %buf = alloca [1024 x i64], align 8
  %p0 = getelementptr inbounds [1024 x i64], ptr %buf, i64 0, i64 0
  %p1 = getelementptr inbounds [1024 x i64], ptr %buf, i64 0, i64 511
  %p2 = getelementptr inbounds [1024 x i64], ptr %buf, i64 0, i64 512
  %p3 = getelementptr inbounds [1024 x i64], ptr %buf, i64 0, i64 1023
  %v1 = add i64 %v, 10
  %v2 = add i64 %v, 20
  %v3 = add i64 %v, 30
  store i64 %v, ptr %p0, align 8
  store i64 %v1, ptr %p1, align 8
  store i64 %v2, ptr %p2, align 8
  store i64 %v3, ptr %p3, align 8
  %a0 = load i64, ptr %p0, align 8
  %a1 = load i64, ptr %p1, align 8
  %a2 = load i64, ptr %p2, align 8
  %a3 = load i64, ptr %p3, align 8
  %s0 = add i64 %a0, %a1
  %s1 = add i64 %a2, %a3
  %tot = add i64 %s0, %s1
  ret i64 %tot
}

; Recursive nested struct by-value argument & sret return (direct + indirect call target)
define internal %Outer @transform_outer(%Outer %in, i64 %delta) {
entry:
  %inner = extractvalue %Outer %in, 0
  %iv = extractvalue %Inner %inner, 0
  %fv = extractvalue %Inner %inner, 1
  %ptr = extractvalue %Outer %in, 1
  %tag = extractvalue %Outer %in, 2
  %iv2 = add i64 %iv, %delta
  %fv2 = fadd double %fv, 1.25
  %tag2 = add i32 %tag, 5
  %ni0 = insertvalue %Inner undef, i64 %iv2, 0
  %ni1 = insertvalue %Inner %ni0, double %fv2, 1
  %no0 = insertvalue %Outer undef, %Inner %ni1, 0
  %no1 = insertvalue %Outer %no0, ptr %ptr, 1
  %no2 = insertvalue %Outer %no1, i32 %tag2, 2
  ret %Outer %no2
}

define dso_local i32 @main(i32 %argc, ptr %argv) {
entry:
  ; 1. Keep 12 live doubles in caller across clobber_all_xmms (verifies XMM6..XMM15 preservation!)
  %c0 = fadd double 0.0, 10.5
  %c1 = fadd double 0.0, 20.5
  %c2 = fadd double 0.0, 30.5
  %c3 = fadd double 0.0, 40.5
  %c4 = fadd double 0.0, 50.5
  %c5 = fadd double 0.0, 60.5
  %c6 = fadd double 0.0, 70.5
  %c7 = fadd double 0.0, 80.5
  %c8 = fadd double 0.0, 90.5
  %c9 = fadd double 0.0, 100.5
  %c10 = fadd double 0.0, 110.5
  %c11 = fadd double 0.0, 120.5
  %clob = call double @clobber_all_xmms(double 100.0)
  %a0 = fadd double %c0, %c1
  %a1 = fadd double %c2, %c3
  %a2 = fadd double %c4, %c5
  %a3 = fadd double %c6, %c7
  %a4 = fadd double %c8, %c9
  %a5 = fadd double %c10, %c11
  %b0 = fadd double %a0, %a1
  %b1 = fadd double %a2, %a3
  %b2 = fadd double %a4, %a5
  %sum_caller = fadd double %b0, %b1
  %sum_all = fadd double %sum_caller, %b2
  call void @thea_ll_print_f64(double %clob)
  call void @thea_ll_print_f64(double %sum_all)

  ; 2. >8KB stack frame probe
  %bs = call i64 @big_stack_frame(i64 100)
  call void @thea_ll_print_i64(i64 %bs)

  ; 3. Nested struct direct + indirect call + memory round-trip
  %i0 = insertvalue %Inner undef, i64 40, 0
  %i1 = insertvalue %Inner %i0, double 2.5, 1
  %o0 = insertvalue %Outer undef, %Inner %i1, 0
  %o1 = insertvalue %Outer %o0, ptr @g_tag, 1
  %o2 = insertvalue %Outer %o1, i32 7, 2

  %d = call %Outer @transform_outer(%Outer %o2, i64 2)
  %fp = load ptr, ptr @g_nested_fn, align 8
  %e = call %Outer %fp(%Outer %d, i64 10)

  %slot = alloca %Outer, align 8
  store %Outer %e, ptr %slot, align 8
  %re = load %Outer, ptr %slot, align 8

  %rin = extractvalue %Outer %re, 0
  %riv = extractvalue %Inner %rin, 0
  %rfv = extractvalue %Inner %rin, 1
  %rptr = extractvalue %Outer %re, 1
  %rtag = extractvalue %Outer %re, 2
  %pval = load i64, ptr %rptr, align 8
  %zrtag = zext i32 %rtag to i64
  call void @thea_ll_print_i64(i64 %riv)
  call void @thea_ll_print_f64(double %rfv)
  call void @thea_ll_print_i64(i64 %pval)
  call void @thea_ll_print_i64(i64 %zrtag)
  ret i32 0
}
