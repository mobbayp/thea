#!/usr/bin/env python3
"""MCP diagnostics, source edits, symbol lookup and backend comparisons.

The caller supplies the isolated runner for both direct execution and JIT fallback.
"""

from __future__ import annotations

import ast
from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import re
import time
from typing import Any

if __package__:
    from .library_layout import FACADES, SHIPPED_STEMS, moved_stem
else:
    from library_layout import FACADES, SHIPPED_STEMS, moved_stem

CLOCK = time.perf_counter

# Direct execution and JIT fallback

DIRECT_X64_TIMING_RE = re.compile(
    rb"\[thea-direct-x64\] mode=jit ir=(?P<ir>\d+(?:\.\d+)?)ms [^\n]*?"
    rb"backend_total=(?P<backend>\d+(?:\.\d+)?)ms exec=(?P<exec>\d+(?:\.\d+)?)ms "
    rb"total=(?P<total>\d+(?:\.\d+)?)ms[^\n]*\r?\n?\Z"
)

DIRECT_A64_TIMING_RE = re.compile(
    rb'(\{"read_ns":\d+,"parse_ns":\d+,"emit_ns":\d+,"publish_ns":\d+,'
    rb'"ready_ns":\d+,"entry_ns":\d+,"exec_ns":\d+,"total_ns":\d+,[^\n]*\})\r?\n?\Z'
)


def _ms(start: float) -> float:
    return round((CLOCK() - start) * 1000.0, 3)


def direct_binary_paths(mcp: Any) -> tuple[Path, Path | None]:
    if mcp.IS_WIN:
        return mcp.BUILD / "thea-direct-x64.exe", None
    return mcp.BUILD / "thea-direct-a64", mcp.BUILD / "libthea_runtime_mac.dylib"


def _is_direct_a64_lowering_failure(ir_path: Path, rc: int, out: bytes, err: bytes) -> str | None:
    if rc == 0 or out:
        return None
    ir_prefix = str(ir_path).encode("utf-8", errors="replace") + b":"
    if err.startswith(ir_prefix) or err.startswith(b"thea-direct-a64:"):
        first = err.splitlines()[0].decode("utf-8", errors="replace").strip()
        return first[:240]
    return None


def _is_direct_x64_lowering_failure(rc: int, out: bytes, err: bytes) -> str | None:
    if rc == 0 or out:
        return None
    if err.startswith(b"thea-direct-x64:"):
        first = err.splitlines()[0].decode("utf-8", errors="replace").strip()
        return first[:240]
    return None


def run_direct_backend(mcp: Any, src: Path, timeout_ms: int) -> tuple[dict[str, Any] | None, str | None]:
    """Attempt zero-LLVM direct-IR execution under `mcp.execute()` isolation.

    Returns `(result_dict, None)` on completion (including user compile/runtime errors),
    or `(None, fallback_reason)` ONLY when the direct backend binary is unavailable or
    explicitly rejects an unsupported LLVM IR / lowering construct.
    """
    direct_bin, runtime_lib = direct_binary_paths(mcp)
    if not direct_bin.is_file():
        return None, f"{direct_bin.name} not found"
    if runtime_lib is not None and not runtime_lib.is_file():
        return None, f"{runtime_lib.name} not found"

    total_start = CLOCK()
    with mcp.job() as cwd:
        if mcp.IS_WIN:
            argv = [
                direct_bin, "--jit", src, "--timing",
                "--compiler", mcp.COMPILER, "--library", mcp.LIBRARY,
            ]
            rc, out, err, wall, failure = mcp.execute(argv, cwd, timeout_ms)
            if failure:
                return mcp.run_result(rc, out, err, wall, failure), None
            fb = _is_direct_x64_lowering_failure(rc, out, err)
            if fb is not None:
                return None, fb
            compile_ms = run_ms = None
            m = DIRECT_X64_TIMING_RE.search(err)
            if m:
                compile_ms = round(float(m["ir"]) + float(m["backend"]), 3)
                run_ms = round(float(m["exec"]), 3)
                err = err[:m.start()]
            return mcp.run_result(rc, out, err, wall, failure, compile_ms=compile_ms, run_ms=run_ms), None

        # macOS arm64: Step 1 emit textual IR via thea-compiler, Step 2 run thea-direct-a64 --jit
        ir_path = Path(cwd) / "program.ll"
        emit_cmd = [mcp.COMPILER, "llvm", src, ir_path, mcp.LIBRARY, mcp.TARGET, "none", "none"]
        rc1, out1, err1, w1, fail1 = mcp.execute(emit_cmd, cwd, timeout_ms)
        if fail1 or rc1 != 0:
            # User Thea syntax/type error or compiler timeout: do NOT mask with fallback.
            return mcp.run_result(rc1, out1, err1, _ms(total_start), fail1), None

        rem_ms = max(1, int(timeout_ms - (CLOCK() - total_start) * 1000.0))
        direct_cmd = [direct_bin, "--time", "--runtime", runtime_lib, "--jit", ir_path]
        rc2, out2, err2, _, fail2 = mcp.execute(direct_cmd, cwd, rem_ms)
        if fail2:
            return mcp.run_result(rc2, out2, err2, _ms(total_start), fail2), None
        fb = _is_direct_a64_lowering_failure(ir_path, rc2, out2, err2)
        if fb is not None:
            return None, fb

        compile_ms = run_ms = None
        m = DIRECT_A64_TIMING_RE.search(err2)
        if m:
            with suppress(ValueError, KeyError):
                stats = json.loads(m.group(1).decode("utf-8"))
                compile_ms = round(w1 + stats["ready_ns"] / 1_000_000.0, 3)
                run_ms = round(stats["exec_ns"] / 1_000_000.0, 3)
                err2 = err2[:m.start()]
        return mcp.run_result(rc2, out2, err2, _ms(total_start), fail2, compile_ms=compile_ms, run_ms=run_ms), None


def run_with_backend(
    mcp: Any,
    *,
    path: str = "",
    code: str = "",
    backend: str = "auto",
    mode: str = "dev",
    timeout_ms: int = 5000,
) -> dict[str, Any]:
    if bool(path) == bool(code):
        raise mcp.ToolError("Provide exactly one of path or code")
    if backend not in ("auto", "direct", "fast-jit", "aot"):
        raise mcp.ToolError("Expected backend in auto, direct, fast-jit, aot")
    if mode not in ("dev", "O3"):
        raise mcp.ToolError("Expected mode dev or O3")
    if type(timeout_ms) is not int or not 1 <= timeout_ms <= 120000:
        raise mcp.ToolError("Expected timeout_ms in 1..120000")

    def _run_src(src: Path) -> dict[str, Any]:
        direct_bin, _ = direct_binary_paths(mcp)
        chosen = backend
        if chosen == "auto":
            chosen = "direct" if (mode == "dev" and direct_bin.is_file()) else "fast-jit"

        if chosen == "direct":
            res, fb_reason = run_direct_backend(mcp, src, timeout_ms)
            if res is not None:
                res["backend_requested"] = backend
                res["backend_used"] = "direct"
                res["fallback"] = False
                return res
            # Transparent fallback to LLVM OrcLLJIT fast-jit
            res = mcp.jit(src, mode, timeout_ms)
            res["backend_requested"] = backend
            res["backend_used"] = "fast-jit"
            res["fallback"] = True
            res["fallback_reason"] = fb_reason or "direct backend unavailable"
            return res

        if chosen == "fast-jit":
            res = mcp.jit(src, mode, timeout_ms)
            res["backend_requested"] = backend
            res["backend_used"] = "fast-jit"
            res["fallback"] = False
            return res

        res = mcp.aot(src, timeout_ms=timeout_ms)
        res["backend_requested"] = backend
        res["backend_used"] = "aot"
        res["fallback"] = False
        return res

    if path:
        return _run_src(mcp.source_path(path))
    with mcp.job() as scratch_dir:
        scratch_src = Path(scratch_dir) / "snippet.th"
        scratch_src.write_bytes(code.encode("utf-8"))
        return _run_src(scratch_src)


# Edit distance and lexical helpers

def levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    la, lb = len(a), len(b)
    if la == 0:
        return lb
    if lb == 0:
        return la
    prev = list(range(lb + 1))
    for i, ca in enumerate(a, 1):
        curr = [i] + [0] * lb
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            curr[j] = min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost)
        prev = curr
    return prev[lb]


def strip_comment_and_strings(line: str) -> str:
    """Return `line` with `//` comments removed and string contents blanked out (preserving offsets)."""
    out: list[str] = []
    i = 0
    n = len(line)
    in_str = False
    while i < n:
        ch = line[i]
        if in_str:
            if ch == "\\" and i + 1 < n:
                out.append("  ")
                i += 2
                continue
            if ch == '"':
                in_str = False
                out.append('"')
            else:
                out.append(" ")
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append('"')
            i += 1
            continue
        if ch == "/" and i + 1 < n and line[i + 1] == "/":
            break
        out.append(ch)
        i += 1
    return "".join(out)


def strip_line_comment(line: str) -> str:
    """Return `line` with trailing `//` comment stripped while respecting string literals."""
    i = 0
    n = len(line)
    in_str = False
    while i < n:
        ch = line[i]
        if in_str:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            i += 1
            continue
        if ch == "/" and i + 1 < n and line[i + 1] == "/":
            return line[:i]
        i += 1
    return line


THEA_STDLIB_MODULES = FACADES.union(SHIPPED_STEMS)

THEA_OPTION_RESULT_EXPORTS = {
    "Ok": "from option import Result, Ok, Err",
    "Err": "from option import Result, Ok, Err",
    "Result": "from option import Result, Ok, Err",
    "Some": "from option import Optional, Some, None",
    "None": "from option import Optional, Some, None",
    "Optional": "from option import Optional, Some, None",
}

THEA_IDENT_SYNONYMS = {
    "True": ("true", "Thea booleans are lowercase 'true' and 'false'."),
    "False": ("false", "Thea booleans are lowercase 'true' and 'false'."),
    "println": ("print", "Thea uses 'print(...)' (which already appends a newline)."),
    "printf": ("print", "Thea uses 'print(...)' for stdout output."),
    "puts": ("print", "Thea uses 'print(...)' for stdout output."),
    "length": ("len", "Thea uses 'len(x)' for sequence and string lengths."),
    "size": ("len", "Thea uses 'len(x)' for sequence and string lengths."),
    "panic": ("abort", "Thea uses 'abort(message)' to terminate with an error message."),
    "exit": ("abort", "Thea uses 'abort(message)' (or 'os.exit(code)' after 'import os')."),
}

THEA_TYPE_SYNONYMS = {
    "F64": ("Float", "64-bit IEEE-754 floating point in Thea is 'Float' (not 'F64')."),
    "f64": ("Float", "64-bit IEEE-754 floating point in Thea is 'Float' (not 'f64')."),
    "double": ("Float", "64-bit IEEE-754 floating point in Thea is 'Float' (not 'double')."),
    "float": ("Float", "Floating point in Thea is 'Float' (64-bit) or 'F32' (32-bit)."),
    "f32": ("F32", "32-bit IEEE-754 floating point in Thea is 'F32'."),
    "i64": ("Int", "Signed 64-bit integer in Thea is 'Int' (or 'I64')."),
    "int": ("Int", "Signed 64-bit integer in Thea is 'Int'."),
    "int64": ("Int", "Signed 64-bit integer in Thea is 'Int'."),
    "i32": ("I32", "Signed 32-bit integer in Thea is 'I32'."),
    "int32": ("I32", "Signed 32-bit integer in Thea is 'I32'."),
    "u64": ("U64", "Unsigned 64-bit integer in Thea is 'U64'."),
    "uint64": ("U64", "Unsigned 64-bit integer in Thea is 'U64'."),
    "u32": ("U32", "Unsigned 32-bit integer in Thea is 'U32'."),
    "uint32": ("U32", "Unsigned 32-bit integer in Thea is 'U32'."),
    "bool": ("Bool", "Boolean type in Thea is 'Bool'."),
    "boolean": ("Bool", "Boolean type in Thea is 'Bool'."),
    "str": ("String", "String type in Thea is 'String'."),
    "string": ("String", "String type in Thea is 'String'."),
    "void": ("Unit", "The unit/void return type in Thea is 'Unit'."),
    "Vec": ("List", "Dynamic heap sequence type in Thea is 'List[T]' (or packed 'Array[T]')."),
    "Option": ("Optional", "Optional type in Thea is 'Optional[T]' (via 'from option import Optional, Some, None')."),
}

