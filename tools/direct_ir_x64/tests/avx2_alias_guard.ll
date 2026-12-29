; AVX2 Runtime Aliasing Soundness Test: overlapping src=&buf[0], dst=&buf[1]!
; Sequential semantics: buf[i+1] = buf[i] * 2.0 + 1.0 => 1, 3, 7, 15, ..., 131071.
; Unsound vectorization without runtime alias guard would read stale values and fail!
target triple = "x86_64-pc-windows-msvc"

declare void @thea_ll_print_f64(double)
declare ptr @thea_ll_alloc(i64)

define internal void @scaled_copy(ptr %src, ptr %dst, i64 %n) {
entry:
  br label %hdr
hdr:
  %i = phi i64 [ 0, %entry ], [ %inext, %body ]
  %c = icmp slt i64 %i, %n
  br i1 %c, label %body, label %exit
body:
  %ps = getelementptr inbounds double, ptr %src, i64 %i
  %vs = load double, ptr %ps, align 8
  %m = fmul double %vs, 2.0
  %a = fadd double %m, 1.0
  %pd = getelementptr inbounds double, ptr %dst, i64 %i
  store double %a, ptr %pd, align 8
  %inext = add i64 %i, 1
  br label %hdr
exit:
  ret void
}

define dso_local i32 @main(i32 %argc, ptr %argv) {
entry:
  %buf = call ptr @thea_ll_alloc(i64 256)
  store double 1.0, ptr %buf, align 8
  %dst = getelementptr inbounds double, ptr %buf, i64 1
  call void @scaled_copy(ptr %buf, ptr %dst, i64 16)
  %p16 = getelementptr inbounds double, ptr %buf, i64 16
  %v16 = load double, ptr %p16, align 8
  call void @thea_ll_print_f64(double %v16)
  ret i32 0
}
