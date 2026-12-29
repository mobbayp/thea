#include <stdio.h>
#include <stdlib.h>

enum { SIZE = 32, ITERATIONS = 20000 };

__attribute__((noinline))
static void multiply(const double *left, const double *right, double *output) {
  for (int row = 0; row < SIZE; ++row) {
    for (int column = 0; column < SIZE; ++column) {
      double total = 0.0;
      for (int inner = 0; inner < SIZE; ++inner)
        total += left[row * SIZE + inner] * right[inner * SIZE + column];
      output[row * SIZE + column] = total;
    }
  }
}

int main(void) {
  double left[SIZE * SIZE];
  double right[SIZE * SIZE];
  for (int row = 0; row < SIZE; ++row) {
    for (int column = 0; column < SIZE; ++column) {
      left[row * SIZE + column] = (double)(column + 1);
      right[row * SIZE + column] = (column % 2 == 0 ? 0.5 : -0.5) * (double)(column + 1);
    }
  }
  double checksum = 0.0;
  for (int remaining = ITERATIONS; remaining > 0; --remaining) {
    double *output = malloc(sizeof(double) * SIZE * SIZE);
    if (!output) return 2;
    multiply(left, right, output);
    checksum += output[(remaining % SIZE) * SIZE + ((remaining * 7) % SIZE)];
    free(output);
  }
  printf("%.17g\n", checksum);
  return 0;
}
