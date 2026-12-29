// The same U64 wrapping recurrences, input contract, and observable result.
fn affine(rounds: i64, mut value: u64) -> u64 {
    for _ in 0..rounds {
        value = value.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
    }
    value
}
fn fibonacci(rounds: i64, seed: u64) -> u64 {
    let (mut a, mut b) = (seed, seed ^ 1140071481932319848);
    for _ in 0..rounds {
        (a, b) = (b, a.wrapping_add(b));
    }
    b
}
fn main() {
    let args: Vec<String> = std::env::args().collect();
    let rounds: i64 = args[2].parse().unwrap();
    let seed: u64 = args[3].parse().unwrap();
    let result = match args[1].as_str() {
        "affine" => affine(rounds, seed),
        "fibonacci" => fibonacci(rounds, seed),
        _ => panic!("choose affine or fibonacci"),
    };
    println!("{result}");
}
