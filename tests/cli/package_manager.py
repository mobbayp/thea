#!/usr/bin/env python3
"""Comprehensive End-to-End Suite for Thea's Package & Project Manager
(`thea.toml`, `thea.lock`, `.thea/lib` staging, `thea init/build/run/test/check`).

Verifies:
  1. `thea init` scaffolding (binary & `--lib`), duplicate-init guard, `thea build`
     (debug + `--release` + `-o`), `thea run` (with `-- args...` & flag forwarding),
     `thea check`, and `thea test` (passing, filtered, & failing tests).
  2. Multi-package transitive (`app -> mid -> leaf`, multi-file package submodules)
     AND diamond (`app -> left, right -> shared` sharing a `class` type with zero
     duplicate-definition drift) path dependencies, deterministic `thea.lock`,
     `--locked` drift rejection, and stale `.thea/lib` pruning on dep removal.
  3. Local `git` repository dependency (`file:///...` with pinned `rev` and `tag`),
     deterministic `thea.lock`, `--locked` clean pass, fail-closed SHA-256 tamper
     detection on modified cached dep files, and controlled `rev` upgrade.
  4. Strict validation: missing/invalid names, missing paths, path/symlink escape,
     stdlib shadowing, dependency cycles (`a -> b -> a`), and conflicting diamond
     versions/sources.
  5. Upward `thea.toml` discovery from nested `src/` and `src/deep/` subdirectories,
     plus `[build].release` and `[test].dir` configuration.
  6. Cross-platform native CLI parity: cross-target LLVM IR compilation of `tools/cli/main.th`
     across all 4 targets (`aarch64-apple-darwin`, `x86_64-unknown-linux-gnu`,
     `aarch64-unknown-linux-gnu`, `x86_64-pc-windows-msvc`) + zero-Python `PATH` execution.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TOOLS_DIR = ROOT / "tools"
HOST_SUB = "mac" if platform.system() == "Darwin" else "linux"
THEA_NATIVE = ROOT / "build" / HOST_SUB / "thea"
COMPILER_BIN = ROOT / "build" / HOST_SUB / "thea-compiler"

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
    return env


def git_run(args: list[str], cwd: Path) -> str:
    env = dict(os.environ)
    env["GIT_AUTHOR_NAME"] = "Thea Test"
    env["GIT_AUTHOR_EMAIL"] = "test@thea.local"
    env["GIT_COMMITTER_NAME"] = "Thea Test"
    env["GIT_COMMITTER_EMAIL"] = "test@thea.local"
    res = assert_ok(run_cmd(["git", *args], cwd=cwd, env=env), f"git {' '.join(args)}")
    return res.stdout.strip()


def test_init_build_run_test_lifecycle() -> None:
    with tempfile.TemporaryDirectory(prefix="thea-pm-init-", dir="/tmp") as td:
        work = Path(td)
        env = make_thea_env(work / "_bin")

        # 1a. Binary package scaffold via `thea init`
        r_init = assert_ok(run_cmd(["thea", "init", "demo_app"], cwd=work, env=env), "thea init demo_app")
        assert "demo_app" in r_init.stdout
        app_dir = work / "demo_app"
        assert (app_dir / "thea.toml").is_file()
        assert (app_dir / "src" / "main.th").is_file()
        assert (app_dir / "tests" / "basic_test.th").is_file()
        gi = (app_dir / ".gitignore").read_text(encoding="utf-8")
        assert "/target/" in gi and "/.thea/" in gi, gi

        # Duplicate init refuses cleanly
        assert_fail(run_cmd(["thea", "init"], cwd=app_dir, env=env), "duplicate init", "already exists")

        # 1b. `thea build` (debug default) & `thea build --release` & `-o`
        assert_ok(run_cmd(["thea", "build"], cwd=app_dir, env=env), "thea build debug")
        dbg_exe = app_dir / "target" / "debug" / "demo_app"
        assert dbg_exe.is_file(), f"Missing debug executable: {dbg_exe}"
        assert assert_ok(run_cmd([str(dbg_exe)], cwd=app_dir), "run debug exe").stdout == "hello from demo_app\n"
        assert (app_dir / "thea.lock").is_file()
        assert (app_dir / ".thea" / ".gitignore").read_text(encoding="utf-8").strip() == "*"

        assert_ok(run_cmd(["thea", "build", "--release"], cwd=app_dir, env=env), "thea build --release")
        rel_exe = app_dir / "target" / "release" / "demo_app"
        assert rel_exe.is_file(), f"Missing release executable: {rel_exe}"
        assert assert_ok(run_cmd([str(rel_exe)], cwd=app_dir), "run release exe").stdout == "hello from demo_app\n"

        custom_out = app_dir / "out_custom"
        assert_ok(run_cmd(["thea", "build", "-o", str(custom_out), "--release"], cwd=app_dir, env=env), "build -o")
        assert custom_out.is_file()

        # 1c. `thea run`, `thea run -- arg1`, `thea run --release -- --release`
        assert (
            assert_ok(run_cmd(["thea", "run"], cwd=app_dir, env=env), "thea run").stdout
            == "hello from demo_app\n"
        )
        assert (
            assert_ok(run_cmd(["thea", "run", "--", "arg1"], cwd=app_dir, env=env), "thea run -- arg1").stdout
            == "hello from demo_app: arg1\n"
        )
        assert (
            assert_ok(
                run_cmd(["thea", "run", "--release", "--", "--release"], cwd=app_dir, env=env),
                "thea run --release -- --release",
            ).stdout
            == "hello from demo_app: --release\n"
        )

        # 1d. `thea check` (no args & `--json`)
        r_chk = assert_ok(run_cmd(["thea", "check", "--json"], cwd=app_dir, env=env), "thea check --json")
        assert json.loads(r_chk.stdout) == [], r_chk.stdout

        # 1e. `thea test`: passing, filtered, non-matching filter, & failing test
        (app_dir / "tests" / "math_test.th").write_text(
            'import testing\ntesting.assert_eq(6 * 7, 42, "mul")\n',
            encoding="utf-8",
        )
        r_t_all = assert_ok(run_cmd(["thea", "test"], cwd=app_dir, env=env), "thea test passing")
        assert "[PASS] tests/basic_test.th" in r_t_all.stdout, r_t_all.stdout
        assert "[PASS] tests/math_test.th" in r_t_all.stdout, r_t_all.stdout
        assert "2 passed; 0 failed; 2 total" in r_t_all.stdout, r_t_all.stdout
        assert "ms)" in r_t_all.stdout, r_t_all.stdout

        r_t_filt = assert_ok(run_cmd(["thea", "test", "math", "--release"], cwd=app_dir, env=env), "thea test filter")
        assert "[PASS] tests/math_test.th" in r_t_filt.stdout
        assert "basic_test.th" not in r_t_filt.stdout
        assert "1 passed; 0 failed; 1 total" in r_t_filt.stdout

        assert_fail(run_cmd(["thea", "test", "does_not_exist"], cwd=app_dir, env=env), "non-matching filter", "no tests matched")

        (app_dir / "tests" / "z_fail_test.th").write_text(
            'import testing\ntesting.assert_eq(1, 2, "intentional_fail")\n',
            encoding="utf-8",
        )
        r_t_fail = assert_fail(
            run_cmd(["thea", "test"], cwd=app_dir, env=env),
            "thea test with failing case",
            "[FAIL] tests/z_fail_test.th",
            "2 passed; 1 failed; 3 total",
        )
        assert "intentional_fail" in (r_t_fail.stdout + r_t_fail.stderr), r_t_fail.stdout

        # 1f. Library scaffold via `thea init --lib` + `thea test`
        assert_ok(run_cmd(["thea", "init", "demo_lib", "--lib"], cwd=work, env=env), "thea init --lib")
        r_lib_test = assert_ok(run_cmd(["thea", "test"], cwd=work / "demo_lib", env=env), "lib thea test")
        assert "[PASS] tests/basic_test.th" in r_lib_test.stdout

        # 1g. Bare `thea init` in a hyphenated cwd sanitizes package name cleanly & `--locked` fails before lockfile exists
        hy_dir = work / "my-cool-app"
        hy_dir.mkdir()
        assert_ok(run_cmd(["thea", "init"], cwd=hy_dir, env=env), "bare thea init in hyphenated dir")
        hy_toml = tomllib.loads((hy_dir / "thea.toml").read_text(encoding="utf-8"))
        assert (hy_toml.get("project") or hy_toml.get("package"))["name"] == "my_cool_app", hy_toml
        assert_fail(run_cmd(["thea", "build", "--locked"], cwd=hy_dir, env=env), "--locked without lockfile", "missing")

    print("  [PASS] 1. `thea init` (bin & --lib), `build` (debug/release/-o), `run -- args`, `check`, & `test` (pass/filter/fail)", flush=True)


def test_transitive_and_diamond_path_deps() -> None:
    with tempfile.TemporaryDirectory(prefix="thea-pm-graph-", dir="/tmp") as td:
        work = Path(td)
        env = make_thea_env(work / "_bin")

        # Transitive chain: app -> mid (multi-file!) -> leaf
        leaf = work / "leaf"
        (leaf / "src").mkdir(parents=True)
        (leaf / "thea.toml").write_text(
            '[package]\nname = "leaf"\nversion = "0.1.0"\nentry = "src/lib.th"\n',
            encoding="utf-8",
        )
        (leaf / "src" / "lib.th").write_text(
            "public\nbase_val() -> Int = 10\n",
            encoding="utf-8",
        )

        mid = work / "mid"
        (mid / "src").mkdir(parents=True)
        (mid / "thea.toml").write_text(
            '[package]\nname = "mid"\nversion = "0.2.0"\n\n'
            '[dependencies]\nleaf = { path = "../leaf" }\n',
            encoding="utf-8",
        )
        (mid / "src" / "helper.th").write_text(
            "public\ntriple(x: Int) -> Int = x * 3\n",
            encoding="utf-8",
        )
        (mid / "src" / "lib.th").write_text(
            "import leaf\nimport helper\n\npublic\ncompute() -> Int = helper.triple(leaf.base_val()) + 5\n",
            encoding="utf-8",
        )

        # Diamond graph: app -> left, right; BOTH left & right -> shared (with shared class Vec2!)
        shared = work / "shared"
        (shared / "src").mkdir(parents=True)
        (shared / "thea.toml").write_text(
            '[package]\nname = "shared"\nversion = "1.0.0"\n',
            encoding="utf-8",
        )
        (shared / "src" / "shared.th").write_text(
            "public\nclass Vec2\n  x: Int\n  y: Int\n\nmake_vec(x: Int, y: Int) -> Vec2 = Vec2(x, y)\n",
            encoding="utf-8",
        )

        left = work / "left"
        (left / "src").mkdir(parents=True)
        (left / "thea.toml").write_text(
            '[package]\nname = "left"\nversion = "0.1.0"\n\n'
            '[dependencies]\nshared = { path = "../shared", version = "1.0.0" }\n',
            encoding="utf-8",
        )
        (left / "src" / "lib.th").write_text(
            "import shared\n\npublic\nproduce(a: Int) -> shared.Vec2 = shared.make_vec(a, 7)\n",
            encoding="utf-8",
        )

        right = work / "right"
        (right / "src").mkdir(parents=True)
        (right / "thea.toml").write_text(
            '[package]\nname = "right"\nversion = "0.1.0"\n\n'
            '[dependencies]\nshared = { path = "../shared", version = "1.0.0" }\n',
            encoding="utf-8",
        )
        (right / "src" / "lib.th").write_text(
            "import shared\n\npublic\nconsume(v: shared.Vec2) -> Int = v.x + v.y\n",
            encoding="utf-8",
        )

        app = work / "app"
        (app / "src").mkdir(parents=True)
        (app / "tests").mkdir(parents=True)
        (app / "thea.toml").write_text(
            '[package]\nname = "graph_app"\nversion = "0.1.0"\n\n'
            "[dependencies]\n"
            'mid = { path = "../mid" }\n'
            'left = { path = "../left" }\n'
            'right = { path = "../right" }\n',
            encoding="utf-8",
        )
        (app / "src" / "main.th").write_text(
            "import mid\n"
            "from mid.helper import triple\n"
            "import left\n"
            "import right\n"
            "v = left.produce(mid.compute())\n"
            "print(right.consume(v))\n"
            "print(triple(4))\n",
            encoding="utf-8",
        )
        (app / "tests" / "diamond_test.th").write_text(
            "import testing\n"
            "import mid\n"
            "import left\n"
            "import right\n"
            'testing.assert_eq(right.consume(left.produce(mid.compute())), 42, "diamond_sum")\n',
            encoding="utf-8",
        )

        # Build, run, and test transitive + diamond graph!
        r_run = assert_ok(run_cmd(["thea", "run"], cwd=app, env=env), "run transitive+diamond app")
        assert r_run.stdout == "42\n12\n", r_run.stdout
        r_test = assert_ok(run_cmd(["thea", "test", "--locked"], cwd=app, env=env), "test --locked")
        assert "[PASS] tests/diamond_test.th" in r_test.stdout

        # Inspect deterministic canonical `thea.lock`
        lock_path = app / "thea.lock"
        lock_text_1 = lock_path.read_text(encoding="utf-8")
        lock_data = tomllib.loads(lock_text_1)
        assert lock_data["version"] == 1
        names = [p["name"] for p in lock_data["package"]]
        assert names == ["graph_app", "leaf", "left", "mid", "right", "shared"], names
        by_name = {p["name"]: p for p in lock_data["package"]}
        assert by_name["mid"]["dependencies"] == ["leaf"]
        assert by_name["left"]["dependencies"] == ["shared"]
        assert by_name["right"]["dependencies"] == ["shared"]
        assert by_name["shared"]["checksum"].startswith("sha256:")
        assert len(by_name["shared"]["checksum"]) == len("sha256:") + 64

        # Second build produces byte-identical lockfile
        assert_ok(run_cmd(["thea", "build", "--release"], cwd=app, env=env), "second build")
        assert lock_path.read_text(encoding="utf-8") == lock_text_1

        # Modify a path dependency -> `--locked` MUST fail closed without modifying lockfile!
        (leaf / "src" / "lib.th").write_text("public\nbase_val() -> Int = 20\n", encoding="utf-8")
        assert_fail(
            run_cmd(["thea", "build", "--locked"], cwd=app, env=env),
            "path dep drift under --locked",
            "out of date",
            "leaf",
        )
        assert lock_path.read_text(encoding="utf-8") == lock_text_1

        # Normal build updates lockfile & reflects new value (20 * 3 + 5 + 7 = 72)
        assert_ok(run_cmd(["thea", "build"], cwd=app, env=env), "normal build after path edit")
        assert lock_path.read_text(encoding="utf-8") != lock_text_1
        r_run2 = assert_ok(run_cmd(["thea", "run", "--locked"], cwd=app, env=env), "run after update")
        assert r_run2.stdout == "72\n12\n", r_run2.stdout

        # Removing a dependency prunes stale entry from `.thea/lib`
        (app / "thea.toml").write_text(
            '[package]\nname = "graph_app"\nversion = "0.1.0"\n\n'
            "[dependencies]\n"
            'left = { path = "../left" }\n'
            'right = { path = "../right" }\n',
            encoding="utf-8",
        )
        (app / "src" / "main.th").write_text(
            "import left\nimport right\nprint(right.consume(left.produce(35)))\n",
            encoding="utf-8",
        )
        assert_ok(run_cmd(["thea", "build"], cwd=app, env=env), "build after removing mid")
        assert not (app / ".thea" / "lib" / "mid").exists()
        assert not (app / ".thea" / "lib" / "leaf.th").exists()

    print("  [PASS] 2. Multi-package transitive (multi-file) & diamond path deps, `thea.lock`, `--locked`, & pruning", flush=True)


def test_git_dep_lock_and_tamper_detection() -> None:
    with tempfile.TemporaryDirectory(prefix="thea-pm-git-", dir="/tmp") as td:
        work = Path(td)
        env = make_thea_env(work / "_bin")

        # Create real local git repository with 2 commits & tags
        repo = work / "git_math_repo"
        (repo / "src").mkdir(parents=True)
        git_run(["init", "-b", "main"], cwd=repo)
        (repo / "thea.toml").write_text(
            '[package]\nname = "git_math"\nversion = "0.1.0"\nentry = "src/lib.th"\n',
            encoding="utf-8",
        )
        (repo / "src" / "lib.th").write_text(
            "public\nmagic(x: Int) -> Int = x * 10 + 1\n",
            encoding="utf-8",
        )
        git_run(["add", "."], cwd=repo)
        git_run(["commit", "-m", "v0.1.0"], cwd=repo)
        git_run(["tag", "v0.1.0"], cwd=repo)
        rev1 = git_run(["rev-parse", "HEAD"], cwd=repo)

        (repo / "thea.toml").write_text(
            '[package]\nname = "git_math"\nversion = "0.2.0"\nentry = "src/lib.th"\n',
            encoding="utf-8",
        )
        (repo / "src" / "lib.th").write_text(
            "public\nmagic(x: Int) -> Int = x * 100 + 2\n",
            encoding="utf-8",
        )
        git_run(["add", "."], cwd=repo)
        git_run(["commit", "-m", "v0.2.0"], cwd=repo)
        git_run(["tag", "v0.2.0"], cwd=repo)
        rev2 = git_run(["rev-parse", "HEAD"], cwd=repo)

        repo_url = repo.resolve().as_uri()
        app = work / "git_consumer"
        (app / "src").mkdir(parents=True)
        (app / "tests").mkdir(parents=True)
        (app / "thea.toml").write_text(
            '[package]\nname = "git_consumer"\nversion = "0.1.0"\n\n'
            "[dependencies]\n"
            f'git_math = {{ git = "{repo_url}", rev = "{rev1}" }}\n',
            encoding="utf-8",
        )
        (app / "src" / "main.th").write_text(
            "import git_math\nprint(git_math.magic(4))\n",
            encoding="utf-8",
        )
        (app / "tests" / "git_test.th").write_text(
            'import testing\nimport git_math\ntesting.assert_eq(git_math.magic(4), 41, "git_v1")\n',
            encoding="utf-8",
        )

        # First build fetches rev1 and writes deterministic `thea.lock`
        assert_ok(run_cmd(["thea", "build"], cwd=app, env=env), "build git dep rev1")
        lock_data = tomllib.loads((app / "thea.lock").read_text(encoding="utf-8"))
        by_name = {p["name"]: p for p in lock_data["package"]}
        assert by_name["git_math"]["source"] == f"git+{repo_url}"
        assert by_name["git_math"]["rev"] == rev1
        assert by_name["git_math"]["version"] == "0.1.0"
        assert by_name["git_math"]["checksum"].startswith("sha256:")

        # `--locked` passes cleanly across build, run, and test
        assert_ok(run_cmd(["thea", "build", "--locked"], cwd=app, env=env), "build --locked git")
        assert assert_ok(run_cmd(["thea", "run", "--locked"], cwd=app, env=env), "run --locked git").stdout == "41\n"
        assert_ok(run_cmd(["thea", "test", "--locked"], cwd=app, env=env), "test --locked git")

        # TAMPER TEST: modify cached git dependency file -> MUST fail closed on build, run, test!
        cached_lib = app / ".thea" / "git" / "git_math" / "src" / "lib.th"
        assert cached_lib.is_file()
        original_content = cached_lib.read_text(encoding="utf-8")
        cached_lib.write_text("public\nmagic(x: Int) -> Int = 999999\n", encoding="utf-8")

        assert_fail(run_cmd(["thea", "build"], cwd=app, env=env), "tamper build", "checksum mismatch", "git_math")
        assert_fail(run_cmd(["thea", "build", "--locked"], cwd=app, env=env), "tamper build --locked", "checksum mismatch")
        assert_fail(run_cmd(["thea", "run"], cwd=app, env=env), "tamper run", "checksum mismatch")
        assert_fail(run_cmd(["thea", "test"], cwd=app, env=env), "tamper test", "checksum mismatch")

        # Restore file -> passes again!
        cached_lib.write_text(original_content, encoding="utf-8")
        assert assert_ok(run_cmd(["thea", "run", "--locked"], cwd=app, env=env), "run after restore").stdout == "41\n"

        # Bump rev in `thea.toml` to rev2: `--locked` rejects, unlocked build upgrades cleanly!
        (app / "thea.toml").write_text(
            '[package]\nname = "git_consumer"\nversion = "0.1.0"\n\n'
            "[dependencies]\n"
            f'git_math = {{ git = "{repo_url}", rev = "{rev2}" }}\n',
            encoding="utf-8",
        )
        assert_fail(run_cmd(["thea", "build", "--locked"], cwd=app, env=env), "rev bump --locked", "out of date")
        assert assert_ok(run_cmd(["thea", "run"], cwd=app, env=env), "rev bump unlocked").stdout == "402\n"
        lock_data2 = tomllib.loads((app / "thea.lock").read_text(encoding="utf-8"))
        by_name2 = {p["name"]: p for p in lock_data2["package"]}
        assert by_name2["git_math"]["rev"] == rev2
        assert by_name2["git_math"]["version"] == "0.2.0"

        # Test `tag = "v0.1.0"` & `branch = "main"` resolution
        tag_app = work / "tag_consumer"
        (tag_app / "src").mkdir(parents=True)
        (tag_app / "thea.toml").write_text(
            '[package]\nname = "tag_consumer"\nversion = "0.1.0"\n\n'
            "[dependencies]\n"
            f'git_math = {{ git = "{repo_url}", tag = "v0.1.0" }}\n',
            encoding="utf-8",
        )
        (tag_app / "src" / "main.th").write_text("import git_math\nprint(git_math.magic(2))\n", encoding="utf-8")
        assert assert_ok(run_cmd(["thea", "run"], cwd=tag_app, env=env), "git tag v0.1.0").stdout == "21\n"
        assert assert_ok(run_cmd(["thea", "run", "--locked"], cwd=tag_app, env=env), "git tag --locked").stdout == "21\n"

        br_app = work / "branch_consumer"
        (br_app / "src").mkdir(parents=True)
        (br_app / "thea.toml").write_text(
            '[package]\nname = "branch_consumer"\nversion = "0.1.0"\n\n'
            "[dependencies]\n"
            f'git_math = {{ git = "{repo_url}", branch = "main" }}\n',
            encoding="utf-8",
        )
        (br_app / "src" / "main.th").write_text("import git_math\nprint(git_math.magic(2))\n", encoding="utf-8")
        assert assert_ok(run_cmd(["thea", "run"], cwd=br_app, env=env), "git branch main").stdout == "202\n"

    print("  [PASS] 3. Local `git` (`file:///...`, pinned `rev`), `thea.lock`, `--locked`, & SHA-256 tamper detection", flush=True)


def test_validation_cycles_and_conflicts() -> None:
    with tempfile.TemporaryDirectory(prefix="thea-pm-val-", dir="/tmp") as td:
        work = Path(td)
        env = make_thea_env(work / "_bin")

        # 4a. Circular dependency: a -> b -> a
        pkg_a = work / "pkg_a"
        pkg_b = work / "pkg_b"
        (pkg_a / "src").mkdir(parents=True)
        (pkg_b / "src").mkdir(parents=True)
        (pkg_a / "thea.toml").write_text(
            '[package]\nname = "pkg_a"\nversion = "0.1.0"\n\n[dependencies]\npkg_b = { path = "../pkg_b" }\n',
            encoding="utf-8",
        )
        (pkg_a / "src" / "main.th").write_text("print(1)\n", encoding="utf-8")
        (pkg_b / "thea.toml").write_text(
            '[package]\nname = "pkg_b"\nversion = "0.1.0"\n\n[dependencies]\npkg_a = { path = "../pkg_a" }\n',
            encoding="utf-8",
        )
        (pkg_b / "src" / "lib.th").write_text("public\nf() -> Int = 1\n", encoding="utf-8")
        assert_fail(
            run_cmd(["thea", "build"], cwd=pkg_a, env=env),
            "cycle a->b->a",
            "circular dependency",
            "pkg_a -> pkg_b -> pkg_a",
        )

        # 4b. Conflicting versions in diamond dependency
        sh1 = work / "shared_v1"
        sh2 = work / "shared_v2"
        (sh1 / "src").mkdir(parents=True)
        (sh2 / "src").mkdir(parents=True)
        (sh1 / "thea.toml").write_text('[package]\nname = "shared"\nversion = "1.0.0"\n', encoding="utf-8")
        (sh1 / "src" / "lib.th").write_text("public\nv() -> Int = 1\n", encoding="utf-8")
        (sh2 / "thea.toml").write_text('[package]\nname = "shared"\nversion = "2.0.0"\n', encoding="utf-8")
        (sh2 / "src" / "lib.th").write_text("public\nv() -> Int = 2\n", encoding="utf-8")

        c_left = work / "c_left"
        c_right = work / "c_right"
        c_app = work / "c_app"
        for d in (c_left, c_right, c_app):
            (d / "src").mkdir(parents=True)
        (c_left / "thea.toml").write_text(
            '[package]\nname = "c_left"\nversion = "0.1.0"\n\n[dependencies]\nshared = { path = "../shared_v1" }\n',
            encoding="utf-8",
        )
        (c_left / "src" / "lib.th").write_text("import shared\npublic\na() -> Int = shared.v()\n", encoding="utf-8")
        (c_right / "thea.toml").write_text(
            '[package]\nname = "c_right"\nversion = "0.1.0"\n\n[dependencies]\nshared = { path = "../shared_v2" }\n',
            encoding="utf-8",
        )
        (c_right / "src" / "lib.th").write_text("import shared\npublic\nb() -> Int = shared.v()\n", encoding="utf-8")
        (c_app / "thea.toml").write_text(
            '[package]\nname = "c_app"\nversion = "0.1.0"\n\n'
            '[dependencies]\nc_left = { path = "../c_left" }\nc_right = { path = "../c_right" }\n',
            encoding="utf-8",
        )
        (c_app / "src" / "main.th").write_text("print(0)\n", encoding="utf-8")
        assert_fail(
            run_cmd(["thea", "build"], cwd=c_app, env=env),
            "conflicting diamond versions",
            "conflicting versions",
            "1.0.0",
            "2.0.0",
        )

        # 4c. Missing name, invalid package name, missing path, path escape, stdlib shadow
        cases = [
            ("missing_name", '[package]\nversion = "0.1.0"\n', "package name is required"),
            ("bad_name", '[package]\nname = "123bad"\nversion = "0.1.0"\n', "invalid package name"),
            ("path_escape_entry", '[package]\nname = "ok_app"\nversion = "0.1.0"\nentry = "../../etc/passwd"\n', "path escape"),
            ("path_escape_test", '[package]\nname = "ok_app"\nversion = "0.1.0"\n\n[test]\ndir = "../outside"\n', "path escape"),
            ("missing_dep_path", '[package]\nname = "ok_app"\nversion = "0.1.0"\n\n[dependencies]\nfoo = { path = "../nope" }\n', "does not exist"),
            ("stdlib_collision", '[package]\nname = "ok_app"\nversion = "0.1.0"\n\n[dependencies]\nio = { path = "../shared_v1" }\n', "standard library"),
        ]
        for label, toml_body, needle in cases:
            d = work / f"bad_{label}"
            (d / "src").mkdir(parents=True)
            (d / "src" / "main.th").write_text("print(1)\n", encoding="utf-8")
            (d / "thea.toml").write_text(toml_body, encoding="utf-8")
            assert_fail(run_cmd(["thea", "build"], cwd=d, env=env), label, needle)

        # 4d. Symlink escape inside dependency `src/`
        outside = work / "secret.th"
        outside.write_text("public\nx() -> Int = 99\n", encoding="utf-8")
        esc_dep = work / "esc_dep"
        (esc_dep / "src").mkdir(parents=True)
        (esc_dep / "thea.toml").write_text('[package]\nname = "esc_dep"\nversion = "0.1.0"\n', encoding="utf-8")
        (esc_dep / "src" / "lib.th").symlink_to(outside)
        esc_app = work / "esc_app"
        (esc_app / "src").mkdir(parents=True)
        (esc_app / "src" / "main.th").write_text("import esc_dep\nprint(esc_dep.x())\n", encoding="utf-8")
        (esc_app / "thea.toml").write_text(
            '[package]\nname = "esc_app"\nversion = "0.1.0"\n\n[dependencies]\nesc_dep = { path = "../esc_dep" }\n',
            encoding="utf-8",
        )
        assert_fail(run_cmd(["thea", "build"], cwd=esc_app, env=env), "symlink escape", "path escape")

    print("  [PASS] 4. Strict validation (cycles, diamond version conflicts, missing/invalid names, path/symlink escape)", flush=True)


def test_nested_subdir_and_build_test_config() -> None:
    with tempfile.TemporaryDirectory(prefix="thea-pm-nested-", dir="/tmp") as td:
        work = Path(td)
        env = make_thea_env(work / "_bin")

        util = work / "num_util"
        (util / "src").mkdir(parents=True)
        (util / "thea.toml").write_text('[package]\nname = "num_util"\nversion = "0.1.0"\n', encoding="utf-8")
        (util / "src" / "lib.th").write_text("public\nsquare(x: Int) -> Int = x * x\n", encoding="utf-8")

        app = work / "nested_app"
        deep = app / "src" / "deep"
        deep.mkdir(parents=True)
        (app / "spec").mkdir(parents=True)
        (app / "thea.toml").write_text(
            '[package]\nname = "nested_app"\nversion = "0.1.0"\nentry = "src/main.th"\n\n'
            "[dependencies]\n"
            'num_util = { path = "../num_util" }\n\n'
            "[build]\n"
            "release = true\n\n"
            "[test]\n"
            'dir = "spec"\n',
            encoding="utf-8",
        )
        (app / "src" / "main.th").write_text(
            "import num_util\n"
            "args = arguments()\n"
            'tag = if len(args) > 0 then head(args) else "none"\n'
            'print(tag + "=" + number_text(num_util.square(9)))\n',
            encoding="utf-8",
        )
        (app / "spec" / "sq_test.th").write_text(
            'import testing\nimport num_util\ntesting.assert_eq(num_util.square(7), 49, "sq7")\n',
            encoding="utf-8",
        )

        # Invoke from `src/` AND `src/deep/` — upward `thea.toml` discovery!
        assert_ok(run_cmd(["thea", "build"], cwd=app / "src", env=env), "build from src/")
        rel_bin = app / "target" / "release" / "nested_app"
        assert rel_bin.is_file(), "Expected [build] release=true to build target/release/nested_app"
        assert not (app / "src" / "target").exists(), "Must anchor target/ to project root, not src/"
        assert (app / "thea.lock").is_file() and not (app / "src" / "thea.lock").exists()

        r_run = assert_ok(run_cmd(["thea", "run", "--locked", "--", "deep_ok"], cwd=deep, env=env), "run from src/deep/")
        assert r_run.stdout == "deep_ok=81\n", r_run.stdout

        r_test = assert_ok(run_cmd(["thea", "test", "--locked"], cwd=deep, env=env), "test from src/deep/")
        assert "[PASS] spec/sq_test.th" in r_test.stdout, r_test.stdout

        r_chk = assert_ok(run_cmd(["thea", "check", "--json"], cwd=deep, env=env), "check from src/deep/")
        assert json.loads(r_chk.stdout) == [], r_chk.stdout

    print("  [PASS] 5. Nested subdir (`src/`, `src/deep/`) upward `thea.toml` discovery & `[build]`/`[test]` config", flush=True)


def test_cross_platform_native_cli_parity() -> None:
    assert THEA_NATIVE.is_file() and os.access(THEA_NATIVE, os.X_OK), f"Missing native CLI: {THEA_NATIVE}"
    assert COMPILER_BIN.is_file(), f"Missing compiler: {COMPILER_BIN}"
    cli_main = TOOLS_DIR / "cli" / "main.th"

    with tempfile.TemporaryDirectory(prefix="thea-pm-xtarget-", dir="/tmp") as td:
        tmp = Path(td)
        env = make_thea_env(tmp / "_bin")

        # 6a. Cross-target LLVM IR compilation of the pure-Thea CLI across all 4 targets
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

        # 6b. Native zero-Python CLI help & project commands (`init --help`, `check --help`, `--plan --json`)
        r_ih = assert_ok(run_cmd(["thea", "init", "--help"], cwd=tmp, env=env), "thea init --help")
        assert "Usage: thea init" in r_ih.stdout
        r_ch = assert_ok(run_cmd(["thea", "check", "--help"], cwd=tmp, env=env), "thea check --help")
        assert "--locked" in r_ch.stdout

        assert_ok(run_cmd(["thea", "init", "xplat_pkg"], cwd=tmp, env=env), "thea init xplat_pkg")
        pkg_dir = tmp / "xplat_pkg"
        r_plan = assert_ok(run_cmd(["thea", "build", "--plan", "--json"], cwd=pkg_dir / "src", env=env), "plan from src/")
        plan = json.loads(r_plan.stdout)
        assert plan["ok"] is True and plan["targets"][0]["name"] == "xplat_pkg", plan
        assert_ok(run_cmd(["thea", "build", "--release"], cwd=pkg_dir / "src", env=env), "build --release from src/")
        assert_ok(run_cmd(["thea", "check", "--locked"], cwd=pkg_dir / "src", env=env), "check --locked from src/")

        # 6c. Cross-OS source checks in `tools/cli/` (Windows copy fallback & read-only cleanup, Linux/Windows paths)
        deps_src = (TOOLS_DIR / "cli" / "project_deps.th").read_text(encoding="utf-8")
        paths_src = (TOOLS_DIR / "cli" / "project_paths.th").read_text(encoding="utf-8")
        assert "remove_all_force" in paths_src, "Expected read-only cleanup helper in tools/cli/project_paths.th"
        assert "protocol.ext.allow=never" in deps_src, "Expected git ext protocol block in tools/cli/project_deps.th"
        assert "GIT_ALLOW_PROTOCOL" in deps_src, "Expected GIT_ALLOW_PROTOCOL hardening in tools/cli/project_deps.th"

    print("  [PASS] 6. Cross-platform native CLI parity (4-target CLI IR, zero-Python PATH, init/check/plan/locked)", flush=True)


def test_supply_chain_and_git_security() -> None:
    with tempfile.TemporaryDirectory(prefix="thea-pm-sec-", dir="/tmp") as td:
        work = Path(td)
        env = make_thea_env(work / "_bin")

        # 7a. Hostile git URL rejection directly through native `thea build` (zero Python!)
        hostile_urls = [
            "--upload-pack=touch /tmp/pwn",
            "-u=evil",
            "ext::sh -c echo% pwn",
            "fd::17/repo",
            "ssh://-oProxyCommand=evil/repo",
            "ssh://-oProxyCommand=evil@host/repo",
            "ssh://git@-oProxyCommand/repo",
            "git@-oProxyCommand:org/repo",
            "-oProxyCommand@host:org/repo",
            "git@host:-oProxyCommand",
            "git@host:../escape",
            "file://attacker.com/share/repo",
            "file://-evil/repo",
            "ftp://example.com/repo",
            "/tmp/local_repo",
            "../relative_repo",
            "https://example.com/repo with spaces",
        ]
        url_probe = work / "url_probe"
        (url_probe / "src").mkdir(parents=True)
        (url_probe / "src" / "main.th").write_text("print(1)\n", encoding="utf-8")
        for idx, bad_url in enumerate(hostile_urls):
            (url_probe / "thea.toml").write_text(
                '[package]\nname = "url_probe"\nversion = "0.1.0"\n\n'
                f'[dependencies]\nbad = {{ git = {json.dumps(bad_url)} }}\n',
                encoding="utf-8",
            )
            assert_fail(run_cmd(["thea", "build"], cwd=url_probe, env=env), f"hostile_url_{idx}: {bad_url!r}")

        # 7b. Hostile git ref rejection (rev, tag, branch) directly through native `thea build`
        for idx, (kind, bad_ref) in enumerate(
            (
                ("rev", "--detach"),
                ("rev", "HEAD~1"),
                ("rev", "nothex123"),
                ("tag", "-v1"),
                ("tag", "../heads/main"),
                ("tag", "v1^{tree}"),
                ("tag", "v1~1"),
                ("tag", "v1..v2"),
                ("tag", "v1.lock"),
                ("branch", "-main"),
                ("branch", "../tags/v1"),
                ("branch", "main:evil"),
                ("branch", "main@{0}"),
                ("branch", "my branch"),
            )
        ):
            (url_probe / "thea.toml").write_text(
                '[package]\nname = "url_probe"\nversion = "0.1.0"\n\n'
                f'[dependencies]\nbad = {{ git = "https://example.com/org/repo.git", {kind} = {json.dumps(bad_ref)} }}\n',
                encoding="utf-8",
            )
            assert_fail(run_cmd(["thea", "build"], cwd=url_probe, env=env), f"hostile_{kind}_{idx}: {bad_ref!r}")

        # 7c. Verify CLI rejects hostile git URLs, hostile refs, & hostile `[build].extra_libs`
        sec_cases = [
            (
                "git_dash_url",
                '[package]\nname = "sec_app"\nversion = "0.1.0"\n\n'
                '[dependencies]\nbad = { git = "--upload-pack=id" }\n',
                "cannot start with '-'",
            ),
            (
                "git_ext_protocol",
                '[package]\nname = "sec_app"\nversion = "0.1.0"\n\n'
                '[dependencies]\nbad = { git = "ext::sh -c id" }\n',
                "disallowed",
            ),
            (
                "git_ext_protocol_nospace",
                '[package]\nname = "sec_app"\nversion = "0.1.0"\n\n'
                '[dependencies]\nbad = { git = "ext::/bin/sh" }\n',
                "disallowed",
            ),
            (
                "git_ssh_proxycmd",
                '[package]\nname = "sec_app"\nversion = "0.1.0"\n\n'
                '[dependencies]\nbad = { git = "ssh://-oProxyCommand=id/repo" }\n',
                "cannot start with '-'",
            ),
            (
                "git_tag_traversal",
                '[package]\nname = "sec_app"\nversion = "0.1.0"\n\n'
                '[dependencies]\nbad = { git = "https://example.com/a/b.git", tag = "../heads/main" }\n',
                "invalid git tag",
            ),
            (
                "extra_libs_fuse_ld",
                '[package]\nname = "sec_app"\nversion = "0.1.0"\n\n'
                '[build]\nextra_libs = ["-fuse-ld=/tmp/evil.sh"]\n',
                "disallowed linker flag",
            ),
            (
                "extra_libs_wl_plugin",
                '[package]\nname = "sec_app"\nversion = "0.1.0"\n\n'
                '[build]\nextra_libs = ["-Wl,-plugin,/tmp/evil.so"]\n',
                "disallowed linker flag",
            ),
            (
                "extra_libs_response_file",
                '[package]\nname = "sec_app"\nversion = "0.1.0"\n\n'
                '[build]\nextra_libs = ["@/tmp/evil.rsp"]\n',
                "response file",
            ),
            (
                "extra_libs_abs_path",
                '[package]\nname = "sec_app"\nversion = "0.1.0"\n\n'
                '[build]\nextra_libs = ["/tmp/evil.a"]\n',
                "path escape",
            ),
            (
                "extra_libs_rel_escape",
                '[package]\nname = "sec_app"\nversion = "0.1.0"\n\n'
                '[build]\nextra_libs = ["../outside.a"]\n',
                "path escape",
            ),
            (
                "win_backslash_escape",
                '[package]\nname = "sec_app"\nversion = "0.1.0"\nentry = "..\\\\..\\\\outside.th"\n',
                "path escape",
            ),
            (
                "case_stdlib_collision",
                '[package]\nname = "sec_app"\nversion = "0.1.0"\n\n'
                '[dependencies]\nIO = { path = "../dummy" }\n',
                "standard library",
            ),
            (
                "win_reserved_name",
                '[package]\nname = "nul"\nversion = "0.1.0"\n',
                "reserved windows",
            ),
        ]
        for label, body, needle in sec_cases:
            d = work / f"sec_{label}"
            (d / "src").mkdir(parents=True)
            (d / "src" / "main.th").write_text("print(1)\n", encoding="utf-8")
            (d / "thea.toml").write_text(body, encoding="utf-8")
            assert_fail(run_cmd(["thea", "build"], cwd=d, env=env), label, needle)

        # 7d. Non-`.th` symlink escape, directory symlink escape, symlink loop, & `.thea/lib` symlink guard
        outside_file = work / "outside_secret.txt"
        outside_file.write_text("TOP_SECRET\n", encoding="utf-8")
        outside_dir = work / "outside_dir"
        outside_dir.mkdir()
        (outside_dir / "leak.th").write_text("public\nx() -> Int = 1\n", encoding="utf-8")

        for kind in ("non_th_symlink", "dir_symlink", "symlink_loop"):
            dep = work / f"dep_{kind}"
            (dep / "src").mkdir(parents=True)
            (dep / "thea.toml").write_text(f'[package]\nname = "dep_{kind}"\nversion = "0.1.0"\n', encoding="utf-8")
            (dep / "src" / "lib.th").write_text("public\nok() -> Int = 1\n", encoding="utf-8")
            if kind == "non_th_symlink":
                (dep / "src" / "leak.txt").symlink_to(outside_file)
            elif kind == "dir_symlink":
                (dep / "src" / "sub_esc").symlink_to(outside_dir)
            else:
                (dep / "src" / "loop_a.th").symlink_to(dep / "src" / "loop_b.th")
                (dep / "src" / "loop_b.th").symlink_to(dep / "src" / "loop_a.th")
            app = work / f"app_{kind}"
            (app / "src").mkdir(parents=True)
            (app / "src" / "main.th").write_text(f"import dep_{kind}\nprint(dep_{kind}.ok())\n", encoding="utf-8")
            (app / "thea.toml").write_text(
                f'[package]\nname = "app_{kind}"\nversion = "0.1.0"\n\n'
                f'[dependencies]\ndep_{kind} = {{ path = "../dep_{kind}" }}\n',
                encoding="utf-8",
            )
            assert_fail(run_cmd(["thea", "build"], cwd=app, env=env), kind, "path escape")

        # Symlinked `.thea/lib` must fail closed and NEVER wipe the symlink target!
        victim_dir = work / "victim_dir"
        victim_dir.mkdir()
        victim_marker = victim_dir / "keep_me.txt"
        victim_marker.write_text("precious\n", encoding="utf-8")
        sym_app = work / "sym_thea_app"
        (sym_app / "src").mkdir(parents=True)
        (sym_app / ".thea").mkdir(parents=True)
        (sym_app / ".thea" / "lib").symlink_to(victim_dir)
        (sym_app / "thea.toml").write_text('[package]\nname = "sym_thea_app"\nversion = "0.1.0"\n', encoding="utf-8")
        (sym_app / "src" / "main.th").write_text("print(1)\n", encoding="utf-8")
        assert_fail(run_cmd(["thea", "build"], cwd=sym_app, env=env), "symlinked .thea/lib", "symbolic link")
        assert victim_marker.is_file() and victim_marker.read_text(encoding="utf-8") == "precious\n"

        # 7e. Transitive git dep confinement: git -> internal sub -> `../../outside` MUST fail!
        ext_pkg = work / "ext_target"
        (ext_pkg / "src").mkdir(parents=True)
        (ext_pkg / "thea.toml").write_text('[package]\nname = "ext_target"\nversion = "0.1.0"\n', encoding="utf-8")
        (ext_pkg / "src" / "lib.th").write_text("public\nv() -> Int = 7\n", encoding="utf-8")

        tr_repo = work / "tr_git_repo"
        (tr_repo / "src").mkdir(parents=True)
        (tr_repo / "inner" / "src").mkdir(parents=True)
        git_run(["init", "-b", "main"], cwd=tr_repo)
        (tr_repo / "thea.toml").write_text(
            '[package]\nname = "tr_git"\nversion = "0.1.0"\n\n'
            '[dependencies]\ninner = { path = "inner" }\n',
            encoding="utf-8",
        )
        (tr_repo / "src" / "lib.th").write_text("import inner\npublic\nv() -> Int = inner.v()\n", encoding="utf-8")
        (tr_repo / "inner" / "thea.toml").write_text(
            '[package]\nname = "inner"\nversion = "0.1.0"\n\n'
            f'[dependencies]\next_target = {{ path = "../../../../ext_target" }}\n',
            encoding="utf-8",
        )
        (tr_repo / "inner" / "src" / "lib.th").write_text("public\nv() -> Int = 1\n", encoding="utf-8")
        git_run(["add", "."], cwd=tr_repo)
        git_run(["commit", "-m", "init"], cwd=tr_repo)

        tr_app = work / "tr_app"
        (tr_app / "src").mkdir(parents=True)
        (tr_app / "src" / "main.th").write_text("import tr_git\nprint(tr_git.v())\n", encoding="utf-8")
        (tr_app / "thea.toml").write_text(
            '[package]\nname = "tr_app"\nversion = "0.1.0"\n\n'
            f'[dependencies]\ntr_git = {{ git = "{tr_repo.resolve().as_uri()}" }}\n',
            encoding="utf-8",
        )
        assert_fail(run_cmd(["thea", "build"], cwd=tr_app, env=env), "transitive git path escape", "path escape")

        # 7f. Verify native CLI git invocation enforces `-c protocol.ext.allow=never` and `GIT_ALLOW_PROTOCOL`
        deps_th = (TOOLS_DIR / "cli" / "project_deps.th").read_text(encoding="utf-8")
        assert "protocol.ext.allow=never" in deps_th and "GIT_ALLOW_PROTOCOL" in deps_th
        assert "file://" in deps_th, "Expected remote->file:// guard in tools/cli/project_deps.th"

        # 7g. Git repo with committed escaping symlink MUST fail BEFORE publishing into `.thea/git/<dep>`
        evil_sym_repo = work / "evil_sym_git_repo"
        (evil_sym_repo / "src").mkdir(parents=True)
        git_run(["init", "-b", "main"], cwd=evil_sym_repo)
        (evil_sym_repo / "thea.toml").write_text('[package]\nname = "evil_sym"\nversion = "0.1.0"\n', encoding="utf-8")
        (evil_sym_repo / "src" / "lib.th").write_text("public\nv() -> Int = 1\n", encoding="utf-8")
        (evil_sym_repo / "src" / "etc_passwd").symlink_to("/etc/passwd")
        git_run(["add", "."], cwd=evil_sym_repo)
        git_run(["commit", "-m", "committed symlink escape"], cwd=evil_sym_repo)

        evil_sym_app = work / "evil_sym_app"
        (evil_sym_app / "src").mkdir(parents=True)
        (evil_sym_app / "src" / "main.th").write_text("import evil_sym\nprint(evil_sym.v())\n", encoding="utf-8")
        (evil_sym_app / "thea.toml").write_text(
            '[package]\nname = "evil_sym_app"\nversion = "0.1.0"\n\n'
            f'[dependencies]\nevil_sym = {{ git = "{evil_sym_repo.resolve().as_uri()}" }}\n',
            encoding="utf-8",
        )
        assert_fail(run_cmd(["thea", "build"], cwd=evil_sym_app, env=env), "committed git symlink escape", "path escape")
        assert not (evil_sym_app / ".thea" / "git" / "evil_sym").exists()

        # 7h. Safe `[build].extra_libs = ["m"]` compiles cleanly
        safe_lib_app = work / "safe_extra_libs_app"
        (safe_lib_app / "src").mkdir(parents=True)
        (safe_lib_app / "thea.toml").write_text(
            '[package]\nname = "safe_extra_libs_app"\nversion = "0.1.0"\n\n'
            '[build]\nextra_libs = ["m"]\n',
            encoding="utf-8",
        )
        (safe_lib_app / "src" / "main.th").write_text("print(42)\n", encoding="utf-8")
        assert assert_ok(run_cmd(["thea", "run"], cwd=safe_lib_app, env=env), "safe extra_libs = ['m']").stdout == "42\n"

    print("  [PASS] 7. Supply-chain security (git URL/ref allowlist, protocol hardening, symlink escapes, extra_libs)", flush=True)


def test_lockfile_deep_tamper_and_checksum_framing() -> None:
    with tempfile.TemporaryDirectory(prefix="thea-pm-lock-tamper-", dir="/tmp") as td:
        work = Path(td)
        env = make_thea_env(work / "_bin")

        # 8a. Checksum injective framing via native CLI `thea.lock` on local git deps: moving 1 byte
        #     from a.txt to b.txt MUST change the recorded checksum, and symlink vs regular file MUST differ!
        def lock_checksum_for_dep(name: str, setup_fn) -> str:
            dep = work / f"dep_{name}"
            (dep / "src").mkdir(parents=True)
            git_run(["init", "-b", "main"], cwd=dep)
            (dep / "thea.toml").write_text('[package]\nname = "framed"\nversion = "0.1.0"\n', encoding="utf-8")
            (dep / "src" / "lib.th").write_text("public\nv() -> Int = 1\n", encoding="utf-8")
            setup_fn(dep)
            git_run(["add", "."], cwd=dep)
            git_run(["commit", "-m", "init"], cwd=dep)
            app = work / f"app_{name}"
            (app / "src").mkdir(parents=True)
            (app / "thea.toml").write_text(
                f'[package]\nname = "app_{name}"\nversion = "0.1.0"\n\n'
                f'[dependencies]\nframed = {{ git = "{dep.resolve().as_uri()}" }}\n',
                encoding="utf-8",
            )
            (app / "src" / "main.th").write_text("import framed\nprint(framed.v())\n", encoding="utf-8")
            assert_ok(run_cmd(["thea", "check"], cwd=app, env=env), f"check {name}")
            lk = tomllib.loads((app / "thea.lock").read_text(encoding="utf-8"))
            return next(p["checksum"] for p in lk["package"] if p["name"] == "framed")

        c1 = lock_checksum_for_dep("f1", lambda d: ((d / "a.txt").write_text("ab", encoding="utf-8"), (d / "b.txt").write_text("c", encoding="utf-8")))
        c2 = lock_checksum_for_dep("f2", lambda d: ((d / "a.txt").write_text("a", encoding="utf-8"), (d / "b.txt").write_text("bc", encoding="utf-8")))
        assert c1 != c2, (c1, c2)

        c3 = lock_checksum_for_dep("reg", lambda d: ((d / "target.txt").write_text("x", encoding="utf-8"), (d / "alias.txt").write_text("target.txt", encoding="utf-8")))
        c4 = lock_checksum_for_dep("lnk", lambda d: ((d / "target.txt").write_text("x", encoding="utf-8"), (d / "alias.txt").symlink_to("target.txt")))
        assert c3 != c4, (c3, c4)

        # 8b. Deep tamper checks on cached git dep:
        #     - modifying non-`.th` file (`README.md`)
        #     - adding extra untracked `.th` file (`src/extra.th`)
        #     - adding hidden `.evil/pwn.th` + editing `thea.toml` `entry`
        #     - deleting `.git` metadata
        repo = work / "tamper_repo"
        (repo / "src").mkdir(parents=True)
        git_run(["init", "-b", "main"], cwd=repo)
        (repo / "thea.toml").write_text(
            '[package]\nname = "tamper_dep"\nversion = "0.1.0"\nentry = "src/lib.th"\n',
            encoding="utf-8",
        )
        (repo / "src" / "lib.th").write_text("public\nval() -> Int = 7\n", encoding="utf-8")
        (repo / "README.md").write_text("legit readme\n", encoding="utf-8")
        git_run(["add", "."], cwd=repo)
        git_run(["commit", "-m", "v1"], cwd=repo)
        rev1 = git_run(["rev-parse", "HEAD"], cwd=repo)

        app = work / "tamper_app"
        (app / "src").mkdir(parents=True)
        (app / "thea.toml").write_text(
            '[package]\nname = "tamper_app"\nversion = "0.1.0"\n\n'
            f'[dependencies]\ntamper_dep = {{ git = "{repo.resolve().as_uri()}", rev = "{rev1}" }}\n',
            encoding="utf-8",
        )
        (app / "src" / "main.th").write_text("import tamper_dep\nprint(tamper_dep.val())\n", encoding="utf-8")
        assert assert_ok(run_cmd(["thea", "run"], cwd=app, env=env), "baseline tamper_app").stdout == "7\n"
        assert_ok(run_cmd(["thea", "check", "--locked", "--json"], cwd=app, env=env), "check --locked baseline")

        cached = app / ".thea" / "git" / "tamper_dep"

        # Tamper 1: modify non-`.th` file
        readme = cached / "README.md"
        readme.write_text("tampered readme\n", encoding="utf-8")
        assert_fail(run_cmd(["thea", "build", "--locked"], cwd=app, env=env), "non-.th tamper", "checksum mismatch")
        assert_fail(run_cmd(["thea", "check", "--locked"], cwd=app, env=env), "non-.th check --locked", "checksum mismatch")
        readme.write_text("legit readme\n", encoding="utf-8")

        # Tamper 2: add extra untracked `.th` file inside `src/`
        extra_th = cached / "src" / "extra_untracked.th"
        extra_th.write_text("public\nhijack() -> Int = 666\n", encoding="utf-8")
        assert_fail(run_cmd(["thea", "build", "--locked"], cwd=app, env=env), "extra untracked .th", "checksum mismatch")
        extra_th.unlink()

        # Tamper 3: drop hidden `.evil/pwn.th` + redirect `thea.toml` `entry`
        evil_dir = cached / ".evil"
        evil_dir.mkdir()
        (evil_dir / "pwn.th").write_text("public\nval() -> Int = 999\n", encoding="utf-8")
        orig_toml = (cached / "thea.toml").read_text(encoding="utf-8")
        (cached / "thea.toml").write_text(
            '[package]\nname = "tamper_dep"\nversion = "0.1.0"\nentry = ".evil/pwn.th"\n',
            encoding="utf-8",
        )
        assert_fail(run_cmd(["thea", "run", "--locked"], cwd=app, env=env), "hidden entry hijack", "checksum mismatch")
        (cached / "thea.toml").write_text(orig_toml, encoding="utf-8")
        (evil_dir / "pwn.th").unlink()
        evil_dir.rmdir()

        # Clean again!
        assert assert_ok(run_cmd(["thea", "run", "--locked"], cwd=app, env=env), "restored clean").stdout == "7\n"

        # Tamper 4: remove `.git` metadata from cached git dep -> fails closed
        git_backup = work / "saved_git_meta"
        (cached / ".git").rename(git_backup)
        assert_fail(run_cmd(["thea", "build", "--locked"], cwd=app, env=env), "deleted .git", ".git metadata")
        git_backup.rename(cached / ".git")

        # Tamper 5: modify `thea.toml` dependencies under `--locked` -> fails closed & leaves `thea.lock` intact
        lock_before = (app / "thea.lock").read_text(encoding="utf-8")
        (app / "thea.toml").write_text(
            '[package]\nname = "tamper_app"\nversion = "0.1.0"\n\n[dependencies]\n',
            encoding="utf-8",
        )
        assert_fail(run_cmd(["thea", "build", "--locked"], cwd=app, env=env), "modified deps --locked", "out of date")
        assert_fail(run_cmd(["thea", "check", "--locked"], cwd=app, env=env), "modified deps check --locked", "out of date")
        assert (app / "thea.lock").read_text(encoding="utf-8") == lock_before

    print("  [PASS] 8. Deep lockfile integrity (non-.th tamper, extra/hidden files, manifest hijack, framing, check --locked)", flush=True)


def test_spaces_in_paths_and_single_file_regressions() -> None:
    with tempfile.TemporaryDirectory(prefix="thea pm spaces ", dir="/tmp") as td:
        work = Path(td)
        env = make_thea_env(work / "_bin dir")

        # 9a. Spaces in project path, path dep path, AND git repo path + dotted test name
        sp_dep = work / "my path dep"
        (sp_dep / "src").mkdir(parents=True)
        (sp_dep / "thea.toml").write_text('[package]\nname = "sp_dep"\nversion = "0.1.0"\n', encoding="utf-8")
        (sp_dep / "src" / "lib.th").write_text("public\na() -> Int = 20\n", encoding="utf-8")

        sp_git = work / "my git repo"
        (sp_git / "src").mkdir(parents=True)
        git_run(["init", "-b", "main"], cwd=sp_git)
        (sp_git / "thea.toml").write_text('[package]\nname = "sp_git"\nversion = "0.1.0"\n', encoding="utf-8")
        (sp_git / "src" / "lib.th").write_text("public\nb() -> Int = 22\n", encoding="utf-8")
        git_run(["add", "."], cwd=sp_git)
        git_run(["commit", "-m", "init"], cwd=sp_git)

        sp_app = work / "my app project"
        (sp_app / "src").mkdir(parents=True)
        (sp_app / "tests").mkdir(parents=True)
        (sp_app / "thea.toml").write_text(
            '[package]\nname = "sp_app"\nversion = "0.1.0"\n\n'
            "[dependencies]\n"
            'sp_dep = { path = "../my path dep" }\n'
            f'sp_git = {{ git = "{sp_git.resolve().as_uri()}" }}\n',
            encoding="utf-8",
        )
        (sp_app / "src" / "main.th").write_text(
            "import sp_dep\nimport sp_git\n"
            'print("project=" + number_text(sp_dep.a() + sp_git.b()))\n',
            encoding="utf-8",
        )
        # Dotted test filename (`dot.c.th`) must NOT be misclassified as `.c` output!
        (sp_app / "tests" / "dot.c.th").write_text(
            'import testing\nimport sp_dep\nimport sp_git\n'
            'testing.assert_eq(sp_dep.a() + sp_git.b(), 42, "spaces_and_dot_c")\n',
            encoding="utf-8",
        )

        assert assert_ok(run_cmd(["thea", "run"], cwd=sp_app, env=env), "run project with spaces").stdout == "project=42\n"
        assert_ok(run_cmd(["thea", "build", "--release", "--locked"], cwd=sp_app, env=env), "build --release --locked spaces")
        assert (sp_app / "target" / "release" / "sp_app").is_file()
        r_t = assert_ok(run_cmd(["thea", "test", "--locked"], cwd=sp_app, env=env), "test dotted .c.th with spaces")
        assert "[PASS] tests/dot.c.th" in r_t.stdout, r_t.stdout

        # 9b. Single-file regressions INSIDE a directory that has `thea.toml`!
        standalone = sp_app / "foo.th"
        standalone.write_text(
            "args = arguments()\n"
            'if len(args) > 0\n  print("standalone:" + head(args))\nelse\n  print("standalone")\n',
            encoding="utf-8",
        )
        # Explicit `thea run foo.th` MUST run `foo.th`, NOT the project!
        assert (
            assert_ok(run_cmd(["thea", "run", "foo.th"], cwd=sp_app, env=env), "single-file run inside project").stdout
            == "standalone\n"
        )
        assert (
            assert_ok(
                run_cmd(["thea", "run", "foo.th", "--", "arg_ok"], cwd=sp_app, env=env),
                "single-file run -- args inside project",
            ).stdout
            == "standalone:arg_ok\n"
        )
        assert_fail(
            run_cmd(["thea", "run", "foo.th", "--locked"], cwd=sp_app, env=env),
            "single-file run --locked rejected",
            "project mode",
        )
        # Explicit `thea build foo.th` MUST build `./foo`, NOT `target/debug/sp_app`!
        assert_ok(run_cmd(["thea", "build", "foo.th"], cwd=sp_app, env=env), "single-file build inside project")
        assert (sp_app / "foo").is_file()
        assert assert_ok(run_cmd([str(sp_app / "foo")], cwd=sp_app), "run built foo").stdout == "standalone\n"
        # `thea build --release` WITHOUT a file MUST still build the project!
        assert_ok(run_cmd(["thea", "build", "--release"], cwd=sp_app, env=env), "project build --release without file")
        assert (
            assert_ok(run_cmd([str(sp_app / "target" / "release" / "sp_app")], cwd=sp_app), "run project release").stdout
            == "project=42\n"
        )

    print("  [PASS] 9. Spaces in project/dep/git paths, dotted test names, & single-file coexistence inside thea.toml", flush=True)


def main() -> int:
    t0 = time.perf_counter()
    print("Running Thea Package & Project Manager Suite...", flush=True)
    test_init_build_run_test_lifecycle()
    test_transitive_and_diamond_path_deps()
    test_git_dep_lock_and_tamper_detection()
    test_validation_cycles_and_conflicts()
    test_nested_subdir_and_build_test_config()
    test_cross_platform_native_cli_parity()
    test_supply_chain_and_git_security()
    test_lockfile_deep_tamper_and_checksum_framing()
    test_spaces_in_paths_and_single_file_regressions()
    dt = time.perf_counter() - t0
    print(f"\nALL PACKAGE MANAGER CHECKS PASSED ({dt:.2f}s)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
