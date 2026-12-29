; Regression #3: Win64 incoming 4-cycle register parameter permutation (GPR + XMM)
target triple = "x86_64-pc-windows-msvc"

declare void @thea_ll_print_i64(i64)
declare void @thea_ll_print_f64(double)

; Recursively rotates (a,b,c,d) -> (b,c,d,a) to exercise 4-cycle reg moves both on entry & call!
define internal i64 @rot4_gpr(i64 %a, i64 %b, i64 %c, i64 %d, i64 %n) {
entry:
  %z = icmp sle i64 %n, 0
  br i1 %z, label %done, label %step
step:
  %nm1 = sub i64 %n, 1
  %r = call i64 @rot4_gpr(i64 %b, i64 %c, i64 %d, i64 %a, i64 %nm1)
  ret i64 %r
done:
  %t1 = mul i64 %a, 1000
  %t2 = mul i64 %b, 100
  %t3 = mul i64 %c, 10
  %s1 = add i64 %t1, %t2
  %s2 = add i64 %s1, %t3
  %s3 = add i64 %s2, %d
  ret i64 %s3
}

define internal double @rot4_fp(double %a, double %b, double %c, double %d, i64 %n) {
entry:
  %z = icmp sle i64 %n, 0
  br i1 %z, label %done, label %step
step:
  %nm1 = sub i64 %n, 1
  %r = call double @rot4_fp(double %b, double %c, double %d, double %a, i64 %nm1)
  ret double %r
done:
  %t1 = fmul double %a, 1000.0
  %t2 = fmul double %b, 100.0
  %t3 = fmul double %c, 10.0
  %s1 = fadd double %t1, %t2
  %s2 = fadd double %s1, %t3
  %s3 = fadd double %s2, %d
  ret double %s3
}

; Also trigger 4-cycle directly in entry via reg pressure with fixed-register hints
define internal i64 @perm4_leaf(i64 %a, i64 %b, i64 %c, i64 %d) {
entry:
  %x0 = sdiv i64 %d, 1
  %x1 = srem i64 %a, 100
  %x2 = add i64 %x0, %b
  %x3 = add i64 %x2, %c
  %x4 = add i64 %x3, %x1
  ret i64 %x4
}

define dso_local i32 @main(i32 %argc, ptr %argv) {
entry:
  ; 1 rotation of (1,2,3,4) -> (2,3,4,1) = 2341
  %g1 = call i64 @rot4_gpr(i64 1, i64 2, i64 3, i64 4, i64 1)
  call void @thea_ll_print_i64(i64 %g1)
  ; 3 rotations of (1,2,3,4) -> (4,1,2,3) = 4123
  %g3 = call i64 @rot4_gpr(i64 1, i64 2, i64 3, i64 4, i64 3)
  call void @thea_ll_print_i64(i64 %g3)
  ; 1 FP rotation of (1,2,3,4) -> 2341
  %f1 = call double @rot4_fp(double 1.0, double 2.0, double 3.0, double 4.0, i64 1)
  call void @thea_ll_print_f64(double %f1)
  ; 3 FP rotations of (1,2,3,4) -> 4123
  %f3 = call double @rot4_fp(double 1.0, double 2.0, double 3.0, double 4.0, i64 3)
  call void @thea_ll_print_f64(double %f3)
  ; leaf 4-param with div/rem clobbering RAX/RDX -> 40 + 20 + 30 + 10 = 100
  %pl = call i64 @perm4_leaf(i64 10, i64 20, i64 30, i64 40)
  call void @thea_ll_print_i64(i64 %pl)
  ret i32 0
}
