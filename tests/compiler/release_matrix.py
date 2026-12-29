"""Cross-platform executable oracle, compile failures, traps and cache invalidation."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
HOST = {"darwin": "mac", "win32": "win", "linux": "linux"}[sys.platform]
EXT = ".exe" if HOST == "win" else ""
CLI = ROOT / "build" / HOST / ("thea" + EXT)
ERRORS = ROOT / "tests" / "errors"

# Static errors have a diagnostic contract. Other files in tests/errors include
# runtime traps and programs that are now legal.
REJECT = {
    "TH100": "invalid_based_digit layout_without_class malformed_float_exponent unknown_escape unterminated_string",
    "TH101": """export_duplicate export_late export_star export_unknown import_alias_collision
        import_builtin_collision import_cycle_a import_cycle_b import_duplicate_name import_late
        import_local_collision import_missing import_namespace_collision import_private_name
        import_quoted_path import_unknown_name""",
    "TH200": """ambiguous_add array_slice bitwise_float byte_at_arity byte_at_exact_index byte_at_index_type
        byte_at_string_type class_method_named_with class_missing_self class_named_duplicate_field
        class_named_missing_field class_named_wrong_type class_with_empty class_with_positional
        class_with_wrong_type constructor_wrong_type duplicate_match_arm exact_width_mixed_bitwise
        exact_width_mixed_order fixed_array_bad_length fixed_array_empty fixed_array_length_mismatch
        fixed_array_out_of_bounds fixed_array_too_large fixed_array_wrong_element fixed_array_wrong_expression
        float_conversion_wrong_type head_wrong_type heterogeneous_list index_wrong_type int_condition
        layout_first_class_constructor layout_inferred_match layout_match layout_non_scalar_field len_wrong_type
        logical_non_bool match_wrong_arity mixed_add mixed_match_variants mixed_numeric packed_u8_array_empty_untyped
        packed_u8_array_wrong_element packed_u8_byte_string_float retired_number typed_parameter_mismatch
        typed_return_mismatch u8_mixed_int use_before_definition wrong_argument_type""",
    "TH201": "array_set_private branch_binding_leak import_private_namespace import_unselected undefined_name",
    "TH202": "class_named_unknown_field class_unknown_field class_unknown_method class_with_unknown_field",
    "TH203": "class_duplicate_method duplicate_global duplicate_record_field redefine_array redefine_array_type "
             "redefine_len redefine_print",
    "TH206": "undefined_field_type",
    "TH207": "non_exhaustive_match",
}

PROGRAM = """import abc00000sharedtail
import abc11111sharedtail

keep[T](value: T) -> T = value

score(seed: Int, n: Int, step: Int) -> Int
  values = array_filled(n, U16(0))
  mut i = 0
  mut x = keep(seed)
  while i < n
    x = (x * 251 + i + 13) % 65536
    array_write(values, i, U16(x))
    i += 1
  mut j = 0
  mut sum = 0
  while j + 1 < n
    a = Int(values[j])
    b = Int(values[j + 1])
    if (a & 1) == 0
      sum += abc00000sharedtail.mix(a, b)
    else
      sum += abc11111sharedtail.mix(a, b)
    j += step
  if n > 0
    sum += Int(values[-1])
  sum

