#![no_std]

#[no_mangle]
pub unsafe extern "C" fn copy_bytes(dst: u64, src: u64, count: u64) {
    let out = dst as *mut u8;
    let input = src as *const u8;
    for i in 0..count {
        out.add(i as usize).write_volatile(input.add(i as usize).read_volatile());
    }
}
