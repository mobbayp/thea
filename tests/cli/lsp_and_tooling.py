#!/usr/bin/env python3
"""Permanent cross-platform verification suite for Thea's native self-hosted
LSP server & developer tooling (`tools/tooling.th` -> `build/mac/thea-tooling`
and `build/win/thea-tooling.exe`).

Verifies:
  1. `src/bridge/ffi/sys.c` compiles cleanly under `-Wall -Wextra -Werror` and
     defines all 7 cross-platform stdio/process/path helpers in BOTH `#ifdef _WIN32`
     and POSIX branches.
  2. `tools/tooling.th` compiles cleanly to `x86_64-pc-windows-msvc` LLVM IR with
     0 errors, declaring the portable `@thea_sys_*` helpers and ZERO raw POSIX
     `@read`/`@write`/`@access`/`@realpath`/`@getpid`/`@unlink`/`@getenv`/`@strlen`.
  3. Shell launcher & build scripts (`bin/thea`, `tools/build_macos.py`,
     `tools/build_windows.py`) pass syntax checks cleanly.
  4. Live `./bin/thea doctor`, `./bin/thea doctor --json`, and native
     `./build/mac/thea doctor --json` (zero Python in PATH) report healthy unified LLVM toolchain.
  5. Live `./bin/thea fmt`, `./bin/thea fmt --check`, `./bin/thea lint`, and
     `./bin/thea doc` on real `.th` files.
  6. Full live JSON-RPC 2.0 `thea lsp` stdio session via `./bin/thea lsp` AND
     native `./build/mac/thea lsp` (zero Python in PATH):
     initialize -> initialized -> didOpen (valid + broken) -> publishDiagnostics ->
     hover -> definition -> documentSymbol -> completion -> formatting ->
     shutdown -> exit.
"""

from __future__ import annotations

import json
import os
import platform
import re
import select
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

if platform.system() == "Linux":
    from build_linux import LINUX_BUILD as HOST_BUILD, find_clang, llvm_target_simd_flags  # noqa: E402
else:
    from build_macos import MAC_BUILD as HOST_BUILD, find_clang, llvm_target_simd_flags  # noqa: E402
from package_release import build_pythonless_path  # noqa: E402

BIN_THEA = ROOT / "bin" / "thea"
THEA_BIN = HOST_BUILD / "thea"
COMPILER_BIN = HOST_BUILD / "thea-compiler"
TOOLING_BIN = HOST_BUILD / "thea-tooling"
SYS_C = ROOT / "src" / "bridge" / "ffi" / "sys.c"
TOOLING_TH = ROOT / "tools" / "tooling.th"


