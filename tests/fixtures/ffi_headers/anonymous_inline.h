typedef struct { int value; double number; } Anonymous;
static inline Anonymous adjust(Anonymous input) { input.value += 2; return input; }
