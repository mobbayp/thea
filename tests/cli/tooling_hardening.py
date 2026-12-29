#!/usr/bin/env python3
"""Comprehensive regression & adversarial fuzz suite for `tools/tooling.th`.

Locks down every real bug discovered across `thea fmt`, `thea lsp`, `thea lint`,
`thea doc`, `thea repl`, and `thea doctor`:
  1. Full corpus `thea fmt` idempotency (`fmt(fmt(x)) == fmt(x)`) and
     semantics/typecheck preservation across ALL real `.th` files in
     `library/`, `examples/`, and `src/compiler/` (temp mirror only).
  2. Adversarial `thea fmt` edge cases including f-strings with nested double/
     single/escaped-quote strings, format specs, nested f-strings, CRLF,
     UTF-8/emoji, comments with quotes/braces, syntax errors, directory
     recursion, and clean CLI error handling (zero `abort()`).
  3. Adversarial JSON-RPC 2.0 `thea lsp` fuzzing: case-insensitive
     `Content-Length`, `-32601` unknown method, `-32600` invalid request &
     post-shutdown rejection, `-32700` parse/UTF-8/oversized recovery,
     incremental multi-edit UTF-16 `didChange`, hover inside function/method
     bodies after emojis with cross-module span isolation, RFC 3986
     percent-encoded cross-file URIs, closed/unknown/empty URI guards,
     out-of-bounds/surrogate positions, pipelined batches, notification with
     `id`, huge payloads, `exit` status codes, and abrupt EOF.
  4. Adversarial `lint`, `doc` (`///` cleanup & above `public`), `repl`
     (multi-line defs, `for` statements, leading spaces, error & `abort()`
     recovery, CRLF, EOF), `doctor` flag validation, and Windows MSVC LLVM IR
     portability (zero raw POSIX declarations).
"""

from __future__ import annotations

import json
import os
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

from build_macos import MAC_BUILD  # noqa: E402

BIN_THEA = ROOT / "bin" / "thea"
COMPILER_BIN = MAC_BUILD / "thea-compiler"
TOOLING_BIN = MAC_BUILD / "thea-tooling"
LIB_ROOT = ROOT / "library"
TOOLING_TH = ROOT / "tools" / "tooling.th"


def run_tool(
    sub: str,
    args: list[str],
    *,
    lib_root: str | Path = LIB_ROOT,
    stdin_text: str | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 60.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(TOOLING_BIN), str(BIN_THEA), str(lib_root), sub, *args],
        cwd=str(ROOT),
        input=stdin_text,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def frame(obj: object, *, header_name: str = "Content-Length", extra_headers: str = "") -> bytes:
    if isinstance(obj, (bytes, bytearray)):
        body = bytes(obj)
    elif isinstance(obj, str):
        body = obj.encode("utf-8")
    else:
        body = json.dumps(obj, separators=(",", ":")).encode("utf-8")
    return f"{extra_headers}{header_name}: {len(body)}\r\n\r\n".encode("ascii") + body


def read_exact(fd: int, n: int, deadline: float) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError(f"LSP read timeout ({len(buf)}/{n} bytes)")
        r, _, _ = select.select([fd], [], [], rem)
        if not r:
            raise TimeoutError(f"LSP select timeout ({len(buf)}/{n} bytes)")
        ch = os.read(fd, n - len(buf))
        if not ch:
            raise EOFError(f"LSP unexpected EOF ({len(buf)}/{n} bytes)")
        buf.extend(ch)
    return bytes(buf)


def read_lsp(proc: subprocess.Popen[bytes], timeout: float = 15.0) -> dict:
    assert proc.stdout is not None
    fd = proc.stdout.fileno()
    deadline = time.monotonic() + timeout
    hdr = bytearray()
    while not hdr.endswith(b"\r\n\r\n"):
        hdr.extend(read_exact(fd, 1, deadline))
        if len(hdr) > 16384:
            raise RuntimeError(f"Oversized LSP header: {hdr[:200]!r}")
    cl = None
    for line in hdr.decode("ascii", "replace").split("\r\n"):
        if line.lower().startswith("content-length:"):
            cl = int(line.split(":", 1)[1].strip())
    assert cl is not None, f"Missing Content-Length in {hdr!r}"
    body = read_exact(fd, cl, deadline)
    return json.loads(body.decode("utf-8"))


def wait_lsp_id(proc: subprocess.Popen[bytes], req_id: int, timeout: float = 15.0) -> tuple[dict, list[dict]]:
    notifs: list[dict] = []
    deadline = time.monotonic() + timeout
    while True:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError(f"Timed out waiting for LSP id={req_id}; got={notifs}")
        msg = read_lsp(proc, timeout=rem)
        if msg.get("id") == req_id:
            return msg, notifs
        notifs.append(msg)


