; AVX2 Vectorizer Generality & Tail Test: n=0,1,3,4,5,7,8,13,37 + 3-array expression + fneg
target triple = "x86_64-pc-windows-msvc"

declare void @thea_ll_print_f64(double)
declare ptr @thea_ll_alloc(i64)

; z[i] = (alpha * x[i] - y[i]) / 2.0 + 1.5  (3 distinct arrays + inv_fp + const_fp + mul/sub/div/add!)
define internal void @kernel3(ptr %x, ptr %y, ptr %z, i64 %n, double %alpha) {
entry:
  br label %hdr
hdr:
  %i = phi i64 [ 0, %entry ], [ %inext, %body ]
  %c = icmp slt i64 %i, %n
  br i1 %c, label %body, label %exit
body:
  %px = getelementptr inbounds double, ptr %x, i64 %i
  %vx = load double, ptr %px, align 8
  %py = getelementptr inbounds double, ptr %y, i64 %i
  %vy = load double, ptr %py, align 8
  %m = fmul double %alpha, %vx
  %s = fsub double %m, %vy
  %d = fdiv double %s, 2.0
  %a = fadd double %d, 1.5
  %pz = getelementptr inbounds double, ptr %z, i64 %i
  store double %a, ptr %pz, align 8
  %inext = add i64 %i, 1
  br label %hdr
exit:
  ret void
}

; y[i] = -x[i] (tests VOP_FNEG)
define internal void @neg_vec(ptr %x, ptr %y, i64 %n) {
entry:
  br label %hdr
hdr:
  %i = phi i64 [ 0, %entry ], [ %inext, %body ]
  %c = icmp slt i64 %i, %n
  br i1 %c, label %body, label %exit
body:
  %px = getelementptr inbounds double, ptr %x, i64 %i
  %vx = load double, ptr %px, align 8
  %nv = fneg double %vx
  %py = getelementptr inbounds double, ptr %y, i64 %i
  store double %nv, ptr %py, align 8
  %inext = add i64 %i, 1
  br label %hdr
exit:
  ret void
}

define internal double @run_size(i64 %n) {
entry:
  %bytes = mul i64 %n, 8
  %x = call ptr @thea_ll_alloc(i64 %bytes)
  %y = call ptr @thea_ll_alloc(i64 %bytes)
  %z = call ptr @thea_ll_alloc(i64 %bytes)
  %w = call ptr @thea_ll_alloc(i64 %bytes)
  br label %init_hdr
init_hdr:
  %i = phi i64 [ 0, %entry ], [ %inext, %init_body ]
  %c = icmp slt i64 %i, %n
  br i1 %c, label %init_body, label %init_done
init_body:
  %fi = sitofp i64 %i to double
  %xv = fadd double %fi, 1.0
  %yv = fmul double %fi, 0.5
  %px = getelementptr inbounds double, ptr %x, i64 %i
  store double %xv, ptr %px, align 8
  %py = getelementptr inbounds double, ptr %y, i64 %i
  store double %yv, ptr %py, align 8
  %inext = add i64 %i, 1
  br label %init_hdr
init_done:
  call void @kernel3(ptr %x, ptr %y, ptr %z, i64 %n, double 3.0)
  call void @neg_vec(ptr %z, ptr %w, i64 %n)
  br label %sum_hdr
sum_hdr:
  %j = phi i64 [ 0, %init_done ], [ %jnext, %sum_body ]
  %acc = phi double [ 0.0, %init_done ], [ %acc2, %sum_body ]
  %cs = icmp slt i64 %j, %n
  br i1 %cs, label %sum_body, label %sum_done
sum_body:
  %pw = getelementptr inbounds double, ptr %w, i64 %j
  %vw = load double, ptr %pw, align 8
  %acc2 = fadd double %acc, %vw
  %jnext = add i64 %j, 1
  br label %sum_hdr
sum_done:
  ret double %acc
}

define dso_local i32 @main(i32 %argc, ptr %argv) {
entry:
  %r0 = call double @run_size(i64 0)
  call void @thea_ll_print_f64(double %r0)
  %r1 = call double @run_size(i64 1)
  call void @thea_ll_print_f64(double %r1)
  %r3 = call double @run_size(i64 3)
  call void @thea_ll_print_f64(double %r3)
  %r4 = call double @run_size(i64 4)
  call void @thea_ll_print_f64(double %r4)
  %r5 = call double @run_size(i64 5)
  call void @thea_ll_print_f64(double %r5)
  %r7 = call double @run_size(i64 7)
  call void @thea_ll_print_f64(double %r7)
  %r8 = call double @run_size(i64 8)
  call void @thea_ll_print_f64(double %r8)
  %r13 = call double @run_size(i64 13)
  call void @thea_ll_print_f64(double %r13)
  %r37 = call double @run_size(i64 37)
  call void @thea_ll_print_f64(double %r37)
  ret i32 0
}
