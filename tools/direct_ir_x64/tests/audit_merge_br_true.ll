; Regression #1: false edge merging into br_true must NOT prove nonneg[i]!
; Starting at INT64_MAX - 1 with ub=0: slt is false -> alt -> merges into body -> wraps to INT64_MIN!
target triple = "x86_64-pc-windows-msvc"

declare void @thea_ll_print_i64(i64)
declare void @thea_ll_print_bool(i32)

define internal i64 @test_wrap(i64 %ub) {
entry:
  br label %hdr
hdr:
  %i = phi i64 [ 9223372036854775806, %entry ], [ %inext, %body ]
  %steps = phi i64 [ 0, %entry ], [ %snext, %body ]
  %done = icmp sge i64 %steps, 3
  br i1 %done, label %exit, label %chk
chk:
  %c = icmp slt i64 %i, %ub
  br i1 %c, label %body, label %alt
alt:
  br label %body
body:
  %is_neg = icmp slt i64 %i, 0
  %zb = zext i1 %is_neg to i32
  call void @thea_ll_print_bool(i32 %zb)
  %inext = add i64 %i, 1
  %snext = add i64 %steps, 1
  br label %hdr
exit:
  ret i64 %i
}

define dso_local i32 @main(i32 %argc, ptr %argv) {
entry:
  %r = call i64 @test_wrap(i64 0)
  call void @thea_ll_print_i64(i64 %r)
  ret i32 0
}
