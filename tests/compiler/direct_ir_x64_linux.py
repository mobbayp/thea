#!/usr/bin/env python3
"""Compare the Linux x64 object writer and mmap JIT with Clang -O3.

Use --cross on a build host with the Thea compiler and LLVM inspection tools
to check the exact same objects without executing target instructions.
"""
from __future__ import annotations

import argparse
import platform
import re
import shutil
import statistics
import struct
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "tools/direct_ir_x64"
TRIPLE = "x86_64-unknown-linux-gnu"
NATIVE = sys.platform == "linux" and platform.machine().lower() in ("amd64", "x86_64")
sys.path.insert(0, str(ROOT / "tools"))

# Use existing language regressions where possible. The inline cases exercise
# runtime paths and expose actual FP bits, including a quiet NaN payload.
SOURCES = {
    name: ROOT / "examples" / f"{name}.th"
    for name in (
        "direct_functions", "linux_many_args", "direct_arguments", "closures", "classes",
        "direct_match", "linux_nested_branches", "direct_lists", "direct_strings", "linux_array_fill",
        "advanced_math", "numeric_operators",
    )
}
SOURCES["exact_width_scalar"] = ROOT / "tests/language/exact_width_scalar.th"

PROGRAMS = {
    "fib": """fib(n: Int) -> Int
  if n <= 1
    n
  else
    fib(n - 1) + fib(n - 2)

print(fib(20))
""",
    "float_nan": """probe(a: Float, b: Float) -> Unit
  print(a == b)
  print(a != b)
  print(a < b)
  print(a >= b)
  print(f64_bits(a))
  print(f64_bits(a * b + 0.25))
  print(f32_bits(F32(b)))

probe(from_f64_bits(U64(0x7ff8000000000042)), 3.5)
probe(-0.0, -1.25)
probe(3.25, 0.5)
""",
    "loops_arrays": """dot(n: Int, scale: Float) -> Float
  a = array_filled(n, 0.0)
  b = array_filled(n, 1.25)
  mut i = 0
  while i < n
    array_write(a, i, Float(i % 7 - 3) * 0.125)
    i = i + 1
  i = 0
  while i < n
    array_write(b, i, scale * a[i] + b[i])
    i = i + 1
  mut total = 0.0
  i = 0
  while i < n
    total = total + b[i] * Float(i + 1)
    i = i + 1
  total

print(f64_bits(dot(1027, 1.75)))
""",
    "ropes": """mut xs: List[Int] = []
mut i = 0
while i < 513
  xs = xs + [i, 2 * i]
  i = i + 1
print(len(xs))
print(xs[701])
print(xs[-1])
print(list_reverse(xs)[53])
""",
    "arena_binary": """import arena
import binary
from option import Ok, Err

match arena.byte_arena(4096)
  Ok(value)
    mut a = value
    match a.alloc(37, 16)
      Ok(first)
        print(first)
        match a.alloc(21, 32)
          Ok(second)
            print(second)
          Err(problem)
            print(problem)
      Err(problem)
        print(problem)
  Err(problem)
    print(problem)

print(binary.zigzag_decode(binary.zigzag_encode(-123456789)))
print(binary.zigzag_decode(binary.zigzag_encode(9876543210)))
""",
    "json_csv_strings": """import json
import csv
from option import Ok, Err

match json.parse("{\\"count\\":9007199254740993,\\"note\\":\\"λ\\"}")
  Ok(value)
    match json.stringify(value)
      Ok(encoded)
        print(encoded)
      Err(error)
        print(error)
  Err(error)
    print(error.message)

match csv.parse("name,note\\r\\nThea,\\"rice, beans\\"\\r\\n")
  Ok(rows)
    match csv.stringify(rows)
      Ok(encoded)
        print(encoded)
      Err(error)
        print(error)
  Err(error)
    print(error.message)
""",
    "crypto_sha256": """import crypto
print(crypto.sha256_hex("hello world"))
print(crypto.hmac_sha256_hex("key", "The quick brown fox jumps over the lazy dog"))
""",
}

# These existing fixtures use portable scalar LLVM IR despite their Windows
# target line. Use the Linux triple for Clang as well as the direct backend.
FIXTURES = ("audit_indirect_struct_call", "audit_win64_abi_xmm_nested",
            "audit_param_4cycle", "audit_phi_70", "linux/sysv", "linux/interop",
            "linux/audit_linux_abi", "linux/frem")


def require(condition: bool, msg: str) -> None:
    if not condition:
        raise AssertionError(msg)


