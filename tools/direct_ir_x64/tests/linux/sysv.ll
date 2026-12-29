; Both banks overflow. The first stack integer precedes two more register
; floats. The ninth double follows both stack integers in the overflow area.
target triple = "x86_64-unknown-linux-gnu"

declare i32 @printf(ptr, ...)
@printer = internal global ptr @printf
@total = global i64 zeroinitializer, align 32
@bias = internal global i64 11, align 8
@fmt = private constant [78 x i8] c"%ld %.1f %ld %.1f %ld %.1f %ld %.1f %ld %.1f %ld %.1f %ld %.1f %ld %.1f %.1f\0A\00"
@pair = private constant [12 x i8] c"XX%ld %.1f\0A\00"
@pair_ptr = internal constant ptr getelementptr inbounds ([12 x i8], ptr @pair, i64 0, i64 2)
@integer = private constant [6 x i8] c"X%ld\0A\00"

; The first leaf is unused by the caller. RDX and RCX must both survive.
define internal {i64, i64, i64} @three(i64 %a, i64 %b) {
entry:
  %t = insertvalue {i64, i64, i64} undef, i64 -1, 0
  %u = insertvalue {i64, i64, i64} %t, i64 %a, 1
  %v = insertvalue {i64, i64, i64} %u, i64 %b, 2
  ret {i64, i64, i64} %v
}

define internal {double, i64} @mixed(i64 %a, double %x, i64 %b, double %y, i64 %c, double %z,
                                    i64 %d, double %u, i64 %e, double %v, i64 %f, double %w,
                                    i64 %g, double %p, i64 %h, double %q, double %r) {
entry:
  %fn = load ptr, ptr @printer
  %printed = call i32 (ptr, ...) %fn(ptr @fmt,
      i64 %b, double %y, i64 %c, double %z, i64 %d, double %u, i64 %e, double %v,
      i64 %f, double %w, i64 %g, double %p, i64 %h, double %q, i64 %a, double %x, double %r)
  %sum = add i64 %g, %h
  %extra = load i64, ptr @bias
  %n = add i64 %sum, %extra
  %part = fadd double %p, %q
  %doubled = fadd double %part, %r
  %t = insertvalue {double, i64} undef, double %doubled, 0
  %result = insertvalue {double, i64} %t, i64 %n, 1
  ret {double, i64} %result
}

define i32 @main(i32 %argc, ptr %argv) {
entry:
  %m = call {double, i64} @mixed(
      i64 1, double 1.5, i64 2, double 2.5, i64 3, double 3.5, i64 4, double 4.5,
      i64 5, double 5.5, i64 6, double 6.5, i64 7, double 7.5, i64 8, double 8.5, double 9.5)
  %x = extractvalue {double, i64} %m, 0
  %y = extractvalue {double, i64} %m, 1
  store i64 %y, ptr @total
  %format = load ptr, ptr @pair_ptr
  %one = call i32 (ptr, ...) @printf(ptr %format, i64 %y, double %x)
  %n = load i64, ptr @total
  %fn = load ptr, ptr @printer
  %same = icmp eq ptr %fn, @printf
  %delta = select i1 %same, i64 7, i64 0
  %triple = call {i64, i64, i64} @three(i64 %n, i64 %delta)
  %a = extractvalue {i64, i64, i64} %triple, 1
  %b = extractvalue {i64, i64, i64} %triple, 2
  %sum = add i64 %a, %b
  %none = call i32 (ptr, ...) @printf(ptr getelementptr ([6 x i8], ptr @integer, i64 0, i64 1), i64 %sum)
  ret i32 0
}
