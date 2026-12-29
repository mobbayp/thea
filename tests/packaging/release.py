#!/usr/bin/env python3
"""Comprehensive Release Packaging & Cross-OS CI Workflow Verification Suite.

Verifies:
  1. All four GitHub Actions workflows (`.github/workflows/linux.yml`,
     `.github/workflows/macos.yml`,
     `.github/workflows/windows.yml`, `.github/workflows/release.yml`):
       - Strict YAML syntax parsing (zero syntax errors)
       - Least-privilege `permissions` (`contents: read` everywhere; `contents: write`
         ONLY on `release.yml`'s `publish` job)
       - Triggers (`push`, `pull_request`, `workflow_dispatch`, tag `v*`)
       - Guarded concurrency (`cancel-in-progress: ${{ github.ref != 'refs/heads/main' }}`
         on CI workflows; `cancel-in-progress: false` on releases)
       - Pinned LLVM 23 toolchains & SHA-256 verification digests
       - All required self-host builds, tests, matrix targets, `SHA256SUMS.txt`, and
         `softprops/action-gh-release` publishing
  2. Live `tools/package_release.py --version 0.1.0 --verify` on host:
       - Bit-for-bit reproducible identical SHA-256 & byte size across 2 consecutive runs
       - Deterministic tar/gzip metadata (sorted entries, uid=0/gid=0, mtime=0,
         normalized `0755`/`0644` modes, zero symlinks/hardlinks)
       - Archive paths, payloads and metadata contain no private paths or build intermediates.
       - Isolated `/tmp` unpack + `./tools/install.sh` + global `thea` verification:
         `thea --version`, `thea doctor --json` (`healthy: true`, `125` stdlib modules,
         all paths inside `/tmp`), `thea check --json`, `thea run`, `thea build --release`,
         and stdlib-importing compilation with ZERO access to the source repository
  3. Hard denylist fail-loudly assertions against synthetic private/forbidden paths.
  4. Windows `.zip` packaging dry/unit checks (synthetic `build/win/` with decoy
     forbidden files): reproducible identical SHA-256 across 2 runs, `bin/thea.cmd`,
     `tools/windows_utf8.manifest`, normalized DOS timestamps & permissions, zero leaks.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[2]
TOOLS_DIR = ROOT / "tools"
WORKFLOWS_DIR = ROOT / ".github" / "workflows"
PACKAGER = TOOLS_DIR / "package_release.py"

if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import package_release as pr  # noqa: E402


# ----------------------------------------------------------------------------
# Strict YAML parser (PyYAML -> Ruby Psych -> pure-Python subset fallback)
# ----------------------------------------------------------------------------
def _parse_yaml_scalar(raw: str) -> object:
    val = raw.strip()
    if val == "":
        return ""
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        quote = val[0]
        inner = val[1:-1]
        if quote == "'":
            return inner.replace("''", "'")
        return bytes(inner, "utf-8").decode("unicode_escape")
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_parse_yaml_scalar(part) for part in inner.split(",")]
    if val == "true":
        return True
    if val == "false":
        return False
    if val in ("null", "~"):
        return None
    if re.fullmatch(r"-?[0-9]+", val):
        return int(val)
    return val


def _strip_yaml_comment(line: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx].rstrip()
    return line.rstrip()


def _pure_python_yaml_load(text: str) -> dict:
    """Minimal indentation-aware YAML parser for GitHub Actions workflows (zero third-party deps)."""
    lines = text.splitlines()
    n = len(lines)

    def next_significant(i: int) -> int:
        while i < n:
            stripped = _strip_yaml_comment(lines[i])
            if stripped.strip():
                return i
            i += 1
        return n

    def indent_of(line: str) -> int:
        if "\t" in line[: len(line) - len(line.lstrip(" \t"))]:
            raise ValueError(f"Tab indentation forbidden in YAML: {line!r}")
        return len(line) - len(line.lstrip(" "))

    def parse_block_scalar(start: int, parent_indent: int) -> tuple[str, int]:
        out: list[str] = []
        i = start
        block_indent: int | None = None
        while i < n:
            raw = lines[i]
            if not raw.strip():
                out.append("")
                i += 1
                continue
            ind = indent_of(raw)
            if ind <= parent_indent:
                break
            if block_indent is None:
                block_indent = ind
            out.append(raw[min(block_indent, ind) :])
            i += 1
        return "\n".join(out).rstrip("\n") + "\n", i

    def parse_node(start: int, min_indent: int) -> tuple[object, int]:
        i = next_significant(start)
        if i >= n:
            return {}, i
        first = _strip_yaml_comment(lines[i])
        base_indent = indent_of(first)
        if base_indent < min_indent:
            return None, i
        if first.lstrip().startswith("- "):
            return parse_seq(i, base_indent)
        return parse_map(i, base_indent)

    def parse_seq(start: int, base_indent: int) -> tuple[list, int]:
        items: list = []
        i = start
        while True:
            i = next_significant(i)
            if i >= n:
                break
            line = _strip_yaml_comment(lines[i])
            ind = indent_of(line)
            if ind < base_indent:
                break
            if ind != base_indent or not line.lstrip().startswith("- "):
                break
            rest = line[ind + 2 :]
            if not rest.strip():
                val, i = parse_node(i + 1, base_indent + 1)
                items.append(val)
                continue
            # Check inline mapping item like `- name: foo`
            m = re.match(r"^([A-Za-z0-9_.-]+):(?:\s+(.*))?$", rest)
            if m and not rest.startswith(('"', "'")):
                item_map: dict = {}
                key = m.group(1)
                val_str = (m.group(2) or "").strip()
                item_indent = ind + 2
                if val_str in ("|", "|-", ">", ">-"):
                    item_map[key], i = parse_block_scalar(i + 1, item_indent)
                elif val_str == "":
                    item_map[key], i = parse_node(i + 1, item_indent + 1)
                else:
                    item_map[key] = _parse_yaml_scalar(val_str)
                    i += 1
                # Read remaining keys of this mapping at item_indent
                while True:
                    j = next_significant(i)
                    if j >= n:
                        i = j
                        break
                    nxt = _strip_yaml_comment(lines[j])
                    nxt_ind = indent_of(nxt)
                    if nxt_ind < item_indent:
                        i = j
                        break
                    if nxt_ind == item_indent and not nxt.lstrip().startswith("- "):
                        sub_map, i = parse_map(j, item_indent)
                        item_map.update(sub_map)
                        break
                    break
                items.append(item_map)
            else:
                items.append(_parse_yaml_scalar(rest))
                i += 1
        return items, i

    def parse_map(start: int, base_indent: int) -> tuple[dict, int]:
        result: dict = {}
        i = start
        while True:
            i = next_significant(i)
            if i >= n:
                break
            line = _strip_yaml_comment(lines[i])
            ind = indent_of(line)
            if ind < base_indent:
                break
            if ind != base_indent:
                raise ValueError(f"Unexpected YAML indentation at line {i + 1}: {lines[i]!r}")
            stripped = line.lstrip()
            m = re.match(r'^("[^"]+"|\'[^\']+\'|[A-Za-z0-9_.-]+):(?:\s+(.*))?$', stripped)
            if not m:
                raise ValueError(f"Invalid YAML mapping line {i + 1}: {lines[i]!r}")
            raw_key = m.group(1)
            key = str(_parse_yaml_scalar(raw_key))
            val_str = (m.group(2) or "").strip()
            if val_str in ("|", "|-", ">", ">-"):
                result[key], i = parse_block_scalar(i + 1, base_indent)
            elif val_str == "":
                nxt = next_significant(i + 1)
                if nxt < n and indent_of(_strip_yaml_comment(lines[nxt])) > base_indent:
                    result[key], i = parse_node(nxt, base_indent + 1)
                else:
                    result[key] = None
                    i += 1
            else:
                result[key] = _parse_yaml_scalar(val_str)
                i += 1
        return result, i

    doc, idx = parse_node(0, 0)
    if next_significant(idx) < n:
        raise ValueError(f"Trailing unparsed YAML content at line {idx + 1}: {lines[idx]!r}")
    if not isinstance(doc, dict):
        raise ValueError("Top-level YAML workflow must be a mapping")
    return doc


def load_workflow_yaml(path: Path) -> tuple[dict, str]:
    """Parse a workflow YAML file strictly using PyYAML, Ruby libYAML, and pure-Python."""
    text = path.read_text(encoding="utf-8")
    # Always verify with pure-Python structural parser first
    py_doc = _pure_python_yaml_load(text)

    try:
        import yaml  # type: ignore

        doc = yaml.safe_load(text)
        assert isinstance(doc, dict), f"{path.name}: top-level YAML is not a dict"
        return doc, "PyYAML"
    except ModuleNotFoundError:
        pass

    ruby = shutil.which("ruby")
    if ruby:
        res = subprocess.run(
            [
                ruby,
                "-ryaml",
                "-rjson",
                "-e",
                "doc = YAML.safe_load(ARGF.read, permitted_classes: [], aliases: true); "
                "raise 'not a mapping' unless doc.is_a?(Hash); "
                "puts JSON.generate(doc)",
                str(path),
            ],
            capture_output=True,
            text=True,
        )
        if res.returncode != 0:
            raise AssertionError(f"Ruby YAML.safe_load failed on {path}:\n{res.stderr}")
        doc = json.loads(res.stdout)
        # Cross-check pure-Python parser parity with libYAML
        assert py_doc.get("name") == doc.get("name"), (path.name, py_doc.get("name"), doc.get("name"))
        assert py_doc.get("permissions") == doc.get("permissions"), (path.name, py_doc.get("permissions"))
        assert set(py_doc.get("jobs", {}).keys()) == set(doc.get("jobs", {}).keys()), path.name
        for jname in py_doc.get("jobs", {}):
            assert len(py_doc["jobs"][jname].get("steps", [])) == len(doc["jobs"][jname].get("steps", [])), (
                path.name,
                jname,
            )
        return doc, "ruby-psych+pure-python"

    return py_doc, "pure-python"


def _get_on_section(doc: dict) -> dict:
    # YAML 1.1 parsers (PyYAML / Ruby Psych) decode bare `on:` as boolean True / "true"
    for key in ("on", True, "true"):
        if key in doc:
            val = doc[key]
            assert isinstance(val, dict), f"Expected mapping for `on:`, got {type(val)}"
            return val
    raise AssertionError(f"Workflow missing `on:` trigger block; keys={list(doc.keys())}")


def _all_step_runs(job: dict) -> str:
    parts: list[str] = []
    for step in job.get("steps", []):
        if isinstance(step, dict) and "run" in step and step["run"]:
            parts.append(str(step["run"]))
    return "\n".join(parts)


def _all_step_uses(job: dict) -> list[str]:
    return [
        str(step["uses"])
        for step in job.get("steps", [])
        if isinstance(step, dict) and "uses" in step
    ]


def _assert_workflow_security_baseline(doc: dict, filename: str) -> None:
    """Enforce zero script injection in `run:`, full SHA pinning on `uses:`, and timeouts."""
    jobs = doc.get("jobs", {})
    assert jobs, f"{filename}: no jobs defined"
    sha_pin_re = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
    for jname, job in jobs.items():
        tmo = job.get("timeout-minutes")
        assert isinstance(tmo, int) and 1 <= tmo <= 120, (
            f"{filename}/{jname}: missing or invalid timeout-minutes={tmo!r}"
        )
        for idx, step in enumerate(job.get("steps", [])):
            if not isinstance(step, dict):
                continue
            step_label = step.get("name", f"step[{idx}]")
            if "uses" in step:
                uses_val = str(step["uses"]).strip()
                assert sha_pin_re.fullmatch(uses_val), (
                    f"{filename}/{jname}/{step_label}: action must be pinned to a 40-char commit SHA, got {uses_val!r}"
                )
            if "run" in step and step["run"]:
                run_text = str(step["run"])
                assert "${{" not in run_text, (
                    f"{filename}/{jname}/{step_label}: template injection risk — `${{{{...}}}}` forbidden inside `run:`"
                )
                shell = str(step.get("shell", "")).strip().lower()
                if shell == "pwsh":
                    assert "$ErrorActionPreference = 'Stop'" in run_text, (
                        f"{filename}/{jname}/{step_label}: pwsh step missing $ErrorActionPreference = 'Stop'"
                    )
                    assert "$PSNativeCommandUseErrorActionPreference = $true" in run_text, (
                        f"{filename}/{jname}/{step_label}: pwsh step missing $PSNativeCommandUseErrorActionPreference = $true"
                    )
                    assert "$LASTEXITCODE" in run_text, (
                        f"{filename}/{jname}/{step_label}: pwsh step must explicitly check $LASTEXITCODE"
                    )
                if shell == "cmd":
                    cmd_lines = [ln.strip() for ln in run_text.splitlines() if ln.strip()]
                    if len(cmd_lines) > 1:
                        for ln in cmd_lines[:-1]:
                            if ".cmd" in ln.lower():
                                assert ln.lower().startswith("call "), (
                                    f"{filename}/{jname}/{step_label}: multi-line cmd step invokes .cmd without `call`: {ln!r}"
                                )


# ----------------------------------------------------------------------------
# Suite 1: Validate all four GitHub Actions workflows
# ----------------------------------------------------------------------------
def suite1_validate_workflows() -> None:
    print("[Suite 1] Parsing & validating macos.yml, linux.yml, windows.yml, and release.yml...", flush=True)

    # 1a. macos.yml
    macos_path = WORKFLOWS_DIR / "macos.yml"
    assert macos_path.is_file(), f"Missing {macos_path}"
    mac_doc, parser_used = load_workflow_yaml(macos_path)
    _assert_workflow_security_baseline(mac_doc, "macos.yml")
    mac_on = _get_on_section(mac_doc)
    assert "push" in mac_on and "pull_request" in mac_on and "workflow_dispatch" in mac_on, mac_on
    assert mac_doc.get("permissions") == {"contents": "read"}, mac_doc.get("permissions")
    conc = mac_doc.get("concurrency", {})
    assert conc.get("cancel-in-progress") == "${{ github.ref != 'refs/heads/main' }}", conc
    assert len(mac_doc.get("jobs", {})) >= 1
    mac_job = next(iter(mac_doc["jobs"].values()))
    assert mac_job.get("runs-on") == "macos-15", mac_job.get("runs-on")
    mac_runs = _all_step_runs(mac_job)
    mac_uses = _all_step_uses(mac_job)
    assert any(u.startswith("actions/checkout@") for u in mac_uses), mac_uses
    assert any(u.startswith("actions/cache@") for u in mac_uses), mac_uses
    # Ensure we cache Homebrew bottles, NOT raw /opt/homebrew/Cellar/llvm (which breaks on missing z3/zstd)
    mac_raw_text = macos_path.read_text(encoding="utf-8")
    assert "/opt/homebrew/Cellar/llvm" not in mac_raw_text, (
        "macos.yml must not cache raw /opt/homebrew/Cellar/llvm without its z3/zstd dependencies"
    )
    assert 'echo "/opt/homebrew/opt/llvm/bin" >> "${GITHUB_PATH}"' in mac_runs, (
        "macos.yml must export Homebrew LLVM bin dir into GITHUB_PATH"
    )
    assert "brew install llvm" in mac_runs, "macos.yml must install LLVM via Homebrew"
    assert "libLTO.dylib" in mac_runs, "macos.yml must verify libLTO.dylib for ThinLTO"
    assert str(mac_doc.get("env", {}).get("LLVM_MAJOR")) == "23", mac_doc.get("env")
    for required_cmd in (
        "make self-host",
        "make test",
        "tests/cli/cli_and_install.py",
        "tests/cli/tooling_hardening.py",
        "tests/stdlib/deep_differential.py",
        "tests/compiler/differential.py",
        "tests/runtime/tls_poll_fs.py",
        "tests/runtime/threads_and_sdk.py",
        "tests/packaging/release.py",
    ):
        assert required_cmd in mac_runs, f"macos.yml missing required command: {required_cmd}"
    print(f"  [PASS] .github/workflows/macos.yml validated ({parser_used})", flush=True)

    # 1b. windows.yml
    win_path = WORKFLOWS_DIR / "windows.yml"
    assert win_path.is_file(), f"Missing {win_path}"
    win_doc, _ = load_workflow_yaml(win_path)
    _assert_workflow_security_baseline(win_doc, "windows.yml")
    win_on = _get_on_section(win_doc)
    assert "push" in win_on and "pull_request" in win_on and "workflow_dispatch" in win_on, win_on
    assert win_doc.get("permissions") == {"contents": "read"}, win_doc.get("permissions")
    win_conc = win_doc.get("concurrency", {})
    assert win_conc.get("cancel-in-progress") == "${{ github.ref != 'refs/heads/main' }}", win_conc
    win_env = win_doc.get("env", {})
    assert str(win_env.get("LLVM_VERSION", "")).startswith("23."), win_env
    assert re.fullmatch(r"[0-9a-f]{64}", str(win_env.get("LLVM_WIN64_SHA256", ""))), win_env
    win_job = next(iter(win_doc["jobs"].values()))
    assert win_job.get("runs-on") == "windows-latest", win_job.get("runs-on")
    win_runs = _all_step_runs(win_job).replace("\\", "/")
    win_uses = _all_step_uses(win_job)
    assert any(u.startswith("actions/cache@") for u in win_uses), win_uses
    assert "Get-FileHash" in win_runs and "SHA256" in win_runs, "windows.yml must verify LLVM SHA-256"
    assert "LLVM-C.dll" in win_runs, "windows.yml must verify LLVM-C.dll presence"
    assert "Join-Path $env:RUNNER_TEMP 'llvm-23-stage'" not in win_runs, (
        "windows.yml must stage on same drive as LLVM_WIN64_DIR to avoid cross-volume Move-Item failure"
    )
    for required_cmd in (
        r"build_windows.py --self-host",
        "tests/stdlib/layout.py",
        "tests/stdlib/core_stdlib.py",
        "tests/stdlib/deep_differential.py",
        "tests/compiler/direct_ir_x64_win.py",
        "--help",
        "--version",
        "doctor --json",
        "package_release.py --verify",
    ):
        assert required_cmd in win_runs, f"windows.yml missing required command: {required_cmd}"
    print(f"  [PASS] .github/workflows/windows.yml validated ({parser_used})", flush=True)

    # 1c. release.yml
    rel_path = WORKFLOWS_DIR / "release.yml"
    assert rel_path.is_file(), f"Missing {rel_path}"
    rel_doc, _ = load_workflow_yaml(rel_path)
    _assert_workflow_security_baseline(rel_doc, "release.yml")
    rel_on = _get_on_section(rel_doc)
    assert "push" in rel_on and "v*" in rel_on["push"].get("tags", []), rel_on
    assert "workflow_dispatch" in rel_on, rel_on
    assert rel_doc.get("permissions") == {"contents": "read"}, rel_doc.get("permissions")
    rel_env = rel_doc.get("env", {})
    for sha_key in ("LLVM_LINUX_X64_SHA256", "LLVM_LINUX_ARM64_SHA256", "LLVM_WIN64_SHA256"):
        assert re.fullmatch(r"[0-9a-f]{64}", str(rel_env.get(sha_key, ""))), (sha_key, rel_env)

    jobs = rel_doc.get("jobs", {})
    assert "build-and-package" in jobs and "publish" in jobs, list(jobs.keys())
    build_job = jobs["build-and-package"]
    pub_job = jobs["publish"]

    # Least privilege: ONLY publish job gets `contents: write`
    assert build_job.get("permissions") == {"contents": "read"}, build_job.get("permissions")
    assert pub_job.get("permissions") == {"contents": "write"}, pub_job.get("permissions")
    assert pub_job.get("needs") in ("build-and-package", ["build-and-package"]), pub_job.get("needs")

    matrix_inc = build_job["strategy"]["matrix"]["include"]
    targets = {(m["name"], m["runs_on"], m["build_script"]) for m in matrix_inc}
    expected_targets = {
        ("darwin-arm64", "macos-15", "tools/build_macos.py"),
        ("linux-x86_64", "ubuntu-latest", "tools/build_linux.py"),
        ("linux-arm64", "ubuntu-24.04-arm", "tools/build_linux.py"),
        ("windows-x86_64", "windows-latest", "tools/build_windows.py"),
    }
    assert targets == expected_targets, f"Matrix mismatch: {targets} != {expected_targets}"

    rel_raw_text = rel_path.read_text(encoding="utf-8")
    assert "/opt/homebrew/Cellar/llvm" not in rel_raw_text, (
        "release.yml must not cache raw /opt/homebrew/Cellar/llvm without its z3/zstd dependencies"
    )
    build_runs = _all_step_runs(build_job)
    assert "python3 tests/stdlib/layout.py" in build_runs and r"python tests\stdlib\layout.py" in build_runs
    assert "--self-host" in build_runs
    assert "package_release.py" in build_runs and "--verify" in build_runs
    # Keep host-specific runtime objects from native test builds out of releases.
    steps = build_job["steps"]
    packaged = [i for i, step in enumerate(steps) if "package_release.py" in step.get("run", "")]
    tested = [i for i, step in enumerate(steps) if "tests/compiler/release_matrix.py" in step.get("run", "")]
    uploaded = [i for i, step in enumerate(steps) if step.get("uses", "").startswith("actions/upload-artifact@")]
    assert len(tested) == 2 and max(packaged) < min(tested) <= max(tested) < min(uploaded)

    assert "sha256sum -c" in build_runs and "Get-FileHash" in build_runs
    assert "Join-Path $env:RUNNER_TEMP 'llvm-23-stage'" not in build_runs, (
        "release.yml must stage Windows LLVM on same drive as LLVM_WIN64_DIR"
    )

    pub_runs = _all_step_runs(pub_job)
    pub_uses = _all_step_uses(pub_job)
    assert "SHA256SUMS.txt" in pub_runs and "sha256sum -c SHA256SUMS.txt" in pub_runs
    assert any(u.startswith("softprops/action-gh-release@") for u in pub_uses), pub_uses
    # Strict tag guard on publish step so manual workflow_dispatch never publishes a release
    gh_release_steps = [
        s for s in pub_job.get("steps", [])
        if isinstance(s, dict) and str(s.get("uses", "")).startswith("softprops/action-gh-release@")
    ]
    assert len(gh_release_steps) == 1
    rel_cond = str(gh_release_steps[0].get("if", ""))
    assert "github.event_name == 'push'" in rel_cond, rel_cond
    assert "github.ref_type == 'tag'" in rel_cond, rel_cond
    assert "startsWith(github.ref, 'refs/tags/v')" in rel_cond, rel_cond
    assert gh_release_steps[0].get("with", {}).get("tag_name") == "${{ github.ref_name }}", gh_release_steps[0]
    print(f"  [PASS] .github/workflows/release.yml validated ({parser_used})", flush=True)

    # 1d. linux.yml (YAML validity + full workflow security baseline: 40-char SHA pins, timeouts, no ${{}} in run)
    linux_path = WORKFLOWS_DIR / "linux.yml"
    assert linux_path.is_file(), f"Missing {linux_path}"
    linux_doc, _ = load_workflow_yaml(linux_path)
    _assert_workflow_security_baseline(linux_doc, "linux.yml")
    assert linux_doc.get("permissions") == {"contents": "read"}
    linux_runs = _all_step_runs(linux_doc["jobs"]["build-and-verify"])
    for script in ("stdlib/layout", "cli/launcher", "runtime/linux_x64", "compiler/direct_ir_x64_linux", "compiler/arm64_debuggers"):
        assert f"python3 tests/{script}.py" in linux_runs, script
    for commands in (linux_runs, build_runs):
        for snippet in ('xml_pkg="libxml2"', "apt-cache show libxml2-16",
                        'xml_pkg="libxml2-16"', '"${xml_pkg}"'):
            assert snippet in commands, snippet
    print(f"  [PASS] .github/workflows/linux.yml validated & SHA-pinned ({parser_used})", flush=True)


# ----------------------------------------------------------------------------
# Suite 2: Hard denylist, case-bypass, traversal, zip symlink & leak unit tests
# ----------------------------------------------------------------------------
def suite2_denylist_unit_tests() -> None:
    print("[Suite 2] Verifying hard denylist, case-bypass, traversal, symlink & content leak guards...", flush=True)
    top = "thea-v0.1.0-darwin-arm64"
    forbidden_cases = [
        f"{top}/bootstrap/compiler.o",
        f"{top}/Bootstrap/compiler.tbc",
        f"{top}/src/self/brain.th",
        f"{top}/Src/Self/brain.th",
        f"{top}/src/mind/trainer.th",
        f"{top}/SRC/MIND/trainer.th",
        f"{top}/archive/legacy.py",
        f"{top}/Archive/Legacy.py",
        f"{top}/docs/research/notes.md",
        f"{top}/Docs/Research/notes.md",
        f"{top}/development.md",
        f"{top}/Development.MD",
        f"{top}/AGENTS.md",
        f"{top}/AGENTS.MD",
        f"{top}/agents.md",
        f"{top}/CLAUDE.md",
        f"{top}/build/mac/thea-self-m6",
        f"{top}/build/mac/THEA-SELF-M6",
        f"{top}/build/mac/thea-self-pure-m6",
        f"{top}/models/checkpoint.lora",
        f"{top}/models/CHECKPOINT.LORA",
        f"{top}/build/win/thea-compiler.pdb",
        f"{top}/build/win/THEA-COMPILER.PDB",
        f"{top}/build/mac/stage1.ll",
        f"{top}/build/mac/stage2.ll",
        f"{top}/build/mac/stage3.ll",
        f"{top}/build/mac/obj/thea-tooling.ll",
        f"{top}/build/mac/obj/thea_llvm_runtime.o.stat",
        f"{top}/build/mac/obj/THEA_LLVM_RUNTIME.O.STAT",
        f"{top}/.git/HEAD",
        f"{top}/.Git/HEAD",
        f"{top}/tools/__pycache__/legacy.cpython-314.pyc",
        f"{top}/tools/__PYCACHE__/legacy.PYC",
        f"{top}/tools/thea_mac.py",
        f"{top}/tools/thea_linux.py",
        f"{top}/tools/thea_win.py",
        f"{top}/tools/thea_project.py",
        f"{top}/tools/compiler_diagnostics.py",
        f"{top}/tools/build_macos.py",
        f"{top}/tools/build_linux.py",
        f"{top}/tools/build_windows.py",
        f"{top}/tools/build_common.py",
        f"{top}/src/compiler/main.th",
        f"{top}/Src/bridge/ffi/sys.c",
        f"{top}/Users/devuser/secret.txt",
        f"{top}/USERS/Alice/secret.txt",
        f"{top}/home/devuser/secret.txt",
        f"{top}/HOME/Bob/secret.txt",
        f"{top}/C:/Users/devuser/secret.txt",
        f"{top}/c:/users/Alice/secret.txt",
        "/Users/devuser/Projects/thea/bin/thea",
        "/USERS/Alice/Projects/thea/bin/thea",
        f"{top}/../escape.txt",
        f"{top}\\..\\..\\escape.txt",
        f"{top}/./AGENTS.md",
        f"{top}/./src/self/brain.th",
        f"{top}/src//self/brain.th",
        "C:evil.txt",
        r"C:\evil.txt",
        r"\\server\share\evil.txt",
        f"{top}/bad\x00name.th",
        top,  # non-dir colliding with top prefix
        "outside-prefix/bin/thea",
    ]
    for bad in forbidden_cases:
        try:
            pr.check_member_denylist(bad, top_prefix=top)
        except pr.ReleasePackagingError:
            continue
        raise AssertionError(f"Denylist FAILED to reject forbidden path: {bad!r}")

    # Content leak scanner checks (generic developer home paths + dynamic host/repo markers)
    dummy_entry = pr.ArchiveEntry(rel_path="examples/probe.txt", src_path=None, mode=0o644)
    leak_probes = [
        b"path=/Users/devuser/Projects/thea",
        b"path=/USERS/alice/Projects/thea",
        b"path=/users/alice/Projects/thea",
        b"path=/home/devuser/work/thea",
        b"path=/Home/bob/work/thea",
        b"path=/HOME/bob/work/thea",
        b"path=/home/Alice/work/thea",
        b"win=C:\\Users\\devuser\\foo",
        b"win=C:\\Users\\Alice\\foo",
        b"win=c:\\users\\Alice\\foo",
        b"win=c:/users/devuser/foo",
        b"unc=\\Users\\devuser\\foo",
        b"unc=\\USERS\\Alice\\foo",
        b'home="/Users/alice"',
        b"HOME=/home/bob\x00",
        b"wt=/tmp/thea-wt-ci-release/x",
        f"home={Path.home().resolve().as_posix()}/secret".encode("utf-8"),
        f"repo={ROOT.resolve().as_posix()}/src".encode("utf-8"),
    ]
    raw_host = socket.gethostname().strip()
    if len(raw_host) >= 4 and raw_host.lower() not in pr._GENERIC_HOST_OR_USER_NAMES:
        leak_probes.append(f"host={raw_host}".encode("utf-8"))
    for bad_payload in leak_probes:
        try:
            pr._check_entry_content_leaks(dummy_entry, bad_payload)
        except pr.ReleasePackagingError:
            continue
        raise AssertionError(f"Content leak guard FAILED to reject payload: {bad_payload!r}")

    # Malicious archive audit + extraction rejection (ZIP symlink, backslash traversal, case bypass, tar symlink)
    with tempfile.TemporaryDirectory(prefix="thea-malicious-archive-") as td:
        base = Path(td).resolve()
        extract_dir = base / "extract"
        extract_dir.mkdir()

        # 1. ZIP with Unix symlink escaping root
        sym_zip = base / "sym.zip"
        with zipfile.ZipFile(sym_zip, "w") as zf:
            zi = zipfile.ZipInfo(f"{top}/bin/evil_link")
            zi.create_system = 3
            zi.external_attr = (0o120777) << 16
            zf.writestr(zi, "/etc/passwd")
        for fn_name, fn in (
            ("audit_written_archive", lambda: pr.audit_written_archive(sym_zip, top_dir=top)),
            ("_safe_extract_archive", lambda: pr._safe_extract_archive(sym_zip, extract_dir)),
        ):
            try:
                fn()
            except pr.ReleasePackagingError:
                pass
            else:
                raise AssertionError(f"{fn_name} FAILED to reject ZIP symlink entry!")

        # 2. ZIP with Windows backslash path traversal
        trav_zip = base / "trav.zip"
        with zipfile.ZipFile(trav_zip, "w") as zf:
            zf.writestr(r"..\..\evil.txt", "pwned")
        for fn_name, fn in (
            ("audit_written_archive", lambda: pr.audit_written_archive(trav_zip, top_dir=top)),
            ("_safe_extract_archive", lambda: pr._safe_extract_archive(trav_zip, extract_dir)),
        ):
            try:
                fn()
            except pr.ReleasePackagingError:
                pass
            else:
                raise AssertionError(f"{fn_name} FAILED to reject ZIP backslash traversal!")

        # 3. ZIP with case-insensitive denylist bypass
        case_zip = base / "case.zip"
        with zipfile.ZipFile(case_zip, "w") as zf:
            zf.writestr(f"{top}/AGENTS.MD", "secret")
        try:
            pr.audit_written_archive(case_zip, top_dir=top)
        except pr.ReleasePackagingError:
            pass
        else:
            raise AssertionError("audit_written_archive FAILED to reject mixed-case forbidden entry in zip!")

        # 4. Tar.gz with symlink escaping root
        sym_tar = base / "sym.tar.gz"
        with tarfile.open(sym_tar, "w:gz") as tf:
            ti = tarfile.TarInfo(f"{top}/bin/evil_link")
            ti.type = tarfile.SYMTYPE
            ti.linkname = "../../../../etc/passwd"
            tf.addfile(ti)
        for fn_name, fn in (
            ("audit_written_archive", lambda: pr.audit_written_archive(sym_tar, top_dir=top)),
            ("_safe_extract_archive", lambda: pr._safe_extract_archive(sym_tar, extract_dir)),
        ):
            try:
                fn()
            except pr.ReleasePackagingError:
                pass
            else:
                raise AssertionError(f"{fn_name} FAILED to reject tar symlink entry!")

    print(
        f"  [PASS] All {len(forbidden_cases)} path probes, {len(leak_probes)} content leak probes & 4 malicious archive probes rejected loudly",
        flush=True,
    )


# ----------------------------------------------------------------------------
# Suite 3: Live host packaging, 2-run SHA-256 reproducibility, zero-leak audit,
#          and isolated /tmp standalone verification
# ----------------------------------------------------------------------------
def suite3_live_host_packaging_and_verify() -> dict[str, object]:
    host_os = pr.detect_host_os()
    host_arch = pr.detect_host_arch()
    print(
        f"[Suite 3] Live packaging, reproducibility & isolated standalone verify ({host_os}-{host_arch})...",
        flush=True,
    )

    with tempfile.TemporaryDirectory(prefix="thea-suite-pkg-") as td:
        base = Path(td).resolve()
        out1 = base / "run1"
        out2 = base / "run2"

        # Run 1 with built-in --verify
        cmd1 = [
            sys.executable,
            str(PACKAGER),
            "--version",
            "0.1.0",
            "--output-dir",
            str(out1),
            "--verify",
            "--json",
        ]
        res1 = subprocess.run(cmd1, cwd=str(ROOT), capture_output=True, text=True, timeout=300)
        assert res1.returncode == 0, f"Run 1 failed:\nSTDOUT:\n{res1.stdout}\nSTDERR:\n{res1.stderr}"
        info1 = json.loads(res1.stdout)

        # Run 2 (consecutive) to prove bit-for-bit reproducibility
        cmd2 = [
            sys.executable,
            str(PACKAGER),
            "--version",
            "0.1.0",
            "--output-dir",
            str(out2),
            "--json",
        ]
        res2 = subprocess.run(cmd2, cwd=str(ROOT), capture_output=True, text=True, timeout=300)
        assert res2.returncode == 0, f"Run 2 failed:\nSTDOUT:\n{res2.stdout}\nSTDERR:\n{res2.stderr}"
        info2 = json.loads(res2.stdout)

        assert info1["sha256"] == info2["sha256"], (
            f"Reproducibility FAILED! Run1={info1['sha256']} vs Run2={info2['sha256']}"
        )
        assert info1["sizeBytes"] == info2["sizeBytes"], (
            f"Size mismatch! Run1={info1['sizeBytes']} vs Run2={info2['sizeBytes']}"
        )
        assert info1.get("verify", {}).get("zeroPython") is True, (
            f"Expected --verify to run under a zero-Python PATH: {info1.get('verify')}"
        )
        assert info1.get("verify", {}).get("ltoHttpJsonVerified") is True, (
            f"Expected --verify to prove ThinLTO + zero-flag import http/json: {info1.get('verify')}"
        )
        assert info1["verify"]["lockedDependencyVerified"] is True
        print("  [PASS] Installed dependency build, lockfile drift rejection and refresh", flush=True)
        assert info1.get("verify", {}).get("projectWorkflowVerified") is True, (
            f"Expected --verify to prove init + build --plan --json + build --json + test --json: {info1.get('verify')}"
        )
        archive1 = Path(info1["archivePath"])
        archive2 = Path(info2["archivePath"])
        sidecar1 = Path(info1["sha256Path"])
        sidecar_raw = sidecar1.read_bytes()
        assert b"\r" not in sidecar_raw, "Sidecar .sha256 must use LF line endings for sha256sum -c"
        assert sidecar_raw.decode("utf-8") == f"{info1['sha256']}  {archive1.name}\n", repr(sidecar_raw)
        assert archive1.read_bytes() == archive2.read_bytes(), "Raw archive bytes differ between consecutive runs!"
        print(
            f"  [PASS] Reproducible 2-run SHA-256: {info1['sha256']} ({info1['sizeBytes']:,} bytes, {info1['entryCount']} files)",
            flush=True,
        )

        # Deep member + content leak inspection on the archive
        top_dir = info1["topDir"]
        forbidden_substrings = (
            "bootstrap/",
            "src/self",
            "src/mind",
            "archive/",
            "docs/research",
            "AGENTS.md",
            "development.md",
            "thea-self-m6",
            "thea-self-pure-m6",
            ".lora",
            "stage1.ll",
            "stage2.ll",
            "stage3.ll",
            "thea-tooling.ll",
            ".git/",
            "__pycache__",
            str(Path.home().resolve().as_posix()),
            str(ROOT.resolve().as_posix()),
        )
        dynamic_content_markers = pr.build_dynamic_content_markers(ROOT)
        file_members: list[str] = []
        file_modes: dict[str, int] = {}
        if archive1.name.endswith(".tar.gz"):
            with tarfile.open(archive1, "r:gz") as tf:
                infos = tf.getmembers()
                reg_names = [ti.name for ti in infos if ti.isfile()]
                assert reg_names == sorted(reg_names), "Tar file members are not deterministically sorted!"
                for ti in infos:
                    assert ti.uid == 0 and ti.gid == 0, f"Non-zero uid/gid on {ti.name}: {ti.uid}/{ti.gid}"
                    assert ti.uname == "" and ti.gname == "", f"Non-empty uname/gname on {ti.name}"
                    assert ti.mtime == 0, f"Non-zero mtime on {ti.name}: {ti.mtime}"
                    assert not ti.issym() and not ti.islnk(), f"Link forbidden: {ti.name}"
                    assert ti.name == top_dir or ti.name.startswith(top_dir + "/"), ti.name
                    for bad in forbidden_substrings:
                        assert bad not in ti.name, f"Forbidden path substring {bad!r} in {ti.name}"
                    if ti.isfile():
                        assert ti.mode in (0o755, 0o644), f"Unnormalized mode {oct(ti.mode)} on {ti.name}"
                        ef = tf.extractfile(ti)
                        assert ef is not None
                        payload = ef.read()
                        payload_lower = payload.lower()
                        for marker in dynamic_content_markers:
                            assert marker not in payload_lower, (
                                f"Private marker {marker!r} leaked inside {ti.name}!"
                            )
                        assert not pr.FORBIDDEN_HOME_PATH_BYTES_RE.search(payload), (
                            f"Developer home path pattern leaked inside {ti.name}!"
                        )
                        rel_name = ti.name[len(top_dir) + 1 :]
                        file_members.append(rel_name)
                        file_modes[rel_name] = ti.mode
        else:
            with zipfile.ZipFile(archive1, "r") as zf:
                infos = zf.infolist()
                names = [zi.filename for zi in infos]
                assert names == sorted(names), "Zip members are not deterministically sorted!"
                for zi in infos:
                    assert zi.date_time == (1980, 1, 1, 0, 0, 0), f"Non-normalized zip timestamp: {zi.date_time}"
                    for bad in forbidden_substrings:
                        assert bad not in zi.filename, f"Forbidden path substring {bad!r} in {zi.filename}"
                    payload = zf.read(zi.filename)
                    payload_lower = payload.lower()
                    for marker in dynamic_content_markers:
                        assert marker not in payload_lower, (
                            f"Private marker {marker!r} leaked inside {zi.filename}!"
                        )
                    assert not pr.FORBIDDEN_HOME_PATH_BYTES_RE.search(payload), (
                        f"Developer home path pattern leaked inside {zi.filename}!"
                    )
                    rel_name = zi.filename[len(top_dir) + 1 :]
                    file_members.append(rel_name)
                    file_modes[rel_name] = (zi.external_attr >> 16) & 0o7777

        member_set = set(file_members)
        expected_stdlib = {p.relative_to(ROOT).as_posix() for p in (ROOT / "library").rglob("*.th")}
        expected_stdlib_count = len(expected_stdlib)
        assert expected_stdlib_count == 125, f"Unexpected stdlib module count in repo: {expected_stdlib_count}"
        stdlib_th = [m for m in file_members if m.startswith("library/") and m.endswith(".th")]
        assert len(stdlib_th) == expected_stdlib_count, (
            f"Expected exact {expected_stdlib_count} stdlib .th modules, got {len(stdlib_th)}"
        )
        assert set(stdlib_th) == expected_stdlib, set(stdlib_th) ^ expected_stdlib
        # Zero legacy Python CLI or build scripts allowed in release archive!
        py_cli_leaks = [
            m
            for m in file_members
            if m.startswith("tools/")
            and not m.startswith("tools/debug/")
            and m.endswith(".py")
        ]
        assert not py_cli_leaks, f"Legacy Python CLI/build scripts leaked into release archive: {py_cli_leaks}"
        bin_ext = ".exe" if host_os == "windows" else ""
        for expected_rel in (
            "LICENSE",
            "README.md",
            "examples/add.th",
            f"bin/thea{bin_ext}",
            f"bin/thea-compiler{bin_ext}",
            f"bin/thea-tooling{bin_ext}",
            "tools/install.sh",
            "tools/windows_utf8.manifest",
            "src/compiler/codegen/llvm/runtime/thea_llvm_runtime.c",
            "src/bridge/ffi/sys.c",
            "src/bridge/ffi/threads.c",
            "src/bridge/ffi/threads.h",
            "src/bridge/ffi/callback_scope.c",
            "src/bridge/ffi/callback_scope.h",
            "src/bridge/ffi/cuda_bridge.c",
            "library/metal/thea_metal_runtime.m",
            "library/metal/thea_metal_stub.c",
            "library/memory/arena.c",
            "library/memory/owned_buffer.c",
            "library/data/sqlite_adapter.c",
            "library/net/http_adapter.c",
        ):
            assert expected_rel in member_set, f"Missing allowlisted member: {expected_rel}"
        if host_os == "darwin" and host_arch == "arm64":
            assert "bin/thea-direct-a64" in member_set, "Missing bin/thea-direct-a64 in darwin-arm64 release"
            assert "bin/libthea_runtime_mac.dylib" in member_set, (
                "Missing bin/libthea_runtime_mac.dylib in darwin-arm64 release"
            )
            assert file_modes.get("bin/thea-direct-a64") == 0o755
            assert file_modes.get("bin/libthea_runtime_mac.dylib") == 0o755
        if host_os == "linux" and host_arch == "x86_64":
            assert "bin/thea-direct-x64" in member_set, "Missing bin/thea-direct-x64 in linux-x86_64 release"
            assert file_modes.get("bin/thea-direct-x64") == 0o755
        if host_os == "windows" and host_arch == "x86_64":
            assert "bin/thea-direct-x64.exe" in member_set, "Missing bin/thea-direct-x64.exe in windows-x86_64 release"
            assert "bin/thea_runtime_win.dll" in member_set, "Missing bin/thea_runtime_win.dll in windows-x86_64 release"
        assert not any(m.lower().endswith(".stat") for m in member_set), "Stat cache files must never leak into release archive"
        assert file_modes.get("LICENSE") == 0o644, f"Expected LICENSE mode 0644, got {oct(file_modes.get('LICENSE', 0))}"
        assert file_modes.get("README.md") == 0o644, f"Expected README.md mode 0644, got {oct(file_modes.get('README.md', 0))}"
        print(
            f"  [PASS] Zero-leak audit passed ({len(file_members)} files, {expected_stdlib_count} stdlib modules, 0 Python CLI wrappers, 0 denylist/path leaks)",
            flush=True,
        )

        # Extra isolated /tmp end-to-end check with ZERO python3/python in PATH
        if host_os != "windows":
            tmp_base = "/tmp" if (os.path.isdir("/tmp") and os.access("/tmp", os.W_OK)) else None
            iso_root = Path(tempfile.mkdtemp(prefix="thea-isolated-stdlib-", dir=tmp_base))
            try:
                assert not str(iso_root.resolve()).startswith(str(ROOT.resolve()))
                with tarfile.open(archive1, "r:gz") as tf:
                    try:
                        tf.extractall(path=iso_root, filter="data")
                    except TypeError:
                        tf.extractall(path=iso_root)
                unpacked = iso_root / top_dir
                prefix = iso_root / "prefix"
                workdir = iso_root / "work"
                workdir.mkdir(parents=True, exist_ok=True)
                env = dict(os.environ)
                env.pop("THEA_LIBRARY_ROOT", None)
                env["THEA_CACHE_DIR"] = str(iso_root / "cache")
                env["PREFIX"] = str(prefix)
                env["PATH"] = pr.build_pythonless_path(
                    env.get("PATH", ""),
                    prepend_dirs=[prefix / "bin"],
                    shim_root=iso_root / "pyless_path",
                    is_windows=False,
                )
                assert shutil.which("python3", path=env["PATH"]) is None
                assert shutil.which("python", path=env["PATH"]) is None
                subprocess.run(["./tools/install.sh"], cwd=str(unpacked), env=env, check=True, capture_output=True)

                # Version check
                ver = subprocess.run(
                    ["thea", "--version"], cwd=str(workdir), env=env, check=True, capture_output=True, text=True
                ).stdout.strip()
                assert ver == "thea 0.1.0 (LLVM 23)", repr(ver)

                # Doctor check
                doc = json.loads(
                    subprocess.run(
                        ["thea", "doctor", "--json"], cwd=str(workdir), env=env, check=True, capture_output=True, text=True
                    ).stdout
                )
                assert doc["healthy"] is True and doc["library"]["moduleCount"] == expected_stdlib_count, doc
                if host_os == "darwin" and host_arch == "arm64":
                    assert doc["directBackend"]["available"] is True, doc
                assert doc["selfHosted"]["available"] is False, doc
                assert str(ROOT.resolve()) not in json.dumps(doc), f"Repo path leaked in doctor output: {doc}"
                assert str(Path.home().resolve()) not in json.dumps(doc), f"Home path leaked in doctor: {doc}"

                # Direct native binary doctor check (`<unpacked>/bin/thea doctor --json`, zero Python)
                direct_doc = json.loads(
                    subprocess.run(
                        [str(unpacked / "bin" / "thea"), "doctor", "--json"],
                        cwd=str(workdir),
                        env=env,
                        check=True,
                        capture_output=True,
                        text=True,
                    ).stdout
                )
                assert direct_doc["healthy"] is True and direct_doc["library"]["moduleCount"] == expected_stdlib_count, direct_doc

                # Check + Run + Release Build (--lto) of zero-flag http + json + strings program
                prog = workdir / "stdlib_smoke.th"
                prog.write_text(
                    'import strings\n'
                    'import http\n'
                    'import json\n'
                    'from option import Ok, Err\n'
                    'print(strings.to_upper_unicode("thea-release-ok"))\n'
                    'resp = http.Response(200, "[1,2,3]")\n'
                    'print(resp.success())\n'
                    'match json.parse(resp.body)\n'
                    '  Ok(_)\n'
                    '    print("json-ok")\n'
                    '  Err(e)\n'
                    '    abort(e.message)\n',
                    encoding="utf-8",
                )
                chk = subprocess.run(
                    ["thea", "check", str(prog), "--json"], cwd=str(workdir), env=env, capture_output=True, text=True
                )
                assert chk.returncode == 0, f"thea check failed:\nSTDOUT:\n{chk.stdout}\nSTDERR:\n{chk.stderr}"
                assert json.loads(chk.stdout) == [], chk.stdout

                run_res = subprocess.run(
                    ["thea", "run", str(prog)], cwd=str(workdir), env=env, capture_output=True, text=True
                )
                assert run_res.returncode == 0, f"thea run failed:\nSTDOUT:\n{run_res.stdout}\nSTDERR:\n{run_res.stderr}"
                assert run_res.stdout == "THEA-RELEASE-OK\ntrue\njson-ok\n", repr(run_res.stdout)

                rel_bin = workdir / "stdlib_smoke_bin"
                bld = subprocess.run(
                    ["thea", "build", str(prog), "--release", "--lto", "-o", str(rel_bin)],
                    cwd=str(workdir),
                    env=env,
                    capture_output=True,
                    text=True,
                )
                assert bld.returncode == 0, f"thea build --release --lto failed:\nSTDOUT:\n{bld.stdout}\nSTDERR:\n{bld.stderr}"
                bin_out = subprocess.run([str(rel_bin)], cwd=str(workdir), env=env, check=True, capture_output=True, text=True).stdout
                assert bin_out == "THEA-RELEASE-OK\ntrue\njson-ok\n", repr(bin_out)
                print(
                    f"  [PASS] Isolated /tmp zero-Python verify (version, doctor={expected_stdlib_count} modules, direct bin/thea doctor, "
                    "check --json, run, build --release --lto + zero-flag http/json)",
                    flush=True,
                )
            finally:
                shutil.rmtree(iso_root, ignore_errors=True)

        return info1


# ----------------------------------------------------------------------------
# Suite 4: Windows `.zip` packaging dry/unit checks (cross-platform)
# ----------------------------------------------------------------------------
def suite4_windows_zip_packaging_unit_tests() -> None:
    print("[Suite 4] Running Windows .zip packaging reproducibility & denylist unit checks...", flush=True)
    with tempfile.TemporaryDirectory(prefix="thea-win-zip-test-") as td:
        base = Path(td).resolve()
        mock_win = base / "mock_win_build"
        mock_obj = mock_win / "obj"
        mock_obj.mkdir(parents=True, exist_ok=True)

        # Synthetic valid Windows binaries & runtime objects
        for name in ("thea.exe", "thea-compiler.exe", "thea-tooling.exe", "thea-fast-win.exe", "thea-direct-x64.exe", "thea_runtime_win.dll"):
            (mock_win / name).write_bytes(b"MZ" + name.encode("ascii") + b"\x00" * 64)
        for stem in (
            "thea_llvm_runtime",
            "callback_scope",
            "threads",
            "sys",
            "cuda_bridge",
            "owned_buffer",
            "arena",
            "thea_metal_stub",
        ):
            (mock_obj / f"{stem}.obj").write_bytes(b"COFF-" + stem.encode("ascii"))
            (mock_obj / f"{stem}.obj.sha256").write_text("0" * 64 + "\n", encoding="utf-8")
        (mock_obj / "thea_llvm_runtime.bc").write_bytes(b"BC\xc0\xde" + b"clean-win-bitcode")
        (mock_obj / "thea_llvm_runtime.bc.sha256").write_text("1" * 64 + "\n", encoding="utf-8")

        # Decoy forbidden files that MUST be ignored by strict allowlist
        (mock_win / "thea-self.exe").write_bytes(b"FORBIDDEN-SELF")
        (mock_win / "thea-compiler.pdb").write_bytes(b"FORBIDDEN-PDB")
        (mock_win / "stage1.ll").write_text("; forbidden stage1 IR\n", encoding="utf-8")
        (mock_win / "thea-compiler-stage1.exe").write_bytes(b"FORBIDDEN-STAGE1")
        (mock_obj / "thea-tooling.ll").write_text("; forbidden tooling IR\n", encoding="utf-8")

        out1 = base / "win_out1"
        out2 = base / "win_out2"
        info1 = pr.package_release(
            version="0.1.0",
            target_os="windows",
            target_arch="x86_64",
            output_dir=out1,
            source_date_epoch=0,
            build_dir=mock_win,
            repo_root=ROOT,
            verify=False,
        )
        info2 = pr.package_release(
            version="0.1.0",
            target_os="windows",
            target_arch="x86_64",
            output_dir=out2,
            source_date_epoch=0,
            build_dir=mock_win,
            repo_root=ROOT,
            verify=False,
        )

        zip1 = Path(info1["archivePath"])
        zip2 = Path(info2["archivePath"])
        assert zip1.name == "thea-v0.1.0-windows-x86_64.zip", zip1.name
        win_sha_path = Path(info1["sha256Path"])
        assert win_sha_path.is_file()
        win_sha_raw = win_sha_path.read_bytes()
        assert b"\r" not in win_sha_raw, "Windows .sha256 sidecar must be LF-only for sha256sum -c"
        assert win_sha_raw.decode("utf-8") == f"{info1['sha256']}  {zip1.name}\n", repr(win_sha_raw)
        assert info1["sha256"] == info2["sha256"], (info1["sha256"], info2["sha256"])
        assert zip1.read_bytes() == zip2.read_bytes(), "Windows .zip bytes are not reproducible!"

        top = "thea-v0.1.0-windows-x86_64"
        with zipfile.ZipFile(zip1, "r") as zf:
            infos = zf.infolist()
            names = [zi.filename for zi in infos]
            assert names == sorted(names), "Windows .zip entries must be sorted!"
            rels = {n[len(top) + 1 :] for n in names}
            assert zf.read(f"{top}/README.md") == (ROOT / "tools/release-readme.md").read_bytes()
            assert "examples/hello.th" in rels
            assert "bin/thea.exe" in rels and "bin/thea.cmd" in rels and "bin/thea" not in rels
            assert "tools/windows_utf8.manifest" in rels
            assert not any(r.startswith("tools/") and not r.startswith("tools/debug/") and r.endswith(".py") for r in rels)
            for req in (
                "LICENSE",
                "README.md",
                "bin/thea.exe",
                "bin/thea-compiler.exe",
                "bin/thea-tooling.exe",
                "bin/thea-fast-win.exe",
                "bin/thea-direct-x64.exe",
                "bin/thea_runtime_win.dll",
                "build/win/obj/thea_llvm_runtime.obj",
                "build/win/obj/thea_llvm_runtime.bc",
                "build/win/obj/thea_metal_stub.obj",
            ):
                assert req in rels, f"Missing expected Windows zip member: {req}"
            for decoy in (
                "build/win/thea-self.exe",
                "build/win/thea-compiler.pdb",
                "build/win/stage1.ll",
                "build/win/thea-compiler-stage1.exe",
                "build/win/obj/thea-tooling.ll",
            ):
                assert decoy not in rels, f"Decoy forbidden file leaked into Windows zip: {decoy}"
            win_modes: dict[str, int] = {}
            for zi in infos:
                assert zi.date_time == (1980, 1, 1, 0, 0, 0), f"Bad zip timestamp: {zi.date_time}"
                mode = (zi.external_attr >> 16) & 0o7777
                assert mode in (0o755, 0o644), f"Unnormalized zip mode {oct(mode)} on {zi.filename}"
                win_modes[zi.filename[len(top) + 1 :]] = mode
            assert win_modes.get("LICENSE") == 0o644, f"Expected LICENSE mode 0644 in zip, got {oct(win_modes.get('LICENSE', 0))}"

        print(
            f"  [PASS] Windows .zip unit check passed ({info1['sizeBytes']:,} bytes, "
            f"reproducible sha256={info1['sha256'][:16]}..., 0 decoys leaked)",
            flush=True,
        )


# ----------------------------------------------------------------------------
# Suite 5: Allowlist extensibility (`tools/debug/`) &
#          symlink escape rejection during collection
# ----------------------------------------------------------------------------
def suite5_extensibility_and_symlink_escape_tests() -> None:
    print("[Suite 5] Testing optional debug pretty-printer extensibility & input symlink escape rejection...", flush=True)
    with tempfile.TemporaryDirectory(prefix="thea-ext-test-") as td:
        base = Path(td).resolve()
        stage = base / "repo"
        stage.mkdir()

        # Copy required allowlisted inputs cleanly (no symlinks) into staging repo
        for rel in (
            "LICENSE",
            "tools/release-readme.md",
            "bin/thea.cmd",
            *pr.PUBLIC_TOOL_FILES,
            *pr.RUNTIME_C_SOURCES,
        ):
            src = ROOT / rel
            dst = stage / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        for tree in ("library", "examples", "editors"):
            shutil.copytree(ROOT / tree, stage / tree, symlinks=False)

        mock_win = base / "win_build"
        mock_obj = mock_win / "obj"
        mock_obj.mkdir(parents=True)
        for name in ("thea.exe", "thea-compiler.exe", "thea-tooling.exe"):
            (mock_win / name).write_bytes(b"MZ" + name.encode("ascii"))
        (mock_obj / "thea_llvm_runtime.obj").write_bytes(b"COFF")
        (mock_obj / "thea_llvm_runtime.bc").write_bytes(b"BC\xc0\xdeclean")

        # Add optional debugger pretty-printers (`tools/debug/`) plus a decoy Python CLI file
        (stage / "tools" / "thea_legacy.py").write_text("# must NOT be packaged\n", encoding="utf-8")
        dbg_dir = stage / "tools" / "debug"
        dbg_dir.mkdir(parents=True)
        (dbg_dir / "thea_lldb.py").write_text("# lldb pretty printers\n", encoding="utf-8")
        (dbg_dir / "setup.sh").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        (dbg_dir / "__pycache__").mkdir()
        (dbg_dir / "__pycache__" / "junk.pyc").write_bytes(b"PYC")

        entries = pr.collect_allowlisted_entries(
            repo_root=stage, target_os="windows", build_dir=mock_win
        )
        entry_modes = {e.rel_path: e.mode for e in entries}
        assert entry_modes.get("LICENSE") == 0o644, entry_modes.get("LICENSE")
        assert "tools/thea_legacy.py" not in entry_modes, "Unallowlisted Python script leaked into release entries!"
        assert entry_modes.get("tools/debug/thea_lldb.py") == 0o644, entry_modes.get("tools/debug/thea_lldb.py")
        assert entry_modes.get("tools/debug/setup.sh") == 0o755, entry_modes.get("tools/debug/setup.sh")
        assert not any("__pycache__" in k for k in entry_modes), "Decoy __pycache__ leaked from tools/debug!"

        # Symlink escape inside examples/ and tools/debug/ must fail loudly
        if hasattr(os, "symlink"):
            outside_secret = base / "outside_secret.txt"
            outside_secret.write_text("TOP SECRET\n", encoding="utf-8")
            evil_link = stage / "examples" / "escape_link.th"
            can_symlink = True
            try:
                os.symlink(outside_secret, evil_link)
            except OSError:
                if os.name != "nt":
                    raise
                can_symlink = False
            if can_symlink:
                try:
                    pr.collect_allowlisted_entries(
                        repo_root=stage, target_os="windows", build_dir=mock_win
                    )
                except pr.ReleasePackagingError:
                    pass
                else:
                    raise AssertionError("collect_allowlisted_entries FAILED to reject symlink escape in examples/!")
                evil_link.unlink()

                evil_dbg_link = dbg_dir / "escape.py"
                os.symlink(outside_secret, evil_dbg_link)
                try:
                    pr.collect_allowlisted_entries(
                        repo_root=stage, target_os="windows", build_dir=mock_win
                    )
                except pr.ReleasePackagingError:
                    pass
                else:
                    raise AssertionError("collect_allowlisted_entries FAILED to reject symlink escape in tools/debug/!")
                evil_dbg_link.unlink()

    print("  [PASS] Optional tools/debug/ collected cleanly (0 Python CLI wrappers); symlink escapes rejected", flush=True)


def main() -> int:
    suite1_validate_workflows()
    suite2_denylist_unit_tests()
    info = suite3_live_host_packaging_and_verify()
    suite4_windows_zip_packaging_unit_tests()
    suite5_extensibility_and_symlink_escape_tests()
    print(
        f"\nALL RELEASE PACKAGING & CI WORKFLOW CHECKS PASSED!\n"
        f"  Host archive: {Path(info['archivePath']).name} ({info['sizeBytes']:,} bytes)\n"
        f"  Host SHA-256: {info['sha256']}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
