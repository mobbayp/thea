# CPU model checker

A Boolean safety and fair-response model checker written in ordinary Thea. It parses a small
transition-system language, unrolls time into Tseitin CNF, and solves it with
two watched literals, first-UIP conflict learning, nonchronological backjumping,
activity-based decisions, and phase saving. A separate induction query can
establish safety for every reachable step. Fair-liveness queries encode a
finite prefix followed by a repeating loop and check justice plus unanswered
response obligations. The application is 1,101 lines of ordinary Thea.

There is no GPU, SAT library, Python solver, or model-specific compiler builtin
in the executable. Python is the independent test oracle.

## Run

From the repository root, with the native compiler built:

```sh
./build/thea compile examples/model_checker/main.th build/model-checker-cli
./build/model-checker-cli check examples/model_checker/counter.bmc 15
./build/model-checker-cli prove examples/model_checker/arbiter.bmc 1
./build/model-checker-cli prove examples/model_checker/peterson.bmc 1
./build/model-checker-cli check examples/model_checker/peterson-reordered.bmc 6
./build/model-checker-cli prove examples/model_checker/peterson-starvation.bmc 1
./build/model-checker-cli live examples/model_checker/peterson-starvation.bmc 5
./build/model-checker-cli live examples/model_checker/peterson-live.bmc 4
./build/model-checker-cli sat problem.cnf
make test-model-checker
```

`make test-model-checker` builds the native executable and runs the full
Python oracle, including witness replay, liveness, and invalid inputs.
The verification receipt goes to `build/model-checker/verification/`.

## Model language

```text
state occupied = 0
input enter
input leave
next occupied = (occupied | enter) & !leave
assume !(enter & leave)
assert occupied -> !enter
```

Declarations come first, states before inputs. Every state needs one `next`
rule; inputs have no `next` rule and are freely chosen each frame. Initial state
values are `0`, `1`, or `*` for nondeterministic initialization. `assume` and
`assert` may occur multiple times. All next-state rules evaluate simultaneously
against the current frame. Comments begin with `#`.

`fair EXPR` requires that expression infinitely often on an infinite execution
(justice, `GF EXPR`). `response TRIGGER => GOAL` means every trigger eventually
has a goal (`G(trigger -> F goal)`), including a goal at the trigger's own frame.
The `=>` separator is distinct from Boolean implication `->`. A model needs an
assertion or a response; `check`/`prove` require an assertion and `live` requires
a response. Safety checks ignore fairness; liveness queries do not assume that
the safety assertions hold.

Expressions support names, `0`, `1`, parentheses, and these operators, from
tightest to loosest: `!`, `&`, `^`, `|`, `==`/`!=`, `->`. Implication associates
to the right. Parsing reports model line and column, with explicit application
limits of 256 expression tokens and 128 nesting levels.

`sat` accepts standard integer clauses after one `p cnf VARIABLES CLAUSES`
header. Clauses may span lines or share a line; every clause ends in zero.
It checks counts, ranges, and control bytes. Duplicate literals and tautologies
are handled by the solver.

## Answers and soundness boundaries

| Answer | Meaning |
| --- | --- |
| `UNSAFE` | A reachable prefix violates at least one assertion. `FRAME` records contain its shortest-depth witness. |
| `BOUNDED_SAFE` | Every reachable prefix through the requested bound satisfies every assertion. |
| `PROVED` | The base cases hold and the conjunction of assertions is k-inductive under the transition rules and assumptions. |
| `UNKNOWN` | Base cases hold, but induction has a countermodel. This does not establish a reachable bug. |
| `LIVENESS_VIOLATION` | A reachable, fair repeating execution leaves a response unanswered. `LOOP` names its first repeating frame and `RESPONSE` the violated property. |
| `NO_LASSO_WITHIN_BOUND` | No violating fair loop exists within the requested number of labelled frames. This is not an unbounded proof. |

The checker solves each base depth separately. An early violating prefix cannot
be hidden merely because future assumptions make it impossible to extend.
Assumptions hold at every included frame, including the final frame. Contradictory
assumptions can make results vacuous. Induction starts from arbitrary states,
does not impose initial values, assumes all assertions before step k, and seeks
a failed assertion at step k. Strengthening assertions are checked in the base
and proved together, rather than treated as unchecked assumptions.

Liveness uses frames `0..depth`; the last transition closes to one selected
frame's state. Inputs on that suffix repeat too. Every fairness expression must
hold somewhere on the repeating suffix. The selected response's goal must be
absent from that suffix, and a forward pending bit records a trigger after the
last goal. A goal earlier in the prefix does not discharge a later trigger.
Loop selectors require at least one closing edge; pairwise exclusion is
unnecessary for existential satisfiability. Closure and suffix constraints grow
linearly in depth for each state/property. This is a justice/response fragment,
not a general LTL-to-Buechi translation.

The Peterson example models two processes with an explicit scheduler and
sequentially consistent atomic protocol actions. Its extra assertions are
inductive strengthening lemmas. The reordered example deliberately writes
`turn` before raising intent; it exposes mutual-exclusion failure at step six.
It does not model C11 or weak-memory execution. The fair-scheduling variant
adds waiting-to-critical-section responses for both processes. Its guard-mutant
still proves mutual exclusion but has a fair starvation/deadlock lasso at depth
five. Integer arithmetic, general temporal logic, partial-order reduction,
incremental SAT, restarts, learned-clause
deletion, and independently checkable UNSAT certificates remain future work.

## Verification

`verify.py` independently enumerates small CNFs and explores finite state
systems. It checks every SAT assignment and counterexample, shortest failure
depths, dead-end prefixes, nondeterministic starts, induction answers, malformed
input, and the shipped Peterson pair. It does not use the Thea AST, CNF encoder,
or SAT solver to derive expected answers. It preserves commands, output, source
and artifact hashes, exact-child RSS, and elapsed time in
`build/model-checker/verification/receipt.json`.

SAT is exponential in the worst case. These small cases test correctness and
do not predict performance on larger models.
