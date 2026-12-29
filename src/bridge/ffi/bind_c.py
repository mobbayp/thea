#!/usr/bin/env python3
"""Generate checked Thea wrappers, layout helpers, and Clang ABI adapters from a C header.

FFI v2 upgrade:
- Supports Windows x86_64 (LLP64, sizeof(long) == 4), Linux x86_64/ARM64 (LP64),
  and macOS ARM64 (LP64) via auto-detection or `--target`.
- Single-pass AST enum ABI and constant extraction (zero subprocess-per-enum storm).
- Accepts Windows calling convention attributes (StdCallAttr, MSABIAttr, DLLImportAttr, etc.).
- Supports fixed arrays > 128 (e.g. char[256]), arrays of structs, and unions via
  opaque byte-layout structs + C-layout offset constants + typed foreign memory helpers.
- Extracts `enum` constants and `#define` integer/bitmask/float constants.
- Emits direct `c_call_*` / `c_call_indirect_*` bindings for ordinary functions and
  `PFN_*` function-pointer typedefs with zero C shim overhead.
"""
from __future__ import annotations

import argparse
import ast as py_ast
from collections.abc import Callable
from dataclasses import dataclass, field, replace
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile


class BindingError(Exception):
    pass


DIRECT_ARGUMENT_LIMIT = 24
BINDING_LEAF_LIMIT = 128
MAX_ARRAY_LENGTH = 65536
VARIADIC_PROMOTED_TYPES = {
    "int", "unsigned int", "long", "unsigned long", "long long",
    "unsigned long long", "double", "void *", "const char *",
}

TARGET_ALIASES = {
    "windows-x86_64": "x86_64-pc-windows-msvc",
    "win64": "x86_64-pc-windows-msvc",
    "windows-mingw": "x86_64-w64-mingw32",
    "linux-x86_64": "x86_64-unknown-linux-gnu",
    "linux-arm64": "aarch64-unknown-linux-gnu",
    "macos-arm64": "arm64-apple-darwin",
}

THEA_WORDS = set(
    "import from as export extern class type layout match if then elif else while for in "
    "return break continue mut and or not true false unit".split()
)
THEA_BUILTINS = set(
    "Array FixedArray Int Float Bool String Unit I8 I16 I32 I64 U8 U16 U32 U64 Byte "
    "c_callback c_async_callback c_thread_entry".split()
)
# Consume the language-owned registry without maintaining a duplicate list.
_registry = Path(__file__).resolve().parents[2] / "language/program/builtins.th"
for _line in _registry.read_text(encoding="utf-8").splitlines():
    if _line.startswith("THEA_") and "_BUILTINS =" in _line:
        THEA_BUILTINS.update(re.findall(r'"([A-Za-z_][A-Za-z_0-9]*)"', _line))

ENUM_INTEGER_TYPES = (
    "char", "signed char", "unsigned char", "short", "unsigned short",
    "int", "unsigned int", "long", "unsigned long", "long long",
    "unsigned long long",
)

# Calling convention attributes accepted cleanly on x86_64 Windows & cross-target headers.
BENIGN_CALLING_CONV_ATTRS = {
    "StdCallAttr", "MSABIAttr", "CDeclAttr", "FastCallAttr",
    "DLLImportAttr", "DLLExportAttr", "VisibilityAttr", "DeprecatedAttr",
    "WarnUnusedResultAttr", "NonNullAttr", "AlwaysInlineAttr", "NoThrowAttr",
    "FormatAttr", "AvailabilityAttr", "AsmLabelAttr", "PureAttr", "ConstAttr",
    "ColdAttr", "HotAttr", "UsedAttr", "UnusedAttr", "RestrictAttr", "AllocSizeAttr",
    "ReturnsTwiceAttr", "NoReturnAttr", "BuiltinAttr", "LeafAttr", "AlignedAttr",
}
REJECTED_CALLING_CONV_ATTRS = {
    "SysVABIAttr", "VectorCallAttr", "RegCallAttr", "AArch64VectorPcsAttr", "PCSAttr",
}


def identifier(name: str) -> str:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", name):
        raise BindingError(f"unsupported non-ASCII C identifier: {name!r}")
    return "c_" + name if name in THEA_WORDS | THEA_BUILTINS else name


def norm_path(path: Path | str) -> str:
    return os.path.normcase(str(Path(path).resolve()))


def children(node: dict, kind: str | None = None) -> list[dict]:
    return [value for value in node.get("inner", []) if kind is None or value.get("kind") == kind]


def strip_calling_conventions(spelling: str) -> str:
    """Strip x86_64 Windows/Clang calling-convention and pointer-width qualifiers."""
    text = re.sub(
        r"__attribute__\s*\(\s*\(\s*(?:__)?(?:stdcall|cdecl|ms_abi|fastcall|thiscall|dllimport|dllexport)(?:__)?\s*\)\s*\)",
        "",
        spelling,
    )
    text = re.sub(
        r"\b(?:__stdcall|__cdecl|__fastcall|_stdcall|_cdecl|__ptr64|__unaligned|__w64)\b",
        "",
        text,
    )
    return " ".join(text.split())


def typedef_tag_ids(node: dict, target_type_kind: str, target_decl_kind: str):
    """Follow only tag-preserving typedef sugar, never a pointer's pointee."""
    pending = list(children(node))
    while pending:
        nested = pending.pop()
        kind = nested.get("kind")
        if kind == target_type_kind:
            declaration = nested.get("decl", {})
            if declaration.get("kind") == target_decl_kind:
                yield declaration.get("id", "")
        elif kind == "ElaboratedType":
            declaration = nested.get("ownedTagDecl", {})
            if declaration.get("kind") == target_decl_kind:
                yield declaration.get("id", "")
            pending += children(nested)
        elif kind in ("TypedefType", "QualType", "ParenType", "AttributedType"):
            pending += children(nested)


def typedef_record_ids(node: dict):
    yield from typedef_tag_ids(node, "RecordType", "RecordDecl")


def typedef_enum_ids(node: dict):
    yield from typedef_tag_ids(node, "EnumType", "EnumDecl")


def extract_constant_int(node: dict) -> int | None:
    """Extract an integer constant value from a Clang JSON AST expression node."""
    stack = list(children(node))
    while stack:
        cur = stack.pop(0)
        kind = cur.get("kind")
        if kind == "ConstantExpr" and "value" in cur:
            try:
                return int(cur["value"])
            except (TypeError, ValueError):
                pass
        if kind == "IntegerLiteral" and "value" in cur:
            try:
                return int(cur["value"])
            except (TypeError, ValueError):
                pass
        if kind == "UnaryOperator" and cur.get("opcode") == "-":
            sub = extract_constant_int(cur)
            if sub is not None:
                return -sub
        if kind in ("ImplicitCastExpr", "ParenExpr", "CStyleCastExpr", "ConstantExpr"):
            stack = list(children(cur)) + stack
    return None


def find_default_clang() -> str | None:
    if platform.system() == "Darwin":
        return run(["xcrun", "--sdk", "macosx", "--find", "clang"]).strip()
    if platform.system() == "Linux":
        # Keep standalone bind-c usable with the same LLVM install as the CLI,
        # including the user-local toolchain used by Linux CI.
        for var in ("THEA_CLANG", "THEA_LINUX_CC"):
            override = os.environ.get(var, "").strip()
            if override and (found := shutil.which(override)):
                return found
        for path in (Path.home() / ".local/llvm-23/bin/clang",
                     Path("/usr/local/opt/llvm/bin/clang"), Path("/usr/lib/llvm-23/bin/clang")):
            if found := shutil.which(str(path)):
                return found
        for version in range(23, 17, -1):
            if found := shutil.which(f"clang-{version}"):
                return found
    found = shutil.which("clang")
    if found:
        return found
    if platform.system() == "Windows":
        default_llvm = Path(r"C:\Program Files\LLVM\bin\clang.exe")
        if default_llvm.is_file():
            return str(default_llvm)
    return None