def test_fmt_corpus_idempotency_and_semantics() -> int:
    assert TOOLING_BIN.is_file() and COMPILER_BIN.is_file()
    with tempfile.TemporaryDirectory(prefix="thea_hardening_corpus_") as td:
        tmp = Path(td)
        for d in ("library", "examples", "src"):
            shutil.copytree(ROOT / d, tmp / d)

        files: list[Path] = []
        for d in ("library", "examples", "src/compiler"):
            p = tmp / d
            if p.exists():
                files.extend(sorted(p.rglob("*.th")))

        assert len(files) >= 250, f"Expected >=250 corpus .th files, got {len(files)}"
        tmp_lib = tmp / "library"
        checked_ok = 0
        for f in files:
            rel = f.relative_to(tmp)
            orig = f.read_bytes()
            c_before = subprocess.run(
                [str(COMPILER_BIN), "check", str(f), "", str(tmp_lib)],
                capture_output=True,
                timeout=30.0,
            )
            ok_before = c_before.returncode == 0
            if ok_before:
                checked_ok += 1

            r1 = run_tool("fmt", ["--write", str(f)], lib_root=tmp_lib, timeout=30.0)
            assert r1.returncode == 0, f"fmt pass 1 failed on {rel}: {r1.stderr}"
            p1 = f.read_bytes()

            r2 = run_tool("fmt", ["--write", str(f)], lib_root=tmp_lib, timeout=30.0)
            assert r2.returncode == 0, f"fmt pass 2 failed on {rel}: {r2.stderr}"
            p2 = f.read_bytes()
            assert p1 == p2, f"fmt non-idempotent on {rel}"

            if ok_before:
                c_after = subprocess.run(
                    [str(COMPILER_BIN), "check", str(f), "", str(tmp_lib)],
                    capture_output=True,
                    timeout=30.0,
                )
                assert c_after.returncode == 0, (
                    f"fmt broke compiler check on {rel}:\n"
                    f"STDOUT: {c_after.stdout.decode('utf-8', 'replace')}\n"
                    f"STDERR: {c_after.stderr.decode('utf-8', 'replace')}"
                )
            f.write_bytes(orig)

    print(
        f"  [PASS] 1. Corpus `thea fmt` idempotency & semantics preservation "
        f"({len(files)}/{len(files)} files, {checked_ok}/{checked_ok} compiler-check preserved, 0 crashes)",
        flush=True,
    )
    return len(files)


