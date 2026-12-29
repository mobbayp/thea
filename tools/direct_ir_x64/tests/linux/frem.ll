; Exercise frem double (fmod) and frem float (fmodf), including swapped
; argument registers (XMM0 <-> XMM1 cycle) and values live across the call.
target triple = "x86_64-unknown-linux-gnu"

declare i32 @printf(ptr, ...)
@fmt = private constant [25 x i8] c"%.3f %.3f %.3f %.3f\0A\00\00\00\00\00"

define internal double @rem_f64_pair(double %a, double %b) {
entry:
  %r1 = frem double %a, %b
  %r2 = frem double %b, %a
  %sum = fadd double %r1, %r2
  ret double %sum
}

define internal float @rem_f32_pair(float %a, float %b) {
entry:
  %r1 = frem float %a, %b
  %r2 = frem float %b, %a
  %sum = fadd float %r1, %r2
  ret float %sum
}

define i32 @main() {
entry:
  %d1 = call double @rem_f64_pair(double 5.5, double 2.0)
  %d2 = frem double -7.25, 2.5
  %f1 = call float @rem_f32_pair(float 7.5, float 2.0)
  %f2 = frem float -5.25, 2.0
  %f1d = fpext float %f1 to double
  %f2d = fpext float %f2 to double
  %n = call i32 (ptr, ...) @printf(ptr @fmt, double %d1, double %d2, double %f1d, double %f2d)
  ret i32 0
}
