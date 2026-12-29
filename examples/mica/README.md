# Mica — a compiler written in Thea

Mica is a typed source language, optimizing compiler, bytecode verifier, and
virtual machine implemented as a multi-module Thea application.

From the repository root:

```sh
make
./build/thea compile examples/mica/main.th build/mica
./build/mica examples/mica/programs/showcase.mica
./build/mica --check examples/mica/programs/showcase.mica
./build/mica --dump examples/mica/programs/showcase.mica
python3 examples/mica/verify.py
```

The verifier builds Mica with and without optimization and compares the
showcase results against Python. Both builds must agree on disassembly
and diagnostics and reject malformed bytecode.

## Pipeline

```text
Mica text
  -> byte lexer with source positions
  -> precedence parser and recursive AST
  -> static name/type/arity/return analysis
  -> constant and short-circuit optimization
  -> stack bytecode with resolved labels and local slots
  -> mutable worklist control-flow/stack verifier
  -> fuel-bounded bytecode VM
```

- `syntax.th` owns tokens, scalar types, recursive expressions/statements,
  functions, and programs.
- `lex.th` recognizes comments, escaped strings, integers, names, punctuation,
  and one- or two-byte operators.
- `parse.th` is a recursive-descent parser with conventional operator
  precedence and recoverable diagnostics.
- `analyze.th` checks declarations, calls, operators, lexical locals,
  assignments, conditions, and all-path returns.
- `optimize.th` folds safe scalar constants, prunes constant branches, and
  preserves lazy `&&` / `||`.
- `compile.th` allocates local slots, lowers control flow, resolves labels, and
  emits stack instructions.
- `verify.th` uses Thea `mut`, `while`, and `for` over a worklist. It rejects
  reachable stack underflow, inconsistent merge heights, invalid local/jump
  indices, malformed calls, unknown instructions, and fallthrough without a
  return. This is a stack-height and control-flow verifier; it does not track
  stack value types or local initialization.
- `vm.th` executes calls, recursion, branches, loops, mutation, strings,
  arithmetic, and output with a one-million-instruction limit.
- `render.th` renders diagnostics, output, and deterministic disassembly.
- `main.th` provides run, check, and dump modes with recoverable file input.

## Mica language

Mica has `Int`, `Bool`, and `String`, typed functions, typed local declarations,
assignment, `if`/`else`, `while`, `return`, `print`, function calls, unary
`-`/`!`, arithmetic, comparison, equality, and lazy Boolean operators.

```text
fn gcd(left: Int, right: Int) -> Int {
  let a: Int = left;
  let b: Int = right;
  while b != 0 {
    let remainder: Int = a % b;
    set a = b;
    set b = remainder;
  }
  return a;
}

fn main() -> Int {
  print gcd(1071, 462);
  return 0;
}
```

Bindings are function-local and cannot be shadowed while visible. Branch-local
bindings do not escape. `main` takes no parameters and returns the process
status as `Int`. Runtime output is line-oriented. The VM catches division,
remainder, and negation faults; other checked-Int overflow currently terminates
through Thea's own checked arithmetic. Mica has no arrays, user-defined data
types, closures, modules, or separate bytecode artifact format.

## Compiler defects exposed

The verifier's first mutable diagnostic list produced a valid Thea pattern:

```thea
mut errors = []
if failed
  errors = errors + ["bad"]
```

Thea rejected it with `type mismatch: List[String] and Int`. A reduced
six-line reproducer showed that a no-`else` block `if` forced every body into
the established Int-valued form. That form remains compatible: all-Int open
conditionals still produce the selected value or `0`. When an open `if`/`elif`
chain cannot have one Int type, the checker now treats it as `Unit`, and
lowering explicitly normalizes every selected branch to `()` after evaluating
and discarding its final value. Regression cases include
List and String assignments, direct discarded String values, true/false paths,
an open non-Int `elif` chain, and the existing all-Int behavior.

The AST preserves the distinction between `elif` and an explicit `else`
containing a nested `if`.
