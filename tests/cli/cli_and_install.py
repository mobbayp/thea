#!/usr/bin/env python3
"""End-to-end suite for Thea's clean CLI surface and global `thea` symlink UX.

Verifies:
  1. Shell/Python syntax & clean `examples/README.md` (zero `bin/thea` / `tools/thea_*.py`).
  2. Symlink resolution in `bin/thea` from `/tmp` (absolute, relative, chained, spaces in path).
  3. Razor-sharp `thea --help`, bare `thea`, per-command `--help`, and `thea --version` / `-V`.
  4. `thea run`: default fast dev run, `--release` before or after `<file.th>`, direct args,
     `-- args...`, and `-- --release` forwarding to user program.
  5. `thea build` & `thea compile`: auto-derived output in cwd, `-o`/`--output`, `--shared`
     (+ C header + live `ctypes` call), auto-detection of `main.th` & `src/main.th`, crisp error
     when missing, and legacy 2-positional `thea compile <src> <out>` compatibility.
  6. `thea check <file.th> --json`, `thea doctor --json`, `thea fmt --check`, and `thea test`.
  7. `tools/install.sh`: direct native symlink install into temp `PREFIX` (`build/<os>/thea`),
     zero `src/`/`lib/` copying, PATH hint, global `thea` execution via zero-Python `PATH`
     from `/tmp`, and `--uninstall`.
  8. Cross-platform native CLI parity: cross-target LLVM IR verification of `tools/cli/main.th`
     across all 4 triples (`aarch64-apple-darwin`, `x86_64-unknown-linux-gnu`,
     `aarch64-unknown-linux-gnu`, `x86_64-pc-windows-msvc`), zero retired Python CLI files,
     and `build_{macos,linux,windows}.py` (`--self-host` + slim `--help`).
"""

from __future__ import annotations

import ctypes
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TOOLS_DIR = ROOT / "tools"
BIN_THEA = ROOT / "bin" / "thea"
BIN_THEA_CMD = ROOT / "bin" / "thea.cmd"
INSTALL_SH = ROOT / "tools" / "install.sh"
EXAMPLES_README = ROOT / "examples" / "README.md"
HOST_SUB = "mac" if platform.system() == "Darwin" else "linux"
THEA_NATIVE = ROOT / "build" / HOST_SUB / "thea"
COMPILER_BIN = ROOT / "build" / HOST_SUB / "thea-compiler"

if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from package_release import build_pythonless_path  # noqa: E402

FORBIDDEN_HELP_CLUTTER = ("anoros", "wasm32", "tbc", "thea compile", "alias for build", "--args")
CANONICAL_COMMANDS = ("run", "build", "check", "test", "fmt", "doctor", "lsp", "repl")
EXPECTED_HELP = """\
Thea - Native Systems & GPU Language

Usage:
  thea run <file.th> [--release] [-- args...]   Compile and run a program
  thea build <file.th> [-o <out>] [--release]   Build a native executable
  thea check <file.th> [--json]                 Type-check without building
  thea test                                     Run native smoke tests
  thea fmt <path> [--check]                     Format Thea source files
  thea doctor [--json]                          Check toolchain health
  thea lsp                                      Start Language Server
  thea repl                                     Start interactive REPL

Run 'thea <command> --help' for command options."""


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
    assert res.returncode == 0, f"{label} failed (rc={res.returncode}):\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    return res


def test_syntax_and_docs() -> None:
    assert_ok(run_cmd(["sh", "-n", str(BIN_THEA)]), "sh -n bin/thea")
    assert_ok(run_cmd(["sh", "-n", str(INSTALL_SH)]), "sh -n tools/install.sh")
    assert os.access(BIN_THEA, os.X_OK), "bin/thea must be executable"
    assert os.access(INSTALL_SH, os.X_OK), "tools/install.sh must be executable"
    assert THEA_NATIVE.is_file() and os.access(THEA_NATIVE, os.X_OK), f"Missing native CLI binary: {THEA_NATIVE}"

    cmd_text = BIN_THEA_CMD.read_text(encoding="utf-8")
    assert '"%~dp0thea.exe" %*' in cmd_text, cmd_text
    assert '"%~dp0..\\build\\win\\thea.exe" %*' in cmd_text, cmd_text
    assert "thea_win.py" not in cmd_text, cmd_text

    # Confirm all 5 legacy Python runtime CLI files are permanently retired
    for retired in (
        "thea_mac.py",
        "thea_linux.py",
        "thea_win.py",
        "thea_project.py",
        "compiler_diagnostics.py",
    ):
        assert not (TOOLS_DIR / retired).exists(), f"Legacy Python driver must be deleted: tools/{retired}"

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
        "py_compile bootstrap & packaging scripts",
    )

    readme = EXAMPLES_README.read_text(encoding="utf-8")
    for legacy in ("./build/thea", "bin/thea", "python3 tools/thea_"):
        assert legacy not in readme, f"Found legacy invocation {legacy!r} in examples/README.md"
    assert "thea run " in readme and "thea build " in readme, "examples/README.md missing clean thea commands"
    print("  [PASS] 1. Syntax checks (sh -n, bin/thea.cmd, 0 legacy Python drivers, py_compile) & clean examples/README.md", flush=True)


