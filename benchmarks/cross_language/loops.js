function sieve(n) {
    const composite = new Uint8Array(n);
    for (let p = 2; p * p < n; p++) {
        if (!composite[p]) {
            for (let j = p * p; j < n; j += p) composite[j] = 1;
        }
    }
    let total = 0;
    for (let i = 2; i < n; i++) {
        if (!composite[i]) total += i;
    }
    return total;
}

function mandelbrot(n) {
    let total = 0;
    for (let row = 0; row < n; row++) {
        const cy = 2 * row / n - 1;
        for (let col = 0; col < n; col++) {
            const cx = 3 * col / n - 2;
            let x = 0, y = 0, k = 0;
            while (k < 80 && x*x + y*y <= 4) {
                const nextX = x*x - y*y + cx;
                y = 2*x*y + cy;
                x = nextX;
                k++;
            }
            total += k;
        }
    }
    return total;
}

const n = Number(process.argv[3]);
console.log(process.argv[2] === "sieve" ? sieve(n) : mandelbrot(n));
