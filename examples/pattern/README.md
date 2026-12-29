# Pattern — a line-oriented regex engine

A Thompson NFA matcher written as an ordinary Thea application. It parses a
regular-expression subset, compiles it to an immutable NFA, and prints the
lines that match, grep-style.

From the repository root, after `make`:

```sh
./build/thea compile examples/pattern/main.th build/pattern
./build/pattern '^ap' examples/pattern/samples/words.txt
./build/pattern 'ERROR' examples/pattern/samples/log.txt
./build/pattern '[a-z.+]+@[a-z.]+' examples/pattern/samples/mail.txt build/mail.report
```

The fruit list with `^ap` prints:

```text
apple
apricot
apple pie
=== 3 matching lines ===
```

## Language

Matching is on UTF-8 bytes, one file line at a time. No matching lines
exits 1; a match exits 0. Supported syntax:

- literals, `.` (any byte except newline), `*`, `+`, `?`
- counted `a{n}`, `a{n,}`, `a{n,m}` with n, m ≤ 64
- `a|b`, `(...)`, `(?:...)`
- `^`, `$`, `\b`, `\B`
- classes `[abc]`, `[a-z]`, `[^...]`, with `]` literal at the start
- `\d \D \s \S \w \W`, `\n \t \r`, `\xHH`

Lookaround, flags, named groups, lazy `*?`/`+?`/`??`, and counted repeats
above 64 are rejected with a diagnostic. There are no capturing groups; a
line either matches or it does not.

The matcher is a Thompson NFA, so nested `+` is linear in the line length
and the number of states. It is not Python's backtracking engine.

## Files

- `main.th`: CLI, file I/O, optional report path.
- `syntax.th`: regex AST.
- `parse.th`: recursive-descent parser, including counted repeats and classes.
- `nfa.th`: continuation-passing compile to an immutable state list.
- `match.th`: epsilon-closure simulation.
- `samples/`: words, logs, mail, and code haystacks.
- `verify.py`: Python `re` (ASCII) as an independent oracle.
- `repros/`: small regression cases for the language features used here.

## Verification

```sh
python3 examples/pattern/verify.py
```

The verifier checks 96 unit cases and eight file searches against Python's
ASCII regex engine. It also checks ten diagnostics and a backtracking case.
