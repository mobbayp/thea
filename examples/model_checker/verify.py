#!/usr/bin/env python3
"""Independent Boolean enumeration oracle for Thea's CPU model checker.

The oracle constructs its own Python expressions and finite transition systems;
it does not parse the Thea AST, reproduce Tseitin clauses, or use the SAT solver
to establish an expected answer. Generated fixtures, outputs, hashes and the
machine-readable receipt remain in build/model-checker/verification/.
"""
from __future__ import annotations

import argparse
import ast
from collections import deque
import hashlib
import itertools
import json
import os
from pathlib import Path
import platform
import random
import signal
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[2]
COUNTERS = ("VARS", "CLAUSES", "DECISIONS", "PROPAGATIONS", "CONFLICTS", "LEARNED", "BACKJUMPS")


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def measured_run(command, timeout, memory_limit=None):
    """wait4 measures this child, rather than a maximum over earlier children."""
    started = time.perf_counter()
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        # Absolute executables + close_fds=False permit Python's posix_spawn
        # route. No previous compiler-child high-water RSS is consulted.
        launch = command
        enforce_address_limit = memory_limit is not None and platform.system() != "Darwin"
        address_limit = memory_limit if enforce_address_limit else None
        if enforce_address_limit:
            import resource
            hard = resource.getrlimit(resource.RLIMIT_AS)[1]
            if hard != resource.RLIM_INFINITY:
                address_limit = min(address_limit, hard)
            worker = ("import os,resource,sys;resource.setrlimit(resource.RLIMIT_AS,"
                      "(int(sys.argv[1]),int(sys.argv[1])));os.execv(sys.argv[2],sys.argv[2:])")
            launch = [sys.executable, "-c", worker, str(address_limit), *command]
        process = subprocess.Popen(launch, stdout=stdout, stderr=stderr, close_fds=False)
        deadline = time.monotonic() + timeout
        expired = False
        while True:
            waited, status, usage = os.wait4(process.pid, os.WNOHANG)
            if waited:
                break
            if time.monotonic() >= deadline:
                os.kill(process.pid, signal.SIGKILL)
                _, status, usage = os.wait4(process.pid, 0)
                expired = True
                break
            time.sleep(0.002)
        process.returncode = os.waitstatus_to_exitcode(status)
        stdout.seek(0)
        stderr.seek(0)
        result = {
            "command": [str(part) for part in command],
            "returncode": process.returncode,
            "wall_seconds": time.perf_counter() - started,
            "maximum_rss_bytes": int(usage.ru_maxrss) * (1 if platform.system() == "Darwin" else 1024),
            "stdout": stdout.read().decode("utf-8", "replace"),
            "stderr": stderr.read().decode("utf-8", "replace"),
            "timed_out": expired,
            "address_space_limit_bytes": address_limit,
            "requested_memory_budget_bytes": memory_limit,
            "memory_enforcement": "RLIMIT_AS plus exact-child RSS" if enforce_address_limit else "post-execution exact-child RSS",
        }
    return result


def records(text):
    result = {"FRAME": []}
    for line in text.splitlines():
        pieces = line.split()
        if not pieces:
            continue
        key = pieces[0]
        if key == "FRAME":
            require(len(pieces) in (2, 3), f"malformed FRAME record: {line!r}")
            result["FRAME"].append((int(pieces[1]), pieces[2] if len(pieces) == 3 else ""))
        elif key in COUNTERS or key in ("BOUND", "LOOP", "RESPONSE"):
            require(len(pieces) == 2, f"malformed {key} record: {line!r}")
            require(key not in result, f"duplicate {key} record")
            result[key] = int(pieces[1])
        elif key in ("RESULT", "ASSIGN", "PHASE"):
            require(len(pieces) in (1, 2), f"malformed {key} record: {line!r}")
            require(key not in result, f"duplicate {key} record")
            result[key] = pieces[1] if len(pieces) == 2 else ""
        elif key == "NAMES":
            require(key not in result, "duplicate NAMES record")
            result[key] = pieces[1:]
        else:
            raise AssertionError(f"unexpected output record {line!r}")
    require("RESULT" in result, f"missing RESULT: {text!r}")
    for name in COUNTERS:
        require(name in result and result[name] >= 0, f"missing/negative {name}: {text!r}")
    return result


# Expressions are independent tuples: constants, variable indexes and operators.
def constant(value):
    return ("constant", bool(value))


def variable(index):
    return ("variable", index)


def unary(value):
    return ("!", value)


def binary(operator, left, right):
    return (operator, left, right)


def evaluate(expression, values):
    kind = expression[0]
    if kind == "constant":
        return expression[1]
    if kind == "variable":
        return values[expression[1]]
    if kind == "!":
        return not evaluate(expression[1], values)
    left, right = evaluate(expression[1], values), evaluate(expression[2], values)
    return {"&": left and right, "|": left or right, "^": left != right,
            "==": left == right, "!=": left != right, "->": not left or right}[kind]


def render(expression, names):
    kind = expression[0]
    if kind == "constant":
        return "1" if expression[1] else "0"
    if kind == "variable":
        return names[expression[1]]
    if kind == "!":
        return "!(" + render(expression[1], names) + ")"
    return "(" + render(expression[1], names) + " " + kind + " " + render(expression[2], names) + ")"


def model(initial, transitions, properties, inputs=0, assumptions=(), source=None, fairness=(), responses=()):
    states = len(initial)
    names = [f"s{i}" for i in range(states)] + [f"u{i}" for i in range(inputs)]
    lines = [f"state {name} = {'*' if value == -1 else value}" for name, value in zip(names, initial)]
    lines += [f"input {name}" for name in names[states:]]
    lines += [f"next {names[i]} = {render(expr, names)}" for i, expr in enumerate(transitions)]
    lines += ["assume " + render(expr, names) for expr in assumptions]
    lines += ["assert " + render(expr, names) for expr in properties]
    lines += ["fair " + render(expr, names) for expr in fairness]
    lines += ["response " + render(trigger, names) + " => " + render(goal, names) for trigger, goal in responses]
    return {"initial": tuple(initial), "transitions": tuple(transitions), "properties": tuple(properties),
            "assumptions": tuple(assumptions), "states": states, "inputs": inputs,
            "fairness": tuple(fairness), "responses": tuple(responses),
            "names": names, "source": source or "\n".join(lines) + "\n"}


