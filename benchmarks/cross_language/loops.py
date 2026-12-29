import sys


def sieve(n):
    composite = bytearray(n)
    p = 2
    while p * p < n:
        if not composite[p]:
            for j in range(p * p, n, p):
                composite[j] = 1
        p += 1
    return sum(i for i in range(2, n) if not composite[i])


def mandelbrot(n):
    total = 0
    for row in range(n):
        cy = 2.0 * row / n - 1.0
        for col in range(n):
            cx = 3.0 * col / n - 2.0
            x = y = 0.0
            k = 0
            while k < 80 and x*x + y*y <= 4.0:
                x, y = x*x - y*y + cx, 2.0*x*y + cy
                k += 1
            total += k
    return total


if __name__ == "__main__":
    run = sieve if sys.argv[1] == "sieve" else mandelbrot
    print(run(int(sys.argv[2])))
