#!/usr/bin/env python3
"""Live suite for Agent MCP + Agent-First GPU (`metal`/`cuda`) Diagnostics.

Verifies:
  1. Darwin Seatbelt `file-read-data` ACL blocks sensitive host reads (`/etc/passwd`,
     `/private/etc/passwd`, `~/.ssh`, and outside-workspace temp secrets) across
     `direct`, `fast-jit`, and `aot` backends while permitting repo/library/job reads.
  2. Windows `SetErrorMode(SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX |
     SEM_NOOPENFILEERRORBOX)` + `CREATE_NO_WINDOW` WerFault suppression: static AST
     verification + mocked save/restore/exception-safety/concurrency unit tests.
  3. Structured `TH300` (`no_alloc` / `no_block` / ownership) and `TH201` (missing
     stdlib imports, cross-language synonyms, `gpu` hint, types) verified fix-its.
  4. Agent-First GPU DX lint tool (`thea_gpu_check` + MCP `thea_diagnose` GPU lint):
     - TH901: forbidden generic `import gpu` -> explicit `metal`/`cuda` patch
     - TH910: `?` after active `defer` in same function (with scope isolation)
     - TH911: MSL `mem_flags::mem_none` barrier warning + patch
     - TH912: MSL `threadgroup` SRAM > 16 KiB (single + cumulative + `#define`)
     - TH913: allocation-heavy `launch`/`dispatch` in loops (zero-alloc helpers clean)
     - TH914: dual `import metal` + `import cuda` availability-gate advisory
  5. MCP 10-tool backward compatibility + CLI `gpu-check` subcommand.
"""
from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[2]
TOOLS_DIR = ROOT / "tools"
SERVER = TOOLS_DIR / "thea_agent_mcp.py"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))
import thea_agent_mcp as mcp_mod  # noqa: E402

IS_MAC = sys.platform == "darwin"
VERSION = "2025-11-25"
EXPECTED_TOOLS = {
    "thea_outline",
    "thea_check",
    "thea_fast_run",
    "thea_ir_slice",
    "thea_diff_verify",
    "thea_arch_guard",
    "thea_run",
    "thea_diagnose",
    "thea_symbols",
    "thea_verify_matrix",
}


def norm_nl(text: str) -> str:
    return text.replace("\r\n", "\n")


def invalid_constant(token: str):
    raise ValueError(f"Non-finite JSON constant: {token}")


def apply_patch_bytes(original: bytes, patch: dict) -> bytes:
    lines = original.split(b"\n")
    i = patch["line"] - 1
    a = patch["col"] - 1
    b = patch["end_col"] - 1
    assert lines[i][a:b] == patch["old"].encode("utf-8"), (
        f"Patch span mismatch: got {lines[i][a:b]!r}, expected {patch['old']!r}"
    )
    lines[i] = lines[i][:a] + patch["new"].encode("utf-8") + lines[i][b:]
    return b"\n".join(lines)


class McpClient:
    def __init__(self, extra_roots=()):
        env = dict(os.environ)
        if extra_roots:
            env["THEA_MCP_EXTRA_ROOTS"] = os.pathsep.join(str(p) for p in extra_roots)
        self.proc = subprocess.Popen(
            [sys.executable, "-B", str(SERVER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        self.next_id = 1
        self.initialize()

    def close(self):
        if self.proc.poll() is None:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        for stream in (self.proc.stdout, self.proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    def rpc(self, method: str, **params):
        rid = self.next_id
        self.next_id += 1
        frame = json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}) + "\n"
        self.proc.stdin.write(frame.encode("utf-8"))
        self.proc.stdin.flush()
        raw = self.proc.stdout.readline()
        if not raw:
            err = self.proc.stderr.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"MCP server closed early (stderr={err!r})")
        reply = json.loads(raw.decode("utf-8"), parse_constant=invalid_constant)
        if reply.get("id") != rid or "result" not in reply:
            raise ValueError(f"Unexpected RPC reply: {reply!r}")
        return reply["result"]

    def initialize(self):
        info = self.rpc(
            "initialize",
            protocolVersion=VERSION,
            capabilities={},
            clientInfo={"name": "agent-mcp-gpu-dx-suite", "version": "1"},
        )
        notif = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}) + "\n"
        self.proc.stdin.write(notif.encode("utf-8"))
        self.proc.stdin.flush()
        return info

    def tool(self, name: str, *, failed: bool = False, **arguments):
        res = self.rpc("tools/call", name=name, arguments=arguments)
        if res.get("isError") is not failed:
            raise ValueError(f"Unexpected isError={res.get('isError')} for {name}: {res!r}")
        data = res["structuredContent"]
        if json.loads(res["content"][0]["text"], parse_constant=invalid_constant) != data:
            raise ValueError("structuredContent/text mismatch")
        return data


