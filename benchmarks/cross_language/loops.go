package main

import (
	"fmt"
	"os"
	"strconv"
)

func sieve(n int) int {
	composite := make([]byte, n)
	for p := 2; p*p < n; p++ {
		if composite[p] == 0 {
			for j := p * p; j < n; j += p {
				composite[j] = 1
			}
		}
	}
	total := 0
	for i := 2; i < n; i++ {
		if composite[i] == 0 {
			total += i
		}
	}
	return total
}

func mandelbrot(n int) int {
	total := 0
	for row := 0; row < n; row++ {
		cy := 2.0*float64(row)/float64(n) - 1.0
		for col := 0; col < n; col++ {
			cx := 3.0*float64(col)/float64(n) - 2.0
			x, y := 0.0, 0.0
			k := 0
			// Explicit rounding prevents architecture-dependent FMA contraction.
			for k < 80 && float64(x*x)+float64(y*y) <= 4.0 {
				x, y = float64(x*x)-float64(y*y)+cx, float64(2.0*x*y)+cy
				k++
			}
			total += k
		}
	}
	return total
}

func main() {
	n, err := strconv.Atoi(os.Args[2])
	if err != nil {
		panic(err)
	}
	if os.Args[1] == "sieve" {
		fmt.Println(sieve(n))
	} else {
		fmt.Println(mandelbrot(n))
	}
}