def run_cmd(
    cmd: list[str],
    *,
    cwd: Path = ROOT,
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


def send_lsp(proc: subprocess.Popen[bytes], payload: dict) -> None:
    assert proc.stdin is not None
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
    proc.stdin.write(header + body)
    proc.stdin.flush()


def read_exact_with_timeout(fd: int, n: int, deadline: float) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError(f"Timed out reading {n} bytes from LSP stdout (got {len(buf)})")
        r, _, _ = select.select([fd], [], [], rem)
        if not r:
            raise TimeoutError(f"Timed out waiting for LSP stdout ({len(buf)}/{n} bytes)")
        chunk = os.read(fd, n - len(buf))
        if not chunk:
            raise EOFError(f"Unexpected EOF from LSP stdout ({len(buf)}/{n} bytes)")
        buf.extend(chunk)
    return bytes(buf)


def read_lsp(proc: subprocess.Popen[bytes], timeout: float = 15.0) -> dict:
    assert proc.stdout is not None
    fd = proc.stdout.fileno()
    deadline = time.monotonic() + timeout
    header_buf = bytearray()
    while not header_buf.endswith(b"\r\n\r\n"):
        header_buf.extend(read_exact_with_timeout(fd, 1, deadline))
        if len(header_buf) > 16384:
            raise RuntimeError(f"LSP header too large: {header_buf[:200]!r}")
    header_text = header_buf.decode("ascii", errors="replace")
    content_length = None
    for line in header_text.split("\r\n"):
        if line.lower().startswith("content-length:"):
            content_length = int(line.split(":", 1)[1].strip())
    if content_length is None:
        raise RuntimeError(f"Missing Content-Length header: {header_text!r}")
    body = read_exact_with_timeout(fd, content_length, deadline)
    return json.loads(body.decode("utf-8"))


def wait_for_lsp_id(proc: subprocess.Popen[bytes], req_id: int, timeout: float = 15.0) -> tuple[dict, list[dict]]:
    notifications: list[dict] = []
    deadline = time.monotonic() + timeout
    while True:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError(f"Timed out waiting for LSP response id={req_id}")
        msg = read_lsp(proc, timeout=rem)
        if msg.get("id") == req_id:
            return msg, notifications
        notifications.append(msg)


def wait_for_publish_diagnostics(
    proc: subprocess.Popen[bytes], uri: str, timeout: float = 15.0
) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError(f"Timed out waiting for publishDiagnostics for {uri}")
        msg = read_lsp(proc, timeout=rem)
        if msg.get("method") == "textDocument/publishDiagnostics":
            params = msg.get("params", {})
            if params.get("uri") == uri:
                return params


def test_sys_c_and_wrappers() -> None:
    clang = find_clang()
    simd_flags = llvm_target_simd_flags()
    with tempfile.TemporaryDirectory(prefix="thea_lsp_sysc_") as td:
        obj = Path(td) / "sys.o"
        res = run_cmd(
            [clang, "-std=c11", "-O3", *simd_flags, "-Wall", "-Wextra", "-Werror", "-c", str(SYS_C), "-o", str(obj)]
        )
        assert res.returncode == 0, f"sys.c compile failed:\n{res.stderr}"

    src = SYS_C.read_text(encoding="utf-8")
    win_start = src.find("#ifdef _WIN32")
    posix_start = src.find("#else /* POSIX */")
    assert win_start >= 0 and posix_start > win_start, "Expected #ifdef _WIN32 / #else /* POSIX */ split in sys.c"
    win_part = src[win_start:posix_start]
    posix_part = src[posix_start:]

    required_helpers = [
        "thea_sys_stdio_set_binary",
        "thea_sys_stdio_write",
        "thea_sys_stdio_read_exact",
        "thea_sys_stdio_read_line",
        "thea_sys_stdio_redirect_stdout_to_stderr",
        "thea_sys_stdio_restore_stdout",
        "thea_sys_getpid",
        "thea_sys_path_access",
        "thea_sys_realpath",
        "thea_sys_self_exe",
        "thea_sys_fs_symlink",
        "thea_sys_fs_readlink",
        "thea_sys_fs_samefile",
        "thea_sys_fs_make_writable",
        "thea_sys_fs_chmod_exec",
        "thea_sys_proc_exec",
        "thea_sys_proc_run_inherit",
    ]
    for sym in required_helpers:
        assert f"{sym}(" in win_part, f"Missing {sym} in #ifdef _WIN32 section of sys.c"
        assert f"{sym}(" in posix_part, f"Missing {sym} in POSIX section of sys.c"

    res_sh = run_cmd(["sh", "-n", str(BIN_THEA)])
    assert res_sh.returncode == 0, f"bin/thea syntax error:\n{res_sh.stderr}"

    res_py = run_cmd(
        [
            sys.executable,
            "-m",
            "py_compile",
            str(ROOT / "tools" / "build_macos.py"),
            str(ROOT / "tools" / "build_linux.py"),
            str(ROOT / "tools" / "build_windows.py"),
        ]
    )
    assert res_py.returncode == 0, f"py_compile failed:\n{res_py.stderr}"
    assert THEA_BIN.is_file() and os.access(THEA_BIN, os.X_OK), f"Missing native CLI binary: {THEA_BIN}"
    print("  [PASS] 1. sys.c (-Wall -Wextra -Werror + Win32/POSIX 17-helper parity) & native CLI/launcher syntax", flush=True)


def test_windows_llvm_ir_portability() -> None:
    assert COMPILER_BIN.is_file(), f"Missing compiler binary: {COMPILER_BIN}"
    with tempfile.TemporaryDirectory(prefix="thea_lsp_winir_") as td:
        win_ll = Path(td) / "tooling_win.ll"
        res = run_cmd(
            [
                str(COMPILER_BIN),
                "llvm",
                str(TOOLING_TH),
                str(win_ll),
                str(ROOT / "library"),
                "x86_64-pc-windows-msvc",
                "speed",
            ],
            timeout=180.0,
        )
        assert res.returncode == 0, f"Windows LLVM IR emit failed:\n{res.stdout}\n{res.stderr}"
        ir = win_ll.read_text(encoding="utf-8")
        assert 'target triple = "x86_64-pc-windows-msvc"' in ir, "Missing Windows target triple in IR"

        for sym in [
            "thea_sys_stdio_set_binary",
            "thea_sys_stdio_write",
            "thea_sys_stdio_read_exact",
            "thea_sys_stdio_read_line",
            "thea_sys_getpid",
            "thea_sys_path_access",
            "thea_sys_realpath",
        ]:
            assert f"@{sym}(" in ir, f"Expected portable declaration @{sym} in Windows IR"

        decls = [line for line in ir.splitlines() if line.startswith("declare ")]
        forbidden_posix = ["read", "write", "access", "realpath", "getpid", "unlink", "getenv", "strlen"]
        for sym in forbidden_posix:
            pat = re.compile(rf"@{sym}\(")
            bad = [d for d in decls if pat.search(d)]
            assert not bad, f"Found raw POSIX declaration @{sym} in Windows IR: {bad}"

    print(f"  [PASS] 2. Windows x86_64-pc-windows-msvc LLVM IR emit ({len(ir):,} bytes, 0 raw POSIX decls)", flush=True)


def test_doctor_fmt_lint_doc() -> None:
    assert TOOLING_BIN.is_file(), f"Missing tooling binary: {TOOLING_BIN}"

    # 3a. `bin/thea doctor` (text + JSON) and native `build/mac/thea doctor --json` (zero Python PATH)
    with tempfile.TemporaryDirectory(prefix="thea_lsp_pyless_") as py_td:
        pyless_env = dict(os.environ)
        pyless_env["PATH"] = build_pythonless_path(
            pyless_env.get("PATH", ""), prepend_dirs=[], shim_root=Path(py_td), is_windows=False
        )
        r_doc_txt = run_cmd([str(BIN_THEA), "doctor"], env=pyless_env)
        assert r_doc_txt.returncode == 0, f"thea doctor failed:\n{r_doc_txt.stdout}\n{r_doc_txt.stderr}"
        assert "Overall status: HEALTHY" in r_doc_txt.stdout, r_doc_txt.stdout

        r_doc_json = run_cmd([str(BIN_THEA), "doctor", "--json"], env=pyless_env)
        assert r_doc_json.returncode == 0, f"thea doctor --json failed:\n{r_doc_json.stdout}\n{r_doc_json.stderr}"
        dj = json.loads(r_doc_json.stdout)
        assert dj["healthy"] is True, dj
        assert dj["compiler"]["ok"] is True, dj
        assert dj["selfHosted"]["available"] is True, dj
        assert Path(dj["selfHosted"]["path"]) == HOST_BUILD / "stage2.ll", dj
        assert dj["toolingBinary"]["ok"] is True, dj
        assert dj["library"]["ok"] is True and dj["library"]["moduleCount"] > 10, dj
        assert dj["cacheDir"]["writable"] is True, dj

        r_mac_doc = run_cmd([str(THEA_BIN), "doctor", "--json"], env=pyless_env)
        assert r_mac_doc.returncode == 0, f"build/mac/thea doctor --json failed:\n{r_mac_doc.stderr}"
        assert json.loads(r_mac_doc.stdout)["healthy"] is True

    with tempfile.TemporaryDirectory(prefix="thea_lsp_tools_") as td:
        tmp = Path(td)

        # 3b. `fmt` and `fmt --check`
        unfmt = tmp / "sample_fmt.th"
        unfmt.write_text("add(a:Int,b:Int)->Int\n  a+b\n\nprint(add(2,3))\n", encoding="utf-8")
        r_chk_bad = run_cmd([str(BIN_THEA), "fmt", "--check", str(unfmt)])
        assert r_chk_bad.returncode != 0, "Expected fmt --check to flag unformatted file"

        r_fmt_write = run_cmd([str(BIN_THEA), "fmt", "--write", str(unfmt)])
        assert r_fmt_write.returncode == 0, f"thea fmt --write failed:\n{r_fmt_write.stdout}\n{r_fmt_write.stderr}"

        r_chk_ok = run_cmd([str(BIN_THEA), "fmt", "--check", str(unfmt)])
        assert r_chk_ok.returncode == 0, f"fmt --check failed after formatting:\n{r_chk_ok.stdout}\n{r_chk_ok.stderr}"

        # 3c. `lint` on clean & broken files
        clean_file = tmp / "clean.th"
        clean_file.write_text(
            "add_two(a: Int, b: Int) -> Int\n"
            "  a + b\n"
            "\n"
            "print(add_two(10, 32))\n",
            encoding="utf-8",
        )
        r_lint_ok = run_cmd([str(BIN_THEA), "lint", str(clean_file)])
        assert r_lint_ok.returncode == 0, f"thea lint failed on valid file:\n{r_lint_ok.stdout}\n{r_lint_ok.stderr}"

        broken_file = tmp / "broken.th"
        broken_file.write_text("bad_val: Int = \"not an int\"\nprint(bad_val)\n", encoding="utf-8")
        r_lint_bad = run_cmd([str(BIN_THEA), "lint", str(broken_file)])
        assert r_lint_bad.returncode != 0, "Expected thea lint to report type error on broken file"

        # 3d. `doc`
        doc_src = tmp / "documented.th"
        doc_src.write_text(
            "/// Computes the Euclidean dot product of two 2D points.\n"
            "public\n"
            "dot2(ax: Int, ay: Int, bx: Int, by: Int) -> Int\n"
            "  ax * bx + ay * by\n",
            encoding="utf-8",
        )
        doc_out = tmp / "documented.md"
        r_doc = run_cmd([str(BIN_THEA), "doc", str(doc_src), "-o", str(doc_out)])
        assert r_doc.returncode == 0, f"thea doc failed:\n{r_doc.stdout}\n{r_doc.stderr}"
        assert doc_out.is_file(), f"Expected doc output file at {doc_out}"
        doc_text = doc_out.read_text(encoding="utf-8")
        assert "dot2" in doc_text, f"Expected dot2 in generated docs, got:\n{doc_text}"

        # 3e. `repl` quick non-interactive smoke (`:type` + `:doc` + live eval + `:quit`)
        r_repl = subprocess.run(
            [str(BIN_THEA), "repl"],
            input=":type 1 + 2\n:doc len\n1 + 41\n:quit\n",
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=30.0,
        )
        assert r_repl.returncode == 0, f"thea repl failed:\n{r_repl.stdout}\n{r_repl.stderr}"
        assert "1 + 2 : Int" in r_repl.stdout, f"Unexpected repl :type output:\n{r_repl.stdout}"
        assert "42" in r_repl.stdout, f"Unexpected repl eval output:\n{r_repl.stdout}"

    print(
        f"  [PASS] 3. doctor (healthy=true, {dj['library']['moduleCount']} stdlib modules), "
        f"fmt/--check, lint, doc, & repl",
        flush=True,
    )


def test_lsp_full_session() -> None:
    with tempfile.TemporaryDirectory(prefix="thea_lsp_session_") as td:
        ws = Path(td).resolve()
        valid_path = ws / "sample_valid.th"
        valid_src = (
            "/// A 2D integer point.\n"
            "class Point\n"
            "  x: Int\n"
            "  y: Int\n"
            "\n"
            "/// Adds two points coordinate-wise.\n"
            "add_points(a: Point, b: Point) -> Point\n"
            "  Point(a.x + b.x, a.y + b.y)\n"
            "\n"
            "p1 = Point(3, 4)\n"
            "p2 = Point(5, 6)\n"
            "res = add_points(p1, p2)\n"
            "print(res.x + res.y)\n"
        )
        valid_path.write_text(valid_src, encoding="utf-8")
        valid_uri = valid_path.as_uri()

        broken_path = ws / "sample_broken.th"
        broken_src = (
            "wrong_fn(x: Int) -> Int\n"
            "  x + \"boom\"\n"
            "\n"
            "print(wrong_fn(1))\n"
        )
        broken_path.write_text(broken_src, encoding="utf-8")
        broken_uri = broken_path.as_uri()

        unfmt_path = ws / "sample_unfmt.th"
        unfmt_src = "add2(a: Int,b: Int) -> Int   \n  a   +   b\n\n\n\nprint(add2(4,5))\n"
        unfmt_path.write_text(unfmt_src, encoding="utf-8")
        unfmt_uri = unfmt_path.as_uri()

        proc = subprocess.Popen(
            [str(BIN_THEA), "lsp"],
            cwd=str(ROOT),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            # 1. initialize
            send_lsp(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"processId": os.getpid(), "rootUri": ws.as_uri(), "capabilities": {}},
                },
            )
            init_resp, _ = wait_for_lsp_id(proc, 1)
            caps = init_resp["result"]["capabilities"]
            for cap in (
                "hoverProvider",
                "definitionProvider",
                "documentSymbolProvider",
                "completionProvider",
                "documentFormattingProvider",
            ):
                assert caps.get(cap), f"Missing LSP capability {cap}: {caps}"

            # 2. initialized
            send_lsp(proc, {"jsonrpc": "2.0", "method": "initialized", "params": {}})

            # 3. didOpen valid file -> 0 error diagnostics
            send_lsp(
                proc,
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didOpen",
                    "params": {
                        "textDocument": {
                            "uri": valid_uri,
                            "languageId": "thea",
                            "version": 1,
                            "text": valid_src,
                        }
                    },
                },
            )
            diag_valid = wait_for_publish_diagnostics(proc, valid_uri)
            valid_errors = [d for d in diag_valid.get("diagnostics", []) if d.get("severity", 1) == 1]
            assert len(valid_errors) == 0, f"Expected 0 error diagnostics on valid file, got: {diag_valid}"

            # 4. didOpen broken file -> >= 1 error diagnostic
            send_lsp(
                proc,
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didOpen",
                    "params": {
                        "textDocument": {
                            "uri": broken_uri,
                            "languageId": "thea",
                            "version": 1,
                            "text": broken_src,
                        }
                    },
                },
            )
            diag_broken = wait_for_publish_diagnostics(proc, broken_uri)
            broken_errors = [d for d in diag_broken.get("diagnostics", []) if d.get("severity", 1) == 1]
            assert len(broken_errors) >= 1, f"Expected >= 1 error diagnostic on broken file, got: {diag_broken}"
            assert broken_errors[0].get("message"), f"Empty diagnostic message: {broken_errors[0]}"

            # 5. hover on `add_points` call (line 11, char 8 -> `res = add_points(p1, p2)`)
            send_lsp(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "textDocument/hover",
                    "params": {
                        "textDocument": {"uri": valid_uri},
                        "position": {"line": 11, "character": 8},
                    },
                },
            )
            hover_resp, _ = wait_for_lsp_id(proc, 2)
            assert hover_resp.get("result") is not None, f"Hover returned null: {hover_resp}"
            hover_contents = json.dumps(hover_resp["result"])
            assert "add_points" in hover_contents, f"Unexpected hover result: {hover_resp}"

            # 6. definition on `add_points` call (line 11, char 8) -> line 6
            send_lsp(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "textDocument/definition",
                    "params": {
                        "textDocument": {"uri": valid_uri},
                        "position": {"line": 11, "character": 8},
                    },
                },
            )
            def_resp, _ = wait_for_lsp_id(proc, 3)
            def_res = def_resp.get("result")
            assert def_res is not None, f"Definition returned null: {def_resp}"
            locs = def_res if isinstance(def_res, list) else [def_res]
            assert len(locs) >= 1, f"No definition locations: {def_resp}"
            assert locs[0]["uri"] == valid_uri, f"Definition URI mismatch: {locs[0]}"
            assert locs[0]["range"]["start"]["line"] == 6, f"Expected def on line 6, got: {locs[0]}"

            # 7. documentSymbol on valid file
            send_lsp(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "textDocument/documentSymbol",
                    "params": {"textDocument": {"uri": valid_uri}},
                },
            )
            sym_resp, _ = wait_for_lsp_id(proc, 4)
            syms = sym_resp.get("result") or []
            sym_names = {s.get("name") for s in syms}
            assert "Point" in sym_names and "add_points" in sym_names, f"Missing expected symbols: {sym_names}"

            # 8. completion inside valid file
            send_lsp(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "textDocument/completion",
                    "params": {
                        "textDocument": {"uri": valid_uri},
                        "position": {"line": 11, "character": 9},
                    },
                },
            )
            comp_resp, _ = wait_for_lsp_id(proc, 5)
            comp_res = comp_resp.get("result")
            items = comp_res.get("items", []) if isinstance(comp_res, dict) else (comp_res or [])
            labels = {it.get("label") for it in items}
            assert "add_points" in labels, f"Expected add_points in completion labels: {sorted(labels)[:20]}"

            # 9. didOpen unformatted doc + formatting
            send_lsp(
                proc,
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didOpen",
                    "params": {
                        "textDocument": {
                            "uri": unfmt_uri,
                            "languageId": "thea",
                            "version": 1,
                            "text": unfmt_src,
                        }
                    },
                },
            )
            _ = wait_for_publish_diagnostics(proc, unfmt_uri)
            send_lsp(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "textDocument/formatting",
                    "params": {
                        "textDocument": {"uri": unfmt_uri},
                        "options": {"tabSize": 2, "insertSpaces": True},
                    },
                },
            )
            fmt_resp, _ = wait_for_lsp_id(proc, 6)
            edits = fmt_resp.get("result")
            assert isinstance(edits, list) and len(edits) >= 1, f"Expected formatting TextEdits, got: {fmt_resp}"
            new_text = edits[0].get("newText", "")
            assert "add2(a: Int, b: Int) -> Int" in new_text and "a + b" in new_text, f"Unexpected formatted text: {edits}"

            # 10. shutdown + exit
            send_lsp(proc, {"jsonrpc": "2.0", "id": 7, "method": "shutdown", "params": None})
            shut_resp, _ = wait_for_lsp_id(proc, 7)
            assert shut_resp.get("result") is None, f"Expected null shutdown result: {shut_resp}"
            send_lsp(proc, {"jsonrpc": "2.0", "method": "exit", "params": None})
            rc = proc.wait(timeout=10.0)
            assert rc == 0, f"LSP exited with non-zero code {rc}, stderr={proc.stderr.read().decode() if proc.stderr else ''}"
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

        # 11. Verify native `build/mac/thea lsp` preserves raw binary stdio cleanly (zero Python)
        pyless_env = dict(os.environ)
        pyless_env["PATH"] = build_pythonless_path(
            pyless_env.get("PATH", ""), prepend_dirs=[], shim_root=ws / "_pyless", is_windows=False
        )
        proc2 = subprocess.Popen(
            [str(THEA_BIN), "lsp"],
            cwd=str(ROOT),
            env=pyless_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            send_lsp(
                proc2,
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "initialize",
                    "params": {"processId": os.getpid(), "rootUri": ws.as_uri(), "capabilities": {}},
                },
            )
            init2, _ = wait_for_lsp_id(proc2, 10)
            assert init2["result"]["capabilities"].get("hoverProvider") is True
            send_lsp(proc2, {"jsonrpc": "2.0", "id": 11, "method": "shutdown", "params": None})
            _ = wait_for_lsp_id(proc2, 11)
            send_lsp(proc2, {"jsonrpc": "2.0", "method": "exit", "params": None})
            assert proc2.wait(timeout=10.0) == 0
        finally:
            if proc2.poll() is None:
                proc2.kill()
                proc2.wait()

    print(
        "  [PASS] 4. Live JSON-RPC 2.0 `thea lsp` full session "
        "(initialize, didOpen valid/broken diagnostics, hover, definition, "
        "documentSymbol, completion, formatting, shutdown, exit + native zero-Python CLI)",
        flush=True,
    )