_MSL_TYPE_BYTES = {
    "bool": 1, "char": 1, "uchar": 1, "int8_t": 1, "uint8_t": 1,
    "char2": 2, "uchar2": 2, "char3": 4, "uchar3": 4, "char4": 4, "uchar4": 4,
    "short": 2, "ushort": 2, "int16_t": 2, "uint16_t": 2, "half": 2, "bfloat": 2, "bfloat16_t": 2,
    "short2": 4, "ushort2": 4, "half2": 4, "bfloat2": 4,
    "short3": 8, "ushort3": 8, "half3": 8, "short4": 8, "ushort4": 8, "half4": 8, "bfloat4": 8,
    "int": 4, "uint": 4, "int32_t": 4, "uint32_t": 4, "float": 4,
    "atomic_int": 4, "atomic_uint": 4, "atomic_float": 4,
    "int2": 8, "uint2": 8, "float2": 8,
    "int3": 16, "uint3": 16, "float3": 16, "packed_float3": 12, "packed_int3": 12, "packed_uint3": 12,
    "int4": 16, "uint4": 16, "float4": 16,
    "long": 8, "ulong": 8, "int64_t": 8, "uint64_t": 8, "double": 8,
    "atomic_long": 8, "atomic_ulong": 8,
    "long2": 16, "ulong2": 16, "double2": 16,
    "long4": 32, "ulong4": 32, "double4": 32,
}

_THREADGROUP_SRAM_LIMIT_BYTES = 16384  # 16 KiB Apple Silicon occupancy guideline

_VARIADIC_GPU_LAUNCH_RE = re.compile(
    r"\b(metal|cuda)\.(launch_1d|launch_1d_msl|launch_1d_async|launch_1d_stream|"
    r"launch_2d|launch_groups|launch_on_stream|launch_with_floats|launch|submit|"
    r"dispatch|dispatch_1d|dispatch_groups)\s*\("
)
_BARE_GPU_LAUNCH_RE = re.compile(
    r"(?<![.\w])(launch_1d|launch_1d_msl|launch_1d_async|launch_1d_stream|"
    r"launch_2d|launch_groups|launch_on_stream|launch_with_floats|dispatch_1d|dispatch_groups)\s*\("
)
_MSL_DEFINE_RE = re.compile(r"#define[ \t]+([A-Za-z_]\w*)[ \t]+([A-Za-z0-9_+\-*/()<>| \t]+)")
_MSL_CONST_RE = re.compile(
    r"\b(?:constexpr|const|constant)[ \t]+(?:unsigned[ \t]+)?(?:int|uint|size_t|long|ulong)"
    r"[ \t]+([A-Za-z_]\w*)[ \t]*=[ \t]*([A-Za-z0-9_+\-*/()<>| \t]+)"
)
_MSL_KERNEL_RE = re.compile(r"\bkernel\s+void\s+([A-Za-z_]\w*)\s*\(")
_MSL_TG_ARRAY_RE = re.compile(
    r"\bthreadgroup\s+(?:const\s+)?([A-Za-z_]\w*)\s+([A-Za-z_]\w*)((?:\s*\[[^\]]+\])+)"
)
_MSL_MEM_NONE_RE = re.compile(r"\bmem_flags::mem_none\b")
_MSL_BARRIER_MEM_NONE_RE = re.compile(r"\bthreadgroup_barrier\s*\([^)]*\b(mem_none)\b")
_POSTFIX_QMARK_RE = re.compile(r"[\w\)\]]\s*(\?)(?!\?)")

THEA_BUILTINS = (
    "print", "len", "abort", "head", "tail", "byte_at", "number_text", "float_text",
    "array_filled", "array_write", "list_reverse", "list_compact", "write_file", "read_file",
    "sqrt", "sin", "cos", "exp", "ln", "pow", "hypot", "atan2", "f32_bits", "from_f32_bits",
    "f64_bits", "from_f64_bits", "unit", "true", "false",
)

THEA_BUILTIN_TYPES = (
    "Int", "Float", "Bool", "String", "Unit", "F32", "I8", "I16", "I32", "I64",
    "U8", "U16", "U32", "U64", "List", "Array", "Optional", "Result",
)


# Module symbols

_DECORATOR_RE = re.compile(r"^@([A-Za-z_]\w*)(?:\([^)]*\))?$")
_CLASS_RE = re.compile(
    r"^(?:(public|private)\s+)?(?:(opaque)\s+)?(?:(layout)\s+)?class\s+([A-Za-z_]\w*(?:\[[^\]]+\])?)\b"
)
_ENUM_OR_TYPE_RE = re.compile(
    r"^(?:(public|private)\s+)?(?:(opaque)\s+)?(enum|type)\s+([A-Za-z_]\w*(?:\[[^\]]+\])?)(?:\s*=\s*(.+))?$"
)
_TRAIT_RE = re.compile(
    r"^(?:(public|private)\s+)?trait\s+([A-Za-z_]\w*(?:\[[^\]]+\])?)\b"
)
_IMPL_RE = re.compile(
    r"^impl(?:\[[^\]]+\])?\s+([A-Za-z_][\w.\[\],\s]*?)\s+for\s+([A-Za-z_][\w.\[\],\s]*?)\s*$"
)
_EXTERN_RE = re.compile(
    r'^(?:(public|private)\s+)?extern\s+"([^"]+)"\s+(?:fn\s+)?(.+)$'
)
_FIELD_RE = re.compile(
    r"^(?:(public|private)\s+)?(?:(mut)\s+)?([A-Za-z_]\w*)\s*:\s*(.+)$"
)
_CONST_RE = re.compile(
    r"^(?:(public|private)\s+)?(?:(mut)\s+)?([A-Za-z_]\w*)(?:\s*:\s*([^=]+?))?\s*=(?!=)\s*(.+)$"
)
_VARIANT_RE = re.compile(r"^([A-Z]\w*)(?:\((.*)\))?$")
_CONTROL_KW = frozenset({
    "if", "elif", "else", "while", "for", "match", "return", "defer",
    "unsafe", "import", "from", "export", "public", "private", "class",
    "layout", "opaque", "type", "enum", "trait", "impl", "extern", "mut",
})


def _find_matching(s: str, open_idx: int, open_ch: str, close_ch: str) -> int:
    """Find matching closing delimiter starting at `open_idx`, skipping quoted strings."""
    depth = 0
    in_str = False
    i = open_idx
    n = len(s)
    while i < n:
        ch = s[i]
        if in_str:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
        elif ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _find_top_level_eq(s: str) -> int:
    """Find first `=` (not `==`, `!=`, `<=`, `>=`, `=>`) outside parens/brackets/strings."""
    p_depth = b_depth = 0
    in_str = False
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if in_str:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
        elif ch == "(":
            p_depth += 1
        elif ch == ")":
            p_depth = max(0, p_depth - 1)
        elif ch == "[":
            b_depth += 1
        elif ch == "]":
            b_depth = max(0, b_depth - 1)
        elif ch == "=" and p_depth == 0 and b_depth == 0:
            prev = s[i - 1] if i > 0 else ""
            nxt = s[i + 1] if i + 1 < n else ""
            if prev not in ("=", "!", "<", ">") and nxt not in ("=", ">"):
                return i
        i += 1
    return -1


def _parse_fn_header(s: str) -> dict[str, Any] | None:
    """Balanced lexical parser for Thea function / method headers (zero greedy-regex fragility)."""
    rest = s
    vis = None
    m = re.match(r"^(public|private)\s+", rest)
    if m:
        vis = m.group(1)
        rest = rest[m.end():]
    quals: list[str] = []
    while True:
        qm = re.match(r"^(async|no_alloc|inline)\s+", rest)
        if not qm:
            break
        quals.append(qm.group(1))
        rest = rest[qm.end():]
    if rest.startswith("fn "):
        rest = rest[3:].lstrip()
    nm = re.match(r"^([A-Za-z_]\w*)", rest)
    if not nm:
        return None
    name = nm.group(1)
    if name in _CONTROL_KW:
        return None
    idx = nm.end()
    tparams = ""
    if idx < len(rest) and rest[idx] == "[":
        close_b = _find_matching(rest, idx, "[", "]")
        if close_b < 0:
            return None
        tparams = rest[idx:close_b + 1]
        idx = close_b + 1
    while idx < len(rest) and rest[idx] in " \t":
        idx += 1
    if idx >= len(rest) or rest[idx] != "(":
        return None
    close_p = _find_matching(rest, idx, "(", ")")
    if close_p < 0:
        return None
    params = rest[idx + 1:close_p].strip()
    after = rest[close_p + 1:].strip()
    ret = ""
    has_body_eq = False
    if after.startswith("->"):
        after_arrow = after[2:].strip()
        eq_idx = _find_top_level_eq(after_arrow)
        if eq_idx >= 0:
            ret = after_arrow[:eq_idx].strip()
            has_body_eq = True
        else:
            ret = after_arrow
    elif after.startswith("="):
        if not after.startswith("==") and not after.startswith("=>"):
            has_body_eq = True
    elif after:
        # Trailing tokens after `)` that aren't `->` or `=` (e.g. `foo(x) + bar(y)`) -> expression, not def!
        return None
    return {
        "vis": vis,
        "qual": " ".join(quals),
        "name": name,
        "tparams": tparams,
        "params": params,
        "ret": ret,
        "has_body_eq": has_body_eq,
    }


def resolve_symbol_target(mcp: Any, target: str) -> tuple[Path, str]:
    """Resolve either a workspace `.th`/`.thea` path OR a stdlib module name (e.g. `linalg`, `cuda_nn`)."""
    raw = target.strip()
    if not raw or "\0" in raw:
        raise mcp.ToolError("Invalid module or file target")

    # 1. If it looks like an existing file path (or ends with .th/.thea), try workspace path first.
    p = Path(raw)
    if p.suffix in (".th", ".thea"):
        candidates = [p] if p.is_absolute() else [mcp.THEA / p, mcp.BASE / p]
        for cand in candidates:
            if cand.exists():
                resolved = mcp.source_path(str(cand))
                try:
                    label = resolved.relative_to(mcp.THEA).as_posix()
                except ValueError:
                    label = resolved.name
                return resolved, label
        # Also accept paths relative to the installed library.
        if not p.is_absolute():
            rel_str = raw.removeprefix("library/").removeprefix("library\\")
            lib_cand = (mcp.LIBRARY / rel_str).resolve()
            if lib_cand.is_relative_to(mcp.LIBRARY.resolve()) and lib_cand.is_file():
                return mcp.source_path(str(lib_cand)), lib_cand.relative_to(mcp.THEA).as_posix()
        raise mcp.ToolError("Module file not found", target=target)

    # 2. Stdlib dotted/slashed module name (strictly alphanumeric/underscore/dot/slash, zero traversal)
    if ".." in raw or raw.startswith(("/", "\\")) or ":" in raw:
        raise mcp.ToolError("Invalid module name", target=target)
    norm = raw.removeprefix("thea.stdlib.").removeprefix("stdlib.")
    norm = norm.removeprefix("library.").removeprefix("library/").removeprefix("library\\")
    parts = [seg for seg in re.split(r"[./\\]+", norm) if seg]
    if not parts or not all(re.fullmatch(r"[A-Za-z_]\w*", seg) for seg in parts):
        raise mcp.ToolError("Invalid module name", target=target)

    lib_root = mcp.LIBRARY.resolve()
    candidates = [
        lib_root.joinpath(*parts[:-1], parts[-1] + ".th"),
        lib_root.joinpath(*parts, parts[-1] + ".th"),
        lib_root.joinpath(*parts, "mod.th"),
    ]
    if moved := moved_stem(".".join(parts)):
        candidates.append(lib_root.joinpath(*moved).with_suffix(".th"))
    for cand in candidates:
        resolved = cand.resolve()
        if resolved.is_relative_to(lib_root) and resolved.is_file():
            return mcp.source_path(str(resolved)), ".".join(parts)
    raise mcp.ToolError("Unknown stdlib module", target=target)