def test_help_and_version(thea_cmd: list[str], cwd: Path, env: dict[str, str] | None = None) -> None:
    for variant in ([], ["--help"], ["-h"], ["help"]):
        res = assert_ok(run_cmd([*thea_cmd, *variant], cwd=cwd, env=env), f"thea {' '.join(variant)}")
        assert res.stdout.strip() == EXPECTED_HELP, f"Unexpected help output:\n{res.stdout}"
        lines = res.stdout.strip().splitlines()
        assert len(lines) == 13, f"thea --help expected 13 lines, got {len(lines)}:\n{res.stdout}"
        low = res.stdout.lower()
        for bad in FORBIDDEN_HELP_CLUTTER:
            assert bad not in low, f"Forbidden clutter {bad!r} found in help:\n{res.stdout}"
        usage_cmds = [ln.strip().split()[1] for ln in lines if ln.startswith("  thea ")]
        assert usage_cmds == list(CANONICAL_COMMANDS), f"Expected exact 8 canonical commands, got {usage_cmds}"

    for sub in CANONICAL_COMMANDS:
        r1 = assert_ok(run_cmd([*thea_cmd, sub, "--help"], cwd=cwd, env=env), f"thea {sub} --help")
        r2 = assert_ok(run_cmd([*thea_cmd, "help", sub], cwd=cwd, env=env), f"thea help {sub}")
        assert f"Usage: thea {sub}" in r1.stdout, (sub, r1.stdout)
        assert r1.stdout == r2.stdout, (sub, r1.stdout, r2.stdout)
        assert len(r1.stdout.strip().splitlines()) <= 14, (sub, r1.stdout)
        assert "--args" not in r1.stdout, (sub, r1.stdout)
        assert "thea compile" not in r1.stdout, (sub, r1.stdout)

    # Hidden `compile` alias still answers `--help` cleanly via `build` help
    rc1 = assert_ok(run_cmd([*thea_cmd, "compile", "--help"], cwd=cwd, env=env), "thea compile --help")
    rc2 = assert_ok(run_cmd([*thea_cmd, "help", "compile"], cwd=cwd, env=env), "thea help compile")
    rb = assert_ok(run_cmd([*thea_cmd, "build", "--help"], cwd=cwd, env=env), "thea build --help")
    assert rc1.stdout == rb.stdout and rc2.stdout == rb.stdout, (rc1.stdout, rc2.stdout, rb.stdout)

    for vflag in ("--version", "-V"):
        rv = assert_ok(run_cmd([*thea_cmd, vflag], cwd=cwd, env=env), f"thea {vflag}")
        assert rv.stdout.strip() == "thea 0.1.0 (LLVM 23)", repr(rv.stdout)

    print("  [PASS] 2. Exact 8-command `thea --help` (13 lines, zero `compile`/clutter), per-cmd `--help`, & `--version` (zero Python)", flush=True)


def test_symlinks_from_tmp() -> None:
    tmp_base = Path(tempfile.mkdtemp(prefix="thea symlink test ", dir="/tmp"))
    try:
        abs_link = tmp_base / "thea-abs"
        abs_link.symlink_to(BIN_THEA)

        native_abs_link = tmp_base / "thea-native-abs"
        native_abs_link.symlink_to(THEA_NATIVE)

        rel_dir = tmp_base / "sub dir"
        rel_dir.mkdir()
        rel_link = rel_dir / "thea-rel"
        rel_link.symlink_to(os.path.relpath(BIN_THEA.resolve(), rel_dir.resolve()))

        chain_link = tmp_base / "thea-chain"
        chain_link.symlink_to(Path("sub dir") / "thea-rel")

        # Relative symlink chain inside a symlinked parent directory (requires `cd -P && pwd -P`)
        (tmp_base / "real_parent" / "bin_holder").mkdir(parents=True)
        (tmp_base / "real_parent" / "child").mkdir(parents=True)
        (tmp_base / "real_parent" / "bin_holder" / "target_link").symlink_to(BIN_THEA)
        (tmp_base / "real_parent" / "target_link").symlink_to("bin_holder/target_link")
        (tmp_base / "real_parent" / "child" / "thea").symlink_to("../target_link")
        (tmp_base / "other").mkdir()
        (tmp_base / "other" / "alias_child").symlink_to(tmp_base / "real_parent" / "child")
        phys_link = tmp_base / "other" / "alias_child" / "thea"

        # Symlinked bin/ directory directly
        dir_link = tmp_base / "linked_bin"
        dir_link.symlink_to(ROOT / "bin")
        dir_link_thea = dir_link / "thea"

        # Invoke via bare `thea` through zero-Python PATH from /tmp
        path_dir = tmp_base / "global bin"
        path_dir.mkdir()
        (path_dir / "thea").symlink_to(THEA_NATIVE)
        env = dict(os.environ)
        env["PATH"] = build_pythonless_path(
            env.get("PATH", ""),
            prepend_dirs=[path_dir],
            shim_root=tmp_base / "pyless",
            is_windows=False,
        )
        assert shutil.which("python3", path=env["PATH"]) is None
        assert shutil.which("python", path=env["PATH"]) is None

        for label, link in (
            ("absolute", abs_link),
            ("native-direct", native_abs_link),
            ("relative", rel_link),
            ("chained", chain_link),
            ("symlinked-parent-dir", phys_link),
            ("symlinked-bin-dir", dir_link_thea),
        ):
            r_ver = assert_ok(run_cmd([str(link), "--version"], cwd="/tmp", env=env), f"{label} --version")
            assert r_ver.stdout.strip() == "thea 0.1.0 (LLVM 23)"
            r_doc = assert_ok(run_cmd([str(link), "doctor", "--json"], cwd="/tmp", env=env), f"{label} doctor --json")
            assert json.loads(r_doc.stdout)["healthy"] is True

        r_path = assert_ok(run_cmd(["thea", "doctor", "--json"], cwd="/tmp", env=env), "PATH thea doctor --json")
        assert json.loads(r_path.stdout)["healthy"] is True

        test_help_and_version([str(native_abs_link)], Path("/tmp"), env=env)
    finally:
        shutil.rmtree(tmp_base, ignore_errors=True)
    print("  [PASS] 3. Global `thea` symlink resolution from /tmp (direct native + bin/thea, abs, rel, chained, spaces, zero-Python PATH)", flush=True)