def initial_states(description, arbitrary=False):
    for state in itertools.product((False, True), repeat=description["states"]):
        if arbitrary or all(initial == -1 or bool(initial) == value
                            for initial, value in zip(description["initial"], state)):
            yield state


def legal_values(description, state):
    for inputs in itertools.product((False, True), repeat=description["inputs"]):
        values = state + inputs
        if all(evaluate(expr, values) for expr in description["assumptions"]):
            yield values


def bad(description, values):
    return not all(evaluate(expr, values) for expr in description["properties"])


def next_state(description, values):
    return tuple(evaluate(expr, values) for expr in description["transitions"])


def base_violation(description, bound):
    """Breadth-first explicit state exploration; dead ends do not erase bugs."""
    reachable = set(initial_states(description))
    for depth in range(bound + 1):
        successors = set()
        for state in reachable:
            for values in legal_values(description, state):
                if bad(description, values):
                    return depth
                successors.add(next_state(description, values))
        reachable = successors
    return None


def inductive_counterexample(description, depth):
    reachable = set(initial_states(description, arbitrary=True))
    for frame in range(depth + 1):
        successors = set()
        for state in reachable:
            for values in legal_values(description, state):
                violation = bad(description, values)
                if frame == depth and violation:
                    return True
                if frame < depth and not violation:
                    successors.add(next_state(description, values))
        reachable = successors
    return False


def decode_trace(description, parsed, bound, expected_depth):
    frames = parsed["FRAME"]
    require(frames and [number for number, _ in frames] == list(range(len(frames))),
            f"trace frames must start at zero without gaps: {frames}")
    require(len(frames) == expected_depth + 1 <= bound + 1,
            "counterexample must end at its shortest violating bound")
    require(parsed.get("NAMES") == description["names"], "trace symbol names differ from declaration order")
    values = []
    for frame, bits in frames:
        require(len(bits) == description["states"] + description["inputs"] and set(bits) <= {"0", "1"},
                f"wrong frame width/alphabet: {bits!r}")
        row = tuple(bit == "1" for bit in bits)
        require(all(evaluate(expr, row) for expr in description["assumptions"]),
                f"frame {frame} violates a model assumption")
        values.append(row)
    require(all(initial == -1 or bool(initial) == value
                for initial, value in zip(description["initial"], values[0])), "trace violates initialization")
    for frame in range(len(values) - 1):
        require(next_state(description, values[frame]) == values[frame + 1][:description["states"]],
                f"transition {frame}->{frame + 1} is invalid")
    require(parsed.get("BOUND") == expected_depth, f"reported counterexample bound disagrees: {parsed}")
    return values


def check_trace(description, parsed, bound, expected_depth):
    values = decode_trace(description, parsed, bound, expected_depth)
    bad_depths = [frame for frame, row in enumerate(values) if bad(description, row)]
    require(bad_depths, "trace contains no violated property")
    require(bad_depths[0] == expected_depth, f"witness is not shortest: {bad_depths[0]} != {expected_depth}")


def response_violated(response, values, loop):
    trigger, goal = response
    return (not any(evaluate(goal, row) for row in values[loop:])
            and any(evaluate(trigger, row) and not any(evaluate(goal, later) for later in values[frame:])
                    for frame, row in enumerate(values)))


def lasso_at_depth(description, depth):
    """Enumerate concrete finite paths; all loop choices close a real step."""
    def paths(state, prefix):
        for values in legal_values(description, state):
            frames = prefix + (values,)
            if len(frames) == depth + 1:
                yield frames
            else:
                yield from paths(next_state(description, values), frames)

    lowest_response = None
    for initial in initial_states(description):
        for frames in paths(initial, ()):
            closing = next_state(description, frames[-1])
            for loop, values in enumerate(frames):
                if closing != values[:description["states"]]:
                    continue
                if not all(any(evaluate(expr, row) for row in frames[loop:]) for expr in description["fairness"]):
                    continue
                for response_index, response in enumerate(description["responses"]):
                    if response_violated(response, frames, loop):
                        lowest_response = response_index if lowest_response is None else min(lowest_response, response_index)
                        if lowest_response == 0:
                            return 0
    return lowest_response


def base_lasso(description, bound):
    for depth in range(bound + 1):
        response = lasso_at_depth(description, depth)
        if response is not None:
            return depth, response
    return None


def graph_reachable(starts, graph, allowed):
    seen = set(starts) & allowed
    pending = list(seen)
    while pending:
        for successor in graph[pending.pop()]:
            if successor in allowed and successor not in seen:
                seen.add(successor)
                pending.append(successor)
    return seen


def scc_liveness(description):
    """Unbounded independent finite-graph control, without lasso enumeration."""
    starts = {row for state in initial_states(description) for row in legal_values(description, state)}
    graph, pending, seen = {}, list(starts), set(starts)
    while pending:
        row = pending.pop()
        graph[row] = set(legal_values(description, next_state(description, row)))
        for successor in graph[row]:
            if successor not in seen:
                seen.add(successor)
                pending.append(successor)
    return graph_response_violations(graph, description)


def graph_response_violations(graph, description):
    seen = set(graph)
    backwards = {row: set() for row in seen}
    for row, successors in graph.items():
        for successor in successors:
            backwards[successor].add(row)
    violations = []
    for response_index, (trigger, goal) in enumerate(description["responses"]):
        allowed = {row for row in seen if not evaluate(goal, row)}
        triggered = {row for row in allowed if evaluate(trigger, row)}
        remaining = graph_reachable(triggered, graph, allowed)
        while remaining:
            seed = next(iter(remaining))
            component = (graph_reachable([seed], graph, remaining)
                         & graph_reachable([seed], backwards, remaining))
            remaining -= component
            cyclic = len(component) > 1 or seed in graph[seed]
            if cyclic and all(any(evaluate(expr, row) for row in component) for expr in description["fairness"]):
                violations.append(response_index)
                break
    return violations


def check_lasso(description, parsed, bound, expected):
    depth, response_index = expected
    values = decode_trace(description, parsed, bound, depth)
    loop = parsed.get("LOOP", -1)
    require(0 <= loop <= depth, "lasso loop index is outside its trace")
    require(parsed.get("PHASE") == "LASSO", "liveness counterexample has the wrong phase")
    require(parsed.get("RESPONSE") == response_index, "lasso selects the wrong response at its shortest bound")
    require(next_state(description, values[-1]) == values[loop][:description["states"]],
            "lasso's final transition does not close to its selected loop state")
    require(all(any(evaluate(expr, row) for row in values[loop:]) for expr in description["fairness"]),
            "lasso fails a recurring fairness condition")
    require(response_violated(description["responses"][response_index], values, loop),
            "lasso does not contain an unanswered recurring-response obligation")