def test_fmt_adversarial_edge_cases() -> None:
    exact_cases: dict[str, tuple[str, str]] = {
        "empty": ("", ""),
        "only_newlines": ("\n\n\n\n", ""),
        "crlf": (
            "add(a: Int,b: Int) -> Int\r\n  a   +   b\r\n\r\nprint(add(1,2))\r\n",
            "add(a: Int, b: Int) -> Int\n  a + b\n\nprint(add(1, 2))\n",
        ),
        "no_final_nl": ("x = 1\nprint(x)", "x = 1\nprint(x)\n"),
        "utf8_emoji": (
            '// café 日本語 😀\ns = "hello,world   café   😀"\nprint(s)\n',
            '// café 日本語 😀\ns = "hello,world   café   😀"\nprint(s)\n',
        ),
        "comment_with_quotes_braces": (
            'x = 1 // "unclosed,   {brace}\ny = 2\nprint(x + y)\n',
            'x = 1 // "unclosed,   {brace}\ny = 2\nprint(x + y)\n',
        ),
        "url_string": (
            'url = "https://example.com/a,b   c"\nprint(url)\n',
            'url = "https://example.com/a,b   c"\nprint(url)\n',
        ),
        "fstr_nested_dq": (
            'id(s: String) -> String = s\nx = f"pre {id("a,b   c")}   post,here"\nprint(x)\n',
            'id(s: String) -> String = s\nx = f"pre {id("a,b   c")}   post,here"\nprint(x)\n',
        ),
        "fstr_nested_dq_escaped_plus_code": (
            'id(s: String) -> String = s\nx = f"pre {id("a\\"b,c   d")}   post"   +   "x,y   z"\nprint(x)\n',
            'id(s: String) -> String = s\nx = f"pre {id("a\\"b,c   d")}   post" + "x,y   z"\nprint(x)\n',
        ),
        "fstr_nested_sq_and_escaped": (
            'id(s: String) -> String = s\na = f"p {id(\'a,b   c\')}   q"\nb = f"p {id(\\"a,b   c\\")}   q"\nprint(a + b)\n',
            'id(s: String) -> String = s\na = f"p {id(\'a,b   c\')}   q"\nb = f"p {id(\\"a,b   c\\")}   q"\nprint(a + b)\n',
        ),
        "fstr_nested_fstr": (
            'id(s: String) -> String = s\nx = f"outer {f"inner {id("a,b   c")}   mid"}   post"\nprint(x)\n',
            'id(s: String) -> String = s\nx = f"outer {f"inner {id("a,b   c")}   mid"}   post"\nprint(x)\n',
        ),
        "fstr_format_spec_and_expr": (
            'add(a: Int,b: Int) -> Int = a + b\nx = 7\ns = f"{add(1,2)}:{x: >6}   raw,text"\nprint(s)\n',
            'add(a: Int, b: Int) -> Int = a + b\nx = 7\ns = f"{add(1, 2)}:{x: >6}   raw,text"\nprint(s)\n',
        ),
        "fstr_with_trailing_comment": (
            'id(s: String) -> String = s\nx = f"pre {id("a,b   c")}"   // keep   spaces\nprint(x)\n',
            'id(s: String) -> String = s\nx = f"pre {id("a,b   c")}" // keep   spaces\nprint(x)\n',
        ),
        "extern_c_nospace": (
            'extern"C" my_abs(x: I32) -> I32 = "abs"\nprint(Int(my_abs(I32(-5))))\n',
            'extern"C" my_abs(x: I32) -> I32 = "abs"\nprint(Int(my_abs(I32(-5))))\n',
        ),
        "trailing_comma": (
            "xs = [\n  1,\n  2,\n]\nprint(len(xs))\n",
            "xs = [\n  1,\n  2,\n]\nprint(len(xs))\n",
        ),
        "esc_backslash_before_quote": (
            'x = "foo\\\\"   +   "bar,baz   qux"\nprint(x)\n',
            'x = "foo\\\\" + "bar,baz   qux"\nprint(x)\n',
        ),
        "braces_in_str_in_fstr": (
            'x = f"{len("{}")}"   +   "a,b   c"\nprint(x)\n',
            'x = f"{len("{}")}" + "a,b   c"\nprint(x)\n',
        ),
        "esc_backslash_in_fstr_nested": (
            'id(s: String) -> String = s\nx = f"foo\\\\"   +   f"{id("a\\\\")}   {id(\'b\\\\\')}   {id(\\"c\\\\\\")}"\nprint(x)\n',
            'id(s: String) -> String = s\nx = f"foo\\\\" + f"{id("a\\\\")}   {id(\'b\\\\\')}   {id(\\"c\\\\\\")}"\nprint(x)\n',
        ),
        "fstr_map_literal_and_escaped_braces": (
            'x = f"{{{1   +   2}}}   {{raw,   text}}   { { "a": 1,   "b": 2 } }"\nprint(x)\n',
            'x = f"{{{1 + 2}}}   {{raw,   text}}   { { "a": 1, "b": 2 } }"\nprint(x)\n',
        ),
        "if_no_space_quote": (
            'x = if"a,b   c" == "a,b   c" then 1 else 2\nprint(x)\n',
            'x = if"a,b   c" == "a,b   c" then 1 else 2\nprint(x)\n',
        ),
    }

    with tempfile.TemporaryDirectory(prefix="thea_hardening_fmt_") as td:
        tmp = Path(td)
        for name, (src, exp) in exact_cases.items():
            p = tmp / f"{name}.th"
            p.write_text(src, encoding="utf-8")
            r1 = run_tool("fmt", [str(p)])
            assert r1.returncode == 0, f"{name}: fmt failed: {r1.stderr}"
            assert r1.stdout == exp, f"{name}: got {r1.stdout!r}, expected {exp!r}"
            p2 = tmp / f"{name}_p2.th"
            p2.write_text(r1.stdout, encoding="utf-8")
            r2 = run_tool("fmt", [str(p2)])
            assert r2.returncode == 0 and r2.stdout == r1.stdout, f"{name}: not idempotent"
            chk = subprocess.run([str(COMPILER_BIN), "check", str(p2), "", str(LIB_ROOT)], capture_output=True, text=True)
            assert chk.returncode == 0, f"{name}: compiler check failed after fmt: {chk.stdout} {chk.stderr}"

        # Runtime execution check on f-string preservation (proves runtime string value unchanged!)
        fstr_rt = tmp / "fstr_rt.th"
        fstr_rt.write_text(exact_cases["fstr_nested_dq_escaped_plus_code"][0], encoding="utf-8")
        r_run_before = subprocess.run([str(BIN_THEA), "run", str(fstr_rt)], cwd=str(ROOT), capture_output=True, text=True, timeout=60.0)
        assert r_run_before.returncode == 0, r_run_before.stderr
        assert run_tool("fmt", ["--write", str(fstr_rt)]).returncode == 0
        r_run_after = subprocess.run([str(BIN_THEA), "run", str(fstr_rt)], cwd=str(ROOT), capture_output=True, text=True, timeout=60.0)
        assert r_run_after.returncode == 0 and r_run_after.stdout == r_run_before.stdout, (
            r_run_before.stdout,
            r_run_after.stdout,
        )

        # Syntax error, unclosed f-strings/braces, & tab-indented files must exit 1 without mutating file
        for bad_name, bad_src in (
            ("syntax_err.th", "foo(a: Int ->\n  1 +\n"),
            ("tabs.th", "f(x: Int) -> Int\n\tx + 1\n"),
            ("unclosed_fstr.th", 'x = f"unclosed {1 + 2\n'),
            ("unclosed_fspec.th", 'x = f"{1: >6\n'),
            ("unclosed_brace.th", 'x = f"{ { { (\n'),
            ("unclosed_dq.th", 'x = "unclosed \\\n'),
        ):
            bp = tmp / bad_name
            bp.write_text(bad_src, encoding="utf-8")
            rb = run_tool("fmt", ["--write", str(bp)], timeout=10.0)
            assert rb.returncode == 1 and "fmt error:" in rb.stderr, (bad_name, rb)
            assert bp.read_text(encoding="utf-8") == bad_src, f"{bad_name} was corrupted!"

        # Directory recursion (`fmt --check <dir>` and `fmt --write <dir>`) + symlink loop & escape safety
        outside = tmp / "outside_escape.th"
        outside.write_text("add(a:Int,b:Int)->Int=a+b\n", encoding="utf-8")
        sub = tmp / "pkg"
        sub.mkdir()
        (sub / "m.th").write_text("add(a: Int,b: Int) -> Int = a+b\n", encoding="utf-8")
        (sub / "loop_a").symlink_to(".")
        (sub / "loop_b").symlink_to(".")
        (sub / "loop_parent").symlink_to("..")
        (sub / "broken_link").symlink_to(tmp / "nonexistent_target")
        (sub / "escape.th").symlink_to(outside)
        r_sym_chk = run_tool("fmt", ["--check", str(sub)], timeout=10.0)
        assert r_sym_chk.returncode == 1 and len(r_sym_chk.stdout.strip().splitlines()) == 1, r_sym_chk
        assert run_tool("fmt", ["--write", str(sub)], timeout=10.0).returncode == 0
        assert run_tool("fmt", ["--check", str(sub)], timeout=10.0).returncode == 0
        assert outside.read_text(encoding="utf-8") == "add(a:Int,b:Int)->Int=a+b\n", "symlink escape target mutated!"
        assert run_tool("lint", [str(sub)], timeout=10.0).returncode == 0
        # Top-level explicitly-passed symlinked dir is still entered cleanly
        top_link = tmp / "pkg_link"
        top_link.symlink_to(sub)
        assert run_tool("fmt", ["--check", str(top_link)], timeout=10.0).returncode == 0

        # Missing file, unknown flag, no args -> clean stderr + exit 1 (zero abort!)
        rm = run_tool("fmt", [str(tmp / "missing.th")])
        assert rm.returncode == 1 and "cannot read" in rm.stderr and "missing.th" in rm.stderr, rm
        ru = run_tool("fmt", ["--bogus", str(sub / "m.th")])
        assert ru.returncode == 1 and "unknown option" in ru.stderr, ru
        rn = run_tool("fmt", [])
        assert rn.returncode == 1 and "usage:" in rn.stderr, rn

    print(
        f"  [PASS] 2. Adversarial `thea fmt` edge cases ({len(exact_cases)} exact + live f-string runtime parity, "
        f"dir recursion, syntax/tab/missing/flag guards)",
        flush=True,
    )


