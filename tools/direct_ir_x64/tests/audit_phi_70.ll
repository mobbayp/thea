; Regression #4: 70 simultaneous PHIs in a single merge block (> old 64 cap!)
target triple = "x86_64-pc-windows-msvc"

declare void @thea_ll_print_i64(i64)

define internal i64 @test_70_phis(i64 %cond) {
entry:
  %c = icmp ne i64 %cond, 0
  br i1 %c, label %t, label %f
t:
  br label %merge
f:
  br label %merge
merge:
  %p0 = phi i64 [ 1, %t ], [ 10, %f ]
  %p1 = phi i64 [ 2, %t ], [ 20, %f ]
  %p2 = phi i64 [ 3, %t ], [ 30, %f ]
  %p3 = phi i64 [ 4, %t ], [ 40, %f ]
  %p4 = phi i64 [ 5, %t ], [ 50, %f ]
  %p5 = phi i64 [ 6, %t ], [ 60, %f ]
  %p6 = phi i64 [ 7, %t ], [ 70, %f ]
  %p7 = phi i64 [ 8, %t ], [ 80, %f ]
  %p8 = phi i64 [ 9, %t ], [ 90, %f ]
  %p9 = phi i64 [ 10, %t ], [ 100, %f ]
  %p10 = phi i64 [ 11, %t ], [ 110, %f ]
  %p11 = phi i64 [ 12, %t ], [ 120, %f ]
  %p12 = phi i64 [ 13, %t ], [ 130, %f ]
  %p13 = phi i64 [ 14, %t ], [ 140, %f ]
  %p14 = phi i64 [ 15, %t ], [ 150, %f ]
  %p15 = phi i64 [ 16, %t ], [ 160, %f ]
  %p16 = phi i64 [ 17, %t ], [ 170, %f ]
  %p17 = phi i64 [ 18, %t ], [ 180, %f ]
  %p18 = phi i64 [ 19, %t ], [ 190, %f ]
  %p19 = phi i64 [ 20, %t ], [ 200, %f ]
  %p20 = phi i64 [ 21, %t ], [ 210, %f ]
  %p21 = phi i64 [ 22, %t ], [ 220, %f ]
  %p22 = phi i64 [ 23, %t ], [ 230, %f ]
  %p23 = phi i64 [ 24, %t ], [ 240, %f ]
  %p24 = phi i64 [ 25, %t ], [ 250, %f ]
  %p25 = phi i64 [ 26, %t ], [ 260, %f ]
  %p26 = phi i64 [ 27, %t ], [ 270, %f ]
  %p27 = phi i64 [ 28, %t ], [ 280, %f ]
  %p28 = phi i64 [ 29, %t ], [ 290, %f ]
  %p29 = phi i64 [ 30, %t ], [ 300, %f ]
  %p30 = phi i64 [ 31, %t ], [ 310, %f ]
  %p31 = phi i64 [ 32, %t ], [ 320, %f ]
  %p32 = phi i64 [ 33, %t ], [ 330, %f ]
  %p33 = phi i64 [ 34, %t ], [ 340, %f ]
  %p34 = phi i64 [ 35, %t ], [ 350, %f ]
  %p35 = phi i64 [ 36, %t ], [ 360, %f ]
  %p36 = phi i64 [ 37, %t ], [ 370, %f ]
  %p37 = phi i64 [ 38, %t ], [ 380, %f ]
  %p38 = phi i64 [ 39, %t ], [ 390, %f ]
  %p39 = phi i64 [ 40, %t ], [ 400, %f ]
  %p40 = phi i64 [ 41, %t ], [ 410, %f ]
  %p41 = phi i64 [ 42, %t ], [ 420, %f ]
  %p42 = phi i64 [ 43, %t ], [ 430, %f ]
  %p43 = phi i64 [ 44, %t ], [ 440, %f ]
  %p44 = phi i64 [ 45, %t ], [ 450, %f ]
  %p45 = phi i64 [ 46, %t ], [ 460, %f ]
  %p46 = phi i64 [ 47, %t ], [ 470, %f ]
  %p47 = phi i64 [ 48, %t ], [ 480, %f ]
  %p48 = phi i64 [ 49, %t ], [ 490, %f ]
  %p49 = phi i64 [ 50, %t ], [ 500, %f ]
  %p50 = phi i64 [ 51, %t ], [ 510, %f ]
  %p51 = phi i64 [ 52, %t ], [ 520, %f ]
  %p52 = phi i64 [ 53, %t ], [ 530, %f ]
  %p53 = phi i64 [ 54, %t ], [ 540, %f ]
  %p54 = phi i64 [ 55, %t ], [ 550, %f ]
  %p55 = phi i64 [ 56, %t ], [ 560, %f ]
  %p56 = phi i64 [ 57, %t ], [ 570, %f ]
  %p57 = phi i64 [ 58, %t ], [ 580, %f ]
  %p58 = phi i64 [ 59, %t ], [ 590, %f ]
  %p59 = phi i64 [ 60, %t ], [ 600, %f ]
  %p60 = phi i64 [ 61, %t ], [ 610, %f ]
  %p61 = phi i64 [ 62, %t ], [ 620, %f ]
  %p62 = phi i64 [ 63, %t ], [ 630, %f ]
  %p63 = phi i64 [ 64, %t ], [ 640, %f ]
  %p64 = phi i64 [ 65, %t ], [ 650, %f ]
  %p65 = phi i64 [ 66, %t ], [ 660, %f ]
  %p66 = phi i64 [ 67, %t ], [ 670, %f ]
  %p67 = phi i64 [ 68, %t ], [ 680, %f ]
  %p68 = phi i64 [ 69, %t ], [ 690, %f ]
  %p69 = phi i64 [ 70, %t ], [ 700, %f ]
  %s0 = add i64 %p0, %p1
  %s1 = add i64 %s0, %p2
  %s2 = add i64 %s1, %p3
  %s3 = add i64 %s2, %p4
  %s4 = add i64 %s3, %p5
  %s5 = add i64 %s4, %p6
  %s6 = add i64 %s5, %p7
  %s7 = add i64 %s6, %p8
  %s8 = add i64 %s7, %p9
  %s9 = add i64 %s8, %p10
  %s10 = add i64 %s9, %p11
  %s11 = add i64 %s10, %p12
  %s12 = add i64 %s11, %p13
  %s13 = add i64 %s12, %p14
  %s14 = add i64 %s13, %p15
  %s15 = add i64 %s14, %p16
  %s16 = add i64 %s15, %p17
  %s17 = add i64 %s16, %p18
  %s18 = add i64 %s17, %p19
  %s19 = add i64 %s18, %p20
  %s20 = add i64 %s19, %p21
  %s21 = add i64 %s20, %p22
  %s22 = add i64 %s21, %p23
  %s23 = add i64 %s22, %p24
  %s24 = add i64 %s23, %p25
  %s25 = add i64 %s24, %p26
  %s26 = add i64 %s25, %p27
  %s27 = add i64 %s26, %p28
  %s28 = add i64 %s27, %p29
  %s29 = add i64 %s28, %p30
  %s30 = add i64 %s29, %p31
  %s31 = add i64 %s30, %p32
  %s32 = add i64 %s31, %p33
  %s33 = add i64 %s32, %p34
  %s34 = add i64 %s33, %p35
  %s35 = add i64 %s34, %p36
  %s36 = add i64 %s35, %p37
  %s37 = add i64 %s36, %p38
  %s38 = add i64 %s37, %p39
  %s39 = add i64 %s38, %p40
  %s40 = add i64 %s39, %p41
  %s41 = add i64 %s40, %p42
  %s42 = add i64 %s41, %p43
  %s43 = add i64 %s42, %p44
  %s44 = add i64 %s43, %p45
  %s45 = add i64 %s44, %p46
  %s46 = add i64 %s45, %p47
  %s47 = add i64 %s46, %p48
  %s48 = add i64 %s47, %p49
  %s49 = add i64 %s48, %p50
  %s50 = add i64 %s49, %p51
  %s51 = add i64 %s50, %p52
  %s52 = add i64 %s51, %p53
  %s53 = add i64 %s52, %p54
  %s54 = add i64 %s53, %p55
  %s55 = add i64 %s54, %p56
  %s56 = add i64 %s55, %p57
  %s57 = add i64 %s56, %p58
  %s58 = add i64 %s57, %p59
  %s59 = add i64 %s58, %p60
  %s60 = add i64 %s59, %p61
  %s61 = add i64 %s60, %p62
  %s62 = add i64 %s61, %p63
  %s63 = add i64 %s62, %p64
  %s64 = add i64 %s63, %p65
  %s65 = add i64 %s64, %p66
  %s66 = add i64 %s65, %p67
  %s67 = add i64 %s66, %p68
  %s68 = add i64 %s67, %p69
  ret i64 %s68
}

define dso_local i32 @main(i32 %argc, ptr %argv) {
entry:
  ; sum(1..70) = 2485, sum(10..700 step 10) = 24850
  %r1 = call i64 @test_70_phis(i64 1)
  call void @thea_ll_print_i64(i64 %r1)
  %r0 = call i64 @test_70_phis(i64 0)
  call void @thea_ll_print_i64(i64 %r0)
  ret i32 0
}