"""


def invoke(work, args, *, env=None, status=0):
    result = subprocess.run(args, cwd=work, env=env, capture_output=True, text=True, timeout=120)
    if result.returncode != status:
        raise AssertionError((args, result.returncode, result.stdout[:600], result.stderr[:600]))
    return result


def generated_functions(rng):
    """Vary code shape as well as data. Bound intermediates to avoid overflow."""
    declarations, calls, results = [], [], []
    for index in range(64):
        name = f"formula{index}"
        declarations.append(f"{name}(x: Int, y: Int) -> Int\n")
        args = [(rng.randrange(65536), rng.randrange(65536)) for _ in range(4)]
        values = [x for x, _ in args]
        previous = "x"
        for step in range(rng.randrange(3, 10)):
            a, b = rng.randrange(1, 257), rng.randrange(1, 16)
            op = rng.randrange(4)
            if op == 0:
                expr = f"({previous} * {a} + y) % 65536"
                values = [(v * a + y) % 65536 for v, (_, y) in zip(values, args)]
            elif op == 1:
                expr = f"(({previous} << {b}) ^ y) & 65535"
                values = [((v << b) ^ y) & 65535 for v, (_, y) in zip(values, args)]
            elif op == 2:
                expr = f"if {previous} < y then y - {previous} else {previous} - y"
                values = [abs(v - y) for v, (_, y) in zip(values, args)]
            else:
                expr = f"({previous} / {a}) ^ (y >> {b})"
                values = [(v // a) ^ (y >> b) for v, (_, y) in zip(values, args)]
            previous = f"v{step}"
            declarations.append(f"  {previous} = {expr}\n")
        declarations.append(f"  {previous}\n\n")
        calls.extend(f"print({name}({x}, {y}))\n" for x, y in args)
        results.extend(map(str, values))
    return "".join(declarations), calls, results


def oracle(work, env):
    # These names collide in the namespace index. Their exports intentionally differ.
    for digit, expression in (("0", "a * 3 + b"), ("1", "a + b * 5")):
        (work / ("abc" + digit * 5 + "sharedtail.th")).write_text(
            f"mix(a: Int, b: Int) -> Int = {expression}\n", encoding="utf-8")
    rng = random.Random(0x7EA)
    definitions, calls, expected = generated_functions(rng)
    source = [PROGRAM + definitions, *calls]
    for n in (0, 1, 2, 3, 7, 8, 15, 16, 17, 31, 32, 33, 127, 255, 256, 257):
        for step in (1, 2, 3, 5):
            for _ in range(4):
                x = rng.randrange(65536)
                source.append(f"print(score({x}, {n}, {step}))\n")
                data = []
                for i in range(n):
                    x = (x * 251 + i + 13) % 65536
                    data.append(x)
                total = data[-1] if data else 0
                for a, b in zip(data[::step], data[1::step]):
                    total += a + 5 * b if a % 2 else 3 * a + b
                expected.append(str(total))
    (work / "cases.th").write_text("".join(source), encoding="utf-8")
    for flags in ([], ["--dev"], ["--release"], ["--release", "--cpu", "native", "--lto"]):
        exe = work / ("oracle" + EXT)
        if flags:
            exe.unlink(missing_ok=True)
            invoke(work, [CLI, "build", *flags, "cases.th", "-o", exe], env=env)
        cmd = [exe] if flags else [CLI, "run", "cases.th"]
        actual = invoke(work, cmd, env=env).stdout.splitlines()
        if actual != expected:
            i = next((i for i, pair in enumerate(zip(actual, expected)) if pair[0] != pair[1]),
                     min(len(actual), len(expected)))
            raise AssertionError((flags, i, source[i+1:i+2], actual[i:i+1], expected[i:i+1]))
    print(f"PASS {len(expected)} Python answers per mode, run / dev / release / native ThinLTO", flush=True)


def rejection(work, env):
    count = 0
    target = work / "invalid.ll"
    for code, names in REJECT.items():
        for name in names.split():
            path = ERRORS / (name + ".th")
            result = invoke(work, [CLI, "check", "--json", path], env=env, status=1)
            first = json.loads(result.stdout)[0]
            if first["severity"] != "error" or first["code"] != code or not first["message"]:
                raise AssertionError((name, first))
            for flags in ("--dev", "--release"):
                failure = invoke(work, [CLI, "build", flags, path, "-o", target], env=env, status=1)
                if target.exists() or not (failure.stderr or failure.stdout):
                    raise AssertionError((name, flags, "bad rejection"))
            count += 1
    print(f"PASS {count} static rejections in check, dev and release", flush=True)
    traps = {"packed_u8_array_negative_index": "index out of bounds",
             "index_out_of_bounds": "index out of bounds", "byte_at_bounds_high": "index out of bounds",
             "exact_width_i8_above_range": "I8() needs an Int"}
    target = work / ("trap" + EXT)
    for name, reason in traps.items():
        for flags in ("--dev", "--release"):
            invoke(work, [CLI, "build", flags, ERRORS / (name + ".th"), "-o", target], env=env)
            failure = invoke(work, [target], status=1)
            if reason not in failure.stderr:
                raise AssertionError((name, flags, failure))
    print(f"PASS {len(traps)} runtime traps in dev and release", flush=True)


def caching(work, base):
    cache = work / "compiler cache"
    env = dict(base, THEA_CACHE_DIR=str(cache))
    entry = work / "main.th"
    leaf = work / "leaf.th"
    shadow = work / "leaf.thea"
    source = b"value() -> Int = 42\n"
    entry.write_bytes(b"import parent\nprint(parent.answer())\n")
    (work / "parent.th").write_bytes(b"import leaf\nanswer() -> Int = leaf.value()\n")
    leaf.write_bytes(source)

    def emit(current):
        path = work / "out.ll"
        path.unlink(missing_ok=True)
        invoke(work, [CLI, "build", "--dev", entry, "-o", path], env=current)
        return path.read_bytes()

    def check(_):
        if json.loads(invoke(work, [CLI, "check", "--json", entry], env=env).stdout) != []:
            raise AssertionError("expected a successful check")

    def invalid():
        for current in (base, env):
            error = invoke(work, [CLI, "check", "--json", entry], env=current, status=1)
            if json.loads(error.stdout)[0]["severity"] != "error":
                raise AssertionError(error)
            target = work / "rejected.ll"
            invoke(work, [CLI, "build", "--dev", entry, "-o", target], env=current, status=1)
            if target.exists():
                raise AssertionError("stale IR after invalidation")

    original = emit(dict(env, THEA_NO_CACHE="1"))
    if cache.exists() or emit(dict(base, THEA_CACHE_DIR="relative")) != original or (work / "relative").exists():
        raise AssertionError("cache bypass failed")
    if emit(env) != original or emit(env) != original:
        raise AssertionError("cold and warm builds disagree")
    folder = cache / "compiler-v2"
    files = set(folder.iterdir())
    if len(list(folder.glob("*.tast"))) != 1 or len(list(folder.glob("*.bin"))) != 2:
        raise AssertionError(files)
    artifact, = folder.glob("*bld_a_*.bin")
    old_artifact = artifact.read_bytes()
    for pattern in ("*.tast", "*bld_a_*.bin", "*bld_m_*.bin"):
        for path in folder.glob(pattern):
            path.write_bytes(b"truncated")
        if emit(env) != original or any(p.read_bytes() == b"truncated" for p in files):
            raise AssertionError(("cache repair", pattern))

    stat = leaf.stat()
    leaf.write_bytes(source.replace(b"42", b"73"))
    os.utime(leaf, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    changed = emit(base)
    if changed == original or emit(env) != changed or set(folder.iterdir()) != files:
        raise AssertionError("same-size edit or unbounded file growth")
    artifact.write_bytes(old_artifact)
    if emit(env) != changed:
        raise AssertionError("accepted an artifact from an older generation")
    shadow.write_bytes(source)
    preferred = emit(base)
    if preferred == changed or emit(env) != preferred:
        raise AssertionError("new higher-priority file ignored")
    shadow.unlink()
    if emit(env) != changed:
        raise AssertionError("deleting the higher-priority file failed")
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(check, range(8)))
    if list(folder.glob("*.tmp.*")):
        raise AssertionError("orphaned cache writes")
    leaf.write_bytes(b'value() -> Int = "no"\n')
    invalid()
    leaf.write_bytes(b"value( -> Int = 99\n")
    invalid()
    leaf.unlink()
    invalid()
    leaf.write_bytes(source)
    check(None)
    if emit(env) != original:
        raise AssertionError("repaired source did not rebuild")
    print("PASS cache bypass, corruption, generation, edits, shadowing, parallel checks and recovery", flush=True)


def incremental(work, base):
    """Trace exactly which check was reused and compare failures to a clean check."""
    cache = work / "incremental"
    cache.mkdir()
    compiler = CLI.with_name("thea-compiler" + EXT)
    cli_cache = dict(base, THEA_CACHE_DIR=str(work / "incremental-cli"))
    entry = work / "increment.th"
    entry.write_bytes(b"import tax\nimport cart\nprint(tax.due(cart.total(2)))\n")
    tax = work / "tax.th"
    cart = work / "cart.th"
    tax.write_bytes(b"public\ndue(net: Int) -> Int = net + 1\n")
    cart.write_bytes(b"total(n: Int) -> Int = n * 10\n")

    def step(decision, success=True):
        args = [compiler, "--trace", "check", entry, "", ROOT / "library", "", "speed",
                "none", "", cache, "incremental"]
        status = 0 if success else 1
        trace = invoke(work, args, env=base, status=status).stdout
        if f"[compiler.cache] {decision}" not in trace:
            raise AssertionError((decision, trace))
        if ("[compiler.driver] typecheck" in trace) != decision.startswith("miss."):
            raise AssertionError(("incorrect full check decision", trace))
        query = [CLI, "check", "--json", entry]
        cold = invoke(work, query, env=base, status=status)
        warm = invoke(work, query, env=cli_cache, status=status)
        if json.loads(cold.stdout) != json.loads(warm.stdout):
            raise AssertionError((cold, warm))

    step("miss.")
    step("hit")
    tax.write_bytes(b"public\ndue(net: Int) -> Int\n  rate = net * 2\n  rate + 20\n")
    step("rechecked.leaves=1")
    step("hit")
    tax.write_bytes(b"public\ndue(net: Int) -> Int = if net > 0 then net + 2 else 0\n")
    cart.write_bytes(b"total(n: Int) -> Int = n * 20\n")
    step("rechecked.leaves=2")
    # Check-only reuse must never substitute for emission of edited bodies.
    exe = work / ("edited" + EXT)
    invoke(work, [CLI, "build", "--dev", entry, "-o", exe], env=cli_cache)
    if invoke(work, [exe]).stdout.strip() != "42":
        raise AssertionError("stale native output after incremental checks")
    cart.write_bytes(b"total(n: Int) -> Int = n + true\n")
    step("miss.", False)
    cart.write_bytes(b"total(n: Int) -> Int = n + 3\n")
    step("rechecked.leaves=1")
    cart.write_bytes(b"total(n: Int) -> Bool = n > 0\n")
    step("miss.", False)
    cart.write_bytes(b"total(value: Int) -> Int = value + 1\n")
    step("miss.")
    cart.write_bytes(b"total(value: Int) -> Int = absent + value\n")
    step("miss.", False)
    cart.write_bytes(b"total(value: Int) -> Int = len([value])\n")
    step("miss.")
    cart.write_bytes(b"total(value: Int) -> Int = value + 4\n")
    step("miss.")
    cart.write_bytes(b"total(value: Int = 1) -> Int = value + 4\n")
    step("miss.")
    cart.write_bytes(b"total(value: Int) -> Int = value + 4\n")
    step("miss.")
    tax.write_bytes(b"private\ndue(net: Int) -> Int = net + 2\n")
    step("miss.", False)
    tax.write_bytes(b"public\ndue(net: Int) -> Int = net + 5\n")
    step("rechecked.leaves=1")
    # A change to the consumer can never be hidden by a valid leaf update.
    entry.write_bytes(b"import tax\nimport cart\nprint(tax.due(false))\n")
    cart.write_bytes(b"total(value: Int) -> Int = value + 9\n")
    step("miss.", False)
    if len(list(cache.glob("*.tast"))) != 1:
        raise AssertionError("unexpected syntax archives")
    print("PASS incremental checks, changed contracts, cold diagnostic parity and native rebuild", flush=True)


def main():
    env = dict(os.environ, THEA_LIBRARY_ROOT=str(ROOT / "library"))
    env.pop("THEA_NO_CACHE", None)
    env.pop("THEA_CACHE_DIR", None)
    with tempfile.TemporaryDirectory(prefix="thea-matrix-") as tmp:
        work = Path(tmp).resolve()
        caching(work, env)
        incremental(work, env)
        oracle(work, env)
        rejection(work, env)


if __name__ == "__main__":
    main()
