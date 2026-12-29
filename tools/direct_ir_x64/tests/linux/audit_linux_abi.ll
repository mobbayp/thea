; Auditor regression suite for Linux SysV AMD64 ABI, ELF64, and mmap W^X Direct-JIT:
;   1) External pointer global (@stdout) followed immediately by declare (parser newline bug)
;   2) Live /proc/self/maps W^X check (zero rwxp mappings during JIT execution)
;   3) LLVM 19-23 constant GEP with `inbounds nuw` and nested negative GEP addend
;   4) Leaf shrink-wrap guard when entry icmp vreg is also live in the slow arm
;   5) 5-register multi-return {i64, double, i64, double, i64} with dead leaves + reg pressure
;   6) Over-aligned (>4096B) .rodata / .data / .bss sections (align 8192)
;   7) External function (@strlen) never directly called, only via pointer + equality check
;   8) Indirect variadic calls with 0, 1, and 10 doubles (AL clamped 0..8)
target triple = "x86_64-unknown-linux-gnu"

@stdout = external global ptr
declare i32 @fprintf(ptr, ptr, ...)
declare i32 @fflush(ptr)
declare ptr @fopen(ptr, ptr)
declare ptr @fgets(ptr, i32, ptr)
declare i32 @fclose(ptr)
declare ptr @strstr(ptr, ptr)
declare i64 @strlen(ptr)
declare i32 @printf(ptr, ...)

%Five = type { i64, double, i64, double, i64 }

@g_strlen = global ptr @strlen
@g_printf = internal global ptr @printf
@arr = private constant [6 x i64] [i64 10, i64 20, i64 30, i64 40, i64 50, i64 60]
@arr_mid = internal constant ptr getelementptr inbounds nuw ([6 x i64], ptr @arr, i64 0, i64 4)
@ro_8k = private constant i64 12345, align 8192
@rw_8k = global i64 67890, align 8192
@bss_8k = global i64 zeroinitializer, align 8192

@p_maps = private constant [16 x i8] c"/proc/self/maps\00"
@p_r = private constant [2 x i8] c"r\00"
@p_rwx = private constant [5 x i8] c"rwxp\00"
@s_hello = private constant [12 x i8] c"hello world\00"
@s_tag = private constant [4 x i8] c"OK:\00"
@fmt = private constant [41 x i8] c"%d %ld %ld %ld %ld %.1f %ld %ld %ld %ld\0A\00"
@f_va0 = private constant [6 x i8] c"V0:%d\00"
@f_va10 = private constant [56 x i8] c" V10:%.1f %.1f %.1f %.1f %.1f %.1f %.1f %.1f %.1f %.1f\0A\00"

define internal i64 @helper(i64 %x) {
entry:
  %r = add i64 %x, 100
  ret i64 %r
}

; Entry icmp result %c is also consumed in %slow; shrink-wrap must NOT skip %c!
define internal i64 @shrink_live_cmp(i64 %n) {
entry:
  %c = icmp sle i64 %n, 1
  br i1 %c, label %fast, label %slow
fast:
  ret i64 %n
slow:
  %r = call i64 @helper(i64 %n)
  %z = select i1 %c, i64 999999, i64 7
  %out = add i64 %r, %z
  ret i64 %out
}

define internal %Five @gen5(i64 %x) {
entry:
  %a = add i64 %x, 1
  %b = sitofp i64 %x to double
  %c = add i64 %x, 2
  %d = fadd double %b, 0.5
  %e = add i64 %x, 3
  %t0 = insertvalue %Five undef, i64 %a, 0
  %t1 = insertvalue %Five %t0, double %b, 1
  %t2 = insertvalue %Five %t1, i64 %c, 2
  %t3 = insertvalue %Five %t2, double %d, 3
  %t4 = insertvalue %Five %t3, i64 %e, 4
  ret %Five %t4
}

