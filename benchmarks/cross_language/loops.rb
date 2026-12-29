def sieve(n)
  composite = "\0".b * n
  p = 2
  while p * p < n
    if composite.getbyte(p) == 0
      j = p * p
      while j < n
        composite.setbyte(j, 1)
        j += p
      end
    end
    p += 1
  end
  total = 0
  (2...n).each { |i| total += i if composite.getbyte(i) == 0 }
  total
end

def mandelbrot(n)
  total = 0
  n.times do |row|
    cy = 2.0 * row / n - 1.0
    n.times do |col|
      cx = 3.0 * col / n - 2.0
      x = y = 0.0
      k = 0
      while k < 80 && x*x + y*y <= 4.0
        x, y = x*x - y*y + cx, 2.0*x*y + cy
        k += 1
      end
      total += k
    end
  end
  total
end

n = Integer(ARGV[1])
puts(ARGV[0] == "sieve" ? sieve(n) : mandelbrot(n))