def scan_thea_symbols(path: Path, module_label: str, *, include_private: bool = False) -> dict[str, Any]:
    """Fast lexical/indentation block scanner extracting all public (or all) API symbols."""
    start = CLOCK()
    text = path.read_text(encoding="utf-8", errors="replace")
    raw_lines = text.splitlines()

    imports: list[str] = []
    functions: list[dict[str, Any]] = []
    kernels: list[dict[str, Any]] = []
    classes: list[dict[str, Any]] = []
    enums: list[dict[str, Any]] = []
    traits: list[dict[str, Any]] = []
    impls: list[dict[str, Any]] = []
    externs: list[dict[str, Any]] = []
    constants: list[dict[str, Any]] = []

    section_vis = "public"
    pending_docs: list[str] = []
    pending_decs: list[str] = []

    # Active indented block container (class / enum / type / trait / impl)
    active_kind: str | None = None
    active_obj: dict[str, Any] | None = None
    active_indent: int = 0
    block_docs: list[str] = []
    block_decs: list[str] = []

    def take_doc(buf: list[str]) -> str:
        if not buf:
            return ""
        joined = " ".join(s.strip() for s in buf if s.strip())
        buf.clear()
        return joined[:200]

    def take_decs(buf: list[str]) -> list[str]:
        res = list(buf)
        buf.clear()
        return res

    for lineno, raw_line in enumerate(raw_lines, 1):
        stripped_full = raw_line.strip()
        indent = len(raw_line) - len(raw_line.lstrip(" "))

        # Blank line resets detached top-level doc comments (but not decorators)
        if not stripped_full:
            if indent == 0:
                pending_docs.clear()
            else:
                block_docs.clear()
            continue

        # Pure comment line -> collect as doc comment
        if stripped_full.startswith("//"):
            comment_body = stripped_full[2:].strip()
            if comment_body and not set(comment_body) <= {"=", "-", "*"}:
                if indent == 0:
                    pending_docs.append(comment_body)
                    if len(pending_docs) > 3:
                        pending_docs = pending_docs[-3:]
                elif active_obj is not None and indent <= active_indent + 2:
                    block_docs.append(comment_body)
                    if len(block_docs) > 2:
                        block_docs = block_docs[-2:]
            continue

        code_part = strip_line_comment(raw_line).rstrip()
        code_stripped = code_part.strip()
        if not code_stripped:
            continue

        # Leaving active class/enum/trait/impl block when indent drops back to 0
        if indent == 0 and active_obj is not None:
            active_kind = None
            active_obj = None
            block_docs.clear()
            block_decs.clear()

        # Inside a class / enum / type / trait / impl body
        if active_obj is not None and indent > active_indent:
            # Only direct members (typically indent == 2; skip nested method bodies at indent >= 4)
            member_indent = active_obj.get("_member_indent")
            if member_indent is None:
                member_indent = indent
                active_obj["_member_indent"] = member_indent
            if indent > member_indent:
                continue

            dec_m = _DECORATOR_RE.match(code_stripped)
            if dec_m:
                block_decs.append(code_stripped)
                continue

            if active_kind in ("enum", "type"):
                vm = _VARIANT_RE.match(code_stripped)
                if vm:
                    v_sig = vm.group(1) if vm.group(2) is None else f"{vm.group(1)}({vm.group(2).strip()})"
                    active_obj["variants"].append({"line": lineno, "name": vm.group(1), "signature": v_sig})
                block_docs.clear()
                block_decs.clear()
                continue

            # Method or field inside class / trait / impl
            if active_kind in ("class", "trait", "impl"):
                fh = _parse_fn_header(code_stripped)
                if fh is not None:
                    m_vis = fh["vis"] or ("private" if active_obj.get("visibility") == "private" else "public")
                    m_qual = (fh["qual"] + " ") if fh["qual"] else ""
                    sig = f"{m_qual}{fh['name']}{fh['tparams']}({fh['params']})" + (f" -> {fh['ret']}" if fh["ret"] else "")
                    decs = take_decs(block_decs)
                    doc = take_doc(block_docs)
                    if include_private or m_vis == "public" or active_kind == "impl":
                        entry: dict[str, Any] = {"line": lineno, "name": fh["name"], "signature": sig, "visibility": m_vis}
                        if decs:
                            entry["decorators"] = decs
                        if doc:
                            entry["doc"] = doc
                        active_obj["methods"].append(entry)
                    continue

                if active_kind == "class":
                    fld = _FIELD_RE.match(code_stripped)
                    if fld and fld.group(3) not in _CONTROL_KW:
                        f_vis = fld.group(1) or ("private" if active_obj.get("opaque") else "public")
                        f_name = fld.group(3)
                        f_type = fld.group(4).strip()
                        take_decs(block_decs)
                        take_doc(block_docs)
                        if include_private or f_vis == "public":
                            active_obj["fields"].append({
                                "line": lineno, "name": f_name, "type": f_type, "visibility": f_vis,
                            })
                        continue
            block_docs.clear()
            block_decs.clear()
            continue

        # Skip indented lines belonging to top-level function bodies
        if indent > 0:
            continue

        # --- Top-level (indent == 0) declarations ---

        # Visibility sections
        if code_stripped == "public":
            section_vis = "public"
            pending_docs.clear()
            pending_decs.clear()
            continue
        if code_stripped == "private":
            section_vis = "private"
            pending_docs.clear()
            pending_decs.clear()
            continue

        # Imports
        if re.match(r"^(?:public\s+)?(?:import|from)\s+", code_stripped):
            imports.append(code_stripped)
            pending_docs.clear()
            pending_decs.clear()
            continue

        # Decorators (`@inline`, `@cuda`, `@metal`, `@noinline`, `@cold`, ...)
        # Supports both standalone `@cuda` line and inline `@cuda foo(...)` prefix!
        if _DECORATOR_RE.match(code_stripped):
            pending_decs.append(code_stripped)
            continue
        while code_stripped.startswith("@"):
            dm = re.match(r"^(@[A-Za-z_]\w*(?:\([^)]*\))?)\s+(.+)$", code_stripped)
            if not dm:
                break
            pending_decs.append(dm.group(1))
            code_stripped = dm.group(2).strip()

        # Extern declarations (`extern "C" ...` or `public extern "C" ...`)
        em = _EXTERN_RE.match(code_stripped)
        if em:
            vis = em.group(1) or section_vis
            abi = em.group(2)
            sig = em.group(3).strip()
            e_name = sig.split("(", 1)[0].strip()
            decs = take_decs(pending_decs)
            doc = take_doc(pending_docs)
            if include_private or vis == "public":
                entry = {"line": lineno, "abi": abi, "name": e_name, "signature": sig, "visibility": vis}
                if decs:
                    entry["decorators"] = decs
                if doc:
                    entry["doc"] = doc
                externs.append(entry)
            continue

        # Class / layout class / opaque class
        cm = _CLASS_RE.match(code_stripped)
        if cm:
            vis = cm.group(1) or section_vis
            is_opaque = bool(cm.group(2))
            is_layout = bool(cm.group(3))
            c_name = cm.group(4)
            kind = (
                "opaque layout class" if (is_opaque and is_layout)
                else "opaque class" if is_opaque
                else "layout class" if is_layout
                else "class"
            )
            decs = take_decs(pending_decs)
            doc = take_doc(pending_docs)
            cls_obj: dict[str, Any] = {
                "line": lineno, "kind": kind, "name": c_name, "visibility": vis,
                "fields": [], "methods": [],
            }
            if is_opaque:
                cls_obj["opaque"] = True
            if decs:
                cls_obj["decorators"] = decs
            if doc:
                cls_obj["doc"] = doc
            active_kind = "class"
            active_obj = cls_obj
            active_indent = 0
            if include_private or vis == "public":
                classes.append(cls_obj)
            continue

        # Enum / algebraic type / type alias
        tm = _ENUM_OR_TYPE_RE.match(code_stripped)
        if tm:
            vis = tm.group(1) or section_vis
            t_kw = tm.group(3)
            t_name = tm.group(4)
            t_alias = tm.group(5).strip() if tm.group(5) else ""
            decs = take_decs(pending_decs)
            doc = take_doc(pending_docs)
            enum_obj: dict[str, Any] = {
                "line": lineno, "kind": t_kw, "name": t_name, "visibility": vis, "variants": [],
            }
            if t_alias:
                enum_obj["alias"] = t_alias
            if decs:
                enum_obj["decorators"] = decs
            if doc:
                enum_obj["doc"] = doc
            if not t_alias:
                active_kind = t_kw
                active_obj = enum_obj
                active_indent = 0
            if include_private or vis == "public":
                enums.append(enum_obj)
            continue

        # Trait
        trm = _TRAIT_RE.match(code_stripped)
        if trm:
            vis = trm.group(1) or section_vis
            tr_name = trm.group(2)
            decs = take_decs(pending_decs)
            doc = take_doc(pending_docs)
            tr_obj: dict[str, Any] = {
                "line": lineno, "name": tr_name, "visibility": vis, "methods": [],
            }
            if decs:
                tr_obj["decorators"] = decs
            if doc:
                tr_obj["doc"] = doc
            active_kind = "trait"
            active_obj = tr_obj
            active_indent = 0
            if include_private or vis == "public":
                traits.append(tr_obj)
            continue

        # Impl block
        im = _IMPL_RE.match(code_stripped)
        if im:
            take_decs(pending_decs)
            take_doc(pending_docs)
            imp_obj: dict[str, Any] = {
                "line": lineno, "trait": im.group(1).strip(), "target": im.group(2).strip(), "methods": [],
            }
            active_kind = "impl"
            active_obj = imp_obj
            active_indent = 0
            impls.append(imp_obj)
            continue

        # Top-level function or GPU kernel (`@cuda` / `@metal`)
        fh = _parse_fn_header(code_stripped)
        if fh is not None:
            vis = fh["vis"] or section_vis
            qual = (fh["qual"] + " ") if fh["qual"] else ""
            # Distinguish function call `print(42)` from function definition `foo(x: Int) -> Int`
            is_def = (
                bool(fh["ret"])
                or fh["has_body_eq"]
                or ":" in fh["params"]
                or bool(fh["tparams"])
                or bool(qual)
                or bool(pending_decs)
                or (lineno < len(raw_lines) and raw_lines[lineno].startswith("  "))
            )
            if is_def:
                sig = f"{qual}{fh['name']}{fh['tparams']}({fh['params']})" + (f" -> {fh['ret']}" if fh["ret"] else "")
                decs = take_decs(pending_decs)
                doc = take_doc(pending_docs)
                kernel_kind = None
                for dec in decs:
                    if dec.startswith("@cuda"):
                        kernel_kind = "cuda"
                    elif dec.startswith("@metal"):
                        kernel_kind = "metal"
                    elif dec.startswith("@hip"):
                        kernel_kind = "hip"
                if include_private or vis == "public":
                    entry = {"line": lineno, "name": fh["name"], "signature": sig, "visibility": vis}
                    if decs:
                        entry["decorators"] = decs
                    if doc:
                        entry["doc"] = doc
                    if kernel_kind:
                        k_entry = dict(entry, kind=kernel_kind)
                        kernels.append(k_entry)
                    functions.append(entry)
                continue

        # Top-level constant / global binding
        gm = _CONST_RE.match(code_stripped)
        if gm and gm.group(3) not in _CONTROL_KW:
            vis = gm.group(1) or section_vis
            c_name = gm.group(3)
            c_type = gm.group(4).strip() if gm.group(4) else ""
            take_decs(pending_decs)
            doc = take_doc(pending_docs)
            if include_private or vis == "public":
                c_entry: dict[str, Any] = {"line": lineno, "name": c_name, "visibility": vis}
                if c_type:
                    c_entry["type"] = c_type
                if doc:
                    c_entry["doc"] = doc
                constants.append(c_entry)
            continue

        pending_docs.clear()
        pending_decs.clear()

    # Strip internal `_member_indent` helper key
    for group in (classes, enums, traits, impls):
        for item in group:
            item.pop("_member_indent", None)

    method_count = sum(len(c["methods"]) for c in classes)
    return {
        "module": module_label,
        "path": str(path),
        "include_private": include_private,
        "imports": imports,
        "functions": functions,
        "kernels": kernels,
        "classes": classes,
        "enums": enums,
        "traits": traits,
        "impls": impls,
        "externs": externs,
        "constants": constants,
        "counts": {
            "functions": len(functions),
            "kernels": len(kernels),
            "classes": len(classes),
            "methods": method_count,
            "enums": len(enums),
            "traits": len(traits),
            "impls": len(impls),
            "externs": len(externs),
            "constants": len(constants),
        },
        "wall_ms": _ms(start),
    }


def _collect_file_identifiers(lines: list[bytes]) -> list[str]:
    names: set[str] = set()
    for raw in lines:
        s = strip_comment_and_strings(raw.decode("utf-8", errors="replace"))
        for m in re.finditer(r"\b([A-Za-z_]\w*)\b", s):
            tok = m.group(1)
            if tok not in _CONTROL_KW and len(tok) >= 2:
                names.add(tok)
    return sorted(names)


# Diagnostics and verified fixes

def _verify_edit_on_copy(
    mcp: Any,
    src: Path,
    original: bytes,
    edit: tuple[int, int, int, bytes] | None,
    cwd: str,
) -> dict[str, Any] | None:
    if not edit:
        return None
    number, lo, hi, new = edit
    lines = original.split(b"\n")
    if not 1 <= number <= len(lines):
        return None
    row = lines[number - 1]
    if not 0 <= lo <= hi <= len(row):
        return None
    old = row[lo:hi]
    lines[number - 1] = row[:lo] + new + row[hi:]
    other = Path(cwd) / ("_dx_verify_" + src.name)
    other.write_bytes(b"\n".join(lines))
    try:
        remaining = mcp.frontend(other, cwd)
    except Exception:
        return None
    finally:
        with suppress(OSError):
            other.unlink()
    if remaining:
        return None
    return {
        "line": number,
        "col": lo + 1,
        "end_col": hi + 1,
        "old": old.decode("utf-8", errors="replace"),
        "new": new.decode("utf-8", errors="replace"),
        "verified": True,
        "sha256": hashlib.sha256(original).hexdigest(),
    }