def brute_sat(variables, clauses):
    for assignment in itertools.product((False, True), repeat=variables):
        if all(any(assignment[abs(literal) - 1] == (literal > 0) for literal in clause) for clause in clauses):
            return True
    return False


def dimacs(variables, clauses):
    return "c generated by an independent Python oracle\np cnf " + str(variables) + " " + str(len(clauses)) + "\n" + "".join(
        " ".join(str(literal) for literal in clause) + (" " if clause else "") + "0\n" for clause in clauses)


def pigeonhole(pigeons, holes):
    index = lambda pigeon, hole: pigeon * holes + hole + 1
    clauses = [[index(pigeon, hole) for hole in range(holes)] for pigeon in range(pigeons)]
    clauses += [[-index(left, hole), -index(right, hole)] for hole in range(holes)
                for left in range(pigeons) for right in range(left + 1, pigeons)]
    return pigeons * holes, clauses


def sat_cases(rng, quick):
    yield "empty-formula", 0, [], True
    yield "empty-clause", 0, [[]], False
    yield "duplicates-tautologies", 3, [[1, 1], [2, -2, 2], [-1, 3, 3]], True
    yield "contradictory-units", 2, [[1], [-1]], False
    yield "unused-variables", 7, [[-3], [5]], True
    yield "multiline-whitespace", 3, [[1, -2], [2, 3], [-1, 3]], True, \
        "  c leading whitespace comment\n\t p cnf 3 3 \n1\n-2 0 2 3 0\n c comment between clauses\n-1\t3 0\n"
    # All subsets of this complete collection of non-tautological 2-variable
    # clauses are checked in the full gate. The quick gate takes 16 subsets.
    choices = [[1], [-1], [2], [-2], [1, 2], [1, -2], [-1, 2], [-1, -2]]
    for mask in range(0, 256, 17 if quick else 1):
        clauses = [clause for index, clause in enumerate(choices) if mask & (1 << index)]
        yield f"two-variable-{mask:03d}", 2, clauses, brute_sat(2, clauses)
    for number in range(24 if quick else 192):
        variables = rng.randint(1, 7)
        clauses = [[rng.choice((-1, 1)) * rng.randint(1, variables)
                    for _ in range(rng.randint(1, min(5, variables + 1)))]
                   for _ in range(rng.randint(0, 24))]
        if number % 23 == 0:
            clauses.append([])
        yield f"random-{number:03d}", variables, clauses, brute_sat(variables, clauses)
    for pigeons, holes in ((4, 3),) if quick else ((4, 3), (5, 4)):
        variables, clauses = pigeonhole(pigeons, holes)
        yield f"pigeonhole-{pigeons}-{holes}", variables, clauses, False
    if not quick:
        # One clause forbids each of the 256 assignments. The independently
        # checked UNSAT run crosses the 32/64/96 learned-clause chunk boundaries;
        # removing one clause gives a unique SAT witness as a negative control.
        cube = [[-(index + 1) if mask & (1 << index) else index + 1 for index in range(8)]
                for mask in range(256)]
        yield "clause-chunk-boundaries", 8, cube, brute_sat(8, cube), None, 64
        unique = [clause for mask, clause in enumerate(cube) if mask != 173]
        yield "clause-chunk-unique-witness", 8, unique, brute_sat(8, unique)
    for number in range(2 if quick else 6):
        variables = 18 + number
        assignment = [rng.choice((False, True)) for _ in range(variables)]
        clauses = []
        for _ in range(variables * 4):
            chosen = rng.sample(range(variables), 3)
            clause = [rng.choice((-1, 1)) * (index + 1) for index in chosen]
            if not any(assignment[abs(literal) - 1] == (literal > 0) for literal in clause):
                clause[0] = chosen[0] + 1 if assignment[chosen[0]] else -chosen[0] - 1
            clauses.append(clause)
        yield f"planted-{number:02d}", variables, clauses, True


def random_expression(rng, names, depth):
    if depth == 0 or rng.random() < 0.28:
        return variable(rng.randrange(names)) if names and rng.random() < 0.85 else constant(rng.randrange(2))
    if rng.random() < 0.20:
        return unary(random_expression(rng, names, depth - 1))
    return binary(rng.choice(("&", "|", "^", "==", "!=", "->")),
                  random_expression(rng, names, depth - 1), random_expression(rng, names, depth - 1))


def model_cases(rng, quick):
    a, b, u, v = variable(0), variable(1), variable(2), variable(3)
    yield "toggle", model([0], [unary(a)], [unary(a)]), 4, (1,)
    yield "counter", model([0, 0], [unary(a), binary("^", b, a)], [unary(binary("&", a, b))]), 5, (1, 2)
    yield "arbiter-correct", model([0, 0], [binary("&", u, unary(v)), binary("&", v, unary(u))],
                                    [unary(binary("&", a, b))], inputs=2), 4, (1, 2)
    yield "arbiter-buggy", model([0, 0], [binary("&", u, unary(b)), binary("&", v, unary(a))],
                                  [unary(binary("&", a, b))], inputs=2), 3, (1,)
    yield "two-induction", model([0, 0], [b, b], [unary(a)]), 4, (1, 2, 3)
    bits = [variable(index) for index in range(4)]
    transitions = [unary(bits[0])]
    carry = bits[0]
    for index in range(1, 4):
        transitions.append(binary("^", bits[index], carry))
        carry = binary("&", carry, bits[index])
    counter = model([0, 0, 0, 0], transitions, [unary(carry)])
    yield "four-bit-safe-prefix", counter, 14, (1,)
    yield "four-bit-depth-15", counter, 15, ()
    yield "vacuous-assumptions", model([0], [a], [constant(False)],
                                      assumptions=[binary("&", a, unary(a))]), 3, (1, 2)
    yield "dead-end-bug", model([0], [constant(True)], [a], assumptions=[unary(a)]), 4, (1,)
    yield "nondeterministic-start", model([-1], [a], [unary(a)]), 2, (1,)
    yield "multiple-properties", model([0, 0], [unary(a), a], [unary(a), unary(b)]), 3, (1,)
    yield "assumed-input", model([0], [variable(1)], [unary(variable(1))], inputs=1,
                                 assumptions=[binary("==", variable(1), a)]), 3, (1,)
    yield "no-variables-safe", model([], [], [constant(True)]), 2, (1,)
    yield "no-variables-unsafe", model([], [], [constant(False)]), 2, (1,)
    yield "input-only", model([], [], [unary(variable(0))], inputs=1), 2, (1,)
    # This spelling probes precedence independently of the parenthesized renderer.
    precedence = "# operator precedence and right-associative implication\nstate s0 = *\nstate s1 = *\nnext s0 = s0\nnext s1 = s1\nassert 0 -> s0 -> s1\nassert !s0 & s1 | s0 ^ s1 == ((!s0 & s1) | (s0 ^ s1))\n"
    left = binary("|", binary("&", unary(a), b), binary("^", a, b))
    yield "precedence", model([-1, -1], [a, b], [binary("->", constant(False), binary("->", a, b)),
                                                 binary("==", left, left)], source=precedence), 2, (1,)
    for number in range(10 if quick else 64):
        states, inputs = rng.randint(1, 4), rng.randint(0, 2)
        count = states + inputs
        transitions = [random_expression(rng, count, 3) for _ in range(states)]
        properties = [random_expression(rng, count, 3) for _ in range(rng.randint(1, 2))]
        assumptions = [random_expression(rng, count, 2)] if number % 3 == 0 else []
        initial = [rng.choice((-1, 0, 1)) for _ in range(states)]
        yield f"random-{number:03d}", model(initial, transitions, properties, inputs, assumptions), rng.randint(0, 4), (1, 2)


