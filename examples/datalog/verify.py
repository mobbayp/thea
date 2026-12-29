#!/usr/bin/env python3
"""Independent Datalog reference for examples/datalog.

The Thea engine is naive bottom-up evaluation with unification. This oracle
uses the same saturation rule and the same answer projection, but Python dicts,
sets, and loops. Matching reports mean the Thea program computed the same
fixpoint, not that the two implementations share code.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
ENGINE = ROOT / "build" / "datalog"
SAMPLES = [
    ROOT / "examples" / "datalog" / "family.dl",
    ROOT / "examples" / "datalog" / "graph.dl",
    ROOT / "examples" / "datalog" / "bom.dl",
    ROOT / "examples" / "datalog" / "types.dl",
    ROOT / "examples" / "datalog" / "lists.dl",
    ROOT / "examples" / "datalog" / "company.dl",
    ROOT / "examples" / "datalog" / "grow.dl",
]
MAX_ROUNDS = 10000
MAX_FACTS = 20000
MAX_DEPTH = 32


class EngineError(Exception):
    pass


def ident_start(ch: str) -> bool:
    return ch.isalpha() or ch == "_"


def ident_continue(ch: str) -> bool:
    return ident_start(ch) or ch.isdigit()


def tokenize(text: str) -> list[tuple]:
    tokens: list[tuple] = []
    i = 0
    line = 1
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\n":
            line += 1
            i += 1
            continue
        if ch in " \t\r":
            i += 1
            continue
        if ch in "%#" or (ch == "/" and i + 1 < n and text[i + 1] == "/"):
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == '"':
            i += 1
            acc = []
            while i < n and text[i] != '"':
                if text[i] == "\\":
                    if i + 1 >= n:
                        raise EngineError(f"line {line}: unterminated string escape")
                    esc = text[i + 1]
                    acc.append({"n": "\n", "t": "\t", "r": "\r"}.get(esc, esc))
                    i += 2
                    continue
                if text[i] == "\n":
                    line += 1
                acc.append(text[i])
                i += 1
            if i >= n:
                raise EngineError(f"line {line}: unterminated string")
            i += 1
            tokens.append(("str", "".join(acc), line))
            continue
        two = text[i : i + 2]
        if two == ":-":
            tokens.append(("if", ":-", line))
            i += 2
            continue
        if two == "?-":
            tokens.append(("query", "?-", line))
            i += 2
            continue
        table = {"(": "lparen", ")": "rparen", "[": "lbrack", "]": "rbrack",
                 ",": "comma", ".": "dot", "|": "pipe"}
        if ch in table:
            tokens.append((table[ch], ch, line))
            i += 1
            continue
        if ch == "-" and i + 1 < n and text[i + 1].isdigit():
            j = i + 1
            while j < n and text[j].isdigit():
                j += 1
            tokens.append(("num", int(text[i:j], 10), line))
            i = j
            continue
        if ch.isdigit():
            j = i
            while j < n and text[j].isdigit():
                j += 1
            tokens.append(("num", int(text[i:j], 10), line))
            i = j
            continue
        if ident_start(ch):
            j = i
            while j < n and ident_continue(text[j]):
                j += 1
            word = text[i:j]
            kind = "var" if ch.isupper() or ch == "_" else "name"
            tokens.append((kind, word, line))
            i = j
            continue
        raise EngineError(f"line {line}: unexpected character")
    return tokens


class Parser:
    def __init__(self, tokens: list[tuple]):
        self.tokens = tokens
        self.i = 0
        self.anon = 0

    def peek(self) -> tuple:
        if self.i >= len(self.tokens):
            return ("end", "", 0)
        return self.tokens[self.i]

    def advance(self) -> tuple:
        tok = self.peek()
        if tok[0] != "end":
            self.i += 1
        return tok

    def expect(self, kind: str, label: str) -> tuple:
        tok = self.peek()
        if tok[0] != kind:
            got = "end of input" if tok[0] == "end" else str(tok[1])
            raise EngineError(f"line {tok[2] or 0}: expected {label}, got {got}")
        return self.advance()

    def fresh(self) -> str:
        name = f"_#{self.anon}"
        self.anon += 1
        return name

    def parse_term(self):
        tok = self.peek()
        kind, value, line = tok
        if kind == "var":
            self.advance()
            return ("var", self.fresh() if value == "_" else value)
        if kind == "name":
            self.advance()
            if self.peek()[0] == "lparen":
                return ("fun", value, self.parse_args("rparen", "')'"))
            return ("sym", value)
        if kind == "num":
            self.advance()
            return ("num", value)
        if kind == "str":
            self.advance()
            return ("sym", value)
        if kind == "lbrack":
            self.advance()
            term = self.parse_list()
            self.expect("rbrack", "']'")
            return term
        raise EngineError(f"line {line}: expected a term")

    def parse_args(self, closer: str, label: str) -> tuple:
        self.expect("lparen", "'('")
        items = []
        if self.peek()[0] != closer:
            items.append(self.parse_term())
            while self.peek()[0] == "comma":
                self.advance()
                items.append(self.parse_term())
        self.expect(closer, label)
        return tuple(items)

    def parse_list(self):
        if self.peek()[0] == "rbrack":
            return ("sym", "[]")
        head = self.parse_term()
        return self.parse_list_tail(head)

    def parse_list_tail(self, head):
        tok = self.peek()
        if tok[0] == "rbrack":
            return ("fun", ".", (head, ("sym", "[]")))
        if tok[0] == "pipe":
            self.advance()
            return ("fun", ".", (head, self.parse_term()))
        if tok[0] == "comma":
            self.advance()
            return ("fun", ".", (head, self.parse_list_tail(self.parse_term())))
        raise EngineError(f"line {tok[2]}: expected ',', '|', or ']' in list")

    def parse_atom(self) -> tuple:
        tok = self.expect("name", "a predicate name")
        name = tok[1]
        if self.peek()[0] != "lparen":
            return (name, ())
        return (name, self.parse_args("rparen", "')'"))

    def parse_atoms(self) -> list:
        atoms = [self.parse_atom()]
        while self.peek()[0] == "comma":
            self.advance()
            atoms.append(self.parse_atom())
        return atoms

    def parse_program(self):
        rules = []
        queries = []
        while self.peek()[0] != "end":
            tok = self.peek()
            if tok[0] == "query":
                line = tok[2]
                self.advance()
                goals = self.parse_atoms()
                self.expect("dot", "'.'")
                queries.append((tuple(goals), line))
            else:
                line = tok[2]
                head = self.parse_atom()
                if self.peek()[0] == "dot":
                    self.advance()
                    rules.append((head, (), line))
                elif self.peek()[0] == "if":
                    self.advance()
                    body = tuple(self.parse_atoms())
                    self.expect("dot", "'.'")
                    rules.append((head, body, line))
                else:
                    raise EngineError(f"line {line}: expected ':-' or '.'")
        return rules, queries


def builtin_name(name: str) -> bool:
    return name in {"lt", "neq"}


def vars_in(term, acc: set[str]) -> set[str]:
    if term[0] == "var":
        if not term[1].startswith("_#"):
            acc.add(term[1])
    elif term[0] == "fun":
        for arg in term[2]:
            vars_in(arg, acc)
    return acc


def atom_vars(atom) -> set[str]:
    acc: set[str] = set()
    for arg in atom[1]:
        vars_in(arg, acc)
    return acc


def ground_term(term) -> bool:
    if term[0] == "var":
        return False
    if term[0] == "fun":
        return all(ground_term(arg) for arg in term[2])
    return True


def ground_atom(atom) -> bool:
    return all(ground_term(arg) for arg in atom[1])


def term_depth(term) -> int:
    if term[0] != "fun":
        return 0
    return 1 + max((term_depth(arg) for arg in term[2]), default=0)


def atom_depth(atom) -> int:
    return max((term_depth(arg) for arg in atom[1]), default=0)


def deref(term, subst: dict):
    while term[0] == "var" and term[1] in subst:
        term = subst[term[1]]
    return term


def occurs(name: str, term, subst: dict) -> bool:
    term = deref(term, subst)
    if term[0] == "var":
        return term[1] == name
    if term[0] == "fun":
        return any(occurs(name, arg, subst) for arg in term[2])
    return False


def unify(a, b, subst: dict) -> dict | None:
    a = deref(a, subst)
    b = deref(b, subst)
    if a == b:
        return subst
    if a[0] == "var":
        if occurs(a[1], b, subst):
            return None
        nxt = dict(subst)
        nxt[a[1]] = b
        return nxt
    if b[0] == "var":
        return unify(b, a, subst)
    if a[0] == "fun" and b[0] == "fun" and a[1] == b[1] and len(a[2]) == len(b[2]):
        for x, y in zip(a[2], b[2]):
            subst = unify(x, y, subst)
            if subst is None:
                return None
        return subst
    return None


def unify_atom(pattern, fact, subst: dict) -> dict | None:
    if pattern[0] != fact[0] or len(pattern[1]) != len(fact[1]):
        return None
    for x, y in zip(pattern[1], fact[1]):
        subst = unify(x, y, subst)
        if subst is None:
            return None
    return subst


def apply_term(term, subst: dict):
    term = deref(term, subst)
    if term[0] == "fun":
        return ("fun", term[1], tuple(apply_term(arg, subst) for arg in term[2]))
    return term


def apply_atom(atom, subst: dict):
    return (atom[0], tuple(apply_term(arg, subst) for arg in atom[1]))


def string_less(left: str, right: str) -> bool:
    n = min(len(left), len(right))
    for i in range(n):
        if left[i] != right[i]:
            return left[i] < right[i]
    return len(left) < len(right)


def eval_builtin(atom, subst: dict) -> dict | None:
    if len(atom[1]) != 2:
        return None
    left = apply_term(atom[1][0], subst)
    right = apply_term(atom[1][1], subst)
    if atom[0] == "lt":
        if left[0] == "num" and right[0] == "num":
            return subst if left[1] < right[1] else None
        if left[0] == "sym" and right[0] == "sym":
            return subst if string_less(left[1], right[1]) else None
        return None
    if not ground_term(left) or not ground_term(right):
        return None
    return None if left == right else subst


def eval_body(body, subst: dict, index: dict) -> list[dict]:
    if not body:
        return [subst]
    atom = body[0]
    rest = body[1:]
    if builtin_name(atom[0]):
        nxt = eval_builtin(atom, subst)
        return eval_body(rest, nxt, index) if nxt is not None else []
    rows = index.get((atom[0], len(atom[1])), [])
    out = []
    for fact in rows:
        nxt = unify_atom(atom, fact, subst)
        if nxt is not None:
            out.extend(eval_body(rest, nxt, index))
    return out


def check_rule(head, body, line: int) -> None:
    if builtin_name(head[0]):
        raise EngineError(f"line {line}: cannot define built-in predicate {head[0]}")
    if not body:
        if not ground_atom(head):
            raise EngineError(f"line {line}: fact must be ground")
        return
    available: set[str] = set()
    for atom in body:
        if not builtin_name(atom[0]):
            available |= atom_vars(atom)
    if not atom_vars(head).issubset(available):
        raise EngineError(
            f"line {line}: unsafe rule: every head variable must appear in a body atom"
        )


def add_fact(index: dict, atom) -> bool:
    key = (atom[0], len(atom[1]))
    bucket = index.setdefault(key, [])
    if atom in bucket:
        return False
    bucket.append(atom)
    return True


def fact_count(index: dict) -> int:
    return sum(len(rows) for rows in index.values())


def saturate(rules, facts):
    index: dict = {}
    for fact in facts:
        add_fact(index, fact)
    rounds = 0
    while rounds < MAX_ROUNDS:
        added = []
        for head, body, _line in rules:
            for subst in eval_body(body, {}, index):
                derived = apply_atom(head, subst)
                if not ground_atom(derived) or atom_depth(derived) > MAX_DEPTH:
                    continue
                key = (derived[0], len(derived[1]))
                if derived not in index.get(key, []) and derived not in added:
                    added.append(derived)
        if not added:
            return index, rounds, fact_count(index), ""
        if fact_count(index) + len(added) > MAX_FACTS:
            for atom in added:
                add_fact(index, atom)
            return index, rounds + 1, fact_count(index), f"derived fact limit {MAX_FACTS} exceeded"
        for atom in added:
            add_fact(index, atom)
        rounds += 1
    return index, rounds, fact_count(index), f"did not converge in {MAX_ROUNDS} rounds"


def plain_symbol(text: str) -> bool:
    if not text or not ("a" <= text[0] <= "z"):
        return False
    return all(ch.isalnum() or ch == "_" for ch in text)


def term_text(term) -> str:
    kind = term[0]
    if kind == "var":
        return term[1]
    if kind == "num":
        return str(term[1])
    if kind == "sym":
        if term[1] == "[]":
            return "[]"
        return term[1] if plain_symbol(term[1]) else '"' + term[1].replace("\\", "\\\\").replace('"', '\\"') + '"'
    if term[1] == "." and len(term[2]) == 2:
        return list_text(term)
    return term[1] + "(" + ", ".join(term_text(arg) for arg in term[2]) + ")"


def list_text(term) -> str:
    items = []
    while term[0] == "fun" and term[1] == "." and len(term[2]) == 2:
        items.append(term_text(term[2][0]))
        term = term[2][1]
    if term == ("sym", "[]"):
        return "[" + ", ".join(items) + "]"
    return "[" + ", ".join(items) + "|" + term_text(term) + "]"


def atom_text(atom) -> str:
    if not atom[1]:
        return atom[0]
    return atom[0] + "(" + ", ".join(term_text(arg) for arg in atom[1]) + ")"


def query_text(goals) -> str:
    return "?- " + ", ".join(atom_text(atom) for atom in goals) + "."


def visible(goals) -> list[str]:
    names: set[str] = set()
    for atom in goals:
        names |= atom_vars(atom)
    return sorted(names)


def answer_line(names: list[str], subst: dict) -> str:
    pairs = []
    for name in names:
        pairs.append(f"{name} = {term_text(apply_term(('var', name), subst))}")
    return ", ".join(pairs) if pairs else "yes"


def render(queries, index, rounds: int, facts: int, warning: str) -> str:
    chunks = []
    for goals, _line in queries:
        parts = [query_text(goals)]
        substs = eval_body(goals, {}, index)
        names = visible(goals)
        if not substs:
            parts.append("no")
        elif not names:
            parts.append("yes")
        else:
            lines = sorted({answer_line(names, subst) for subst in substs})
            parts.extend(lines)
            parts.append(f"{len(lines)} answer" if len(lines) == 1 else f"{len(lines)} answers")
        chunks.append("\n".join(parts))
    body = "\n\n".join(chunks)
    if warning:
        body += "\n\n" + warning
    body += f"\nrounds: {rounds}\nfacts: {facts}\n"
    return body.lstrip("\n")


def load(text: str):
    parser = Parser(tokenize(text))
    rules, queries = parser.parse_program()
    facts = []
    bodies = []
    for head, body, line in rules:
        check_rule(head, body, line)
        if body:
            bodies.append((head, body, line))
        else:
            facts.append(head)
    return facts, bodies, queries


def run_source(text: str, query_text_value: str = "") -> str:
    facts, rules, queries = load(text)
    if query_text_value:
        extra = query_text_value if query_text_value.strip().endswith(".") else query_text_value + "."
        _, extra_queries = Parser(tokenize("?- " + extra)).parse_program()
        queries = extra_queries
    if not queries:
        raise EngineError("datalog: add a ?- query to the file or pass one on the command line")
    index, rounds, facts_n, warning = saturate(rules, facts)
    return render(queries, index, rounds, facts_n, warning)


def run_thea(binary: Path, source: Path, extra: list[str] | None = None) -> str:
    cmd = [str(binary), str(source)]
    if extra:
        cmd.extend(extra)
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise EngineError(result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}")
    return result.stdout


def answers_only(report: str) -> str:
    lines = [line for line in report.splitlines() if not line.startswith("rounds:") and not line.startswith("facts:")]
    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines) + "\n"


def normalize(report: str) -> str:
    return report.rstrip() + "\n"


def compare_sample(path: Path) -> None:
    source = path.read_text()
    expected = normalize(run_source(source))
    native = normalize(run_thea(ENGINE, path))
    if native != expected:
        raise SystemExit(f"{path.name}: native report differs from Python\n--- python ---\n{expected}\n--- thea ---\n{native}")


def chain_source(n: int) -> str:
    lines = [f"edge({i}, {i + 1})." for i in range(n)]
    lines += [
        "path(X, Y) :- edge(X, Y).",
        "path(X, Z) :- edge(X, Y), path(Y, Z).",
        f"?- path(0, {n}).",
        "?- path(0, X).",
    ]
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--chain", type=int, default=32)
    args = parser.parse_args()
    if not ENGINE.is_file():
        raise SystemExit(f"missing {ENGINE}; compile examples/datalog/main.th")
    for sample in SAMPLES:
        t0 = time.perf_counter()
        compare_sample(sample)
        print(f"ok  {sample.name:12} {(time.perf_counter() - t0) * 1000:.1f} ms")

    chain = chain_source(args.chain)
    expected = normalize(run_source(chain))
    tmp = ROOT / "build" / f"datalog-chain{args.chain}.dl"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(chain)
    t0 = time.perf_counter()
    native = normalize(run_thea(ENGINE, tmp))
    dt = time.perf_counter() - t0
    if native != expected:
        raise SystemExit(f"chain{args.chain} report differs from Python")
    print(f"ok  chain{args.chain:<7} {dt:.3f} s  {expected.strip().splitlines()[-1]}")

    rejected = subprocess.run(
        [str(ENGINE), str(ROOT / "examples" / "datalog" / "family.dl"), "parent("],
        capture_output=True, text=True,
    )
    if rejected.returncode == 0:
        raise SystemExit("expected malformed CLI query to fail")
    print("ok  reject malformed query")
    print("datalog oracle passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