def test_lsp_adversarial_fuzz() -> None:
    with tempfile.TemporaryDirectory(prefix="thea_hardening_lsp_") as td:
        ws = Path(td).resolve()
        sp_dir = ws / "dir with spaces"
        sp_dir.mkdir()
        helper_path = sp_dir / "helper.th"
        helper_path.write_text(
            "/// Adds one to an integer.\n"
            "public\n"
            "inc(n: Int) -> Int = n + 1\n",
            encoding="utf-8",
        )
        main_path = sp_dir / "main doc.th"
        main_src = (
            "import helper\n"
            "import strings\n"
            "// emoji comment 😀🎉\n"
            "/// Computes greeting length plus incremented value.\n"
            "calc(name: String, x: Int) -> Int\n"
            '  prefix = "😀🎉" + name\n'
            "  y = helper.inc(x) + len(prefix)\n"
            "  y\n"
            'print(strings.trim(" hi "))\n'
            'print(calc("ok", 5))\n'
        )
        main_path.write_text(main_src, encoding="utf-8")
        main_uri = main_path.as_uri()

        huge_path = ws / "huge.th"
        huge_src = "\n".join([f"fn_{i}(x: Int) -> Int = x + {i}" for i in range(3000)]) + "\nprint(fn_0(1))\n"
        huge_path.write_text(huge_src, encoding="utf-8")

        proc = subprocess.Popen(
            [str(TOOLING_BIN), str(BIN_THEA), str(LIB_ROOT), "lsp"],
            cwd=str(ROOT),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            def send(raw: bytes) -> None:
                assert proc.stdin is not None
                proc.stdin.write(raw)
                proc.stdin.flush()

            # 1. Case-insensitive CONTENT-LENGTH + extra Content-Type header
            send(
                frame(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"rootUri": ws.as_uri(), "capabilities": {}},
                    },
                    header_name="CONTENT-LENGTH",
                    extra_headers="Content-Type: application/vscode-jsonrpc; charset=utf-8\r\n",
                )
            )
            init_resp, _ = wait_lsp_id(proc, 1)
            assert init_resp["result"]["capabilities"]["textDocumentSync"]["change"] == 2, init_resp

            # 2. Unknown method -> -32601 MethodNotFound (and unknown notification -> silent)
            send(frame({"jsonrpc": "2.0", "method": "thea/silentNotification", "params": {}}))
            send(frame({"jsonrpc": "2.0", "id": 2, "method": "thea/unknownMethod", "params": {}}))
            m2 = read_lsp(proc)
            assert m2["id"] == 2 and m2["error"]["code"] == -32601, m2

            # 3. Non-string method, missing method, non-object body -> -32600 InvalidRequest
            send(frame({"jsonrpc": "2.0", "id": 3, "method": 123, "params": {}}))
            assert wait_lsp_id(proc, 3)[0]["error"]["code"] == -32600
            send(frame({"jsonrpc": "2.0", "id": 4, "params": {}}))
            assert wait_lsp_id(proc, 4)[0]["error"]["code"] == -32600
            send(frame(b"[1, 2, 3]"))
            assert read_lsp(proc)["error"]["code"] == -32600

            # 4. Malformed JSON, Content-Length: 0, invalid UTF-8, oversized >1MiB string -> -32700 ParseError & recovers
            for bad_raw in (
                frame(b"{malformed json"),
                b"Content-Length: 0\r\n\r\n",
                frame(b'{"jsonrpc":"2.0","id":5,"method":"textDocument/hover","params":{"a":"\xff\xfe"}}'),
                frame(
                    b'{"jsonrpc":"2.0","method":"textDocument/didOpen","params":{"textDocument":{"uri":"file:///big.th","text":"'
                    + (b"a" * 1200000)
                    + b'"}}}'
                ),
            ):
                send(bad_raw)
                err_m = read_lsp(proc)
                assert err_m["error"]["code"] == -32700, err_m

            # 5. params: null / {} / [] / "bad" across requests
            for idx, bad_p in enumerate([None, {}, [1, 2], "bad"], start=10):
                send(frame({"jsonrpc": "2.0", "id": idx, "method": "textDocument/hover", "params": bad_p}))
                assert wait_lsp_id(proc, idx)[0]["result"] is None

            # 6. Notification sent with `id` must reply instead of hanging
            send(frame({"jsonrpc": "2.0", "id": 20, "method": "initialized", "params": {}}))
            assert wait_lsp_id(proc, 20)[0]["result"] is None

            # 7. Empty URI lifecycle notifications must NOT emit bogus publishDiagnostics
            send(frame({"jsonrpc": "2.0", "method": "textDocument/didOpen", "params": {"textDocument": {"uri": "", "text": "x=1"}}}))
            send(frame({"jsonrpc": "2.0", "method": "textDocument/didChange", "params": {"textDocument": {"uri": ""}, "contentChanges": [{"text": "x=2"}]}}))
            send(frame({"jsonrpc": "2.0", "method": "textDocument/didSave", "params": {"textDocument": {"uri": ""}}}))
            send(frame({"jsonrpc": "2.0", "method": "textDocument/didClose", "params": {"textDocument": {"uri": ""}}}))

            # 8. didOpen percent-encoded emoji doc + hover inside fn body after emojis + clean `///` doc + encoded cross-file def
            send(
                frame(
                    {
                        "jsonrpc": "2.0",
                        "method": "textDocument/didOpen",
                        "params": {
                            "textDocument": {
                                "uri": main_uri,
                                "languageId": "thea",
                                "version": 1,
                                "text": main_src,
                            }
                        },
                    }
                )
            )
            diag_open = read_lsp(proc)
            assert diag_open["method"] == "textDocument/publishDiagnostics"
            assert diag_open["params"]["uri"] == main_uri
            assert [d for d in diag_open["params"]["diagnostics"] if d.get("severity", 1) == 1] == [], diag_open

            # Hover on `name` AFTER two 2-unit UTF-16 emojis (line 5, char 20)
            send(frame({"jsonrpc": "2.0", "id": 30, "method": "textDocument/hover", "params": {"textDocument": {"uri": main_uri}, "position": {"line": 5, "character": 20}}}))
            h_name = wait_lsp_id(proc, 30)[0]
            assert h_name["result"] is not None and "String" in h_name["result"]["contents"]["value"], h_name

            # Hover on `y` inside fn body (line 7, char 2) while `import strings` is active
            send(frame({"jsonrpc": "2.0", "id": 31, "method": "textDocument/hover", "params": {"textDocument": {"uri": main_uri}, "position": {"line": 7, "character": 2}}}))
            h_y = wait_lsp_id(proc, 31)[0]
            assert h_y["result"] is not None and "Int" in h_y["result"]["contents"]["value"], h_y

            # Hover on `calc` verifies `///` stripped cleanly (no leading `/`)
            send(frame({"jsonrpc": "2.0", "id": 32, "method": "textDocument/hover", "params": {"textDocument": {"uri": main_uri}, "position": {"line": 9, "character": 7}}}))
            h_calc = wait_lsp_id(proc, 32)[0]["result"]["contents"]["value"]
            assert "Computes greeting length" in h_calc and "/ Computes" not in h_calc, h_calc

            # Cross-file definition on `helper.inc` returns properly percent-encoded URI matching helper_path.as_uri()
            send(frame({"jsonrpc": "2.0", "id": 33, "method": "textDocument/definition", "params": {"textDocument": {"uri": main_uri}, "position": {"line": 6, "character": 14}}}))
            d_inc = wait_lsp_id(proc, 33)[0]["result"]
            assert d_inc is not None and d_inc["uri"] == helper_path.as_uri(), (d_inc, helper_path.as_uri())

            # 9. Out-of-bounds & mid-surrogate positions across hover / def / completion
            oob_positions = [
                {"line": -1, "character": 0},
                {"line": 0, "character": -5},
                {"line": 999999, "character": 0},
                {"line": 5, "character": 999999},
                {"line": 5, "character": 13},  # middle of 😀 surrogate pair
                {"line": 1.5, "character": 0},
                {"line": "bad", "character": 0},
            ]
            rid = 40
            for pos in oob_positions:
                for meth in ("textDocument/hover", "textDocument/definition", "textDocument/completion"):
                    rid += 1
                    send(frame({"jsonrpc": "2.0", "id": rid, "method": meth, "params": {"textDocument": {"uri": main_uri}, "position": pos}}))
                    assert "result" in wait_lsp_id(proc, rid)[0]

            # 10. Multi-step incremental `didChange` (UTF-16 range edits) + malformed contentChanges resilience
            send(
                frame(
                    {
                        "jsonrpc": "2.0",
                        "method": "textDocument/didChange",
                        "params": {
                            "textDocument": {"uri": main_uri, "version": 2},
                            "contentChanges": [
                                {"range": {"start": {"line": 9, "character": 17}, "end": {"line": 9, "character": 18}}, "text": '"oops"'}
                            ],
                        },
                    }
                )
            )
            diag_err = read_lsp(proc)
            assert any(d.get("severity", 1) == 1 for d in diag_err["params"]["diagnostics"]), diag_err

            # Two sequential incremental edits in one `didChange` fixing the error AND replacing the emojis!
            send(
                frame(
                    {
                        "jsonrpc": "2.0",
                        "method": "textDocument/didChange",
                        "params": {
                            "textDocument": {"uri": main_uri, "version": 3},
                            "contentChanges": [
                                {"range": {"start": {"line": 9, "character": 17}, "end": {"line": 9, "character": 23}}, "text": "42"},
                                {"range": {"start": {"line": 5, "character": 12}, "end": {"line": 5, "character": 16}}, "text": "tag"},
                            ],
                        },
                    }
                )
            )
            diag_fixed = read_lsp(proc)
            assert [d for d in diag_fixed["params"]["diagnostics"] if d.get("severity", 1) == 1] == [], diag_fixed

            # Malformed contentChanges AND reversed ranges (start > end) must NOT wipe or corrupt document
            send(
                frame(
                    {
                        "jsonrpc": "2.0",
                        "method": "textDocument/didChange",
                        "params": {
                            "textDocument": {"uri": main_uri, "version": 4},
                            "contentChanges": [
                                None,
                                {},
                                {"text": 123},
                                {"range": {"start": {"line": 4, "character": 5}, "end": {"line": 1, "character": 0}}, "text": "BROKEN((("},
                            ],
                        },
                    }
                )
            )
            send(frame({"jsonrpc": "2.0", "id": 90, "method": "textDocument/documentSymbol", "params": {"textDocument": {"uri": main_uri}}}))
            assert any(s["name"] == "calc" for s in wait_lsp_id(proc, 90)[0]["result"])

            # Empty document + CRLF + mid-surrogate incremental range edit must NEVER split UTF-8 or panic
            crlf_uri = (ws / "crlf_edit.th").as_uri()
            send(frame({"jsonrpc": "2.0", "method": "textDocument/didOpen", "params": {"textDocument": {"uri": crlf_uri, "languageId": "thea", "version": 1, "text": ""}}}))
            _ = read_lsp(proc)
            send(
                frame(
                    {
                        "jsonrpc": "2.0",
                        "method": "textDocument/didChange",
                        "params": {
                            "textDocument": {"uri": crlf_uri, "version": 2},
                            "contentChanges": [
                                {"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 0}}, "text": 'a = "😀"\r\nprint(a)\r\n'},
                                {"range": {"start": {"line": 0, "character": 6}, "end": {"line": 0, "character": 7}}, "text": "X"},
                            ],
                        },
                    }
                )
            )
            diag_crlf = read_lsp(proc)
            assert [d for d in diag_crlf["params"]["diagnostics"] if d.get("severity", 1) == 1] == [], diag_crlf
            send(frame({"jsonrpc": "2.0", "method": "textDocument/didClose", "params": {"textDocument": {"uri": crlf_uri}}}))
            _ = read_lsp(proc)

            # Nested closures, match arms, class methods, & shadowed local hover isolation (no Box.val / import clobber!)
            shadow_mod = ws / "shadow_mod.th"
            shadow_mod.write_text("public\nshadowed_imp(s: String) -> String = s\n", encoding="utf-8")
            scope_path = ws / "scope_hover.th"
            scope_src = (
                "from option import Some, None\n"
                "from shadow_mod import shadowed_imp\n"
                "class Box\n"
                "  val: Int\n"
                "  get_double(self) -> Int\n"
                "    inner = self.val * 2\n"
                "    inner\n"
                "\n"
                "use_closure(val: String, shadowed_imp: Int) -> Int\n"
                "  f = |k: Int|\n"
                "    g = |j: Int|\n"
                "      z = k + j + len(val) + shadowed_imp\n"
                "      z\n"
                "    g(k)\n"
                "  opt = Some(f(3))\n"
                "  match opt\n"
                "    Some(n)\n"
                "      m = n + 1\n"
                "      m\n"
                "    None()\n"
                "      0\n"
                "\n"
                'print(Box(5).get_double() + use_closure("hi", 1))\n'
            )
            scope_path.write_text(scope_src, encoding="utf-8")
            scope_uri = scope_path.as_uri()
            send(frame({"jsonrpc": "2.0", "method": "textDocument/didOpen", "params": {"textDocument": {"uri": scope_uri, "languageId": "thea", "version": 1, "text": scope_src}}}))
            diag_scope = read_lsp(proc)
            assert [d for d in diag_scope["params"]["diagnostics"] if d.get("severity", 1) == 1] == [], diag_scope
            for sln, sch, must_in, must_out in (
                (6, 4, "Int", None),
                (5, 17, "Box.val: Int", None),
                (11, 10, "Int", None),
                (11, 14, "Int", None),
                (12, 6, "Int", None),
                (11, 22, "String", "Box.val"),
                (11, 30, "Int", "fn shadowed_imp"),
                (17, 10, "Int", None),
                (18, 6, "Int", None),
            ):
                rid += 1
                send(frame({"jsonrpc": "2.0", "id": rid, "method": "textDocument/hover", "params": {"textDocument": {"uri": scope_uri}, "position": {"line": sln, "character": sch}}}))
                hval = wait_lsp_id(proc, rid)[0]["result"]["contents"]["value"]
                assert must_in in hval, (sln, sch, must_in, hval)
                if must_out:
                    assert must_out not in hval, (sln, sch, must_out, hval)
            send(frame({"jsonrpc": "2.0", "method": "textDocument/didClose", "params": {"textDocument": {"uri": scope_uri}}}))
            _ = read_lsp(proc)

            # Windows drive URIs, POSIX colon URI, malformed %ZZ/%2, & %00 NUL-injection resilience
            for weird_uri in (
                "file:///C:/foo%20bar/a.th",
                "file:///c%3A/foo%20bar/a.th",
                "file:///a:b/test.th",
                "file:///tmp/bad%ZZname%2.th",
                "file:///tmp/evil%00.th",
            ):
                send(frame({"jsonrpc": "2.0", "method": "textDocument/didOpen", "params": {"textDocument": {"uri": weird_uri, "languageId": "thea", "version": 1, "text": "x = 1\nprint(x)\n"}}}))
                _ = read_lsp(proc)
                rid += 1
                send(frame({"jsonrpc": "2.0", "id": rid, "method": "textDocument/references", "params": {"textDocument": {"uri": weird_uri}, "position": {"line": 0, "character": 0}, "context": {"includeDeclaration": True}}}))
                assert isinstance(wait_lsp_id(proc, rid)[0]["result"], list), weird_uri
                send(frame({"jsonrpc": "2.0", "method": "textDocument/didClose", "params": {"textDocument": {"uri": weird_uri}}}))
                _ = read_lsp(proc)

            # 11. didClose -> closed URI & unknown URIs (`file:///nonexistent`, `untitled:1`) return empty/null!
            send(frame({"jsonrpc": "2.0", "method": "textDocument/didClose", "params": {"textDocument": {"uri": main_uri}}}))
            _ = read_lsp(proc)
            # didChange on a closed URI must be ignored (must not resurrect closed document!)
            send(frame({"jsonrpc": "2.0", "method": "textDocument/didChange", "params": {"textDocument": {"uri": main_uri, "version": 99}, "contentChanges": [{"text": "z = 1\n"}]}}))
            for test_uri in (main_uri, "file:///nonexistent/ghost.th", "untitled:1"):
                for meth, expected in (
                    ("textDocument/hover", None),
                    ("textDocument/definition", None),
                    ("textDocument/completion", []),
                    ("textDocument/formatting", []),
                    ("textDocument/documentSymbol", []),
                    ("textDocument/references", []),
                ):
                    rid += 1
                    send(frame({"jsonrpc": "2.0", "id": rid, "method": meth, "params": {"textDocument": {"uri": test_uri}, "position": {"line": 0, "character": 0}}}))
                    got = wait_lsp_id(proc, rid)[0]["result"]
                    assert got == expected, (test_uri, meth, got, expected)

            # 12. Huge ~100KB file didOpen + pipelined batch of 6 requests in a single write
            send(frame({"jsonrpc": "2.0", "method": "textDocument/didOpen", "params": {"textDocument": {"uri": huge_path.as_uri(), "languageId": "thea", "version": 1, "text": huge_src}}}))
            assert [d for d in read_lsp(proc, timeout=30.0)["params"]["diagnostics"] if d.get("severity", 1) == 1] == []

            pipe = b"".join(
                frame({"jsonrpc": "2.0", "id": 500 + k, "method": "textDocument/documentSymbol", "params": {"textDocument": {"uri": main_uri}}})
                for k in range(6)
            )
            send(pipe)
            got_ids = [read_lsp(proc)["id"] for _ in range(6)]
            assert got_ids == [500, 501, 502, 503, 504, 505], got_ids

            # 13. shutdown followed by request -> -32600 InvalidRequest, then exit -> rc=0
            send(frame({"jsonrpc": "2.0", "id": 600, "method": "shutdown", "params": None}))
            assert wait_lsp_id(proc, 600)[0]["result"] is None
            send(frame({"jsonrpc": "2.0", "id": 601, "method": "textDocument/hover", "params": {"textDocument": {"uri": main_uri}, "position": {"line": 0, "character": 0}}}))
            assert wait_lsp_id(proc, 601)[0]["error"]["code"] == -32600
            send(frame({"jsonrpc": "2.0", "method": "exit", "params": None}))
            assert proc.wait(timeout=10.0) == 0
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

        # 14. `exit` without `shutdown` -> exit code 1; abrupt stdin EOF -> exit code 0; NUL rootUri safety
        p_nul_root = subprocess.Popen([str(TOOLING_BIN), str(BIN_THEA), str(LIB_ROOT), "lsp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            assert p_nul_root.stdin is not None
            p_nul_root.stdin.write(
                frame({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"rootUri": "file:///tmp/evil%00dir", "capabilities": {}}})
                + frame({"jsonrpc": "2.0", "method": "textDocument/didOpen", "params": {"textDocument": {"uri": "file:///tmp/evil%00.th", "languageId": "thea", "version": 1, "text": "x = 1\nprint(x)\n"}}})
                + frame({"jsonrpc": "2.0", "id": 2, "method": "textDocument/references", "params": {"textDocument": {"uri": "file:///tmp/evil%00.th"}, "position": {"line": 0, "character": 0}, "context": {"includeDeclaration": True}}})
                + frame({"jsonrpc": "2.0", "id": 3, "method": "shutdown", "params": None})
                + frame({"jsonrpc": "2.0", "method": "exit", "params": None})
            )
            p_nul_root.stdin.flush()
            assert "result" in wait_lsp_id(p_nul_root, 1)[0]
            assert isinstance(wait_lsp_id(p_nul_root, 2)[0]["result"], list)
            assert wait_lsp_id(p_nul_root, 3)[0]["result"] is None
            assert p_nul_root.wait(timeout=10.0) == 0
        finally:
            if p_nul_root.poll() is None:
                p_nul_root.kill()
                p_nul_root.wait()

        p_no_shut = subprocess.Popen([str(TOOLING_BIN), str(BIN_THEA), str(LIB_ROOT), "lsp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        assert p_no_shut.stdin is not None
        p_no_shut.stdin.write(frame({"jsonrpc": "2.0", "method": "exit", "params": None}))
        p_no_shut.stdin.flush()
        assert p_no_shut.wait(timeout=10.0) == 1

        p_eof = subprocess.Popen([str(TOOLING_BIN), str(BIN_THEA), str(LIB_ROOT), "lsp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        assert p_eof.stdin is not None
        p_eof.stdin.write(frame({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}))
        p_eof.stdin.flush()
        _ = wait_lsp_id(p_eof, 1)
        p_eof.stdin.close()
        assert p_eof.wait(timeout=10.0) == 0

    print(
        "  [PASS] 3. Adversarial `thea lsp` JSON-RPC 2.0 fuzz suite "
        "(case-insensitive headers, -32601/-32600/-32700, incremental UTF-16 edits, fn-body emoji hover, "
        "encoded URIs, OOB/surrogates, closed/unknown/empty URIs, pipelining, huge file, shutdown/exit/EOF)",
        flush=True,
    )


def test_lint_doc_repl_doctor_and_win_ir() -> None:
    with tempfile.TemporaryDirectory(prefix="thea_hardening_misc_") as td:
        tmp = Path(td)
        empty = tmp / "empty.th"
        empty.write_text("", encoding="utf-8")
        broken = tmp / "broken.th"
        broken.write_text("foo(a: Int ->\n  1 +\n", encoding="utf-8")
        uni = tmp / "unicode.th"
        uni.write_text(
            "/// Doc above public café 日本語 😀.\n"
            "public\n"
            'hello() -> String = "café 😀"\n'
            "/// Direct doc.\n"
            "world() -> Int = 42\n",
            encoding="utf-8",
        )
        huge = tmp / "huge.th"
        huge.write_text("\n".join([f"f_{i}(x: Int) -> Int = x + {i}" for i in range(1500)]) + "\nprint(f_0(1))\n", encoding="utf-8")
        missing = tmp / "nonexistent.th"

        # lint
        assert run_tool("lint", [str(empty)]).returncode == 0
        assert run_tool("lint", [str(uni)]).returncode == 0
        assert run_tool("lint", [str(huge)]).returncode == 0
        assert run_tool("lint", [str(broken)]).returncode == 1
        r_lm = run_tool("lint", ["--json", str(missing)])
        assert r_lm.returncode == 1 and json.loads(r_lm.stdout)["errorCount"] == 1, r_lm
        assert run_tool("lint", ["--bogus", str(empty)]).returncode == 1

        # doc
        assert run_tool("doc", [str(empty)]).returncode == 0
        assert run_tool("doc", [str(huge)]).returncode == 0
        assert run_tool("doc", [str(broken)]).returncode == 1
        assert run_tool("doc", [str(missing)]).returncode == 1
        assert run_tool("doc", [str(uni), "-o"]).returncode == 1
        assert run_tool("doc", ["--bogus", str(uni)]).returncode == 1
        r_du = run_tool("doc", [str(uni)])
        assert r_du.returncode == 0
        assert "Doc above public café 日本語 😀." in r_du.stdout and "/ Doc above" not in r_du.stdout, r_du.stdout
        assert "Direct doc." in r_du.stdout and "/ Direct doc" not in r_du.stdout, r_du.stdout

        # repl: multi-line defs, tabs/mixed indent, multiline brackets, for-loop, errors, CRLF, EOF, temp cleanup
        repl_tmp = tmp / "repl_tmp"
        repl_tmp.mkdir()
        repl_env = dict(os.environ)
        repl_env["TMPDIR"] = str(repl_tmp)
        repl_script = (
            "add(a: Int, b: Int) -> Int\r\n"
            "  a + b\r\n"
            "\r\n"
            "add(20, 22)\r\n"
            "tab_fn(x: Int) -> Int\n"
            "\tx + 1\n"
            "\n"
            "tab_fn(40)\n"
            "  mix_fn(y: Int) -> Int\n"
            "\ty * 3\n"
            "\n"
            "mix_fn(7)\n"
            "xs = [\n"
            "  10,\n"
            "  20,\n"
            "  30\n"
            "]\n"
            "len(xs)\n"
            "(\n"
            "  100 +\n"
            "  23\n"
            ")\n"
            "for i in [1, 2, 3]\n"
            "  print(i * 10)\n"
            "\n"
            "  print(77)\n"
            '1 + "bad"\n'
            "broken_syntax(\n"
            'abort("boom")\n'
            "add(5, 6)\n"
            "   \n"
            ":quit\n"
        )
        r_repl = run_tool("repl", [], stdin_text=repl_script, env=repl_env, timeout=90.0)
        assert r_repl.returncode == 0, r_repl
        for tok in ("42", "41", "21", "3", "123", "10", "20", "30", "77", "11"):
            assert tok in r_repl.stdout, (tok, r_repl.stdout)
        assert list(repl_tmp.iterdir()) == [], f"REPL leaked temp files: {list(repl_tmp.iterdir())}"

        r_repl_eof = run_tool("repl", [], stdin_text="sq(x: Int) -> Int\n  x * x\n", env=repl_env, timeout=30.0)
        assert r_repl_eof.returncode == 0, r_repl_eof
        assert list(repl_tmp.iterdir()) == [], f"REPL EOF leaked temp files: {list(repl_tmp.iterdir())}"

        # doctor (default + custom THEA_CACHE_DIR env var honored via env_get)
        r_doc_ok = run_tool("doctor", ["--json"])
        assert r_doc_ok.returncode == 0 and json.loads(r_doc_ok.stdout)["healthy"] is True
        custom_cache = tmp / "custom_cache"
        custom_cache.mkdir()
        doc_env = dict(os.environ)
        doc_env["THEA_CACHE_DIR"] = str(custom_cache)
        r_doc_env = run_tool("doctor", ["--json"], env=doc_env)
        d_env = json.loads(r_doc_env.stdout)
        assert r_doc_env.returncode == 0 and d_env["healthy"] is True and d_env["cacheDir"]["path"] == str(custom_cache), d_env
        assert run_tool("doctor", ["--unknown"]).returncode == 1

        # Windows x86_64-pc-windows-msvc LLVM IR portability check (0 raw POSIX decls)
        win_ll = tmp / "tooling_win.ll"
        r_win = subprocess.run(
            [str(COMPILER_BIN), "llvm", str(TOOLING_TH), str(win_ll), str(LIB_ROOT), "x86_64-pc-windows-msvc", "speed"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=180.0,
        )
        assert r_win.returncode == 0, f"Windows IR emit failed:\n{r_win.stdout}\n{r_win.stderr}"
        ir = win_ll.read_text(encoding="utf-8")
        decls = [ln for ln in ir.splitlines() if ln.startswith("declare ")]
        for sym in ("read", "write", "access", "realpath", "getpid", "unlink", "getenv", "strlen"):
            pat = re.compile(rf"@{sym}\(")
            bad = [d for d in decls if pat.search(d)]
            assert not bad, f"Raw POSIX decl @{sym} found in Windows IR: {bad}"

    print(
        "  [PASS] 4. Adversarial `lint`, `doc`, `repl`, `doctor` & Windows x86_64-pc-windows-msvc LLVM IR (0 raw POSIX decls)",
        flush=True,
    )


def main() -> int:
    t0 = time.perf_counter()
    print("Running Thea Tooling / FMT / LSP Hardening Suite...", flush=True)
    test_fmt_corpus_idempotency_and_semantics()
    test_fmt_adversarial_edge_cases()
    test_lsp_adversarial_fuzz()
    test_lint_doc_repl_doctor_and_win_ir()
    dt = time.perf_counter() - t0
    print(f"\nALL TOOLING HARDENING CHECKS PASSED ({dt:.2f}s)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