def liveness_cases(rng, quick):
    a, u = variable(0), variable(1)
    yes, no = constant(True), constant(False)
    yield "stuck", model([0], [a], [], responses=[(yes, a)]), 2, True
    yield "already-goal", model([1], [a], [], responses=[(yes, a)]), 2, False
    yield "same-frame", model([], [], [], inputs=1, responses=[(variable(0), variable(0))]), 2, False
    yield "earlier-goal", model([1], [no], [], responses=[(unary(a), a)]), 3, True
    yield "prefix-trigger", model([1], [no], [], responses=[(a, no)]), 3, True
    yield "dead-end", model([0], [yes], [], assumptions=[unary(a)], responses=[(yes, no)]), 3, False
    yield "impossible-fairness", model([0], [a], [], fairness=[no], responses=[(yes, no)]), 3, False
    yield "fairness-only-prefix", model([1], [no], [], fairness=[a], responses=[(yes, no)]), 3, False
    yield "goal-fairness", model([0], [u], [], inputs=1, fairness=[a], responses=[(yes, a)]), 3, False
    yield "unfair-starvation", model([0], [u], [], inputs=1, responses=[(yes, a)]), 3, True
    yield "fair-scheduler", model([0], [u], [], inputs=1, fairness=[u], responses=[(yes, a)]), 3, False
    yield "two-fair-witnesses", model([0], [a], [], inputs=1, fairness=[u, unary(u)], responses=[(yes, no)]), 3, True
    yield "two-state-cycle", model([0], [unary(a)], [], fairness=[a], responses=[(yes, no)]), 3, True
    yield "multiple-responses", model([0], [a], [], responses=[(yes, yes), (yes, no)]), 3, True
    yield "assertions-are-not-assumptions", model([0], [a], [no], responses=[(yes, yes)]), 2, False
    # This system has no 0-frame lasso, but does have a 2-state cycle. A bounded
    # negative result must never be presented as an unbounded liveness proof.
    yield "cycle-outside-bound", model([0], [unary(a)], [], responses=[(yes, no)]), 0, True
    yield "no-variable-violation", model([], [], [], responses=[(yes, no)]), 0, True
    yield "no-variable-vacuous", model([], [], [], responses=[(no, no)]), 0, False
    for number in range(8 if quick else 32):
        states, inputs = rng.randint(0, 3), rng.randint(0, 1)
        count = states + inputs
        initial = [rng.choice((-1, 0, 1)) for _ in range(states)]
        transitions = [random_expression(rng, count, 2) for _ in range(states)]
        assumptions = [random_expression(rng, count, 2)] if number % 4 == 0 else []
        fairness = [random_expression(rng, count, 2) for _ in range(rng.randrange(3))]
        responses = [(random_expression(rng, count, 2), random_expression(rng, count, 2))
                     for _ in range(rng.randint(1, 2))]
        description = model(initial, transitions, [], inputs, assumptions, fairness=fairness, responses=responses)
        yield f"random-{number:03d}", description, rng.randint(0, 4), None


def source_manifest():
    paths = sorted((ROOT / "examples/model_checker").glob("*.th"))
    paths += sorted((ROOT / "examples/model_checker").glob("*.bmc"))
    paths += sorted((ROOT / "src").rglob("*.th"))
    paths += [ROOT / "examples/model_checker/verify.py"]
    return {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}


PROTOCOL_NAMES = ["p0h", "p0l", "p1h", "p1l", "flag0", "flag1", "turn", "schedule"]


def protocol_step(state, who, reordered, starvation=False):
    """Procedural reference: PCs are idle, second write, wait, critical."""
    pcs, flags, turn = list(state[:2]), list(state[2:4]), state[4]
    other = 1 - who
    if pcs[who] == 0:
        if reordered:
            turn = other
        else:
            flags[who] = 1
        pcs[who] = 1
    elif pcs[who] == 1:
        if reordered:
            flags[who] = 1
        else:
            turn = other
        pcs[who] = 2
    elif pcs[who] == 2:
        can_enter = not flags[other] or turn == who
        if starvation and who == 1:
            can_enter = not flags[other] and turn == who
        if can_enter:
            pcs[who] = 3
    else:
        pcs[who] = 0
        flags[who] = 0
    return tuple(pcs + flags + [turn])


def protocol_invariant(state):
    p0, p1, flag0, flag1, turn = state
    return (not (p0 == p1 == 3) and flag0 == (p0 != 0) and flag1 == (p1 != 0)
            and not (p0 == 3 and p1 == 2 and turn != 0)
            and not (p1 == 3 and p0 == 2 and turn != 1))


def protocol_bits(state):
    p0, p1, flag0, flag1, turn = state
    return (bool(p0 & 2), bool(p0 & 1), bool(p1 & 2), bool(p1 & 1),
            bool(flag0), bool(flag1), bool(turn))