def _find_immutable_binding_edit(var_name: str, err_line: int, lines: list[bytes]) -> tuple[int, int, int, bytes] | None:
    """Locate `var_name = ...` above `err_line` and propose inserting `mut `."""
    pat = re.compile(rf"^([ \t]*)({re.escape(var_name)})(?:\s*:\s*[^=]+)?\s*=(?!=)".encode("utf-8"))
    for idx in range(min(err_line - 1, len(lines)) - 1, -1, -1):
        row = lines[idx].rstrip(b"\r")
        m = pat.match(row)
        if m:
            pos = len(m.group(1))
            return idx + 1, pos, pos, b"mut "
    return None


def _find_fn_qualifier_edit(
    fn_name: str,
    lines: list[bytes],
    qualifier: bytes = b"no_alloc",
    *,
    remove: bool = True,
) -> tuple[int, int, int, bytes] | None:
    """Find function `fn_name` and propose removing or inserting `qualifier + ' '`."""
    q_esc = re.escape(qualifier)
    name_esc = re.escape(fn_name.encode("utf-8"))
    if remove:
        pat = re.compile(
            rb"^([ \t]*(?:(?:public|private|export|inline|async|no_alloc|no_block)\s+)*?)"
            + b"(" + q_esc + rb" +)"
            + rb"(?:(?:inline|async|no_alloc|no_block)\s+)*"
            + name_esc + rb"\s*(?:\[[^\]]+\])?\s*\("
        )
        for idx, raw_row in enumerate(lines):
            row = raw_row.rstrip(b"\r")
            m = pat.match(row)
            if m:
                return idx + 1, m.start(2), m.end(2), b""
        return None
    # Insert `qualifier + ' '` immediately before `fn_name` (if not already present)
    pat_add = re.compile(
        rb"^([ \t]*(?:(?:public|private|inline)\s+)*)(" + name_esc + rb")\s*(?:\[[^\]]+\])?\s*\("
    )
    for idx, raw_row in enumerate(lines):
        row = raw_row.rstrip(b"\r")
        if qualifier + b" " in row:
            continue
        m = pat_add.match(row)
        if m:
            pos = m.start(2)
            return idx + 1, pos, pos, qualifier + b" "
    return None


def _find_enclosing_fn_line(err_line: int, lines: list[bytes]) -> tuple[int, str] | None:
    """Walk upward from `err_line` to find the enclosing top-level or method header."""
    if not 1 <= err_line <= len(lines):
        return None
    cur_raw = lines[err_line - 1].decode("utf-8", errors="replace")
    cur_indent = len(cur_raw) - len(cur_raw.lstrip(" "))
    for idx in range(err_line - 2, -1, -1):
        raw = lines[idx].decode("utf-8", errors="replace")
        stripped = strip_line_comment(raw).strip()
        if not stripped:
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent < cur_indent or indent == 0:
            fh = _parse_fn_header(stripped)
            if fh is not None:
                return idx + 1, fh["name"]
            if indent == 0:
                return None
    return None


def _has_import_for(lines: list[bytes], module: str) -> bool:
    pat = re.compile(rf"^(?:public\s+)?(?:import\s+{re.escape(module)}\b|from\s+{re.escape(module)}\s+import\b)")
    for raw in lines:
        s = strip_line_comment(raw.decode("utf-8", errors="replace")).strip()
        if pat.match(s):
            return True
    return False


def _has_symbol_import(lines: list[bytes], symbol: str) -> bool:
    pat = re.compile(rf"^(?:public\s+)?from\s+\S+\s+import\b.*\b{re.escape(symbol)}\b")
    for raw in lines:
        s = strip_line_comment(raw.decode("utf-8", errors="replace")).strip()
        if pat.match(s):
            return True
    return False


def _propose_th300_fixit(
    msg: str,
    number: int,
    row: bytes,
    lo: int,
    hi: int,
    lines: list[bytes],
    dym: list[str],
) -> tuple[str | None, tuple[int, int, int, bytes] | None, list[str]]:
    """Structured fix-its for TH300 (no_alloc, no_block, ownership, span, resource)."""
    # 1. `no_alloc function '<fn>' cannot call/reference non-no_alloc function '<callee>'`
    m_call = re.search(
        r"no_alloc function '([^']+)' cannot (?:call|reference) non-no_alloc function '([^']+)'",
        msg,
    )
    if m_call:
        fn_name, callee = m_call.group(1), m_call.group(2)
        edit_add = _find_fn_qualifier_edit(callee, lines, b"no_alloc", remove=False)
        if edit_add is not None:
            return (
                f"Mark helper '{callee}' as 'no_alloc' (if it performs no heap allocations) or remove 'no_alloc' from '{fn_name}'.",
                edit_add,
                dym,
            )
        edit_rem = _find_fn_qualifier_edit(fn_name, lines, b"no_alloc", remove=True)
        return (
            f"'{callee}' is not marked 'no_alloc'. Call a zero-alloc helper instead or remove 'no_alloc' from '{fn_name}'.",
            edit_rem,
            dym,
        )

    # 2. `no_alloc function '<fn>' cannot call allocating or host-runtime builtin '<name>'`
    m_bi = re.search(
        r"no_alloc function '([^']+)' cannot call allocating or host-runtime builtin '([^']+)'",
        msg,
    )
    if m_bi:
        fn_name, bname = m_bi.group(1), m_bi.group(2)
        specific = {
            "print": "Move 'print(...)' outside the 'no_alloc' function (return a scalar/status code instead) or remove 'no_alloc'.",
            "array_filled": "Use stack-allocated 'stack_array(N, init)' instead of heap 'array_filled(...)', or remove 'no_alloc'.",
            "number_text": "Avoid heap String formatting ('number_text') inside 'no_alloc'; format in caller or remove 'no_alloc'.",
            "float_text": "Avoid heap String formatting ('float_text') inside 'no_alloc'; format in caller or remove 'no_alloc'.",
        }.get(
            bname,
            f"Builtin '{bname}' allocates or uses host runtime; move it out of '{fn_name}' or remove 'no_alloc'.",
        )
        edit_rem = _find_fn_qualifier_edit(fn_name, lines, b"no_alloc", remove=True)
        return specific, edit_rem, dym

    # 3. `no_alloc function '<fn>' cannot allocate a List literal`
    m_list = re.search(r"no_alloc function '([^']+)' cannot allocate a List literal", msg)
    if m_list:
        fn_name = m_list.group(1)
        edit_rem = _find_fn_qualifier_edit(fn_name, lines, b"no_alloc", remove=True)
        return (
            f"List literals heap-allocate. Use 'stack_array(N, init)' / fixed-arity GPU helpers (e.g. 'metal.launch_1d_2buf_1i') or remove 'no_alloc' from '{fn_name}'.",
            edit_rem,
            dym,
        )

    # 4. `no_alloc function '<fn>' cannot use String literals outside asm(...) or static_bytes(...)`
    m_str = re.search(r"no_alloc function '([^']+)' cannot use String literals", msg)
    if m_str:
        fn_name = m_str.group(1)
        span_b = row[lo:hi]
        if len(span_b) >= 2 and span_b.startswith(b'"') and span_b.endswith(b'"'):
            return (
                f"Wrap compile-time string literal in 'static_bytes(...)' for zero-alloc bytes, or remove 'no_alloc' from '{fn_name}'.",
                (number, lo, hi, b"static_bytes(" + span_b + b")"),
                dym,
            )
        edit_rem = _find_fn_qualifier_edit(fn_name, lines, b"no_alloc", remove=True)
        return (
            f"Use 'static_bytes(\"...\")' instead of heap String literals in '{fn_name}', or remove 'no_alloc'.",
            edit_rem,
            dym,
        )

    # 5. Other `no_alloc function '<fn>' ...` violations
    m_na = re.search(r"no_alloc function '([^']+)' (.+)", msg)
    if m_na:
        fn_name, detail = m_na.group(1), m_na.group(2)
        edit_rem = _find_fn_qualifier_edit(fn_name, lines, b"no_alloc", remove=True)
        if "class" in detail or "record" in detail or "ADT" in detail:
            hint = f"Heap ADT/class values are forbidden in 'no_alloc' function '{fn_name}'. Use a 'layout class' value type or remove 'no_alloc'."
        elif "String" in detail:
            hint = f"String operations heap-allocate in '{fn_name}'. Use 'StaticBytes' or remove 'no_alloc'."
        elif "slice" in detail or "index" in detail or "len(" in detail:
            hint = f"Use 'FixedArray' (via 'stack_array') or 'StaticBytes' inside 'no_alloc' function '{fn_name}', or remove 'no_alloc'."
        else:
            hint = f"'no_alloc' violation in '{fn_name}' ({detail}). Switch to stack/value types or remove 'no_alloc'."
        return hint, edit_rem, dym

    # 6. `no_block: ...`
    if "no_block" in msg:
        enc = _find_enclosing_fn_line(number, lines)
        edit_rem = _find_fn_qualifier_edit(enc[1], lines, b"no_block", remove=True) if enc else None
        return (
            "Blocking I/O or synchronization is disallowed inside 'no_block'. Offload blocking calls to a worker/caller or remove 'no_block'.",
            edit_rem,
            dym,
        )

    # 7. Span / ownership / moved buffer / resource rules
    if "require a no_alloc function" in msg or "require a direct no_alloc function" in msg:
        enc = _find_enclosing_fn_line(number, lines)
        edit_add = _find_fn_qualifier_edit(enc[1], lines, b"no_alloc", remove=False) if enc else None
        return (
            "Borrowed spans require a 'no_alloc' function. Mark the enclosing function 'no_alloc'.",
            edit_add,
            dym,
        )
    if "use of moved buffer" in msg or "already moved" in msg:
        return (
            "Value/buffer was already moved. Complete all reads before moving, or pass a borrow ('read_span'/'write_span') instead of transferring ownership.",
            None,
            dym,
        )
    if "while borrowed" in msg:
        return (
            "Cannot move or mutate a buffer while an active borrow exists. End the borrow scope before mutating or moving the owner.",
            None,
            dym,
        )
    if "cannot borrow writable span" in msg:
        return (
            "Writable spans cannot alias in the same call. Use 'read_span' for read-only operands or pass distinct buffers.",
            None,
            dym,
        )
    if "cannot copy a span" in msg:
        return (
            "Spans are non-copyable borrows. Reborrow explicitly with 'read_span(...)' or 'write_span(...)'.",
            None,
            dym,
        )
    if "ownership" in msg or "unique buffer" in msg:
        return (
            "Keep unique buffers as direct local bindings, borrow via 'read_span'/'write_span', and return detached values instead of escaping borrows.",
            None,
            dym,
        )
    if "resource" in msg:
        return (
            "Ensure every acquired resource handle is explicitly closed or guarded immediately with 'defer close(...)' before returning.",
            None,
            dym,
        )
    return None, None, dym