def test_run_build_check_tooling() -> None:
    with tempfile.TemporaryDirectory(prefix="thea-clean-cli-", dir="/tmp") as td:
        work = Path(td)
        bin_dir = work / "bin_path"
        bin_dir.mkdir()
        (bin_dir / "thea").symlink_to(THEA_NATIVE)
        env = dict(os.environ)
        env["PATH"] = build_pythonless_path(
            env.get("PATH", ""),
            prepend_dirs=[bin_dir],
            shim_root=work / "pyless_path",
            is_windows=False,
        )
        assert shutil.which("python3", path=env["PATH"]) is None
        assert shutil.which("python", path=env["PATH"]) is None

        # 4a. `thea run`: default dev, `--release` before/after source, direct args, `-- args...`, `-- --release`
        args_src = work / "echo_args.th"
        args_src.write_text(
            'mut out = "ARGS:"\n'
            'for a in arguments()\n'
            '  out = out + "|" + a\n'
            'print(out)\n',
            encoding="utf-8",
        )
        assert assert_ok(run_cmd(["thea", "run", str(args_src)], cwd=work, env=env), "thea run").stdout == "ARGS:\n"
        assert (
            assert_ok(run_cmd(["thea", "run", str(args_src), "alpha", "beta"], cwd=work, env=env), "thea run direct args").stdout
            == "ARGS:|alpha|beta\n"
        )
        assert (
            assert_ok(
                run_cmd(["thea", "run", "--release", str(args_src), "--", "arg1", "arg2"], cwd=work, env=env),
                "thea run --release file -- args",
            ).stdout
            == "ARGS:|arg1|arg2\n"
        )
        assert (
            assert_ok(
                run_cmd(["thea", "run", str(args_src), "--release"], cwd=work, env=env),
                "thea run file --release",
            ).stdout
            == "ARGS:\n"
        )
        assert (
            assert_ok(
                run_cmd(["thea", "run", str(args_src), "--release", "--", "x", "y"], cwd=work, env=env),
                "thea run file --release -- args",
            ).stdout
            == "ARGS:|x|y\n"
        )
        assert (
            assert_ok(
                run_cmd(["thea", "run", str(args_src), "--", "--release", "z"], cwd=work, env=env),
                "thea run file -- --release",
            ).stdout
            == "ARGS:|--release|z\n"
        )

        # 4a-extra. Edge cases: non-zero exit code, extern"C" without space, Metal/threads/net/tlab,
        # local sibling module from /tmp with spaces in filename, leading-dash filename
        exit_src = work / "exit_seven.th"
        exit_src.write_text('print("bye")\nexit(7)\n', encoding="utf-8")
        for extra in ([], ["--release"]):
            r_ex = run_cmd(["thea", "run", *extra, str(exit_src)], cwd="/tmp", env=env)
            assert r_ex.returncode == 7 and r_ex.stdout == "bye\n", (extra, r_ex)

        # `extern"C"` (no space!) calling Metal runtime symbol must route to AOT auto-link, NOT fast-JIT!
        ext_nospace = work / "extern_nospace.th"
        ext_nospace.write_text('extern"C" m_avail() -> I32 = "thea_metal_available"\nprint(Int(m_avail()) >= 0)\n', encoding="utf-8")
        assert assert_ok(run_cmd(["thea", "run", str(ext_nospace)], cwd="/tmp", env=env), 'extern"C" run').stdout == "true\n"

        # Stdlib imports (metal, threads, net, arena.tlab_mark) must work cleanly via default `thea run`
        gpu_src = work / "run_metal.th"
        gpu_src.write_text("import metal\nprint(metal.available())\n", encoding="utf-8")
        # A headless macOS host may have no Metal device. Check the actual
        # host capability independently of Thea's automatic AOT routing.
        expected_metal = "false\n"
        if HOST_SUB == "mac":
            metal = ctypes.CDLL("/System/Library/Frameworks/Metal.framework/Metal")
            metal.MTLCreateSystemDefaultDevice.restype = ctypes.c_void_p
            if metal.MTLCreateSystemDefaultDevice():
                expected_metal = "true\n"
        assert assert_ok(run_cmd(["thea", "run", str(gpu_src)], cwd="/tmp", env=env), "thea run import metal").stdout == expected_metal

        tlab_src = work / "run_tlab.th"
        tlab_src.write_text('import arena\nm = arena.tlab_mark()\ns = "tlab" + "_ok"\nprint(s)\narena.tlab_rewind(m)\n', encoding="utf-8")
        assert assert_ok(run_cmd(["thea", "run", str(tlab_src)], cwd="/tmp", env=env), "thea run tlab_mark").stdout == "tlab_ok\n"

        net_src = work / "run_net.th"
        net_src.write_text('import net\nprint("net_ok")\n', encoding="utf-8")
        assert assert_ok(run_cmd(["thea", "run", str(net_src)], cwd="/tmp", env=env), "thea run import net").stdout == "net_ok\n"

        # Local sibling module + spaces in directory and file name invoked with relative path
        space_dir = work / "my app dir"
        space_dir.mkdir()
        (space_dir / "helper_mod.th").write_text("public\nforty_two() -> Int = 42\n", encoding="utf-8")
        space_src = space_dir / "run me.th"
        space_src.write_text("import helper_mod\nprint(helper_mod.forty_two())\n", encoding="utf-8")
        assert (
            assert_ok(run_cmd(["thea", "run", "my app dir/run me.th"], cwd=work, env=env), "relative path with spaces + local import").stdout
            == "42\n"
        )

        # Leading-dash source filename via `-- -dash.th` in both fast-JIT and `--release` AOT
        dash_src = work / "-dash.th"
        dash_src.write_text('print("dash_ok")\n', encoding="utf-8")
        assert assert_ok(run_cmd(["thea", "run", "--", "-dash.th"], cwd=work, env=env), "run -- -dash.th").stdout == "dash_ok\n"
        assert (
            assert_ok(run_cmd(["thea", "run", "--release", "--", "-dash.th"], cwd=work, env=env), "run --release -- -dash.th").stdout
            == "dash_ok\n"
        )

        # `public from ... import ...` (with Metal auto-link!) and extensionless source file must cleanly fall back from fast-JIT to AOT
        pub_from_src = work / "pub_from_mod.th"
        pub_from_src.write_text(
            'public from metal import available\n'
            'print(available())\n',
            encoding="utf-8",
        )
        assert assert_ok(run_cmd(["thea", "run", str(pub_from_src)], cwd=work, env=env), "run public from metal").stdout == expected_metal

        noext_run = work / "script_noext"
        noext_run.write_text('print("noext_ok")\n', encoding="utf-8")
        assert assert_ok(run_cmd(["thea", "run", str(noext_run)], cwd=work, env=env), "run extensionless source").stdout == "noext_ok\n"

        # Missing value for value flag reports clear error (and pure JSON when --json is present)
        r_missing_val = run_cmd(["thea", "run", "--cpu"], cwd=work, env=env)
        assert r_missing_val.returncode != 0 and "requires a value" in r_missing_val.stderr, r_missing_val.stderr
        r_run_json_err = run_cmd(["thea", "run", "--bogus-flag", "--json"], cwd=work, env=env)
        assert r_run_json_err.returncode != 0
        run_err_j = json.loads(r_run_json_err.stdout)
        assert isinstance(run_err_j, list) and len(run_err_j) == 1 and run_err_j[0]["severity"] == "error", run_err_j

        # 4b. `thea build`: auto-derived output in cwd, `-o`, `--shared`, auto-detect `main.th` / `src/main.th`, legacy `compile`
        app_src = work / "hello_app.th"
        app_src.write_text("print(21 * 2)\n", encoding="utf-8")
        assert_ok(run_cmd(["thea", "build", str(app_src), "--release"], cwd=work, env=env), "thea build app.th --release")
        auto_exe = work / "hello_app"
        assert auto_exe.is_file(), f"Expected auto-derived executable at {auto_exe}"
        assert assert_ok(run_cmd([str(auto_exe)], cwd=work), "run auto-derived exe").stdout == "42\n"

        # Subdirectory source -> auto-derived output in CWD, refuses dir collision & source overwrite
        sub_build_dir = work / "sub_build"
        sub_build_dir.mkdir()
        sub_src = sub_build_dir / "nested_app.th"
        sub_src.write_text("print(99)\n", encoding="utf-8")
        assert_ok(run_cmd(["thea", "build", "sub_build/nested_app.th", "--release"], cwd=work, env=env), "build subdir source")
        assert assert_ok(run_cmd([str(work / "nested_app")], cwd=work), "run subdir auto exe").stdout == "99\n"

        dir_col = work / "dir_col"
        dir_col.mkdir()
        (dir_col / "nested_app").mkdir()
        r_dir_col = run_cmd(["thea", "build", str(sub_src)], cwd=dir_col, env=env)
        assert r_dir_col.returncode != 0 and "directory" in r_dir_col.stderr, r_dir_col.stderr

        noext_src = work / "self_guarded"
        noext_src.write_text("print(7)\n", encoding="utf-8")
        r_self_ow = run_cmd(["thea", "build", "self_guarded"], cwd=work, env=env)
        assert r_self_ow.returncode != 0 and "cannot replace source" in r_self_ow.stderr, r_self_ow.stderr
        assert noext_src.read_text(encoding="utf-8") == "print(7)\n"

        # Dots in source stem (e.g. `foo.c.th`, `foo.o.th`) build native executables when `-o` is omitted
        for dotted in ("dot_app.c.th", "dot_app.o.th"):
            dsrc = work / dotted
            dsrc.write_text('print("dot_ok")\n', encoding="utf-8")
            assert_ok(run_cmd(["thea", "build", str(dsrc)], cwd=work, env=env), f"thea build {dotted}")
            dout = work / Path(dotted).stem
            assert dout.is_file(), f"Missing executable for {dotted}"
            assert assert_ok(run_cmd([str(dout)], cwd=work), f"run {dout.name}").stdout == "dot_ok\n"

        # Flag ordering: `-o out app.th --release` AND `--release app.th -o out`
        explicit_out = work / "custom_out"
        assert_ok(
            run_cmd(["thea", "build", "-o", str(explicit_out), str(app_src), "--release"], cwd=work, env=env),
            "thea build -o out app.th --release",
        )
        assert assert_ok(run_cmd([str(explicit_out)], cwd=work), "run -o exe").stdout == "42\n"

        explicit_out2 = work / "custom_out2"
        assert_ok(
            run_cmd(["thea", "build", "--release", str(app_src), "-o", str(explicit_out2)], cwd=work, env=env),
            "thea build --release app.th -o out",
        )
        assert assert_ok(run_cmd([str(explicit_out2)], cwd=work), "run -o exe 2").stdout == "42\n"

        legacy_out = work / "legacy_out"
        assert_ok(
            run_cmd(["thea", "compile", str(app_src), str(legacy_out)], cwd=work, env=env),
            "thea compile 2-arg compat",
        )
        assert assert_ok(run_cmd([str(legacy_out)], cwd=work), "run legacy compile exe").stdout == "42\n"

        legacy_flag_out = work / "legacy_flag_out"
        assert_ok(
            run_cmd(["thea", "compile", str(app_src), "-o", str(legacy_flag_out), "--release"], cwd=work, env=env),
            "thea compile -o --release compat",
        )
        assert assert_ok(run_cmd([str(legacy_flag_out)], cwd=work), "run legacy compile -o exe").stdout == "42\n"

        # `--shared` before source emits shared library + C header cleanly, and refuses header dir collision
        lib_src = work / "clean_math.th"
        lib_src.write_text(
            'export extern "C" clean_add\n'
            "clean_add(a: Int, b: Int) -> Int = a + b\n",
            encoding="utf-8",
        )
        assert_ok(run_cmd(["thea", "build", "--shared", str(lib_src)], cwd=work, env=env), "thea build --shared lib.th")
        shared_ext = ".dylib" if platform.system() == "Darwin" else ".so"
        shared_out = work / f"clean_math{shared_ext}"
        hdr_out = work / "clean_math.h"
        assert shared_out.is_file() and hdr_out.is_file(), (shared_out, hdr_out)
        cdll = ctypes.CDLL(str(shared_out))
        cdll.clean_add.argtypes = [ctypes.c_int64, ctypes.c_int64]
        cdll.clean_add.restype = ctypes.c_int64
        assert cdll.clean_add(17, 25) == 42

        hdr_dir_col = work / "hdr_dir_col"
        hdr_dir_col.mkdir()
        (hdr_dir_col / "clean_math.h").mkdir()
        r_hdr_col = run_cmd(["thea", "build", "--shared", str(lib_src)], cwd=hdr_dir_col, env=env)
        assert r_hdr_col.returncode != 0 and "directory" in r_hdr_col.stderr, r_hdr_col.stderr
        assert list((hdr_dir_col / "clean_math.h").iterdir()) == []

        # Auto-detect `./main.th`
        proj1 = work / "proj_main"
        proj1.mkdir()
        (proj1 / "main.th").write_text('print("from-main")\n', encoding="utf-8")
        assert_ok(run_cmd(["thea", "build", "--release"], cwd=proj1, env=env), "thea build --release (main.th)")
        assert (proj1 / "main").is_file()
        assert assert_ok(run_cmd([str(proj1 / "main")], cwd=proj1), "run main").stdout == "from-main\n"

        # Auto-detect `./src/main.th`
        proj2 = work / "proj_src_main"
        (proj2 / "src").mkdir(parents=True)
        (proj2 / "src" / "main.th").write_text('print("from-src-main")\n', encoding="utf-8")
        assert_ok(run_cmd(["thea", "build", "--release"], cwd=proj2, env=env), "thea build --release (src/main.th)")
        assert (proj2 / "main").is_file()
        assert assert_ok(run_cmd([str(proj2 / "main")], cwd=proj2), "run src/main").stdout == "from-src-main\n"

        # Empty directory -> crisp 1-line error
        empty_dir = work / "empty_proj"
        empty_dir.mkdir()
        r_empty = run_cmd(["thea", "build", "--release"], cwd=empty_dir, env=env)
        assert r_empty.returncode != 0
        err_lines = [ln for ln in r_empty.stderr.strip().splitlines() if ln.strip()]
        assert len(err_lines) == 1 and "main.th" in err_lines[0], r_empty.stderr

        # 4c. `thea check --json` (both flag orders, clean + broken)
        r_chk_ok = assert_ok(run_cmd(["thea", "check", str(app_src), "--json"], cwd=work, env=env), "thea check --json clean")
        assert json.loads(r_chk_ok.stdout) == [], r_chk_ok.stdout
        r_chk_ok2 = assert_ok(run_cmd(["thea", "check", "--json", str(app_src)], cwd=work, env=env), "thea check --json before file")
        assert json.loads(r_chk_ok2.stdout) == [], r_chk_ok2.stdout

        broken_src = work / "broken.th"
        broken_src.write_text('x: Int = "oops"\nprint(x)\n', encoding="utf-8")
        r_chk_bad = run_cmd(["thea", "check", str(broken_src), "--json"], cwd=work, env=env)
        assert r_chk_bad.returncode != 0
        diags = json.loads(r_chk_bad.stdout)
        assert isinstance(diags, list) and len(diags) >= 1 and diags[0]["severity"] == "error", diags

        # CLI-level JSON error purity for `check --json` & `build --diagnostic-format=json`
        r_chk_cli_err = run_cmd(["thea", "check", "--bogus", "--json"], cwd=work, env=env)
        assert r_chk_cli_err.returncode != 0
        chk_cli_j = json.loads(r_chk_cli_err.stdout)
        assert isinstance(chk_cli_j, list) and len(chk_cli_j) == 1 and chk_cli_j[0]["severity"] == "error", chk_cli_j

        r_bld_struct_err = run_cmd(["thea", "build", str(app_src), "-o", str(app_src), "--diagnostic-format=json"], cwd=work, env=env)
        assert r_bld_struct_err.returncode != 0
        bld_struct_j = json.loads(r_bld_struct_err.stdout)
        assert bld_struct_j.get("version") == 1 and len(bld_struct_j.get("diagnostics", [])) == 1, bld_struct_j

        # 4d. `thea doctor --json` and `thea fmt --check`
        r_doc = assert_ok(run_cmd(["thea", "doctor", "--json"], cwd=work, env=env), "thea doctor --json")
        assert json.loads(r_doc.stdout)["healthy"] is True

        unfmt = work / "unfmt.th"
        unfmt.write_text("add(a:Int,b:Int)->Int\n  a+b\n", encoding="utf-8")
        assert run_cmd(["thea", "fmt", "--check", str(unfmt)], cwd=work, env=env).returncode != 0
        assert_ok(run_cmd(["thea", "fmt", "--write", str(unfmt)], cwd=work, env=env), "thea fmt --write")
        assert_ok(run_cmd(["thea", "fmt", "--check", str(unfmt)], cwd=work, env=env), "thea fmt --check ok")

        # 4e. `thea test`
        assert_ok(run_cmd(["thea", "test"], cwd=work, env=env, timeout=240.0), "thea test")

    print("  [PASS] 4. Live `thea run`, `build`, `compile`, `check --json`, `doctor --json`, `fmt`, & `test`", flush=True)