define i32 @main() {
entry:
  ; 1. External global ptr (@stdout) + fprintf
  %out = load ptr, ptr @stdout
  %nw = call i32 (ptr, ptr, ...) @fprintf(ptr %out, ptr @s_tag)
  call i32 @fflush(ptr %out)

  ; 2. W^X check via /proc/self/maps (zero rwxp mappings)
  %fp = call ptr @fopen(ptr @p_maps, ptr @p_r)
  %buf = alloca [512 x i8], align 16
  br label %loop
loop:
  %rwx = phi i32 [ 0, %entry ], [ %rwx2, %body ]
  %line = call ptr @fgets(ptr %buf, i32 512, ptr %fp)
  %eof = icmp eq ptr %line, null
  br i1 %eof, label %after_maps, label %body
body:
  %hit = call ptr @strstr(ptr %buf, ptr @p_rwx)
  %is_hit = icmp ne ptr %hit, null
  %inc = zext i1 %is_hit to i32
  %rwx2 = add i32 %rwx, %inc
  br label %loop
after_maps:
  call i32 @fclose(ptr %fp)

  ; 3. Constant GEP `inbounds nuw` + negative offset
  %pmid = load ptr, ptr @arr_mid
  %v4 = load i64, ptr %pmid
  %v2 = load i64, ptr getelementptr (i64, ptr getelementptr inbounds ([6 x i64], ptr @arr, i64 0, i64 4), i64 -2)
  %gep_sum = add i64 %v4, %v2

  ; 4. Shrink-wrap live icmp regression
  %s0 = call i64 @shrink_live_cmp(i64 0)
  %s5 = call i64 @shrink_live_cmp(i64 5)
  %sh_sum = add i64 %s0, %s5

  ; 5. 5-register multi-return with dead leaves (0,1) under GPR pressure
  %g0 = add i64 10, 1
  %g1 = add i64 10, 2
  %g2 = add i64 10, 3
  %g3 = add i64 10, 4
  %g4 = add i64 10, 5
  %g5 = add i64 10, 6
  %r5 = call %Five @gen5(i64 100)
  %r5_c = extractvalue %Five %r5, 2
  %r5_d = extractvalue %Five %r5, 3
  %r5_e = extractvalue %Five %r5, 4
  %ga = add i64 %g0, %g1
  %gb = add i64 %g2, %g3
  %gc = add i64 %g4, %g5
  %gd = add i64 %ga, %gb
  %ge = add i64 %gd, %gc
  %five_i = add i64 %ge, %r5_c

  ; 6. Over-aligned 8192B sections
  store i64 111, ptr @bss_8k
  %a8 = load i64, ptr @ro_8k
  %b8 = load i64, ptr @rw_8k
  %c8 = load i64, ptr @bss_8k
  %pa = ptrtoint ptr @ro_8k to i64
  %pb = ptrtoint ptr @rw_8k to i64
  %pc = ptrtoint ptr @bss_8k to i64
  %ma = and i64 %pa, 8191
  %mb = and i64 %pb, 8191
  %mc = and i64 %pc, 8191
  %m01 = or i64 %ma, %mb
  %mall = or i64 %m01, %mc
  %al_ok = icmp eq i64 %mall, 0
  %al_i = zext i1 %al_ok to i64
  %sum8 = add i64 %a8, %b8
  %sum8b = add i64 %sum8, %c8

  ; 7. External function pointer only (@strlen)
  %fn_len = load ptr, ptr @g_strlen
  %slen = call i64 %fn_len(ptr @s_hello)
  %eq_len = icmp eq ptr %fn_len, @strlen
  %bonus = select i1 %eq_len, i64 100, i64 0
  %len_tot = add i64 %slen, %bonus

  %nw64 = sext i32 %nw to i64
  call i32 (ptr, ...) @printf(ptr @fmt, i32 %rwx, i64 %nw64, i64 %gep_sum, i64 %sh_sum,
                              i64 %five_i, double %r5_d, i64 %r5_e, i64 %al_i, i64 %sum8b, i64 %len_tot)

  ; 8. Indirect varargs with 0 and 10 doubles
  %pfn = load ptr, ptr @g_printf
  call i32 (ptr, ...) %pfn(ptr @f_va0, i32 7)
  call i32 (ptr, ...) %pfn(ptr @f_va10, double 1.0, double 2.0, double 3.0, double 4.0,
                           double 5.0, double 6.0, double 7.0, double 8.0, double 9.0, double 10.0)
  ret i32 0
}
