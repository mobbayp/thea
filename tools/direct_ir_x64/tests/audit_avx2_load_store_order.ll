; Regression #5: AVX2 load/store ordering
; 1) AVX2 fused_load MUST NOT reorder a VOP_LOAD across an intervening VOP_STORE!
;    old = load a[i]; bv = load b[i]; store a[i] = bv; out = fadd old, 1.0; store b[i] = out
; 2) Signed trip-count overflow guard: init = INT64_MAX, ub = INT64_MIN must NOT wrap
;    ub - init into a positive count and enter AVX2!
target triple = "x86_64-pc-windows-msvc"

declare void @thea_ll_print_f64(double)
declare ptr @thea_ll_alloc(i64)

define internal void @swap_add_range(ptr %a, ptr %b, i64 %start, i64 %end) {
entry:
  br label %hdr
hdr:
  %i = phi i64 [ %start, %entry ], [ %inext, %body ]
  %c = icmp slt i64 %i, %end
  br i1 %c, label %body, label %exit
body:
  %pa = getelementptr inbounds double, ptr %a, i64 %i
  %old = load double, ptr %pa, align 8
  %pb = getelementptr inbounds double, ptr %b, i64 %i
  %bv = load double, ptr %pb, align 8
  store double %bv, ptr %pa, align 8
  %out = fadd double %old, 1.0
  store double %out, ptr %pb, align 8
  %inext = add i64 %i, 1
  br label %hdr
exit:
  ret void
}

define dso_local i32 @main(i32 %argc, ptr %argv) {
entry:
  ; 9 elements: triggers 8-wide AVX2 + 1 scalar tail
  %a = call ptr @thea_ll_alloc(i64 72)
  %b = call ptr @thea_ll_alloc(i64 72)
  br label %init_hdr
init_hdr:
  %i = phi i64 [ 0, %entry ], [ %inext, %init_body ]
  %ci = icmp slt i64 %i, 9
  br i1 %ci, label %init_body, label %init_done
init_body:
  %i1 = add i64 %i, 1
  %fi = sitofp i64 %i1 to double
  %av = fmul double %fi, 10.0
  %pa = getelementptr inbounds double, ptr %a, i64 %i
  store double %av, ptr %pa, align 8
  %pb = getelementptr inbounds double, ptr %b, i64 %i
  store double %fi, ptr %pb, align 8
  %inext = add i64 %i, 1
  br label %init_hdr
init_done:
  ; Normal 9-element swap+add: a=[1..9] (sum=45), b=[11,21..91] (sum=459)
  call void @swap_add_range(ptr %a, ptr %b, i64 0, i64 9)
  ; Pathological signed-overflow range (INT64_MAX .. INT64_MIN): must execute 0 iterations!
  call void @swap_add_range(ptr null, ptr null, i64 9223372036854775807, i64 -9223372036854775808)
  ; Reversed range (10 .. 5): must execute 0 iterations!
  call void @swap_add_range(ptr null, ptr null, i64 10, i64 5)
  br label %sum_hdr
sum_hdr:
  %j = phi i64 [ 0, %init_done ], [ %jnext, %sum_body ]
  %sa = phi double [ 0.0, %init_done ], [ %sa2, %sum_body ]
  %sb = phi double [ 0.0, %init_done ], [ %sb2, %sum_body ]
  %cs = icmp slt i64 %j, 9
  br i1 %cs, label %sum_body, label %sum_done
sum_body:
  %qa = getelementptr inbounds double, ptr %a, i64 %j
  %va = load double, ptr %qa, align 8
  %sa2 = fadd double %sa, %va
  %qb = getelementptr inbounds double, ptr %b, i64 %j
  %vb = load double, ptr %qb, align 8
  %sb2 = fadd double %sb, %vb
  %jnext = add i64 %j, 1
  br label %sum_hdr
sum_done:
  call void @thea_ll_print_f64(double %sa)
  call void @thea_ll_print_f64(double %sb)
  ret i32 0
}
