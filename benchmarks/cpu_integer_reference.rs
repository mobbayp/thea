// Match Thea's wrapping U64 arithmetic and dynamic input exactly.
fn main() {
    let args: Vec<String> = std::env::args().collect();
    let rounds: i64 = args[1].parse().unwrap();
    let mut value: u64 = args[2].parse().unwrap();
    for _ in 0..rounds {
        value ^= value << 13;
        value ^= value >> 7;
        value ^= value << 17;
    }
    println!("{value}");
}
