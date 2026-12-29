#!/usr/bin/env python3
"""Suite verifying Thea's VS Code extension upgrade, TextMate grammar,
repo `.gitattributes`, and GitHub Linguist upstream submission kit.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
VSCODE = ROOT / "editors" / "vscode"
LINGUIST = ROOT / "editors" / "linguist"
SAMPLES_DIR = LINGUIST / "samples" / "Thea"
LIBRARY = ROOT / "library"


def resolve_compiler() -> Path:
    host = {"darwin": "mac", "linux": "linux", "win32": "win"}[sys.platform]
    return ROOT / "build" / host / ("thea-compiler.exe" if host == "win" else "thea-compiler")


class EditorAndLinguistSuite(unittest.TestCase):
    def test_01_vscode_manifests_and_grammar_schema(self):
        pkg = json.loads((VSCODE / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(pkg["version"], "0.2.0")
        self.assertEqual(pkg["license"], "MIT")
        cmds = {c["command"] for c in pkg["contributes"]["commands"]}
        self.assertTrue(
            {"thea.restartServer", "thea.runDoctor", "thea.runFile", "thea.gpuCheck"} <= cmds,
            f"Missing commands: {cmds}",
        )
        props = pkg["contributes"]["configuration"]["properties"]
        for key in ("thea.path", "thea.lsp.enabled", "thea.lsp.args", "thea.lsp.debounceMs"):
            self.assertIn(key, props)

        lang_cfg = json.loads((VSCODE / "language-configuration.json").read_text(encoding="utf-8"))
        auto_opens = [p["open"] for p in lang_cfg["autoClosingPairs"]]
        self.assertIn('"""', auto_opens)
        self.assertLess(auto_opens.index('"""'), auto_opens.index('"'))
        self.assertIn(['"""', '"""'], lang_cfg["surroundingPairs"])
        self.assertTrue(lang_cfg.get("onEnterRules"), "Expected // comment onEnterRules")

        grammar = json.loads((VSCODE / "syntaxes" / "thea.tmLanguage.json").read_text(encoding="utf-8"))
        self.assertEqual(grammar["scopeName"], "source.thea")
        repo = grammar["repository"]
        for key in ("attributes", "declarations", "triple_strings", "triple_fstrings", "fstrings", "strings"):
            self.assertIn(key, repo)
        expr_inc = [p["include"] for p in repo["expression"]["patterns"] if "include" in p]
        self.assertLess(expr_inc.index("#triple_strings"), expr_inc.index("#strings"))
        self.assertLess(expr_inc.index("#triple_fstrings"), expr_inc.index("#fstrings"))

        # Verify every regex in grammar compiles cleanly in Python `re` too (catches unclosed groups)
        def walk(node):
            if isinstance(node, list):
                for item in node:
                    walk(item)
            elif isinstance(node, dict):
                for k in ("match", "begin", "end"):
                    if k in node:
                        pat = node[k]
                        self.assertNotIn(r"\p{", pat, f"Non-Oniguruma JS escape in {pat!r}")
                        re.compile(pat)
                for k, v in node.items():
                    if k not in ("match", "begin", "end"):
                        walk(v)

        walk(grammar)

        # If Ruby (Oniguruma — exact GitHub Linguist regex engine) is installed, compile every regex
        # in Oniguruma AND verify linear-time matching (ReDoS guard: 40K spaces < 50 ms)!
        if shutil.which("ruby"):
            ruby_check = subprocess.run(
                [
                    "ruby",
                    "-rjson",
                    "-e",
                    (
                        'g = JSON.parse(File.read(ARGV[0])); count = 0; '
                        'walk = ->(n) { if n.is_a?(Array); n.each(&walk); '
                        'elsif n.is_a?(Hash); %w[match begin end].each { |k| if n[k].is_a?(String); Regexp.new(n[k]); count += 1; end }; '
                        'n.each { |k, v| walk.call(v) unless %w[match begin end].include?(k) }; end }; '
                        'walk.call(g); '
                        'fn_re = Regexp.new(g["repository"]["functions"]["patterns"][0]["match"]); '
                        'evil = "foo" + (" " * 40000) + "bar"; '
                        't0 = Process.clock_gettime(Process::CLOCK_MONOTONIC); '
                        'raise "unexpected match" if fn_re.match?(evil); '
                        'ms = (Process.clock_gettime(Process::CLOCK_MONOTONIC) - t0) * 1000.0; '
                        'raise "Oniguruma ReDoS: #{ms.round(1)}ms" if ms >= 50.0; '
                        'puts "#{count},#{ms.round(2)}"'
                    ),
                    str(VSCODE / "syntaxes" / "thea.tmLanguage.json"),
                ],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(
                ruby_check.returncode,
                0,
                f"Ruby Oniguruma grammar check failed:\nstdout={ruby_check.stdout}\nstderr={ruby_check.stderr}",
            )
            count_s, ms_s = ruby_check.stdout.strip().split(",")
            self.assertGreaterEqual(int(count_s), 25)
            self.assertLess(float(ms_s), 50.0)

    def test_02_node_extension_unit_tests(self):
        if not shutil.which("node"):
            self.skipTest("node not installed on this host")
        for script in ("visibility.js", "grammar_and_client.js"):
            p = VSCODE / "test" / script
            r = subprocess.run(["node", str(p)], capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, f"{script} failed:\nstdout={r.stdout}\nstderr={r.stderr}")

    def test_03_gitattributes_and_linguist_kit(self):
        ga = (ROOT / ".gitattributes").read_text(encoding="utf-8")
        for required in (
            "*.th linguist-detectable=true",
            "*.thea linguist-detectable=true",
            "archive/** linguist-vendored",
            "build/** linguist-generated=true",
            "*.ll linguist-generated=true",
            "*.tbc linguist-generated=true",
            "*.o linguist-generated=true",
            "*.obj linguist-generated=true",
        ):
            self.assertIn(required, ga, f"Missing .gitattributes rule: {required}")

        snippet = (LINGUIST / "languages.yml.snippet").read_text(encoding="utf-8")
        for expected in (
            "Thea:",
            "type: programming",
            'color: "#E5B53B"',
            '- ".th"',
            '- ".thea"',
            "- thea",
            "tm_scope: source.thea",
            "ace_mode: python",
            "codemirror_mode: python",
            "codemirror_mime_type: text/x-python",
        ):
            self.assertIn(expected, snippet, f"Missing languages.yml.snippet line: {expected}")

        if shutil.which("ruby"):
            yaml_check = subprocess.run(
                [
                    "ruby",
                    "-ryaml",
                    "-rjson",
                    "-e",
                    'd = YAML.safe_load(File.read(ARGV[0])); puts JSON.generate(d)',
                    str(LINGUIST / "languages.yml.snippet"),
                ],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(yaml_check.returncode, 0, f"Invalid YAML in languages.yml.snippet: {yaml_check.stderr}")
            parsed_yml = json.loads(yaml_check.stdout)
            self.assertEqual(parsed_yml["Thea"]["tm_scope"], "source.thea")
            self.assertEqual(parsed_yml["Thea"]["extensions"], [".th", ".thea"])

        guide = (LINGUIST / "SUBMIT_TO_GITHUB_LINGUIST.md").read_text(encoding="utf-8")
        self.assertIn("bundle exec rake samples", guide)
        self.assertIn("200", guide)
        self.assertIn("vendor/grammars", guide)

    def test_04_linguist_samples_pass_thea_compiler_check(self):
        expected_samples = {
            "classes_and_traits.th",
            "pattern_matching.th",
            "metal_compute.th",
            "cuda_compute.th",
        }
        actual_samples = {p.name for p in SAMPLES_DIR.glob("*.th")}
        self.assertEqual(actual_samples, expected_samples)

        compiler = resolve_compiler()
        self.assertTrue(compiler.is_file(), f"thea-compiler not found at {compiler}")

        for name in sorted(expected_samples):
            sample = SAMPLES_DIR / name
            r = subprocess.run(
                [str(compiler), "check", str(sample), "", str(LIBRARY)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(
                r.returncode,
                0,
                f"thea-compiler check failed on {name}:\nstdout={r.stdout}\nstderr={r.stderr}",
            )

        # Verify metal_compute.th uses real Apple Silicon MSL TheaMetalParams (float, never double!)
        metal_src = (SAMPLES_DIR / "metal_compute.th").read_text(encoding="utf-8")
        self.assertIn("struct TheaMetalParams { long ints[32]; float floats[32]; ulong int_count; ulong float_count; ulong buf_lens[16]; };", metal_src)
        self.assertNotIn("double floats", metal_src)

        # Verify both GPU samples are clean under tools/thea_agent_mcp.py gpu-check if supported on host OS
        mcp_tool = ROOT / "tools" / "thea_agent_mcp.py"
        if sys.platform in ("darwin", "win32") and mcp_tool.is_file() and "gpu-check" in mcp_tool.read_text(encoding="utf-8"):
            for gpu_name in ("metal_compute.th", "cuda_compute.th"):
                r = subprocess.run(
                    [sys.executable, "-B", str(mcp_tool), "gpu-check", "--path", str(SAMPLES_DIR / gpu_name), "--no-compiler-check"],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(r.returncode, 0, f"gpu-check failed on {gpu_name}: {r.stdout} {r.stderr}")
                payload = json.loads(r.stdout)
                self.assertTrue(payload.get("gpu_clean"), f"Expected clean GPU sample {gpu_name}: {payload}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
