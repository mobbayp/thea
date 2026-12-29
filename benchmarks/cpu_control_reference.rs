use std::env;

#[inline]
fn step(value: u64, factor: u64, offset: u64) -> u64 {
    value.wrapping_mul(factor).wrapping_add(offset)
}

// Allow the optimizer to inline this helper, just like the Thea release build.
fn opaque_step(value: u64, factor: u64, offset: u64) -> u64 {
    let product = value.wrapping_mul(factor);
    product.wrapping_add(offset)
}

fn main() {
    let args: Vec<String> = env::args().skip(1).collect();
    let rounds: i64 = args[1].parse().unwrap();
    let mut value: u64 = args[2].parse().unwrap();
    let factor = 6_364_136_223_846_793_005u64;
    let offset = 1_442_695_040_888_963_407u64;
    match args[0].as_str() {
        "straight" => {
            for _ in 0..rounds {
                value = value.wrapping_mul(factor).wrapping_add(offset);
            }
        }
        "branches" => {
            for index in 0..rounds {
                value = if index % 2 == 0 {
                    value.wrapping_mul(factor).wrapping_add(offset)
                } else {
                    value.wrapping_mul(2_862_933_555_777_941_757).wrapping_add(3_037_000_493)
                };
            }
        }
        "nested" => {
            for _ in 0..rounds {
                for inner in 0u64..4 {
                    value = value.wrapping_mul(factor).wrapping_add(offset).wrapping_add(inner);
                }
            }
        }
        "helpers" => {
            for _ in 0..rounds {
                value = step(value, factor, offset);
            }
        }
        "calls" => {
            for _ in 0..rounds {
                value = opaque_step(value, factor, offset);
            }
        }
        _ => panic!("unknown CPU control workload"),
    }
    println!("{value}");
}