def _propose_fixit(
    mcp: Any,
    d: dict[str, Any],
    lines: list[bytes],
    file_idents: list[str],
) -> tuple[str | None, tuple[int, int, int, bytes] | None, list[str]]:
    """Return `(fixit_hint, edit_tuple_or_None, did_you_mean_list)` for a compiler diagnostic."""
    number = int(d.get("line", 0))
    col = int(d.get("col", 1))
    end_col = int(d.get("end_col", col))
    code = str(d.get("code", ""))
    msg = str(d.get("message", ""))
    dym = list(d.get("did_you_mean") or [])
    if not 1 <= number <= len(lines):
        return None, None, dym
    raw_row = lines[number - 1]
    row = raw_row.rstrip(b"\r")
    crlf = raw_row.endswith(b"\r")
    nl = b"\r\n" if crlf else b"\n"
    lo = max(0, min(col - 1, len(row)))
    hi = max(lo, min(end_col - 1, len(row)))

    # 0. Forbidden generic `import gpu` / `from gpu ...` (explicit vendor backend rule)
    row_str = strip_line_comment(row.decode("utf-8", errors="replace")).strip()
    if re.match(r"^(?:public\s+)?(?:import|from)\s+gpu\b", row_str):
        preferred_gpu = "cuda" if mcp.IS_WIN else "metal"
        idx = row.find(b"gpu")
        if idx >= 0:
            return (
                f"Generic 'gpu' imports violate Thea architecture; use explicit vendor backend '{preferred_gpu}' (metal on macOS, cuda on Windows/Linux).",
                (number, idx, idx + 3, preferred_gpu.encode("utf-8")),
                [preferred_gpu],
            )

    # 0b. TH300: no_alloc / no_block / ownership / span / resource structured fix-its
    if (
        code == "TH300"
        or "no_alloc" in msg
        or "no_block" in msg
        or "already moved" in msg
        or "moved buffer" in msg
        or "while borrowed" in msg
        or "ownership" in msg
        or "resource" in msg
    ):
        th300_hint, th300_edit, th300_dym = _propose_th300_fixit(msg, number, row, lo, hi, lines, dym)
        if th300_hint is not None:
            return th300_hint, th300_edit, th300_dym

    # 1. Legacy `export` keyword or inline `public`/`private`
    if re.fullmatch(rb"export *(?://.*)?", row) and "exported name" in msg:
        return (
            "Replace legacy 'export' with a Language v2 'public' visibility section.",
            (number, 0, 6, b"public"),
            dym,
        )
    pref = re.match(rb"^(export|public|private) +(?=(?:class |trait |type |enum |\w+ *(?:\(|=)))", row)
    if pref and code in ("TH100", "TH101"):
        word = b"private" if pref.group(1) == b"private" else b"public"
        return (
            f"Thea visibility sections go on their own line: put '{word.decode()}' on the line above the declaration.",
            (number, 0, pref.end(), word + nl),
            dym,
        )

    # 2. Python `def foo(...):` or Rust `fn foo(...)` mistake
    def_m = re.match(rb"^([ \t]*)(def|fn) +([A-Za-z_]\w* *\()", row)
    if def_m:
        kw = def_m.group(2).decode()
        row_no_comment = strip_line_comment(row.decode("utf-8", errors="replace")).rstrip().encode("utf-8")
        if row_no_comment.endswith(b":"):
            colon_idx = len(row_no_comment) - 1
            new_seg = row[def_m.start(3):colon_idx]
            return (
                f"Thea functions omit '{kw}' and trailing ':'. Write 'name(args) -> ReturnType'.",
                (number, def_m.start(2), colon_idx + 1, new_seg),
                dym,
            )
        return (
            f"Thea functions omit the '{kw}' keyword. Write 'name(args) -> ReturnType'.",
            (number, def_m.start(2), def_m.start(3), b""),
            dym,
        )

    # 3. Rust `let mut x = ...` / `let x = ...` mistake
    let_m = re.match(rb"^([ \t]*)let +(mut +)?([A-Za-z_]\w*)", row)
    if let_m:
        repl = b"mut " if let_m.group(2) else b""
        return (
            "Thea bindings omit 'let' (use 'x = ...' for immutable or 'mut x = ...' for mutable).",
            (number, let_m.start(1) + len(let_m.group(1)), let_m.start(3), repl),
            dym,
        )

    # 4. Single-line match arm `->` instead of `=>`
    if "expected newline or '=>', got ->" in msg and row[lo:hi] == b"->":
        return (
            "Single-line match arms in Thea use '=>' (not '->').",
            (number, lo, hi, b"=>"),
            dym,
        )

    # 5. Python trailing colon `:` (`if cond:`, `while cond:`, `public:`, `private:`)
    if "without a colon" in msg and re.fullmatch(rb"(public|private) *: *(?://.*)?", row):
        pos = row.index(b":")
        return (
            "Thea visibility sections do not take a trailing ':'.",
            (number, pos, pos + 1, b""),
            dym,
        )
    if msg == "expected newline, got :" and row[lo:hi] == b":":
        return (
            "Thea uses indentation blocks without a trailing ':'. Remove ':'.",
            (number, lo, hi, b""),
            dym,
        )

    # 6. C-style `&&` / `||` boolean operators
    if row[lo:lo + 2] == b"&&" or (b"&&" in row and code in ("TH100", "TH101")):
        idx = row.find(b"&&")
        if idx >= 0:
            return (
                "Thea uses keyword 'and' instead of '&&'.",
                (number, idx, idx + 2, b"and"),
                dym,
            )
    if row[lo:lo + 2] == b"||" or (b"||" in row and code in ("TH100", "TH101")):
        idx = row.find(b"||")
        if idx >= 0:
            return (
                "Thea uses keyword 'or' instead of '||'.",
                (number, idx, idx + 2, b"or"),
                dym,
            )

    # 7. Type alias mistakes (`F64` -> `Float`, `i64` -> `Int`, `bool` -> `Bool`, etc.)
    undef_type_m = re.match(r"undefined type ([A-Za-z_]\w*)", msg)
    if undef_type_m:
        bad_ty = undef_type_m.group(1)
        if bad_ty in THEA_TYPE_SYNONYMS:
            repl_ty, ty_hint = THEA_TYPE_SYNONYMS[bad_ty]
            edit = (number, lo, hi, repl_ty.encode("utf-8")) if row[lo:hi] == bad_ty.encode("utf-8") else None
            return ty_hint, edit, [repl_ty]
        if bad_ty in THEA_OPTION_RESULT_EXPORTS and not _has_symbol_import(lines, bad_ty):
            imp_line = THEA_OPTION_RESULT_EXPORTS[bad_ty]
            return (
                f"Type '{bad_ty}' comes from stdlib module 'option'. Add '{imp_line}' at the top of the file.",
                (1, 0, 0, imp_line.encode("utf-8") + nl),
                [bad_ty],
            )

    # 8. Mutability / `mut self` errors
    if msg == "self is not a mut binding":
        ed = mcp.candidate(d, lines)
        return (
            "Declare the method receiver as 'mut self' to mutate fields in-place.",
            ed,
            dym,
        )
    immut_m = re.match(r"cannot assign to immutable (?:binding|variable|field of immutable binding)? ?'?([A-Za-z_]\w*)'?", msg)
    if not immut_m and code == "TH203":
        # Fallback: extract target root identifier from `x = ...` or `p.x = ...`
        lhs = re.match(rb"^[ \t]*([A-Za-z_]\w*)(?:\.[A-Za-z_]\w*|\[[^\]]+\])*\s*(?:[+\-*/%&|^]?=)", row)
        if lhs:
            var_name = lhs.group(1).decode("utf-8", errors="replace")
            if var_name == "self":
                ed = mcp.candidate(dict(d, message="self is not a mut binding"), lines)
                return ("Declare the method receiver as 'mut self' to mutate fields in-place.", ed, dym)
            ed = _find_immutable_binding_edit(var_name, number, lines)
            return (
                f"Declare '{var_name}' with 'mut {var_name} = ...' to allow in-place mutation.",
                ed,
                dym,
            )
    elif immut_m:
        var_name = immut_m.group(1)
        ed = _find_immutable_binding_edit(var_name, number, lines)
        return (
            f"Declare '{var_name}' with 'mut {var_name} = ...' to allow reassignment or field mutation.",
            ed,
            dym,
        )

    # 9. Missing or extra closing parenthesis
    if msg == "expected newline or ;, got )" and row[lo:hi] == b")":
        return ("Remove stray closing ')'.", (number, lo, hi, b""), dym)
    if msg.startswith("expected ), got "):
        ed = mcp.candidate(d, lines)
        return ("Add missing closing ')'.", ed, dym)

    # 10. TH201: Undefined name / undefined type with GPU hints, stdlib auto-imports, synonyms, & Levenshtein
    undef_m = re.match(r"undefined (name|type) ([A-Za-z_]\w*)", msg)
    if undef_m:
        kind, bad_ident = undef_m.group(1), undef_m.group(2)
        preferred_gpu = "cuda" if mcp.IS_WIN else "metal"
        if kind == "name":
            # 10a. Accidental `gpu.*` reference
            if bad_ident == "gpu":
                edit = (number, lo, hi, preferred_gpu.encode("utf-8")) if row[lo:hi] == b"gpu" else None
                return (
                    f"There is no generic 'gpu' module in Thea; import and use explicit vendor backend '{preferred_gpu}' (metal on macOS, cuda on Windows/Linux).",
                    edit,
                    [preferred_gpu],
                )
            # 10b. Missing stdlib module import (`math.sqrt`, `json.parse`, `metal.available`, etc.)
            if bad_ident in THEA_STDLIB_MODULES and not _has_import_for(lines, bad_ident):
                imp_stmt = f"import {bad_ident}"
                return (
                    f"Module '{bad_ident}' is a Thea stdlib module that is not imported. Add '{imp_stmt}' at the top of the file.",
                    (1, 0, 0, imp_stmt.encode("utf-8") + nl),
                    [bad_ident],
                )
            if bad_ident == "metal_nn" and not _has_import_for(lines, "metal"):
                imp_stmt = "import metal.metal_nn"
                return (
                    "Add 'import metal.metal_nn' (or 'from metal import metal_nn') at the top of the file.",
                    (1, 0, 0, imp_stmt.encode("utf-8") + nl),
                    ["metal.metal_nn"],
                )
            # 10c. Missing `option` ADT constructor (`Ok`, `Err`, `Some`, `None`)
            if bad_ident in THEA_OPTION_RESULT_EXPORTS and not _has_symbol_import(lines, bad_ident):
                imp_stmt = THEA_OPTION_RESULT_EXPORTS[bad_ident]
                return (
                    f"'{bad_ident}' is defined in stdlib 'option'. Add '{imp_stmt}' at the top of the file.",
                    (1, 0, 0, imp_stmt.encode("utf-8") + nl),
                    [bad_ident],
                )
            # 10d. Cross-language synonyms (`True`, `False`, `println`, `length`, `panic`, etc.)
            if bad_ident in THEA_IDENT_SYNONYMS:
                repl_id, syn_hint = THEA_IDENT_SYNONYMS[bad_ident]
                edit = (number, lo, hi, repl_id.encode("utf-8")) if row[lo:hi] == bad_ident.encode("utf-8") else None
                return syn_hint, edit, [repl_id]
            if bad_ident in ("str", "to_string"):
                return (
                    "Thea uses 'number_text(n)' for Int-to-String and 'float_text(x)' for Float-to-String.",
                    None,
                    ["number_text", "float_text"],
                )
            if bad_ident in ("null", "nil"):
                return (
                    "Thea has no null/nil literal. Use 'Optional[T]' with 'Some(v)' / 'None()' via 'from option import Optional, Some, None'.",
                    None,
                    ["None"],
                )

        # 10e. Levenshtein fuzzy match against builtins + file identifiers
        scored: list[tuple[int, str]] = []
        if not dym:
            pool = list(THEA_BUILTIN_TYPES) if kind == "type" else (list(THEA_BUILTINS) + file_idents)
            max_dist = 2 if len(bad_ident) >= 4 else 1
            for cand in set(pool):
                if cand == bad_ident:
                    continue
                dist = levenshtein(bad_ident.lower(), cand.lower())
                if dist <= max_dist:
                    scored.append((dist, cand))
            scored.sort()
            dym = [c for _, c in scored[:3]]
        if len(dym) >= 1 and row[lo:hi] == bad_ident.encode("utf-8"):
            best = dym[0]
            unique_best = len(dym) == 1 or (len(scored) >= 2 and scored[0][0] < scored[1][0])
            edit = (number, lo, hi, best.encode("utf-8")) if unique_best else None
            return (f"Undefined {kind} '{bad_ident}'. Did you mean '{best}'?", edit, dym)
        return (f"Undefined {kind} '{bad_ident}'. Check spelling or add an explicit import.", None, dym)

    # 11. Type / annotation mismatch hints
    if "type mismatch:" in msg:
        if "Array[" in msg and "List[" in msg:
            return (
                "Thea distinguishes packed scalar Array[T] from List[T]. Use array_filled(...) or linalg.vec([...]) for Array[T].",
                None,
                dym,
            )
        if ("Int" in msg and "Float" in msg) or ("Float" in msg and "Int" in msg):
            return (
                "Thea does not implicitly convert between Int and Float. Use explicit Float(x) or Int(x).",
                None,
                dym,
            )
        return (f"Resolve type mismatch: {msg}. Check parameter and return type annotations.", None, dym)

    if "missing type" in msg or "expected :" in msg:
        return ("Add explicit parameter or return type annotation (e.g. 'x: Int' or '-> Int').", None, dym)

    # Delegate any remaining cases to existing verified candidate logic
    ed = mcp.candidate(d, lines)
    if ed is not None:
        return ("Apply compiler-verified syntax fix.", ed, dym)
    return None, None, dym


# Metal and CUDA diagnostics

def _safe_eval_int_expr(expr: str, env: dict[str, int]) -> int | None:
    """Safely evaluate integer arithmetic expressions in MSL array dimensions (zero eval())."""
    cleaned = expr.strip()
    if not cleaned:
        return None
    # Strip C/MSL unsigned/long integer literal suffixes (e.g. `64u`, `128UL`)
    cleaned = re.sub(r"\b(\d+)[uUlL]+\b", r"\1", cleaned)
    # Substitute known #define / constant names
    def _subst(m: re.Match[str]) -> str:
        name = m.group(0)
        return str(env[name]) if name in env else name

    cleaned = re.sub(r"\b[A-Za-z_]\w*\b", _subst, cleaned)
    try:
        tree = ast.parse(cleaned, mode="eval")
    except SyntaxError:
        return None

    def _eval(node: ast.AST) -> int | None:
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant) and type(node.value) is int:
            return int(node.value)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            v = _eval(node.operand)
            if v is None:
                return None
            return +v if isinstance(node.op, ast.UAdd) else -v
        if isinstance(node, ast.BinOp) and isinstance(
            node.op, (ast.Add, ast.Sub, ast.Mult, ast.FloorDiv, ast.Div, ast.LShift, ast.RShift)
        ):
            lv = _eval(node.left)
            rv = _eval(node.right)
            if lv is None or rv is None:
                return None
            if isinstance(node.op, ast.Add):
                return lv + rv
            if isinstance(node.op, ast.Sub):
                return lv - rv
            if isinstance(node.op, ast.Mult):
                return lv * rv
            if isinstance(node.op, ast.LShift) and 0 <= rv <= 30:
                return lv << rv
            if isinstance(node.op, ast.RShift) and 0 <= rv <= 30:
                return lv >> rv
            if isinstance(node.op, (ast.FloorDiv, ast.Div)) and rv != 0:
                return lv // rv
        return None

    res = _eval(tree)
    return res if (res is not None and res > 0) else None