def test_macos_jit_runtime() -> None:
    if HOST_SUB != "mac":
        return
    # The source build has a trimmed dylib. Release archives use Homebrew's
    # full dylib, which may be older than the LLVM used to build the runner.
    from build_macos import find_clang, find_llvm_prefix

    prefix = find_llvm_prefix(find_clang())
    assert prefix is not None
    runtimes = [prefix / "lib/libLLVM.dylib"]
    lean = THEA_NATIVE.parent / "libthea_llvm_m6.dylib"
    if lean.exists():
        runtimes.append(lean)
    if os.environ.get("THEA_LLVM_DYLIB"):
        runtimes.append(Path(os.environ["THEA_LLVM_DYLIB"]))
    for lib in dict.fromkeys(runtimes):
        assert lib.is_file(), lib
        env = dict(os.environ, THEA_LLVM_DYLIB=str(lib))
        doc = assert_ok(run_cmd([str(THEA_NATIVE), "doctor", "--json"], env=env), str(lib))
        assert json.loads(doc.stdout)["fastJit"]["available"] is True, doc.stdout
        result = assert_ok(run_cmd([str(THEA_NATIVE), "run", "examples/hello.th"], env=env), str(lib))
        assert result.stdout == "Hello from Thea!\n", result

    # Default macOS arm64 path uses zero-LLVM `thea-direct-a64` (with transparent
    # fallback to `thea-fast-m6` when an IR construct exceeds direct-a64 limits).
    clean_env = dict(os.environ)
    clean_env.pop("THEA_LLVM_DYLIB", None)
    default_doc = json.loads(
        assert_ok(run_cmd([str(THEA_NATIVE), "doctor", "--json"], env=clean_env), "default doctor").stdout
    )
    assert default_doc["directBackend"]["available"] is True, default_doc
    default_run = assert_ok(run_cmd([str(THEA_NATIVE), "run", "examples/hello.th"], env=clean_env), "default direct-a64 run")
    assert default_run.stdout == "Hello from Thea!\n", default_run
    with tempfile.TemporaryDirectory(prefix="thea-a64-fb-", dir="/tmp") as fb_td:
        fb_dir = Path(fb_td)
        # Fallback (>64 params -> thea-fast-m6) with exact prog_args and zero spurious stderr.
        fb_src = fb_dir / "many_params.th"
        params = ", ".join(f"p{k}: Int" for k in range(66))
        args = ", ".join(str(k) for k in range(66))
        fb_src.write_text(
            f"f({params}) -> Int = p0 + p65\nprint(f({args}))\nfor a in arguments()\n  print(a)\n",
            encoding="utf-8",
        )
        fb_res = assert_ok(
            run_cmd([str(THEA_NATIVE), "run", str(fb_src), "--", "--alpha", "-b", "val 1"], env=clean_env),
            "direct-a64 -> fast-m6 fallback",
        )
        assert fb_res.stdout == "65\n--alpha\n-b\nval 1\n" and fb_res.stderr == "", fb_res

        # Direct-a64 syntax error exits immediately with compiler diagnostics (NO fallback).
        bad_src = fb_dir / "syntax_err.th"
        bad_src.write_text("x = 1 +\n", encoding="utf-8")
        bad_syn = run_cmd([str(THEA_NATIVE), "run", str(bad_src)], env=clean_env)
        assert bad_syn.returncode != 0 and "thea-fast-m6" not in bad_syn.stderr, bad_syn
        assert "expected" in bad_syn.stderr, bad_syn

        # Direct-a64 preserves exact non-zero exit code without fallback.
        exit_src = fb_dir / "exit_42.th"
        exit_src.write_text("exit(42)\n", encoding="utf-8")
        exit_res = run_cmd([str(THEA_NATIVE), "run", str(exit_src)], env=clean_env)
        assert exit_res.returncode == 42 and exit_res.stderr == "", exit_res

        # Large IR (> 300 KB) streams over Darwin pipe without deadlock.
        big_src = fb_dir / "big_ir.th"
        funcs = [
            f"fn_{k}(x: Int) -> Int\n  a = x + {k}\n  b = a * 3 - {k}\n  if b > 50 then b - 1 else b + 1\n"
            for k in range(350)
        ]
        calls = " + ".join(f"fn_{k}({k})" for k in range(350))
        big_src.write_text("\n".join(funcs) + f"\nprint({calls})\n", encoding="utf-8")
        big_direct = assert_ok(run_cmd([str(THEA_NATIVE), "run", str(big_src)], env=clean_env), "direct-a64 large IR")
        big_dev = assert_ok(run_cmd([str(THEA_NATIVE), "run", str(big_src), "--dev"], env=clean_env), "dev large IR")
        assert big_direct.stdout == big_dev.stdout and big_direct.stderr == "", (big_direct, big_dev)

        # Direct Apple `ld` fast compile+link environment & linker-arg regressions:
        # 1) MACOSX_DEPLOYMENT_TARGET respected (falls back to clang for matching minos).
        mdt_bin = fb_dir / "mdt_bin"
        mdt_env = dict(clean_env, MACOSX_DEPLOYMENT_TARGET="14.0")
        assert_ok(run_cmd([str(THEA_NATIVE), "build", "examples/hello.th", "-o", str(mdt_bin)], env=mdt_env), "MDT build")
        mdt_otool = assert_ok(run_cmd(["otool", "-l", str(mdt_bin)]), "otool -l mdt_bin").stdout
        assert "minos 14.0" in mdt_otool, mdt_otool

        # 2) LIBRARY_PATH respected for -l<lib> (falls back to clang).
        clang = find_clang()
        lp_dir = fb_dir / "lp_lib"
        lp_dir.mkdir()
        (lp_dir / "myfoo.c").write_text("long myfoo_val(void) { return 777; }\n", encoding="utf-8")
        assert_ok(run_cmd([clang, "-c", str(lp_dir / "myfoo.c"), "-o", str(lp_dir / "myfoo.o")]), "compile myfoo.c")
        assert_ok(run_cmd(["ar", "rcs", str(lp_dir / "libmyfoo.a"), str(lp_dir / "myfoo.o")]), "ar libmyfoo.a")
        lp_src = fb_dir / "use_lp.th"
        lp_src.write_text('extern "C" myfoo_val() -> Int\nprint(myfoo_val())\n', encoding="utf-8")
        lp_bin = fb_dir / "lp_bin"
        lp_env = dict(clean_env, LIBRARY_PATH=str(lp_dir))
        assert_ok(
            run_cmd([str(THEA_NATIVE), "build", str(lp_src), "-o", str(lp_bin), "--", "-lmyfoo"], env=lp_env),
            "LIBRARY_PATH build",
        )
        assert assert_ok(run_cmd([str(lp_bin)]), "run lp_bin").stdout == "777\n"

        # 3) Symbolic SDKROOT=macosx (an Apple xcrun/clang convention, not a path)
        #    falls back cleanly to Apple clang rather than passing a bogus -syslibroot,
        #    while a real SDKROOT directory builds cleanly with the default toolchain.
        sdk_bin = fb_dir / "sdk_bin"
        apple_cc = "/usr/bin/clang"
        if Path(apple_cc).is_file():
            sym_env = dict(clean_env, SDKROOT="macosx", THEA_CLANG=apple_cc)
            sym_env.pop("THEA_MAC_CC", None)
            assert_ok(
                run_cmd(
                    [str(THEA_NATIVE), "build", "examples/hello.th", "-o", str(sdk_bin)],
                    env=sym_env,
                ),
                "symbolic SDKROOT build",
            )
            assert assert_ok(run_cmd([str(sdk_bin)]), "run sdk_bin").stdout == "Hello from Thea!\n"
        real_sdk = run_cmd(["xcrun", "--show-sdk-path"]).stdout.strip()
        if real_sdk and Path(real_sdk).is_dir():
            sdk_dir_bin = fb_dir / "sdk_dir_bin"
            assert_ok(
                run_cmd(
                    [str(THEA_NATIVE), "build", "examples/hello.th", "-o", str(sdk_dir_bin)],
                    env=dict(clean_env, SDKROOT=real_sdk),
                ),
                "explicit SDKROOT dir build",
            )
            assert assert_ok(run_cmd([str(sdk_dir_bin)]), "run sdk_dir_bin").stdout == "Hello from Thea!\n"

        # 4) External .o via -Xlinker referencing runtime sys.o links all core runtime objects.
        ext_c = fb_dir / "ext_sys.c"
        ext_c.write_text("extern long thea_sys_getpid(void);\nlong ext_pid(void) { return thea_sys_getpid(); }\n", encoding="utf-8")
        ext_o = fb_dir / "ext_sys.o"
        assert_ok(run_cmd([clang, "-c", str(ext_c), "-o", str(ext_o)]), "compile ext_sys.c")
        ext_th = fb_dir / "use_ext.th"
        ext_th.write_text('extern "C" ext_pid() -> Int\nprint(ext_pid() > 0)\n', encoding="utf-8")
        ext_bin = fb_dir / "ext_bin"
        assert_ok(
            run_cmd([str(THEA_NATIVE), "build", str(ext_th), "-o", str(ext_bin), "--", "-Xlinker", str(ext_o)], env=clean_env),
            "-Xlinker ext.o build",
        )
        assert assert_ok(run_cmd([str(ext_bin)]), "run ext_bin").stdout == "true\n"

        # 5) Codesign --verify --strict passes on direct-ld executable and --shared .dylib.
        cs_bin = fb_dir / "cs_bin"
        assert_ok(run_cmd([str(THEA_NATIVE), "build", "examples/hello.th", "-o", str(cs_bin)], env=clean_env), "cs_bin build")
        assert_ok(run_cmd(["codesign", "--verify", "--strict", str(cs_bin)]), "codesign cs_bin")
        sh_src = fb_dir / "sh_lib.th"
        sh_src.write_text('export extern "C" add_two(a: Int, b: Int) -> Int = a + b\n', encoding="utf-8")
        sh_dylib = fb_dir / "libsh.dylib"
        assert_ok(run_cmd([str(THEA_NATIVE), "build", "--shared", str(sh_src), "-o", str(sh_dylib)], env=clean_env), "dylib build")
        assert_ok(run_cmd(["codesign", "--verify", "--strict", str(sh_dylib)]), "codesign libsh.dylib")

    # This dylib loads successfully but has none of the LLVM entry points.
    broken = dict(os.environ, THEA_LLVM_DYLIB="/usr/lib/libSystem.B.dylib")
    bad = run_cmd([str(THEA_NATIVE), "doctor", "--json"], env=broken)
    report = json.loads(bad.stdout)
    assert bad.returncode == 1 and report["healthy"] is False, bad
    assert report["fastJit"]["available"] is False, report
    assert "missing symbol" in report["fastJit"]["error"], report
    print("  [PASS] macOS Direct-IR JIT default, transparent fallback, LLJIT runtime selection & doctor diagnostics", flush=True)


