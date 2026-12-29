fn sieve(n: usize) -> usize {
    let mut composite = vec![0u8; n];
    let mut p = 2;
    while p * p < n {
        if composite[p] == 0 {
            let mut j = p * p;
            while j < n {
                composite[j] = 1;
                j += p;
            }
        }
        p += 1;
    }
    let mut total = 0;
    for i in 2..n {
        if composite[i] == 0 {
            total += i;
        }
    }
    total
}

fn mandelbrot(n: usize) -> usize {
    let mut total = 0;
    for row in 0..n {
        let cy = 2.0 * row as f64 / n as f64 - 1.0;
        for col in 0..n {
            let cx = 3.0 * col as f64 / n as f64 - 2.0;
            let (mut x, mut y) = (0.0, 0.0);
            let mut k = 0;
            while k < 80 && x * x + y * y <= 4.0 {
                (x, y) = (x * x - y * y + cx, 2.0 * x * y + cy);
                k += 1;
            }
            total += k;
        }
    }
    total
}

fn main() {
    let args: Vec<_> = std::env::args().collect();
    let n = args[2].parse().unwrap();
    println!(
        "{}",
        if args[1] == "sieve" {
            sieve(n)
        } else {
            mandelbrot(n)
        }
    );
}
