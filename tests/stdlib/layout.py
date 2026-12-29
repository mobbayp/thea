#!/usr/bin/env python3
"""Check the shipped SDK inventory, both resolvers and native module identities."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
LIB = ROOT / "library"
HOST = {"darwin": "mac", "linux": "linux", "win32": "win"}[sys.platform]
EXE = ".exe" if HOST == "win" else ""
BUILD = ROOT / "build" / HOST
THEA = BUILD / ("thea" + EXE)
COMPILER = BUILD / ("thea-compiler" + EXE)
sys.path.insert(0, str(ROOT / "tools"))
from linux_recovery_host import Interpreter, TheaAbort
from thea_agent_dx import resolve_symbol_target
import thea_agent_mcp as mcp

DOMAINS = {
    "core": "option integers bits bytes strings format regex testing",
    "collections": "collections lists maps sets ordered_maps ordered_sets queue deque heap byte_ring",
    "sys": "os io path windows_path process time cli log project",
    "concurrency": "threads tasks async_io",
    "net": "net url http http_router",
    "data": "json toml csv formats binary encoding compress crypto uuid kv sqlite",
    "cuda": "cuda cuda_tensor cuda_nn cuda_continual cuda_quant cuda_raytrace hip",
    "memory": "memory arena bounded mmio owned_buffer scalar_buffer typed_buffer byte_arena",
    "math": "math complex fft linear_algebra signal_processing bigint random linalg blas accelerate",
    "numerics": "numerics autodiff cuda_ode dense_matrix solvers tensor",
    "numthea": "numthea backend_cuda cuda_fft cuda_scan dataframe fft io_npy linalg ndarray optimize random stats",
    "metal": "metal linalg metal_continual metal_nn metal_quant metal_raytrace metal_tensor profiling",
    "thorch": ("thorch backend_cuda backend_metal cuda_argmax cuda_attention cuda_gpt cuda_growth cuda_mma "
              "cuda_ops cuda_reductions cuda_train cuda_train_ops cuda_transformer data device nn optim safetensors tensor"),
    "gfx": "gfx anim3d gltf math3d mesh",
    "ui": "ui anim scene style transform",
}
SHIMS = {"data/sqlite_adapter.c", "net/http_adapter.c", "memory/arena.c", "memory/owned_buffer.c",
         "metal/thea_metal_runtime.m", "metal/thea_metal_stub.c"}

# Inspect the actual graph, including unused imports which won't survive dead stripping.
RECEIPTS = """from thea.compiler.parsing.module_loader import load_program, module_identity, ModuleLoaded, ModuleLoadError
match load_program(arguments()[0], "library")
  ModuleLoadError(err) => abort(err.message)
  ModuleLoaded(_, _, loaded)
    for receipt in loaded
      print(receipt.path + " " + module_identity(receipt.path, ".", "library"))