def run(cmd, expected=0) -> subprocess.CompletedProcess:
    r = subprocess.run(cmd, cwd=ROOT, capture_output=True, timeout=90)
    require(r.returncode == expected, f"{cmd} returned {r.returncode}\n{r.stdout!r}\n{r.stderr!r}")
    return r


def llvm_tool(name: str) -> str:
    tool = shutil.which(name)
    if tool:
        return tool
    for directory in (Path("/opt/homebrew/opt/llvm/bin"), Path("C:/Program Files/LLVM/bin")):
        path = directory / (name + (".exe" if sys.platform == "win32" else ""))
        if path.is_file():
            return str(path)
    raise RuntimeError(f"install {name} or put it on PATH to use --cross")


def check_elf(path: Path) -> Counter:
    """Check every section, symbol and RELA record independent of tool output."""
    raw = path.read_bytes()
    ident, kind, machine, version, entry, phoff, shoff, flags, eh, pe, pn, se, sn, names = (
        struct.unpack_from("<16sHHIQQQIHHHHHH", raw)
    )
    require(ident == b"\x7fELF\x02\x01\x01" + bytes(9), f"{path}: invalid ELF identity")
    require((kind, machine, version, entry, phoff, flags, eh, pe, pn, se) ==
            (1, 62, 1, 0, 0, 0, 64, 0, 0, 64), f"{path}: invalid ET_REL header")
    require(shoff % 8 == 0 and shoff + sn * se == len(raw) and 0 < names < sn, "section table")
    headers = [struct.unpack_from("<IIQQQQIIQQ", raw, shoff + i * se) for i in range(sn)]
    require(headers[0] == (0,) * 10, "null section")

    def payload(index):
        off, size = headers[index][4:6]
        return raw[off:off + size]

    def string(table, off):
        require(0 <= off < len(table), "string index")
        return table[off:table.index(b"\0", off)].decode()

    sections = [string(payload(names), h[0]) for h in headers]
    # sh_type, sh_flags, minimum sh_addralign, sh_entsize
    specs = {
        ".text": (1, 6, 16, 0), ".rodata": (1, 2, 16, 0), ".data": (1, 3, 8, 0),
        ".bss": (8, 3, 8, 0), ".rela.text": (4, 64, 8, 24), ".rela.data": (4, 64, 8, 24),
        ".symtab": (2, 0, 8, 24), ".strtab": (3, 0, 1, 0), ".shstrtab": (3, 0, 1, 0),
        ".note.GNU-stack": (1, 0, 1, 0),
    }
    idx = {name: i for i, name in enumerate(sections)}
    require(len(sections) == len(specs) + 1 and set(sections[1:]) == specs.keys(), "section set")
    require(names == idx[".shstrtab"] and not payload(idx[".note.GNU-stack"]), "stack/section names")
    end = eh
    for i, name in enumerate(sections[1:], 1):
        _, typ, flags, addr, off, size, link, info, align, ent = headers[i]
        want_type, want_flags, minimum, want_ent = specs[name]
        require((typ, flags, addr, ent) == (want_type, want_flags, 0, want_ent), name)
        require(align >= minimum and align & (align - 1) == 0 and off % align == 0, name)
        if typ != 8:
            require(end <= off <= off + size <= shoff, f"{name}: invalid section range")
            end = off + size
        if ent:
            require(size % ent == 0, f"{name}: partial entry")
        if typ == 4:
            require(link == idx[".symtab"] and info == idx[name[5:]], f"{name}: link/info")
        elif typ == 2:
            require(link == idx[".strtab"] and 1 <= info <= size // ent, "symtab link/info")
        else:
            require(link == info == 0, f"{name}: unexpected link/info")
        if typ == 3:
            require(payload(i)[0] == payload(i)[-1] == 0, f"{name}: missing NUL")

    first_global = headers[idx[".symtab"]][7]
    symbols = list(struct.iter_unpack("<IBBHQQ", payload(idx[".symtab"])))
    require(symbols[0] == (0,) * 6, "null symbol")
    exports = set()
    for i, (nameoff, info, other, section, value, size) in enumerate(symbols):
        name = string(payload(idx[".strtab"]), nameoff)
        bind, typ = info >> 4, info & 15
        require(bind == int(i >= first_global) and other == 0, f"{name}: binding/order")
        if not i:
            continue
        require(typ in (1, 2, 3) and section < sn, f"{name}: type/index")
        if not section:
            require(bind == 1 and value == size == 0 and name and not name.startswith("llvm."), name)
        else:
            require(value + size <= headers[section][5], f"{name}: section bounds")
            if typ == 3:
                require(not name and not bind and not size and not value, "section symbol")
            elif typ == 2:
                require(section == idx[".text"] and size and name, f"{name}: function range")
                if bind:
                    exports.add(name)
            else:
                require(sections[section] in (".rodata", ".data", ".bss") and name, name)
    if path.stem == "interop":
        require(exports == {"exchange", "large", "explicit_result", "bool_branch",
                            "bool_select", "read_ext_gep"}, "invalid library exports")
    else:
        require("main" in exports, "missing global main")
    counts = Counter()
    offsets = {
        "sysv": {("pair", 1): [2], ("integer", 2): [1]},
        "interop": {("ext_nums", 1): [16]},
        "audit_linux_abi": {("arr", 1): [32], ("arr", 2): [16]},
    }.get(path.stem, {})
    for name, width in ((".text", 4), (".data", 8)):
        data = payload(idx[name])
        places = set()
        for off, info, addend in struct.iter_unpack("<QQq", payload(idx[".rela" + name])):
            symbol, typ = info >> 32, info & 0xffffffff
            require(0 < symbol < len(symbols) and off not in places, f"{name}: invalid relocation")
            places.add(off)
            require(data[off:off + width] == bytes(width), f"{name}: bounds or implicit addend")
            nameoff, sym_info, _, section, _, _ = symbols[symbol]
            target = string(payload(idx[".strtab"]), nameoff)
            key = (target, typ)
            cand = addend if width == 8 else addend + 4
            if key in offsets and cand in offsets[key]:
                offsets[key].remove(cand)
                if not offsets[key]:
                    del offsets[key]
                offset = cand
            else:
                offset = 0
            if width == 8:
                require(typ == 1 and addend == offset, "incorrect R_X86_64_64 relocation")
            elif typ == 4:
                require(not section and sym_info == 0x12 and addend == -4 and
                        off > 0 and data[off - 1] == 0xe8, "invalid PLT32 call")
            else:
                require(typ == 2 and section, "expected R_X86_64_PC32")
                if sym_info == 3:
                    require(0 <= addend + 4 < headers[section][5], "constant/cell displacement")
                else:
                    require(addend == offset - 4, "incorrect RIP-relative addend")
            counts[typ] += 1
    require(not offsets, f"missing constant GEP relocations: {offsets}")
    return counts


def inputs(work: Path, compiler: Path):
    sources = dict(SOURCES)
    for name, source in PROGRAMS.items():
        sources[name] = work / f"{name}.th"
        sources[name].write_text(source, encoding="utf-8")
    for name, src in sources.items():
        ir = work / f"{name}.ll"
        run([compiler, "llvm", src, ir, ROOT / "library", TRIPLE, "speed", "none"])
        require(f'target triple = "{TRIPLE}"' in ir.read_text(encoding="utf-8"), f"{name}: wrong target")
        yield ir, src
    for fixture in FIXTURES:
        src = BACKEND / "tests" / f"{fixture}.ll"
        ir = work / src.name
        ir.write_text(src.read_text().replace("x86_64-pc-windows-msvc", TRIPLE))
        yield ir, None


def compare(cmd, reference: subprocess.CompletedProcess, *, timing=False) -> float:
    start = time.perf_counter_ns()
    result = run(cmd, reference.returncode)
    elapsed = (time.perf_counter_ns() - start) / 1e6
    stderr = result.stderr
    if timing:
        match = re.search(rb"\[thea-direct-x64\] mode=jit .*jit_load=[0-9.]+ms .*total=[0-9.]+ms .*\n$", stderr)
        require(match is not None, f"{cmd}: missing JIT timing {stderr!r}")
        stderr = stderr[:match.start()]
    require((result.stdout, stderr) == (reference.stdout, reference.stderr),
            f"{cmd}\nobserved {result.stdout!r}, {stderr!r}\nLLVM {reference.stdout!r}, {reference.stderr!r}")
    return elapsed


def verify(work: Path, driver: Path, compiler: Path, cross: bool, runs: int) -> None:
    if cross:
        readobj, objdump = llvm_tool("llvm-readobj"), llvm_tool("llvm-objdump")
    else:
        import build_linux as bl
        cc = bl.find_clang()
        objects = bl.build_llvm_runtime_objects(cc, quiet=True)
        link = [*bl.linker_selection_flags(cc), *objects, *bl.LINUX_LIBS]
        require(shutil.which("readelf"), "readelf from binutils is required")
        exports = run(["readelf", "--dyn-syms", "-W", driver]).stdout
        require(b"thea_ll_print_i64" in exports, "runtime symbols missing from driver .dynsym")
    counts = Counter()
    medians = []
    total = 0
    for ir, src in inputs(work, compiler):
        name = ir.stem
        obj = ir.with_suffix(".o")
        run([driver, "--target", "linux", ir, "-o", obj])
        counts.update(check_elf(obj))
        total += 1
        if cross:
            headers = run([readobj, "-h", "-S", "-s", "-r", obj])
            disasm = run([objdump, "-d", "-r", obj])
            require(b"elf64-x86-64" in headers.stdout and b"EM_X86_64" in headers.stdout, name)
            require(not headers.stderr and not disasm.stderr and b"<unknown>" not in disasm.stdout, name)
            if name == "sysv":
                for code in (b"$0x8, %eax", b"$0x1, %eax", b"callq\t*%r11"):
                    require(code in disasm.stdout, f"missing SysV varargs sequence {code!r}")
            if name == "frem":
                for sym in (b"fmod", b"fmodf"):
                    require(sym in disasm.stdout, f"missing {sym!r} relocation in frem disassembly")
            if name == "numeric_operators":
                require(b"fmod" in disasm.stdout, "missing fmod relocation in numeric_operators disassembly")
            ir.with_suffix(".readobj").write_bytes(headers.stdout)
            ir.with_suffix(".disasm").write_bytes(disasm.stdout)
            print(f"PASS {name:30} ELF64 {obj.stat().st_size:6} bytes")
            continue

        details = run(["readelf", "-W", "-h", "-S", "-s", "-r", obj])
        require(not details.stderr and b".note.GNU-stack" in details.stdout, str(details.stderr))
        binary = work / name
        llvm = work / f"{name}.llvm"
        peer = []
        if name == "interop":
            peer = [work / "caller.o"]
            run([cc, "-std=c11", "-O3", "-Wall", "-Wextra", "-Werror", "-c",
                 BACKEND / "tests/linux/interop.c", "-o", peer[0]])
        run([cc, obj, *peer, *link, "-o", binary])
        run([cc, "-O3", "-ffp-contract=off", "-fno-fast-math", ir, *peer, *link, "-o", llvm])
        stack = next(line for line in run(["readelf", "-W", "-l", binary]).stdout.splitlines()
                     if b"GNU_STACK" in line)
        require(b"RW " in stack and b"RWE" not in stack, f"{name}: executable stack")
        args = ["alpha", "two words"] if name == "direct_arguments" else []
        reference = run([llvm, *args])
        compare([binary, *args], reference)
        if name == "interop":
            require(b"@main" in run([driver, "--jit", ir], 1).stderr, "missing main diagnostic")
            print(f"PASS {name:30} C caller, callback, global, large result")
            continue
        require(reference.stdout, f"{name}: no reference output")
        if name == "sysv":
            require(reference.stdout == b"2 2.5 3 3.5 4 4.5 5 5.5 6 6.5 7 7.5 8 8.5 1 1.5 9.5\n26 25.5\n33\n",
                    "mixed-bank reference mismatch")
        samples = [compare([driver, "--jit", "--timing", ir, "--", *args], reference, timing=True)
                   for _ in range(runs)]
        compare([driver, "--run", "--no-opt", ir, "--", *args], reference)
        if src is not None:
            compare([driver, "--run", "--compiler", compiler, src, "--", *args], reference)
        medians.append(statistics.median(samples))
        print(f"PASS {name:30} linked, JIT, LLVM -O3   cold JIT {medians[-1]:.3f} ms")
    require(set(counts) == {1, 2, 4}, f"missing relocation coverage: {counts}")
    print(f"PASS {total} modules, PC32={counts[2]}, PLT32={counts[4]}, 64={counts[1]}")
    if cross:
        print("Cross inspection only. Native execution and latency require Linux x86-64.")
        return

    # Check program exit propagation and missing-symbol diagnostics separately.
    status = work / "status.ll"
    status.write_text("define i32 @main(i32 %argc, ptr %argv) {\n  ret i32 %argc\n}\n")
    run([driver, "--run", status, "--", "a", "b"], 3)
    status.write_text("declare void @thea_missing_symbol()\ndefine i32 @main() {\n"
                      "  call void @thea_missing_symbol()\n  ret i32 0\n}\n")
    failed = run([driver, "--jit", status], 1)
    require(b"thea_missing_symbol" in failed.stderr, "missing dlsym diagnostic")
    status.write_text("%Big = type { i64, i64, i64 }\n"
                      "declare void @take_byval(ptr byval(%Big))\n"
                      "define i32 @main() {\n"
                      "  %p = alloca %Big, align 8\n"
                      "  call void @take_byval(ptr %p)\n"
                      "  ret i32 0\n}\n")
    byval_fail = run([driver, "--target", "linux", status, "-o", work / "byval.o"], 1)
    require(b"byval" in byval_fail.stderr, f"missing byval declare diagnostic: {byval_fail.stderr!r}")

    # Verify transparent --fallback-dev for unsupported SIMD IR via both direct-x64 and native `thea run`.
    thea_cli = driver.parent / "thea"
    if thea_cli.is_file():
        simd_src = work / "simd_fallback.th"
        simd_src.write_text(
            "v = f32x4_splat(F32(1.5))\n"
            "print(Int(f32x4_reduce_add(v)))\n"
            "for a in arguments()\n"
            "  print(a)\n",
            encoding="utf-8",
        )
        no_fb = run([driver, "--jit", "--compiler", compiler, "--library", ROOT / "library", simd_src], 1)
        require(b"unsupported vector/wide type" in no_fb.stderr, f"expected SIMD rejection: {no_fb.stderr!r}")
        fb_out = run(
            [driver, "--jit", "--compiler", compiler, "--library", ROOT / "library",
             "--fallback-dev", thea_cli, simd_src, "--", "--alpha", "-b", "val 1"],
            0,
        )
        require(fb_out.stdout == b"6\n--alpha\n-b\nval 1\n" and fb_out.stderr == b"", f"fallback-dev mismatch: {fb_out}")
        cli_out = run([thea_cli, "run", simd_src, "--", "--alpha", "-b", "val 1"], 0)
        require(cli_out.stdout == b"6\n--alpha\n-b\nval 1\n" and cli_out.stderr == b"", f"thea run fallback mismatch: {cli_out}")

        exit_src = work / "exit_42.th"
        exit_src.write_text("exit(42)\n", encoding="utf-8")
        exit_res = run([thea_cli, "run", exit_src], 42)
        require(exit_res.stderr == b"", f"exit(42) unexpected stderr: {exit_res.stderr!r}")

        bad_src = work / "syntax_err.th"
        bad_src.write_text("x = 1 +\n", encoding="utf-8")
        bad_res = run([thea_cli, "run", bad_src], 1)
        require(b"expected" in bad_res.stderr and b"thea-direct-x64" not in bad_res.stderr, f"syntax diag mismatch: {bad_res.stderr!r}")
        print("PASS direct-x64 -> --fallback-dev (SIMD IR, args, exit(42), syntax diag)")

    print(f"Cold --jit .ll wall time ({runs} fresh processes per case, includes execution): "
          f"median {statistics.median(medians):.3f} ms, slowest case median {max(medians):.3f} ms")
    require(statistics.median(medians) < 10.0, "median cold IR JIT exceeded 10 ms")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cross", action="store_true", help="inspect objects only, even on non-Linux hosts")
    parser.add_argument("--artifacts", type=Path, help="retain generated IR, objects and inspection logs here")
    parser.add_argument("--compiler", type=Path)
    parser.add_argument("--runs", type=int, default=3)
    args = parser.parse_args()
    if not NATIVE and not args.cross:
        print("SKIP: Linux x86-64 required for execution (use --cross for ELF verification)")
        return 0
    if args.runs < 1:
        parser.error("--runs must be positive")
    host = {"win32": "win", "darwin": "mac", "linux": "linux"}[sys.platform]
    build = ROOT / "build" / host
    ext = ".exe" if host == "win" else ""
    compiler = (args.compiler or build / ("thea-compiler" + ext)).resolve()
    if NATIVE and not compiler.exists() and not args.compiler:
        subprocess.run([sys.executable, ROOT / "tools/build_linux.py", "--skip-tooling"], cwd=ROOT, check=True)
    require(compiler.is_file(), f"missing Thea compiler at {compiler}")
    driver = build / ("thea-direct-x64" + ext)
    subprocess.run([sys.executable, BACKEND / "build.py", "--force"], cwd=ROOT, check=True)
    if NATIVE:
        for cc in ("gcc", "clang"):
            if shutil.which(cc):
                for source in sorted(BACKEND.glob("*.c")):
                    run([cc, "-std=c11", "-O3", "-ffp-contract=off", "-Wall", "-Wextra", "-Werror",
                         "-c", source, "-o", "/dev/null"])
    if args.artifacts:
        args.artifacts.mkdir(parents=True, exist_ok=True)
        verify(args.artifacts.resolve(), driver, compiler, args.cross, args.runs)
    else:
        with tempfile.TemporaryDirectory(prefix="direct-x64-", dir=build) as tmp:
            verify(Path(tmp), driver, compiler, args.cross, args.runs)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