def protocol_bfs(reordered):
    initial = (0, 0, 0, 0, 0)
    queue, seen = deque([(initial, 0)]), {initial}
    failure = None
    while queue:
        state, depth = queue.popleft()
        if state[0] == state[1] == 3:
            failure = depth
            break
        if not reordered:
            require(protocol_invariant(state), f"protocol reference invariant fails at {state}")
        for who in (0, 1):
            successor = protocol_step(state, who, reordered)
            if successor not in seen:
                seen.add(successor)
                queue.append((successor, depth + 1))
    return len(seen), failure


def protocol_expression(node, values):
    """Interpret only Python AST's Boolean bitwise subset, never eval/source code."""
    if isinstance(node, ast.Name):
        require(node.id in values, f"unknown protocol transition symbol {node.id}")
        return values[node.id]
    if isinstance(node, ast.Constant) and type(node.value) is int and node.value in (0, 1):
        return bool(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Invert):
        return not protocol_expression(node.operand, values)
    if isinstance(node, ast.BinOp):
        left, right = protocol_expression(node.left, values), protocol_expression(node.right, values)
        if isinstance(node.op, ast.BitAnd):
            return left and right
        if isinstance(node.op, ast.BitOr):
            return left or right
        if isinstance(node.op, ast.BitXor):
            return left != right
    raise AssertionError(f"unsupported protocol transition expression: {ast.dump(node)}")


def check_protocol_source(path, reordered, starvation=False, liveness=False):
    """Compare every shipped transition with independent procedural semantics."""
    declarations, inputs, rules, properties, fairness, responses = [], [], {}, [], [], []
    for raw in path.read_text().splitlines():
        line = " ".join(raw.split("#", 1)[0].split())
        if not line:
            continue
        if line.startswith("state "):
            declarations.append(line)
        elif line.startswith("input "):
            inputs.append(line)
        elif line.startswith("next "):
            name, expression = line[5:].split(" = ", 1)
            require(name not in rules, f"duplicate transition in {path.name}: {name}")
            # The restricted shipped transition expressions contain ! & ^ |.
            # Replacing ! with Python AST's unary ~ preserves its precedence;
            # protocol_expression gives it Boolean rather than integer meaning.
            rules[name] = ast.parse(expression.replace("!", "~"), mode="eval").body
        elif line.startswith("assert "):
            properties.append(line)
        elif line.startswith("fair "):
            fairness.append(line)
        elif line.startswith("response "):
            responses.append(line)
        else:
            raise AssertionError(f"unexpected protocol declaration: {line}")
    require(declarations == ["state " + name + " = 0" for name in PROTOCOL_NAMES[:-1]],
            f"unexpected protocol initial states/order in {path.name}")
    require(inputs == ["input schedule"] and set(rules) == set(PROTOCOL_NAMES[:-1]),
            f"unexpected protocol inputs/transition names in {path.name}")
    expected = ["assert !(p0h & p0l & p1h & p1l)"]
    if not reordered:
        expected += ["assert flag0 == (p0h | p0l)", "assert flag1 == (p1h | p1l)",
                     "assert (p0h & p0l & p1h & !p1l) -> !turn",
                     "assert (p1h & p1l & p0h & !p0l) -> turn"]
    require(properties == expected, f"unexpected protocol properties in {path.name}")
    require(fairness == (["fair !schedule", "fair schedule"] if liveness else []),
            f"unexpected protocol fairness in {path.name}")
    require(responses == (["response p0h & !p0l => p0h & p0l", "response p1h & !p1l => p1h & p1l"]
                          if liveness else []), f"unexpected protocol responses in {path.name}")
    checked = 0
    for p0, p1 in itertools.product(range(4), repeat=2):
        for flag0, flag1, turn in itertools.product((0, 1), repeat=3):
            state = (p0, p1, flag0, flag1, turn)
            for who in (0, 1):
                values = dict(zip(PROTOCOL_NAMES, protocol_bits(state) + (bool(who),)))
                actual = tuple(protocol_expression(rules[name], values) for name in PROTOCOL_NAMES[:-1])
                expected_bits = protocol_bits(protocol_step(state, who, reordered, starvation))
                require(actual == expected_bits,
                        f"{path.name} transition differs at state {state}, scheduler {who}: {actual} != {expected_bits}")
                checked += 1
    return checked


def check_protocol_trace(parsed):
    require(parsed.get("NAMES") == PROTOCOL_NAMES, "protocol trace names/order differ")
    require(parsed.get("BOUND") == 6, "reordered protocol bug must first occur at step 6")
    frames = parsed["FRAME"]
    require([frame for frame, _ in frames] == list(range(7)), "protocol trace must cover frames 0 through 6")
    decoded = []
    for frame, text in frames:
        require(len(text) == 8 and set(text) <= {"0", "1"}, f"bad protocol frame {frame}: {text!r}")
        bits = list(map(int, text))
        decoded.append(((2 * bits[0] + bits[1], 2 * bits[2] + bits[3], bits[4], bits[5], bits[6]), bits[7]))
    require(decoded[0][0] == (0, 0, 0, 0, 0), "protocol trace does not start initialized")
    for (state, who), (successor, _) in zip(decoded, decoded[1:]):
        require(protocol_step(state, who, True) == successor, "protocol counterexample contains an invalid transition")
    require(all(state[:2] != (3, 3) for state, _ in decoded[:-1]), "protocol witness is not shortest")
    require(decoded[-1][0][:2] == (3, 3), "protocol trace ends without a mutual-exclusion violation")


def protocol_response_model():
    v = [variable(index) for index in range(8)]
    return {"fairness": [unary(v[7]), v[7]],
            "responses": [(binary("&", v[0], unary(v[1])), binary("&", v[0], v[1])),
                          (binary("&", v[2], unary(v[3])), binary("&", v[2], v[3]))]}


def protocol_graph(starvation):
    starts = [((0, 0, 0, 0, 0), who) for who in (0, 1)]
    pending, seen, graph = list(starts), set(starts), {}
    while pending:
        state, who = pending.pop()
        successor = protocol_step(state, who, False, starvation)
        next_nodes = [(successor, schedule) for schedule in (0, 1)]
        row = protocol_bits(state) + (bool(who),)
        graph[row] = {protocol_bits(next_state) + (bool(schedule),) for next_state, schedule in next_nodes}
        for node in next_nodes:
            if node not in seen:
                seen.add(node)
                pending.append(node)
    return graph