def test_install_sh() -> None:
    with tempfile.TemporaryDirectory(prefix="thea-install-prefix-", dir="/tmp") as td:
        prefix = Path(td) / "prefix with spaces"
        env_no_path = dict(os.environ)
        env_no_path["PREFIX"] = f"{prefix}/"
        env_no_path["PATH"] = "/usr/bin:/bin"

        # Reject extra unexpected arguments
        r_extra = run_cmd([str(INSTALL_SH), "--uninstall", "--extra"], cwd="/tmp", env=env_no_path)
        assert r_extra.returncode != 0

        # Install (with spaces & trailing slash in PREFIX): direct symlink to `build/<os>/thea`!
        r_inst = assert_ok(run_cmd([str(INSTALL_SH)], cwd="/tmp", env=env_no_path), "install.sh")
        link = prefix / "bin" / "thea"
        assert link.is_symlink(), f"Expected symlink at {link}"
        assert link.resolve() == THEA_NATIVE.resolve(), (link.resolve(), THEA_NATIVE.resolve())
        assert f'export PATH="{prefix}/bin:$PATH"' in r_inst.stdout, r_inst.stdout
        assert not (prefix / "lib").exists(), "install.sh must NOT copy private src/ or lib/ trees!"
        assert not (prefix / "src").exists(), "install.sh must NOT copy src/!"

        # Invoke installed `thea` from /tmp via zero-Python PATH (and verify no PATH hint when already on PATH)
        env_with_path = dict(os.environ)
        env_with_path["PREFIX"] = str(prefix)
        env_with_path["PATH"] = build_pythonless_path(
            env_with_path.get("PATH", ""),
            prepend_dirs=[prefix / "bin"],
            shim_root=Path(td) / "pyless_install",
            is_windows=False,
        )
        assert shutil.which("python3", path=env_with_path["PATH"]) is None
        r_reinst = assert_ok(run_cmd([str(INSTALL_SH)], cwd="/tmp", env=env_with_path), "install.sh on PATH")
        assert "Add to PATH:" not in r_reinst.stdout, r_reinst.stdout

        r_doc = assert_ok(run_cmd(["thea", "doctor", "--json"], cwd="/tmp", env=env_with_path), "installed thea doctor")
        assert json.loads(r_doc.stdout)["healthy"] is True

        # Uninstall installed direct native symlink
        r_un = assert_ok(run_cmd([str(INSTALL_SH), "--uninstall"], cwd="/tmp", env=env_with_path), "install.sh --uninstall")
        assert "Removed" in r_un.stdout
        assert not link.exists() and not link.is_symlink()

        # Uninstall accepts BOTH relative symlink to `build/<os>/thea` AND legacy `bin/thea` symlink
        link.symlink_to(os.path.relpath(THEA_NATIVE.resolve(), (prefix / "bin").resolve()))
        assert_ok(run_cmd([str(INSTALL_SH), "--uninstall"], cwd="/tmp", env=env_with_path), "uninstall relative native symlink")
        assert not link.exists() and not link.is_symlink()

        link.symlink_to(os.path.relpath(BIN_THEA.resolve(), (prefix / "bin").resolve()))
        assert_ok(run_cmd([str(INSTALL_SH), "--uninstall"], cwd="/tmp", env=env_with_path), "uninstall relative bin/thea symlink")
        assert not link.exists() and not link.is_symlink()

        # Overwrite recognizes both `*/bin/thea` and `*/build/*/thea` symlinks cleanly
        other_old = Path(td) / "old_thea" / "build" / "mac" / "thea"
        other_old.parent.mkdir(parents=True)
        other_old.write_text("#!/bin/sh\n", encoding="utf-8")
        other_old.chmod(0o755)
        link.symlink_to(other_old)
        assert_ok(run_cmd([str(INSTALL_SH)], cwd="/tmp", env=env_with_path), "upgrade owned build/*/thea symlink")
        assert link.resolve() == THEA_NATIVE.resolve()
        assert_ok(run_cmd([str(INSTALL_SH), "--uninstall"], cwd="/tmp", env=env_with_path), "uninstall after upgrade")
        assert not link.exists() and not link.is_symlink()

        # Safety: BOTH install and --uninstall MUST refuse non-symlink files, directories, and unrelated symlinks!
        link.write_text("#!/bin/sh\necho custom\n", encoding="utf-8")
        r_un_file = run_cmd([str(INSTALL_SH), "--uninstall"], cwd="/tmp", env=env_with_path)
        assert r_un_file.returncode != 0 and link.is_file() and not link.is_symlink(), r_un_file.stderr
        r_in_file = run_cmd([str(INSTALL_SH)], cwd="/tmp", env=env_with_path)
        assert r_in_file.returncode != 0 and link.is_file() and not link.is_symlink(), r_in_file.stderr
        link.unlink()

        link.mkdir()
        r_un_dir = run_cmd([str(INSTALL_SH), "--uninstall"], cwd="/tmp", env=env_with_path)
        assert r_un_dir.returncode != 0 and link.is_dir(), r_un_dir.stderr
        r_in_dir = run_cmd([str(INSTALL_SH)], cwd="/tmp", env=env_with_path)
        assert r_in_dir.returncode != 0 and link.is_dir() and not (link / "thea").exists(), r_in_dir.stderr
        link.rmdir()

        unrelated = Path(td) / "unrelated_tool"
        unrelated.write_text("#!/bin/sh\necho unrelated\n", encoding="utf-8")
        link.symlink_to(unrelated)
        r_un_other = run_cmd([str(INSTALL_SH), "--uninstall"], cwd="/tmp", env=env_with_path)
        assert r_un_other.returncode != 0 and link.is_symlink() and link.resolve() == unrelated.resolve(), r_un_other.stderr
        r_in_other = run_cmd([str(INSTALL_SH)], cwd="/tmp", env=env_with_path)
        assert r_in_other.returncode != 0 and link.is_symlink() and link.resolve() == unrelated.resolve(), r_in_other.stderr
        link.unlink()

    print("  [PASS] 5. `tools/install.sh` (symlink install, spaces, safety guards, live run, --uninstall)", flush=True)


