#!/usr/bin/env python3
"""Plain CPython reference for the fixed dense-matrix workload."""

SIZE = 32
ITERATIONS = 20_000


def multiply(left: list[float], right: list[float]) -> list[float]:
    output = [0.0] * (SIZE * SIZE)
    for row in range(SIZE):
        left_row = row * SIZE
        for column in range(SIZE):
            total = 0.0
            for inner in range(SIZE):
                total += left[left_row + inner] * right[inner * SIZE + column]
            output[left_row + column] = total
    return output


def main() -> None:
    left = [0.0] * (SIZE * SIZE)
    right = [0.0] * (SIZE * SIZE)
    for row in range(SIZE):
        for column in range(SIZE):
            left[row * SIZE + column] = float(column + 1)
            sign = 0.5 if column % 2 == 0 else -0.5
            right[row * SIZE + column] = sign * float(column + 1)

    checksum = 0.0
    for remaining in range(ITERATIONS, 0, -1):
        output = multiply(left, right)
        checksum += output[(remaining % SIZE) * SIZE + ((remaining * 7) % SIZE)]
    print(f"{checksum:.17g}")


if __name__ == "__main__":
    main()
