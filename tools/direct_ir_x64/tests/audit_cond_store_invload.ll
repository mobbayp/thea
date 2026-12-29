; Regression #2: store->!invariant.load must NOT forward across intervening call or conditional overwrite!
target triple = "x86_64-pc-windows-msvc"

declare void @thea_ll_print_i64(i64)
declare ptr @thea_ll_alloc(i64)

define internal void @mutate_ptr(ptr %p) {
entry:
  store i64 222, ptr %p, align 8
  ret void
}

define internal i64 @test_cond_store(i64 %flag) {
entry:
  %p1 = call ptr @thea_ll_alloc(i64 16)
  store i64 111, ptr %p1, align 8
  call void @mutate_ptr(ptr %p1)
  %v1 = load i64, ptr %p1, align 8, !invariant.load !0
  call void @thea_ll_print_i64(i64 %v1)

  %p2 = call ptr @thea_ll_alloc(i64 16)
  store i64 333, ptr %p2, align 8
  %c = icmp ne i64 %flag, 0
  br i1 %c, label %overwrite, label %merge
overwrite:
  store i64 444, ptr %p2, align 8
  br label %merge
merge:
  %v2 = load i64, ptr %p2, align 8, !invariant.load !0
  call void @thea_ll_print_i64(i64 %v2)
  ret i64 0
}

define dso_local i32 @main(i32 %argc, ptr %argv) {
entry:
  %r = call i64 @test_cond_store(i64 1)
  ret i32 0
}

!0 = !{}