def test_ir_dependency_scanner() -> None:
    with tempfile.TemporaryDirectory(prefix="thea-link-scan-") as td:
        work = Path(td)
        probe, exe, ir = work / "probe.th", work / "probe", work / "input.ll"
        fields = ("metal_rt", "metal_objc", "cuda", "sqlite", "http", "tls", "callback_scope",
                  "threads", "sys", "owned_buffer", "arena")
        probe.write_text("import runtime_link\nd = runtime_link.scan_ir_deps(arguments()[0])\n"
                         + "".join(f"print(d.{field})\n" for field in fields), encoding="utf-8")
        env = dict(os.environ, THEA_LIBRARY_ROOT=f"{ROOT}/library:{TOOLS_DIR}/cli")
        assert_ok(run_cmd([str(THEA_NATIVE), "build", str(probe), "-o", str(exe)], cwd=work, env=env),
                  "build link probe")
        # Quoting, leading indentation, CRLF, a comment with another name, and a final line without LF.
        ir.write_bytes(b'\tdeclare void @"sqlite3_open"()\r\n'
                       b'declare void @other() ; @thea_cuda_unused\n'
                       b'define void @thea_thread_local() {}\n'
                       b' declare\tvoid @thea_sys_tls_init()')
        result = assert_ok(run_cmd([str(exe), str(ir)]), "scan link inputs")
        assert result.stdout.splitlines() == [
            "true" if field in {"sqlite", "tls", "sys"} else "false" for field in fields
        ], result.stdout


