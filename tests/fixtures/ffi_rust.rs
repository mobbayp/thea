// Independent Rust providers for Thea's existing C ABI. No external crates.
#[no_mangle]
pub extern "C" fn thea_rust_packed(
    a0: i32, a1: i32, a2: i32, a3: i32, a4: i32, a5: i32, a6: i32,
    a7: i32, a8: i32, a9: i32, a10: i32, a11: u32, a12: u64,
) -> i64 {
    a0 as i64 + 2*a1 as i64 + 3*a2 as i64 + 4*a3 as i64 + 5*a4 as i64
        + 6*a5 as i64 + 7*a6 as i64 + 8*a7 as i64 + 9*a8 as i64
        + 10*a9 as i64 + 11*a10 as i64 + 12*a11 as i64 + 13*a12 as i64
}

#[no_mangle]
pub extern "C" fn thea_rust_mixed(
    i0: i64, f0: f64, i1: i64, f1: f64, i2: i64, f2: f64,
    i3: i64, f3: f64, i4: i64, f4: f64, i5: i64, f5: f64,
    i6: i64, f6: f64, i7: i64, f7: f64, i8: i64, f8: f64,
) -> f64 {
    (i0 as f64 + f0) + 2.0*(i1 as f64 + f1) + 3.0*(i2 as f64 + f2)
        + 4.0*(i3 as f64 + f3) + 5.0*(i4 as f64 + f4)
        + 6.0*(i5 as f64 + f5) + 7.0*(i6 as f64 + f6)
        + 8.0*(i7 as f64 + f7) + 9.0*(i8 as f64 + f8)
}

#[no_mangle]
pub extern "C" fn thea_rust_bytes(data: *const u8, length: u64) -> u64 {
    if data.is_null() { return 0; }
    // The caller lends a live buffer for the duration of this C ABI call.
    let values = unsafe { std::slice::from_raw_parts(data, length as usize) };
    values.iter().enumerate().fold(0u64, |sum, (index, value)| {
        sum.wrapping_add((index as u64 + 1).wrapping_mul(*value as u64))
    })
}

#[no_mangle]
pub extern "C" fn thea_rust_floats(data: *const f64, length: u64) -> f64 {
    if data.is_null() { return 0.0; }
    let values = unsafe { std::slice::from_raw_parts(data, length as usize) };
    values.iter().enumerate().map(|(index, value)| (index + 1) as f64 * value).sum()
}

#[no_mangle]
pub extern "C" fn thea_rust_i32(value: i32) -> i32 {
    value.wrapping_neg()
}