"""


def run(*args, cwd=ROOT):
    return subprocess.check_output(args, cwd=cwd, text=True, encoding="utf-8", errors="replace", timeout=120)


def check_standalone():
    # Standalone checks must recognize the SDK even if only one path is absolute.
    for leaf in ("cuda/cuda_nn.th", "metal/metal.th", "memory/typed_buffer.th"):
        run(COMPILER, "check", LIB / leaf, "", "library")
        run(COMPILER, "check", Path("library") / leaf, "", LIB)
    for domain, entry in (("cuda", "cuda_nn.th"), ("metal", "metal.th")):
        run(THEA, "check", entry, cwd=LIB / domain)
        relative = f"../library/{domain}/{entry}"
        run(THEA, "check", relative, cwd=ROOT / "src")
        run(COMPILER, "check", relative, "", "../library", cwd=ROOT / "src")
        if HOST == "win" and LIB.drive.endswith(":"):
            absolute = str(LIB / domain / entry)
            run(COMPILER, "check", absolute[0].swapcase() + absolute[1:], "", LIB)

    # Exercise the compiler's Windows path logic through the bootstrap on every OS.
    windows = Interpreter(str(LIB), [])
    windows.builtins["host_windows_paths"] = lambda: True
    loader = windows.load_module("thea.compiler.parsing.module_loader", None)
    assert windows.call_fn(loader.env["normalize_path"], [r"c:\sdk\src\..\library"]) == "C:/sdk/library"
    assert resolve_symbol_target(mcp, r"library\data\json") == (LIB / "data/json.th", "data.json")


def check_module_probes():
    # Run the self-hosted resolver on an instrumented filesystem. A path
    # probe must not reopen its result just to rediscover whether it exists.
    host = Interpreter(str(LIB), [])
    reads = []
    available = set()

    def read_range(path, start, limit):
        reads.append(path)
        return ["x"] if path in available else ["cannot open file", path]

    host.builtins["host_read_file_range"] = read_range
    env = host.load_module("thea.compiler.parsing.module_loader", None).env

    def resolve(expected, found=True):
        reads.clear()
        probe = host.call_fn(env["probe_shipped_module"], ["sdk", "thing"])
        assert probe.values == {"path": expected, "found": found}, probe.values
        assert len(reads) == len(set(reads)), reads

    # An unreadable candidate has the same two-part error result as a miss.
    resolve("sdk/thing.thea", False)
    available.add("sdk/thing/thing.th")
    resolve("sdk/thing/thing.th")
    available.add("sdk/thing.th")
    resolve("sdk/thing.th")
    available.add("sdk/thing.thea")
    resolve("sdk/thing.thea")
    assert reads == ["sdk/thing.thea"], reads

    # The source directory also appears in the project's search path.
    # A local .th outranks a project .thea, and misses must not be retried.
    available.update({"work/thea.toml", "work/leaf.thea"})
    args = ["work/src/main.th", "leaf", "sdk"]
    reads.clear()
    assert host.call_fn(env["resolve_module_path"], args) == "work/leaf.thea"
    assert reads.count("work/src/leaf.thea") == reads.count("work/src/leaf.th") == 1
    available.add("work/src/leaf.th")
    assert host.call_fn(env["resolve_module_path"], args) == "work/src/leaf.th"


def check_arenas(source):
    linear = "import memory.arena"
    byte_imports = ["from stdlib import arena", "from thea.stdlib import arena"]
    for prefix in ("", "stdlib.", "thea.stdlib.", "thea."):
        byte_imports.extend([f"import {prefix}arena as arena", f"import {prefix}memory.byte_arena as arena"])
    for byte in byte_imports:
        for first, second in ((linear, byte), (byte, linear)):
            source.write_text(f"{first}\n{second}\nprint(arena.MAX_ARENA_BYTES)\n"
                              "r = memory.arena.linear_arena(16)\nr.destroy()\n", encoding="utf-8")
            run(THEA, "check", source)

    # Only the byte arena owns the short name when both modules are imported.
    for body, unused in (
        ("r = memory.arena.linear_arena(16)\nr.destroy()", [1]),
        ("same(r: memory.arena.LinearArena) -> memory.arena.LinearArena = r", [1]),
        ("print(arena.MAX_ARENA_BYTES)", [2]),
    ):
        source.write_text(f"import arena\n{linear}\n{body}\n", encoding="utf-8")
        report = json.loads(run(THEA, "lint", "--json", source))
        assert [d["line"] for d in report["diagnostics"] if d["rule"] == "unused-import"] == unused, report


def check_import_precedence(host, source):
    # The Python bootstrap and the native compiler must both pick the facade.
    source.with_name("math.th").write_text("public\nlocal = 1\n", encoding="utf-8")
    source.write_text("import math\nprint(math.PI)\n", encoding="utf-8")
    assert Path(host.resolve("math", str(source))) == LIB / "math/math.th"
    run(COMPILER, "check", source, "", "library")

    # The byte arena itself must skip its own bare alias and find its sibling.
    assert Path(host.resolve("arena", str(LIB / "memory/byte_arena.th"))) == LIB / "memory/arena.th"
    for vendor in ("metal", "cuda", "hip"):
        source.with_name(vendor + ".th").write_text("public\nlocal = 1\n", encoding="utf-8")
        source.write_text(f"import stdlib\nimport {vendor}\n", encoding="utf-8")
        collision = f"module '{vendor}' exists locally and in the installed library"
        try:
            host.resolve(vendor, str(source))
        except TheaAbort as err:
            assert collision in str(err), err
        else:
            raise AssertionError(f"bootstrap accepted a local {vendor} collision")
        result = subprocess.run([COMPILER, "check", source, "", "library"], cwd=ROOT, capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=120)
        assert result.returncode == 1 and collision in result.stderr, result


def main():
    assert {p for p in LIB.rglob("*") if p.is_dir()} == {LIB / d for d in DOMAINS}
    expected = {f"{d}/{name}.th" for d, names in DOMAINS.items() for name in names.split()}
    actual = {p.relative_to(LIB).as_posix() for p in LIB.rglob("*") if p.is_file()}
    assert len(expected) == 125 and actual == expected | SHIMS, actual ^ (expected | SHIMS)

    check_standalone()
    check_module_probes()

    host = Interpreter(str(ROOT / "src"), [])
    imports = ["import stdlib", "import thea.stdlib", "import thorch", "import thorch as thorch_again", "import memory"]
    receipts = []
    for domain, names in DOMAINS.items():
        for name in names.split():
            qualified = f"{domain}.{name}"
            bare = None
            if domain in ("core", "collections", "sys", "concurrency", "net", "data", "cuda") or domain == name:
                bare = name
            elif domain == "math" and name in ("bigint", "random", "linalg", "blas", "accelerate"):
                bare = name
            elif qualified == "memory.byte_arena":
                bare = "arena"
            identity = qualified if domain == "collections" and name != domain else bare or qualified
            path = f"library/{domain}/{name}.th"
            receipts.append(f"{path} {identity}")
            spellings = [qualified]
            if bare:
                spellings.append(bare)
                imports.extend([f"import {bare}", f"import {qualified}", f"from stdlib import {bare}",
                                f"import stdlib.{bare}", f"import thea.stdlib.{qualified} as sdk_{bare}"])
                if bare in ("threads", "http", "formats", "sqlite", "blas", "accelerate"):
                    spellings.append(f"{bare}.{bare}")
                    imports.append(f"import {bare}.{bare}")
            else:
                imports.append(f"import {qualified} as leaf_{domain}_{name}")
            for spelling in spellings:
                for prefix in ("", "stdlib.", "thea.stdlib."):
                    mod = prefix + spelling
                    assert Path(host.resolve(mod, None)) == ROOT / path, mod

    imports += ["import memory.arena", "from thea.stdlib import json",
                "same_type(value: json.JsonValue) -> sdk_json.JsonValue = value",
                "same_arena(value: arena.ByteArena) -> byte_arena.ByteArena = value",
                "region = memory.arena.linear_arena(32)", "region.destroy()"]
    with tempfile.TemporaryDirectory(prefix="thea-layout-") as tmp:
        work = Path(tmp)
        source = work / "mixed.th"
        source.write_text("\n".join(imports) + "\n", encoding="utf-8")
        run(COMPILER, "check", source, "", "library")
        probe = work / "receipts.th"
        probe.write_text(RECEIPTS, encoding="utf-8")
        binary = work / ("receipts" + EXE)
        run(THEA, "compile", probe, binary)
        rows = run(binary, source).splitlines()
        assert len(rows) == 126 and sorted(r for r in rows if r.startswith("library/")) == sorted(receipts), rows

        source.write_text("import memory.arena\nimport arena\nimport memory.byte_arena\n"
                          "print(arena.MAX_ARENA_BYTES == byte_arena.MAX_ARENA_BYTES)\n"
                          "region = memory.arena.linear_arena(64)\nprint(region.used())\nregion.destroy()\n")
        assert run(THEA, "run", source) == "true\n0\n"
        check_arenas(source)

        # Each marker alone must identify the SDK from the sibling source tree.
        sdk = work / "sdk"
        for folder in ("src/compiler", "library/data", "library/core", "library/metal"):
            (sdk / folder).mkdir(parents=True)
        (sdk / "src/compiler/main.th").write_text("// source marker\n")
        (sdk / "library/data/json.th").write_text("public\nvalue = 42\n")
        source.write_text("from stdlib import json\nprint(json.value)\n")
        for marker in ("core/option.th", "metal/metal.th", "option.thea"):
            path = sdk / "library" / marker
            path.write_text("// SDK marker\n")
            run(COMPILER, "check", source, "", sdk / "src")
            recovery = Interpreter(str(sdk / "src"), [])
            assert recovery.load_module("json", None) is recovery.load_module("thea.stdlib.data.json", None)
            path.unlink()

        check_import_precedence(host, source)

    report = json.loads(run(THEA, "doctor", "--json"))
    assert report["healthy"] is True and report["library"]["moduleCount"] == 125, report
    print("PASS 15 domains, 125 unique identities, standalone paths, aliases, arena ordering and lint, "
          "facades, vendors, symbol lookup and doctor")


if __name__ == "__main__":
    main()