def test_cross_platform_unit_parity() -> None:
    # Verify pure-Thea native CLI (`tools/cli/main.th`) compiles cleanly to LLVM IR for all 4 targets
    cli_main = TOOLS_DIR / "cli" / "main.th"
    assert COMPILER_BIN.is_file(), f"Missing compiler binary: {COMPILER_BIN}"
    with tempfile.TemporaryDirectory(prefix="thea-cli-xtarget-") as td:
        tmp = Path(td)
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
            ir = ll_out.read_text(encoding="utf-8")
            assert f'target triple = "{triple}"' in ir, triple
            decls = [ln for ln in ir.splitlines() if ln.startswith("declare ")]
            if triple == "aarch64-apple-darwin":
                # Even on new Xcode, keep emitted IR readable by the older
                # Apple Clang used for the symbolic SDKROOT fallback.
                assert not any("captures(" in d for d in decls), "Apple Clang fallback needs legacy nocapture syntax"
                assert "@thea_ll_clone_obj(ptr readonly nocapture," in ir
            if triple == "x86_64-pc-windows-msvc":
                for forbidden in ("fork", "execvp", "waitpid", "realpath", "lstat", "mkdtemp"):
                    pat = re.compile(rf"@{forbidden}\(")
                    assert not any(pat.search(d) for d in decls), f"Raw POSIX @{forbidden} leaked into Windows CLI IR"

    # Verify `--self-host` & slim `--help` symmetry across all three bootstrap build_*.py scripts
    for script in ("build_macos.py", "build_linux.py", "build_windows.py"):
        r_help = assert_ok(run_cmd([sys.executable, str(TOOLS_DIR / script), "--help"]), f"{script} --help")
        assert "--self-host" in r_help.stdout, (script, r_help.stdout)
        assert len(r_help.stdout.strip().splitlines()) <= 16, (script, r_help.stdout)

    print("  [PASS] 6. Cross-platform parity (4-target pure-Thea CLI IR + build_{macos,linux,windows}.py --self-host)", flush=True)


def main() -> int:
    t0 = time.perf_counter()
    print("Running Thea Clean CLI & Global `thea` Suite...", flush=True)
    test_syntax_and_docs()
    test_symlinks_from_tmp()
    test_run_build_check_tooling()
    test_macos_jit_runtime()
    test_install_sh()
    test_ir_dependency_scanner()
    test_cross_platform_unit_parity()
    dt = time.perf_counter() - t0
    print(f"\nALL CLEAN CLI CHECKS PASSED ({dt:.2f}s)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