def _snippet_window(row_str: str, start_ch: int, end_ch: int, max_len: int = 240) -> str:
    """Return `row_str` unchanged if short, or a centered excerpt around `[start_ch:end_ch]`."""
    if len(row_str) <= max_len:
        return row_str
    mid = (start_ch + end_ch) // 2
    half = max_len // 2
    lo = max(0, mid - half)
    hi = min(len(row_str), lo + max_len)
    lo = max(0, hi - max_len)
    prefix = "..." if lo > 0 else ""
    suffix = "..." if hi < len(row_str) else ""
    return prefix + row_str[lo:hi] + suffix


def _suggest_zero_alloc_gpu_helper(backend: str, fn_name: str) -> str:
    if backend == "metal":
        if "groups" in fn_name:
            return "metal.launch_groups_5buf_4i / metal.launch_groups_2buf_2i_2f"
        if "msl" in fn_name:
            return "metal.launch_1d_msl_2buf_1i / metal.launch_1d_msl_3buf_1i"
        return "metal.launch_1d_1buf_1i / metal.launch_1d_2buf_1i / metal.launch_1d_3buf_1i"
    if backend == "cuda":
        if "groups" in fn_name or fn_name in ("launch", "launch_on_stream", "launch_with_floats", "submit"):
            return "cuda.launch_groups_5buf_4i / cuda.launch_groups_2buf_2i_2f"
        return "cuda.launch_1d_1buf_1i / cuda.launch_groups_2buf_2i_2f"
    return "fixed-arity zero-alloc launch helpers (e.g. metal.launch_1d_2buf_1i or cuda.launch_1d_1buf_1i)"


def _strip_comments_and_strings_multiline(raw_lines: list[str]) -> tuple[list[str], list[bool]]:
    """Mask single-line `"..."` and multiline `\"\"\"...\"\"\"` string bodies & `//` comments
    while preserving 1-to-1 character column offsets on every line.

    Returns `(masked_lines, started_in_triple)` where `started_in_triple[i]` is True
    when line `i` starts inside an open `\"\"\"` string literal.
    """
    masked_lines: list[str] = []
    started_in_triple: list[bool] = []
    in_triple = False
    for line in raw_lines:
        started_in_triple.append(in_triple)
        out: list[str] = []
        i = 0
        n = len(line)
        in_str = False
        while i < n:
            if in_triple:
                if line[i] == "\\" and i + 1 < n:
                    out.append("  ")
                    i += 2
                    continue
                if line[i:i + 3] == '"""':
                    in_triple = False
                    out.append('"""')
                    i += 3
                    continue
                out.append(" ")
                i += 1
                continue
            ch = line[i]
            if in_str:
                if ch == "\\" and i + 1 < n:
                    out.append("  ")
                    i += 2
                    continue
                if ch == '"':
                    in_str = False
                    out.append('"')
                else:
                    out.append(" ")
                i += 1
                continue
            if line[i:i + 3] == '"""':
                in_triple = True
                out.append('"""')
                i += 3
                continue
            if ch == '"':
                in_str = True
                out.append('"')
                i += 1
                continue
            if ch == "/" and i + 1 < n and line[i + 1] == "/":
                break
            out.append(ch)
            i += 1
        masked_lines.append("".join(out))
    return masked_lines, started_in_triple


def _unescape_msl_line(row_str: str) -> tuple[str, list[int]]:
    """Expand literal `\\n`, `\\r`, `\\t`, `\\\\`, `\\\"` sequences inside inline MSL strings
    while returning an exact `orig_idx` mapping back to `row_str` character offsets.
    """
    chars: list[str] = []
    orig_idx: list[int] = []
    i = 0
    n = len(row_str)
    while i < n:
        ch = row_str[i]
        if ch == "\\" and i + 1 < n:
            nxt = row_str[i + 1]
            if nxt == "n":
                chars.append("\n")
                orig_idx.append(i)
                i += 2
                continue
            if nxt == "r":
                chars.append("\r")
                orig_idx.append(i)
                i += 2
                continue
            if nxt == "t":
                chars.append("\t")
                orig_idx.append(i)
                i += 2
                continue
            if nxt in ("\\", '"'):
                chars.append(nxt)
                orig_idx.append(i)
                i += 2
                continue
        chars.append(ch)
        orig_idx.append(i)
        i += 1
    orig_idx.append(n)
    return "".join(chars), orig_idx


def _mask_msl_comments(text: str, in_block_comment: bool = False) -> tuple[str, bool]:
    """Replace C/MSL `//...` and `/*...*/` comments with spaces of identical length
    (preserving `\\n` boundaries and 1-to-1 character indices into `text`).
    """
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if in_block_comment:
            if text[i] == "*" and i + 1 < n and text[i + 1] == "/":
                out.append("  ")
                i += 2
                in_block_comment = False
            elif text[i] == "\n":
                out.append("\n")
                i += 1
            else:
                out.append(" ")
                i += 1
            continue
        if text[i] == "/" and i + 1 < n and text[i + 1] == "*":
            out.append("  ")
            i += 2
            in_block_comment = True
            continue
        if text[i] == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                out.append(" ")
                i += 1
            continue
        out.append(text[i])
        i += 1
    return "".join(out), in_block_comment


