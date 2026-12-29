# Datalog engine — a larger Thea program

A 1,200-line, eight-module Datalog engine written as an ordinary Thea
application. It lexes a Prolog-shaped subset, checks range restriction,
evaluates rules bottom-up with unification, and prints substitutions.

From the repository root, after `make`:

```sh
./build/thea compile examples/datalog/main.th build/datalog
./build/datalog examples/datalog/family.dl
./build/datalog examples/datalog/company.dl "staffed_under(ada, X, web)"
./build/datalog examples/datalog/graph.dl "" build/graph-plan.txt
```

The included family tree prints:

```text
?- ancestor(alice, X).
X = bob
X = carol
X = dan
X = eve
X = fay
X = gail
6 answers
```

## Language

Facts, rules, and queries:

```text
parent(alice, bob).
ancestor(X, Y) :- parent(X, Y).
ancestor(X, Z) :- parent(X, Y), ancestor(Y, Z).
?- ancestor(alice, X).
```

- Variables start with an uppercase letter or `_`. A lone `_` is anonymous.
- Numbers, quoted strings, compound terms, and `[1, 2|T]` lists are terms.
- Comments are `%`, `#`, or `//` to end of line.
- `lt/2` and `neq/2` are body-only built-ins. Heads cannot define them.
- A fact must be ground. Every head variable must appear in a non-built-in
  body atom.

Evaluation is naive bottom-up saturation with occurs-check unification, then
joins the query against the materialized facts. Duplicate answers are dropped.
There is no negation, no `is`/arithmetic, and no tabling. Derived terms deeper
than 32 and programs that pass 10,000 rounds or 20,000 facts are cut off.

## Files

- `main.th`: CLI, file I/O, optional query override, optional report path.
- `syntax.th`: terms, atoms, rules, substitutions.
- `lex.th`, `parse.th`: tokens and recursive-descent parsing.
- `unify.th`: dereference, occurs check, apply.
- `solve.th`: predicate relations, naive saturation, query joins.
- `render.th`: list pretty-printing and sorted substitutions.
- `util.th`: string order and string merge-sort; `lists.sort` is Int-only.
- `family.dl`, `graph.dl`, `bom.dl`, `types.dl`, `lists.dl`, `company.dl`,
  `grow.dl`: sample programs.
- `verify.py`: independent Python engine used as an oracle.
- `repros/`: small regression cases for the language features used here.

## Verification

```sh
python3 examples/datalog/verify.py
```

The verifier compares all seven sample reports and a generated 32-edge
chain with an independent Python evaluator. It also tests a malformed query.