def protocol_lasso(starvation, bound):
    description = protocol_response_model()
    def paths(state, depth, prefix=()):
        for who in (0, 1):
            frames = prefix + ((state, who),)
            if len(frames) == depth + 1:
                yield frames
            else:
                yield from paths(protocol_step(state, who, False, starvation), depth, frames)
    for depth in range(bound + 1):
        lowest = None
        for frames in paths((0, 0, 0, 0, 0), depth):
            closing = protocol_step(*frames[-1], False, starvation)
            values = tuple(protocol_bits(state) + (bool(who),) for state, who in frames)
            for loop, (state, _) in enumerate(frames):
                if closing != state or {who for _, who in frames[loop:]} != {0, 1}:
                    continue
                for response_index, response in enumerate(description["responses"]):
                    if response_violated(response, values, loop):
                        lowest = response_index if lowest is None else min(lowest, response_index)
            if lowest == 0:
                return depth, 0
        if lowest is not None:
            return depth, lowest
    return None


def check_protocol_lasso(parsed, expected):
    depth, response_index = expected
    frames = parsed["FRAME"]
    require(parsed.get("NAMES") == PROTOCOL_NAMES, "protocol lasso names/order differ")
    require(parsed.get("BOUND") == depth and parsed.get("RESPONSE") == response_index
            and parsed.get("PHASE") == "LASSO", "protocol lasso metadata differs")
    require([frame for frame, _ in frames] == list(range(depth + 1)), "protocol lasso frames are invalid")
    decoded, values = [], []
    for frame, text in frames:
        require(len(text) == 8 and set(text) <= {"0", "1"}, f"bad protocol lasso frame {frame}: {text!r}")
        bits = list(map(int, text))
        decoded.append(((2 * bits[0] + bits[1], 2 * bits[2] + bits[3], bits[4], bits[5], bits[6]), bits[7]))
        values.append(tuple(bool(bit) for bit in bits))
    require(decoded[0][0] == (0, 0, 0, 0, 0), "protocol lasso starts outside initialization")
    for (state, who), (successor, _) in zip(decoded, decoded[1:]):
        require(protocol_step(state, who, False, True) == successor, "protocol lasso contains an invalid transition")
    loop = parsed.get("LOOP", -1)
    require(0 <= loop <= depth, "protocol lasso loop index is invalid")
    require(protocol_step(*decoded[-1], False, True) == decoded[loop][0], "protocol lasso does not close")
    require({who for _, who in decoded[loop:]} == {0, 1}, "protocol lasso scheduler is unfair")
    require(response_violated(protocol_response_model()["responses"][response_index], values, loop),
            "protocol lasso contains no unanswered wait-to-critical obligation")


