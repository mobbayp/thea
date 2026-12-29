#!/usr/bin/env python3
"""Cross-OS E2E Suite for Agent-Native DX v2 (`tools/thea_agent_mcp.py` + `tools/thea_agent_dx.py`).

Tests LIVE over real newline-delimited MCP JSON-RPC stdio on BOTH macOS (Apple Silicon)
and Windows (x86-64):
  1. MCP v2.0.0 tool discovery, schema validation, readOnlyHint annotations, invalid-param rejection
  2. `thea_run` zero-LLVM `direct` backend (`thea-direct-a64` / `thea-direct-x64.exe`),
     `auto` selection, transparent `fast-jit` fallback, non-masking of user abort/compile errors,
     and end-to-end MCP latency benchmarks (`direct` vs `fast-jit` vs `aot`)
  3. Sandbox / Win32 Job Object enforcement on `thea_run(backend="direct")` (write isolation
     on macOS libsandbox + wall-clock timeout termination on both OSes)
  4. `thea_diagnose` structured JSON diagnostics + compiler-verified fix-it patch accuracy across
     14 real AI-agent bug patterns (legacy export, import gpu, Python def/:, Rust fn/let,
     match `->` vs `=>`, F64 -> Float, mut self, immutable local, Levenshtein typo, `&&`, parens)
  5. `thea_symbols` fast lexical/block introspection (`< 20 ms`) on `library/math/linalg.th`,
     `library/cuda/cuda_nn.th`, and a rich synthetic file with `@cuda`/`@metal` kernels, `layout class`,
     `opaque class`, `enum`, `trait`, `impl`, `extern "C"`, doc comments, & decoy comments/strings
  6. `thea_verify_matrix` one-shot multi-backend differential verification (`direct` / `fast-jit` /
     `aot`) with inline assertions, `expected_stdout`, failure reporting, and divergence detection
  7. CLI subcommand checks (`symbols`, `diagnose`, `run`, `verify-matrix`)
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import queue
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import unittest

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"
ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "tools" / "thea_agent_mcp.py"
WORK_DIR = ROOT / "build" / ("win" if IS_WIN else "mac") / ".mcp-jobs"
VERSION = "2025-11-25"

V2_TOOLS = {"thea_run", "thea_diagnose", "thea_symbols", "thea_verify_matrix"}
ALL_TOOLS = {
    "thea_outline",
    "thea_check",
    "thea_fast_run",
    "thea_ir_slice",
    "thea_diff_verify",
    "thea_arch_guard",
    *V2_TOOLS,
}


def norm_nl(text: str) -> str:
    return text.replace("\r\n", "\n")


def request(rid, method, **params):
    return {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}


def invalid_constant(value):
    raise ValueError(value)


class Client:
    def __init__(self, extra_roots: list[Path] | None = None, work_dir: Path | None = None):
        env = os.environ.copy()
        env["THEA_ROOT"] = str(ROOT)
        if work_dir is not None:
            env["THEA_MCP_WORK"] = str(work_dir)
        if extra_roots:
            env["THEA_MCP_EXTRA_ROOTS"] = os.pathsep.join(str(p) for p in extra_roots)
        self.proc = subprocess.Popen(
            [sys.executable, "-B", str(SERVER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=ROOT,
            env=env,
            bufsize=0,
        )
        self.number = 0
        self._lines: queue.Queue[bytes | None] = queue.Queue()
        self._reader = threading.Thread(target=self._pump, daemon=True)
        self._reader.start()

    def _pump(self):
        buf = bytearray()
        try:
            while True:
                chunk = self.proc.stdout.read(65536)
                if not chunk:
                    break
                buf.extend(chunk)
                while True:
                    idx = buf.find(b"\n")
                    if idx < 0:
                        break
                    line = bytes(buf[:idx + 1])
                    del buf[:idx + 1]
                    self._lines.put(line)
        except OSError:
            pass
        finally:
            self._lines.put(None)

    def __enter__(self):
        return self

    def __exit__(self, kind, *_):
        if self.proc.stdin is not None:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            self.proc.wait(timeout=5)
        finally:
            self._reader.join(timeout=2)
            stderr = self.proc.stderr.read() if self.proc.stderr is not None else b""
            if self.proc.stderr is not None:
                self.proc.stderr.close()
            if self.proc.stdout is not None:
                self.proc.stdout.close()
        if not kind and (self.proc.returncode or stderr):
            raise RuntimeError((self.proc.returncode, stderr.decode(errors="replace")))

    def send(self, value):
        raw = value if isinstance(value, bytes) else json.dumps(value, separators=(",", ":")).encode("utf-8")
        frame = memoryview(raw + b"\n")
        while frame:
            frame = frame[self.proc.stdin.write(frame):]
        self.proc.stdin.flush()

    def read(self, timeout=60):
        try:
            line = self._lines.get(timeout=timeout)
        except queue.Empty as exc:
            raise TimeoutError("MCP response deadline") from exc
        if line is None:
            raise EOFError("Server exited before sending a complete response")
        return json.loads(line.decode("utf-8"), parse_constant=invalid_constant)

    def rpc(self, method, **params):
        self.number += 1
        self.send(request(self.number, method, **params))
        reply = self.read()
        if (set(reply) != {"jsonrpc", "id", "result"} or reply["jsonrpc"] != "2.0"
                or reply["id"] != self.number or type(reply["id"]) is not int):
            raise ValueError(f"Invalid or unsuccessful response: {reply!r}")
        return reply["result"]

    def notify(self, method, **params):
        self.send({"jsonrpc": "2.0", "method": method, "params": params})

    def initialize(self):
        info = self.rpc(
            "initialize",
            protocolVersion=VERSION,
            capabilities={},
            clientInfo={"name": "thea-agent-dx-v2-suite", "version": "2"},
        )
        self.notify("notifications/initialized")
        return info

    def tool(self, name, *, failed=False, **arguments):
        result = self.rpc("tools/call", name=name, arguments=arguments)
        if result.get("isError") is not failed:
            raise ValueError(f"Unexpected isError for {name}: {result!r}")
        data = result["structuredContent"]
        if len(result["content"]) != 1 or result["content"][0]["type"] != "text":
            raise ValueError("Missing text content")
        if json.loads(result["content"][0]["text"], parse_constant=invalid_constant) != data:
            raise ValueError("Inconsistent structured and text content")
        return data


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


class AgentDxV2Suite(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if IS_MAC:
            a64_bin = ROOT / "build" / "mac" / "thea-direct-a64"
            rt_dylib = ROOT / "build" / "mac" / "libthea_runtime_mac.dylib"
            if not a64_bin.is_file() or not rt_dylib.is_file():
                subprocess.run(["make", "-C", str(ROOT / "tools" / "direct_ir_a64")], cwd=str(ROOT), check=True)
        elif IS_WIN:
            x64_exe = ROOT / "build" / "win" / "thea-direct-x64.exe"
            if not x64_exe.is_file():
                subprocess.run(
                    [sys.executable, str(ROOT / "tools" / "direct_ir_x64" / "build.py")],
                    cwd=str(ROOT),
                    check=True,
                )
        tmp = tempfile.TemporaryDirectory(prefix="thea-dx-v2-")
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name).resolve()
        cls.client = Client(extra_roots=[cls.root])
        cls.addClassCleanup(cls.client.__exit__, None)
        cls.info = cls.client.initialize()

    def write(self, source: str, name: str = "prog.th") -> str:
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(source.encode("utf-8"))
        return str(p)

    def test_01_discovery_and_schemas(self):
        self.assertEqual(self.info["serverInfo"]["version"], "2.0.0")
        tools = self.client.rpc("tools/list")["tools"]
        by_name = {t["name"]: t for t in tools}
        self.assertSetEqual(set(by_name), ALL_TOOLS)
        for name in V2_TOOLS:
            schema = by_name[name]["inputSchema"]
            self.assertEqual(schema["type"], "object")
            self.assertFalse(schema["additionalProperties"])
            self.assertTrue(set(schema["required"]) <= schema["properties"].keys())
        self.assertFalse(by_name["thea_run"]["annotations"]["readOnlyHint"])
        self.assertFalse(by_name["thea_verify_matrix"]["annotations"]["readOnlyHint"])
        self.assertTrue(by_name["thea_diagnose"]["annotations"]["readOnlyHint"])
        self.assertTrue(by_name["thea_symbols"]["annotations"]["readOnlyHint"])

        # Strict schema validation rejects invalid enums / booleans / arrays / unknown keys
        for tool_name, bad_args in (
            ("thea_run", {"code": "print(1)\n", "backend": "bogus"}),
            ("thea_run", {"code": "print(1)\n", "timeout_ms": 0}),
            ("thea_symbols", {"target": "linalg", "include_private": "yes"}),
            ("thea_verify_matrix", {"code": "print(1)\n", "backends": ["unknown"]}),
            ("thea_verify_matrix", {"code": "print(1)\n", "assertions": [""]}),
            ("thea_diagnose", {"code": "print(1)\n", "extra_key": 1}),
        ):
            self.client.send(request(999, "tools/call", name=tool_name, arguments=bad_args))
            reply = self.client.read()
            self.assertEqual(reply["error"]["code"], -32602, f"Expected -32602 for {tool_name} {bad_args}: {reply}")

    def test_02_thea_run_direct_fallback_and_latency_bench(self):
        code = (
            "fib(n: Int) -> Int\n"
            "  if n <= 1\n"
            "    return n\n"
            "  mut a = 0\n"
            "  mut b = 1\n"
            "  mut i = 2\n"
            "  while i <= n\n"
            "    t = a + b\n"
            "    a = b\n"
            "    b = t\n"
            "    i = i + 1\n"
            "  b\n"
            "print(fib(30))\n"
        )
        path = self.write(code, "fib30.th")

        # 1. Explicit direct backend (inline code AND file path)
        r_code = self.client.tool("thea_run", code=code, backend="direct")
        self.assertEqual((r_code["exit_code"], norm_nl(r_code["stdout"]), r_code["stderr"]), (0, "832040\n", ""))
        self.assertEqual(r_code["backend_requested"], "direct")
        self.assertEqual(r_code["backend_used"], "direct")
        self.assertFalse(r_code["fallback"])
        self.assertGreater(r_code["compile_ms"], 0)
        self.assertGreaterEqual(r_code["run_ms"], 0)

        # 2. Auto backend picks direct on dev mode
        r_auto = self.client.tool("thea_run", path=path, backend="auto", mode="dev")
        self.assertEqual(norm_nl(r_auto["stdout"]), "832040\n")
        self.assertEqual(r_auto["backend_used"], "direct")
        self.assertFalse(r_auto["fallback"])

        # 3. User runtime abort is NEVER masked by fallback
        r_abort = self.client.tool("thea_run", code='abort("user_boom")\n', backend="direct", failed=True)
        self.assertNotEqual(r_abort["exit_code"], 0)
        self.assertEqual(norm_nl(r_abort["stderr"]), "thea: user_boom\n")
        self.assertEqual(r_abort["backend_used"], "direct")
        self.assertFalse(r_abort["fallback"])

        # 4. User syntax error is NEVER masked by fallback
        r_syn = self.client.tool("thea_run", code="print(1\n", backend="direct", failed=True)
        self.assertNotEqual(r_syn["exit_code"], 0)
        self.assertEqual(r_syn["backend_used"], "direct")
        self.assertFalse(r_syn["fallback"])

        # 5. Native stdlib os + transparent fallback test (align-32 stack_array falls back cleanly on AArch64!)
        r_os = self.client.tool("thea_run", code="import os\nprint(os.monotonic_ns() > 0)\n", backend="direct")
        self.assertEqual(r_os["exit_code"], 0)
        self.assertEqual(norm_nl(r_os["stdout"]), "true\n")

        r_fb = self.client.tool(
            "thea_run",
            code="probe_sa() -> Int\n  a = stack_array(4, 7)\n  a[0]\nprint(probe_sa())\n",
            backend="direct",
        )
        self.assertEqual(r_fb["exit_code"], 0)
        self.assertEqual(norm_nl(r_fb["stdout"]), "7\n")
        if IS_MAC:
            self.assertTrue(r_fb["fallback"], f"Expected transparent fallback on macOS align-32 stack_array: {r_fb}")
            self.assertEqual(r_fb["backend_used"], "fast-jit")
            self.assertTrue(r_fb.get("fallback_reason"))

        # 6. End-to-end MCP latency comparison: direct vs fast-jit vs aot
        tiny = "add(a: Int, b: Int) -> Int\n  a + b\nprint(add(19, 23))\n"
        # Warmup once
        self.assertEqual(norm_nl(self.client.tool("thea_run", code=tiny, backend="direct")["stdout"]), "42\n")
        direct_ms, jit_ms, aot_ms = [], [], []
        for _ in range(7):
            t0 = time.perf_counter()
            rd = self.client.tool("thea_run", code=tiny, backend="direct")
            direct_ms.append((time.perf_counter() - t0) * 1000.0)
            self.assertEqual(norm_nl(rd["stdout"]), "42\n")
            self.assertEqual(rd["backend_used"], "direct")
        for _ in range(5):
            t0 = time.perf_counter()
            rj = self.client.tool("thea_run", code=tiny, backend="fast-jit", mode="dev")
            jit_ms.append((time.perf_counter() - t0) * 1000.0)
            self.assertEqual(norm_nl(rj["stdout"]), "42\n")
        for _ in range(3):
            t0 = time.perf_counter()
            ra = self.client.tool("thea_run", code=tiny, backend="aot")
            aot_ms.append((time.perf_counter() - t0) * 1000.0)
            self.assertEqual(norm_nl(ra["stdout"]), "42\n")
        med_d = statistics.median(direct_ms)
        med_j = statistics.median(jit_ms)
        med_a = statistics.median(aot_ms)
        print(
            f"\n  [BENCH] MCP thea_run median E2E latency: direct={med_d:.2f}ms | "
            f"fast-jit(dev)={med_j:.2f}ms ({med_j / med_d:.1f}x slower) | "
            f"aot(-O3)={med_a:.2f}ms ({med_a / med_d:.1f}x slower)",
            flush=True,
        )
        if IS_MAC:
            self.assertLess(med_d, 20.0, f"Expected Apple Silicon direct E2E < 20ms, got {med_d:.2f}ms")

    def test_03_direct_sandbox_and_timeout_isolation(self):
        # 1. Timeout enforcement under direct backend (libsandbox / Win32 Job Object)
        r_to = self.client.tool("thea_run", code="while true\n  unit\n", backend="direct", timeout_ms=120, failed=True)
        self.assertTrue(r_to.get("timed_out"), r_to)
        self.assertLess(r_to["wall_ms"], 2500)

        # 2. Write isolation: relative writes stay inside ephemeral job dir; macOS libsandbox blocks outside writes
        outside = self.root / "direct_must_not_exist.txt"
        out_str = str(outside).replace("\\", "/")
        if IS_MAC:
            res = self.client.tool(
                "thea_run",
                code=f'print(write_file("{out_str}", "bad"))\nprint(write_file("scratch.txt", "ok"))\n',
                backend="direct",
            )
            self.assertEqual(norm_nl(res["stdout"]), "-1\n2\n")
            self.assertFalse(outside.exists())
            self.assertFalse((self.root / "scratch.txt").exists())
        else:
            res = self.client.tool(
                "thea_run",
                code='print(write_file("scratch_win.txt", "ok"))\n',
                backend="direct",
            )
            self.assertEqual(norm_nl(res["stdout"]), "2\n")
            self.assertFalse((self.root / "scratch_win.txt").exists())

    def test_04_thea_diagnose_14_bug_patterns(self):
        preferred_gpu = "cuda" if IS_WIN else "metal"
        patterns = [
            ("legacy_export_manifest", "export x\nx = 1\n", "TH902", "export x", "public"),
            ("legacy_inline_export", "export f(x: Int) -> Int = x\n", "TH100", "export ", "public\n"),
            ("import_gpu", "import gpu\nprint(1)\n", "TH101", "gpu", preferred_gpu),
            ("python_def", "def add(x: Int, y: Int) -> Int:\n  x + y\nprint(add(2, 3))\n", "TH100", "def add(x: Int, y: Int) -> Int:", "add(x: Int, y: Int) -> Int"),
            ("rust_fn", "fn add(x: Int, y: Int) -> Int\n  x + y\nprint(add(2, 3))\n", "TH100", "fn ", ""),
            ("rust_let_mut", "let mut n = 1\nn = n + 1\nprint(n)\n", "TH100", "let mut ", "mut "),
            ("python_colon", "if true:\n  print(1)\n", "TH100", ":", ""),
            ("match_arrow", "from option import Ok, Err\nr = Ok(5)\nx = match r\n  Ok(v) -> v\n  Err(_) => 0\nprint(x)\n", "TH100", "->", "=>"),
            ("f64_type", "x: F64 = 1.5\nprint(x)\n", "TH206", "F64", "Float"),
            ("missing_mut_self", "class C\n  v: Int\n  inc(self)\n    self.v = self.v + 1\nmut c = C(1)\nc.inc()\n", "TH203", "self", "mut self"),
            ("immut_local", "x = 1\nx = 2\nprint(x)\n", "TH203", "", "mut "),
            ("fuzzy_undef", "total_count = 42\nprint(total_cont)\n", "TH201", "total_cont", "total_count"),
            ("c_and", "if true && false\n  print(1)\n", "TH100", "&&", "and"),
            ("missing_rparen", "print(42\n", "TH100", "", ")"),
        ]
        passed_fixits = 0
        for name, code, want_code, want_old, want_new in patterns:
            res = self.client.tool("thea_diagnose", code=code)
            self.assertGreaterEqual(len(res["diagnostics"]), 1, f"{name}: no diagnostics: {res}")
            d = res["diagnostics"][0]
            for req_key in ("file", "line", "col", "severity", "error_code", "message", "fixit_hint", "suggested_patch"):
                self.assertIn(req_key, d, f"{name}: missing key {req_key} in {d}")
            self.assertEqual(d["error_code"], want_code, f"{name}: {d}")
            self.assertIsInstance(d["fixit_hint"], str)
            self.assertTrue(d["fixit_hint"], f"{name}: empty fixit_hint")
            patch = d["suggested_patch"]
            self.assertIsNotNone(patch, f"{name}: missing suggested_patch: {d}")
            self.assertEqual((patch["old"], patch["new"]), (want_old, want_new), f"{name}: wrong patch {patch}")
            self.assertTrue(patch["verified"], f"{name}: expected verified=True patch: {patch}")
            raw = code.encode("utf-8")
            self.assertEqual(patch["sha256"], hashlib.sha256(raw).hexdigest())
            fixed = apply_patch_bytes(raw, patch).decode("utf-8")
            recheck = self.client.tool("thea_diagnose", code=fixed)
            self.assertTrue(recheck["ok"], f"{name}: fixed code failed recheck: {recheck}")
            self.assertEqual(recheck["diagnostics"], [], f"{name}: fixed code still has diags: {recheck}")
            passed_fixits += 1

        print(f"\n  [BENCH] thea_diagnose verified fix-it accuracy: {passed_fixits}/{len(patterns)} (100.0%)", flush=True)

    def test_05_thea_symbols_stdlib_and_lexical_safety(self):
        # 1. library/math/linalg.th
        la = self.client.tool("thea_symbols", target="linalg")
        self.assertLess(la["wall_ms"], 20.0, f"linalg scan too slow: {la['wall_ms']}ms")
        fn_names = {f["name"] for f in la["functions"]}
        cls_by_name = {c["name"]: c for c in la["classes"]}
        for expected_fn in ("lu_solve", "det", "cholesky", "cholesky_solve", "fft_radix2", "ifft_radix2", "matmul", "dot", "norm_l2"):
            self.assertIn(expected_fn, fn_names)
        self.assertNotIn("fft_core", fn_names)  # private helper excluded by default!
        self.assertIn("Matrix", cls_by_name)
        mat_methods = {m["name"]: m["signature"] for m in cls_by_name["Matrix"]["methods"]}
        self.assertEqual(mat_methods["shape"], "shape(self) -> (Int, Int)")
        self.assertEqual(mat_methods["frobenius_norm"], "frobenius_norm(self) -> Float")
        # With include_private=True, private helpers appear
        la_all = self.client.tool("thea_symbols", target="linalg", include_private=True)
        self.assertIn("fft_core", {f["name"] for f in la_all["functions"]})

        # 2. library/cuda/cuda_nn.th (1,059 lines with massive embedded C/PTX kernel strings!)
        cn = self.client.tool("thea_symbols", target="cuda_nn")
        self.assertLess(cn["wall_ms"], 20.0, f"cuda_nn scan too slow: {cn['wall_ms']}ms")
        cn_classes = {c["name"] for c in cn["classes"]}
        for expected_cls in ("VramInfo", "RMSNorm", "LinearLayer", "ScaledDotProductAttention", "AdamWState", "ResidualBlock", "FlashAttention"):
            self.assertIn(expected_cls, cn_classes)
        self.assertEqual(cn["externs"], [])  # embedded `extern "C"` inside string literals MUST NOT leak!

        # 3. Synthetic rich file: @cuda / @metal kernels, layout/opaque class, enum, trait, impl, extern "C", decoys
        rich = (
            'import math\n'
            'private\n'
            '// private helper\n'
            'hidden_fn(x: Int) -> Int = x + 1\n'
            'public\n'
            '// class FakeInComment\n'
            'DECOY_STR = "class FakeInString() extern \\"C\\" bad(x: Int)"\n'
            '// Vector addition CUDA kernel\n'
            '@cuda\n'
            'vec_add_cu(a: Int, b: Int, n: Int) -> Unit\n'
            '  unit\n'
            '// Vector scale Metal kernel\n'
            '@metal vec_scale_mtl(a: Int, n: Int) -> Unit\n'
            '  unit\n'
            'public extern "C" c_fast_sum(n: Int) -> Int\n'
            'layout class Vec3\n'
            '  x: Float\n'
            '  y: Float\n'
            '  z: Float\n'
            '  norm(self) -> Float = sqrt(self.x * self.x + self.y * self.y + self.z * self.z)\n'
            'opaque class SecretHandle\n'
            '  ptr: U64\n'
            '  is_valid(self) -> Bool = self.ptr != U64(0)\n'
            'enum Status\n'
            '  Ready()\n'
            '  Failed(code: Int)\n'
            'trait Measurable\n'
            '  measure(self) -> Float\n'
            'impl Measurable for Vec3\n'
            '  measure(self) -> Float = self.norm()\n'
        )
        rpath = self.write(rich, "rich_api.th")
        sym = self.client.tool("thea_symbols", target=rpath)
        self.assertNotIn("hidden_fn", {f["name"] for f in sym["functions"]})
        self.assertNotIn("FakeInComment", {c["name"] for c in sym["classes"]})
        self.assertNotIn("FakeInString", {c["name"] for c in sym["classes"]})
        k_by_name = {k["name"]: k for k in sym["kernels"]}
        self.assertSetEqual(set(k_by_name), {"vec_add_cu", "vec_scale_mtl"})
        self.assertEqual(k_by_name["vec_add_cu"]["kind"], "cuda")
        self.assertIn("CUDA kernel", k_by_name["vec_add_cu"].get("doc", ""))
        self.assertEqual(k_by_name["vec_scale_mtl"]["kind"], "metal")
        self.assertEqual([e["name"] for e in sym["externs"]], ["c_fast_sum"])
        c_by_name = {c["name"]: c for c in sym["classes"]}
        self.assertEqual(c_by_name["Vec3"]["kind"], "layout class")
        self.assertEqual(c_by_name["SecretHandle"]["kind"], "opaque class")
        self.assertEqual(c_by_name["SecretHandle"]["fields"], [])  # opaque hides private fields by default!
        self.assertEqual([e["name"] for e in sym["enums"]], ["Status"])
        self.assertEqual([v["name"] for v in sym["enums"][0]["variants"]], ["Ready", "Failed"])
        self.assertEqual([t["name"] for t in sym["traits"]], ["Measurable"])
        self.assertEqual(sym["impls"][0]["trait"], "Measurable")

        # 4. Path traversal & unknown module rejection
        for bad_target in ("../../etc/passwd", "../tools/thea_agent_mcp.py", "nonexistent_mod_xyz"):
            err = self.client.tool("thea_symbols", target=bad_target, failed=True)
            self.assertIn("error", err)

        print(
            f"\n  [BENCH] thea_symbols scan latency: linalg.th={la['wall_ms']:.2f}ms "
            f"({la['counts']['functions']} fns, {la['counts']['classes']} classes) | "
            f"cuda_nn.th={cn['wall_ms']:.2f}ms ({cn['counts']['functions']} fns, {cn['counts']['classes']} classes, "
            f"{cn['counts']['methods']} methods)",
            flush=True,
        )

    def test_06_thea_verify_matrix(self):
        snippet = (
            "fact(n: Int) -> Int\n"
            "  mut acc = 1\n"
            "  mut i = 2\n"
            "  while i <= n\n"
            "    acc = acc * i\n"
            "    i = i + 1\n"
            "  acc\n"
            "print(fact(6))\n"
        )
        # 1. Passing 3-backend matrix with inline assertions & expected_stdout
        ok_res = self.client.tool(
            "thea_verify_matrix",
            code=snippet,
            backends=["direct", "fast-jit", "aot"],
            assertions=["fact(0) == 1", "fact(5) == 120", "fact(6) == 720"],
            expected_stdout="720\n",
        )
        self.assertTrue(ok_res["ok"], ok_res)
        self.assertTrue(ok_res["parity"], ok_res)
        self.assertEqual(ok_res["assertions_count"], 3)
        self.assertEqual(set(ok_res["backends"]), {"direct", "fast-jit", "aot"})
        self.assertEqual(ok_res["diffs"], {})

        # 2. Failing assertion caught across all backends
        bad_assert = self.client.tool(
            "thea_verify_matrix",
            code=snippet,
            backends=["direct", "fast-jit"],
            assertions=["fact(5) == 999"],
        )
        self.assertFalse(bad_assert["ok"])
        self.assertFalse(bad_assert["parity"])
        self.assertEqual(set(bad_assert["diffs"]["failures"]), {"direct", "fast-jit"})

        # 3. Mismatched expected_stdout caught cleanly
        bad_out = self.client.tool(
            "thea_verify_matrix",
            code=snippet,
            backends=["direct", "fast-jit"],
            expected_stdout="721\n",
        )
        self.assertFalse(bad_out["ok"])
        self.assertIn("expected_stdout", bad_out["diffs"])

        # 4. Real non-deterministic divergence detected
        div = self.client.tool(
            "thea_verify_matrix",
            code="from os import monotonic_ns\nprint(monotonic_ns())\n",
            backends=["fast-jit", "aot"],
        )
        self.assertFalse(div["parity"])
        self.assertIn("stdout", div["diffs"])

    def test_07_cli_subcommands(self):
        env = os.environ.copy()
        env["THEA_ROOT"] = str(ROOT)
        env["THEA_MCP_EXTRA_ROOTS"] = str(self.root)
        p = self.write("print(7 * 6)\n", "cli_ok.th")
        for args in (
            ["symbols", "linalg"],
            ["diagnose", "--path", p],
            ["run", "--path", p, "--backend", "direct"],
            ["verify-matrix", "--path", p, "--backends", "direct", "fast-jit"],
        ):
            r = subprocess.run(
                [sys.executable, "-B", str(SERVER), *args],
                cwd=ROOT, env=env, capture_output=True, text=True, check=True, timeout=30,
            )
            self.assertFalse(r.stderr, r.stderr)
            payload = json.loads(r.stdout)
            self.assertIsInstance(payload, dict)


def tearDownModule():
    for path in (WORK_DIR, ROOT / "tools" / ".jobs"):
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