def run(command: list[str], *, input: str | None = None) -> str:
    process = subprocess.run(command, input=input, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if process.returncode:
        raise BindingError(f"{Path(command[0]).name} failed:\n{process.stderr.strip()}")
    return process.stdout


def split_arguments(text: str) -> list[str]:
    cleaned = strip_calling_conventions(text).strip()
    if cleaned in ("", "void"):
        return []
    result, start, depth = [], 0, 0
    for index, char in enumerate(cleaned):
        if char in "([":
            depth += 1
        elif char in ")]":
            depth -= 1
        elif char == "," and depth == 0:
            result.append(cleaned[start:index].strip())
            start = index + 1
    result.append(cleaned[start:].strip())
    return result


def clang_float4_typedef(node: dict) -> bool:
    """Recognize only Clang's actual four-lane builtin float vector type."""
    parts = children(node)
    while len(parts) == 1:
        part = parts[0]
        if part.get("kind") in ("VectorType", "ExtVectorType"):
            lanes = children(part)
            return (
                part.get("numElements") == 4
                and len(lanes) == 1
                and lanes[0].get("kind") == "BuiltinType"
                and lanes[0].get("type", {}).get("qualType") == "float"
            )
        if part.get("kind") not in ("ElaboratedType", "TypedefType", "ParenType"):
            break
        parts = children(part)
    return False


def declared_variadic_tails(specifications: list[str]) -> dict[str, tuple[str, ...]]:
    tails = {}
    for spec in specifications:
        name, colon, payload = spec.partition(":")
        if not colon or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", name):
            raise BindingError("--varargs-tail requires FUNCTION:TYPE[,TYPE...]")
        if name in tails:
            raise BindingError(f"duplicate --varargs-tail for {name}")
        types = tuple(" ".join(value.split()) for value in payload.split(",")) if payload.strip() else ()
        for value in types:
            if value not in VARIADIC_PROMOTED_TYPES:
                raise BindingError(f"--varargs-tail needs an explicit promoted C type, not {value!r} ({name})")
        if len(types) > DIRECT_ARGUMENT_LIMIT:
            raise BindingError(f"--varargs-tail exceeds {DIRECT_ARGUMENT_LIMIT} arguments: {name}")
        tails[name] = types
    return tails


@dataclass(frozen=True)
class TaggedUnion:
    tag: str
    field: str
    arms: tuple[tuple[str, int], ...]


def declared_tagged_unions(specifications: list[str]) -> list[tuple[str, TaggedUnion]]:
    result = []
    for spec in specifications:
        parts = spec.split(":")
        if len(parts) != 4 or not re.fullmatch(r"(?:struct )?[A-Za-z_][A-Za-z_0-9]*", parts[0]):
            raise BindingError("--tagged-union requires STRUCT:TAG:FIELD:VALUE=ARM[,VALUE=ARM...]")
        owner, tag, field_name, selectors = parts
        if tag == field_name or not all(re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", n) for n in (tag, field_name)):
            raise BindingError("--tagged-union requires distinct named tag and union fields")
        arms = {}
        for selector in selectors.split(","):
            value, equals, arm = selector.partition("=")
            if (
                not equals
                or not re.fullmatch(r"-?(?:0|[1-9][0-9]{0,9})", value)
                or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", arm)
            ):
                raise BindingError(f"--tagged-union needs decimal VALUE=ARM: {selector!r}")
            if arm in arms or int(value) in arms.values():
                raise BindingError("--tagged-union requires unique tag values and arm names")
            arms[arm] = int(value)
        result.append((owner, TaggedUnion(tag, field_name, tuple(arms.items()))))
    return result


def _strip_c_comments(source: str) -> str:
    out = []
    i, n = 0, len(source)
    in_str = False
    str_ch = ""
    while i < n:
        ch = source[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(source[i + 1])
                i += 2
                continue
            if ch == str_ch:
                in_str = False
            i += 1
        elif ch in ('"', "'"):
            in_str = True
            str_ch = ch
            out.append(ch)
            i += 1
        elif ch == "/" and i + 1 < n and source[i + 1] == "/":
            i += 2
            while i < n and source[i] != "\n":
                i += 1
        elif ch == "/" and i + 1 < n and source[i + 1] == "*":
            i += 2
            while i + 1 < n and not (source[i] == "*" and source[i + 1] == "/"):
                if source[i] == "\n":
                    out.append("\n")
                i += 1
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _eval_c_constant_expr(expr: str, known: dict[str, int | float]) -> int | float | None:
    """Safely evaluate a C numeric/bitmask constant expression."""
    raw = expr.strip()
    if not raw or any(tok in raw for tok in ('"', "'", "{", "}", ";", "?", "sizeof")):
        return None
    # Track unsigned width hints for bitwise ~ (e.g. (~0U), (~0ULL)).
    is_u64 = bool(re.search(r"(?:ULL|ull|uint64_t|UINT64_C)", raw))
    is_u32 = bool(re.search(r"(?:[0-9a-fA-F][uU]\b|uint32_t|UINT32_C)", raw)) and not is_u64
    # Strip simple C type casts like (uint32_t), (int32_t), (VkFlags), (unsigned int).
    cleaned = re.sub(
        r"\(\s*(?:unsigned\s+|signed\s+)?(?:char|short|int|long(?:\s+long)?|"
        r"uint(?:8|16|32|64)_t|int(?:8|16|32|64)_t|size_t|uintptr_t|intptr_t|"
        r"VkFlags|VkFlags64|VkBool32|float|double)\s*\)",
        " ",
        raw,
    )
    # Strip C integer suffixes on hex/bin/oct/dec literals.
    cleaned = re.sub(r"\b(0[xX][0-9A-Fa-f]+|0[bB][01]+|[0-9]+)(?:[uUlL]{1,3})\b", r"\1", cleaned)
    # Strip float suffix f/F on floating-point literals.
    cleaned = re.sub(r"\b([0-9]+\.[0-9]*(?:[eE][+-]?[0-9]+)?|[0-9]+[eE][+-]?[0-9]+)[fF]\b", r"\1", cleaned)
    # Convert C leading-zero octal literals like 0755 to Python 0o755.
    cleaned = re.sub(r"\b0([0-7]+)\b", r"0o\1", cleaned)
    try:
        tree = py_ast.parse(cleaned, mode="eval")
    except SyntaxError:
        return None

    def visit(node: py_ast.AST) -> int | float:
        if isinstance(node, py_ast.Expression):
            return visit(node.body)
        if isinstance(node, py_ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return node.value
        if isinstance(node, py_ast.Name):
            if node.id in known:
                return known[node.id]
            raise ValueError(node.id)
        if isinstance(node, py_ast.UnaryOp):
            operand = visit(node.operand)
            if isinstance(node.op, py_ast.UAdd):
                return +operand
            if isinstance(node.op, py_ast.USub):
                return -operand
            if isinstance(node.op, py_ast.Invert) and isinstance(operand, int):
                if is_u64:
                    return (~operand) & 0xFFFFFFFFFFFFFFFF
                if is_u32:
                    return (~operand) & 0xFFFFFFFF
                return ~operand
            raise ValueError("unary")
        if isinstance(node, py_ast.BinOp):
            left = visit(node.left)
            right = visit(node.right)
            if isinstance(node.op, py_ast.Add):
                return left + right
            if isinstance(node.op, py_ast.Sub):
                return left - right
            if isinstance(node.op, py_ast.Mult):
                return left * right
            if isinstance(node.op, py_ast.Div):
                if isinstance(left, int) and isinstance(right, int):
                    if right == 0:
                        raise ValueError("div0")
                    return int(left / right)
                return left / right
            if isinstance(left, int) and isinstance(right, int):
                if isinstance(node.op, py_ast.Mod) and right != 0:
                    return left % right
                if isinstance(node.op, py_ast.LShift) and 0 <= right <= 64:
                    return left << right
                if isinstance(node.op, py_ast.RShift) and 0 <= right <= 64:
                    return left >> right
                if isinstance(node.op, py_ast.BitOr):
                    return left | right
                if isinstance(node.op, py_ast.BitAnd):
                    return left & right
                if isinstance(node.op, py_ast.BitXor):
                    return left ^ right
            raise ValueError("binop")
        raise ValueError(type(node).__name__)

    try:
        value = visit(tree)
    except (ValueError, ZeroDivisionError, OverflowError):
        return None
    if isinstance(value, int) and not (-(1 << 63) <= value <= (1 << 64) - 1):
        return None
    return value


def _expand_simple_fn_macros(expr: str, fn_macros: dict[str, tuple[list[str], str]]) -> str:
    """Expand simple single-line function-like macros (e.g. VK_MAKE_API_VERSION)."""
    out = expr
    for _ in range(4):
        changed = False
        for mname, (mparams, mbody) in fn_macros.items():
            pattern = re.compile(r"\b" + re.escape(mname) + r"\s*\(")
            match = pattern.search(out)
            if not match:
                continue
            # Find matching closing paren
            start = match.end()
            depth = 1
            pos = start
            while pos < len(out) and depth > 0:
                if out[pos] == "(":
                    depth += 1
                elif out[pos] == ")":
                    depth -= 1
                pos += 1
            if depth != 0:
                continue
            raw_args = split_arguments(out[start : pos - 1])
            if len(raw_args) != len(mparams):
                continue
            expanded = mbody
            for param, arg in zip(mparams, raw_args):
                expanded = re.sub(r"\b" + re.escape(param) + r"\b", f"({arg})", expanded)
            out = out[: match.start()] + f"({expanded})" + out[pos:]
            changed = True
        if not changed:
            break
    return out


def extract_header_defines(header: Path, initial: dict[str, int | float]) -> list[tuple[str, int | float]]:
    """Extract numeric/bitmask/float `#define` constants from a C header."""
    if not header.is_file():
        return []
    text = header.read_text(encoding="utf-8", errors="replace")
    text = re.sub(r"\\\r?\n", " ", text)
    text = _strip_c_comments(text)
    known = dict(initial)
    fn_macros: dict[str, tuple[list[str], str]] = {}
    extracted: list[tuple[str, int | float]] = []
    seen: set[str] = set()
    for line in text.splitlines():
        fn_m = re.match(r"^\s*#\s*define\s+([A-Za-z_][A-Za-z_0-9]*)\(([^)]*)\)\s+(.+?)\s*$", line)
        if fn_m:
            mname = fn_m.group(1)
            mparams = [p.strip() for p in fn_m.group(2).split(",") if p.strip()]
            if all(re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", p) for p in mparams):
                fn_macros[mname] = (mparams, fn_m.group(3).strip())
            continue
        obj_m = re.match(r"^\s*#\s*define\s+([A-Za-z_][A-Za-z_0-9]*)[ \t]+(.+?)\s*$", line)
        if not obj_m:
            continue
        name, body = obj_m.group(1), obj_m.group(2).strip()
        if name.startswith("__") or name.endswith(("_H", "_H_", "_INCLUDED", "_API", "_EXPORT", "_EXPORTS")):
            continue
        expanded = _expand_simple_fn_macros(body, fn_macros) if fn_macros else body
        val = _eval_c_constant_expr(expanded, known)
        if val is not None:
            known[name] = val
            if name not in seen:
                seen.add(name)
                extracted.append((name, val))
    return extracted


def format_thea_constant(value: int | float) -> str:
    if isinstance(value, float):
        text = repr(value)
        if "." not in text and "e" not in text and "E" not in text:
            text += ".0"
        return text
    if value == -(1 << 63):
        return "(-9223372036854775807 - 1)"
    if -(1 << 63) < value <= (1 << 63) - 1:
        return str(value)
    hi = (value >> 32) & 0xFFFFFFFF
    lo = value & 0xFFFFFFFF
    return f"((U64({hi}) << 32) | U64({lo}))"


@dataclass
class EnumInfo:
    key: str
    c_name: str
    node: dict
    underlying: str
    constants: list[tuple[str, int]] = field(default_factory=list)
    in_header: bool = False


@dataclass
class CType:
    spelling: str
    kind: str
    thea: str = ""
    code: str = ""
    flat: str = ""
    minimum: int | None = None
    maximum: int | None = None
    record: "Record | None" = None
    callback: dict | None = None
    callback_compatible: bool = True
    element: "CType | None" = None
    length: int = 0
    callback_args: tuple["CType", ...] = ()
    callback_result: "CType | None" = None
    callback_needs_adapter: bool = False
    callback_struct: bool = False
    byte_size: int = 0
    byte_align: int = 1
    c_base: str = ""


@dataclass
class Record:
    key: str
    c_name: str
    thea: str
    node: dict
    fields: list[tuple[str, str, CType]] = field(default_factory=list)
    tagged_fields: dict[str, tuple[TaggedUnion, CType]] = field(default_factory=dict)
    resolving: bool = False
    resolved: bool = False
    is_union: bool = False
    opaque_bytes: bool = False
    byte_size: int = 0
    byte_align: int = 1
    field_offsets: dict[str, int] = field(default_factory=dict)
    has_bitfields: bool = False
    has_anonymous_fields: bool = False
    in_header: bool = False
    layout_name: str = ""


def scalar_callback_type(kind: CType, *, result: bool = False) -> bool:
    if result and kind.kind == "void":
        return True
    if kind.kind not in ("scalar", "pointer"):
        return False
    return kind.callback_compatible or kind.thea == "Float"


def align_up(value: int, alignment: int) -> int:
    if alignment <= 1:
        return value
    return ((value + alignment - 1) // alignment) * alignment


class Generator:
    def __init__(
        self,
        ast: dict,
        header: Path,
        module: str,
        strings: set[str],
        char_unsigned: bool,
        enum_probe: Callable[[str], str] | None = None,
        tagged_unions: list[tuple[str, TaggedUnion]] | None = None,
        float4_types: set[str] | None = None,
        long_double: bool = False,
        *,
        long_bits: int = 64,
        is_msvc: bool = False,
        short_enums: bool = False,
        target: str = "",
        direct_calls: bool = True,
        emit_constants: bool = True,
        emit_layout_helpers: bool = True,
        indirect_wrappers: bool = False,
    ):
        self.header, self.module, self.strings, self.char_unsigned = header, module, strings, char_unsigned
        self.enum_probe = enum_probe
        self.long_bits = long_bits
        self.is_msvc = is_msvc
        self.short_enums = short_enums
        self.target = target
        self.direct_calls = direct_calls
        self.emit_constants = emit_constants
        self.emit_layout_helpers = emit_layout_helpers
        self.indirect_wrappers = indirect_wrappers
        self.enum_typedefs: set[str] = set()
        self.enums: dict[str, EnumInfo] = {}
        self.enums_by_id: dict[str, EnumInfo] = {}
        self.header_enums: list[EnumInfo] = []
        self.float4_opt_in = float4_types or set()
        self.float4_declared: set[str] = set()
        self.float4_used: set[str] = set()
        self.long_double_opt_in, self.long_double_used = long_double, False
        self.long_double_transport = f"thea_bind_{module}_binary80"
        self.long_double_types: set[str] = set()
        self.enum_abi: dict[str, str] = {}
        self.signed_bitfields: dict[tuple[str, str], int] = {}
        self.aliases: dict[str, str] = {}
        self.fn_ptr_typedefs: list[tuple[str, str]] = []
        self.records: dict[str, Record] = {}
        self.records_by_id: dict[str, Record] = {}
        self.header_records: list[Record] = []
        self.functions: dict[str, dict] = {}
        self.default_functions: set[str] = set()
        self.used_records: list[Record] = []
        self.layout_records: list[Record] = []
        self.string_parameters_seen: set[str] = set()
        self.tagged_unions: dict[str, dict[str, TaggedUnion]] = {}
        self.tagged_unions_seen: set[tuple[str, str]] = set()
        self.uses_opaque_memcpy: bool = False

        header_norm = norm_path(header)

        # Pass 1: index all complete RecordDecl and EnumDecl nodes in one pass.
        current_file = ""
        for node in children(ast):
            location = node.get("loc", {})
            location = location.get("expansionLoc", location)
            if location.get("file"):
                current_file = norm_path(location["file"])
            in_header = current_file == header_norm
            kind, name = node.get("kind"), node.get("name", "")
            if kind == "RecordDecl" and node.get("completeDefinition"):
                tag = node.get("tagUsed", "struct")
                key = tag + " " + name if name else node["id"]
                record = Record(
                    key,
                    key if name else "",
                    "C_" + identifier(name) if name else "",
                    node,
                    is_union=(tag == "union"),
                    in_header=in_header,
                    layout_name=name,
                )
                self.records_by_id[node["id"]] = record
                if name:
                    self.records[key] = record
                if in_header:
                    self.header_records.append(record)
            elif kind == "EnumDecl":
                enum_info = self._build_enum_info(node, in_header)
                if enum_info is not None:
                    self.enums_by_id[node["id"]] = enum_info
                    if name:
                        self.enums["enum " + name] = enum_info
                    if in_header:
                        self.header_enums.append(enum_info)

        # Pass 2: index typedefs (linking records, enums, float4, function pointers) and functions.
        current_file = ""
        for node in children(ast):
            location = node.get("loc", {})
            location = location.get("expansionLoc", location)
            if location.get("file"):
                current_file = norm_path(location["file"])
            in_header = current_file == header_norm
            kind, name = node.get("kind"), node.get("name", "")
            if kind == "TypedefDecl":
                qtype = node["type"]["qualType"]
                desugared = node["type"].get("desugaredQualType", qtype)
                self.aliases[name] = desugared
                if clang_float4_typedef(node):
                    self.float4_declared.add(name)
                if re.fullmatch(r"enum [A-Za-z_][A-Za-z_0-9]*", qtype):
                    self.enum_typedefs.add(name)
                for enum_id in typedef_enum_ids(node):
                    einfo = self.enums_by_id.get(enum_id)
                    if einfo is not None:
                        self.enums[name] = einfo
                        self.enum_typedefs.add(name)
                        if not einfo.c_name:
                            einfo.c_name = name
                for record_id in typedef_record_ids(node):
                    record = self.records_by_id.get(record_id)
                    if record:
                        self.records[name] = record
                        if not record.c_name:
                            record.c_name, record.thea = name, "C_" + identifier(name)
                        if not record.layout_name:
                            record.layout_name = name
                        if in_header and not record.in_header:
                            record.in_header = True
                            if record not in self.header_records:
                                self.header_records.append(record)
                if in_header and "(*)" in strip_calling_conventions(desugared):
                    self.fn_ptr_typedefs.append((name, desugared))
            elif kind == "FunctionDecl" and name and not node.get("isImplicit"):
                prev = self.functions.get(name)
                if prev is not None:
                    if strip_calling_conventions(prev["type"]["qualType"]) != strip_calling_conventions(node["type"]["qualType"]):
                        raise BindingError(f"conflicting header declarations for {name}")
                self.functions[name] = node
                if in_header:
                    self.default_functions.add(name)

        if self.float4_opt_in - self.float4_declared:
            raise BindingError(
                "--float4 requires a Clang typedef for exactly four builtin float lanes: "
                + ", ".join(sorted(self.float4_opt_in - self.float4_declared))
            )
        for owner, tagged in tagged_unions or ():
            record = self.records.get(owner)
            if not record or record.node.get("tagUsed") != "struct":
                raise BindingError(f"--tagged-union owner must be a complete C struct: {owner}")
            options = self.tagged_unions.setdefault(record.c_name, {})
            if tagged.field in options:
                raise BindingError(f"duplicate --tagged-union for {record.c_name}.{tagged.field}")
            options[tagged.field] = tagged

    def _infer_enum_underlying(self, node: dict, constants: list[tuple[str, int]]) -> str:
        fixed = node.get("fixedUnderlyingType")
        if isinstance(fixed, dict):
            q = fixed.get("desugaredQualType") or fixed.get("qualType")
            if q:
                return q
        if not constants:
            return "int"
        min_v = min(v for _, v in constants)
        max_v = max(v for _, v in constants)
        packed = any(ch.get("kind") == "PackedAttr" for ch in children(node))
        if self.is_msvc and not self.short_enums:
            if -(1 << 31) <= min_v and max_v <= (1 << 32) - 1:
                return "int"
            if min_v < 0:
                return "long long"
            return "unsigned long long"
        if packed or self.short_enums:
            if min_v < 0:
                if -128 <= min_v and max_v <= 127:
                    return "signed char"
                if -32768 <= min_v and max_v <= 32767:
                    return "short"
                if -(1 << 31) <= min_v and max_v <= (1 << 31) - 1:
                    return "int"
                return "long" if self.long_bits == 64 else "long long"
            if max_v <= 255:
                return "unsigned char"
            if max_v <= 65535:
                return "unsigned short"
            if max_v <= (1 << 32) - 1:
                return "unsigned int"
            return "unsigned long" if self.long_bits == 64 else "unsigned long long"
        if min_v < 0:
            if -(1 << 31) <= min_v and max_v <= (1 << 31) - 1:
                return "int"
            return "long" if self.long_bits == 64 else "long long"
        if max_v <= (1 << 32) - 1:
            return "unsigned int"
        return "unsigned long" if self.long_bits == 64 else "unsigned long long"

    def _build_enum_info(self, node: dict, in_header: bool) -> EnumInfo | None:
        const_nodes = children(node, "EnumConstantDecl")
        fixed = node.get("fixedUnderlyingType")
        if not const_nodes and not fixed:
            # Forward declaration (`enum Foo;`) without definition.
            return None
        constants: list[tuple[str, int]] = []
        next_val = 0
        for cnode in const_nodes:
            cname = cnode.get("name", "")
            explicit = extract_constant_int(cnode)
            val = explicit if explicit is not None else next_val
            next_val = val + 1
            if cname:
                constants.append((cname, val))
        name = node.get("name", "")
        key = "enum " + name if name else node["id"]
        underlying = self._infer_enum_underlying(node, constants)
        return EnumInfo(key, key if name else "", node, underlying, constants, in_header)

    def resolve(self, spelling: str, chain: tuple[str, ...] = (), *, allow_large_layout: bool = False) -> CType:
        original = strip_calling_conventions(spelling)
        spelling = re.sub(r"\b(const|restrict|__restrict|__restrict__)\b", "", original)
        spelling = " ".join(spelling.split())
        if any(word in spelling for word in ("volatile", "_Atomic", "__attribute__", "_Complex", "_BitInt")):
            raise BindingError(f"unsupported qualified C type: {original}")
        if spelling in self.records:
            record = self.records[spelling]
            self.resolve_record(record)
            return CType(
                original,
                "record",
                thea=record.thea,
                record=record,
                byte_size=record.byte_size,
                byte_align=record.byte_align,
            )
        if spelling in self.enums:
            einfo = self.enums[spelling]
            if spelling not in self.enum_abi:
                self.enum_abi[spelling] = einfo.underlying
            resolved = self.resolve(self.enum_abi[spelling], chain)
            return CType(
                original,
                resolved.kind,
                resolved.thea,
                resolved.code,
                resolved.flat,
                resolved.minimum,
                resolved.maximum,
                callback_compatible=False,
                byte_size=resolved.byte_size,
                byte_align=resolved.byte_align,
                c_base=resolved.c_base,
            )
        if re.fullmatch(r"enum [A-Za-z_][A-Za-z_0-9]*", spelling) or spelling in self.enum_typedefs:
            if self.enum_probe is None:
                raise BindingError(f"incomplete or unknown C enum type: {original}")
            if spelling not in self.enum_abi:
                self.enum_abi[spelling] = self.enum_probe(spelling)
            resolved = self.resolve(self.enum_abi[spelling], chain)
            return CType(
                original,
                resolved.kind,
                resolved.thea,
                resolved.code,
                resolved.flat,
                resolved.minimum,
                resolved.maximum,
                callback_compatible=False,
                byte_size=resolved.byte_size,
                byte_align=resolved.byte_align,
                c_base=resolved.c_base,
            )
        if spelling in self.float4_declared:
            if spelling not in self.float4_opt_in:
                raise BindingError(f"C float4 vector requires --float4 {spelling}")
            if original != spelling:
                raise BindingError(f"--float4 requires an unqualified vector typedef: {original}")
            self.float4_used.add(spelling)
            return CType(
                spelling,
                "vector",
                "List[Float]",
                element=CType("float", "scalar", "Float", "F", "float", byte_size=4, byte_align=4, c_base="f32"),
                length=4,
                byte_size=16,
                byte_align=16,
            )
        if spelling in self.aliases:
            target = strip_calling_conventions(self.aliases[spelling])
            if target == spelling or spelling in chain:
                raise BindingError(f"recursive or incomplete C typedef: {original}")
            resolved = self.resolve(target, chain + (spelling,), allow_large_layout=allow_large_layout)
            return replace(resolved, spelling=original)
        function_pointer = re.fullmatch(r"(.+?)\s*\(\s*\*\s*\)\s*\((.*)\)", spelling)
        if function_pointer:
            return self._resolve_function_pointer(original, function_pointer[1], function_pointer[2])
        if "[" in spelling or "]" in spelling:
            # Support single- and multi-dimensional fixed arrays (including > 128 and arrays of structs!).
            arr_match = re.fullmatch(r"([^\[\]()]+?)((?:\s*\[\s*[1-9][0-9]*\s*\])+)", spelling)
            if not arr_match:
                raise BindingError(f"C arrays require positive fixed dimensions: {original}")
            dims = [int(d) for d in re.findall(r"\[\s*([1-9][0-9]*)\s*\]", arr_match[2])]
            total_len = 1
            for d in dims:
                total_len *= d
            if total_len > MAX_ARRAY_LENGTH:
                raise BindingError(f"C array exceeds maximum supported length ({MAX_ARRAY_LENGTH}): {original}")
            element = self.resolve(arr_match[1].strip(), chain, allow_large_layout=True)
            if element.kind not in ("scalar", "pointer", "record", "callback"):
                raise BindingError(f"unsupported C array element type: {original}")
            return CType(
                original,
                "array",
                "List[" + element.thea + "]",
                element=element,
                length=total_len,
                byte_size=element.byte_size * total_len,
                byte_align=element.byte_align,
            )
        if spelling.endswith("*") and "(" not in spelling:
            return CType(original, "pointer", "U64", "p", "void *", byte_size=8, byte_align=8, c_base="ptr")
        if spelling == "void":
            return CType(original, "void", "Unit", byte_size=0, byte_align=1)
        if spelling == "long double":
            if not self.long_double_opt_in:
                raise BindingError("long double requires --long-double for exact opaque transport")
            self.long_double_used = True
            return CType(original, "long-double", "C_LongDouble", byte_size=16, byte_align=16)
        if spelling == "double":
            return CType(original, "scalar", "Float", "d", "double", callback_compatible=True, byte_size=8, byte_align=8, c_base="f64")
        if spelling == "float":
            return CType(original, "scalar", "F32", "F", "float", callback_compatible=False, byte_size=4, byte_align=4, c_base="f32")

        long_signed = (32, "I32", "I", "int32_t", "i32") if self.long_bits == 32 else (64, "Int", "i", "int64_t", "i64")
        long_unsigned = (32, "U32", "U", "uint32_t", "u32") if self.long_bits == 32 else (64, "U64", "u", "uint64_t", "u64")
        signed = {
            "signed char": (8, "I32", "I", "int32_t", "i8"),
            "short": (16, "I32", "I", "int32_t", "i16"),
            "short int": (16, "I32", "I", "int32_t", "i16"),
            "signed short": (16, "I32", "I", "int32_t", "i16"),
            "signed short int": (16, "I32", "I", "int32_t", "i16"),
            "int": (32, "I32", "I", "int32_t", "i32"),
            "signed": (32, "I32", "I", "int32_t", "i32"),
            "signed int": (32, "I32", "I", "int32_t", "i32"),
            "long": long_signed,
            "long int": long_signed,
            "signed long": long_signed,
            "signed long int": long_signed,
            "long long": (64, "Int", "i", "int64_t", "i64"),
            "long long int": (64, "Int", "i", "int64_t", "i64"),
            "signed long long": (64, "Int", "i", "int64_t", "i64"),
            "signed long long int": (64, "Int", "i", "int64_t", "i64"),
        }
        unsigned = {
            "unsigned char": (8, "U32", "U", "uint32_t", "u8"),
            "unsigned short": (16, "U32", "U", "uint32_t", "u16"),
            "unsigned short int": (16, "U32", "U", "uint32_t", "u16"),
            "unsigned": (32, "U32", "U", "uint32_t", "u32"),
            "unsigned int": (32, "U32", "U", "uint32_t", "u32"),
            "unsigned long": long_unsigned,
            "unsigned long int": long_unsigned,
            "unsigned long long": (64, "U64", "u", "uint64_t", "u64"),
            "unsigned long long int": (64, "U64", "u", "uint64_t", "u64"),
        }
        if spelling == "char":
            spelling = "unsigned char" if self.char_unsigned else "signed char"
        if spelling == "_Bool":
            return CType(original, "scalar", "I32", "I", "int32_t", 0, 1, byte_size=1, byte_align=1, c_base="u8")
        if spelling in signed:
            width, thea, code, flat, cbase = signed[spelling]
            low, high = -(1 << (width - 1)), (1 << (width - 1)) - 1
            bsize = width // 8
            return CType(
                original, "scalar", thea, code, flat,
                low if width < 32 else None, high if width < 32 else None,
                byte_size=bsize, byte_align=bsize, c_base=cbase,
            )
        if spelling in unsigned:
            width, thea, code, flat, cbase = unsigned[spelling]
            bsize = width // 8
            return CType(
                original, "scalar", thea, code, flat,
                0 if width < 32 else None, (1 << width) - 1 if width < 32 else None,
                byte_size=bsize, byte_align=bsize, c_base=cbase,
            )
        raise BindingError(f"unsupported or incomplete C type: {original}")

    def _resolve_function_pointer(self, original: str, ret_str: str, args_str: str) -> CType:
        try:
            result = self.resolve(ret_str)
            params = [self.resolve(value) for value in split_arguments(args_str)]
        except BindingError:
            # Treat complex function pointers (e.g. Vulkan allocator callbacks) as raw U64 pointers.
            return CType(original, "pointer", "U64", "p", "void *", byte_size=8, byte_align=8, c_base="ptr")
        struct_input = len(params) == 1 and params[0].kind == "record" and params[0].record is not None and not params[0].record.opaque_bytes
        if struct_input:
            record = params[0].record
            assert record is not None
            if (
                re.match(r"const\b", params[0].spelling)
                or len(record.fields) > 8
                or any(value.kind not in ("scalar", "pointer") or (not value.callback_compatible and value.code not in ("d", "F")) for _, _, value in record.fields)
                or any(node.get("isBitfield") for node in children(record.node, "FieldDecl"))
            ):
                return CType(original, "pointer", "U64", "p", "void *", byte_size=8, byte_align=8, c_base="ptr")
        elif len(params) > DIRECT_ARGUMENT_LIMIT or not all(scalar_callback_type(value) for value in params):
            # Still expose as raw U64 function pointer (callable via c_call_indirect_*).
            return CType(
                original, "pointer", "U64", "p", "void *",
                callback_args=tuple(params), callback_result=result,
                byte_size=8, byte_align=8, c_base="ptr",
            )
        if not scalar_callback_type(result, result=True):
            return CType(
                original, "pointer", "U64", "p", "void *",
                callback_args=tuple(params), callback_result=result,
                byte_size=8, byte_align=8, c_base="ptr",
            )
        callback = {
            "arguments": "u" if struct_input else "".join(value.code for value in params),
            "result": result.code or "v",
            "thea": (
                "(U64)" if struct_input else "(" + ", ".join(value.thea for value in params) + ")"
            ) + " -> " + result.thea,
        }
        needs_adapter = struct_input or any(
            value.minimum is not None or not value.callback_compatible for value in (*params, result)
        )
        return CType(
            original, "callback", "U64", "p", "void *",
            callback=callback, callback_args=tuple(params), callback_result=result,
            callback_needs_adapter=needs_adapter, callback_struct=struct_input,
            byte_size=8, byte_align=8, c_base="ptr",
        )

    def bitfield_kind(self, kind: CType, node: dict, record: str, field_name: str) -> CType:
        name = f"{record}.{field_name}"
        is_bool = kind.code == "I" and kind.minimum == 0 and kind.maximum == 1
        signed = kind.code in ("I", "i") and not is_bool
        if kind.kind != "scalar" or not kind.callback_compatible or kind.code not in ("I", "i", "U", "u"):
            raise BindingError(f"enum or non-integer C bitfields require an explicit adapter: {name}")
        constants = children(node, "ConstantExpr")
        if len(constants) != 1 or not re.fullmatch(r"[1-9][0-9]?", str(constants[0].get("value", ""))):
            raise BindingError(f"missing Clang bitfield width: {name}")
        width = int(constants[0]["value"])
        max_width = (
            (kind.maximum.bit_length() + int(signed)) if kind.maximum is not None
            else (32 if kind.code in ("I", "U") else 64)
        )
        if width > max_width:
            raise BindingError(f"C bitfield width exceeds its representation: {name}")
        if signed:
            self.signed_bitfields[(record, field_name)] = width
        if width == max_width:
            return kind
        return (
            replace(kind, minimum=-(1 << (width - 1)), maximum=(1 << (width - 1)) - 1)
            if signed
            else replace(kind, minimum=0, maximum=(1 << width) - 1)
        )

    def signed_bitfield_guards(self) -> str:
        if not self.signed_bitfields:
            return ""
        lines = [
            "#ifndef __clang__",
            '#error "Thea signed bitfield adapters require Clang ABI checks"',
            "#endif",
            "#pragma clang diagnostic push",
            '#pragma clang diagnostic ignored "-Wbitfield-constant-conversion"',
        ]
        for (owner, field_name), width in sorted(self.signed_bitfields.items()):
            sign_bit = 1 << (width - 1)
            minimum, maximum = f"(-{sign_bit - 1}LL - 1)", f"{sign_bit - 1}LL"
            low = f"(({owner}){{ .{field_name} = {minimum} }}).{field_name}"
            high = f"(({owner}){{ .{field_name} = {maximum} }}).{field_name}"
            edge = f"(({owner}){{ .{field_name} = {sign_bit}ULL }}).{field_name}"
            lines.append(
                f"__extension__ _Static_assert({low} < 0 && {low} == {minimum} && "
                f"{high} == {maximum} && {edge} == {minimum}, "
                f'"Thea signed bitfield ABI changed: {owner}.{field_name} ({width} bits)");'
            )
        return "\n".join(lines + ["#pragma clang diagnostic pop", ""])

    def resolve_tagged_field(self, owner: Record, tagged: TaggedUnion, fields: dict[str, dict]) -> CType:
        name = f"{owner.c_name}.{tagged.field}"
        tag_field = fields.get(tagged.tag)
        if tag_field is None or tag_field.get("isBitfield"):
            raise BindingError(f"--tagged-union requires a named non-bitfield discriminator: {name}.{tagged.tag}")
        tag = self.resolve(tag_field["type"]["qualType"])
        if tag.kind != "scalar" or tag.code not in ("I", "U"):
            raise BindingError(f"--tagged-union discriminator must be an integer or enum of at most 32 bits: {name}")
        low, high = (0, (1 << 32) - 1) if tag.code == "U" else (-(1 << 31), (1 << 31) - 1)
        if tag.minimum is not None:
            low, high = tag.minimum, tag.maximum
        if any(not low <= value <= high for _, value in tagged.arms):
            raise BindingError(f"--tagged-union value outside discriminator range: {name}")
        union_type = fields[tagged.field]["type"]["qualType"]
        union = self.records.get(union_type)
        if not union or union.node.get("tagUsed") != "union":
            raise BindingError(f"--tagged-union field must be a complete named C union or union typedef: {name}")
        arm_nodes = children(union.node, "FieldDecl")
        if any(not node.get("name") or node.get("isBitfield") for node in arm_nodes):
            raise BindingError(f"--tagged-union needs named, non-bitfield arms: {name}")
        if {node["name"] for node in arm_nodes} != {arm for arm, _ in tagged.arms}:
            raise BindingError(f"--tagged-union must map every declared arm exactly once: {name}")
        managed = Record(
            owner.key + "." + tagged.field,
            union.c_name,
            owner.thea + "_" + identifier(tagged.field),
            union.node,
            is_union=True,
        )
        self.check_record_name(managed)
        seen = set()
        max_sz, max_al = 0, 1
        for node in arm_nodes:
            arm = node["name"]
            thea_arm = identifier(arm)
            if thea_arm in seen:
                raise BindingError(f"Thea field name collision: {name}.{arm}")
            seen.add(thea_arm)
            spelling = node["type"]["qualType"]
            declared = node["type"].get("desugaredQualType", spelling)
            if re.search(r"\bconst\b[^*]*$", declared):
                raise BindingError(f"--tagged-union needs assignable C arms: {name}.{arm}")
            kind = self.resolve(spelling)
            if kind.kind not in ("scalar", "pointer"):
                raise BindingError(f"--tagged-union supports only scalar or raw pointer arms: {name}.{arm}")
            managed.fields.append((arm, thea_arm, kind))
            managed.field_offsets[arm] = 0
            max_sz = max(max_sz, kind.byte_size)
            max_al = max(max_al, kind.byte_align)
        managed.byte_size = align_up(max_sz, max_al)
        managed.byte_align = max_al
        self.used_records.append(managed)
        owner.tagged_fields[tagged.field] = (tagged, tag)
        self.tagged_unions_seen.add((owner.c_name, tagged.field))
        return CType(union_type, "record", thea=managed.thea, record=managed, byte_size=managed.byte_size, byte_align=managed.byte_align)

    def check_record_name(self, record: Record):
        if any(value.thea == record.thea and value.key != record.key for value in self.used_records):
            raise BindingError(f"Thea record name collision: {record.thea}")

    def resolve_record(self, record: Record, *, for_layout_only: bool = False):
        if record.resolved:
            if not for_layout_only and record not in self.used_records:
                self.used_records.append(record)
            return
        if record.resolving:
            raise BindingError(f"recursive by-value C record: {record.c_name}")
        if not record.c_name or not record.thea:
            raise BindingError("anonymous C record needs a named typedef")
        record.resolving = True
        if not for_layout_only:
            self.check_record_name(record)
        field_names = set()
        declarations = children(record.node, "FieldDecl")
        named_declarations = {node["name"]: node for node in declarations if node.get("name")}
        mappings = self.tagged_unions.get(record.c_name, {})
        if mappings.keys() - named_declarations.keys():
            raise BindingError(
                f"--tagged-union field not declared in {record.c_name}: "
                + ", ".join(sorted(mappings.keys() - named_declarations.keys()))
            )
        packed = any(ch.get("kind") == "PackedAttr" for ch in children(record.node))
        offset = 0
        max_align = 1
        max_union_size = 0
        needs_opaque = record.is_union
        for node in declarations:
            name = node.get("name")
            bitfield = bool(node.get("isBitfield"))
            if bitfield:
                record.has_bitfields = True
            if not name and bitfield:
                continue
            if not name:
                record.has_anonymous_fields = True
                if for_layout_only:
                    needs_opaque = True
                    continue
                raise BindingError(f"anonymous fields require an explicit adapter: {record.c_name}")
            thea_name = identifier(name)
            if thea_name in field_names:
                raise BindingError(f"Thea field name collision in {record.c_name}: {name}")
            field_names.add(thea_name)
            kind = (
                self.resolve_tagged_field(record, mappings[name], named_declarations)
                if name in mappings
                else self.resolve(node["type"]["qualType"], allow_large_layout=True)
            )
            if bitfield:
                kind = self.bitfield_kind(kind, node, record.c_name, name)
            if kind.kind not in ("record", "scalar", "pointer", "array", "callback"):
                raise BindingError(f"unsupported field {record.c_name}.{name}: {kind.spelling}")
            if kind.kind == "array":
                if kind.length > BINDING_LEAF_LIMIT or (kind.element is not None and kind.element.kind == "record"):
                    needs_opaque = True
            if kind.kind == "record" and kind.record is not None and (kind.record.opaque_bytes or (kind.record.is_union and name not in mappings)):
                needs_opaque = True
            if kind.kind == "callback":
                needs_opaque = True
            f_align = 1 if packed else max(1, kind.byte_align)
            max_align = max(max_align, f_align)
            if record.is_union:
                record.field_offsets[name] = 0
                max_union_size = max(max_union_size, kind.byte_size)
            else:
                offset = align_up(offset, f_align)
                record.field_offsets[name] = offset
                offset += kind.byte_size
            record.fields.append((name, thea_name, kind))
        if not record.fields:
            raise BindingError(f"empty C record is unsupported: {record.c_name}")
        record.byte_align = max_align
        record.byte_size = align_up(max_union_size if record.is_union else offset, max_align)
        if not needs_opaque:
            if len(self.flatten(CType(record.c_name, "record", record=record), "", "")) > BINDING_LEAF_LIMIT:
                needs_opaque = True
        record.opaque_bytes = needs_opaque
        if not for_layout_only:
            self.check_record_name(record)
        record.resolving, record.resolved = False, True
        if record not in self.layout_records:
            self.layout_records.append(record)
        if not for_layout_only and record not in self.used_records:
            self.used_records.append(record)

    def flatten(self, kind: CType, c_path: str, thea_path: str) -> list[tuple[CType, str, str]]:
        if kind.kind == "long-double":
            fields = (("significand", "unsigned long long"), ("exponent", "int"), ("negative", "int"))
            return [
                (self.resolve(spelling), f"{c_path}.{fld}", f"{thea_path}.{fld}")
                for fld, spelling in fields
            ]
        if kind.kind == "record" and kind.record is not None and kind.record.opaque_bytes:
            return [(CType(kind.spelling, "opaque-bytes", "Array[U8]", "b", "const uint8_t *", record=kind.record, byte_size=kind.record.byte_size), c_path, thea_path + ".bytes")]
        if kind.kind in ("array", "vector"):
            assert kind.element is not None
            return [(kind.element, f"{c_path}[{i}]", f"{thea_path}[{i}]") for i in range(kind.length)]
        if kind.kind != "record":
            return [(kind, c_path, thea_path)]
        result = []
        assert kind.record is not None
        for c_name, thea_name, child in kind.record.fields:
            result += self.flatten(child, c_path + "." + c_name, thea_path + "." + thea_name)
        return result

    def tagged_paths(self, kind: CType, c_path: str, thea_path: str):
        if kind.kind != "record":
            return
        record = kind.record
        assert record is not None
        if record.opaque_bytes:
            return
        for cname, tname, child in record.fields:
            if cname in record.tagged_fields:
                spec, tag = record.tagged_fields[cname]
                yield c_path, thea_path, spec, tag
            else:
                yield from self.tagged_paths(child, c_path + "." + cname, thea_path + "." + tname)

    @staticmethod
    def reject_unknown_tag(lines: list[str], path: str, tag: CType, spec: TaggedUnion, restores: str = ""):
        unknown = " && ".join(f"{path} != ({tag.spelling}){value}" for _, value in spec.arms)
        lines.append(f"    if ({unknown}) {{")
        lines.extend("    " + line for line in restores.splitlines())
        lines += [
            '        fputs("Thea C binding: unknown tagged union discriminator\\n", stderr);',
            "        abort();",
            "    }",
        ]

    def array_lengths(self, kind: CType, path: str) -> list[tuple[str, int]]:
        if kind.kind == "record" and kind.record is not None and kind.record.opaque_bytes:
            return [(path + ".bytes", kind.record.byte_size)]
        if kind.kind in ("array", "vector"):
            return [(path, kind.length)]
        if kind.kind != "record":
            return []
        assert kind.record is not None
        return [
            entry
            for _, fld, child in kind.record.fields
            for entry in self.array_lengths(child, path + "." + fld)
        ]

    def construct_thea(self, kind: CType, fields: dict[str, str], path: str = "") -> str:
        if kind.kind == "long-double":
            return (
                "C_LongDouble("
                + ", ".join(fields[path + "." + fld] for fld in ("significand", "exponent", "negative"))
                + ")"
            )
        if kind.kind == "record" and kind.record is not None and kind.record.opaque_bytes:
            return f"{kind.record.thea}({fields[path]})"
        if kind.kind in ("array", "vector"):
            return "[" + ", ".join(fields[f"{path}[{i}]"] for i in range(kind.length)) + "]"
        if kind.kind != "record":
            return fields[path]
        assert kind.record is not None
        return (
            kind.record.thea
            + "("
            + ", ".join(
                self.construct_thea(child, fields, path + "." + cname)
                for cname, _, child in kind.record.fields
            )
            + ")"
        )

    @staticmethod
    def result_abi(kind: CType) -> tuple[str, str, str]:
        if kind.code == "I":
            return "c_call_i32", "int32_t", "I32"
        if kind.code == "U":
            return "c_call_u32", "uint32_t", "U32"
        if kind.code == "i":
            return "c_call_i64", "int64_t", "Int"
        if kind.code == "u":
            return "c_call_u64", "uint64_t", "U64"
        if kind.code == "F":
            return "c_call_f32", "float", "F32"
        if kind.code == "d":
            return "c_call_f64", "double", "Float"
        if kind.code == "p":
            return "c_call_ptr", "void *", "U64"
        return "c_call_void", "void", "Unit"

    @staticmethod
    def indirect_result_abi(kind: CType) -> tuple[str, str]:
        if kind.code == "I":
            return "c_call_indirect_i32", "Int"
        if kind.code == "U":
            return "c_call_indirect_u32", "U32"
        if kind.code == "i":
            return "c_call_indirect_i64", "Int"
        if kind.code == "u":
            return "c_call_indirect_u64", "U64"
        if kind.code == "F":
            return "c_call_indirect_f32", "F32"
        if kind.code == "d":
            return "c_call_indirect_f64", "Float"
        if kind.code == "p":
            return "c_call_indirect_ptr", "U64"
        return "c_call_indirect_void", "Int"

    @staticmethod
    def conversion(kind: CType, expression: str) -> str:
        return expression

    @staticmethod
    def _memory_accessor_spec(kind: CType) -> tuple[str, str, str] | None:
        """Return (thea_type, load_expr_fn, store_expr_fn) for a foreign scalar/pointer field."""
        base = kind.c_base
        if base == "u8":
            return ("U8", "c_load_u8({p}, {o})", "c_store_u8({p}, {o}, {v})")
        if base == "i8":
            return (
                "Int",
                "(if Int(c_load_u8({p}, {o})) >= 128 then Int(c_load_u8({p}, {o})) - 256 else Int(c_load_u8({p}, {o})))",
                "c_store_u8({p}, {o}, U8({v} & 255))",
            )
        if base == "u16":
            return ("U16", "c_load_u16({p}, {o})", "c_store_u16({p}, {o}, {v})")
        if base == "i16":
            return (
                "Int",
                "(if Int(c_load_u16({p}, {o})) >= 32768 then Int(c_load_u16({p}, {o})) - 65536 else Int(c_load_u16({p}, {o})))",
                "c_store_u16({p}, {o}, U16({v} & 65535))",
            )
        if base == "u32":
            return ("U32", "c_load_u32({p}, {o})", "c_store_u32({p}, {o}, {v})")
        if base == "i32":
            return ("Int", "c_load_i32({p}, {o})", "c_store_i32({p}, {o}, {v})")
        if base == "u64" or base == "ptr":
            return ("U64", "c_load_u64({p}, {o})", "c_store_u64({p}, {o}, {v})")
        if base == "i64":
            return ("Int", "c_load_i64({p}, {o})", "c_store_i64({p}, {o}, {v})")
        if base == "f32":
            return ("F32", "c_load_f32({p}, {o})", "c_store_f32({p}, {o}, {v})")
        if base == "f64":
            return ("Float", "c_load_f64({p}, {o})", "c_store_f64({p}, {o}, {v})")
        return None

    def _emit_layout_helpers(self, taken_names: set[str]) -> tuple[list[str], list[str], list[dict]]:
        """Emit C-layout SIZEOF/ALIGNOF/OFFSETOF constants and typed foreign-memory accessors."""
        if not self.emit_layout_helpers:
            return [], [], []
        # Also resolve header-declared structs/unions that are only used via pointers.
        for rec in self.header_records:
            if not rec.resolved and rec.c_name:
                try:
                    self.resolve_record(rec, for_layout_only=True)
                except BindingError:
                    pass
        thea_blocks: list[str] = []
        c_asserts: list[str] = []
        layout_manifest: list[dict] = []
        seen_layout_names: set[str] = set()
        def _has_unsafe_raw_layout(r: Record, seen: set[str] | None = None) -> bool:
            if r.has_bitfields or r.has_anonymous_fields:
                return True
            visited = seen if seen is not None else set()
            if r.key in visited:
                return False
            visited.add(r.key)
            for _, _, fkind in r.fields:
                cur = fkind
                while cur.kind == "array" and cur.element is not None:
                    cur = cur.element
                if cur.kind == "record" and cur.record is not None:
                    if _has_unsafe_raw_layout(cur.record, visited):
                        return True
            return False

        for rec in self.layout_records:
            lname = rec.layout_name or re.sub(r"^(?:struct|union)\s+", "", rec.c_name)
            if not lname or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", lname) or lname in seen_layout_names:
                continue
            seen_layout_names.add(lname)
            if _has_unsafe_raw_layout(rec):
                reason = "bitfields" if rec.has_bitfields else "anonymous struct/union fields"
                if rec.has_bitfields and rec.has_anonymous_fields:
                    reason = "bitfields and anonymous struct/union fields"
                elif not rec.has_bitfields and not rec.has_anonymous_fields:
                    reason = "nested bitfields or anonymous struct/union fields"
                thea_blocks.append(
                    f"// Raw layout helpers omitted for {rec.c_name or lname} ({reason}: compiler-defined ABI layout)"
                )
                continue
            lines: list[str] = []
            field_entries: list[dict] = []
            sizeof_name = f"SIZEOF_{lname}"
            alignof_name = f"ALIGNOF_{lname}"
            if sizeof_name not in taken_names:
                taken_names.add(sizeof_name)
                lines.append(f"{sizeof_name} = {rec.byte_size}")
            if alignof_name not in taken_names:
                taken_names.add(alignof_name)
                lines.append(f"{alignof_name} = {rec.byte_align}")
            if not rec.has_bitfields and rec.c_name:
                c_asserts.append(
                    f'_Static_assert(sizeof({rec.c_name}) == {rec.byte_size} && '
                    f'_Alignof({rec.c_name}) == {rec.byte_align}, '
                    f'"Thea C layout mismatch for {rec.c_name}");'
                )
            alloc_fn = f"{lname}_alloc"
            free_fn = f"{lname}_free"
            if alloc_fn not in taken_names:
                taken_names.add(alloc_fn)
                lines.append(f"{alloc_fn}() -> U64 = c_alloc_zero({rec.byte_size})")
            if free_fn not in taken_names:
                taken_names.add(free_fn)
                lines.append(f"{free_fn}(ptr: U64) -> Int = c_free(ptr)")
            for cname, tname, fkind in rec.fields:
                if cname not in rec.field_offsets:
                    continue
                off = rec.field_offsets[cname]
                field_entries.append({"name": cname, "offset": off, "size": fkind.byte_size, "c": fkind.spelling})
                off_const = f"OFFSETOF_{lname}_{cname}"
                if off_const not in taken_names:
                    taken_names.add(off_const)
                    lines.append(f"{off_const} = {off}")
                if not rec.has_bitfields and rec.c_name:
                    c_asserts.append(
                        f'_Static_assert(offsetof({rec.c_name}, {cname}) == {off}, '
                        f'"Thea C field offset mismatch for {rec.c_name}.{cname}");'
                    )
                acc = self._memory_accessor_spec(fkind)
                if acc is not None:
                    ttype, load_tpl, store_tpl = acc
                    gname = f"{lname}_get_{cname}"
                    sname = f"{lname}_set_{cname}"
                    if gname not in taken_names:
                        taken_names.add(gname)
                        if fkind.c_base == "i8":
                            lines.append(f"{gname}(ptr: U64) -> Int\n  raw = Int(c_load_u8(ptr, {off}))\n  if raw >= 128 then raw - 256 else raw")
                        elif fkind.c_base == "i16":
                            lines.append(f"{gname}(ptr: U64) -> Int\n  raw = Int(c_load_u16(ptr, {off}))\n  if raw >= 32768 then raw - 65536 else raw")
                        else:
                            lines.append(f"{gname}(ptr: U64) -> {ttype} = {load_tpl.format(p='ptr', o=str(off))}")
                    if sname not in taken_names:
                        taken_names.add(sname)
                        lines.append(f"{sname}(ptr: U64, value: {ttype}) -> Int = {store_tpl.format(p='ptr', o=str(off), v='value')}")
                elif fkind.kind == "array" and fkind.element is not None:
                    ptr_fn = f"{lname}_{cname}_ptr"
                    at_fn = f"{lname}_{cname}_at"
                    elem_sz = fkind.element.byte_size
                    ptr_expr = "ptr" if off == 0 else f"ptr + U64({off})"
                    idx_expr = f"index * {elem_sz}" if elem_sz != 1 else "index"
                    off_expr = idx_expr if off == 0 else f"{off} + {idx_expr}"
                    if ptr_fn not in taken_names:
                        taken_names.add(ptr_fn)
                        lines.append(f"{ptr_fn}(ptr: U64) -> U64 = {ptr_expr}")
                    if at_fn not in taken_names:
                        taken_names.add(at_fn)
                        lines.append(f"{at_fn}(ptr: U64, index: Int) -> U64 = ptr + U64({off_expr})")
                    eacc = self._memory_accessor_spec(fkind.element)
                    if eacc is not None:
                        ttype, load_tpl, store_tpl = eacc
                        gname = f"{lname}_get_{cname}"
                        sname = f"{lname}_set_{cname}"
                        if gname not in taken_names:
                            taken_names.add(gname)
                            if fkind.element.c_base == "i8":
                                lines.append(f"{gname}(ptr: U64, index: Int) -> Int\n  raw = Int(c_load_u8(ptr, {off_expr}))\n  if raw >= 128 then raw - 256 else raw")
                            elif fkind.element.c_base == "i16":
                                lines.append(f"{gname}(ptr: U64, index: Int) -> Int\n  raw = Int(c_load_u16(ptr, {off_expr}))\n  if raw >= 32768 then raw - 65536 else raw")
                            else:
                                lines.append(f"{gname}(ptr: U64, index: Int) -> {ttype} = {load_tpl.format(p='ptr', o=off_expr)}")
                        if sname not in taken_names:
                            taken_names.add(sname)
                            lines.append(f"{sname}(ptr: U64, index: Int, value: {ttype}) -> Int = {store_tpl.format(p='ptr', o=off_expr, v='value')}")
                elif fkind.kind == "record":
                    ptr_fn = f"{lname}_{cname}_ptr"
                    ptr_expr = "ptr" if off == 0 else f"ptr + U64({off})"
                    if ptr_fn not in taken_names:
                        taken_names.add(ptr_fn)
                        lines.append(f"{ptr_fn}(ptr: U64) -> U64 = {ptr_expr}")
            if lines:
                thea_blocks.append("\n".join(lines))
            layout_manifest.append({
                "name": lname,
                "c": rec.c_name,
                "kind": "union" if rec.is_union else "struct",
                "size": rec.byte_size,
                "align": rec.byte_align,
                "opaque_bytes": rec.opaque_bytes,
                "fields": field_entries,
            })
        return thea_blocks, c_asserts, layout_manifest

    def _emit_pfn_indirect_helpers(self, taken_names: set[str]) -> list[str]:
        """Emit typed `c_call_indirect_*` dispatch helpers for `PFN_*` function-pointer typedefs."""
        helpers: list[str] = []
        for tname, desugared in self.fn_ptr_typedefs:
            helper_name = "call_" + identifier(tname)
            if helper_name in taken_names:
                continue
            fp_match = re.fullmatch(r"(.+?)\s*\(\s*\*\s*\)\s*\((.*)\)", strip_calling_conventions(desugared))
            if not fp_match:
                continue
            try:
                ret = self.resolve(fp_match[1])
                params = [self.resolve(p) for p in split_arguments(fp_match[2])]
            except BindingError:
                continue
            if ret.kind not in ("void", "scalar", "pointer", "callback") or ret.minimum is not None:
                continue
            if len(params) > DIRECT_ARGUMENT_LIMIT:
                continue
            if any(p.kind not in ("scalar", "pointer", "callback") or p.minimum is not None for p in params):
                continue
            taken_names.add(helper_name)
            ind_fn, ret_thea = self.indirect_result_abi(ret)
            sig = "".join(p.code for p in params)
            p_decls = ["fn_ptr: U64"] + [f"a{i}: {p.thea}" for i, p in enumerate(params)]
            p_vals = ", ".join(f"a{i}" for i in range(len(params)))
            call_line = f'{ind_fn}(fn_ptr, "{sig}"' + (f", {p_vals}" if p_vals else "") + ")"
            helpers.append(f"{helper_name}({', '.join(p_decls)}) -> {ret_thea}\n  {call_line}")
        return helpers

    @staticmethod
    def callback_return(definitions: list[str], result: CType, invocation: str, restore: str = ""):
        if result.kind == "void":
            definitions.append(f"    {invocation};")
            if restore:
                definitions.append(restore)
            return
        definitions.append(f"    {result.flat} value = {invocation};")
        if restore:
            definitions.append(restore)
        outside = []
        if not result.callback_compatible and result.c_base == "f32":
            outside.append("!(value >= -FLT_MAX && value <= FLT_MAX)")
        elif result.minimum is not None:
            if result.minimum != 0 or result.code not in ("U", "u"):
                outside.append(f"value < {result.minimum}")
            outside.append(f"value > {result.maximum}")
        if outside:
            definitions += [
                f'    if ({" || ".join(outside)}) {{',
                '        fputs("Thea C callback result is outside the native result range\\n", stderr);',
                "        abort();",
                "    }",
            ]
        definitions.append(f"    return ({result.spelling})value;")

    @staticmethod
    def synchronous_callback_adapter(name: str, kind: CType) -> str:
        result = kind.callback_result
        assert result is not None and kind.callback_needs_adapter
        args = kind.callback_args
        forward = ", ".join("double" if value.code == "F" else value.flat for value in args) or "void"
        native = ", ".join(f"{value.spelling} a{i}" for i, value in enumerate(args)) or "void"
        passed = ", ".join(f"({'double' if value.code == 'F' else value.flat})a{i}" for i, value in enumerate(args))
        forwarded_result = "void" if result.kind == "void" else ("double" if result.code == "F" else result.flat)
        invocation = f"{name}_target({passed})"
        definitions = [
            f"typedef {forwarded_result} (*{name}_type)({forward});",
            f"static _Thread_local {name}_type {name}_target;",
            f"static {result.spelling} {name}_native({native}) {{",
            f"    if (!{name}_target) {{",
            '        fputs("Thea C callback adapter is not active on this thread\\n", stderr);',
            "        abort();",
            "    }",
        ]
        cb_res = replace(result, flat="double") if result.code == "F" else result
        Generator.callback_return(definitions, cb_res, invocation)
        return "\n".join(definitions) + "\n}\n"

    def struct_callback_adapter(self, name: str, kind: CType, reader: str) -> tuple[str, str]:
        (argument,) = kind.callback_args
        result = kind.callback_result
        assert result is not None and argument.kind == "record"
        returned = "void" if result.kind == "void" else ("double" if result.code == "F" else result.flat)
        definitions = [
            f"typedef {returned} (*{name}_type)(uint64_t);",
            f"typedef struct {{ uint64_t token; const {argument.spelling} *value; }} {name}_frame;",
            f"static _Thread_local {name}_type {name}_target;",
            f"static _Thread_local const {name}_frame *{name}_active;",
            f"static {result.spelling} {name}_native({argument.spelling} value_arg) {{",
            f"    if (!{name}_target) {{",
            '        fputs("Thea C struct callback is not active on this thread\\n", stderr);',
            "        abort();",
            "    }",
            f"    const {name}_frame *previous = {name}_active;",
            f"    const {name}_frame frame = {{thea_c_callback_record_token(), &value_arg}};",
            f"    {name}_active = &frame;",
        ]
        cb_res = replace(result, flat="double") if result.code == "F" else result
        self.callback_return(definitions, cb_res, f"{name}_target(frame.token)", f"    {name}_active = previous;")
        definitions.extend([
            "}",
            f"static const {argument.spelling} *{name}_read(uint64_t token) {{",
            f"    if (!{name}_active || {name}_active->token != token) {{",
            '        fputs("Thea C struct callback frame token is not current\\n", stderr);',
            "        abort();",
            "    }",
            f"    return {name}_active->value;",
            "}",
        ])
        thea_reader = [f"{reader}(token: U64) -> {argument.thea}"]
        field_values = {}
        for index, (leaf, cpath, _) in enumerate(self.flatten(argument, "", "")):
            accessor = f"{name}_field_{index}"
            intrinsic, c_result, _ = self.result_abi(leaf)
            cast = "(void *)(uintptr_t)" if leaf.code == "p" else "(" + c_result + ")"
            definitions.append(f"{c_result} {accessor}(uint64_t token) {{ return {cast}(*{name}_read(token)){cpath}; }}")
            name_expr = f"thea_field{index}"
            thea_reader.append(f"  {name_expr} = " + self.conversion(leaf, f'{intrinsic}("{accessor}", "u", token)'))
            field_values[cpath] = name_expr
        thea_reader.append("  " + self.construct_thea(argument, field_values))
        return "\n".join(definitions + [""]), "\n".join(thea_reader)

    @staticmethod
    def large_input_frame(bridge: str, leaves: list[tuple[CType, str, str]]) -> tuple[str, list[str]]:
        frame = bridge + "_frame"
        members = "".join(f"    {kind.flat} a{i};\n" for i, (kind, _, _) in enumerate(leaves))
        definitions = [
            f"typedef struct {{\n{members}}} {frame};\n",
            f"void *{frame}_new(void) {{\n    return malloc(sizeof({frame}));\n}}\n",
        ]
        stage = [
            f'  thea_frame = c_call_ptr("{frame}_new", "")',
            "  if thea_frame == U64(0)",
            '    abort("C binding could not allocate its input frame")',
        ]
        for i, (kind, _, path) in enumerate(leaves):
            setter = f"{frame}_set_{i}"
            definitions.append(
                f"void {setter}(void *frame, {kind.flat} value) {{\n"
                f"    (({frame} *)frame)->a{i} = value;\n}}\n"
            )
            stage.append(f'  c_call_void("{setter}", "p{kind.code}", thea_frame, {path})')
        return "\n".join(definitions), stage

    def float4_guards(self) -> str:
        if not self.float4_used:
            return ""
        code = [
            "#if !defined(__clang__) || !defined(__linux__) || !defined(__x86_64__) || !defined(__SSE2__)",
            '#error "Thea float4 ABI requires Clang, Linux x86_64 and SSE2"',
            "#endif",
            "#if defined(__FAST_MATH__) || (defined(__FINITE_MATH_ONLY__) && __FINITE_MATH_ONLY__)",
            '#error "Thea float4 ABI requires strict IEEE floating-point semantics"',
            "#endif",
            "#pragma STDC FENV_ACCESS ON",
            "_Static_assert(FLT_RADIX == 2 && FLT_MANT_DIG == 24 && FLT_MIN_EXP == -125 && FLT_MAX_EXP == 128 &&",
            "               DBL_MANT_DIG == 53 && DBL_MIN_EXP == -1021 && DBL_MAX_EXP == 1024 &&",
            "               FLT_HAS_SUBNORM == 1 && DBL_HAS_SUBNORM == 1 &&",
            "               sizeof(float) == 4 && sizeof(double) == 8 && _Alignof(max_align_t) >= 16,",
            '               "Thea float4 ABI requires IEEE binary32/binary64 and 16-byte allocation alignment");',
            "typedef float thea_verified_float4 __attribute__((vector_size(16)));",
        ]
        for name in sorted(self.float4_used):
            code.append(
                f"_Static_assert(__builtin_types_compatible_p({name}, thea_verified_float4) && "
                f"sizeof({name}) == 16 && _Alignof({name}) == 16, "
                f'"Thea float4 ABI changed: {name}");'
            )
        return "\n".join(code + [""])

    def long_double_guards(self) -> str:
        if not self.long_double_used:
            return ""
        frame = self.long_double_transport
        typedef_guards = "".join(
            f"_Static_assert(__builtin_types_compatible_p({spelling}, long double), "
            f'"Thea long double type changed: {spelling}");\n'
            for spelling in sorted(self.long_double_types)
            if spelling != "long double"
        )
        return f"""#if !defined(__clang__) || !defined(__linux__) || !defined(__x86_64__)
#error "Thea long double ABI requires Clang on Linux x86_64"
#endif
#if defined(__FAST_MATH__) || (defined(__FINITE_MATH_ONLY__) && __FINITE_MATH_ONLY__)
#error "Thea long double ABI requires strict IEEE floating-point semantics"
#endif
#pragma STDC FENV_ACCESS ON
_Static_assert(FLT_RADIX == 2 && LDBL_MANT_DIG == 64 && LDBL_MIN_EXP == -16381 &&
               LDBL_MAX_EXP == 16384 && LDBL_HAS_SUBNORM == 1 &&
               sizeof(long double) == 16 && _Alignof(long double) == 16,
               "Thea long double requires the Linux x86_64 binary80 ABI");
{typedef_guards}typedef struct {{
    uint64_t significand;
    int32_t exponent;
    int32_t negative;
}} {frame};

static inline void {frame}_require_precision(void) {{
    volatile long double one = 1.0L;
    if (one + 0x1p-63L != 0x1.0000000000000002p+0L) {{
        fputs("Thea C long double: x87 precision is not binary80\\n", stderr);
        abort();
    }}
}}

static inline __attribute__((unused)) long double {frame}_unpack(uint64_t significand, int32_t exponent, int32_t negative) {{
    {frame}_require_precision();
    const int32_t lowest_exponent = LDBL_MIN_EXP - LDBL_MANT_DIG + 1;
    if ((negative != 0 && negative != 1) ||
        (significand == 0 && exponent != 0) ||
        (significand != 0 && (significand < (UINT64_C(1) << 63) ||
                            exponent < lowest_exponent || exponent > LDBL_MAX_EXP ||
                            (exponent < LDBL_MIN_EXP &&
                             (significand & ((UINT64_C(1) << (LDBL_MIN_EXP - exponent)) - 1)))))) {{
        fputs("Thea C long double: invalid finite binary80 transport\\n", stderr);
        abort();
    }}
    long double value = significand == 0 ? 0.0L : ldexpl((long double)significand, exponent - LDBL_MANT_DIG);
    return negative ? -value : value;
}}

static inline __attribute__((unused)) {frame} {frame}_pack(long double value) {{
    {frame}_require_precision();
    if (!isfinite(value)) {{
        fputs("Thea C long double: non-finite result is not supported\\n", stderr);
        abort();
    }}
    int exponent = 0;
    uint64_t significand = value == 0.0L ? 0 : (uint64_t)ldexpl(frexpl(fabsl(value), &exponent), LDBL_MANT_DIG);
    return ({frame}){{significand, exponent, signbit(value) != 0}};
}}

"""

    def _can_call_direct(self, node: dict, params: list[tuple[str, str, CType]], result: CType, tail) -> bool:
        if not self.direct_calls or tail is not None:
            return False
        if node.get("storageClass") == "static" or node.get("inline"):
            return False
        if result.kind not in ("void", "scalar", "pointer", "callback") or result.minimum is not None:
            return False
        if len(params) > DIRECT_ARGUMENT_LIMIT:
            return False
        for _, _, kind in params:
            if kind.kind not in ("scalar", "pointer", "string", "callback"):
                return False
            if kind.minimum is not None or kind.callback_needs_adapter:
                return False
        return True

    def generate(
        self,
        selected: list[str],
        variadic_tails: dict[str, tuple[str, ...]] | None = None,
        synchronous_callbacks: set[str] | None = None,
    ) -> tuple[str, str, dict]:
        names = selected or sorted(self.default_functions)
        variadic_tails = variadic_tails or {}
        synchronous_callbacks = synchronous_callbacks or set()
        used_synchronous_callbacks: set[str] = set()
        unused_tails = variadic_tails.keys() - set(names)
        if unused_tails:
            raise BindingError("unused --varargs-tail: " + ", ".join(sorted(unused_tails)))
        if len(set(names)) != len(names):
            raise BindingError("duplicate --function selection")
        missing = set(names) - self.functions.keys()
        if missing:
            raise BindingError("function not declared in selected header: " + ", ".join(sorted(missing)))
        if not names and not self.header_records and not self.header_enums:
            raise BindingError("header declares no selectable C functions, records, or enums")
        functions, c_functions, manifest = [], [], []
        record_readers = {}
        for name in names:
            node = self.functions[name]
            clean_fn_qtype = strip_calling_conventions(node["type"]["qualType"])
            if clean_fn_qtype.endswith("()"):
                raise BindingError(f"C function needs an explicit (void) or parameter prototype: {name}")
            tail = variadic_tails.get(name)
            if node.get("variadic") and tail is None:
                raise BindingError(f"C varargs require explicit call-site metadata (--varargs-tail): {name}")
            if not node.get("variadic") and tail is not None:
                raise BindingError(f"--varargs-tail requires a variadic prototype: {name}")
            for child in children(node):
                ck = child.get("kind", "")
                if ck in REJECTED_CALLING_CONV_ATTRS:
                    raise BindingError(f"unsupported function linkage/calling convention: {name} ({ck})")
            result = self.resolve(clean_fn_qtype.split("(", 1)[0].strip())
            if result.kind == "array":
                raise BindingError(f"C arrays are supported only as record fields: {name}")
            params = []
            used_names = set()
            for index, parameter in enumerate(children(node, "ParmVarDecl")):
                pname = parameter.get("name") or f"arg{index}"
                tname = identifier(pname)
                if tname.startswith("thea_"):
                    tname = "arg_" + tname
                if tname in used_names:
                    raise BindingError(f"parameter name collision in {name}: {pname}")
                used_names.add(tname)
                kind = self.resolve(parameter["type"]["qualType"])
                if kind.kind == "void":
                    raise BindingError(f"void parameter in {name}")
                if kind.kind == "array":
                    raise BindingError(f"C arrays are supported only as record fields: {name}")
                selector = name + ":" + pname
                if kind.callback_needs_adapter:
                    if selector not in synchronous_callbacks:
                        shape = "by-value struct" if kind.callback_struct else "float or narrow"
                        raise BindingError(f"{shape} C callback requires --synchronous-callback {selector}")
                    used_synchronous_callbacks.add(selector)
                    assert kind.callback is not None
                    kind.callback["transport"] = (
                        "synchronous_c_struct_frame" if kind.callback_struct else "synchronous_c_adapter"
                    )
                if selector in self.strings:
                    if not re.fullmatch(r"const\s+char\s*\*", kind.spelling.strip()):
                        raise BindingError(f"--string-parameter requires const char *: {selector}")
                    kind = CType(kind.spelling, "string", "String", "s", "const char *", byte_size=8, byte_align=8, c_base="ptr")
                    self.string_parameters_seen.add(selector)
                params.append((pname, tname, kind))
            for i, spelling in enumerate(tail or ()):
                tail_name = f"thea_va{i}"
                params.append((tail_name, tail_name, self.resolve(spelling)))

            # Fast path: zero C shim overhead using direct c_call_* (or c_call_indirect_*).
            if self._can_call_direct(node, params, result, tail):
                sig = "".join(kind.code for _, _, kind in params)
                values = ", ".join(tname for _, tname, _ in params)
                if self.indirect_wrappers:
                    ind_fn, ret_thea = self.indirect_result_abi(result)
                    p_decls = ["fn_ptr: U64"] + [f"{tname}: {kind.thea}" for _, tname, kind in params]
                    call_args = f'fn_ptr, "{sig}"' + (", " + values if values else "")
                    functions.append(f"{identifier(name)}({', '.join(p_decls)}) -> {ret_thea}\n  {ind_fn}({call_args})")
                else:
                    intrinsic, _, _ = self.result_abi(result)
                    p_decls = [f"{tname}: {kind.thea}" for _, tname, kind in params]
                    call_args = f'"{name}", "{sig}"' + (", " + values if values else "")
                    functions.append(f"{identifier(name)}({', '.join(p_decls)}) -> {result.thea}\n  {intrinsic}({call_args})")
                manifest.append({
                    "c_name": name,
                    "thea_name": identifier(name),
                    "bridge": name,
                    "direct": True,
                    "arguments": [
                        {"name": pname, "thea": kind.thea, "c": kind.spelling, **({"callback": kind.callback} if kind.callback else {})}
                        for pname, _, kind in params
                    ],
                    "flattened_signature": sig,
                    "result": {"c": result.spelling, "thea": result.thea},
                })
                continue

            record_callbacks = sum(kind.callback_struct for _, _, kind in params)
            if record_callbacks and (tail is not None or record_callbacks > 1):
                raise BindingError(f"C bindings require a nonvariadic function with at most one struct callback: {name}")
            vector_count = sum(kind.kind == "vector" for _, _, kind in params)
            vector_call = result.kind == "vector" or vector_count > 0
            if vector_call:
                if tail is not None or "__attribute__" in clean_fn_qtype or vector_count > 2:
                    raise BindingError(f"--float4 requires nonvariadic default C ABI and at most two vector arguments: {name}")
                if result.kind not in ("void", "scalar", "pointer", "vector") or any(
                    kind.kind not in ("scalar", "pointer", "vector") for _, _, kind in params
                ):
                    raise BindingError(f"--float4 cannot mix vectors with records, callbacks or borrowed Strings: {name}")
            long_double_count = sum(kind.kind == "long-double" for _, _, kind in params)
            long_double_call = result.kind == "long-double" or long_double_count > 0
            if long_double_call:
                self.long_double_types.update(kind.spelling for _, _, kind in params if kind.kind == "long-double")
                if result.kind == "long-double":
                    self.long_double_types.add(result.spelling)
                if tail is not None or "__attribute__" in clean_fn_qtype or long_double_count > 2:
                    raise BindingError(f"--long-double requires nonvariadic default C ABI and at most two opaque arguments: {name}")
                if result.kind not in ("void", "scalar", "pointer", "long-double") or any(
                    kind.kind not in ("scalar", "pointer", "long-double") for _, _, kind in params
                ):
                    raise BindingError(f"--long-double cannot mix opaque values with records, vectors, callbacks or borrowed Strings: {name}")
            if len(params) > DIRECT_ARGUMENT_LIMIT:
                raise BindingError(f"C binding exceeds {DIRECT_ARGUMENT_LIMIT} wrapper parameters: {name}")
            leaves = []
            for pname, tname, kind in params:
                leaves += self.flatten(kind, pname, tname)
            if len(leaves) > BINDING_LEAF_LIMIT:
                raise BindingError(f"flattened C call exceeds {BINDING_LEAF_LIMIT} scalar values: {name}")
            packed = len(leaves) > DIRECT_ARGUMENT_LIMIT
            bridge = f"thea_bind_{self.module}_{name}"
            body, actuals, checks, stage, restores = [], [], [], [], []
            if vector_call or long_double_call:
                feature = "float4" if vector_call else "long double"
                if packed:
                    raise BindingError(f"{feature} exceeds {DIRECT_ARGUMENT_LIMIT} direct ABI leaves: {name}")
                prototype = ", ".join(kind.spelling for _, _, kind in params) or "void"
                c_functions.append(
                    f"typedef {result.spelling} (*{bridge}_verified_type)({prototype});\n"
                    f"_Static_assert(__builtin_types_compatible_p(__typeof__(&{name}), {bridge}_verified_type), "
                    f'"Thea {feature} prototype changed: {name}");\n'
                )
            if packed:
                if any(leaf.kind in ("string", "callback", "opaque-bytes") for leaf, _, _ in leaves):
                    raise BindingError(f"large C binding frames do not accept borrowed Strings, callbacks, or opaque bytes: {name}")
                definitions, stage = self.large_input_frame(bridge, leaves)
                c_functions.append(definitions)
                c_params = "void *thea_frame"
                body.append(f"    {bridge}_frame *thea_input = ({bridge}_frame *)thea_frame;")
                slots = [f"thea_input->a{i}" for i in range(len(leaves))]
            else:
                c_params = ", ".join(kind.flat + f" thea_a{index}" for index, (kind, _, _) in enumerate(leaves)) or "void"
                slots = [f"thea_a{i}" for i in range(len(leaves))]
            release = "    free(thea_frame);\n" if packed else ""
            for _, tname, kind in params:
                for arrays_path, length in self.array_lengths(kind, tname):
                    checks += [
                        f"  if len({arrays_path}) != {length}",
                        f'    abort("C binding {name}: {arrays_path} requires {length} elements")',
                    ]
            offset = 0
            thea_guarded = {}
            for pname, tname, kind in params:
                count = len(self.flatten(kind, pname, tname))
                if kind.kind == "record" and kind.record is not None and kind.record.opaque_bytes:
                    self.uses_opaque_memcpy = True
                    body += [
                        f"    {kind.spelling} thea_value{offset};",
                        f"    memcpy(&thea_value{offset}, {slots[offset]}, sizeof thea_value{offset});",
                    ]
                    actuals.append(f"thea_value{offset}")
                elif kind.kind == "record":
                    tagged_paths = list(self.tagged_paths(kind, "", tname))
                    if tagged_paths:
                        body += [
                            f"    {kind.spelling} thea_value{offset};",
                            f"    memset(&thea_value{offset}, 0, sizeof thea_value{offset});",
                        ]
                    else:
                        body.append(f"    {kind.spelling} thea_value{offset} = {{0}};")
                    c_guards, assignments = {}, []
                    for c_path, t_path, spec, tag in tagged_paths:
                        c_tag = f"thea_value{offset}{c_path}.{spec.tag}"
                        t_tag = f"{t_path}.{identifier(spec.tag)}"
                        for arm, value in spec.arms:
                            c_arm = f"{pname}{c_path}.{spec.field}.{arm}"
                            c_guards[c_arm] = f"{c_tag} == ({tag.spelling}){value}"
                            thea_guarded[c_arm] = f"{t_tag} == {tag.thea}({value})"
                    for index, (leaf, cpath, _) in enumerate(leaves[offset : offset + count], offset):
                        if leaf.kind == "opaque-bytes":
                            self.uses_opaque_memcpy = True
                            assignment = f"memcpy(&thea_value{offset}{cpath[len(pname):]}, {slots[index]}, sizeof thea_value{offset}{cpath[len(pname):]});"
                        else:
                            assignment = f"thea_value{offset}{cpath[len(pname):]} = ({leaf.spelling}){slots[index]};"
                        if cpath in c_guards:
                            assignments.append(f"    if ({c_guards[cpath]}) {assignment}")
                        else:
                            body.append("    " + assignment)
                    for c_path, _, spec, tag in tagged_paths:
                        self.reject_unknown_tag(
                            body,
                            f"thea_value{offset}{c_path}.{spec.tag}",
                            tag,
                            spec,
                            "".join(reversed(restores)) + release,
                        )
                    body.extend(assignments)
                    actuals.append(f"thea_value{offset}")
                elif kind.kind == "long-double":
                    args_str = ", ".join(slots[offset : offset + count])
                    body.append(f"    {kind.spelling} thea_value{offset} = {self.long_double_transport}_unpack({args_str});")
                    actuals.append(f"thea_value{offset}")
                elif kind.kind == "vector":
                    body.append(f"    {kind.spelling} thea_value{offset} = {{0}};")
                    for lane in range(kind.length):
                        value = slots[offset + lane]
                        body += [
                            f"    if (!({value} >= -FLT_MAX && {value} <= FLT_MAX)) {{",
                            f'        fputs("Thea C float4 {name}: {pname}[{lane}] is outside finite binary32 range\\n", stderr);',
                            "        abort();",
                            "    }",
                            f"    thea_value{offset}[{lane}] = (float){value};",
                        ]
                    actuals.append(f"thea_value{offset}")
                elif kind.callback_needs_adapter:
                    adapter = f"{bridge}_callback_{offset}"
                    if kind.callback_struct:
                        reader = f"{identifier(name)}_decode_{identifier(pname)}"
                        if reader in record_readers:
                            raise BindingError(f"generated struct callback reader name collision: {reader}")
                        c_adapter, thea_reader = self.struct_callback_adapter(adapter, kind, reader)
                        record_readers[reader] = thea_reader
                        c_functions.append(c_adapter)
                        assert kind.callback is not None
                        kind.callback["reader"] = reader
                        kind.callback["record_input"] = kind.callback_args[0].spelling
                    else:
                        c_functions.append(self.synchronous_callback_adapter(adapter, kind))
                    body.append(f"    {adapter}_type {adapter}_previous = {adapter}_target;")
                    body.append(f"    {adapter}_target = ({adapter}_type){slots[offset]};")
                    actuals.append(f"({slots[offset]} ? {adapter}_native : 0)")
                    restores.append(f"    {adapter}_target = {adapter}_previous;\n")
                else:
                    actuals.append(f"({kind.spelling}){slots[offset]}")
                offset += count
            release = "".join(reversed(restores)) + release
            for kind, cpath, tpath in leaves:
                if kind.minimum is not None:
                    assert kind.maximum is not None
                    if kind.thea == "Int":
                        low, high = str(kind.minimum), str(kind.maximum)
                    else:
                        low, high = f"{kind.thea}({kind.minimum})", f"{kind.thea}({kind.maximum})"
                    bounds = f"{tpath} < {low} or {tpath} > {high}"
                    if cpath in thea_guarded:
                        bounds = f"{thea_guarded[cpath]} and ({bounds})"
                    checks += [
                        f"  if {bounds}",
                        f'    abort("C binding {name}: {tpath} is outside {kind.spelling} range")',
                    ]
            invocation = name + "(" + ", ".join(actuals) + ")"
            signature = "".join(kind.code for kind, _, _ in leaves)
            values = ", ".join(tpath for _, _, tpath in leaves)
            call_args = (
                f'"{bridge}", "p", thea_frame'
                if packed
                else f'"{bridge}", "{signature}"' + (", " + values if values else "")
            )
            thea_body = [
                f"{identifier(name)}(" + ", ".join(tname + ": " + kind.thea for _, tname, kind in params) + ") -> " + result.thea
            ]
            thea_body += checks + stage
            if result.kind == "record" and result.record is not None and result.record.opaque_bytes:
                result_storage = result.spelling
                c_functions.append(
                    f"void *{bridge}({c_params}) {{\n"
                    + "\n".join(body)
                    + f"\n    {result_storage} thea_result = {invocation};\n{release}"
                    + f"    {result_storage} *thea_owned = malloc(sizeof *thea_owned);\n"
                    + "    if (!thea_owned) abort();\n"
                    + "    *thea_owned = thea_result;\n"
                    + "    return thea_owned;\n}\n"
                )
                thea_body.append(f"  thea_pointer = c_call_ptr({call_args})")
                thea_body.append(f"  thea_bytes = c_copy_bytes_from(thea_pointer, {result.record.byte_size})")
                thea_body.append("  _ = c_free(thea_pointer)")
                thea_body.append(f"  {result.record.thea}(thea_bytes)")
            elif result.kind in ("record", "vector", "long-double"):
                result_storage = result.spelling
                if result.kind == "long-double":
                    result_storage = self.long_double_transport
                    invocation = f"{result_storage}_pack({invocation})"
                result_guards, result_validation = {}, []
                for c_path, _, spec, tag in self.tagged_paths(result, "", ""):
                    self.reject_unknown_tag(result_validation, f"thea_result{c_path}.{spec.tag}", tag, spec)
                    for arm, value in spec.arms:
                        result_guards[f"{c_path}.{spec.field}.{arm}"] = (
                            f"(*(const {result.spelling} *)thea_pointer){c_path}.{spec.tag} != ({tag.spelling}){value}"
                        )
                validate = "".join(line + "\n" for line in result_validation)
                allocation_check = "    if (!thea_owned) abort();\n"
                if result.kind == "long-double":
                    allocation_check = (
                        '    if (!thea_owned) { fputs("Thea C long double: result allocation failed\\n", stderr); abort(); }\n'
                    )
                c_functions.append(
                    f"void *{bridge}({c_params}) {{\n"
                    + "\n".join(body)
                    + f"\n    {result_storage} thea_result = {invocation};\n{release}{validate}"
                    + f"    {result_storage} *thea_owned = malloc(sizeof *thea_owned);\n{allocation_check}"
                    + "    *thea_owned = thea_result;\n    return thea_owned;\n}\n"
                )
                thea_body.append(f"  thea_pointer = c_call_ptr({call_args})")
                field_values = {}
                for index, (leaf, cpath, _) in enumerate(self.flatten(result, "", "")):
                    accessor = bridge + f"_get_{index}"
                    if leaf.kind == "opaque-bytes" and leaf.record is not None:
                        c_functions.append(
                            f"void *{accessor}(void *thea_pointer) {{ return (void *)&((*(const {result_storage} *)thea_pointer){cpath}); }}\n"
                        )
                        name_expr = f"thea_field{index}"
                        thea_body.append(
                            f'  {name_expr} = c_copy_bytes_from(c_call_ptr("{accessor}", "p", thea_pointer), {leaf.record.byte_size})'
                        )
                        field_values[cpath] = name_expr
                    else:
                        intrinsic, c_result, _ = self.result_abi(leaf)
                        value = f"(*(const {result_storage} *)thea_pointer){cpath}"
                        cast = "(void *)(uintptr_t)" if leaf.code == "p" else "(" + c_result + ")"
                        guard = f"if ({result_guards[cpath]}) return ({c_result})0; " if cpath in result_guards else ""
                        c_functions.append(f"{c_result} {accessor}(void *thea_pointer) {{ {guard}return {cast}{value}; }}\n")
                        name_expr = f"thea_field{index}"
                        thea_body.append(f"  {name_expr} = " + self.conversion(leaf, f'{intrinsic}("{accessor}", "p", thea_pointer)'))
                        field_values[cpath] = name_expr
                thea_body.append('  c_call_void("free", "p", thea_pointer)')
                thea_body.append("  " + self.construct_thea(result, field_values))
            else:
                intrinsic, c_result, _ = self.result_abi(result)
                cast = "(void *)(uintptr_t)" if result.code == "p" else "(" + c_result + ")"
                if result.kind == "void":
                    final = f"    {invocation};" + ("\n" + release.rstrip() if release else "")
                elif release:
                    final = f"    {c_result} thea_result = {cast}{invocation};\n{release}    return thea_result;"
                else:
                    final = f"    return {cast}{invocation};"
                c_functions.append(f"{c_result} {bridge}({c_params}) {{\n" + "\n".join(body) + "\n" + final + "\n}\n")
                thea_body.append("  " + self.conversion(result, f"{intrinsic}({call_args})"))
            functions.append("\n".join(thea_body))
            manifest.append({
                "c_name": name,
                "thea_name": identifier(name),
                "bridge": bridge,
                "direct": False,
                "arguments": [
                    {"name": pname, "thea": kind.thea, "c": kind.spelling, **({"callback": kind.callback} if kind.callback else {})}
                    for pname, _, kind in params
                ],
                "flattened_signature": signature,
                **({"input_transport": "frame"} if packed else {}),
                **({"variadic_tail": list(tail)} if tail is not None else {}),
                "result": {"c": result.spelling, "thea": result.thea},
            })

        unused_unions = {
            f"{record}.{fld}"
            for record, fields in self.tagged_unions.items()
            for fld in fields
            if (record, fld) not in self.tagged_unions_seen
        }
        if unused_unions:
            raise BindingError("unused --tagged-union: " + ", ".join(sorted(unused_unions)))
        if self.long_double_opt_in and not self.long_double_used:
            raise BindingError("unused --long-double")
        unused_vectors = self.float4_opt_in - self.float4_used
        if unused_vectors:
            raise BindingError("unused --float4: " + ", ".join(sorted(unused_vectors)))
        unused_callbacks = synchronous_callbacks - used_synchronous_callbacks
        if unused_callbacks:
            raise BindingError("unused --synchronous-callback: " + ", ".join(sorted(unused_callbacks)))
        unused = self.strings - self.string_parameters_seen
        if unused:
            raise BindingError("unused --string-parameter: " + ", ".join(sorted(unused)))

        public_names = [record.thea for record in self.used_records] + [identifier(name) for name in names] + list(record_readers)
        if self.long_double_used:
            public_names.append("C_LongDouble")
        if len(set(public_names)) != len(public_names):
            raise BindingError("generated Thea declarations have a name collision")
        taken_names = set(public_names) | THEA_WORDS | THEA_BUILTINS

        # Extract enum constants and #define constants.
        constant_lines: list[str] = []
        constants_manifest: dict[str, int | float] = {}
        if self.emit_constants:
            known_const: dict[str, int | float] = {}
            for einfo in self.header_enums:
                for cname, cval in einfo.constants:
                    known_const[cname] = cval
                    tconst = identifier(cname)
                    if tconst not in taken_names:
                        taken_names.add(tconst)
                        constant_lines.append(f"{tconst} = {format_thea_constant(cval)}")
                        constants_manifest[tconst] = cval
            for dname, dval in extract_header_defines(self.header, known_const):
                tconst = identifier(dname)
                if tconst not in taken_names:
                    taken_names.add(tconst)
                    constant_lines.append(f"{tconst} = {format_thea_constant(dval)}")
                    constants_manifest[tconst] = dval

        # Emit layout constants + typed foreign-memory accessors for structs & unions.
        layout_blocks, layout_c_asserts, layout_manifest = self._emit_layout_helpers(taken_names)

        # Emit typed c_call_indirect_* helpers for PFN_* function-pointer typedefs.
        pfn_helpers = self._emit_pfn_indirect_helpers(taken_names)

        records = []
        for record in self.used_records:
            if record.opaque_bytes:
                records.append(f"class {record.thea}\n  bytes: Array[U8]")
            else:
                records.append(
                    "class "
                    + record.thea
                    + "\n"
                    + "\n".join("  " + tname + ": " + kind.thea for _, tname, kind in record.fields)
                )

        comment = "// Generated by thea bind-c (FFI v2). Raw pointers and callback lifetimes follow docs/language/ffi.md.\n"
        if self.long_double_used:
            exports = ["export opaque C_LongDouble"]
            exports += ["export " + name for name in public_names if name != "C_LongDouble"]
            comment += "\n".join(exports) + "\n\n"
            records.insert(0, "class C_LongDouble\n  significand: U64\n  exponent: I32\n  negative: I32")

        sections: list[str] = []
        if constant_lines:
            sections.append("\n".join(constant_lines))
        sections += records + layout_blocks + functions + pfn_helpers + list(record_readers.values())
        thea = comment + "\n\n".join(sections) + "\n"

        include = "#include " + json.dumps(str(self.header)) + "\n#include <stddef.h>\n#include <stdint.h>\n#include <stdlib.h>\n\n"
        if used_synchronous_callbacks or self.float4_used or self.long_double_used:
            include += "#include <float.h>\n"
        if self.long_double_used:
            include += "#include <math.h>\n"
        if self.tagged_unions_seen or self.uses_opaque_memcpy:
            include += "#include <string.h>\n"
        if used_synchronous_callbacks or self.tagged_unions_seen or self.float4_used or self.long_double_used:
            include += "#include <stdio.h>\n\n"
        if record_readers:
            include += "extern uint64_t thea_c_callback_record_token(void);\n\n"
        enum_guards = "".join(
            f'_Static_assert(_Generic(({name})0, {kind}: 1, default: 0), "Thea enum ABI changed: {name}");\n'
            for name, kind in sorted(self.enum_abi.items())
        )
        layout_guards = ("\n".join(layout_c_asserts) + "\n") if layout_c_asserts else ""
        c_source = (
            "/* Generated C ABI adapter & layout verification; application code remains native Thea. */\n"
            + include
            + enum_guards
            + layout_guards
            + self.signed_bitfield_guards()
            + self.float4_guards()
            + self.long_double_guards()
            + "\n".join(c_functions)
        )
        details: dict = {
            "data_model": "LLP64" if self.long_bits == 32 else "LP64",
            "functions": manifest,
            "records": [{"c": record.c_name, "thea": record.thea} for record in self.used_records],
        }
        if layout_manifest:
            details["layouts"] = layout_manifest
        if constants_manifest:
            details["constants_count"] = len(constants_manifest)
        if pfn_helpers:
            details["pfn_helpers_count"] = len(pfn_helpers)
        if self.enum_abi:
            details["enum_abi"] = self.enum_abi
        if self.long_double_used:
            details["long_double"] = {"c_format": "binary80", "thea": "C_LongDouble", "finite_only": True}
        if self.float4_used:
            details["float4"] = {"types": sorted(self.float4_used), "lanes": 4, "c_element": "float"}
        if self.signed_bitfields:
            details["signed_bitfields"] = [
                {"record": owner, "field": fld, "width": width}
                for (owner, fld), width in sorted(self.signed_bitfields.items())
            ]
        if self.tagged_unions_seen:
            details["tagged_unions"] = [
                {
                    "struct": owner,
                    "discriminator": spec.tag,
                    "field": fld,
                    "values": {str(value): arm for arm, value in spec.arms},
                }
                for owner, mappings in sorted(self.tagged_unions.items())
                for fld, spec in sorted(mappings.items())
            ]
        return thea, c_source, details


def is_supported_target(target: str) -> bool:
    t = target.lower()
    if t.startswith(("arm64-", "aarch64-")) and ("apple" in t or "darwin" in t or "linux" in t):
        return True
    if t.startswith("x86_64-") and ("linux" in t or "windows" in t or "mingw" in t or "msvc" in t or "win32" in t):
        return True
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("header", type=Path)
    parser.add_argument("output", type=Path, help="directory for the generated module, adapter and manifest")
    parser.add_argument("--module", default="bindings", help="generated Thea module/file name (default: bindings)")
    parser.add_argument("--target", help="target triple or alias (windows-x86_64, linux-x86_64, linux-arm64, macos-arm64)")
    parser.add_argument("--function", action="append", default=[], help="select an explicit C function; repeatable (default: all functions in header)")
    parser.add_argument("--string-parameter", action="append", default=[], metavar="FUNCTION:PARAMETER", help="borrow a const char * parameter as a temporary Thea String")
    parser.add_argument("--varargs-tail", action="append", default=[], metavar="FUNCTION:TYPE[,TYPE...]", help="bind one declared variadic call shape with explicit C default-promoted tail types")
    parser.add_argument("--synchronous-callback", action="append", default=[], metavar="FUNCTION:PARAMETER", help="adapt a float or narrow C callback guaranteed not to escape or cross threads")
    parser.add_argument("--tagged-union", action="append", default=[], metavar="STRUCT:TAG:FIELD:VALUE=ARM[,VALUE=ARM...]", help="adapt a named union field using an explicit mapping from integer sibling discriminator to active arm")
    parser.add_argument("--float4", action="append", default=[], metavar="TYPE", help="opt in a named C four-lane float vector typedef on Linux x86_64")
    parser.add_argument("--long-double", action="store_true", help="opt in exact finite opaque binary80 values on Linux x86_64")
    parser.add_argument("--indirect", action="store_true", help="emit c_call_indirect_* wrappers for direct functions instead of direct c_call_*")
    parser.add_argument("--force-shims", action="store_true", help="always emit C adapter shim wrappers instead of direct c_call_*")
    parser.add_argument("--no-constants", action="store_true", help="do not extract enum and #define constants")
    parser.add_argument("--no-layout-helpers", action="store_true", help="do not emit C-layout offset constants and foreign-memory accessors")
    parser.add_argument("--clang", help="Clang executable (default: SDK Clang on macOS, clang / LLVM on Windows/Linux)")
    parser.add_argument("--clang-arg", action="append", default=[], help="extra Clang target/include/define argument; use --clang-arg=-I/path")
    parser.add_argument("--emit-only", action="store_true", help="emit sources without compiling the adapter object")
    args = parser.parse_args()
    try:
        if identifier(args.module) != args.module or args.module.startswith("_"):
            raise BindingError("--module must be a nonreserved ASCII identifier beginning with a letter")
        header = args.header.resolve(strict=True)
        if not header.is_file():
            raise BindingError("header must be a regular file")
        clang = args.clang or find_default_clang()
        if not clang:
            raise BindingError("Clang is required for C header parsing and ABI adapters")
        sdk = []
        if platform.system() == "Darwin" and not os.environ.get("SDKROOT") and not args.target:
            sdk = ["-isysroot", run(["xcrun", "--sdk", "macosx", "--show-sdk-path"]).strip()]
        forbidden = ("-o", "-c", "-S", "-E", "-emit-llvm", "-Xclang", "-Xlinker", "-load", "-fplugin")
        if any(value in forbidden or any(value.startswith(flag + "=") for flag in forbidden) for value in args.clang_arg):
            raise BindingError("--clang-arg may not override output modes or load compiler plugins")
        target_flags: list[str] = []
        if args.target:
            triple = TARGET_ALIASES.get(args.target.lower(), args.target)
            target_flags = ["-target", triple]
        flags = ["-std=c11", *target_flags, *sdk, *args.clang_arg]
        target = run([clang, *target_flags, *args.clang_arg, "-dumpmachine"]).strip()
        if not is_supported_target(target):
            raise BindingError(
                f"C bindings require a supported 64-bit Thea target (Windows x86_64, Linux x86_64/ARM64, macOS ARM64), got: {target}"
            )
        strict_feature = "--float4" if args.float4 else ("--long-double" if args.long_double else "")
        if strict_feature and not (target.startswith("x86_64-") and "linux" in target):
            raise BindingError(f"{strict_feature} requires a Linux x86_64 target")
        unsafe_fp = {
            "-Ofast", "-ffast-math", "-ffinite-math-only", "-fno-signed-zeros",
            "-funsafe-math-optimizations", "-fno-honor-infinities", "-fno-honor-nans",
            "-fassociative-math", "-freciprocal-math", "-mno-sse", "-mno-sse2",
        }
        if strict_feature and any(
            value in unsafe_fp
            or value.startswith(("-ffp-model=fast", "-ffp-model=aggressive"))
            or (value.startswith("-fdenormal-fp-math") and value.split("=")[-1] != "ieee")
            for value in args.clang_arg
        ):
            raise BindingError(f"{strict_feature} requires flags that preserve strict IEEE floating-point semantics")
        if len(args.float4) != len(set(args.float4)):
            raise BindingError("duplicate --float4 selection")
        macros = run([clang, *flags, "-dM", "-E", "-x", "c", "-"], input="")
        if "#define __SIZEOF_POINTER__ 8" not in macros:
            raise BindingError("C bindings require a 64-bit pointer target")
        if "#define __SIZEOF_LONG__ 4" in macros:
            long_bits = 32
        elif "#define __SIZEOF_LONG__ 8" in macros:
            long_bits = 64
        else:
            raise BindingError("C bindings require a 64-bit LP64 or LLP64 target")
        is_msvc = "msvc" in target.lower()
        short_enums = "-fshort-enums" in args.clang_arg
        ast_command = [clang, *flags, "-x", "c", "-Xclang", "-ast-dump=json", "-fsyntax-only", str(header)]
        ast_text = run(ast_command)
        generator = Generator(
            json.loads(ast_text),
            header,
            args.module,
            set(args.string_parameter),
            "#define __CHAR_UNSIGNED__" in macros,
            enum_probe=None,
            tagged_unions=declared_tagged_unions(args.tagged_union),
            float4_types=set(args.float4),
            long_double=args.long_double,
            long_bits=long_bits,
            is_msvc=is_msvc,
            short_enums=short_enums,
            target=target,
            direct_calls=not args.force_shims,
            emit_constants=not args.no_constants,
            emit_layout_helpers=not args.no_layout_helpers,
            indirect_wrappers=args.indirect,
        )
        if len(args.synchronous_callback) != len(set(args.synchronous_callback)):
            raise BindingError("duplicate --synchronous-callback selection")
        thea, c_source, details = generator.generate(
            args.function,
            declared_variadic_tails(args.varargs_tail),
            set(args.synchronous_callback),
        )
        if args.emit_only and (generator.signed_bitfields or generator.float4_used or generator.long_double_used):
            run([clang, *flags, "-Wall", "-Wextra", "-Werror", "-x", "c", "-fsyntax-only", "-"], input=c_source)
        output = args.output.resolve()
        output.mkdir(parents=True, exist_ok=True)
        filenames = [args.module + suffix for suffix in (".thea", ".c", ".o", ".json")]
        for filename in filenames:
            destination = output / filename
            if destination.resolve() == header or (destination.exists() and os.path.samefile(destination, header)):
                raise BindingError("generated output would replace the input header")
        manifest = {
            "format": "thea-c-bindings-2",
            "header": str(header),
            "header_sha256": hashlib.sha256(header.read_bytes()).hexdigest(),
            "clang": run([clang, "--version"]).splitlines()[0],
            "target": target,
            "clang_arguments": flags,
            "compiled": not args.emit_only,
            **details,
        }
        with tempfile.TemporaryDirectory(prefix=".thea-bind-", dir=output) as staging:
            stage = Path(staging)
            (stage / filenames[0]).write_text(thea, encoding="utf-8")
            (stage / filenames[1]).write_text(c_source, encoding="utf-8")
            if not args.emit_only:
                run(
                    [
                        clang, *flags, "-O2", "-fno-fast-math", "-Wall", "-Wextra", "-Werror",
                        "-c", str(stage / filenames[1]), "-o", str(stage / filenames[2]),
                    ]
                )
            manifest["generated_sha256"] = {
                name: hashlib.sha256((stage / name).read_bytes()).hexdigest()
                for name in filenames[:3]
                if (stage / name).exists()
            }
            (stage / filenames[3]).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
            for filename in filenames:
                if (stage / filename).exists():
                    os.replace(stage / filename, output / filename)
        print(output / filenames[0])
        if not args.emit_only:
            print(output / filenames[2])
        return 0
    except (BindingError, OSError, ValueError, json.JSONDecodeError) as error:
        print(f"thea bind-c: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
