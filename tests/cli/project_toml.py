#!/usr/bin/env python3
"""Comprehensive End-to-End Suite for Modern CMake-Grade `thea.toml` v2.

Verifies LIVE end-to-end:
  1. `[project]` with multi-directory, glob, & single-file `paths` (plus `include_paths`
     alias, sibling non-leakage, POSIX `:` dir staging, and directory `entry = "apps/nova"`).
  2. Multi-target build graph (`lib`, `static`, `object`, `shared`, `bin` x2) with
     topological DAG ordering, `public_paths`, native C11 `c_sources` compilation +
     header-invalidated caching, `c_include_dirs`, `public_c_include_dirs`, `c_defines`,
     `.a` + `.h` archiving, `.o` + `.h` emission, `.dylib`/`.so` + `.h` live `ctypes`
     & RPATH linking, and `default = false` / `--all` / `--bin` selection.
  3. First-class prebuilt `.o` (`objects` / `public_objects`) & prebuilt `.dylib`/`.so`/`.a`
     (`libraries` — files, dirs, & globs) with automatic runtime RPATH and per-OS
     overrides (`[target.<name>.macos|linux|windows]`).
  4. Custom `[profile.<name>]` presets (`--profile bench`, `lto`, `fma`, `symbols`,
     `cpu`) on `build`, `run`, and `test`.
  5. Path/glob `[tests]` (`paths`, `exclude`, `uses`, `objects`, `libraries`) and
     `thea test --json` (passing & failing structured JSON reports).
  6. Virtual `[workspace]` with glob `members`, `exclude`, `default_members`,
     `[workspace.dependencies]` inheritance (`{ workspace = true }`), shorthand path
     dependencies (`foo = "../foo"`), modern v2 library dependencies, and root
     `build` / `run` / `check` / `test`.
  7. Agent-first introspection: `thea build --plan --json` (zero compilation!),
     `thea build --json` (success + compiler error), and structured typo diagnostics
     with `did_you_mean` & `fix_hint` (`THP002`, `THP003`, `THP006`, `THP007`).
  8. Exhaustive security & validation matrix: target `uses` cycles, unknown targets/profiles,
     `[project]`+`[package]` and `[tests]`+`[test]` conflicts, path & symlink escapes,
     and flag injection in `c_defines`, `cpu`, `target`, `frameworks`, `libraries`, `objects`.
  9. Cross-platform native CLI parity: 4-target LLVM IR verification of `tools/cli/main.th`,
     native `--plan --json` under zero-Python `PATH`, and Linux/Windows target overrides,
     RPATH `$ORIGIN`, `llvm-lib` archiving, DLL staging, and depfile escaping.
"""

from __future__ import annotations

import ctypes
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TOOLS_DIR = ROOT / "tools"
IS_MAC = platform.system() == "Darwin"
HOST_SUB = "mac" if IS_MAC else "linux"
THEA_NATIVE = ROOT / "build" / HOST_SUB / "thea"
COMPILER_BIN = ROOT / "build" / HOST_SUB / "thea-compiler"
SHARED_EXT = ".dylib" if IS_MAC else ".so"

if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from package_release import build_pythonless_path  # noqa: E402


