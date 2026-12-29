#!/usr/bin/env python3
"""Verify the BPE merge logic, complete tokenizer and telemetry application."""
import collections
import hashlib
import itertools
import os
import random
from pathlib import Path
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
HOST = "win" if sys.platform == "win32" else "mac" if sys.platform == "darwin" else "linux"
EXT = ".exe" if HOST == "win" else ""
CLI = ROOT / "build" / HOST / ("thea" + EXT)

# Insert the production train/encode loop into a small driver so the oracle
# compares all selected pairs, frequencies and both complete output streams.
CASES = """
case_tokens(s: String) -> TokenBuf
  n = len(s)
  data = array_filled(n, U16(0))
  mut i = 0
  while i < n
    array_write(data, i, U16(byte_at(s, i) - 48))
    i += 1
  TokenBuf(data, n)

show_case(line: String)
  scratch = arena.tlab_mark()
  defer arena.tlab_rewind(scratch)
  fields = strings.split(line, "|")
  num_merges = parse_number(fields[0])
  mut train_buf = case_tokens(fields[1])
  mut test_buf = case_tokens(fields[2])
CASE_BODY
  mut row = ""
  mut ri = 0
  while ri < m
    row = row + number_text(keys[ri]) + ":" + number_text(frequencies[ri]) + ","
    ri += 1
  row = row + "|"
  mut ti = 0
  while ti < train_buf.length
    row = row + number_text(train_buf[ti]) + ","
    ti += 1
  row = row + "|"
  mut ei = 0
  while ei < test_buf.length
    row = row + number_text(test_buf[ei]) + ","
    ei += 1
  print(row)

for line in strings.lines(read_file(head(arguments())))
  if len(line) > 0
    show_case(line)
"""


def replace_pair(tokens, target, new_id):
    result = []
    i = 0
    while i < len(tokens):
        if i + 1 < len(tokens) and (tokens[i], tokens[i + 1]) == target:
            result.append(new_id)
            i += 2
        else:
            result.append(tokens[i])
            i += 1
    return result


def oracle(case):
    limit, train, test = case
    rules = []
    for step in range(limit):
        counts = collections.Counter(zip(train, train[1:]))
        if not counts:
            break
        pair = min(counts, key=lambda x: (-counts[x], x))
        key = (256 + limit) * pair[0] + pair[1]
        rules.append(f"{key}:{counts[pair]},")
        train = replace_pair(train, pair, 256 + step)
        test = replace_pair(test, pair, 256 + step)
    streams = ["".join(f"{x}," for x in seq) for seq in (train, test)]
    return "|".join(["".join(rules), *streams])


def bpe_cases():
    cases = [(8, row, row[::-1] + (1, 1, 2)) for n in range(7)
             for row in itertools.product(range(3), repeat=n)]
    # Alternating, overlapping, empty and longer held-out sequences.
    for pattern in ((0,), (0, 1), (1, 1, 2), (2, 0, 1, 0, 2)):
        for limit in (0, 1, 4, 32):
            cases.append((limit, pattern * 17, pattern[::-1] * 23))
    rng = random.Random(7313)
    for _ in range(128):
        alphabet = rng.randrange(1, 11)
        cases.append((rng.choice((0, 1, 4, 8, 16, 64, 128)),
                      tuple(rng.randrange(alphabet) for _ in range(rng.randrange(2, 193))),
                      tuple(rng.randrange(alphabet) for _ in range(rng.randrange(257)))))
    cases.extend([(16, (), ()), (12, (2, 1, 1, 1, 2), ()), (128, (7,) * 257, (7,) * 513)])
    return cases


def encode(case):
    limit, train, test = case
    return f"{limit}|{''.join(map(str, train))}|{''.join(map(str, test))}\n"


def main():
    inputs = bpe_cases()
    expected_rows = [oracle(case) for case in inputs]
    with tempfile.TemporaryDirectory(prefix="thea-workloads-") as temp:
        work = Path(temp)
        wires = work / "inputs"
        wires.write_text("".join(map(encode, inputs)),
                         encoding="ascii", newline="\n")
        bpe = HERE / "bpe_tokenizer.th"
        prefix, marker, _ = bpe.read_text(encoding="utf-8").partition("args = arguments()")
        if not marker:
            raise ValueError("tokenizer entry point missing")
        body_start = prefix.index("  train_orig = train_buf.len_tokens()")
        body_end = prefix.index("  mut h = U64(1469598103934665603)", body_start)
        cases = CASES.replace("CASE_BODY", prefix[body_start:body_end].rstrip())
        small = work / "cases.th"
        small.write_text("import strings\n" + prefix + cases, encoding="utf-8")
        env = dict(os.environ, THEA_LIBRARY_ROOT=str(ROOT / "library"),
                   BENCH_WAL_PATH=str(work / "scratch.wal"), BENCH_CSV_PATH=str(work / "export.csv"))

        def run(cmd):
            return subprocess.check_output(cmd, cwd=work, env=env, text=True, timeout=120).splitlines()

        for flags in (["--dev"], ["--release", "--cpu", "native"], ["--release", "--lto"]):
            def compiled(source, *args):
                exe = work / (source.stem + EXT)
                run([CLI, "build", source, *flags, "-o", exe])
                return run([exe, *args])

            rows = compiled(small, str(wires))
            for tokens, row, expected in zip(inputs, rows, expected_rows, strict=True):
                if row != expected:
                    raise ValueError((flags, tokens, expected, row))
            if compiled(bpe, "3")[-2] != "871429000722020567":
                raise ValueError("BPE checksum mismatch")
            result = compiled(HERE / "telemetry.th")[-1]
            fields = dict(s.split("=", 1) for s in result.split()[1:])
            if fields["combined_sha256"] != "95379b7f04fc5ab48492ab2c36019ee6c28c81b2e7ffbc12f80226d47fe53e80":
                raise ValueError(result)
            if hashlib.sha256((work / "export.csv").read_bytes()).hexdigest() != fields["csv_sha256"]:
                raise ValueError("CSV mismatch")
            print("PASS", *flags, len(rows), "BPE cases, full BPE checksum, telemetry responses and CSV")


if __name__ == "__main__":
    main()
