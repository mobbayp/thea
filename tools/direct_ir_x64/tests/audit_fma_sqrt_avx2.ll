; v3 Soundness Test #1:
; Hardware AVX2+FMA3 (FP64 `vfmadd231pd` + `vsqrtpd`, FP32 `vfmadd231ps` + `vsqrtps`),
; scalar `vfmadd231sd`/`vfmadd231ss`/`vsqrtsd`, AND strict IEEE-754 non-contraction proof!
target triple = "x86_64-pc-windows-msvc"

declare void @thea_ll_print_i64(i64)
declare void @thea_ll_print_f64(double)
declare ptr @thea_ll_alloc(i64)
declare double @llvm.fma.f64(double, double, double)
declare float @llvm.fma.f32(float, float, float)
declare double @llvm.sqrt.f64(double)
declare float @llvm.sqrt.f32(float)

; FP64 AVX2+FMA3+VSQRTPD kernel: z[i] = sqrt(fma(alpha, x[i], y[i]))
define internal void @vec_fma_sqrt_f64(ptr %x, ptr %y, ptr %z, i64 %n, double %alpha) {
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
  %fm = call double @llvm.fma.f64(double %alpha, double %vx, double %vy)
  %sq = call double @llvm.sqrt.f64(double %fm)
  %pz = getelementptr inbounds double, ptr %z, i64 %i
  store double %sq, ptr %pz, align 8
  %inext = add i64 %i, 1
  br label %hdr
exit:
  ret void
}

; FP32 AVX2+FMA3+VSQRTPS kernel: z[i] = sqrt(fma(alpha, x[i], y[i])) (8-wide / 16-wide!)
define internal void @vec_fma_sqrt_f32(ptr %x, ptr %y, ptr %z, i64 %n, float %alpha) {
entry:
  br label %hdr
hdr:
  %i = phi i64 [ 0, %entry ], [ %inext, %body ]
  %c = icmp slt i64 %i, %n
  br i1 %c, label %body, label %exit
body:
  %px = getelementptr inbounds float, ptr %x, i64 %i
  %vx = load float, ptr %px, align 4
  %py = getelementptr inbounds float, ptr %y, i64 %i
  %vy = load float, ptr %py, align 4
  %fm = call float @llvm.fma.f32(float %alpha, float %vx, float %vy)
  %sq = call float @llvm.sqrt.f32(float %fm)
  %pz = getelementptr inbounds float, ptr %z, i64 %i
  store float %sq, ptr %pz, align 4
  %inext = add i64 %i, 1
  br label %hdr
exit:
  ret void
}

; Strict IEEE-754 non-contraction check:
; For a = 1 + 2^-27, b = 1 + 2^-27, c = -(1 + 2^-26):
;   strict fadd(fmul(a, b), c) == 0.0 (because fl(a*b) rounds off 2^-54!)
;   exact  llvm.fma(a, b, c)   == 2^-54 (0x3C90000000000000)!
;   explicit `contract` flag   == 2^-54 (0x3C90000000000000)!
define internal i64 @strict_unfused_bits(double %a, double %b, double %c) {
entry:
  %m = fmul double %a, %b
  %s = fadd double %m, %c
  %bits = bitcast double %s to i64
  ret i64 %bits
}

define internal i64 @exact_fma_bits(double %a, double %b, double %c) {
entry:
  %s = call double @llvm.fma.f64(double %a, double %b, double %c)
  %bits = bitcast double %s to i64
  ret i64 %bits
}

define internal i64 @contract_fma_bits(double %a, double %b, double %c) {
entry:
  %m = fmul contract double %a, %b
  %s = fadd contract double %m, %c
  %bits = bitcast double %s to i64
  ret i64 %bits
}

define internal double @run_f64_case(i64 %n) {
entry:
  %bytes = mul i64 %n, 8
  %x = call ptr @thea_ll_alloc(i64 %bytes)
  %y = call ptr @thea_ll_alloc(i64 %bytes)
  %z = call ptr @thea_ll_alloc(i64 %bytes)
  br label %ih
ih:
  %i = phi i64 [ 0, %entry ], [ %inext, %ib ]
  %ic = icmp slt i64 %i, %n
  br i1 %ic, label %ib, label %id
ib:
  ; Choose exact squares: 3.0 * (i+1) + (i+1) = 4*(i+1), or better: (k+1)^2 = 1.0*k^2 + (2k+1)
  %kp1 = add i64 %i, 1
  %sqi = mul i64 %kp1, %kp1
  %fi = sitofp i64 %i to double
  %fsq = sitofp i64 %sqi to double
  %px = getelementptr inbounds double, ptr %x, i64 %i
  store double %fi, ptr %px, align 8
  ; y = (i+1)^2 - 2.0*i  =>  fma(2.0, i, y) = (i+1)^2  =>  sqrt = i+1 (exact integer!)
  %twoi = fmul double %fi, 2.0
  %yv = fsub double %fsq, %twoi
  %py = getelementptr inbounds double, ptr %y, i64 %i
  store double %yv, ptr %py, align 8
  %inext = add i64 %i, 1
  br label %ih
id:
  call void @vec_fma_sqrt_f64(ptr %x, ptr %y, ptr %z, i64 %n, double 2.0)
  br label %sh
sh:
  %j = phi i64 [ 0, %id ], [ %jnext, %sb ]
  %acc = phi double [ 0.0, %id ], [ %acc2, %sb ]
  %sc = icmp slt i64 %j, %n
  br i1 %sc, label %sb, label %sd
sb:
  %pz = getelementptr inbounds double, ptr %z, i64 %j
  %vz = load double, ptr %pz, align 8
  %acc2 = fadd double %acc, %vz
  %jnext = add i64 %j, 1
  br label %sh
sd:
  ret double %acc
}

