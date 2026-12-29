#![no_std]

#[no_mangle]
pub unsafe extern "C" fn retag(base: u64, count: i64) {
    let p = base as *mut u64;
    for i in 0..count {
        let entry = p.add(i as usize).read_volatile();
        p.add(i as usize).write_volatile((entry & !(1_u64 << 59)) | (1_u64 << 60));
    }
}