class Gate:
    def __init__(self, output, routes, timeout, memory_limit=2 * 1024**3):
        self.output, self.routes, self.timeout = output, routes, timeout
        self.memory_limit = memory_limit
        self.runs = []
        self.model_count = self.sat_count = self.proof_count = self.negative_count = 0
        self.stats = {route: {key: 0 for key in COUNTERS} for route in routes}
        self.protocol_reference = None
        self.liveness_count = 0
        self.liveness_reference = []

    def execute(self, route, arguments, fixture, expected=None):
        result = measured_run(self.routes[route] + [str(arg) for arg in arguments], self.timeout, self.memory_limit)
        result.update({"route": route, "fixture": fixture, "expected": expected})
        self.runs.append(result)
        require(not result["timed_out"], f"{route} {fixture}: timeout after {self.timeout}s")
        if self.memory_limit is not None:
            require(result["maximum_rss_bytes"] <= self.memory_limit,
                    f"{route} {fixture}: RSS {result['maximum_rss_bytes']} exceeds {self.memory_limit} byte budget")
        return result

    def success(self, route, arguments, fixture, expected):
        result = self.execute(route, arguments, fixture, expected)
        require(result["returncode"] == 0, f"{route} {fixture}: exit {result['returncode']}: {result['stderr']}")
        require(not result["stderr"], f"{route} {fixture}: unexpected stderr: {result['stderr']}")
        parsed = records(result["stdout"])
        require(parsed["RESULT"] == expected, f"{route} {fixture}: {parsed['RESULT']} != {expected}")
        for key in COUNTERS:
            self.stats[route][key] += parsed[key]
        return parsed

    def sat(self, name, variables, clauses, satisfiable, source=None, minimum_learned=0):
        fixture = self.output / "cases" / ("sat-" + name + ".cnf")
        fixture.write_text(source or dimacs(variables, clauses))
        expected = "SAT" if satisfiable else "UNSAT"
        for route in self.routes:
            parsed = self.success(route, ["sat", fixture], "sat-" + name, expected)
            require(parsed["LEARNED"] >= minimum_learned,
                    f"{route} {name}: fixture did not exercise learned-clause chunk boundaries")
            if satisfiable:
                assignment = parsed.get("ASSIGN", "")
                require(len(assignment) == variables and set(assignment) <= {"0", "1"},
                        f"{route} {name}: invalid SAT witness width/alphabet: {assignment!r}")
                require(all(any((assignment[abs(literal) - 1] == "1") == (literal > 0)
                                for literal in clause) for clause in clauses),
                        f"{route} {name}: SAT witness does not satisfy the input CNF")
        self.sat_count += 1

    def model(self, name, description, bound, induction_depths):
        fixture = self.output / "cases" / ("model-" + name + ".bmc")
        fixture.write_text(description["source"])
        depth = base_violation(description, bound)
        for route in self.routes:
            parsed = self.success(route, ["check", fixture, bound], "model-" + name,
                                  "UNSAFE" if depth is not None else "BOUNDED_SAFE")
            if depth is not None:
                check_trace(description, parsed, bound, depth)
            else:
                require(not parsed["FRAME"], f"{route} {name}: safe result printed a counterexample")
        self.model_count += 1
        for step in induction_depths:
            depth = base_violation(description, step)
            expected = ("UNSAFE" if depth is not None else
                        "UNKNOWN" if inductive_counterexample(description, step) else "PROVED")
            for route in self.routes:
                parsed = self.success(route, ["prove", fixture, step], f"proof-{name}-{step}", expected)
                if depth is not None:
                    check_trace(description, parsed, step, depth)
                else:
                    require(not parsed["FRAME"], f"{route} {name}: proof result printed a base counterexample")
            self.proof_count += 1

    def negative(self, name, content, command="check", argument="1", contains=None):
        suffix = ".cnf" if command == "sat" else ".bmc"
        fixture = self.output / "cases" / ("invalid-" + name + suffix)
        fixture.write_text(content)
        args = [command, fixture] + ([] if command == "sat" else [argument])
        for route in self.routes:
            result = self.execute(route, args, "invalid-" + name, "nonzero diagnostic")
            require(result["returncode"] != 0, f"{route} invalid-{name}: malformed input accepted")
            combined = result["stdout"] + result["stderr"]
            require(combined.strip(), f"{route} invalid-{name}: no diagnostic")
            if contains:
                require(contains.lower() in combined.lower(),
                        f"{route} invalid-{name}: expected {contains!r} in {combined!r}")
        self.negative_count += 1

    def protocols(self):
        correct = ROOT / "examples/model_checker/peterson.bmc"
        reordered = ROOT / "examples/model_checker/peterson-reordered.bmc"
        transitions = check_protocol_source(correct, False) + check_protocol_source(reordered, True)
        reachable, failure = protocol_bfs(False)
        _, broken_failure = protocol_bfs(True)
        require(reachable == 20 and failure is None and broken_failure == 6,
                "procedural Peterson reachability control disagrees")
        induction_edges = 0
        for p0, p1 in itertools.product(range(4), repeat=2):
            for flag0, flag1, turn in itertools.product((0, 1), repeat=3):
                state = (p0, p1, flag0, flag1, turn)
                if protocol_invariant(state):
                    for who in (0, 1):
                        require(protocol_invariant(protocol_step(state, who, False)),
                                f"procedural Peterson induction fails: {state}, {who}")
                        induction_edges += 1
        require(induction_edges == 56, "procedural Peterson induction edge count differs")
        self.protocol_reference = {"source_transition_checks": transitions, "correct_reachable_states": reachable,
                                   "strengthened_induction_edges": induction_edges,
                                   "reordered_shortest_violation": broken_failure}
        for route in self.routes:
            safe = self.success(route, ["check", correct, 4], "peterson-correct-check4", "BOUNDED_SAFE")
            require(not safe["FRAME"] and safe.get("BOUND") == 4, "Peterson safe check returned an invalid bound/trace")
            proof = self.success(route, ["prove", correct, 1], "peterson-correct-prove1", "PROVED")
            require(not proof["FRAME"] and proof.get("BOUND") == 1 and proof.get("PHASE") == "STEP",
                    "Peterson proof returned an invalid bound/phase/trace")
            unsafe = self.success(route, ["check", reordered, 8], "peterson-reordered-check8", "UNSAFE")
            check_protocol_trace(unsafe)
        self.model_count += 2
        self.proof_count += 1

    def live(self, name, description, bound, unbounded_expected=None):
        fixture = self.output / "cases" / ("liveness-" + name + ".bmc")
        fixture.write_text(description["source"])
        expected = base_lasso(description, bound)
        unbounded = scc_liveness(description)
        if unbounded_expected is not None:
            require(bool(unbounded) == unbounded_expected, f"independent liveness SCC control disagrees for {name}")
        if expected is not None:
            require(expected[1] in unbounded, f"bounded lasso contradicts unbounded SCC control for {name}")
        self.liveness_reference.append({"fixture": name, "bound": bound, "shortest_lasso": expected,
                                        "unbounded_scc_responses": unbounded})
        status = "LIVENESS_VIOLATION" if expected is not None else "NO_LASSO_WITHIN_BOUND"
        for route in self.routes:
            parsed = self.success(route, ["live", fixture, bound], "liveness-" + name, status)
            if expected is not None:
                check_lasso(description, parsed, bound, expected)
            else:
                require(not parsed["FRAME"] and parsed.get("BOUND") == bound,
                        "bounded liveness result printed an invalid bound/trace")
        self.liveness_count += 1

    def protocol_liveness(self):
        correct = ROOT / "examples/model_checker/peterson-live.bmc"
        starvation = ROOT / "examples/model_checker/peterson-starvation.bmc"
        toggle = ROOT / "examples/model_checker/liveness-toggle.bmc"
        transitions = check_protocol_source(correct, False, liveness=True)
        transitions += check_protocol_source(starvation, False, starvation=True, liveness=True)
        toggle_lines = [" ".join(raw.split("#", 1)[0].split()) for raw in toggle.read_text().splitlines()]
        require([line for line in toggle_lines if line] == ["state on = 0", "next on = !on", "fair on", "fair !on",
                                                           "response 1 => on"], "unexpected shipped toggle semantics")
        reference = protocol_response_model()
        correct_graph, starvation_graph = protocol_graph(False), protocol_graph(True)
        require(graph_response_violations(correct_graph, reference) == [], "correct protocol has an unexpected fair response SCC")
        require(graph_response_violations(starvation_graph, reference) == [0, 1], "starvation protocol SCC control differs")
        expected = protocol_lasso(True, 5)
        require(expected == (5, 0) and protocol_lasso(False, 3) is None, "protocol lasso enumeration control differs")
        self.protocol_reference.update({"liveness_source_transition_checks": transitions,
                                        "correct_labelled_nodes": len(correct_graph),
                                        "starvation_labelled_nodes": len(starvation_graph),
                                        "starvation_shortest_lasso": expected,
                                        "starvation_unbounded_responses": [0, 1]})
        for route in self.routes:
            for path, bound in ((toggle, 2), (correct, 3)):
                result = self.success(route, ["live", path, bound], path.stem + "-live", "NO_LASSO_WITHIN_BOUND")
                require(not result["FRAME"] and result.get("BOUND") == bound, "shipped liveness result has an invalid bound/trace")
            result = self.success(route, ["live", starvation, 5], "peterson-starvation-live5", "LIVENESS_VIOLATION")
            check_protocol_lasso(result, expected)
            proof = self.success(route, ["prove", starvation, 1], "peterson-starvation-safety-prove1", "PROVED")
            require(not proof["FRAME"] and proof.get("BOUND") == 1 and proof.get("PHASE") == "STEP",
                    "starvation mutant safety proof returned an invalid bound/phase/trace")
        self.liveness_count += 3
        self.proof_count += 1

    def negatives(self):
        self.negative("unknown-symbol", "state a = 0\nnext a = missing\nassert !a\n", contains="line")
        self.negative("duplicate-symbol", "state a = 0\nstate a = 1\nnext a = a\nassert 1\n", contains="line")
        self.negative("missing-next", "state a = 0\nassert !a\n", contains="next")
        self.negative("duplicate-next", "state a = 0\nnext a = a\nnext a = !a\nassert 1\n", contains="next")
        self.negative("input-next", "input u\nnext u = 0\nassert 1\n", contains="line")
        self.negative("missing-assert", "state a = 0\nnext a = a\n", contains="assert")
        self.negative("trailing-expression", "state a = 0\nnext a = a a\nassert 1\n", contains="line")
        self.negative("unbalanced-expression", "state a = 0\nnext a = (a\nassert 1\n", contains="line")
        self.negative("negative-bound", "assert 1\n", argument="-1")
        self.negative("zero-induction", "assert 1\n", command="prove", argument="0")
        self.negative("dimacs-range", "p cnf 2 1\n3 0\n", command="sat")
        self.negative("dimacs-count", "p cnf 2 2\n1 0\n", command="sat")
        self.negative("dimacs-unterminated", "p cnf 2 1\n1\n", command="sat")
        self.negative("dimacs-nul-literal", "p cnf 2 1\n1\x00-2 0\n", command="sat", contains="control byte")
        self.negative("dimacs-control-only", "p cnf 1 1\n\x01\n1 0\n", command="sat", contains="control byte")
        self.negative("liveness-missing-response", "assert 1\n", command="live", contains="response")
        self.negative("response-only-safety", "response 1 => 0\n", contains="assert")
        self.negative("response-only-proof", "response 1 => 0\n", command="prove", contains="assert")
        self.negative("empty-fairness", "fair\nresponse 1 => 0\n", command="live", contains="line")
        self.negative("response-missing-separator", "response 1 0\n", command="live", contains="line")
        self.negative("response-missing-goal", "response 1 =>\n", command="live", contains="line")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native", type=Path, default=ROOT / "build/model-checker/model-checker")
    parser.add_argument("--vm-artifact", type=Path)
    parser.add_argument("--vm", type=Path, default=ROOT / "build/thea-bytecode-vm")
    parser.add_argument("--c", type=Path, help="optional UBSan portable-C executable")
    parser.add_argument("--output", type=Path, default=ROOT / "build/model-checker/verification")
    parser.add_argument("--timeout", type=float, default=180.0, help="seconds per execution (the fair-protocol VM case is expensive)")
    parser.add_argument("--memory-limit-mib", type=int, default=2048, help="per-child address-space cap in MiB")
    parser.add_argument("--quick", action="store_true")
    parser.add_argument("--skip-negative", action="store_true", help="positive semantic cases only while integrating")
    args = parser.parse_args()
    routes = {"native": [str(args.native.resolve())]}
    if args.vm_artifact:
        routes["tbc2"] = [str(args.vm.resolve()), "exec", str(args.vm_artifact.resolve())]
    if args.c:
        routes["ubsan-c"] = [str(args.c.resolve())]
    for command in routes.values():
        for path in (part for part in command if part != "exec"):
            require(Path(path).is_file(), f"missing artifact: {path}")
    output = args.output.resolve()
    (output / "cases").mkdir(parents=True, exist_ok=True)
    before = source_manifest()
    require(args.memory_limit_mib > 0, "memory limit must be positive")
    gate = Gate(output, routes, args.timeout, args.memory_limit_mib * 1024**2)
    receipt = {
        "schema": 1, "status": "RUNNING", "seed": 1132026, "quick": args.quick,
        "environment": {"system": platform.system(), "machine": platform.machine(),
                        "python": platform.python_version()},
        "measurement": "elapsed perf_counter wall time; exact-child wait4 ru_maxrss, including process startup",
        "oracle": "explicit finite Boolean state exploration and exhaustive small-CNF assignments",
        "source_hashes_before": before,
        "artifact_hashes": {path: hashlib.sha256(Path(path).read_bytes()).hexdigest()
                            for command in routes.values() for path in command if path != "exec"},
    }
    started = time.perf_counter()
    try:
        for case in sat_cases(random.Random(1132026), args.quick):
            gate.sat(*case)
        print(f"ok  {gate.sat_count} SAT formulas, checked witnesses and independent truth-table controls", flush=True)
        for case in model_cases(random.Random(1132027), args.quick):
            gate.model(*case)
        gate.protocols()
        print(f"ok  {gate.model_count} transition models and {gate.proof_count} k-induction queries", flush=True)
        print("ok  shipped Peterson transitions, 20 reachable states, 56 induction edges and step-6 bug replay", flush=True)
        for case in liveness_cases(random.Random(1132028), args.quick):
            gate.live(*case)
        gate.protocol_liveness()
        print(f"ok  {gate.liveness_count} fair-liveness lassos, closure replay and independent SCC controls", flush=True)
        if not args.skip_negative:
            gate.negatives()
            print(f"ok  {gate.negative_count} malformed-input and bound diagnostics", flush=True)
        for route, totals in gate.stats.items():
            require(totals["CONFLICTS"] > 0 and totals["LEARNED"] > 0,
                    f"{route}: tests never exercised conflict-driven learning")
            if not args.quick:
                require(totals["BACKJUMPS"] > 0, f"{route}: tests never exercised a skipped-level backjump")
        after = source_manifest()
        require(after == before, "input sources changed during the verification run")
        receipt["status"] = "PASS"
    except Exception as error:
        receipt["status"] = "FAIL"
        receipt["error"] = f"{type(error).__name__}: {error}"
        raise
    finally:
        receipt.update({"elapsed_seconds": time.perf_counter() - started,
                        "cases": {"sat": gate.sat_count, "models": gate.model_count,
                                  "proofs": gate.proof_count, "liveness": gate.liveness_count,
                                  "invalid": gate.negative_count},
                        "executions": len(gate.runs), "counter_totals": gate.stats,
                        "protocol_reference": gate.protocol_reference,
                        "liveness_reference": gate.liveness_reference,
                        "source_hashes_after": source_manifest(), "runs": gate.runs})
        (output / "receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")
    print(f"ok  {len(gate.runs)} executions across {', '.join(routes)}; unchanged source hashes", flush=True)
    print(f"receipt: {output / 'receipt.json'}", flush=True)


if __name__ == "__main__":
    main()