define internal i64 @run_f32_case(i64 %n) {
entry:
  %bytes = mul i64 %n, 4
  %x = call ptr @thea_ll_alloc(i64 %bytes)
  %y = call ptr @thea_ll_alloc(i64 %bytes)
  %z = call ptr @thea_ll_alloc(i64 %bytes)
  br label %ih
ih:
  %i = phi i64 [ 0, %entry ], [ %inext, %ib ]
  %ic = icmp slt i64 %i, %n
  br i1 %ic, label %ib, label %id
ib:
  %kp1 = add i64 %i, 1
  %sqi = mul i64 %kp1, %kp1
  %fi = sitofp i64 %i to float
  %fsq = sitofp i64 %sqi to float
  %twoi = fmul float %fi, 2.0
  %yv = fsub float %fsq, %twoi
  %px = getelementptr inbounds float, ptr %x, i64 %i
  store float %fi, ptr %px, align 4
  %py = getelementptr inbounds float, ptr %y, i64 %i
  store float %yv, ptr %py, align 4
  %inext = add i64 %i, 1
  br label %ih
id:
  call void @vec_fma_sqrt_f32(ptr %x, ptr %y, ptr %z, i64 %n, float 2.0)
  br label %sh
sh:
  %j = phi i64 [ 0, %id ], [ %jnext, %sb ]
  %acc = phi i64 [ 0, %id ], [ %acc2, %sb ]
  %sc = icmp slt i64 %j, %n
  br i1 %sc, label %sb, label %sd
sb:
  %pz = getelementptr inbounds float, ptr %z, i64 %j
  %vz = load float, ptr %pz, align 4
  %vi = fptosi float %vz to i64
  %acc2 = add i64 %acc, %vi
  %jnext = add i64 %j, 1
  br label %sh
sd:
  ret i64 %acc
}

define dso_local i32 @main(i32 %argc, ptr %argv) {
entry:
  ; 1 + 2^-27 = 0x3FF0000002000000 (4607182418833571840)
  ; -(1 + 2^-26) = 0xBFF0000004000000 (-4616189617987649536)
  ; strict: (a*a) + c = 0; exact FMA: fma(a, a, c) = 2^-54 (4363988038922010624)
  %a = bitcast i64 4607182418833571840 to double
  %c = bitcast i64 -4616189617987649536 to double
  %b_strict = call i64 @strict_unfused_bits(double %a, double %a, double %c)
  %b_exact = call i64 @exact_fma_bits(double %a, double %a, double %c)
  %b_contract = call i64 @contract_fma_bits(double %a, double %a, double %c)
  call void @thea_ll_print_i64(i64 %b_strict)
  call void @thea_ll_print_i64(i64 %b_exact)
  call void @thea_ll_print_i64(i64 %b_contract)

  ; Scalar f32 fma: fma(1.5, 4.0, 3.0) = 9.0 -> sqrt = 3.0 -> 3
  %fs = call float @llvm.fma.f32(float 1.5, float 4.0, float 3.0)
  %fq = call float @llvm.sqrt.f32(float %fs)
  %fi = fptosi float %fq to i64
  call void @thea_ll_print_i64(i64 %fi)

  ; Vector FP64 sums: sum(1..n) = n*(n+1)/2 for n=1,5,13,37 => 1, 15, 91, 703
  %d1 = call double @run_f64_case(i64 1)
  %d5 = call double @run_f64_case(i64 5)
  %d13 = call double @run_f64_case(i64 13)
  %d37 = call double @run_f64_case(i64 37)
  call void @thea_ll_print_f64(double %d1)
  call void @thea_ll_print_f64(double %d5)
  call void @thea_ll_print_f64(double %d13)
  call void @thea_ll_print_f64(double %d37)

  ; Vector FP32 sums: sum(1..n) = n*(n+1)/2 for n=1,7,8,9,17,33 => 1, 28, 36, 45, 153, 561
  %s1 = call i64 @run_f32_case(i64 1)
  %s7 = call i64 @run_f32_case(i64 7)
  %s8 = call i64 @run_f32_case(i64 8)
  %s9 = call i64 @run_f32_case(i64 9)
  %s17 = call i64 @run_f32_case(i64 17)
  %s33 = call i64 @run_f32_case(i64 33)
  call void @thea_ll_print_i64(i64 %s1)
  call void @thea_ll_print_i64(i64 %s7)
  call void @thea_ll_print_i64(i64 %s8)
  call void @thea_ll_print_i64(i64 %s9)
  call void @thea_ll_print_i64(i64 %s17)
  call void @thea_ll_print_i64(i64 %s33)
  ret i32 0
}
