#!/usr/bin/env python3
"""Mock native hosts to verify lean zero-Python `bin/thea` launcher & Make dispatch."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parents[2]


def executable(path: Path, source: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    path.chmod(0o755)


def main() -> None:
    make = shutil.which("make")
    if make is None:
        raise RuntimeError("launcher tests require make")
    checks = 0
    with tempfile.TemporaryDirectory(prefix="thea-launcher-bootstrap-") as directory:
        workspace = Path(directory)
        bin_dir = workspace / "bin"
        mocks = workspace / "mocks"
        bin_dir.mkdir()
        mocks.mkdir()
        (workspace / "tools").mkdir()
        (workspace / "tools/linux_recovery_host.py").write_text("# recovery sentinel\n", encoding="utf-8")
        marker = workspace / "python-was-invoked"
        executable(mocks / "python3", '#!/bin/sh\nprintf "<%s>\\n" "$@" > "$RECOVERY_MARKER"\nexit 97\n')
        executable(mocks / "uname", '''#!/bin/sh
case "$1" in
  -s) printf '%s\n' "$MOCK_HOST_OS" ;;
  -m) printf '%s\n' "$MOCK_HOST_ARCH" ;;
  *) exit 98 ;;
esac
''')
        launcher = bin_dir / "thea"
        shutil.copy2(ROOT / "bin/thea", launcher)
        source = workspace / "example.th"
        source.write_text("print(1)\n", encoding="utf-8")

        environment = dict(os.environ)
        for key in ("MAKEFLAGS", "MFLAGS", "MAKELEVEL", "THEA_LIBRARY_ROOT",
                    "THEA_NO_CACHE", "THEA_KEEP_DEVICE_BUILD"):
            environment.pop(key, None)
        environment.update(
            PATH=f"{mocks}{os.pathsep}{environment['PATH']}",
            RECOVERY_MARKER=str(marker),
            MOCK_HOST_OS="Linux",
            MOCK_HOST_ARCH="x86_64",
        )

        def expect(command: list[str], status: int, *, stdout: str = "",
                   stderr: str = "", partial: bool = False) -> subprocess.CompletedProcess[str]:
            nonlocal checks
            result = subprocess.run(command, cwd=ROOT, env=environment,
                                    text=True, capture_output=True, timeout=15)
            assert result.returncode == status, (command, result)
            if partial:
                assert stdout in result.stdout and stderr in result.stderr, (command, result)
            else:
                assert result.stdout == stdout and result.stderr == stderr, (command, result)
            checks += 1
            return result

        # 1. Missing native CLI binary fails cleanly on all supported hosts with ZERO Python invocation
        for host_os, host_arch, os_sub in (
            ("Linux", "x86_64", "linux"),
            ("Linux", "aarch64", "linux"),
            ("Darwin", "arm64", "mac"),
        ):
            environment.update(MOCK_HOST_OS=host_os, MOCK_HOST_ARCH=host_arch)
            expected_err = (
                f"thea: native CLI binary is missing "
                f"({(workspace / 'build' / os_sub / 'thea').resolve()}); "
                f"run make or bin/thea bootstrap\n"
            )
            for cmd_args in (
                ["--version"],
                ["check", str(source)],
                ["run", str(source)],
                ["build", str(source)],
            ):
                expect([str(launcher), *cmd_args], 1, stderr=expected_err)
        assert not marker.exists(), "public launcher invoked Python when native CLI was missing"

        # 2. Available native CLI binary (`build/<os>/thea`) is exec'd directly, preserving argv & exit code
        for host_os, host_arch, os_sub in (
            ("Linux", "x86_64", "linux"),
            ("Linux", "aarch64", "linux"),
            ("Darwin", "arm64", "mac"),
        ):
            environment.update(MOCK_HOST_OS=host_os, MOCK_HOST_ARCH=host_arch)
            native_cli = workspace / "build" / os_sub / "thea"
            executable(native_cli, '#!/bin/sh\nprintf "<%s>\\n" "$@"\nexit 23\n')
            expect(
                [str(launcher), "run", "--release", str(source), "--", "arg with spaces", ""],
                23,
                stdout=f"<run>\n<--release>\n<{source}>\n<-->\n<arg with spaces>\n<>\n",
            )
            # Symlinked launcher resolves through symlink cleanly
            sym_link = workspace / f"sym-{os_sub}-thea"
            sym_link.symlink_to(launcher)
            expect([str(sym_link), "--version"], 23, stdout="<--version>\n")
            sym_link.unlink()
            # Copied `build/thea` also finds `build/<os>/thea`
            build_copy = workspace / "build" / "thea"
            shutil.copy2(launcher, build_copy)
            expect([str(build_copy), "doctor", "--json"], 23, stdout="<doctor>\n<--json>\n")
            build_copy.unlink()
            native_cli.unlink()
        assert not marker.exists(), "native CLI dispatch unexpectedly invoked Python"

        # 3. Explicit `bin/thea bootstrap` dispatches to `python3 tools/build_{linux,macos}.py --self-host`
        for host_os, host_arch, script_name in (
            ("Linux", "x86_64", "build_linux.py"),
            ("Linux", "aarch64", "build_linux.py"),
            ("Darwin", "arm64", "build_macos.py"),
        ):
            environment.update(MOCK_HOST_OS=host_os, MOCK_HOST_ARCH=host_arch)
            build_py = workspace / "tools" / script_name
            build_py.write_text("# mock build script\n", encoding="utf-8")
            if marker.exists():
                marker.unlink()
            expect([str(launcher), "bootstrap", "--force-runtime"], 97)
            assert marker.exists(), f"bootstrap did not invoke python3 for {host_os}/{host_arch}"
            recorded = marker.read_text(encoding="utf-8")
            assert recorded == f"<{build_py.resolve()}>\n<--self-host>\n<--force-runtime>\n", repr(recorded)
            build_py.unlink()
            marker.unlink()

        # Check every native goal, including combined goals and the default.
        native_goals = ("all", "self-host", "native-fixed-point", "install", "check-examples",
                        "test", "test-examples", "test-mica", "test-model-checker", "test-gpu")
        base = [make, "--no-print-directory", "-n", "-B"]
        for host_os, host_arch, driver in (
            ("Linux", "x86_64", "build_linux.py"),
            ("Linux", "aarch64", "build_linux.py"),
            ("Darwin", "arm64", "build_macos.py"),
        ):
            environment.update(MOCK_HOST_OS=host_os, MOCK_HOST_ARCH=host_arch)
            for goals in ((), native_goals):
                expect([*base, *goals], 0, stdout=f"tools/{driver} --self-host", partial=True)

        # Housekeeping and launcher tests also work without a native backend.
        for host_os, host_arch in (("Linux", "riscv64"), ("Darwin", "x86_64"), ("FreeBSD", "riscv64")):
            environment.update(MOCK_HOST_OS=host_os, MOCK_HOST_ARCH=host_arch)
            for command in ("check", "bootstrap"):
                expect([str(launcher), command, str(source)], 1,
                       stderr=f"thea: unsupported host {host_os}/{host_arch}; native backends exist for Darwin/arm64, Linux/x86_64, and Linux/aarch64\n")
            expect([*base, "clean", "uninstall", "test-launcher"], 0,
                   stdout="tests/cli/launcher.py", partial=True)
            for goals in ((), ("clean", "all"), *((goal,) for goal in native_goals)):
                expect([*base, *goals], 2, stderr="native LLVM build requires", partial=True)
        assert not marker.exists(), "Make dry run or unsupported host path invoked Python"

    print(f"ok  launcher bootstrap: {checks} zero-Python mock-host dispatch and Make goal checks")


if __name__ == "__main__":
    main()