class AgentMcpGpuDxSuite(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="thea-mcp-gpu-dx-")
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.root = Path(cls._tmp.name).resolve()
        cls.client = McpClient(extra_roots=[cls.root])
        cls.addClassCleanup(cls.client.close)

    def write(self, source: str, name: str) -> Path:
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(source.encode("utf-8"))
        return p

    # ------------------------------------------------------------------
    # 1. Darwin Seatbelt Read ACL (blocks /etc/passwd, ~/.ssh, outside files)
    # ------------------------------------------------------------------
    @unittest.skipUnless(IS_MAC, "Darwin Seatbelt read ACL test runs on macOS")
    def test_01_darwin_seatbelt_read_acl(self):
        # Policy explicitly denies file-read-data by default and denies host secrets
        pol = mcp_mod.policy()
        self.assertIn("(deny file-read-data)", pol)
        self.assertIn('"/private/etc/passwd"', pol)
        self.assertIn("/.ssh", pol)
        self.assertIn("/.aws", pol)

        # Create a secret file outside allowed roots AND a legitimate file inside allowed root
        outside_td = tempfile.TemporaryDirectory(prefix="thea-secret-outside-")
        self.addCleanup(outside_td.cleanup)
        outside_secret = Path(outside_td.name).resolve() / "secret.txt"
        outside_secret.write_text("TOP_SECRET_TOKEN_987654\n", encoding="utf-8")

        allowed_file = self.root / "allowed_input.txt"
        allowed_file.write_text("ALLOWED_OK_123\n", encoding="utf-8")

        def read_probe_code(target_path: str) -> str:
            esc = target_path.replace("\\", "\\\\").replace('"', '\\"')
            return (
                "import io\n"
                f'match io.read("{esc}")\n'
                '  io.FileRead(s) => print("LEAKED:" + s)\n'
                '  io.ReadError(p, msg) => print("DENIED:" + msg)\n'
            )

        # 1a. Live /etc/passwd blocked across direct, fast-jit, and aot!
        for backend in ("direct", "fast-jit", "aot"):
            r = self.client.tool("thea_run", code=read_probe_code("/etc/passwd"), backend=backend)
            self.assertEqual(r["exit_code"], 0, f"{backend}: {r}")
            self.assertTrue(
                norm_nl(r["stdout"]).startswith("DENIED:"),
                f"/etc/passwd was NOT blocked on backend={backend}: {r!r}",
            )
            self.assertNotIn("root:", r["stdout"])

        # 1b. Live /private/etc/passwd blocked!
        r_priv = self.client.tool("thea_run", code=read_probe_code("/private/etc/passwd"), backend="direct")
        self.assertTrue(norm_nl(r_priv["stdout"]).startswith("DENIED:"), r_priv)

        # 1c. Live outside-workspace file blocked!
        r_out = self.client.tool("thea_run", code=read_probe_code(str(outside_secret)), backend="direct")
        self.assertTrue(norm_nl(r_out["stdout"]).startswith("DENIED:"), r_out)
        self.assertNotIn("TOP_SECRET_TOKEN", r_out["stdout"])

        # 1d. Live ~/.ssh probe blocked (even if ~/.ssh exists or not, cannot read any file inside)
        ssh_dir = Path(os.path.realpath(os.path.expanduser("~"))) / ".ssh"
        ssh_probe_target = str(ssh_dir / "config")
        if ssh_dir.is_dir():
            for child in ssh_dir.iterdir():
                if child.is_file():
                    ssh_probe_target = str(child)
                    break
        r_ssh = self.client.tool("thea_run", code=read_probe_code(ssh_probe_target), backend="direct")
        self.assertTrue(norm_nl(r_ssh["stdout"]).startswith("DENIED:"), r_ssh)

        # 1e. Legitimate read inside allowed workspace root SUCCEEDS!
        r_ok = self.client.tool("thea_run", code=read_probe_code(str(allowed_file)), backend="direct")
        self.assertEqual(r_ok["exit_code"], 0, r_ok)
        self.assertEqual(norm_nl(r_ok["stdout"]), "LEAKED:ALLOWED_OK_123\n\n")

    # ------------------------------------------------------------------
    # 2. Windows SetErrorMode WerFault Suppression (static AST + unit tests)
    # ------------------------------------------------------------------
    def test_02_windows_seterrormode_werfault_suppression(self):
        # 2a. Verify constants match Win32 WinBase.h values
        self.assertEqual(mcp_mod._WIN_SEM_FAILCRITICALERRORS, 0x0001)
        self.assertEqual(mcp_mod._WIN_SEM_NOGPFAULTERRORBOX, 0x0002)
        self.assertEqual(mcp_mod._WIN_SEM_NOOPENFILEERRORBOX, 0x8000)
        self.assertEqual(mcp_mod._WIN_NO_WER_ERROR_MODE, 0x8003)
        self.assertEqual(mcp_mod._WIN_CREATE_NO_WINDOW, 0x08000000)

        # 2b. Static AST verification that _win_apis configures SetErrorMode and _execute_win32 uses guard + CREATE_NO_WINDOW
        src_text = SERVER.read_text(encoding="utf-8")
        tree = ast.parse(src_text)
        self.assertIn("k32.SetErrorMode.restype = ctypes.c_uint", src_text)
        self.assertIn("k32.SetErrorMode.argtypes = [ctypes.c_uint]", src_text)

        exec_win_fn = None
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "_execute_win32":
                exec_win_fn = node
                break
        self.assertIsNotNone(exec_win_fn, "_execute_win32 missing from tools/thea_agent_mcp.py")
        fn_src = ast.get_source_segment(src_text, exec_win_fn) or ""
        self.assertIn("with _win_suppress_wer_error_mode(k32):", fn_src)
        self.assertIn("_WIN_CREATE_NO_WINDOW", fn_src)

        # 2c. Behavioral unit tests with mocked kernel32.SetErrorMode
        class FakeK32:
            def __init__(self, initial: int = 0):
                self.mode = initial
                self.history: list[int] = []

            def SetErrorMode(self, new_mode: int) -> int:
                prev = self.mode
                self.mode = new_mode
                self.history.append(new_mode)
                return prev

        # Case 1: initial mode = 0 -> sets 0x8003, restores 0
        fk0 = FakeK32(0)
        with mcp_mod._win_suppress_wer_error_mode(fk0) as active:
            self.assertEqual(active, 0x8003)
            self.assertEqual(fk0.mode, 0x8003)
        self.assertEqual(fk0.mode, 0)
        self.assertEqual(fk0.history, [0x8003, 0])

        # Case 2: initial mode = 0x0004 -> preserves 0x0004 (0x8007) and restores 0x0004
        fk4 = FakeK32(0x0004)
        with mcp_mod._win_suppress_wer_error_mode(fk4) as active:
            self.assertEqual(active, 0x8007)
            self.assertEqual(fk4.mode, 0x8007)
        self.assertEqual(fk4.mode, 0x0004)
        self.assertEqual(fk4.history, [0x8003, 0x8007, 0x0004])

        # Case 3: exception inside Popen still restores previous error mode
        fk_err = FakeK32(0x0004)
        with self.assertRaises(OSError):
            with mcp_mod._win_suppress_wer_error_mode(fk_err):
                self.assertEqual(fk_err.mode, 0x8007)
                raise OSError("simulated CreateProcess failure")
        self.assertEqual(fk_err.mode, 0x0004)

        # Case 4: thread-safety under concurrent workers
        fk_mt = FakeK32(0x0004)
        observed_bad = []

        def worker():
            for _ in range(25):
                with mcp_mod._win_suppress_wer_error_mode(fk_mt) as active:
                    if active != 0x8007 or fk_mt.mode != 0x8007:
                        observed_bad.append((active, fk_mt.mode))

        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = [pool.submit(worker) for _ in range(8)]
            for f in futs:
                f.result()
        self.assertEqual(observed_bad, [])
        self.assertEqual(fk_mt.mode, 0x0004)

    # ------------------------------------------------------------------
    # 3. TH300 & TH201 Structured Verified Fix-Its
    # ------------------------------------------------------------------
    def test_03_th300_and_th201_verified_fixits(self):
        cases = [
            # TH300: pure helper not marked no_alloc -> verified patch marks helper `no_alloc`
            (
                "th300_mark_helper_no_alloc",
                "helper(x: Int) -> Int\n  x + 1\nno_alloc fast(x: Int) -> Int\n  helper(x)\nprint(fast(5))\n",
                "TH300",
                True,
                "no_alloc",
            ),
            # TH300: allocating helper called by no_alloc -> verified fallback removes `no_alloc` on caller
            (
                "th300_remove_caller_no_alloc_fallback",
                "loud(x: Int) -> Int\n  print(x)\n  x + 1\nno_alloc caller(x: Int) -> Int\n  loud(x)\nprint(caller(5))\n",
                "TH300",
                True,
                "no_alloc",
            ),
            # TH300: allocating builtin `print` inside no_alloc -> verified patch removes `no_alloc`
            (
                "th300_alloc_builtin",
                "no_alloc bad(x: Int) -> Unit\n  print(x)\nbad(1)\n",
                "TH300",
                True,
                "print",
            ),
            # TH300: heap List literal inside no_alloc -> verified patch
            (
                "th300_heap_list",
                "no_alloc bad_list() -> Int\n  xs = [1, 2, 3]\n  len(xs)\nprint(bad_list())\n",
                "TH300",
                True,
                "no_alloc",
            ),
            # TH201: missing stdlib import (`strings.trim`) -> verified patch prepends `import strings\n`
            (
                "th201_missing_strings_import",
                'print(strings.trim("  hello  "))\n',
                "TH201",
                True,
                "import strings",
            ),
            # TH201: Python `True` -> `true` (verified)
            (
                "th201_python_true",
                "x = True\nprint(x)\n",
                "TH201",
                True,
                "true",
            ),
            # TH201: Rust/Go `println` -> `print` (verified)
            (
                "th201_println",
                "println(42)\n",
                "TH201",
                True,
                "print",
            ),
            # TH206: Type synonym `i64` -> `Int` (verified)
            (
                "th206_type_i64",
                "inc(x: i64) -> Int\n  x + 1\nprint(inc(41))\n",
                "TH206",
                True,
                "Int",
            ),
            # TH201: missing stdlib `json` import -> verified patch prepends `import json\n`
            (
                "th201_missing_json_import",
                '_ = json.parse("[1,2,3]")\nprint(1)\n',
                "TH201",
                True,
                "import json",
            ),
            # TH201: accidental `gpu.available()` -> explicit `metal`/`cuda` hint + patch
            (
                "th201_gpu_ident",
                "print(gpu.available())\n",
                "TH201",
                False,
                "metal",
            ),
        ]

        for label, src, expected_code, expect_verified, hint_substr in cases:
            with self.subTest(case=label):
                res = self.client.tool("thea_diagnose", code=src)
                self.assertFalse(res["ok"], f"{label}: expected error diagnostic")
                diags = [d for d in res["diagnostics"] if d["error_code"] == expected_code]
                self.assertTrue(diags, f"{label}: expected {expected_code}, got {res['diagnostics']!r}")
                d0 = diags[0]
                self.assertTrue(d0["fixit_hint"], f"{label}: missing fixit_hint")
                self.assertIn(hint_substr, d0["fixit_hint"], f"{label}: hint={d0['fixit_hint']!r}")
                patch = d0["suggested_patch"]
                self.assertIsNotNone(patch, f"{label}: expected suggested_patch")
                if expect_verified:
                    self.assertTrue(patch["verified"], f"{label}: expected verified=True, got {patch!r}")
                    fixed = apply_patch_bytes(src.encode("utf-8"), patch).decode("utf-8")
                    recheck = self.client.tool("thea_diagnose", code=fixed)
                    self.assertTrue(recheck["ok"], f"{label}: patched code still failed: {recheck!r}")
                    self.assertEqual(recheck["error_count"], 0)

    # ------------------------------------------------------------------
    # 4. GPU Agent-DX Smoothness Tool (`thea_gpu_check` + `thea_diagnose`)
    # ------------------------------------------------------------------
    def test_04_gpu_dx_lint_all_rules_and_clean_code(self):
        # 4a. All 6 GPU DX rules triggered together cleanly
        bad_gpu_src = (
            "import gpu\n"
            "import metal\n"
            "import cuda\n"
            "from option import Result, Ok, Err\n"
            "\n"
            "bad_gpu_fn() -> Result[Int, String]\n"
            "  defer print(0)\n"
            "  x = Ok(1)?\n"
            '  msl = "kernel void big_k(device float* out [[buffer(0)]]) { '
            'threadgroup float tile[4097]; threadgroup_barrier(mem_flags::mem_none); }"\n'
            "  mut i = 0\n"
            "  while i < 10\n"
            "    _ = metal.launch_1d(dev, k, 1024, [buf], [1024])\n"
            "    i = i + 1\n"
            "  Ok(x)\n"
        )
        res = self.client.tool("thea_diagnose", code=bad_gpu_src, gpu_only=True)
        self.assertFalse(res["ok"])
        self.assertFalse(res["gpu_clean"])
        by_code = {d["error_code"]: d for d in res["diagnostics"]}
        self.assertSetEqual(set(by_code), {"TH901", "TH910", "TH911", "TH912", "TH913", "TH914"})

        # Check TH901 patch (`gpu` -> `metal` on macOS)
        self.assertEqual(by_code["TH901"]["severity"], "error")
        self.assertEqual(by_code["TH901"]["suggested_patch"]["old"], "gpu")
        self.assertEqual(by_code["TH901"]["suggested_patch"]["new"], "metal" if IS_MAC else "cuda")

        # Check TH910 (`?` after `defer`)
        self.assertEqual(by_code["TH910"]["severity"], "warning")
        self.assertIn("defer", by_code["TH910"]["message"])
        self.assertIn("line 7", by_code["TH910"]["message"])

        # Check TH911 (`mem_flags::mem_none` -> `mem_flags::mem_threadgroup` patch)
        self.assertEqual(by_code["TH911"]["severity"], "warning")
        self.assertEqual(by_code["TH911"]["suggested_patch"]["old"], "mem_flags::mem_none")
        self.assertEqual(by_code["TH911"]["suggested_patch"]["new"], "mem_flags::mem_threadgroup")
        patched_msl = apply_patch_bytes(bad_gpu_src.encode("utf-8"), by_code["TH911"]["suggested_patch"]).decode("utf-8")
        self.assertIn("mem_flags::mem_threadgroup", patched_msl)
        self.assertNotIn("mem_flags::mem_none", patched_msl)

        # Check TH912 (`threadgroup float tile[4097]` = 16388 B > 16384 B)
        self.assertEqual(by_code["TH912"]["severity"], "warning")
        self.assertEqual(by_code["TH912"]["estimated_bytes"], 16388)
        self.assertEqual(by_code["TH912"]["limit_bytes"], 16384)

        # Check TH913 (allocating `metal.launch_1d` inside loop suggests fixed-arity helpers)
        self.assertEqual(by_code["TH913"]["severity"], "warning")
        self.assertIn("launch_1d_2buf_1i", by_code["TH913"]["fixit_hint"])

        # Check TH914 (dual metal+cuda without availability gates)
        self.assertEqual(by_code["TH914"]["severity"], "warning")
        self.assertIn("metal.available()", by_code["TH914"]["fixit_hint"])
        self.assertIn("cuda.available()", by_code["TH914"]["fixit_hint"])

        # Check gpu_summary metadata
        summary = res["gpu_summary"]
        self.assertEqual(summary["backends_imported"], ["metal", "cuda"])
        self.assertTrue(summary["forbidden_gpu_import"])
        self.assertTrue(summary["dual_backend"])
        self.assertFalse(summary["has_availability_gate"])

        # 4b. Cumulative multi-array threadgroup SRAM with `#define` > 16 KiB
        cum_sram_src = (
            "import metal\n"
            'msl = """\n'
            "#define TILE 64\n"
            "kernel void gemm_k(device float* out [[buffer(0)]]) {\n"
            "  threadgroup float a[TILE][32];\n"
            "  threadgroup float b[TILE][32];\n"
            "  threadgroup float c[16][64];\n"
            "  threadgroup_barrier(mem_flags::mem_threadgroup);\n"
            "}\n"
            '"""\n'
        )
        r_cum = mcp_mod.thea_gpu_check(code=cum_sram_src, include_compiler_check=False)
        th912 = [d for d in r_cum["diagnostics"] if d["error_code"] == "TH912"]
        self.assertEqual(len(th912), 1, r_cum)
        # 64*32*4 + 64*32*4 + 16*64*4 = 8192 + 8192 + 4096 = 20480 bytes
        self.assertEqual(th912[0]["estimated_bytes"], 20480)

        # 4c. CUDA variadic launch in loop triggers TH913; zero-alloc fixed-arity stays silent!
        cuda_loop_src = (
            "import cuda\n"
            "step(dev: Int, k: Int, buf: Int) -> Unit\n"
            "  mut i = 0\n"
            "  while i < 4\n"
            "    _ = cuda.launch_1d(dev, k, 256, [buf], [256])\n"
            "    i = i + 1\n"
        )
        r_cuda = self.client.tool("thea_diagnose", code=cuda_loop_src, gpu_only=True)
        self.assertEqual([d["error_code"] for d in r_cuda["diagnostics"]], ["TH913"])
        self.assertIn("cuda.launch_1d_1buf_1i", r_cuda["diagnostics"][0]["fixit_hint"])

        # 4d. Scope isolation: `defer` in fn_a does NOT cause false TH910 for `?` in fn_b or top-level
        scope_ok_src = (
            "from option import Result, Ok\n"
            "fn_a() -> Unit\n"
            "  defer print(0)\n"
            "  unit\n"
            "fn_b() -> Result[Int, String]\n"
            "  v = Ok(7)?\n"
            "  Ok(v)\n"
            "print(1)\n"
        )
        r_scope = self.client.tool("thea_diagnose", code=scope_ok_src)
        self.assertTrue(r_scope["ok"], r_scope)
        self.assertEqual(r_scope["diagnostics"], [], f"False TH910 across function boundary: {r_scope!r}")

        # 4e. Clean, properly gated, zero-alloc dual-backend GPU file -> 0 warnings, gpu_clean=True!
        clean_gpu_src = (
            "import metal\n"
            "import cuda\n"
            "\n"
            'msl = "kernel void ok_k(device float* a [[buffer(0)]]) { '
            'threadgroup float smem[256]; threadgroup_barrier(mem_flags::mem_threadgroup); }"\n'
            "\n"
            "run_fast(dev: Int, k: Int, b0: Int, b1: Int) -> Unit\n"
            "  if metal.available()\n"
            "    mut i = 0\n"
            "    while i < 4\n"
            "      _ = metal.launch_1d_2buf_1i(dev, k, 256, b0, b1, 256)\n"
            "      i = i + 1\n"
            "  elif cuda.available()\n"
            "    mut j = 0\n"
            "    while j < 4\n"
            "      _ = cuda.launch_1d_1buf_1i(dev, k, 256, b0, 256)\n"
            "      j = j + 1\n"
        )
        r_clean = self.client.tool("thea_diagnose", code=clean_gpu_src, gpu_only=True)
        self.assertTrue(r_clean["ok"], r_clean)
        self.assertTrue(r_clean["gpu_clean"], r_clean)
        self.assertEqual(r_clean["diagnostics"], [], r_clean)
        self.assertTrue(r_clean["gpu_summary"]["has_availability_gate"])
        self.assertEqual(r_clean["gpu_summary"]["threadgroup_sram_estimates"][0]["bytes"], 1024)

    # ------------------------------------------------------------------
    # 5. MCP Schema Compatibility + CLI `gpu-check` Subcommand
    # ------------------------------------------------------------------
    def test_05_mcp_schema_compat_and_cli_gpu_check(self):
        tools = self.client.rpc("tools/list")["tools"]
        by_name = {t["name"]: t for t in tools}
        self.assertEqual(len(tools), 10)
        self.assertSetEqual(set(by_name), EXPECTED_TOOLS)
        diag_props = by_name["thea_diagnose"]["inputSchema"]["properties"]
        self.assertEqual(diag_props["gpu_lint"]["type"], "boolean")
        self.assertEqual(diag_props["gpu_only"]["type"], "boolean")

        # CLI `gpu-check` on a clean file -> exit 0, gpu_clean=True
        clean_path = self.write(
            "import metal\n"
            "if metal.available()\n"
            "  print(1)\n",
            "clean_gpu.th",
        )
        env = dict(os.environ, THEA_MCP_EXTRA_ROOTS=str(self.root))
        p_ok = subprocess.run(
            [sys.executable, "-B", str(SERVER), "gpu-check", "--path", str(clean_path)],
            capture_output=True,
            text=True,
            env=env,
            timeout=20,
        )
        self.assertEqual(p_ok.returncode, 0, f"stderr={p_ok.stderr!r} stdout={p_ok.stdout!r}")
        d_ok = json.loads(p_ok.stdout)
        self.assertTrue(d_ok["ok"])
        self.assertTrue(d_ok["gpu_clean"])
        self.assertEqual(d_ok["gpu_summary"]["backends_imported"], ["metal"])

        # CLI `gpu-check` on a forbidden `import gpu` file -> exit 1, TH901 reported
        bad_path = self.write("import gpu\nprint(1)\n", "bad_gpu.th")
        p_bad = subprocess.run(
            [sys.executable, "-B", str(SERVER), "gpu-check", "--path", str(bad_path), "--no-compiler-check"],
            capture_output=True,
            text=True,
            env=env,
            timeout=20,
        )
        self.assertEqual(p_bad.returncode, 1, f"stderr={p_bad.stderr!r} stdout={p_bad.stdout!r}")
        d_bad = json.loads(p_bad.stdout)
        self.assertFalse(d_bad["ok"])
        self.assertEqual(d_bad["diagnostics"][0]["error_code"], "TH901")

    # ------------------------------------------------------------------
    # 6. Permanent Audit Regression Tests (UTF-8 Seatbelt + MSL/GPU Linter)
    # ------------------------------------------------------------------
    def test_06_audit_regressions_utf8_seatbelt_and_msl_linter(self):
        # 6a. [SECURITY] _sbpl_quote emits raw UTF-8 (no \uXXXX) & fails closed on control chars
        self.assertEqual(mcp_mod._sbpl_quote("/Users/café/.ssh"), '"/Users/café/.ssh"')
        self.assertNotIn("\\u", mcp_mod._sbpl_quote("/Users/café/.ssh"))
        for bad in ("/tmp/a\x00b", "/tmp/a\nb", "/tmp/a\rb"):
            with self.assertRaises(mcp_mod.ToolError):
                mcp_mod._sbpl_quote(bad)

        # Live Darwin Seatbelt enforcement on non-ASCII UTF-8 `café` paths!
        if IS_MAC:
            cafe_td = tempfile.TemporaryDirectory(prefix="thea-utf8-sb-")
            self.addCleanup(cafe_td.cleanup)
            cafe_home = Path(os.path.realpath(cafe_td.name)) / "café"
            cafe_ssh = cafe_home / ".ssh"
            cafe_work = cafe_home / "work"
            cafe_ssh.mkdir(parents=True)
            cafe_work.mkdir(parents=True)
            secret_ssh = cafe_ssh / "id_rsa"
            secret_ssh.write_text("CAFE_PRIVATE_KEY_SECRET\n", encoding="utf-8")
            ok_file = cafe_work / "ok.txt"
            ok_file.write_text("CAFE_ALLOWED_DATA\n", encoding="utf-8")

            # Test direct sandbox-exec with allow(cafe_home) + deny(cafe_home/.ssh) using _sbpl_quote:
            # With the old json.dumps(ensure_ascii=True) bug, TinyScheme failed to match \u00e9 and
            # ALLOWED reading café/.ssh/id_rsa! With _sbpl_quote, reading café/.ssh/id_rsa MUST fail.
            sb_policy = (
                "(version 1)(allow default)"
                "(deny file-read-data)"
                f"(allow file-read-data (literal \"/\") (subpath \"/System\") (subpath \"/usr/lib\")"
                f" (subpath \"/bin\") (subpath \"/dev\") (subpath {mcp_mod._sbpl_quote(str(cafe_home))}))"
                f"(deny file-read-data (subpath {mcp_mod._sbpl_quote(str(cafe_ssh))}))"
            )
            r_deny = subprocess.run(
                ["/usr/bin/sandbox-exec", "-p", sb_policy, "/bin/cat", str(secret_ssh)],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertNotEqual(r_deny.returncode, 0, f"UTF-8 Seatbelt deny bypassed! stdout={r_deny.stdout!r}")
            self.assertNotIn("CAFE_PRIVATE_KEY_SECRET", r_deny.stdout)

            r_allow = subprocess.run(
                ["/usr/bin/sandbox-exec", "-p", sb_policy, "/bin/cat", str(ok_file)],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(r_allow.returncode, 0, f"UTF-8 Seatbelt allow failed! stderr={r_allow.stderr!r}")
            self.assertEqual(r_allow.stdout, "CAFE_ALLOWED_DATA\n")

            # Also verify live policy() emitted under HOME=cafe_home has raw UTF-8 (no \u00e9)
            old_home = os.environ.get("HOME")
            try:
                os.environ["HOME"] = str(cafe_home)
                deny_clause = mcp_mod._darwin_sensitive_deny_rules()
                self.assertIn(f'(subpath "{cafe_ssh}")', deny_clause)
                self.assertNotIn("\\u00e9", deny_clause)
            finally:
                if old_home is None:
                    os.environ.pop("HOME", None)
                else:
                    os.environ["HOME"] = old_home

        # 6b. Real `library/metal/metal_continual.th` has ZERO TH912 false positives!
        cont_path = ROOT / "library" / "metal" / "metal_continual.th"
        if cont_path.is_file():
            r_cont = mcp_mod.thea_gpu_check(path=str(cont_path), include_compiler_check=False)
            th912_cont = [d for d in r_cont["diagnostics"] if d["error_code"] == "TH912"]
            self.assertEqual(th912_cont, [], f"False TH912 on metal_continual.th: {th912_cont!r}")
            self.assertTrue(r_cont["gpu_clean"], r_cont)

        # 6c. Escaped `\nthreadgroup float huge[5000];` MUST be caught (20000 B > 16384 B)
        esc_tg_src = 'import metal\nmsl = "kernel void k() {\\nthreadgroup float huge[5000];\\n}"\n'
        r_esc = self.client.tool("thea_diagnose", code=esc_tg_src, gpu_only=True)
        th912_esc = [d for d in r_esc["diagnostics"] if d["error_code"] == "TH912"]
        self.assertEqual(len(th912_esc), 1, r_esc)
        self.assertEqual(th912_esc[0]["estimated_bytes"], 20000)

        # 6d. Same-line multi-kernel (`\nkernel void`) resets SRAM cleanly (12 KB + 12 KB -> 0 warnings!)
        same_line_2k = (
            "import metal\n"
            'msl = "kernel void k1() {\\nthreadgroup float a[3000];\\n}'
            '\\nkernel void k2() {\\nthreadgroup float b[3000];\\n}"\n'
        )
        r_2k = self.client.tool("thea_diagnose", code=same_line_2k, gpu_only=True)
        self.assertEqual([d for d in r_2k["diagnostics"] if d["error_code"] == "TH912"], [], r_2k)
        ests = r_2k["gpu_summary"]["threadgroup_sram_estimates"]
        self.assertEqual([(e["kernel"], e["bytes"], e["kernel_total_bytes"]) for e in ests], [
            ("k1", 12000, 12000),
            ("k2", 12000, 12000),
        ])

        # 6e. Multiple `mem_flags::mem_none` on ONE line are ALL caught via finditer with exact patches!
        multi_mn_src = (
            "import metal\n"
            'msl = "kernel void k() {\\nthreadgroup_barrier(mem_flags::mem_none);'
            '\\nthreadgroup_barrier(mem_flags::mem_none);\\n}"\n'
        )
        r_mn = self.client.tool("thea_diagnose", code=multi_mn_src, gpu_only=True)
        th911_mn = [d for d in r_mn["diagnostics"] if d["error_code"] == "TH911"]
        self.assertEqual(len(th911_mn), 2, f"Expected 2 TH911 on same line, got: {th911_mn!r}")
        self.assertLess(th911_mn[0]["col"], th911_mn[1]["col"])
        for d in th911_mn:
            patched = apply_patch_bytes(multi_mn_src.encode("utf-8"), d["suggested_patch"]).decode("utf-8")
            self.assertEqual(patched.count("mem_flags::mem_threadgroup"), 1)
            self.assertEqual(patched.count("mem_flags::mem_none"), 1)

        # 6f. Multiline `"""..."""` string masks C ternaries `?` and `metal.launch_1d` (0 false TH910/TH913!)
        multiline_str_src = (
            "import metal\n"
            "safe_fn(dev: Int) -> Unit\n"
            "  defer print(0)\n"
            "  mut i = 0\n"
            "  while i < 2\n"
            '    msl = """\n'
            "kernel void ternary_k(device float* a [[buffer(0)]]) {\n"
            "  float v = (a[0] > 0.0f) ? 1.0f : 0.0f;\n"
            "  /* doc text inside triple-quoted string: metal.launch_1d(dev, k, 1024, [a], [1024]) */\n"
            "  metal.launch_1d(dev, k, 1024, [a], [1024]);\n"
            "  threadgroup float smem[256];\n"
            "  threadgroup_barrier(mem_flags::mem_threadgroup);\n"
            "}\n"
            '"""\n'
            "    i = i + 1\n"
        )
        r_ml = self.client.tool("thea_diagnose", code=multiline_str_src, gpu_only=True)
        self.assertEqual(r_ml["diagnostics"], [], f"False warning inside multiline triple-quoted string: {r_ml!r}")
        self.assertTrue(r_ml["gpu_clean"])

        # 6g. MSL `#define` with trailing `//` and `/*...*/` comments, chained macros, & `atomic_*` types!
        chained_atomic_src = (
            "import metal\n"
            'msl = """\n'
            "#define A 64 // tile width\n"
            "#define B (A * 65) /* padded count */\n"
            "kernel void atomic_k(device uint* out [[buffer(0)]]) {\n"
            "  threadgroup atomic_uint counts[B];\n"
            "  threadgroup atomic_int flags[16];\n"
            "  threadgroup atomic_float accum[16];\n"
            "}\n"
            '"""\n'
        )
        r_ca = self.client.tool("thea_diagnose", code=chained_atomic_src, gpu_only=True)
        th912_ca = [d for d in r_ca["diagnostics"] if d["error_code"] == "TH912"]
        self.assertEqual(len(th912_ca), 1, r_ca)
        # B = 64 * 65 = 4160, atomic_uint = 4 B -> 16640 B > 16384 B
        self.assertEqual(th912_ca[0]["estimated_bytes"], 16640)
        ca_ests = r_ca["gpu_summary"]["threadgroup_sram_estimates"]
        self.assertEqual([(e["type"], e["bytes"]) for e in ca_ests], [
            ("atomic_uint", 16640),
            ("atomic_int", 64),
            ("atomic_float", 64),
        ])


if __name__ == "__main__":
    unittest.main(verbosity=2)