def run_cmd(
    cmd: list[str],
    *,
    cwd: Path | str = ROOT,
    env: dict[str, str] | None = None,
    timeout: float = 120.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def assert_ok(res: subprocess.CompletedProcess[str], label: str) -> subprocess.CompletedProcess[str]:
    assert res.returncode == 0, (
        f"{label} failed (rc={res.returncode}):\n"
        f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    )
    return res


def assert_fail(
    res: subprocess.CompletedProcess[str], label: str, *needles: str
) -> subprocess.CompletedProcess[str]:
    assert res.returncode != 0, (
        f"{label} unexpectedly succeeded (rc=0):\n"
        f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    )
    combined = (res.stdout + "\n" + res.stderr).lower()
    for needle in needles:
        assert needle.lower() in combined, (
            f"{label}: expected {needle!r} in output:\n"
            f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        )
    return res


def make_thea_env(bin_dir: Path) -> dict[str, str]:
    bin_dir.mkdir(parents=True, exist_ok=True)
    link = bin_dir / "thea"
    if not link.exists():
        link.symlink_to(THEA_NATIVE)
    env = dict(os.environ)
    env["PATH"] = build_pythonless_path(
        env.get("PATH", ""),
        prepend_dirs=[bin_dir],
        shim_root=bin_dir.parent / "_pyless_path",
        is_windows=False,
    )
    assert shutil.which("python3", path=env["PATH"]) is None
    assert shutil.which("python", path=env["PATH"]) is None
    # Scrub dynamic loader env vars so every RPATH test is 100% genuine!
    env.pop("DYLD_LIBRARY_PATH", None)
    env.pop("LD_LIBRARY_PATH", None)
    return env


def find_host_clang() -> str:
    for cand in (
        os.environ.get("THEA_MAC_CC"),
        os.environ.get("THEA_LINUX_CC"),
        "/opt/homebrew/opt/llvm/bin/clang",
        str(Path.home() / ".local" / "llvm-23" / "bin" / "clang"),
        "/usr/local/opt/llvm/bin/clang",
        "/usr/bin/clang",
    ):
        if cand and Path(cand).is_file():
            return str(cand)
    found = shutil.which("clang") or shutil.which("cc")
    assert found, "host clang not found"
    return found


def find_host_ar() -> str:
    for cand in (Path("/opt/homebrew/opt/llvm/bin/llvm-ar"),):
        if cand.is_file():
            return str(cand)
    found = shutil.which("llvm-ar") or shutil.which("ar")
    assert found, "host ar/llvm-ar not found"
    return found


# ---------------------------------------------------------------------------
# Suite 1: [project] multi-dir, glob, single-file paths & directory entry
# ---------------------------------------------------------------------------
def test_suite1_project_paths_globs_and_dir_entry() -> None:
    with tempfile.TemporaryDirectory(prefix="thea-v2-paths-", dir="/tmp") as td:
        work = Path(td)
        env = make_thea_env(work / "_bin")
        proj = work / "path_demo"
        (proj / "apps" / "nova").mkdir(parents=True)
        (proj / "shared" / "math").mkdir(parents=True)
        (proj / "helpers").mkdir(parents=True)
        (proj / "mod:colon").mkdir(parents=True)

        (proj / "shared" / "math" / "ops.th").write_text(
            "public\nscale_add(x: Int, k: Int) -> Int = x * k + 1\n",
            encoding="utf-8",
        )
        (proj / "helpers" / "extra.th").write_text(
            "public\nbonus() -> Int = 10\n",
            encoding="utf-8",
        )
        # Sibling in `helpers/` must NOT leak when only `helpers/extra.th` is listed!
        (proj / "helpers" / "secret_sibling.th").write_text(
            "public\nleak() -> Int = 999\n",
            encoding="utf-8",
        )
        (proj / "mod:colon" / "colon_mod.th").write_text(
            "public\nseven() -> Int = 7\n",
            encoding="utf-8",
        )
        (proj / "apps" / "nova" / "main.th").write_text(
            "import math.ops\n"
            "import extra\n"
            "import colon_mod\n"
            "print(ops.scale_add(4, 6) + extra.bonus() + colon_mod.seven())\n",
            encoding="utf-8",
        )

        # Notice: `entry = "apps/nova"` is a DIRECTORY (not a single file!)
        (proj / "thea.toml").write_text(
            '[project]\n'
            'name = "path_demo"\n'
            'version = "0.1.0"\n'
            'entry = "apps/nova"\n'
            'paths = ["shared", "helpers/extra.th", "mod:colon"]\n',
            encoding="utf-8",
        )

        r_run = assert_ok(run_cmd(["thea", "run"], cwd=proj, env=env), "run dir entry + multi paths")
        assert r_run.stdout == "42\n", r_run.stdout

        # Prove `thea check` works cleanly with all extra paths & single-file staging
        r_chk = assert_ok(run_cmd(["thea", "check", "--json"], cwd=proj, env=env), "check --json")
        assert json.loads(r_chk.stdout) == [], r_chk.stdout

        # Prove sibling file in `helpers/` did NOT leak!
        (proj / "apps" / "nova" / "leak_check.th").write_text(
            "import secret_sibling\nprint(secret_sibling.leak())\n",
            encoding="utf-8",
        )
        assert_fail(
            run_cmd(["thea", "check", "apps/nova/leak_check.th"], cwd=proj, env=env),
            "single-file path must not leak sibling",
        )

        # Verify glob `paths = ["shared/*"]` + `include_paths` alias lets `import ops` work directly
        (proj / "thea.toml").write_text(
            '[project]\n'
            'name = "path_demo"\n'
            'version = "0.1.0"\n'
            'entry = "apps/nova"\n'
            'include_paths = ["shared/*"]\n'
            'module_paths = ["helpers/extra.th"]\n',
            encoding="utf-8",
        )
        (proj / "apps" / "nova" / "main.th").write_text(
            "import ops\n"
            "import extra\n"
            "print(ops.scale_add(5, 6) + extra.bonus())\n",
            encoding="utf-8",
        )
        r_glob = assert_ok(run_cmd(["thea", "run"], cwd=proj, env=env), "run glob include_paths + module_paths")
        assert r_glob.stdout == "41\n", r_glob.stdout

    print("  [PASS] 1. [project] multi-dir/glob/single-file paths, colon-dir staging, & directory entry", flush=True)


# ---------------------------------------------------------------------------
# Suite 2: Multi-target build graph + Native C11 interop + Profiles
# ---------------------------------------------------------------------------
def test_suite2_multitarget_c_interop_and_profiles() -> None:
    with tempfile.TemporaryDirectory(prefix="thea-v2-targets-", dir="/tmp") as td:
        work = Path(td)
        env = make_thea_env(work / "_bin")
        proj = work / "nova_suite"

        # Directory structure:
        #   engine/core/vec.th
        #   shared/math/ops.th
        #   native/include/accel_priv.h
        #   native/public_inc/accel_pub.h
        #   native/accel.c
        #   core_static/lib.th + core_static/c_helper.c
        #   obj_mod/lib.th
        #   plugin/lib.th
        #   apps/nova/main.th
        #   apps/tool/main.th
        for rel in (
            "engine/core",
            "shared/math",
            "native/include",
            "native/public_inc",
            "core_static",
            "obj_mod",
            "plugin",
            "apps/nova",
            "apps/tool",
        ):
            (proj / rel).mkdir(parents=True)

        (proj / "engine" / "core" / "vec.th").write_text(
            "public\nvec_dot(ax: Int, ay: Int, bx: Int, by: Int) -> Int = ax * bx + ay * by\n",
            encoding="utf-8",
        )
        (proj / "shared" / "math" / "ops.th").write_text(
            "public\nplus_two(x: Int) -> Int = x + 2\n",
            encoding="utf-8",
        )
        (proj / "native" / "include" / "accel_priv.h").write_text(
            "#define PRIV_BIAS 3\n",
            encoding="utf-8",
        )
        (proj / "native" / "public_inc" / "accel_pub.h").write_text(
            "#define PUB_FACTOR 2\n",
            encoding="utf-8",
        )
        (proj / "native" / "accel.c").write_text(
            '#include <stdint.h>\n'
            '#include "accel_priv.h"\n'
            '#include "accel_pub.h"\n'
            "int64_t accel_compute(int64_t x) {\n"
            "#ifdef ENABLE_SIMD\n"
            "    return x * PUB_FACTOR + FOO + PRIV_BIAS;\n"
            "#else\n"
            "    return -1;\n"
            "#endif\n"
            "}\n",
            encoding="utf-8",
        )
        (proj / "core_static" / "lib.th").write_text(
            'export extern "C" static_add\n'
            "no_alloc static_add(a: Int, b: Int) -> Int = a + b\n",
            encoding="utf-8",
        )
        (proj / "core_static" / "c_helper.c").write_text(
            "#include <stdint.h>\n"
            '#include "accel_pub.h"\n'
            "int64_t c_static_helper(int64_t x) { return x * PUB_FACTOR + 1; }\n",
            encoding="utf-8",
        )
        (proj / "obj_mod" / "lib.th").write_text(
            'export extern "C" obj_triple\n'
            "no_alloc obj_triple(x: Int) -> Int = x * 3\n",
            encoding="utf-8",
        )
        (proj / "plugin" / "lib.th").write_text(
            'export extern "C" plugin_mul\n'
            "plugin_mul(a: Int, b: Int) -> Int = a * b\n",
            encoding="utf-8",
        )
        (proj / "apps" / "nova" / "main.th").write_text(
            "import vec\n"
            "import math.ops\n"
            "a = vec.vec_dot(2, 3, 4, 5)\n"          # 23
            "b = ops.plus_two(a)\n"                  # 25
            'c = c_call_i64("accel_compute", "i", 5)\n'  # 5*2 + 7 + 3 = 20
            'd = c_call_i64("static_add", "ii", b, c)\n' # 45
            'e = c_call_i64("c_static_helper", "i", 4)\n' # 4*2 + 1 = 9
            'f = c_call_i64("obj_triple", "i", 4)\n'      # 12
            'g = c_call_i64("plugin_mul", "ii", 3, 7)\n'  # 21
            "args = arguments()\n"
            'tag = if len(args) > 0 then head(args) else "none"\n'
            'print(tag + ":" + number_text(d) + "," + number_text(e) + "," + number_text(f) + "," + number_text(g))\n',
            encoding="utf-8",
        )
        (proj / "apps" / "tool" / "main.th").write_text(
            "import vec\n"
            "args = arguments()\n"
            'tag = if len(args) > 0 then head(args) else "bare"\n'
            'print("tool:" + tag + ":" + number_text(vec.vec_dot(1, 2, 3, 4)))\n',
            encoding="utf-8",
        )

        (proj / "thea.toml").write_text(
            '[project]\n'
            'name = "nova_suite"\n'
            'version = "0.2.0"\n'
            'paths = ["shared"]\n\n'
            '[profile.bench]\n'
            'opt = "speed"\n'
            'lto = true\n'
            'fma = true\n'
            'symbols = "functions"\n\n'
            '[target.engine]\n'
            'kind = "lib"\n'
            'public_paths = ["engine/core"]\n'
            'c_sources = ["native/*.c"]\n'
            'c_include_dirs = ["native/include"]\n'
            'public_c_include_dirs = ["native/public_inc"]\n'
            'c_defines = ["FOO=7", "ENABLE_SIMD"]\n'
            'link_libs = ["m"]\n\n'
            '[target.core_static]\n'
            'kind = "static"\n'
            'entry = "core_static"\n'
            'c_sources = ["core_static/*.c"]\n'
            'uses = ["engine"]\n\n'
            '[target.obj_mod]\n'
            'kind = "object"\n'
            'entry = "obj_mod"\n\n'
            '[target.plugin]\n'
            'kind = "shared"\n'
            'entry = "plugin"\n\n'
            '[target.nova]\n'
            'kind = "bin"\n'
            'entry = "apps/nova"\n'
            'uses = ["engine", "core_static", "obj_mod", "plugin"]\n\n'
            '[target.tool]\n'
            'kind = "bin"\n'
            'entry = "apps/tool"\n'
            'uses = ["engine"]\n'
            'default = false\n',
            encoding="utf-8",
        )

        # Bare `thea build` builds default targets (engine, core_static, obj_mod, plugin, nova) in topo order — NOT tool!
        assert_ok(run_cmd(["thea", "build"], cwd=proj, env=env), "thea build default targets")
        dbg = proj / "target" / "debug"
        assert (dbg / "libcore_static.a").is_file() and (dbg / "libcore_static.h").is_file()
        assert (dbg / "obj_mod.o").is_file() and (dbg / "obj_mod.h").is_file()
        assert (dbg / f"libplugin{SHARED_EXT}").is_file() and (dbg / "libplugin.h").is_file()
        assert (dbg / "nova").is_file()
        assert not (dbg / "tool").exists(), "default=false target should not build on bare `thea build`"

        # Verify shared library via live ctypes!
        cdll = ctypes.CDLL(str(dbg / f"libplugin{SHARED_EXT}"))
        cdll.plugin_mul.argtypes = [ctypes.c_int64, ctypes.c_int64]
        cdll.plugin_mul.restype = ctypes.c_int64
        assert cdll.plugin_mul(6, 7) == 42

        # Execute built `nova` directly from `/tmp` with ZERO DYLD/LD_LIBRARY_PATH!
        r_direct = assert_ok(run_cmd([str(dbg / "nova"), "direct"], cwd="/tmp", env=env), "run nova from /tmp")
        assert r_direct.stdout == "direct:45,9,12,21\n", r_direct.stdout

        # Header change invalidates cached C object automatically!
        (proj / "native" / "include" / "accel_priv.h").write_text("#define PRIV_BIAS 13\n", encoding="utf-8")
        r_rebuilt = assert_ok(run_cmd(["thea", "run", "nova", "--", "rebuilt"], cwd=proj, env=env), "rebuild on header edit")
        assert r_rebuilt.stdout == "rebuilt:55,9,12,21\n", r_rebuilt.stdout

        # Custom profile `--profile bench` (`lto = true`, `fma = true`, `opt = "speed"`)
        assert_ok(run_cmd(["thea", "build", "nova", "--profile", "bench"], cwd=proj, env=env), "build --profile bench")
        bench_exe = proj / "target" / "bench" / "nova"
        assert bench_exe.is_file(), f"Missing bench output: {bench_exe}"
        assert assert_ok(run_cmd([str(bench_exe), "bench"], cwd="/tmp", env=env), "run bench exe").stdout == "bench:55,9,12,21\n"

        # `thea build --all` builds `tool` too, and `thea run tool -- arg1` works!
        assert_ok(run_cmd(["thea", "build", "--all"], cwd=proj, env=env), "thea build --all")
        assert (dbg / "tool").is_file()
        r_tool = assert_ok(run_cmd(["thea", "run", "tool", "--", "cli_ok"], cwd=proj, env=env), "thea run tool")
        assert r_tool.stdout == "tool:cli_ok:11\n", r_tool.stdout

        # `thea run --bin tool -- via_flag`
        r_bin = assert_ok(run_cmd(["thea", "run", "--bin", "tool", "--", "via_flag"], cwd=proj, env=env), "thea run --bin tool")
        assert r_bin.stdout == "tool:via_flag:11\n", r_bin.stdout

        # `thea check tool --json` (checking a specific target by name)
        r_ct = assert_ok(run_cmd(["thea", "check", "tool", "--json"], cwd=proj, env=env), "thea check tool --json")
        assert json.loads(r_ct.stdout) == [], r_ct.stdout

        # Verify `kind = "lib"` auto-exports `sources` directories as `public_paths` when neither `public_paths` nor `paths` is set!
        auto_proj = work / "auto_export_demo"
        (auto_proj / "auto_lib" / "sub").mkdir(parents=True)
        (auto_proj / "app").mkdir(parents=True)
        (auto_proj / "auto_lib" / "sub" / "helper_auto.th").write_text(
            "public\nmagic() -> Int = 123\n", encoding="utf-8"
        )
        (auto_proj / "app" / "main.th").write_text(
            "import helper_auto\nprint(helper_auto.magic())\n", encoding="utf-8"
        )
        (auto_proj / "thea.toml").write_text(
            '[project]\nname = "auto_export_demo"\nversion = "0.1.0"\n\n'
            '[target.auto_lib]\nkind = "lib"\nsources = ["auto_lib/**/*.th"]\n\n'
            '[target.app]\nkind = "bin"\nentry = "app"\nuses = ["auto_lib"]\n',
            encoding="utf-8",
        )
        assert assert_ok(run_cmd(["thea", "run"], cwd=auto_proj, env=env), "auto-export lib sources").stdout == "123\n"

    print("  [PASS] 2. Multi-target DAG (lib/static/object/shared/bin), C11 interop, header cache, & --profile bench", flush=True)


# ---------------------------------------------------------------------------
# Suite 3: Prebuilt .o (`objects`/`public_objects`) & .dylib/.so/.a (`libraries`) + OS Overrides
# ---------------------------------------------------------------------------
def test_suite3_prebuilt_objects_libraries_and_os_overrides() -> None:
    with tempfile.TemporaryDirectory(prefix="thea-v2-prebuilt-", dir="/tmp") as td:
        work = Path(td)
        env = make_thea_env(work / "_bin")
        clang = find_host_clang()
        ar = find_host_ar()

        proj = work / "prebuilt_demo"
        (proj / "src").mkdir(parents=True)
        (proj / "prebuilt").mkdir(parents=True)
        (proj / "vendor" / "lib").mkdir(parents=True)
        (proj / "vendor" / "static").mkdir(parents=True)
        tmp_c = work / "_c_src"
        tmp_c.mkdir()

        # 1. Prebuilt `.o`
        c_add = tmp_c / "ext_add.c"
        c_add.write_text("#include <stdint.h>\nint64_t ext_add(int64_t a, int64_t b) { return a + b; }\n", encoding="utf-8")
        assert_ok(run_cmd([clang, "-std=c11", "-O2", "-c", str(c_add), "-o", str(proj / "prebuilt" / "ext_add.o")]), "clang -c ext_add.o")

        # 2. Prebuilt `.dylib` (macOS with @rpath install_name) / `.so` (Linux)
        c_mul = tmp_c / "ext_mul.c"
        c_mul.write_text("#include <stdint.h>\nint64_t ext_mul(int64_t a, int64_t b) { return a * b; }\n", encoding="utf-8")
        shared_lib = proj / "vendor" / "lib" / f"libextmul{SHARED_EXT}"
        sh_cmd = [clang, "-std=c11", "-O2", "-shared"]
        if IS_MAC:
            sh_cmd.append(f"-Wl,-install_name,@rpath/libextmul{SHARED_EXT}")
        else:
            sh_cmd.append("-fPIC")
        sh_cmd.extend([str(c_mul), "-o", str(shared_lib)])
        assert_ok(run_cmd(sh_cmd), "clang -shared libextmul")

        # 3. Prebuilt `.a` inside `vendor/static/`
        c_sub = tmp_c / "ext_sub.c"
        c_sub.write_text("#include <stdint.h>\nint64_t ext_sub(int64_t a, int64_t b) { return a - b; }\n", encoding="utf-8")
        sub_o = tmp_c / "ext_sub.o"
        assert_ok(run_cmd([clang, "-std=c11", "-O2", "-c", str(c_sub), "-o", str(sub_o)]), "clang -c ext_sub.o")
        assert_ok(run_cmd([ar, "rcs", str(proj / "vendor" / "static" / "libextsub.a"), str(sub_o)]), "ar rcs libextsub.a")

        (proj / "src" / "main.th").write_text(
            'a = c_call_i64("ext_add", "ii", 15, 27)\n'
            'b = c_call_i64("ext_mul", "ii", 6, 7)\n'
            'c = c_call_i64("ext_sub", "ii", 50, 8)\n'
            'print(number_text(a) + "," + number_text(b) + "," + number_text(c))\n',
            encoding="utf-8",
        )
        (proj / "thea.toml").write_text(
            '[project]\n'
            'name = "prebuilt_demo"\n'
            'version = "0.1.0"\n\n'
            '[target.native_objs]\n'
            'kind = "lib"\n'
            'public_objects = ["prebuilt/*.o"]\n\n'
            '[target.app]\n'
            'kind = "bin"\n'
            'entry = "src/main.th"\n'
            'uses = ["native_objs"]\n'
            'libraries = ["vendor/static"]\n\n'
            '[target.app.macos]\n'
            'libraries = ["vendor/lib/*.dylib"]\n'
            'frameworks = ["CoreFoundation"]\n\n'
            '[target.app.linux]\n'
            'libraries = ["vendor/lib/*.so"]\n'
            'c_defines = ["LINUX_BUILD=1"]\n\n'
            '[target.app.windows]\n'
            'libraries = ["vendor/lib/*.dll"]\n'
            'c_defines = ["WIN_BUILD=1"]\n',
            encoding="utf-8",
        )

        # Build & execute from `/tmp` with ZERO DYLD_LIBRARY_PATH / LD_LIBRARY_PATH!
        assert_ok(run_cmd(["thea", "build"], cwd=proj, env=env), "build prebuilt objects + libraries")
        exe = proj / "target" / "debug" / "app"
        assert exe.is_file()
        r_run = assert_ok(run_cmd([str(exe)], cwd="/tmp", env=env), "run prebuilt exe from /tmp")
        assert r_run.stdout == "42,42,42\n", r_run.stdout

        # Verify per-OS override selection cleanly via native `thea build --plan --json`
        r_plan = assert_ok(run_cmd(["thea", "build", "--plan", "--json"], cwd=proj, env=env), "plan prebuilt OS overrides")
        plan_obj = json.loads(r_plan.stdout)
        assert plan_obj["ok"] is True, plan_obj
        app_plan = next(t for t in plan_obj["targets"] if t["name"] == "app")
        if IS_MAC:
            assert any(l.endswith("libextmul.dylib") for l in app_plan["libraries"]), app_plan
            assert "CoreFoundation" in app_plan.get("frameworks", []), app_plan
            assert "LINUX_BUILD=1" not in app_plan.get("c_defines", [])
            assert "WIN_BUILD=1" not in app_plan.get("c_defines", [])
        else:
            assert any(l.endswith("libextmul.so") for l in app_plan["libraries"]), app_plan
            assert "LINUX_BUILD=1" in app_plan.get("c_defines", []), app_plan
            assert not app_plan.get("frameworks", [])

    print("  [PASS] 3. Prebuilt .o (`objects`/`public_objects`), .dylib/.so/.a (`libraries` + RPATH), & per-OS overrides", flush=True)


# ---------------------------------------------------------------------------
# Suite 4: Path/Glob [tests] (`paths`, `exclude`, `uses`, `objects`) + `thea test --json`
# ---------------------------------------------------------------------------
def test_suite4_modern_tests_and_json_reports() -> None:
    with tempfile.TemporaryDirectory(prefix="thea-v2-tests-", dir="/tmp") as td:
        work = Path(td)
        env = make_thea_env(work / "_bin")
        clang = find_host_clang()

        proj = work / "test_demo"
        for rel in ("engine/core", "engine/sub", "native", "prebuilt", "tests/fixtures", "integration"):
            (proj / rel).mkdir(parents=True)

        (proj / "engine" / "core" / "vec.th").write_text(
            "public\nadd2(a: Int, b: Int) -> Int = a + b\n",
            encoding="utf-8",
        )
        (proj / "native" / "k.c").write_text(
            "#include <stdint.h>\nint64_t k_val(int64_t x) { return x * 5; }\n",
            encoding="utf-8",
        )
        c_pre = work / "pre_t.c"
        c_pre.write_text("#include <stdint.h>\nint64_t pre_t(int64_t x) { return x + 100; }\n", encoding="utf-8")
        assert_ok(run_cmd([clang, "-std=c11", "-O2", "-c", str(c_pre), "-o", str(proj / "prebuilt" / "pre_t.o")]), "clang pre_t.o")

        # 3 genuine tests + 1 broken fixture that MUST be excluded!
        (proj / "tests" / "unit_test.th").write_text(
            'import testing\nimport vec\n'
            'testing.assert_eq(vec.add2(20, 22), 42, "vec_add")\n'
            'testing.assert_eq(c_call_i64("k_val", "i", 6), 30, "c_kval")\n'
            'testing.assert_eq(c_call_i64("pre_t", "i", 7), 107, "prebuilt_obj")\n',
            encoding="utf-8",
        )
        (proj / "engine" / "sub" / "nested_test.th").write_text(
            'import testing\nimport vec\ntesting.assert_eq(vec.add2(1, 2), 3, "nested_glob")\n',
            encoding="utf-8",
        )
        (proj / "integration" / "smoke.th").write_text(
            'import testing\ntesting.assert_eq(7 * 6, 42, "explicit_single_file")\n',
            encoding="utf-8",
        )
        (proj / "tests" / "fixtures" / "broken_test.th").write_text(
            'this is intentionally invalid syntax !!!\n',
            encoding="utf-8",
        )

        (proj / "thea.toml").write_text(
            '[project]\n'
            'name = "test_demo"\n'
            'version = "0.1.0"\n\n'
            '[profile.fast]\n'
            'opt = "speed"\n'
            'fma = true\n\n'
            '[target.engine]\n'
            'kind = "lib"\n'
            'public_paths = ["engine/core"]\n'
            'c_sources = ["native/*.c"]\n\n'
            '[tests]\n'
            'paths = ["tests", "engine/**/*_test.th", "integration/smoke.th"]\n'
            'exclude = ["tests/fixtures/**"]\n'
            'uses = ["engine"]\n'
            'objects = ["prebuilt/*.o"]\n',
            encoding="utf-8",
        )

        # Human mode
        r_t = assert_ok(run_cmd(["thea", "test"], cwd=proj, env=env), "thea test multi-path/glob")
        assert "[PASS] tests/unit_test.th" in r_t.stdout, r_t.stdout
        assert "[PASS] engine/sub/nested_test.th" in r_t.stdout, r_t.stdout
        assert "[PASS] integration/smoke.th" in r_t.stdout, r_t.stdout
        assert "fixtures" not in r_t.stdout, r_t.stdout
        assert "3 passed; 0 failed; 3 total" in r_t.stdout, r_t.stdout

        # Agent JSON mode + custom `--profile fast`!
        r_tj = assert_ok(run_cmd(["thea", "test", "--profile", "fast", "--json"], cwd=proj, env=env), "thea test --json")
        tj = json.loads(r_tj.stdout)
        assert tj["schema_version"] == 1 and tj["ok"] is True, tj
        assert tj["passed"] == 3 and tj["failed"] == 0 and tj["total"] == 3, tj
        files = [r["file"] for r in tj["results"]]
        assert files == ["engine/sub/nested_test.th", "integration/smoke.th", "tests/unit_test.th"], files
        assert all(r["ok"] is True and r["exit_code"] == 0 and r["elapsed_ms"] >= 0 for r in tj["results"])

        # Failing test -> structured JSON report with `ok == False`!
        (proj / "tests" / "z_boom_test.th").write_text(
            'import testing\ntesting.assert_eq(1, 99, "boom_msg")\n',
            encoding="utf-8",
        )
        r_tf = run_cmd(["thea", "test", "--json"], cwd=proj, env=env)
        assert r_tf.returncode != 0
        tf = json.loads(r_tf.stdout)
        assert tf["schema_version"] == 1 and tf["ok"] is False and tf["passed"] == 3 and tf["failed"] == 1, tf
        boom = [r for r in tf["results"] if r["file"] == "tests/z_boom_test.th"][0]
        assert boom["ok"] is False and boom["exit_code"] != 0

    print("  [PASS] 4. Modern [tests] (paths/globs/exclude/uses/objects) & `thea test --json` (pass + fail)", flush=True)


# ---------------------------------------------------------------------------
# Suite 5: [workspace] (virtual root, globs, exclude, workspace deps, shorthand deps)
# ---------------------------------------------------------------------------
def test_suite5_workspace_and_shorthand_deps() -> None:
    with tempfile.TemporaryDirectory(prefix="thea-v2-ws-", dir="/tmp") as td:
        work = Path(td)
        env = make_thea_env(work / "_bin")
        ws = work / "mono_ws"

        for rel in (
            "libs/math_ext/modules",
            "libs/math_ext/extras",
            "libs/math_ext/tests",
            "libs/legacy",
            "apps/cli/src",
            "apps/cli/tests",
            "apps/extra_tool/src",
        ):
            (ws / rel).mkdir(parents=True)

        # Virtual workspace root (NO [project] or [package]!)
        (ws / "thea.toml").write_text(
            '[workspace]\n'
            'members = ["libs/*", "apps/*"]\n'
            'exclude = ["libs/legacy"]\n'
            'default_members = ["libs/math_ext", "apps/cli"]\n\n'
            '[workspace.dependencies]\n'
            'math_ext = "libs/math_ext"\n\n'
            '[profile.ws_fast]\n'
            'opt = "speed"\n',
            encoding="utf-8",
        )
        # Excluded legacy dir has NO thea.toml — must be cleanly ignored!
        (ws / "libs" / "legacy" / "README.txt").write_text("deprecated\n", encoding="utf-8")

        # Modern v2 library dependency with `public_paths`
        (ws / "libs" / "math_ext" / "thea.toml").write_text(
            '[project]\n'
            'name = "math_ext"\n'
            'version = "0.1.0"\n'
            'paths = ["modules"]\n\n'
            '[target.math_ext]\n'
            'kind = "lib"\n'
            'entry = "modules/lib.th"\n'
            'public_paths = ["modules", "extras"]\n\n'
            '[tests]\n'
            'paths = ["tests"]\n',
            encoding="utf-8",
        )
        (ws / "libs" / "math_ext" / "modules" / "lib.th").write_text(
            "public\ncube(x: Int) -> Int = x * x * x\n",
            encoding="utf-8",
        )
        (ws / "libs" / "math_ext" / "extras" / "bonus_mod.th").write_text(
            "public\nbonus_offset() -> Int = 15\n",
            encoding="utf-8",
        )
        (ws / "libs" / "math_ext" / "tests" / "cube_test.th").write_text(
            'import testing\nimport math_ext\ntesting.assert_eq(math_ext.cube(3), 27, "cube3")\n',
            encoding="utf-8",
        )

        # `apps/cli` inherits `math_ext = { workspace = true }`!
        (ws / "apps" / "cli" / "thea.toml").write_text(
            '[project]\n'
            'name = "cli"\n'
            'version = "0.1.0"\n\n'
            '[target.cli]\n'
            'kind = "bin"\n'
            'entry = "src/main.th"\n\n'
            '[dependencies]\n'
            'math_ext = { workspace = true }\n\n'
            '[tests]\n'
            'paths = ["tests"]\n',
            encoding="utf-8",
        )
        (ws / "apps" / "cli" / "src" / "main.th").write_text(
            "import math_ext\n"
            "import bonus_mod\n"
            "args = arguments()\n"
            'tag = if len(args) > 0 then head(args) else "ws"\n'
            'print(tag + "=" + number_text(math_ext.cube(3) + bonus_mod.bonus_offset()))\n',
            encoding="utf-8",
        )
        (ws / "apps" / "cli" / "tests" / "cli_test.th").write_text(
            'import testing\nimport math_ext\nimport bonus_mod\n'
            'testing.assert_eq(math_ext.cube(3) + bonus_mod.bonus_offset(), 42, "cli42")\n',
            encoding="utf-8",
        )

        # `apps/extra_tool` uses shorthand path string `math_ext = "../../libs/math_ext"`!
        (ws / "apps" / "extra_tool" / "thea.toml").write_text(
            '[project]\n'
            'name = "extra_tool"\n'
            'version = "0.1.0"\n\n'
            '[target.extra_tool]\n'
            'kind = "bin"\n'
            'entry = "src/main.th"\n\n'
            '[dependencies]\n'
            'math_ext = "../../libs/math_ext"\n',
            encoding="utf-8",
        )
        (ws / "apps" / "extra_tool" / "src" / "main.th").write_text(
            "import math_ext\nprint(math_ext.cube(4))\n",
            encoding="utf-8",
        )

        # Workspace root `thea build` builds default_members ONLY
        assert_ok(run_cmd(["thea", "build"], cwd=ws, env=env), "workspace root thea build")
        assert (ws / "apps" / "cli" / "target" / "debug" / "cli").is_file()
        assert not (ws / "apps" / "extra_tool" / "target" / "debug" / "extra_tool").exists()

        # Workspace root `thea build --all` builds extra_tool too!
        assert_ok(run_cmd(["thea", "build", "--all"], cwd=ws, env=env), "workspace root thea build --all")
        assert (ws / "apps" / "extra_tool" / "target" / "debug" / "extra_tool").is_file()

        # Workspace root `thea run cli -- hello` & `thea run extra_tool`
        assert assert_ok(run_cmd(["thea", "run", "cli", "--", "hello"], cwd=ws, env=env), "ws run cli").stdout == "hello=42\n"
        assert assert_ok(run_cmd(["thea", "run", "extra_tool"], cwd=ws, env=env), "ws run extra_tool").stdout == "64\n"

        # Running inside member `apps/cli/` inherits `[workspace.dependencies]` AND `[profile.ws_fast]`!
        r_mem = assert_ok(run_cmd(["thea", "run", "--profile", "ws_fast", "--", "sub"], cwd=ws / "apps" / "cli", env=env), "member run with inherited ws profile")
        assert r_mem.stdout == "sub=42\n", r_mem.stdout
        assert (ws / "apps" / "cli" / "target" / "ws_fast" / "cli").is_file()

        # Workspace root `thea check --json` & `thea test --json`
        r_wchk = assert_ok(run_cmd(["thea", "check", "--json"], cwd=ws, env=env), "ws check --json")
        assert json.loads(r_wchk.stdout) == [], r_wchk.stdout

        r_wt = assert_ok(run_cmd(["thea", "test", "--json"], cwd=ws, env=env), "ws test --json")
        wt = json.loads(r_wt.stdout)
        assert wt["schema_version"] == 1 and wt["ok"] is True and wt["passed"] == 2 and wt["failed"] == 0, wt

        # Workspace root `thea build --plan --json` & `thea build --json` & `thea check cli --json`
        r_wp = assert_ok(run_cmd(["thea", "build", "--plan", "--json"], cwd=ws, env=env), "ws build --plan --json")
        wp = json.loads(r_wp.stdout)
        assert wp["schema_version"] == 1 and wp["ok"] is True and wp["is_workspace"] is True, wp
        member_names = [m["name"] for m in wp["members"]]
        assert member_names == ["math_ext", "cli"], member_names

        r_wbj = assert_ok(run_cmd(["thea", "build", "--json"], cwd=ws, env=env), "ws build --json")
        wbj = json.loads(r_wbj.stdout)
        assert wbj["schema_version"] == 1 and wbj["ok"] is True and len(wbj["targets"]) == 2, wbj

        r_wcm = assert_ok(run_cmd(["thea", "check", "cli", "--json"], cwd=ws, env=env), "ws check cli --json")
        assert json.loads(r_wcm.stdout) == [], r_wcm.stdout

        # Hybrid workspace root (BOTH [project] AND [workspace] at root!)
        hyb = work / "hybrid_ws"
        (hyb / "src").mkdir(parents=True)
        (hyb / "sub_lib" / "src").mkdir(parents=True)
        (hyb / "sub_lib" / "thea.toml").write_text(
            '[project]\nname = "sub_lib"\nversion = "0.1.0"\n\n[target.sub_lib]\nkind = "lib"\nentry = "src/lib.th"\n',
            encoding="utf-8",
        )
        (hyb / "sub_lib" / "src" / "lib.th").write_text("public\nval() -> Int = 77\n", encoding="utf-8")
        (hyb / "thea.toml").write_text(
            '[project]\nname = "root_app"\nversion = "0.1.0"\n\n'
            '[workspace]\nmembers = ["sub_lib"]\n\n'
            '[target.root_app]\nkind = "bin"\nentry = "src/main.th"\n\n'
            '[dependencies]\nsub_lib = "sub_lib"\n',
            encoding="utf-8",
        )
        (hyb / "src" / "main.th").write_text("import sub_lib\nprint(sub_lib.val())\n", encoding="utf-8")
        assert assert_ok(run_cmd(["thea", "run"], cwd=hyb, env=env), "hybrid workspace root run").stdout == "77\n"

    print("  [PASS] 5. Virtual [workspace] (globs, exclude, default_members, workspace deps, shorthand deps, root CLI)", flush=True)


# ---------------------------------------------------------------------------
# Suite 6: Agent-First Introspection (`--plan --json`, `build --json`, `did_you_mean` + `fix_hint`)
# ---------------------------------------------------------------------------
def test_suite6_agent_introspection_and_json_diagnostics() -> None:
    with tempfile.TemporaryDirectory(prefix="thea-v2-agent-", dir="/tmp") as td:
        work = Path(td)
        env = make_thea_env(work / "_bin")
        proj = work / "agent_app"
        (proj / "src").mkdir(parents=True)
        (proj / "tests").mkdir(parents=True)
        (proj / "src" / "main.th").write_text("print(42)\n", encoding="utf-8")
        (proj / "tests" / "ok_test.th").write_text('import testing\ntesting.assert_eq(1, 1, "ok")\n', encoding="utf-8")
        (proj / "thea.toml").write_text(
            '[project]\n'
            'name = "agent_app"\n'
            'version = "0.1.0"\n'
            'paths = ["src"]\n\n'
            '[profile.bench]\n'
            'opt = "speed"\n'
            'lto = true\n\n'
            '[target.nova]\n'
            'kind = "bin"\n'
            'entry = "src/main.th"\n\n'
            '[tests]\n'
            'paths = ["tests"]\n',
            encoding="utf-8",
        )

        # 6a. `thea build --plan --json` (and bare `--plan`) resolves everything WITHOUT compiling or writing target/ or thea.lock!
        r_plan = assert_ok(run_cmd(["thea", "build", "--plan", "--json"], cwd=proj, env=env), "thea build --plan --json")
        plan = json.loads(r_plan.stdout)
        r_plan_bare = assert_ok(run_cmd(["thea", "build", "--plan"], cwd=proj, env=env), "thea build --plan")
        assert json.loads(r_plan_bare.stdout) == plan
        assert plan["schema_version"] == 1 and plan["ok"] is True and plan["is_workspace"] is False, plan
        assert plan["project"]["name"] == "agent_app"
        assert "bench" in plan["profiles"] and plan["profiles"]["bench"]["lto"] is True
        assert len(plan["targets"]) == 1 and plan["targets"][0]["name"] == "nova"
        assert plan["targets"][0]["output"].endswith("/target/debug/nova")
        assert len(plan["tests"]["discovered_files"]) == 1
        assert plan["dependencies"]["lockfile_exists"] is False
        assert not (proj / "target").exists(), "--plan MUST NOT compile!"
        assert not (proj / ".thea").exists(), "--plan MUST NOT create .thea/!"
        assert not (proj / "thea.lock").exists(), "--plan MUST NOT mutate thea.lock!"

        # 6b. `thea build --json` compiles and emits pure deterministic JSON build report!
        r_bj = assert_ok(run_cmd(["thea", "build", "--json"], cwd=proj, env=env), "thea build --json")
        bj = json.loads(r_bj.stdout)
        assert bj["schema_version"] == 1 and bj["ok"] is True and bj["diagnostics"] == [], bj
        assert len(bj["targets"]) == 1
        t0 = bj["targets"][0]
        assert t0["name"] == "nova" and t0["kind"] == "bin" and t0["size_bytes"] > 0 and t0["elapsed_ms"] >= 0
        assert Path(t0["output"]).is_file()

        # 6c. Typo'd CLI target & profile return structured `did_you_mean` + `fix_hint`!
        r_bad_t = run_cmd(["thea", "build", "novaa", "--json"], cwd=proj, env=env)
        assert r_bad_t.returncode != 0
        dt = json.loads(r_bad_t.stdout)
        assert dt["ok"] is False and dt["diagnostics"][0]["code"] == "THP006", dt
        assert "nova" in dt["diagnostics"][0]["did_you_mean"], dt
        assert dt["diagnostics"][0]["fix_hint"], dt

        r_bad_p = run_cmd(["thea", "build", "--profile", "bnch", "--json"], cwd=proj, env=env)
        assert r_bad_p.returncode != 0
        dp = json.loads(r_bad_p.stdout)
        assert dp["ok"] is False and dp["diagnostics"][0]["code"] == "THP007", dp
        assert "bench" in dp["diagnostics"][0]["did_you_mean"], dp
        assert dp["diagnostics"][0]["fix_hint"], dp

        # 6d. Compiler error in project `thea build --json` returns structured JSON with `ok == False`!
        (proj / "src" / "main.th").write_text('x: Int = "wrong"\nprint(x)\n', encoding="utf-8")
        r_cerr = run_cmd(["thea", "build", "--json"], cwd=proj, env=env)
        assert r_cerr.returncode != 0
        dc = json.loads(r_cerr.stdout)
        assert dc["schema_version"] == 1 and dc["ok"] is False and len(dc["diagnostics"]) >= 1, dc

        # 6e. Typo'd manifest key (`knd` -> `kind`) and typo'd section (`[projct]` -> `project`)
        bad_key_dir = work / "bad_key_proj"
        bad_key_dir.mkdir()
        (bad_key_dir / "thea.toml").write_text(
            '[project]\nname = "bad_key"\nversion = "0.1.0"\n\n[target.app]\nknd = "bin"\n',
            encoding="utf-8",
        )
        r_bk = run_cmd(["thea", "build", "--plan", "--json"], cwd=bad_key_dir, env=env)
        assert r_bk.returncode != 0
        bk = json.loads(r_bk.stdout)
        assert bk["ok"] is False and bk["diagnostics"][0]["code"] == "THP003", bk
        assert "kind" in bk["diagnostics"][0]["did_you_mean"], bk
        assert "kind" in (bk["diagnostics"][0]["fix_hint"] or ""), bk

        bad_sec_dir = work / "bad_sec_proj"
        bad_sec_dir.mkdir()
        (bad_sec_dir / "thea.toml").write_text('[projct]\nname = "x"\nversion = "0.1.0"\n', encoding="utf-8")
        r_bs = run_cmd(["thea", "build", "--plan", "--json"], cwd=bad_sec_dir, env=env)
        assert r_bs.returncode != 0
        bs = json.loads(r_bs.stdout)
        assert bs["ok"] is False and bs["diagnostics"][0]["code"] == "THP002", bs
        assert "project" in bs["diagnostics"][0]["did_you_mean"], bs

        # Also verify `thea check --json` surfaces structured `did_you_mean` + `fix_hint`!
        r_chk_typo = run_cmd(["thea", "check", "--json"], cwd=bad_key_dir, env=env)
        assert r_chk_typo.returncode != 0
        chk_diags = json.loads(r_chk_typo.stdout)
        assert chk_diags[0]["code"] == "THP003" and "kind" in chk_diags[0]["did_you_mean"], chk_diags

    print("  [PASS] 6. Agent introspection (`--plan --json`, `build --json`, fuzzy `did_you_mean` + `fix_hint`)", flush=True)


# ---------------------------------------------------------------------------
# Suite 7: Strict Error & Security Validation Matrix
# ---------------------------------------------------------------------------
def test_suite7_security_and_validation_matrix() -> None:
    with tempfile.TemporaryDirectory(prefix="thea-v2-sec-", dir="/tmp") as td:
        work = Path(td)
        env = make_thea_env(work / "_bin")

        cases = [
            (
                "both_project_and_package",
                '[project]\nname = "a"\nversion = "0.1.0"\n\n[package]\nname = "a"\nversion = "0.1.0"\n',
                "both [project] and [package]",
            ),
            (
                "both_tests_and_test",
                '[project]\nname = "a"\nversion = "0.1.0"\n\n[tests]\npaths = ["tests"]\n\n[test]\ndir = "tests"\n',
                "both [tests] and [test]",
            ),
            (
                "target_uses_cycle",
                '[project]\nname = "a"\nversion = "0.1.0"\n\n'
                '[target.a]\nkind = "lib"\nuses = ["b"]\n\n'
                '[target.b]\nkind = "lib"\nuses = ["a"]\n',
                "circular target dependency",
            ),
            (
                "target_uses_unknown",
                '[project]\nname = "a"\nversion = "0.1.0"\n\n'
                '[target.app]\nkind = "bin"\nuses = ["ghost"]\n',
                "unknown target",
            ),
            (
                "target_unknown_profile",
                '[project]\nname = "a"\nversion = "0.1.0"\n\n'
                '[target.app]\nkind = "bin"\nprofile = "nonexistent"\n',
                "unknown profile",
            ),
            (
                "escape_project_paths",
                '[project]\nname = "a"\nversion = "0.1.0"\npaths = ["../outside"]\n',
                "path escape",
            ),
            (
                "escape_glob_paths",
                '[project]\nname = "a"\nversion = "0.1.0"\npaths = ["src/*/../../outside"]\n',
                "path escape",
            ),
            (
                "escape_c_sources",
                '[project]\nname = "a"\nversion = "0.1.0"\n\n[target.a]\nc_sources = ["../../evil.c"]\n',
                "path escape",
            ),
            (
                "non_c_in_c_sources",
                '[project]\nname = "a"\nversion = "0.1.0"\n\n[target.a]\nc_sources = ["native/evil.s"]\n',
                "only .c files",
            ),
            (
                "escape_c_include_dirs",
                '[project]\nname = "a"\nversion = "0.1.0"\n\n[target.a]\nc_include_dirs = ["/etc"]\n',
                "path escape",
            ),
            (
                "escape_link_dirs",
                '[project]\nname = "a"\nversion = "0.1.0"\n\n[target.a]\nlink_dirs = ["../lib"]\n',
                "path escape",
            ),
            (
                "escape_objects",
                '[project]\nname = "a"\nversion = "0.1.0"\n\n[target.a]\nobjects = ["../evil.o"]\n',
                "path escape",
            ),
            (
                "non_obj_in_objects",
                '[project]\nname = "a"\nversion = "0.1.0"\n\n[target.a]\nobjects = ["src/main.th"]\n',
                "not an object file",
            ),
            (
                "escape_libraries_glob",
                '[project]\nname = "a"\nversion = "0.1.0"\n\n[target.a]\nlibraries = ["../outside/*.so"]\n',
                "path escape",
            ),
            (
                "escape_workspace_members",
                '[workspace]\nmembers = ["../outside/*"]\n',
                "path escape",
            ),
            (
                "c_define_flag_injection",
                '[project]\nname = "a"\nversion = "0.1.0"\n\n[target.a]\nc_defines = ["FOO=1 -O0"]\n',
                "c_define",
            ),
            (
                "c_define_shell_injection",
                '[project]\nname = "a"\nversion = "0.1.0"\n\n[target.a]\nc_defines = ["FOO=$(id)"]\n',
                "disallowed c_define",
            ),
            (
                "profile_cpu_injection",
                '[project]\nname = "a"\nversion = "0.1.0"\n\n[profile.p]\ncpu = "-mcpu=evil"\n',
                "disallowed value",
            ),
            (
                "profile_target_injection",
                '[project]\nname = "a"\nversion = "0.1.0"\n\n[profile.p]\ntarget = "--evil"\n',
                "disallowed value",
            ),
            (
                "framework_injection",
                '[project]\nname = "a"\nversion = "0.1.0"\n\n[target.a]\nframeworks = ["Metal -Wl,evil"]\n',
                "disallowed framework",
            ),
            (
                "link_libs_flag_injection",
                '[project]\nname = "a"\nversion = "0.1.0"\n\n[target.a]\nlink_libs = ["-Wl,-plugin,/tmp/pwn.so"]\n',
                "disallowed linker flag",
            ),
            (
                "libraries_response_file",
                '[project]\nname = "a"\nversion = "0.1.0"\n\n[target.a]\nlibraries = ["@/tmp/evil.rsp"]\n',
                "response file",
            ),
            (
                "os_override_escape_checked_cross_os",
                '[project]\nname = "a"\nversion = "0.1.0"\n\n[target.a]\nkind = "bin"\n[target.a.windows]\nlink_dirs = ["../../outside"]\n',
                "path escape",
            ),
        ]

        for label, body, needle in cases:
            d = work / f"sec_{label}"
            (d / "src").mkdir(parents=True)
            (d / "src" / "main.th").write_text("print(1)\n", encoding="utf-8")
            (d / "thea.toml").write_text(body, encoding="utf-8")
            assert_fail(run_cmd(["thea", "build"], cwd=d, env=env), label, needle)

        # Symlink escapes inside `paths`, `c_sources`, `objects`, and `workspace.members`!
        outside_th = work / "outside_mod.th"
        outside_th.write_text("public\nx() -> Int = 1\n", encoding="utf-8")
        outside_c = work / "outside_src.c"
        outside_c.write_text("int f(void) { return 1; }\n", encoding="utf-8")
        outside_o = work / "outside_obj.o"
        outside_o.write_bytes(b"\x00")
        outside_dir = work / "outside_member"
        outside_dir.mkdir()
        (outside_dir / "thea.toml").write_text('[project]\nname = "evil"\nversion = "0.1.0"\n', encoding="utf-8")

        sym_cases = [
            ("symlink_in_paths", "mod", "leak.th", outside_th, '[project]\nname = "s1"\nversion = "0.1.0"\npaths = ["mod/*.th"]\n'),
            ("symlink_in_c_sources", "native", "leak.c", outside_c, '[project]\nname = "s2"\nversion = "0.1.0"\n\n[target.s2]\nc_sources = ["native/*.c"]\n'),
            ("symlink_in_objects", "objs", "leak.o", outside_o, '[project]\nname = "s3"\nversion = "0.1.0"\n\n[target.s3]\nobjects = ["objs/*.o"]\n'),
            ("symlink_in_ws_members", "libs", "evil", outside_dir, '[workspace]\nmembers = ["libs/*"]\n'),
        ]
        for label, sub, fname, target_p, body in sym_cases:
            d = work / label
            (d / "src").mkdir(parents=True)
            (d / "src" / "main.th").write_text("print(1)\n", encoding="utf-8")
            (d / sub).mkdir(parents=True)
            (d / sub / fname).symlink_to(target_p)
            (d / "thea.toml").write_text(body, encoding="utf-8")
            assert_fail(run_cmd(["thea", "build"], cwd=d, env=env), label, "path escape")

    print("  [PASS] 7. Security & validation matrix (23 manifest/flag/cycle/conflict checks + 4 symlink escapes)", flush=True)


# ---------------------------------------------------------------------------
# Suite 8: Cross-Platform Native CLI Parity (4-Target IR + Multi-Target Plan)
# ---------------------------------------------------------------------------
def test_suite8_cross_platform_parity() -> None:
    assert THEA_NATIVE.is_file() and os.access(THEA_NATIVE, os.X_OK), f"Missing native CLI: {THEA_NATIVE}"
    assert COMPILER_BIN.is_file(), f"Missing compiler: {COMPILER_BIN}"
    assert_ok(
        run_cmd(
            [
                sys.executable,
                "-m",
                "py_compile",
                str(TOOLS_DIR / "build_common.py"),
                str(TOOLS_DIR / "build_macos.py"),
                str(TOOLS_DIR / "build_linux.py"),
                str(TOOLS_DIR / "build_windows.py"),
                str(TOOLS_DIR / "package_release.py"),
            ]
        ),
        "py_compile bootstrap & packager scripts",
    )

    with tempfile.TemporaryDirectory(prefix="thea-v2-xplat-", dir="/tmp") as td:
        tmp = Path(td)
        env = make_thea_env(tmp / "_bin")

        # 8a. Cross-target LLVM IR compilation of pure-Thea CLI across all 4 targets
        cli_main = TOOLS_DIR / "cli" / "main.th"
        for triple in (
            "aarch64-apple-darwin",
            "x86_64-unknown-linux-gnu",
            "aarch64-unknown-linux-gnu",
            "x86_64-pc-windows-msvc",
        ):
            ll_out = tmp / f"cli_{triple}.ll"
            assert_ok(
                run_cmd(
                    [
                        str(COMPILER_BIN),
                        "llvm",
                        str(cli_main),
                        str(ll_out),
                        str(ROOT / "library"),
                        triple,
                        "speed",
                    ],
                    timeout=180.0,
                ),
                f"emit tools/cli/main.th IR for {triple}",
            )
            assert f'target triple = "{triple}"' in ll_out.read_text(encoding="utf-8")

        # 8b. Live zero-Python native `--plan --json` on a multi-OS `thea.toml` v2 project
        proj = tmp / "xplat_app"
        for rel in ("src", "core_static", "plugin", "vendor/lib", "prebuilt"):
            (proj / rel).mkdir(parents=True)
        (proj / "src" / "main.th").write_text("print(1)\n", encoding="utf-8")
        (proj / "core_static" / "lib.th").write_text('export extern "C" f\nf() -> Int = 1\n', encoding="utf-8")
        (proj / "plugin" / "lib.th").write_text('export extern "C" g\ng() -> Int = 2\n', encoding="utf-8")
        (proj / "prebuilt" / "extra.o").write_bytes(b"OBJ")
        (proj / "prebuilt" / "extra.obj").write_bytes(b"COFF")
        (proj / "vendor" / "lib" / "libfoo.dylib").write_bytes(b"DYLIB")
        (proj / "vendor" / "lib" / "libfoo.so").write_bytes(b"SO")
        (proj / "vendor" / "lib" / "foo.dll").write_bytes(b"DLL")
        (proj / "vendor" / "lib" / "foo.lib").write_bytes(b"LIB")

        (proj / "thea.toml").write_text(
            '[project]\n'
            'name = "xplat_app"\n'
            'version = "0.1.0"\n\n'
            '[profile.fast]\n'
            'opt = "speed"\n'
            'fma = true\n\n'
            '[target.core_static]\n'
            'kind = "static"\n'
            'entry = "core_static"\n\n'
            '[target.plugin]\n'
            'kind = "shared"\n'
            'entry = "plugin"\n\n'
            '[target.app]\n'
            'kind = "bin"\n'
            'entry = "src/main.th"\n'
            'uses = ["core_static", "plugin"]\n\n'
            '[target.app.macos]\n'
            'objects = ["prebuilt/extra.o"]\n'
            'libraries = ["vendor/lib/*.dylib"]\n\n'
            '[target.app.linux]\n'
            'objects = ["prebuilt/extra.o"]\n'
            'libraries = ["vendor/lib/*.so"]\n\n'
            '[target.app.windows]\n'
            'objects = ["prebuilt/extra.obj"]\n'
            'libraries = ["vendor/lib/*.dll"]\n',
            encoding="utf-8",
        )

        r_plan = assert_ok(
            run_cmd(["thea", "build", "--plan", "--json", "--profile", "fast"], cwd=proj, env=env),
            "native --plan --json --profile fast",
        )
        plan = json.loads(r_plan.stdout)
        expected_os = "macos" if IS_MAC else "linux"
        assert plan["host_os"] == expected_os and plan["ok"] is True, plan
        t_by_name = {t["name"]: t for t in plan["targets"]}
        assert t_by_name["core_static"]["output"].endswith("/target/fast/libcore_static.a")
        assert t_by_name["plugin"]["output"].endswith(f"/target/fast/libplugin{SHARED_EXT}")
        assert t_by_name["app"]["output"].endswith("/target/fast/app")
        assert any(o.endswith("extra.o") for o in t_by_name["app"]["objects"])
        assert any(l.endswith(f"libfoo{SHARED_EXT}") for l in t_by_name["app"]["libraries"])
        assert len(t_by_name["app"]["rpaths"]) >= 1
        assert "--fma" in t_by_name["app"]["effective_flags"]

        # 8c. Cross-OS implementation audit in `tools/cli/` (Linux $ORIGIN, Windows llvm-lib/DLL, depfiles)
        pb_src = (TOOLS_DIR / "cli" / "project_build.th").read_text(encoding="utf-8")
        pp_src = (TOOLS_DIR / "cli" / "project_paths.th").read_text(encoding="utf-8")
        plat_src = (TOOLS_DIR / "cli" / "platform.th").read_text(encoding="utf-8")
        assert "$ORIGIN" in pb_src and "@loader_path" in pb_src
        assert "/OUT:" in pp_src and "llvm-lib" in plat_src
        assert "-Xlinker" in pb_src and "-rpath" in pb_src

    print("  [PASS] 8. Cross-platform native CLI parity (4-target IR, zero-Python --plan --json, Linux $ORIGIN & Windows llvm-lib/DLL)", flush=True)


# ---------------------------------------------------------------------------
# Suite 9: Deep Security, Depfile, Read-Only Plan, Ambiguity, & JSON Purity Regressions
# ---------------------------------------------------------------------------
def test_suite9_security_depfile_plan_ambiguity_and_json_purity() -> None:
    with tempfile.TemporaryDirectory(prefix="thea-v2-audit-", dir="/tmp") as td:
        work = Path(td)
        env = make_thea_env(work / "_bin")
        clang = find_host_clang()

        # 9a. Comma in project & vendor RPATH dirs + otool -L / readelf -d + run from /tmp
        p_comma = work / "dir,with,comma"
        (p_comma / "plugin").mkdir(parents=True)
        (p_comma / "app").mkdir(parents=True)
        (p_comma / "vendor,lib").mkdir(parents=True)
        c_pre = work / "comma_pre.c"
        c_pre.write_text("#include <stdint.h>\nint64_t comma_pre(int64_t x) { return x + 10; }\n", encoding="utf-8")
        pre_sh = p_comma / "vendor,lib" / f"libcommapre{SHARED_EXT}"
        sh_cmd = [clang, "-std=c11", "-O2", "-shared"]
        if IS_MAC:
            sh_cmd.extend(["-Xlinker", "-install_name", "-Xlinker", f"@rpath/libcommapre{SHARED_EXT}"])
        else:
            sh_cmd.extend(["-fPIC", "-Xlinker", "-soname", "-Xlinker", f"libcommapre{SHARED_EXT}"])
        sh_cmd.extend([str(c_pre), "-o", str(pre_sh)])
        assert_ok(run_cmd(sh_cmd), "build comma prebuilt shared lib")

        (p_comma / "plugin" / "lib.th").write_text('export extern "C" comma_mul\ncomma_mul(x: Int) -> Int = x * 2\n', encoding="utf-8")
        (p_comma / "app" / "main.th").write_text(
            'print(c_call_i64("comma_mul", "i", 16) + c_call_i64("comma_pre", "i", 0))\n',
            encoding="utf-8",
        )
        (p_comma / "thea.toml").write_text(
            '[project]\nname = "comma_app"\nversion = "0.1.0"\n\n'
            '[target.plugin]\nkind = "shared"\nentry = "plugin/lib.th"\n\n'
            '[target.app]\nkind = "bin"\nentry = "app/main.th"\nuses = ["plugin"]\n'
            f'libraries = ["vendor,lib/*{SHARED_EXT}"]\n',
            encoding="utf-8",
        )
        assert_ok(run_cmd(["thea", "build"], cwd=p_comma, env=env), "build comma RPATH project")
        comma_exe = p_comma / "target" / "debug" / "app"
        assert assert_ok(run_cmd([str(comma_exe)], cwd="/tmp", env=env), "run comma RPATH exe from /tmp").stdout == "42\n"
        if IS_MAC and shutil.which("otool"):
            r_ot = assert_ok(run_cmd(["otool", "-L", str(comma_exe)]), "otool -L")
            assert "@rpath/libplugin.dylib" in r_ot.stdout and "@rpath/libcommapre.dylib" in r_ot.stdout, r_ot.stdout
        elif not IS_MAC and shutil.which("readelf"):
            r_re = assert_ok(run_cmd(["readelf", "-d", str(comma_exe)]), "readelf -d")
            assert "libplugin.so" in r_re.stdout and "libcommapre.so" in r_re.stdout and "$ORIGIN" in r_re.stdout, r_re.stdout

        # 9b. Leading `-` and `@` filenames in entry, c_sources, and objects
        p_weird = work / "weird_files"
        (p_weird / "native").mkdir(parents=True)
        (p_weird / "prebuilt").mkdir(parents=True)
        (p_weird / "native" / "-dash.c").write_text("#include <stdint.h>\nint64_t f_dash(void) { return 10; }\n", encoding="utf-8")
        (p_weird / "native" / "@at.c").write_text("#include <stdint.h>\nint64_t f_at(void) { return 20; }\n", encoding="utf-8")
        c_wo = work / "wo.c"
        c_wo.write_text("#include <stdint.h>\nint64_t f_obj(void) { return 12; }\n", encoding="utf-8")
        assert_ok(run_cmd([clang, "-std=c11", "-O2", "-c", str(c_wo), "-o", str(p_weird / "prebuilt" / "-pre.o")]), "compile -pre.o")
        (p_weird / "-main.th").write_text(
            'print(c_call_i64("f_dash", "") + c_call_i64("f_at", "") + c_call_i64("f_obj", ""))\n',
            encoding="utf-8",
        )
        (p_weird / "thea.toml").write_text(
            '[project]\nname = "weird"\nversion = "0.1.0"\n\n'
            '[target.app]\nkind = "bin"\nentry = "-main.th"\nc_sources = ["native/*.c"]\nobjects = ["prebuilt/*.o"]\n',
            encoding="utf-8",
        )
        assert assert_ok(run_cmd(["thea", "run"], cwd=p_weird, env=env), "run leading -/@ files").stdout == "42\n"

        # 9c. Protected output paths & target/ symlink escape blocked
        for idx, bad_out in enumerate((".git/hooks/post-checkout", ".thea/evil", "thea.toml", "thea.lock", ".", "../escape", "/tmp/pwn")):
            po = work / f"bad_out_{idx}"
            (po / "src").mkdir(parents=True)
            (po / ".git" / "hooks").mkdir(parents=True)
            (po / "src" / "main.th").write_text("print(1)\n", encoding="utf-8")
            (po / "thea.toml").write_text(
                f'[project]\nname = "bo"\nversion = "0.1.0"\n\n[target.app]\nkind = "bin"\nentry = "src/main.th"\noutput = "{bad_out}"\n',
                encoding="utf-8",
            )
            assert_fail(run_cmd(["thea", "build"], cwd=po, env=env), f"bad output {bad_out!r}")

        p_tsym = work / "target_symlink_escape"
        outside_tgt = work / "outside_target_dir"
        outside_tgt.mkdir()
        (p_tsym / "src").mkdir(parents=True)
        (p_tsym / "src" / "main.th").write_text("print(1)\n", encoding="utf-8")
        (p_tsym / "target").symlink_to(outside_tgt)
        (p_tsym / "thea.toml").write_text('[project]\nname = "tsym"\nversion = "0.1.0"\n', encoding="utf-8")
        assert_fail(run_cmd(["thea", "build"], cwd=p_tsym, env=env), "target symlink escape", "path escape")

        # 9d. Symlinks inside literal directories (`paths`, `c_include_dirs`, `link_dirs`, `mod:colon`) blocked
        ext_th = work / "ext_secret.th"
        ext_th.write_text("public\ns() -> Int = 1\n", encoding="utf-8")
        ext_h = work / "ext_secret.h"
        ext_h.write_text("#define X 1\n", encoding="utf-8")
        ext_dir = work / "ext_dir"
        ext_dir.mkdir()

        for label, sub, fname, link_tgt, toml in (
            ("lit_paths_file_sym", "vendor", "leak.th", ext_th, '[project]\nname = "s1"\nversion = "0.1.0"\npaths = ["vendor"]\n'),
            ("lit_paths_dir_sym", "vendor", "esc", ext_dir, '[project]\nname = "s2"\nversion = "0.1.0"\npaths = ["vendor"]\n'),
            ("lit_colon_sym", "mod:colon", "leak.th", ext_th, '[project]\nname = "s3"\nversion = "0.1.0"\npaths = ["mod:colon"]\n'),
            ("lit_c_inc_sym", "inc", "leak.h", ext_h, '[project]\nname = "s4"\nversion = "0.1.0"\n\n[target.a]\nkind = "bin"\nentry = "src/main.th"\nc_include_dirs = ["inc"]\n'),
            ("lit_link_dir_sym", "ldir", "esc", ext_dir, '[project]\nname = "s5"\nversion = "0.1.0"\n\n[target.a]\nkind = "bin"\nentry = "src/main.th"\nlink_dirs = ["ldir"]\n'),
        ):
            ps = work / label
            (ps / "src").mkdir(parents=True)
            (ps / "src" / "main.th").write_text("print(1)\n", encoding="utf-8")
            (ps / sub).mkdir(parents=True)
            (ps / sub / fname).symlink_to(link_tgt)
            (ps / "thea.toml").write_text(toml, encoding="utf-8")
            assert_fail(run_cmd(["thea", "build"], cwd=ps, env=env), label, "path escape")

        # 9e. Read-only `thea build --plan --json` with uncached git dep (zero `.thea/`, zero clones, zero lockfile!)
        grepo = work / "plan_git_dep"
        (grepo / "src").mkdir(parents=True)
        (grepo / "thea.toml").write_text('[project]\nname = "gdep"\nversion = "0.1.0"\n', encoding="utf-8")
        (grepo / "src" / "lib.th").write_text("public\nv() -> Int = 7\n", encoding="utf-8")
        assert_ok(run_cmd(["git", "init", "-q"], cwd=grepo), "git init")
        assert_ok(run_cmd(["git", "config", "user.email", "t@t"], cwd=grepo), "git email")
        assert_ok(run_cmd(["git", "config", "user.name", "t"], cwd=grepo), "git name")
        assert_ok(run_cmd(["git", "add", "."], cwd=grepo), "git add")
        assert_ok(run_cmd(["git", "commit", "-q", "-m", "init"], cwd=grepo), "git commit")
        p_plan_git = work / "plan_git_proj"
        (p_plan_git / "src").mkdir(parents=True)
        (p_plan_git / "src" / "main.th").write_text("import gdep\nprint(gdep.v())\n", encoding="utf-8")
        (p_plan_git / "thea.toml").write_text(
            f'[project]\nname = "pg"\nversion = "0.1.0"\n\n[dependencies]\ngdep = {{ git = "file://{grepo}" }}\n',
            encoding="utf-8",
        )
        r_pg = assert_ok(run_cmd(["thea", "build", "--plan", "--json"], cwd=p_plan_git, env=env), "plan uncached git dep")
        pg_doc = json.loads(r_pg.stdout)
        assert pg_doc["ok"] is True
        gpkg = [p for p in pg_doc["dependencies"]["packages"] if p["name"] == "gdep"][0]
        assert gpkg["cached"] is False
        assert not (p_plan_git / ".thea").exists(), "--plan MUST NOT create .thea/ or clone git deps!"
        assert not (p_plan_git / "thea.lock").exists(), "--plan MUST NOT create thea.lock!"
        # `--plan --locked --json` fails cleanly with valid JSON when lockfile is missing
        r_pgl = run_cmd(["thea", "build", "--plan", "--locked", "--json"], cwd=p_plan_git, env=env)
        assert r_pgl.returncode != 0 and json.loads(r_pgl.stdout)["ok"] is False

        # 9f. Nested 2-level relative C header invalidation + `cpu = "portable"` + stale `.thea/paths` cleanup
        p_hdr = work / "nested_c_hdr"
        for rel in ("src", "native/impl", "native/mid", "native/leaf", "helpers"):
            (p_hdr / rel).mkdir(parents=True)
        (p_hdr / "native" / "leaf" / "val.h").write_text("#define LEAF_VAL 11\n", encoding="utf-8")
        (p_hdr / "native" / "mid" / "mid.h").write_text('#include "../leaf/val.h"\n#define MID_VAL (LEAF_VAL * 2)\n', encoding="utf-8")
        (p_hdr / "native" / "impl" / "a.c").write_text('#include <stdint.h>\n#include "../mid/mid.h"\nint64_t nested_v(void) { return MID_VAL; }\n', encoding="utf-8")
        (p_hdr / "helpers" / "one.th").write_text("public\nk() -> Int = 1\n", encoding="utf-8")
        (p_hdr / "src" / "main.th").write_text('import one\nprint(c_call_i64("nested_v", "") + one.k())\n', encoding="utf-8")
        (p_hdr / "thea.toml").write_text(
            '[project]\nname = "nh"\nversion = "0.1.0"\n\n'
            '[profile.dist]\nopt = "speed"\ncpu = "portable"\n\n'
            '[target.app]\nkind = "bin"\nentry = "src/main.th"\npaths = ["helpers/one.th"]\nc_sources = ["native/impl/a.c"]\n',
            encoding="utf-8",
        )
        assert assert_ok(run_cmd(["thea", "run", "--profile", "dist"], cwd=p_hdr, env=env), "nested hdr initial").stdout == "23\n"
        assert (p_hdr / ".thea" / "paths" / "app" / "one.th").exists()
        # Edit deeply nested 2-level header (`native/leaf/val.h`) -> MUST recompile C object!
        (p_hdr / "native" / "leaf" / "val.h").write_text("#define LEAF_VAL 20\n", encoding="utf-8")
        assert assert_ok(run_cmd(["thea", "run", "--profile", "dist"], cwd=p_hdr, env=env), "nested hdr rebuild").stdout == "41\n"
        # Remove single-file path & rename target -> stale `.thea/paths/app` MUST be removed!
        (p_hdr / "src" / "main.th").write_text('print(c_call_i64("nested_v", ""))\n', encoding="utf-8")
        (p_hdr / "thea.toml").write_text(
            '[project]\nname = "nh"\nversion = "0.1.0"\n\n'
            '[target.app2]\nkind = "bin"\nentry = "src/main.th"\nc_sources = ["native/impl/a.c"]\n',
            encoding="utf-8",
        )
        assert_ok(run_cmd(["thea", "build"], cwd=p_hdr, env=env), "rebuild after removing single-file path + renaming target")
        assert not (p_hdr / ".thea" / "paths" / "app").exists(), "stale .thea/paths/app was not pruned!"

        # 9g. Workspace ambiguity, qualified `member:target`, hybrid self-inheritance, & `--locked`
        p_ws = work / "ambig_ws"
        for rel in ("a/src", "b/src"):
            (p_ws / rel).mkdir(parents=True)
        (p_ws / "a" / "src" / "main.th").write_text('print("A_CLI")\n', encoding="utf-8")
        (p_ws / "b" / "src" / "main.th").write_text('print("B_CLI")\n', encoding="utf-8")
        (p_ws / "a" / "thea.toml").write_text(
            '[project]\nname = "pkg_a"\nversion = "0.1.0"\n\n[target.cli]\nkind = "bin"\nentry = "src/main.th"\n',
            encoding="utf-8",
        )
        (p_ws / "b" / "thea.toml").write_text(
            '[project]\nname = "pkg_b"\nversion = "0.1.0"\n\n'
            '[target.cli]\nkind = "bin"\nentry = "src/main.th"\n\n'
            '[target.pkg_a]\nkind = "lib"\nentry = "src/main.th"\n',
            encoding="utf-8",
        )
        (p_ws / "thea.toml").write_text('[workspace]\nmembers = ["a", "b"]\n', encoding="utf-8")

        # Ambiguous target `cli` -> THP006 with `did_you_mean = ["pkg_a:cli", "pkg_b:cli"]`
        r_amb = run_cmd(["thea", "build", "cli", "--json"], cwd=p_ws, env=env)
        j_amb = json.loads(r_amb.stdout)
        assert r_amb.returncode != 0 and j_amb["ok"] is False
        assert j_amb["diagnostics"][0]["code"] == "THP006"
        assert j_amb["diagnostics"][0]["did_you_mean"] == ["pkg_a:cli", "pkg_b:cli"], j_amb

        # Ambiguous member-vs-target `pkg_a` (member `pkg_a` vs target `pkg_b:pkg_a`) -> THP006 with qualified suggestions!
        r_mvt = run_cmd(["thea", "build", "pkg_a", "--json"], cwd=p_ws, env=env)
        j_mvt = json.loads(r_mvt.stdout)
        assert r_mvt.returncode != 0 and j_mvt["diagnostics"][0]["code"] == "THP006", j_mvt
        assert "pkg_b:pkg_a" in j_mvt["diagnostics"][0]["did_you_mean"], j_mvt

        # Qualified `pkg_a:cli` and `pkg_b:cli` work cleanly for build --json, run, check --json, and --bin!
        r_qa = assert_ok(run_cmd(["thea", "build", "pkg_a:cli", "--json"], cwd=p_ws, env=env), "build pkg_a:cli --json")
        j_qa = json.loads(r_qa.stdout)
        assert j_qa["ok"] is True and j_qa["targets"][0]["member"] == "pkg_a", j_qa
        assert assert_ok(run_cmd(["thea", "run", "pkg_b:cli"], cwd=p_ws, env=env), "run pkg_b:cli").stdout == "B_CLI\n"
        assert json.loads(assert_ok(run_cmd(["thea", "check", "pkg_a:cli", "--json"], cwd=p_ws, env=env), "check pkg_a:cli --json").stdout) == []
        assert_fail(run_cmd(["thea", "build", "--bin", "pkg_b:pkg_a", "--json"], cwd=p_ws, env=env), "--bin on lib target", "expected 'bin'")

        # Workspace `--locked`: passes after build, fails when missing or drifted
        assert_ok(run_cmd(["thea", "build", "--all"], cwd=p_ws, env=env), "ws build --all")
        assert_ok(run_cmd(["thea", "build", "--all", "--locked"], cwd=p_ws, env=env), "ws build --all --locked")
        (p_ws / "a" / "thea.lock").unlink()
        assert_fail(run_cmd(["thea", "build", "--all", "--locked"], cwd=p_ws, env=env), "ws --locked missing lockfile", "missing")

        # Hybrid workspace root using `{ workspace = true }` in its OWN `[dependencies]` + `--locked`!
        p_hyb = work / "hyb_self_ws"
        (p_hyb / "src").mkdir(parents=True)
        (p_hyb / "sub" / "src").mkdir(parents=True)
        (p_hyb / "sub" / "thea.toml").write_text('[project]\nname = "sub"\nversion = "0.1.0"\n', encoding="utf-8")
        (p_hyb / "sub" / "src" / "lib.th").write_text("public\nv() -> Int = 88\n", encoding="utf-8")
        (p_hyb / "src" / "main.th").write_text("import sub\nprint(sub.v())\n", encoding="utf-8")
        (p_hyb / "thea.toml").write_text(
            '[project]\nname = "root"\nversion = "0.1.0"\n\n'
            '[workspace]\nmembers = ["sub"]\n\n'
            '[workspace.dependencies]\nsub = "sub"\n\n'
            '[dependencies]\nsub = { workspace = true }\n',
            encoding="utf-8",
        )
        assert assert_ok(run_cmd(["thea", "run"], cwd=p_hyb, env=env), "hybrid ws self {workspace=true}").stdout == "88\n"
        assert assert_ok(run_cmd(["thea", "run", "--locked"], cwd=p_hyb, env=env), "hybrid ws run --locked").stdout == "88\n"
        assert_ok(run_cmd(["thea", "build"], cwd=p_hyb, env=env), "hybrid ws build all default members")
        assert_ok(run_cmd(["thea", "build", "--locked"], cwd=p_hyb, env=env), "hybrid ws --locked in sync")
        (p_hyb / "sub" / "src" / "lib.th").write_text("public\nv() -> Int = 99\n", encoding="utf-8")
        assert_fail(run_cmd(["thea", "build", "--locked"], cwd=p_hyb, env=env), "hybrid ws --locked drift", "out of date")

        # 9h. Agent JSON Purity across ALL failure paths + single-file `thea build foo.th --json` == `[]`
        p_jp = work / "json_purity"
        (p_jp / "src").mkdir(parents=True)
        (p_jp / "native").mkdir(parents=True)
        (p_jp / "tests").mkdir(parents=True)
        # Single-file build --json MUST still emit exact `[]`
        (p_jp / "standalone.th").write_text("print(7)\n", encoding="utf-8")
        r_sf = assert_ok(run_cmd(["thea", "build", "standalone.th", "--json"], cwd=p_jp, env=env), "single-file build --json")
        assert r_sf.stdout.strip() == "[]", repr(r_sf.stdout)

        # TOML syntax error on all 4 JSON entrypoints
        (p_jp / "thea.toml").write_text('[project\nname = "broken"\n', encoding="utf-8")
        for cmd in (["thea", "build", "--plan", "--json"], ["thea", "build", "--json"], ["thea", "test", "--json"]):
            res = run_cmd(cmd, cwd=p_jp, env=env)
            assert res.returncode != 0 and json.loads(res.stdout)["ok"] is False, (cmd, res.stdout)
        r_chk_syn = run_cmd(["thea", "check", "--json"], cwd=p_jp, env=env)
        assert r_chk_syn.returncode != 0 and isinstance(json.loads(r_chk_syn.stdout), list)

        # C compile error, linker undefined symbol, missing entry, and test compile error (with real captured stderr!)
        (p_jp / "native" / "bad.c").write_text("int broken( { ; }\n", encoding="utf-8")
        (p_jp / "src" / "main.th").write_text("print(1)\n", encoding="utf-8")
        (p_jp / "thea.toml").write_text('[project]\nname = "jp"\nversion = "0.1.0"\n\n[target.app]\nkind = "bin"\nentry = "src/main.th"\nc_sources = ["native/bad.c"]\n', encoding="utf-8")
        r_cf = run_cmd(["thea", "build", "--json"], cwd=p_jp, env=env)
        assert r_cf.returncode != 0 and json.loads(r_cf.stdout)["ok"] is False

        (p_jp / "src" / "main.th").write_text('print(c_call_i64("no_such_linker_sym_999", ""))\n', encoding="utf-8")
        (p_jp / "thea.toml").write_text('[project]\nname = "jp"\nversion = "0.1.0"\n\n[target.app]\nkind = "bin"\nentry = "src/main.th"\n', encoding="utf-8")
        r_lf = run_cmd(["thea", "build", "--json"], cwd=p_jp, env=env)
        assert r_lf.returncode != 0 and json.loads(r_lf.stdout)["ok"] is False

        (p_jp / "tests" / "bad_test.th").write_text('x: Int = "not_an_int"\nprint(x)\n', encoding="utf-8")
        (p_jp / "thea.toml").write_text('[project]\nname = "jp"\nversion = "0.1.0"\n\n[tests]\npaths = ["tests"]\n', encoding="utf-8")
        r_tc = run_cmd(["thea", "test", "--json"], cwd=p_jp, env=env)
        j_tc = json.loads(r_tc.stdout)
        assert r_tc.returncode != 0 and j_tc["ok"] is False and j_tc["results"][0]["compile_error"] is True
        assert "type mismatch" in j_tc["results"][0]["stderr"], j_tc["results"][0]

        # 9i. Framework name colliding with directory in cwd (macOS)
        if IS_MAC:
            p_fw = work / "fw_dir_collide"
            (p_fw / "src").mkdir(parents=True)
            (p_fw / "CoreFoundation").mkdir()
            (p_fw / "src" / "main.th").write_text("print(1)\n", encoding="utf-8")
            (p_fw / "thea.toml").write_text(
                '[project]\nname = "fw"\nversion = "0.1.0"\n\n'
                '[target.app]\nkind = "bin"\nentry = "src/main.th"\n'
                '[target.app.macos]\nframeworks = ["CoreFoundation"]\n',
                encoding="utf-8",
            )
            assert_ok(run_cmd(["thea", "build"], cwd=p_fw, env=env), "framework dir collision in cwd")

    print("  [PASS] 9. Security, depfile, read-only --plan, workspace ambiguity, stale cleanup, & JSON purity", flush=True)


def main() -> int:
    t0 = time.perf_counter()
    print("Running Thea Modern CMake-Grade `thea.toml` v2 Suite...", flush=True)
    test_suite1_project_paths_globs_and_dir_entry()
    test_suite2_multitarget_c_interop_and_profiles()
    test_suite3_prebuilt_objects_libraries_and_os_overrides()
    test_suite4_modern_tests_and_json_reports()
    test_suite5_workspace_and_shorthand_deps()
    test_suite6_agent_introspection_and_json_diagnostics()
    test_suite7_security_and_validation_matrix()
    test_suite8_cross_platform_parity()
    test_suite9_security_depfile_plan_ambiguity_and_json_purity()
    dt = time.perf_counter() - t0
    print(f"\nALL MODERN THEA.TOML v2 CHECKS PASSED ({dt:.2f}s)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
