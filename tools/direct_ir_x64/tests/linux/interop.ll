; This object deliberately exports functions without defining main.
; Both the caller and the callback are compiled separately from interop.c.
target triple = "x86_64-unknown-linux-gnu"

%Large = type {i64, i64, i64, i64}
@seed = external global i64
@ext_nums = external global [4 x i64]
@ext_ptr = global ptr getelementptr inbounds ([4 x i64], ptr @ext_nums, i64 0, i64 2)
declare {i64, double} @callback(i64, double, i64, double, i64, double, i64, double,
                               i64, double, i64, double, i64, double, double, double)

define {double, i64} @exchange({double, i64} %first, i64 %b, double %y, i64 %c, double %z,
                              i64 %d, double %u, i64 %e, double %v, i64 %f, double %w,
                              i64 %g, double %p, double %q, double %r) {
entry:
  %x = extractvalue {double, i64} %first, 0
  %a = extractvalue {double, i64} %first, 1
  %k = load i64, ptr @seed
  %t = call {i64, double} @callback(i64 %g, double %r, i64 %f, double %q, i64 %e, double %p,
                                    i64 %d, double %w, i64 %c, double %v, i64 %b, double %u,
                                    i64 %a, double %z, double %y, double %x)
  %i = extractvalue {i64, double} %t, 0
  %j = extractvalue {i64, double} %t, 1
  %sum = add i64 %i, %k
  %val = fadd double %j, %x
  %lo = insertvalue {double, i64} undef, double %val, 0
  %out = insertvalue {double, i64} %lo, i64 %sum, 1
  ret {double, i64} %out
}

; Hidden result pointer in RDI forces the last ordinary argument onto the stack.
define %Large @large(i64 %a, i64 %b, i64 %c, i64 %d, i64 %e, i64 %f) {
entry:
  %ab = add i64 %a, %b
  %cd = add i64 %c, %d
  %t = insertvalue %Large undef, i64 %ab, 0
  %u = insertvalue %Large %t, i64 %cd, 1
  %v = insertvalue %Large %u, i64 %e, 2
  %w = insertvalue %Large %v, i64 %f, 3
  ret %Large %w
}

; The result buffer is already explicit, so the lowering must not add another.
define void @explicit_result(ptr noalias sret(%Large) align 8 %out, i64 %x) {
entry:
  %v = call %Large @large(i64 1, i64 2, i64 3, i64 4, i64 5, i64 %x)
  store %Large %v, ptr %out, align 8
  ret void
}

; SysV ABI _Bool (i1): bits 8..63 of incoming register are unspecified.
define i64 @bool_branch(i1 %flag) {
entry:
  br i1 %flag, label %yes, label %no
yes:
  ret i64 111
no:
  ret i64 222
}

define i64 @bool_select(i1 %flag) {
entry:
  %r = select i1 %flag, i64 333, i64 444
  ret i64 %r
}

; External global array with constant GEP offset in both global init and code.
define i64 @read_ext_gep() {
entry:
  %p2 = load ptr, ptr @ext_ptr
  %v2 = load i64, ptr %p2
  %v3 = load i64, ptr getelementptr inbounds ([4 x i64], ptr @ext_nums, i64 0, i64 3)
  %v0 = load i64, ptr @ext_nums
  %s1 = add i64 %v0, %v2
  %s2 = add i64 %s1, %v3
  ret i64 %s2
}