def test_lsp_malformed_headers_and_cold_rebuild_stdout() -> None:
    # 5a. Hostile / malformed Content-Length headers & truncated body -> clean exit 0 (zero abort!)
    hostile_frames = [
        ("overflow", b"Content-Length: 99999999999999999999999999999\r\n\r\n"),
        ("non_numeric", b"Content-Length: abc\r\n\r\n"),
        ("negative", b"Content-Length: -5\r\n\r\n"),
        ("truncated_body", b"Content-Length: 100\r\n\r\n{\"short\":1}"),
    ]
    for label, payload in hostile_frames:
        res = subprocess.run(
            [str(BIN_THEA), "lsp"],
            input=payload,
            cwd=str(ROOT),
            capture_output=True,
            timeout=15.0,
        )
        assert res.returncode == 0, (
            f"LSP did not exit cleanly on hostile frame '{label}': rc={res.returncode} "
            f"stderr={res.stderr.decode('utf-8', errors='replace')!r}"
        )
        assert b"invalid Int text" not in res.stderr, f"Aborted on '{label}': {res.stderr!r}"

    with tempfile.TemporaryDirectory(prefix="thea_lsp_cold_") as py_td:
        pyless_env = dict(os.environ)
        pyless_env["PATH"] = build_pythonless_path(
            pyless_env.get("PATH", ""), prepend_dirs=[], shim_root=Path(py_td), is_windows=False
        )

        # 5b. Cold auto-rebuild via native `build/mac/thea doctor --json` (zero Python!) after removing `build/mac/thea-tooling`:
        # MUST rebuild quietly and emit pure valid JSON on stdout with ZERO `[ok]` build text!
        if TOOLING_BIN.is_file():
            TOOLING_BIN.unlink()
        r_cold = run_cmd([str(THEA_BIN), "doctor", "--json"], env=pyless_env, timeout=120.0)
        assert r_cold.returncode == 0, f"Cold native thea doctor --json failed:\n{r_cold.stdout}\n{r_cold.stderr}"
        assert "[ok]" not in r_cold.stdout, f"Build chatter leaked into stdout:\n{r_cold.stdout}"
        parsed = json.loads(r_cold.stdout)
        assert parsed["healthy"] is True and parsed["toolingBinary"]["ok"] is True, parsed
        assert TOOLING_BIN.is_file(), "Cold doctor --json should have rebuilt build/mac/thea-tooling"

        # 5c. Cold auto-rebuild via native `build/mac/thea lsp` (zero Python!) after making binary older than `tools/tooling.th`:
        # verifies mtime staleness check triggers quiet rebuild with pure LSP framing on stdout!
        old_mtime = TOOLING_TH.stat().st_mtime - 60.0
        os.utime(TOOLING_BIN, (old_mtime, old_mtime))
        proc = subprocess.Popen(
            [str(THEA_BIN), "lsp"],
            cwd=str(ROOT),
            env=pyless_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            send_lsp(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 99,
                    "method": "initialize",
                    "params": {"processId": os.getpid(), "rootUri": ROOT.as_uri(), "capabilities": {}},
                },
            )
            init_resp, _ = wait_for_lsp_id(proc, 99, timeout=120.0)
            assert init_resp["result"]["capabilities"].get("hoverProvider") is True
            send_lsp(proc, {"jsonrpc": "2.0", "id": 100, "method": "shutdown", "params": None})
            _ = wait_for_lsp_id(proc, 100)
            send_lsp(proc, {"jsonrpc": "2.0", "method": "exit", "params": None})
            assert proc.wait(timeout=10.0) == 0
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        assert TOOLING_BIN.stat().st_mtime >= TOOLING_TH.stat().st_mtime, "Stale tooling binary was not rebuilt"

    print(
        "  [PASS] 5. Hostile Content-Length hardening (overflow/abc/-5/truncated -> exit 0) "
        "& quiet cold/stale rebuild stdout cleanliness (doctor --json & lsp)",
        flush=True,
    )


def main() -> int:
    t0 = time.perf_counter()
    print("Running Thea Cross-Platform Native LSP & Developer Tooling Suite...", flush=True)
    test_sys_c_and_wrappers()
    test_windows_llvm_ir_portability()
    test_doctor_fmt_lint_doc()
    test_lsp_full_session()
    test_lsp_malformed_headers_and_cold_rebuild_stdout()
    dt = time.perf_counter() - t0
    print(f"\nALL THEA LSP & TOOLING CHECKS PASSED ({dt:.2f}s)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
