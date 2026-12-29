func sieve(_ n: Int) -> Int {
    var composite = [UInt8](repeating: 0, count: n)
    var p = 2
    while p * p < n {
        if composite[p] == 0 {
            var j = p * p
            while j < n {
                composite[j] = 1
                j += p
            }
        }
        p += 1
    }
    var total = 0
    var i = 2
    while i < n {
        if composite[i] == 0 { total += i }
        i += 1
    }
    return total
}

func mandelbrot(_ n: Int) -> Int {
    var total = 0
    for row in 0..<n {
        let cy = 2.0 * Double(row) / Double(n) - 1.0
        for col in 0..<n {
            let cx = 3.0 * Double(col) / Double(n) - 2.0
            var x = 0.0, y = 0.0, k = 0
            while k < 80 && x*x + y*y <= 4.0 {
                let nextX = x*x - y*y + cx
                y = 2.0*x*y + cy
                x = nextX
                k += 1
            }
            total += k
        }
    }
    return total
}

let n = Int(CommandLine.arguments[2])!
print(CommandLine.arguments[1] == "sieve" ? sieve(n) : mandelbrot(n))