def lint_gpu_source(
    mcp: Any,
    src_label: str,
    original: bytes,
    lines: list[bytes],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run Agent-First GPU (`metal`/`cuda`) DX lint checks on Thea source.

    Checks:
      - TH901 (error):   Forbidden generic `import gpu` / `from gpu ...`
      - TH910 (warning): Error-propagation `?` after active `defer` in the same function
      - TH911 (warning): MSL `mem_flags::mem_none` barrier hazard (with auto-fix patch!)
      - TH912 (warning): MSL `threadgroup` SRAM estimate > 16 KiB (16384 B)
      - TH913 (warning): Allocation-heavy `launch`/`dispatch` inside a loop
      - TH914 (warning): Dual `import metal` + `import cuda` without runtime availability gates
    """
    diags: list[dict[str, Any]] = []
    sha = hashlib.sha256(original).hexdigest()
    preferred_gpu = "cuda" if mcp.IS_WIN else "metal"

    backends_imported: list[str] = []
    backend_import_lines: dict[str, int] = {}
    forbidden_gpu_import = False

    # Decode all lines once and mask single-line `"..."`, multiline `"""..."""`, and `//` comments
    decoded_lines = [raw_row.rstrip(b"\r").decode("utf-8", errors="replace") for raw_row in lines]
    stripped_lines_all, started_in_triple = _strip_comments_and_strings_multiline(decoded_lines)
    full_code_clean = "\n".join(stripped_lines_all)
    has_metal_gate = bool(re.search(r"\bmetal\.available\s*\(", full_code_clean))
    has_cuda_gate = bool(re.search(r"\bcuda\.available\s*\(", full_code_clean))

    # Scope trackers
    cur_fn_name = "<top-level>"
    cur_fn_indent = -1
    active_defers: list[tuple[int, int]] = []  # (defer_indent, defer_line)
    loop_stack: list[int] = []  # indentation levels of active `while` / `for` loops

    # MSL threadgroup SRAM & comment trackers
    msl_consts: dict[str, int] = {}
    cur_kernel_name = "<msl>"
    cur_kernel_sram = 0
    kernel_sram_warned = False
    in_msl_block_comment = False
    tg_estimates: list[dict[str, Any]] = []

    for lineno, raw_row in enumerate(lines, 1):
        row_b = raw_row.rstrip(b"\r")
        row_str = decoded_lines[lineno - 1]
        in_triple_start = started_in_triple[lineno - 1]
        code_clean = stripped_lines_all[lineno - 1]
        code_clean_stripped = code_clean.strip()
        code_no_comment = "" if in_triple_start else strip_line_comment(row_str)
        code_stripped = code_no_comment.strip()
        indent = len(row_str) - len(row_str.lstrip(" "))

        # Reset MSL kernel accumulator at new top-level bindings/definitions outside multiline strings
        if not in_triple_start and indent == 0 and code_clean_stripped:
            if (
                re.match(r"^(?:public|private|class|layout|opaque|enum|type|trait|impl)\b", code_clean_stripped)
                or re.match(r"^(?:mut\s+)?[A-Za-z_]\w*(?:\s*:\s*[^=]+)?\s*=(?!=)", code_clean_stripped)
                or _parse_fn_header(code_clean_stripped) is not None
            ):
                cur_kernel_name = "<msl>"
                cur_kernel_sram = 0
                kernel_sram_warned = False
                in_msl_block_comment = False

        # --- Raw/MSL checks (inspect MSL embedded in single-line or multiline strings) ---
        is_pure_comment = (not in_triple_start) and row_str.lstrip().startswith("//")
        if not is_pure_comment:
            msl_norm, orig_idx = _unescape_msl_line(row_str)
            msl_clean, in_msl_block_comment = _mask_msl_comments(msl_norm, in_msl_block_comment)

            # TH911: MSL `mem_flags::mem_none` and bare `threadgroup_barrier(... mem_none ...)` (ALL occurrences)
            mem_flags_spans: list[tuple[int, int]] = []
            for mn in _MSL_MEM_NONE_RE.finditer(msl_clean):
                mem_flags_spans.append((mn.start(), mn.end()))
                o_start = orig_idx[mn.start()]
                o_end = orig_idx[mn.end()]
                lo_b = len(row_str[:o_start].encode("utf-8"))
                hi_b = len(row_str[:o_end].encode("utf-8"))
                diags.append({
                    "file": src_label,
                    "line": lineno,
                    "col": lo_b + 1,
                    "end_col": hi_b + 1,
                    "severity": "warning",
                    "error_code": "TH911",
                    "message": "MSL barrier uses 'mem_flags::mem_none', which does not fence threadgroup or device memory visibility",
                    "snippet": _snippet_window(row_str, o_start, o_end),
                    "fixit_hint": "Replace 'mem_flags::mem_none' with 'mem_flags::mem_threadgroup' for shared SRAM synchronization (or 'mem_flags::mem_device' for global memory).",
                    "suggested_patch": {
                        "line": lineno,
                        "col": lo_b + 1,
                        "end_col": hi_b + 1,
                        "old": row_str[o_start:o_end],
                        "new": "mem_flags::mem_threadgroup",
                        "verified": False,
                        "sha256": sha,
                    },
                })
            for bmn in _MSL_BARRIER_MEM_NONE_RE.finditer(msl_clean):
                g_start, g_end = bmn.start(1), bmn.end(1)
                if any(ms <= g_start and g_end <= me for ms, me in mem_flags_spans):
                    continue
                o_start = orig_idx[g_start]
                o_end = orig_idx[g_end]
                lo_b = len(row_str[:o_start].encode("utf-8"))
                hi_b = len(row_str[:o_end].encode("utf-8"))
                diags.append({
                    "file": src_label,
                    "line": lineno,
                    "col": lo_b + 1,
                    "end_col": hi_b + 1,
                    "severity": "warning",
                    "error_code": "TH911",
                    "message": "MSL threadgroup_barrier uses 'mem_none', which does not fence threadgroup or device memory visibility",
                    "snippet": _snippet_window(row_str, o_start, o_end),
                    "fixit_hint": "Replace 'mem_none' with 'mem_threadgroup' (or 'mem_device' for global memory visibility).",
                    "suggested_patch": {
                        "line": lineno,
                        "col": lo_b + 1,
                        "end_col": hi_b + 1,
                        "old": row_str[o_start:o_end],
                        "new": "mem_threadgroup",
                        "verified": False,
                        "sha256": sha,
                    },
                })

            # TH912: Process `#define`, `const`, `kernel void`, and `threadgroup` arrays in exact positional order!
            msl_events: list[tuple[int, int, str, re.Match[str]]] = []
            for dm in _MSL_DEFINE_RE.finditer(msl_clean):
                msl_events.append((dm.start(), 0, "define", dm))
            for cm in _MSL_CONST_RE.finditer(msl_clean):
                msl_events.append((cm.start(), 1, "const", cm))
            for km in _MSL_KERNEL_RE.finditer(msl_clean):
                msl_events.append((km.start(), 2, "kernel", km))
            for tgm in _MSL_TG_ARRAY_RE.finditer(msl_clean):
                msl_events.append((tgm.start(), 3, "tg", tgm))
            msl_events.sort(key=lambda item: (item[0], item[1]))

            for _, _, ev_kind, ev_m in msl_events:
                if ev_kind in ("define", "const"):
                    val = _safe_eval_int_expr(ev_m.group(2), msl_consts)
                    if val is not None:
                        msl_consts[ev_m.group(1)] = val
                elif ev_kind == "kernel":
                    cur_kernel_name = ev_m.group(1)
                    cur_kernel_sram = 0
                    kernel_sram_warned = False
                elif ev_kind == "tg":
                    elem_ty = ev_m.group(1)
                    arr_name = ev_m.group(2)
                    dims_raw = ev_m.group(3)
                    elem_bytes = _MSL_TYPE_BYTES.get(elem_ty)
                    if elem_bytes is None:
                        continue
                    dims = re.findall(r"\[([^\]]+)\]", dims_raw)
                    total_elems = 1
                    dims_ok = True
                    for d_expr in dims:
                        d_val = _safe_eval_int_expr(d_expr, msl_consts)
                        if d_val is None:
                            dims_ok = False
                            break
                        total_elems *= d_val
                    if not dims_ok:
                        continue
                    decl_bytes = total_elems * elem_bytes
                    cur_kernel_sram += decl_bytes
                    tg_estimates.append({
                        "kernel": cur_kernel_name,
                        "array": arr_name,
                        "type": elem_ty,
                        "line": lineno,
                        "bytes": decl_bytes,
                        "kib": round(decl_bytes / 1024.0, 2),
                        "kernel_total_bytes": cur_kernel_sram,
                        "kernel_total_kib": round(cur_kernel_sram / 1024.0, 2),
                    })
                    if decl_bytes > _THREADGROUP_SRAM_LIMIT_BYTES or (
                        cur_kernel_sram > _THREADGROUP_SRAM_LIMIT_BYTES and not kernel_sram_warned
                    ):
                        kernel_sram_warned = True
                        o_start = orig_idx[ev_m.start()]
                        o_end = orig_idx[ev_m.end()]
                        lo_b = len(row_str[:o_start].encode("utf-8"))
                        hi_b = len(row_str[:o_end].encode("utf-8"))
                        kib_str = f"{decl_bytes / 1024.0:.2f}" if decl_bytes < 16896 else f"{decl_bytes / 1024.0:.1f}"
                        tot_kib_str = (
                            f"{cur_kernel_sram / 1024.0:.2f}"
                            if cur_kernel_sram < 16896
                            else f"{cur_kernel_sram / 1024.0:.1f}"
                        )
                        if decl_bytes > _THREADGROUP_SRAM_LIMIT_BYTES:
                            msg_tg = (
                                f"MSL threadgroup array '{arr_name}' ({elem_ty}{dims_raw}) estimates "
                                f"{decl_bytes} B ({kib_str} KiB), exceeding the 16 KiB (16384 B) occupancy budget"
                            )
                        else:
                            msg_tg = (
                                f"Cumulative MSL threadgroup SRAM in kernel '{cur_kernel_name}' reaches "
                                f"{cur_kernel_sram} B ({tot_kib_str} KiB) at '{arr_name}', exceeding 16 KiB (16384 B)"
                            )
                        diags.append({
                            "file": src_label,
                            "line": lineno,
                            "col": lo_b + 1,
                            "end_col": hi_b + 1,
                            "severity": "warning",
                            "error_code": "TH912",
                            "message": msg_tg,
                            "snippet": _snippet_window(row_str, o_start, o_end),
                            "estimated_bytes": max(decl_bytes, cur_kernel_sram),
                            "limit_bytes": _THREADGROUP_SRAM_LIMIT_BYTES,
                            "fixit_hint": "Keep per-kernel threadgroup SRAM <= 16 KiB (16384 B) for high Apple Silicon occupancy: shrink tile dimensions, stage in half/bfloat16, or reuse a single shared tile.",
                            "suggested_patch": None,
                        })

        # Interior lines of multiline `"""..."""` strings contain no Thea control flow/code
        if in_triple_start:
            # Only inspect trailing Thea tokens AFTER a closing `"""` on this line, if any
            after_close = code_clean.split('"""', 1)[1] if '"""' in code_clean else ""
            if not after_close.strip():
                continue
            code_clean_eval = " " * (len(code_clean) - len(after_close)) + after_close
        else:
            if not code_stripped:
                continue
            code_clean_eval = code_clean

        if not in_triple_start:
            # --- Maintain loop indentation stack ---
            while loop_stack and indent <= loop_stack[-1]:
                loop_stack.pop()

            # --- Maintain function scope for `defer` + `?` tracking ---
            if indent == 0:
                if not row_str.lstrip().startswith('"'):
                    fh = _parse_fn_header(code_stripped)
                    is_fn_def = (
                        fh is not None
                        and (
                            bool(fh["ret"])
                            or fh["has_body_eq"]
                            or ":" in fh["params"]
                            or bool(fh["tparams"])
                            or bool(fh["qual"])
                            or (lineno < len(lines) and lines[lineno].startswith(b"  "))
                        )
                    )
                    if is_fn_def:
                        cur_fn_name = fh["name"]
                        cur_fn_indent = 0
                        active_defers.clear()
                        loop_stack.clear()
                    elif cur_fn_indent >= 0 or re.match(
                        r"^(?:public|private|class|layout|opaque|enum|type|trait|impl)\b", code_stripped
                    ):
                        cur_fn_name = "<top-level>"
                        cur_fn_indent = -1
                        active_defers.clear()
                        loop_stack.clear()
            elif cur_fn_indent >= 0 and indent <= cur_fn_indent:
                active_defers.clear()

            # Check method definitions inside classes/impls (e.g. indent == 2)
            if indent > 0 and indent <= 2:
                fh_m = _parse_fn_header(code_stripped)
                if fh_m is not None and (bool(fh_m["ret"]) or ":" in fh_m["params"] or fh_m["has_body_eq"]):
                    cur_fn_name = fh_m["name"]
                    cur_fn_indent = indent
                    active_defers.clear()
                    loop_stack.clear()

            # --- Imports tracking (TH901 + TH914) ---
            if indent == 0:
                imp_gpu = re.match(r"^(?:public\s+)?(?:import|from)\s+gpu\b", code_stripped)
                if imp_gpu:
                    forbidden_gpu_import = True
                    idx_b = row_b.find(b"gpu")
                    if idx_b >= 0:
                        diags.append({
                            "file": src_label,
                            "line": lineno,
                            "col": idx_b + 1,
                            "end_col": idx_b + 4,
                            "severity": "error",
                            "error_code": "TH901",
                            "message": "forbidden generic 'gpu' import; use explicit vendor backend ('metal' or 'cuda')",
                            "snippet": row_str,
                            "fixit_hint": f"Replace generic 'gpu' with explicit vendor import '{preferred_gpu}' ('metal' on macOS, 'cuda' on Windows/Linux).",
                            "suggested_patch": {
                                "line": lineno,
                                "col": idx_b + 1,
                                "end_col": idx_b + 4,
                                "old": "gpu",
                                "new": preferred_gpu,
                                "verified": False,
                                "sha256": sha,
                            },
                        })
                if re.match(r"^(?:public\s+)?(?:import|from)\s+metal(?:\b|_)", code_stripped):
                    if "metal" not in backends_imported:
                        backends_imported.append("metal")
                        backend_import_lines["metal"] = lineno
                if re.match(r"^(?:public\s+)?(?:import|from)\s+cuda(?:\b|_)", code_stripped):
                    if "cuda" not in backends_imported:
                        backends_imported.append("cuda")
                        backend_import_lines["cuda"] = lineno

        # --- TH910: `?` error propagation after active `defer` in the same function ---
        if active_defers:
            qm = _POSTFIX_QMARK_RE.search(code_clean_eval)
            if qm:
                first_defer_line = active_defers[0][1]
                lo_b = len(row_str[:qm.start(1)].encode("utf-8"))
                hi_b = len(row_str[:qm.end(1)].encode("utf-8"))
                diags.append({
                    "file": src_label,
                    "line": lineno,
                    "col": lo_b + 1,
                    "end_col": hi_b + 1,
                    "severity": "warning",
                    "error_code": "TH910",
                    "message": (
                        f"error-propagation operator '?' used after active 'defer' (line {first_defer_line}) "
                        f"in '{cur_fn_name}'; verify early-return cleanup ordering"
                    ),
                    "snippet": row_str,
                    "fixit_hint": (
                        "Avoid '?' after an active 'defer' when cleanup depends on subsequent resources: "
                        "use explicit 'match' error handling or register 'defer' immediately after each fallible acquisition."
                    ),
                    "suggested_patch": None,
                })

        if not in_triple_start and re.match(r"^defer\b", code_clean_stripped):
            active_defers.append((indent, lineno))

        # --- TH913: Allocation-heavy `launch`/`dispatch` inside loops ---
        if loop_stack:
            lm = _VARIADIC_GPU_LAUNCH_RE.search(code_clean_eval)
            if lm:
                backend_nm, call_nm = lm.group(1), lm.group(2)
                lo_b = len(row_str[:lm.start()].encode("utf-8"))
                hi_b = len(row_str[:lm.end() - 1].encode("utf-8"))
                rec = _suggest_zero_alloc_gpu_helper(backend_nm, call_nm)
                diags.append({
                    "file": src_label,
                    "line": lineno,
                    "col": lo_b + 1,
                    "end_col": hi_b + 1,
                    "severity": "warning",
                    "error_code": "TH913",
                    "message": (
                        f"allocation-heavy '{backend_nm}.{call_nm}(...)' called inside a loop; "
                        f"list argument packing allocates on every iteration"
                    ),
                    "snippet": row_str,
                    "fixit_hint": f"Use zero-alloc fixed-arity helpers ({rec}) inside hot GPU dispatch loops.",
                    "suggested_patch": None,
                })
            else:
                bm = _BARE_GPU_LAUNCH_RE.search(code_clean_eval)
                if bm and "[" in code_clean_eval[bm.end():]:
                    call_nm = bm.group(1)
                    backend_nm = backends_imported[0] if len(backends_imported) == 1 else preferred_gpu
                    lo_b = len(row_str[:bm.start()].encode("utf-8"))
                    hi_b = len(row_str[:bm.end() - 1].encode("utf-8"))
                    rec = _suggest_zero_alloc_gpu_helper(backend_nm, call_nm)
                    diags.append({
                        "file": src_label,
                        "line": lineno,
                        "col": lo_b + 1,
                        "end_col": hi_b + 1,
                        "severity": "warning",
                        "error_code": "TH913",
                        "message": f"allocation-heavy '{call_nm}(...)' with list literal called inside a loop",
                        "snippet": row_str,
                        "fixit_hint": f"Use zero-alloc fixed-arity helpers ({rec}) inside hot GPU dispatch loops.",
                        "suggested_patch": None,
                    })

        if not in_triple_start and re.match(r"^(?:while|for)\b", code_clean_stripped):
            loop_stack.append(indent)

    # --- TH914: Dual `import metal` + `import cuda` without runtime availability gating ---
    dual_backend = "metal" in backends_imported and "cuda" in backends_imported
    has_availability_gate = (
        (has_metal_gate and has_cuda_gate)
        if dual_backend
        else (has_metal_gate if "metal" in backends_imported else has_cuda_gate)
    )
    if dual_backend and not (has_metal_gate and has_cuda_gate):
        second_line = max(backend_import_lines["metal"], backend_import_lines["cuda"])
        second_row = lines[second_line - 1].rstrip(b"\r").decode("utf-8", errors="replace")
        missing = []
        if not has_metal_gate:
            missing.append("if metal.available()")
        if not has_cuda_gate:
            missing.append("if cuda.available()")
        diags.append({
            "file": src_label,
            "line": second_line,
            "col": 1,
            "end_col": len(lines[second_line - 1].rstrip(b"\r")) + 1,
            "severity": "warning",
            "error_code": "TH914",
            "message": (
                "file imports both 'metal' and 'cuda' without gating vendor calls via "
                + " and ".join(missing)
            ),
            "snippet": second_row,
            "fixit_hint": "Gate vendor-specific dispatch with 'if metal.available()' and 'if cuda.available()' so cross-platform binaries never fail on single-vendor hosts.",
            "suggested_patch": None,
        })

    rules_triggered = sorted({d["error_code"] for d in diags})
    summary = {
        "backends_imported": backends_imported,
        "forbidden_gpu_import": forbidden_gpu_import,
        "dual_backend": dual_backend,
        "has_metal_available_gate": has_metal_gate,
        "has_cuda_available_gate": has_cuda_gate,
        "has_availability_gate": has_availability_gate,
        "threadgroup_sram_estimates": tg_estimates,
        "rules_triggered": rules_triggered,
    }
    return diags, summary


def gpu_check_source(
    mcp: Any,
    *,
    path: str = "",
    code: str = "",
    include_compiler_check: bool = True,
) -> dict[str, Any]:
    """Dedicated GPU Agent-DX check (`thea_gpu_check`) for `.th` files/snippets importing metal/cuda."""
    res = diagnose_source(
        mcp,
        path=path,
        code=code,
        gpu_lint=True,
        gpu_only=not include_compiler_check,
    )
    res.setdefault("gpu_clean", len(res["diagnostics"]) == 0)
    return res


def _scan_architecture_diagnostics(
    mcp: Any,
    src_label: str,
    original: bytes,
    lines: list[bytes],
    src: Path,
    cwd: str,
) -> list[dict[str, Any]]:
    """Detect forbidden `import gpu` and legacy `export foo, bar` manifests with fix-it patches."""
    diags: list[dict[str, Any]] = []
    sha = hashlib.sha256(original).hexdigest()
    preferred_gpu = "cuda" if mcp.IS_WIN else "metal"

    for lineno, raw_row in enumerate(lines, 1):
        row = raw_row.rstrip(b"\r")
        s = strip_line_comment(row.decode("utf-8", errors="replace")).strip()
        if not s:
            continue

        # Forbidden generic `import gpu` / `from gpu ...`
        gm = re.match(r"^(?:public\s+)?(import|from)\s+gpu\b", s)
        if gm:
            idx = row.find(b"gpu")
            patch = {
                "line": lineno,
                "col": idx + 1,
                "end_col": idx + 4,
                "old": "gpu",
                "new": preferred_gpu,
                "verified": False,
                "sha256": sha,
            }
            diags.append({
                "file": src_label,
                "line": lineno,
                "col": idx + 1,
                "end_col": idx + 4,
                "severity": "error",
                "error_code": "TH901",
                "message": "forbidden generic 'gpu' import; use explicit vendor backend ('metal' or 'cuda')",
                "snippet": row.decode("utf-8", errors="replace"),
                "fixit_hint": f"Replace generic 'gpu' with explicit vendor import '{preferred_gpu}' (or 'metal' on macOS, 'cuda' on Windows/Linux).",
                "suggested_patch": patch,
            })
            continue

        # Legacy `export foo, bar` manifest
        em = re.fullmatch(rb"export +\w+(?: *, *\w+)* *(?://.*)?", row)
        if em:
            end = len(row.split(b"//")[0].rstrip())
            patch = None
            # Verify via outline parity on a separate scratch file (never overwrite `src`!)
            v_other = Path(cwd) / ("_dx_legacy_" + src.name)
            v_lines = list(lines)
            v_lines[lineno - 1] = b"public" + v_lines[lineno - 1][end:]
            v_other.write_bytes(b"\n".join(v_lines))
            with suppress(Exception):
                if not mcp.frontend(v_other, cwd):
                    before = mcp.frontend(src, cwd, outline=True)
                    after = mcp.frontend(v_other, cwd, outline=True)
                    for item in (before, after):
                        item.pop("file", None)
                        item.pop("visibility_sections", None)
                    if before == after:
                        patch = {
                            "line": lineno,
                            "col": 1,
                            "end_col": end + 1,
                            "old": row[:end].decode("utf-8", errors="replace"),
                            "new": "public",
                            "verified": True,
                            "sha256": sha,
                        }
            with suppress(OSError):
                v_other.unlink()
            if patch is None:
                patch = {
                    "line": lineno,
                    "col": 1,
                    "end_col": end + 1,
                    "old": row[:end].decode("utf-8", errors="replace"),
                    "new": "public",
                    "verified": False,
                    "sha256": sha,
                }
            diags.append({
                "file": src_label,
                "line": lineno,
                "col": 1,
                "end_col": end + 1,
                "severity": "warning",
                "error_code": "TH902",
                "message": "legacy 'export' manifest; Language v2 uses 'public'/'private' visibility sections",
                "snippet": row.decode("utf-8", errors="replace"),
                "fixit_hint": "Replace the legacy 'export ...' list with a 'public' visibility section header.",
                "suggested_patch": patch,
            })

    return diags


def diagnose_source(
    mcp: Any,
    *,
    path: str = "",
    code: str = "",
    gpu_lint: bool = True,
    gpu_only: bool = False,
) -> dict[str, Any]:
    """Run compiler check + Agent-DX v2 fix-it synthesis + GPU DX lints on a file or inline snippet."""
    start = CLOCK()
    if bool(path) == bool(code):
        raise mcp.ToolError("Provide exactly one of path or code")

    with mcp.job() as cwd:
        if path:
            src = mcp.source_path(path)
            original = src.read_bytes()
            src_label = str(src)
        else:
            src = Path(cwd) / "snippet.th"
            original = code.encode("utf-8")
            src.write_bytes(original)
            src_label = "<snippet>"

        lines = original.split(b"\n")
        file_idents = _collect_file_identifiers(lines)
        raw_diags = [] if gpu_only else mcp.frontend(src, cwd)
        arch_diags = [] if gpu_only else _scan_architecture_diagnostics(mcp, src_label, original, lines, src, cwd)
        gpu_diags, gpu_summary = (
            lint_gpu_source(mcp, src_label, original, lines)
            if (gpu_lint or gpu_only)
            else ([], None)
        )

        out_diags: list[dict[str, Any]] = []
        sha = hashlib.sha256(original).hexdigest()

        for d in raw_diags:
            same_file = (
                (not path)
                or (
                    os.path.normcase(os.path.normpath(d["file"])) == os.path.normcase(os.path.normpath(str(src)))
                    if mcp.IS_WIN else d["file"] == str(src)
                )
            )
            hint = None
            patch = None
            dym = list(d.get("did_you_mean") or [])
            snippet = d.get("source_line", "")

            if same_file and 1 <= d["line"] <= len(lines):
                snippet = lines[d["line"] - 1].rstrip(b"\r").decode("utf-8", errors="replace")
                hint, edit, dym = _propose_fixit(mcp, d, lines, file_idents)
                if edit is not None:
                    patch = _verify_edit_on_copy(mcp, src, original, edit, cwd)
                    # For TH300 non-no_alloc callee errors: if adding `no_alloc` to callee didn't verify
                    # (e.g. callee itself allocates), try removing `no_alloc` on the caller as verified fallback!
                    if patch is None and str(d.get("code", "")) == "TH300":
                        m_fn = re.search(r"no_alloc function '([^']+)'", str(d.get("message", "")))
                        if m_fn:
                            alt_edit = _find_fn_qualifier_edit(m_fn.group(1), lines, b"no_alloc", remove=True)
                            if alt_edit is not None and alt_edit != edit:
                                alt_patch = _verify_edit_on_copy(mcp, src, original, alt_edit, cwd)
                                if alt_patch is not None:
                                    patch = alt_patch
                    if patch is None:
                        # Still provide unverified machine-applicable patch if imports or multi-error file prevented full pass
                        num, lo, hi, new_b = edit
                        old_b = lines[num - 1][lo:hi]
                        patch = {
                            "line": num,
                            "col": lo + 1,
                            "end_col": hi + 1,
                            "old": old_b.decode("utf-8", errors="replace"),
                            "new": new_b.decode("utf-8", errors="replace"),
                            "verified": False,
                            "sha256": sha,
                        }

            entry: dict[str, Any] = {
                "file": src_label if same_file else d["file"],
                "line": d["line"],
                "col": d["col"],
                "end_col": d["end_col"],
                "severity": d.get("severity", "error"),
                "error_code": d.get("code", "TH000"),
                "message": d["message"],
                "snippet": snippet,
                "fixit_hint": hint,
                "suggested_patch": patch,
            }
            if dym:
                entry["did_you_mean"] = dym
            out_diags.append(entry)

        # Merge architecture diagnostics (skipping lines already diagnosed with a fix-it on the same construct)
        existing_lines = {x["line"] for x in out_diags}
        for ad in arch_diags:
            if ad["error_code"] == "TH901" and ad["line"] in existing_lines:
                continue
            out_diags.append(ad)
            existing_lines.add(ad["line"])

        # Merge GPU Agent-DX diagnostics (deduplicating TH901 already emitted by compiler/arch)
        existing_th901_lines = {x["line"] for x in out_diags if x["error_code"] == "TH901" or x["line"] in existing_lines}
        for gd in gpu_diags:
            if gd["error_code"] == "TH901" and gd["line"] in existing_th901_lines:
                continue
            out_diags.append(gd)

        out_diags.sort(key=lambda item: (item["line"], item["col"], item["error_code"]))
        has_errors = any(item["severity"] == "error" for item in out_diags)
        res: dict[str, Any] = {
            "ok": not has_errors,
            "error_count": sum(1 for item in out_diags if item["severity"] == "error"),
            "warning_count": sum(1 for item in out_diags if item["severity"] != "error"),
            "diagnostics": out_diags,
            "wall_ms": _ms(start),
        }
        if gpu_summary is not None and (
            gpu_only
            or gpu_summary["backends_imported"]
            or gpu_summary["forbidden_gpu_import"]
            or gpu_summary["rules_triggered"]
            or gpu_summary["threadgroup_sram_estimates"]
        ):
            res["gpu_summary"] = gpu_summary
            res["gpu_clean"] = len(gpu_diags) == 0
        return res


# Cross-backend verification

def _norm_newlines(text: str | None) -> str | None:
    if text is None:
        return None
    return text.replace("\r\n", "\n")


def verify_matrix(
    mcp: Any,
    *,
    code: str = "",
    path: str = "",
    backends: list[str] | None = None,
    assertions: list[str] | None = None,
    expected_stdout: str | None = None,
    timeout_ms: int = 10000,
) -> dict[str, Any]:
    start = CLOCK()
    if bool(path) == bool(code):
        raise mcp.ToolError("Provide exactly one of path or code")
    selected = list(backends) if backends else ["direct", "fast-jit", "aot"]
    allowed = ("direct", "fast-jit", "aot")
    if not selected or any(b not in allowed for b in selected):
        raise mcp.ToolError("backends must be a non-empty subset of ['direct', 'fast-jit', 'aot']")
    # Preserve order, deduplicate
    selected = list(dict.fromkeys(selected))
    assert_list = list(assertions or [])

    if path:
        src_path = mcp.source_path(path)
        base_code = src_path.read_text(encoding="utf-8")
    else:
        base_code = code

    if assert_list:
        lines = [base_code.rstrip("\n")]
        for idx, expr in enumerate(assert_list, 1):
            if "\n" in expr or "\r" in expr:
                raise mcp.ToolError(f"Assertion #{idx} must be a single-line expression")
            escaped = expr.replace("\\", "\\\\").replace('"', '\\"')
            lines.append(f"if not ({expr})")
            lines.append(f'  abort("assertion #{idx} failed: {escaped}")')
        final_code = "\n".join(lines) + "\n"
    else:
        final_code = base_code

    results: dict[str, dict[str, Any]] = {}
    timings: dict[str, dict[str, Any]] = {}
    diffs: dict[str, Any] = {}

    for b in selected:
        t0 = CLOCK()
        try:
            if b == "direct":
                run = run_with_backend(mcp, path="", code=final_code, backend="direct", mode="dev", timeout_ms=timeout_ms)
            elif b == "fast-jit":
                run = run_with_backend(mcp, path="", code=final_code, backend="fast-jit", mode="O3", timeout_ms=timeout_ms)
            else:
                run = run_with_backend(mcp, path="", code=final_code, backend="aot", mode="O3", timeout_ms=timeout_ms)
        except (mcp.ToolError, OSError) as exc:
            run = {
                "exit_code": None,
                "error": exc.data if isinstance(exc, mcp.ToolError) else str(exc),
                "wall_ms": _ms(t0),
                "backend_requested": b,
                "backend_used": b,
                "fallback": False,
            }
        results[b] = run
        timings[b] = {
            "compile_ms": run.get("compile_ms"),
            "run_ms": run.get("run_ms"),
            "wall_ms": run.get("wall_ms"),
            "backend_used": run.get("backend_used"),
            "fallback": run.get("fallback", False),
        }
        if run.get("error") or run.get("exit_code") != 0:
            diffs.setdefault("failures", {})[b] = run.get("error") or {
                "exit_code": run.get("exit_code"),
                "stderr": str(run.get("stderr", ""))[:2048],
            }

    # Cross-backend parity comparison (CRLF-normalized for stdout/stderr)
    for key in ("exit_code", "stdout", "stderr"):
        vals = {
            b: (_norm_newlines(r.get(key)) if key in ("stdout", "stderr") else r.get(key))
            for b, r in results.items()
        }
        if len(set(vals.values())) > 1:
            diffs[key] = vals

    if expected_stdout is not None:
        want = _norm_newlines(expected_stdout)
        bad_exp = {
            b: _norm_newlines(r.get("stdout"))
            for b, r in results.items()
            if _norm_newlines(r.get("stdout")) != want
        }
        if bad_exp:
            diffs["expected_stdout"] = {"expected": want, "got": bad_exp}

    parity = not diffs
    return {
        "ok": parity,
        "parity": parity,
        "assertions_count": len(assert_list),
        "backends": results,
        "timings": timings,
        "diffs": diffs,
        "wall_ms": _ms(start),
    }
