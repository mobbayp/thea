#include <cstdio>
#include <vector>

namespace {
constexpr int size = 32;
constexpr int iterations = 20000;

[[gnu::noinline]]
void multiply(const std::vector<double>& left,
              const std::vector<double>& right,
              std::vector<double>& output) {
  for (int row = 0; row < size; ++row) {
    for (int column = 0; column < size; ++column) {
      double total = 0.0;
      for (int inner = 0; inner < size; ++inner) {
        total += left[row * size + inner] * right[inner * size + column];
      }
      output[row * size + column] = total;
    }
  }
}
}  // namespace

int main() {
  std::vector<double> left(size * size);
  std::vector<double> right(size * size);
  for (int row = 0; row < size; ++row) {
    for (int column = 0; column < size; ++column) {
      left[row * size + column] = static_cast<double>(column + 1);
      right[row * size + column] =
          (column % 2 == 0 ? 0.5 : -0.5) * static_cast<double>(column + 1);
    }
  }

  double checksum = 0.0;
  for (int remaining = iterations; remaining > 0; --remaining) {
    std::vector<double> output(size * size);
    multiply(left, right, output);
    checksum += output[(remaining % size) * size + ((remaining * 7) % size)];
  }
  std::printf("%.17g\n", checksum);
}
