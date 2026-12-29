"""LLDB pretty-printers, synthetic child providers, and `thea-inspect` for Thea.

Matches the exact C11 binary layouts in
`src/compiler/codegen/llvm/runtime/thea_llvm_runtime.c`:
  - `TheaLlvmString` (alias `TheaLlvmStr`): `{ i64 length, char *data }`
    (plus safe bounded traversal if a lazy concat rope node has `data == NULL`)
  - `TheaLlvmList`:  `{ i64 length, uint64_t *items, left *, right * }`
    (flat lists, zero-copy slice views, and lazy `+` concat ropes / DAGs)
  - `TheaLlvmArray`: `{ i64 length, void *data, i32 elem_kind, i32 elem_size }`
    (decodes all 18 `THEA_LL_ELEM_*` packed element kinds)
  - `TheaLlvmObj`:   `{ i64 tag, i64 field_count, uint64_t fields[field_count] }`

Usage inside LLDB:
  (lldb) command script import tools/debug/thea_lldb.py
  (lldb) frame variable
  (lldb) thea-inspect $x0
  (lldb) thea-inspect --list $x2
"""

from __future__ import annotations

import re
import shlex
import struct
from typing import Any

try:
    import lldb  # type: ignore
except ImportError:  # pragma: no cover - allows standalone py_compile / unit import
    lldb = None  # type: ignore

MAX_STR_PREVIEW = 256
MAX_CHILDREN = 64
MAX_SUMMARY_ITEMS = 16
MAX_ROPE_DEPTH = 512
MAX_ROPE_NODES = 2048
MAX_REASONABLE_LEN = 100_000_000
MAX_ADDR = (1 << 64) - 1

# Matches `enum TheaLlvmElemKind` in `thea_llvm_runtime.c`.
# Maps elem_kind -> (display_name, expected_elem_size, fmt_kind, lldb_basic_type_name)
ELEM_KINDS: dict[int, tuple[str, int, str, str | None]] = {
    0: ("F64", 8, "d", "double"),
    1: ("F32", 4, "f", "float"),
    2: ("U8", 1, "B", "uint8_t"),
    3: ("I8", 1, "b", "int8_t"),
    4: ("U16", 2, "H", "uint16_t"),
    5: ("I16", 2, "h", "int16_t"),
    6: ("U32", 4, "I", "uint32_t"),
    7: ("I32", 4, "i", "int32_t"),
    8: ("U64", 8, "Q", "uint64_t"),
    9: ("I64", 8, "q", "int64_t"),
    10: ("Int", 8, "q", "int64_t"),
    11: ("Bool", 1, "bool", "bool"),
    12: ("Ptr", 8, "ptr", "void"),
    13: ("F32x4", 16, "4f", None),
    14: ("F32x8", 32, "8f", None),
    15: ("F64x4", 32, "4d", None),
    16: ("I32x4", 16, "4i", None),
    17: ("Struct", 0, "bytes", None),
}

_SIMPLE_ESCAPES = {
    0x00: r"\0",
    0x07: r"\a",
    0x08: r"\b",
    0x09: r"\t",
    0x0A: r"\n",
    0x0D: r"\r",
    0x22: r"\"",
    0x5C: r"\\",
}


def escape_thea_bytes(raw: bytes) -> str:
    """Format raw UTF-8/binary bytes safely as a double-quoted literal body."""
    out: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        b = raw[i]
        esc = _SIMPLE_ESCAPES.get(b)
        if esc is not None:
            out.append(esc)
            i += 1
        elif 0x20 <= b <= 0x7E:
            out.append(chr(b))
            i += 1
        elif b < 0x20 or b == 0x7F:
            out.append(f"\\x{b:02x}")
            i += 1
        else:
            # Attempt to decode one valid multi-byte UTF-8 scalar.
            seq_len = 0
            if 0xC2 <= b <= 0xDF:
                seq_len = 2
            elif 0xE0 <= b <= 0xEF:
                seq_len = 3
            elif 0xF0 <= b <= 0xF4:
                seq_len = 4
            if seq_len and i + seq_len <= n:
                chunk = raw[i : i + seq_len]
                try:
                    ch = chunk.decode("utf-8")
                    if ch.isprintable():
                        out.append(ch)
                        i += seq_len
                        continue
                except UnicodeDecodeError:
                    pass
            out.append(f"\\x{b:02x}")
            i += 1
    return "".join(out)


def _byte_order_prefix(process: Any) -> str:
    if lldb is not None and process is not None and process.IsValid():
        if process.GetByteOrder() == lldb.eByteOrderBig:
            return ">"
    return "<"


def _read_bytes(process: Any, addr: int, size: int) -> bytes | None:
    if process is None or not process.IsValid():
        return None
    if addr <= 0 or addr > MAX_ADDR or (lldb is not None and addr == lldb.LLDB_INVALID_ADDRESS):
        return None
    if size == 0:
        return b""
    if size < 0 or size > 4 * 1024 * 1024 or addr + size > (1 << 64):
        return None
    try:
        err = lldb.SBError()
        data = process.ReadMemory(addr, size, err)
        if err.Fail() or data is None or len(data) != size:
            return None
        return bytes(data)
    except Exception:
        return None


def _read_struct(process: Any, addr: int, fmt: str) -> tuple[Any, ...] | None:
    sz = struct.calcsize(fmt)
    raw = _read_bytes(process, addr, sz)
    if raw is None:
        return None
    return struct.unpack(fmt, raw)


def _non_synthetic(valobj: Any) -> Any:
    if hasattr(valobj, "GetNonSyntheticValue"):
        ns = valobj.GetNonSyntheticValue()
        if ns and ns.IsValid():
            return ns
    return valobj


def _struct_address(valobj: Any) -> tuple[int, bool]:
    """Return `(addr, is_null_ptr)` for either `T`, `T *`, or `T &` SBValue."""
    if valobj is None or not valobj.IsValid():
        return 0, False
    try:
        ns = _non_synthetic(valobj)
        ty = ns.GetType() if hasattr(ns, "GetType") else None
        is_ptr_or_ref = ns.TypeIsPointerType() or (
            ty is not None and hasattr(ty, "IsReferenceType") and ty.IsReferenceType()
        )
        if is_ptr_or_ref:
            addr = ns.GetValueAsUnsigned(0)
            return addr, (addr == 0)
        addr = ns.GetLoadAddress()
        if lldb is not None and addr == lldb.LLDB_INVALID_ADDRESS:
            return 0, False
        return addr, False
    except Exception:
        return 0, False


def _read_string_value(
    process: Any,
    addr: int,
    *,
    max_bytes: int = MAX_STR_PREVIEW,
) -> dict[str, Any]:
    """Read a flat, sliced, or lazy-rope TheaLlvmString safely with cycle/depth bounds."""
    bo = _byte_order_prefix(process)
    hdr = _read_struct(process, addr, f"{bo}qQ")
    if hdr is None:
        return {"error": f"<unreadable TheaLlvmString at {addr:#x}>"}
    length, data_ptr = hdr
    if length < 0 or length > MAX_REASONABLE_LEN:
        return {"error": f"<invalid TheaLlvmString len={length}>"}
    if length == 0:
        return {"bytes": b"", "length": 0, "truncated": False, "is_rope": False}
    if data_ptr != 0:
        want = min(length, max_bytes)
        raw = _read_bytes(process, data_ptr, want)
        if raw is None:
            return {"error": f"<unreadable TheaLlvmString data={data_ptr:#x} len={length}>"}
        return {
            "bytes": raw,
            "length": length,
            "truncated": length > want,
            "is_rope": False,
        }

    # `data == NULL` with `length > 0`: safely check for a lazy concat rope
    # `{ i64 length, char *data, node *left, node *right }` with strict invariants.
    ext = _read_struct(process, addr + 16, f"{bo}QQ")
    if ext is None:
        return {"error": f"<invalid TheaLlvmString len={length} data=NULL>"}
    if ext[0] == addr or ext[1] == addr:
        return {"error": f"<cyclic TheaLlvmString rope at {addr:#x}>"}
    if ext[0] == 0 or ext[1] == 0:
        return {"error": f"<invalid TheaLlvmString len={length} data=NULL>"}
    left_hdr = _read_struct(process, ext[0], f"{bo}qQ")
    right_hdr = _read_struct(process, ext[1], f"{bo}qQ")
    if (
        left_hdr is None
        or right_hdr is None
        or left_hdr[0] < 0
        or right_hdr[0] < 0
        or left_hdr[0] + right_hdr[0] != length
    ):
        return {"error": f"<invalid TheaLlvmString len={length} data=NULL>"}

    buf = bytearray()
    # Explicit iterative DFS enter/exit stack + single `on_path` set: O(depth) memory,
    # catches all cycles (self, 2-node, deep) while permitting valid shared DAGs (`a + a`).
    stack: list[tuple[int, int, bool]] = [(addr, 0, False)]
    on_path: set[int] = set()
    nodes_visited = 0
    truncated = False

    while stack and len(buf) < max_bytes:
        node_addr, depth, is_exit = stack.pop()
        if is_exit:
            on_path.discard(node_addr)
            continue
        if node_addr in on_path:
            return {"error": f"<cyclic TheaLlvmString rope at {node_addr:#x}>"}
        if depth > MAX_ROPE_DEPTH or nodes_visited >= MAX_ROPE_NODES:
            truncated = True
            break
        nodes_visited += 1
        nh = _read_struct(process, node_addr, f"{bo}qQ")
        if nh is None or nh[0] < 0 or nh[0] > MAX_REASONABLE_LEN:
            return {"error": f"<corrupt TheaLlvmString rope node at {node_addr:#x}>"}
        nlen, ndata = nh
        if nlen == 0:
            continue
        if ndata != 0:
            rem = max_bytes - len(buf)
            take = min(nlen, rem)
            chunk = _read_bytes(process, ndata, take)
            if chunk is None:
                return {"error": f"<unreadable rope leaf data={ndata:#x}>"}
            buf.extend(chunk)
            if take < nlen:
                truncated = True
                break
        else:
            children = _read_struct(process, node_addr + 16, f"{bo}QQ")
            if children is None or (children[0] == 0 and children[1] == 0):
                return {"error": f"<corrupt TheaLlvmString rope node at {node_addr:#x}>"}
            on_path.add(node_addr)
            stack.append((node_addr, depth, True))
            if children[1] != 0:
                stack.append((children[1], depth + 1, False))
            if children[0] != 0:
                stack.append((children[0], depth + 1, False))

    if len(buf) < length:
        truncated = True
    return {"bytes": bytes(buf), "length": length, "truncated": truncated, "is_rope": True}


def _read_list_value(
    process: Any,
    addr: int,
    *,
    max_items: int = MAX_CHILDREN,
) -> dict[str, Any]:
    """Read a flat, sliced, or lazy `+` concat rope TheaLlvmList safely."""
    bo = _byte_order_prefix(process)
    hdr = _read_struct(process, addr, f"{bo}qQQQ")
    if hdr is None:
        return {"error": f"<unreadable TheaLlvmList at {addr:#x}>"}
    length, items_ptr, left_ptr, right_ptr = hdr
    if length < 0 or length > MAX_REASONABLE_LEN:
        return {"error": f"<invalid TheaLlvmList len={length}>"}
    if length == 0:
        return {"items": [], "length": 0, "truncated": False, "is_rope": False}

    if items_ptr != 0:
        want = min(length, max_items)
        raw = _read_bytes(process, items_ptr, want * 8)
        if raw is None:
            return {"error": f"<unreadable TheaLlvmList items={items_ptr:#x} len={length}>"}
        vals = list(struct.unpack(f"{bo}{want}Q", raw))
        return {
            "items": vals,
            "length": length,
            "truncated": length > want,
            "is_rope": False,
        }

    # Lazy `+` concat rope (`items == NULL`): left-to-right bounded traversal.
    if left_ptr == 0 and right_ptr == 0:
        return {"error": f"<invalid TheaLlvmList len={length} items=NULL left=NULL right=NULL>"}

    vals: list[int] = []
    stack: list[tuple[int, int, bool]] = [(addr, 0, False)]
    on_path: set[int] = set()
    nodes_visited = 0
    truncated = False

    while stack and len(vals) < max_items:
        node_addr, depth, is_exit = stack.pop()
        if is_exit:
            on_path.discard(node_addr)
            continue
        if node_addr in on_path:
            return {"error": f"<cyclic TheaLlvmList rope at {node_addr:#x}>"}
        if depth > MAX_ROPE_DEPTH or nodes_visited >= MAX_ROPE_NODES:
            truncated = True
            break
        nodes_visited += 1
        nh = _read_struct(process, node_addr, f"{bo}qQQQ")
        if nh is None or nh[0] < 0 or nh[0] > MAX_REASONABLE_LEN:
            return {"error": f"<corrupt TheaLlvmList rope node at {node_addr:#x}>"}
        nlen, nitems, nleft, nright = nh
        if nlen == 0:
            continue
        if nitems != 0:
            rem = max_items - len(vals)
            take = min(nlen, rem)
            raw = _read_bytes(process, nitems, take * 8)
            if raw is None:
                return {"error": f"<unreadable rope leaf items={nitems:#x}>"}
            vals.extend(struct.unpack(f"{bo}{take}Q", raw))
            if take < nlen:
                truncated = True
                break
        else:
            if nleft == 0 and nright == 0:
                return {"error": f"<corrupt TheaLlvmList rope node at {node_addr:#x}>"}
            on_path.add(node_addr)
            stack.append((node_addr, depth, True))
            if nright != 0:
                stack.append((nright, depth + 1, False))
            if nleft != 0:
                stack.append((nleft, depth + 1, False))

    if len(vals) < length:
        truncated = True
    return {"items": vals, "length": length, "truncated": truncated, "is_rope": True}


def _decode_array_elem(raw: bytes, elem_kind: int, bo: str) -> str:
    spec = ELEM_KINDS.get(elem_kind)
    if spec is None:
        return "0x" + raw.hex()
    _, expected_sz, fmt_kind, _ = spec
    if expected_sz != 0 and len(raw) != expected_sz:
        return "0x" + raw.hex()
    if fmt_kind == "d":
        val = struct.unpack(f"{bo}d", raw)[0]
        return f"{val:.17g}"
    if fmt_kind == "f":
        val = struct.unpack(f"{bo}f", raw)[0]
        return f"{val:.9g}"
    if fmt_kind == "bool":
        return "true" if (raw and raw[0] != 0) else "false"
    if fmt_kind == "ptr":
        val = struct.unpack(f"{bo}Q", raw)[0]
        return f"{val:#x}"
    if fmt_kind in ("4f", "8f"):
        vals = struct.unpack(f"{bo}{fmt_kind}", raw)
        return "(" + ", ".join(f"{v:.9g}" for v in vals) + ")"
    if fmt_kind == "4d":
        vals = struct.unpack(f"{bo}4d", raw)
        return "(" + ", ".join(f"{v:.17g}" for v in vals) + ")"
    if fmt_kind == "4i":
        vals = struct.unpack(f"{bo}4i", raw)
        return "(" + ", ".join(str(v) for v in vals) + ")"
    if fmt_kind == "bytes":
        return "0x" + raw.hex()
    val = struct.unpack(f"{bo}{fmt_kind}", raw)[0]
    return str(val)


def _read_array_value(
    process: Any,
    addr: int,
    *,
    max_items: int = MAX_CHILDREN,
) -> dict[str, Any]:
    bo = _byte_order_prefix(process)
    hdr = _read_struct(process, addr, f"{bo}qQii")
    if hdr is None:
        return {"error": f"<unreadable TheaLlvmArray at {addr:#x}>"}
    length, data_ptr, elem_kind, elem_size = hdr
    if length < 0 or length > MAX_REASONABLE_LEN or elem_size <= 0 or elem_size > 65536:
        return {
            "error": f"<invalid TheaLlvmArray len={length} kind={elem_kind} elem_size={elem_size}>"
        }
    spec = ELEM_KINDS.get(elem_kind)
    kind_name = spec[0] if spec else f"Kind({elem_kind})"
    if spec is not None and spec[1] != 0 and elem_size != spec[1]:
        return {
            "error": (
                f"<invalid TheaLlvmArray[{kind_name}] elem_size={elem_size} expected={spec[1]}>"
            )
        }
    if length == 0:
        return {
            "length": 0,
            "data_ptr": data_ptr,
            "elem_kind": elem_kind,
            "kind_name": kind_name,
            "elem_size": elem_size,
            "items": [],
            "truncated": False,
        }
    if data_ptr == 0:
        return {"error": f"<invalid TheaLlvmArray[{kind_name}] len={length} data=NULL>"}
    want = min(length, max_items)
    raw = _read_bytes(process, data_ptr, want * elem_size)
    if raw is None:
        return {"error": f"<unreadable TheaLlvmArray[{kind_name}] data={data_ptr:#x} len={length}>"}
    items = [
        _decode_array_elem(raw[i * elem_size : (i + 1) * elem_size], elem_kind, bo)
        for i in range(want)
    ]
    return {
        "length": length,
        "data_ptr": data_ptr,
        "elem_kind": elem_kind,
        "kind_name": kind_name,
        "elem_size": elem_size,
        "items": items,
        "truncated": length > want,
    }


def _read_obj_value(
    process: Any,
    addr: int,
    *,
    max_fields: int = MAX_CHILDREN,
) -> dict[str, Any]:
    bo = _byte_order_prefix(process)
    hdr = _read_struct(process, addr, f"{bo}qq")
    if hdr is None:
        return {"error": f"<unreadable TheaLlvmObj at {addr:#x}>"}
    tag, field_count = hdr
    if field_count < 0 or field_count > 10_000:
        return {"error": f"<invalid TheaLlvmObj tag={tag} field_count={field_count}>"}
    want = min(field_count, max_fields)
    fields: list[int] = []
    if want > 0:
        raw = _read_bytes(process, addr + 16, want * 8)
        if raw is None:
            return {"error": f"<unreadable TheaLlvmObj fields at {addr + 16:#x}>"}
        fields = list(struct.unpack(f"{bo}{want}Q", raw))
    return {
        "tag": tag,
        "field_count": field_count,
        "fields": fields,
        "truncated": field_count > want,
    }


def _u64_to_i64(val: int) -> int:
    return val - (1 << 64) if val >= (1 << 63) else val


def _format_list_elem(process: Any, raw_u64: int, elem_mode: str, bo: str) -> str:
    if elem_mode == "u64":
        return str(raw_u64)
    if elem_mode == "ptr":
        return f"{raw_u64:#x}"
    if elem_mode == "f64":
        val = struct.unpack(f"{bo}d", struct.pack(f"{bo}Q", raw_u64))[0]
        return f"{val:.17g}"
    if elem_mode == "str":
        if raw_u64 == 0:
            return "NULL"
        info = _read_string_value(process, raw_u64, max_bytes=64)
        if "error" in info:
            return info["error"]
        esc = escape_thea_bytes(info["bytes"])
        return f'"{esc}..."' if info["truncated"] else f'"{esc}"'
    return str(_u64_to_i64(raw_u64))


def _format_string_info(info: dict[str, Any], *, prefix: str = "") -> str:
    if "error" in info:
        return info["error"]
    esc = escape_thea_bytes(info["bytes"])
    body = f'"{esc}..."' if info["truncated"] else f'"{esc}"'
    tags: list[str] = [f"len={info['length']}"]
    if info["is_rope"]:
        tags.append("rope")
    if info["truncated"]:
        tags.append("truncated")
    tag_str = ", ".join(tags)
    if prefix:
        return f"{prefix}({tag_str}) {body}"
    return f"{body} ({tag_str})"


def _format_list_info(
    process: Any,
    info: dict[str, Any],
    *,
    elem_mode: str = "i64",
    preview_limit: int = MAX_SUMMARY_ITEMS,
    prefix: str = "",
) -> str:
    if "error" in info:
        return info["error"]
    bo = _byte_order_prefix(process)
    shown = info["items"][:preview_limit]
    formatted = [_format_list_elem(process, v, elem_mode, bo) for v in shown]
    if info["truncated"] or len(info["items"]) > preview_limit:
        formatted.append("...")
    tags = [f"len={info['length']}"]
    if info["is_rope"]:
        tags.append("rope")
    tag_str = ", ".join(tags)
    if prefix:
        return f"{prefix}({tag_str}) [{', '.join(formatted)}]"
    return f"({tag_str}) [{', '.join(formatted)}]"


def _format_array_info(
    info: dict[str, Any],
    *,
    preview_limit: int = MAX_SUMMARY_ITEMS,
    prefix: str = "Array",
) -> str:
    if "error" in info:
        return info["error"]
    shown = info["items"][:preview_limit]
    if info["truncated"] or len(info["items"]) > preview_limit:
        shown = [*shown, "..."]
    return f"{prefix}[{info['kind_name']}](len={info['length']}) [{', '.join(shown)}]"


def _format_obj_info(info: dict[str, Any], *, preview_limit: int = MAX_SUMMARY_ITEMS) -> str:
    if "error" in info:
        return info["error"]
    shown = info["fields"][:preview_limit]
    parts = [f"field[{i}]={_u64_to_i64(v)}" for i, v in enumerate(shown)]
    if info["truncated"] or len(info["fields"]) > preview_limit:
        parts.append("...")
    return f"TheaLlvmObj(tag={info['tag']}, field_count={info['field_count']}) {{{', '.join(parts)}}}"


def _format_auto_payload(process: Any, raw_u64: int, bo: str) -> str:
    if raw_u64 >= 0x1000:
        kind = _detect_opaque_kind(process, raw_u64)
        if kind == "str":
            s_info = _read_string_value(process, raw_u64, max_bytes=64)
            if "error" not in s_info:
                esc = escape_thea_bytes(s_info["bytes"])
                return f'"{esc}..."' if s_info["truncated"] else f'"{esc}"'
        if kind == "list":
            l_info = _read_list_value(process, raw_u64, max_items=8)
            if "error" not in l_info:
                return _format_list_info(process, l_info, preview_limit=8, prefix="List")
        if kind == "array":
            a_info = _read_array_value(process, raw_u64, max_items=8)
            if "error" not in a_info:
                return _format_array_info(a_info, preview_limit=8, prefix="Array")
    return str(_u64_to_i64(raw_u64))


def _read_optional_value(process: Any, addr: int) -> dict[str, Any]:
    """Read an unboxed Thea `Optional[T]` layout `{ i64 tag, u64 payload }` (0=Some, 1=None)."""
    bo = _byte_order_prefix(process)
    hdr = _read_struct(process, addr, f"{bo}qQ")
    if hdr is None:
        return {"error": f"<unreadable Optional at {addr:#x}>"}
    tag, payload = hdr
    if tag == 1:
        return {"tag": 1, "is_some": False, "payload": 0}
    if tag == 0:
        return {"tag": 0, "is_some": True, "payload": payload}
    return {"error": f"<invalid Optional tag={tag}>"}


def _format_optional_info(
    process: Any,
    info: dict[str, Any],
    *,
    val_mode: str = "i64",
) -> str:
    if "error" in info:
        return info["error"]
    if not info["is_some"]:
        return "None()"
    bo = _byte_order_prefix(process)
    if val_mode == "auto":
        return f"Some({_format_auto_payload(process, info['payload'], bo)})"
    return f"Some({_format_list_elem(process, info['payload'], val_mode, bo)})"


def _read_result_value(process: Any, addr: int) -> dict[str, Any]:
    """Read an unboxed Thea `Result[T, E]` layout (2-slot `{i64, u64}` or 3-slot `{i64, u64, u64}`)."""
    bo = _byte_order_prefix(process)
    hdr2 = _read_struct(process, addr, f"{bo}qQ")
    if hdr2 is None:
        return {"error": f"<unreadable Result at {addr:#x}>"}
    tag, slot1 = hdr2
    slot2_raw = _read_struct(process, addr + 16, f"{bo}Q")
    slot2 = slot2_raw[0] if slot2_raw is not None else None
    if tag == 0:
        return {"tag": 0, "is_ok": True, "slot1": slot1, "slot2": slot2}
    if tag == 1:
        return {"tag": 1, "is_ok": False, "slot1": slot1, "slot2": slot2}
    return {"error": f"<invalid Result tag={tag}>"}


def _format_result_info(
    process: Any,
    info: dict[str, Any],
    *,
    val_mode: str = "auto",
) -> str:
    if "error" in info:
        return info["error"]
    bo = _byte_order_prefix(process)
    if info["is_ok"]:
        raw = info["slot1"]
        val_s = (
            _format_auto_payload(process, raw, bo)
            if val_mode == "auto"
            else _format_list_elem(process, raw, val_mode, bo)
        )
        return f"Ok({val_s})"
    # For heterogeneous `Result[T, E]` (e.g. `Result[Int, String]`), LLVM emits `{i64 tag, T ok, E err}`
    # with slot1 == 0 and the error value in slot2. For homogeneous `Result[T, T]`, slot1 holds the error.
    slot1 = info["slot1"]
    slot2 = info["slot2"]
    err_raw = slot2 if (slot1 == 0 and slot2 is not None and slot2 != 0) else slot1
    err_s = (
        _format_auto_payload(process, err_raw, bo)
        if val_mode == "auto"
        else _format_list_elem(process, err_raw, val_mode, bo)
    )
    return f"Err({err_s})"


# ============================================================================
# LLDB Type Summary Providers
# ============================================================================


def thea_string_summary(valobj: Any, _internal_dict: dict[str, Any]) -> str:
    try:
        addr, is_null = _struct_address(valobj)
        if is_null:
            return "NULL"
        process = valobj.GetProcess()
        if addr == 0:
            ns = _non_synthetic(valobj)
            l_ch = ns.GetChildMemberWithName("length")
            d_ch = ns.GetChildMemberWithName("data")
            if l_ch and l_ch.IsValid() and d_ch and d_ch.IsValid():
                length = l_ch.GetValueAsSigned(-1)
                data_ptr = d_ch.GetValueAsUnsigned(0)
                if length == 0:
                    return '"" (len=0)'
                if 0 < length <= MAX_REASONABLE_LEN and data_ptr != 0:
                    want = min(length, MAX_STR_PREVIEW)
                    raw = _read_bytes(process, data_ptr, want)
                    if raw is not None:
                        return _format_string_info(
                            {"bytes": raw, "length": length, "truncated": length > want, "is_rope": False}
                        )
            return "<unavailable TheaLlvmString>"
        return _format_string_info(_read_string_value(process, addr))
    except Exception as exc:
        return f"<TheaLlvmString error: {exc}>"


def thea_list_summary(valobj: Any, _internal_dict: dict[str, Any]) -> str:
    try:
        addr, is_null = _struct_address(valobj)
        if is_null:
            return "NULL"
        process = valobj.GetProcess()
        if addr == 0:
            return "<unavailable TheaLlvmList>"
        info = _read_list_value(process, addr, max_items=MAX_SUMMARY_ITEMS)
        return _format_list_info(process, info, preview_limit=MAX_SUMMARY_ITEMS)
    except Exception as exc:
        return f"<TheaLlvmList error: {exc}>"


def thea_array_summary(valobj: Any, _internal_dict: dict[str, Any]) -> str:
    try:
        addr, is_null = _struct_address(valobj)
        if is_null:
            return "NULL"
        process = valobj.GetProcess()
        if addr == 0:
            return "<unavailable TheaLlvmArray>"
        info = _read_array_value(process, addr, max_items=MAX_SUMMARY_ITEMS)
        return _format_array_info(info, preview_limit=MAX_SUMMARY_ITEMS)
    except Exception as exc:
        return f"<TheaLlvmArray error: {exc}>"


def thea_obj_summary(valobj: Any, _internal_dict: dict[str, Any]) -> str:
    try:
        addr, is_null = _struct_address(valobj)
        if is_null:
            return "NULL"
        process = valobj.GetProcess()
        if addr == 0:
            return "<unavailable TheaLlvmObj>"
        info = _read_obj_value(process, addr, max_fields=MAX_SUMMARY_ITEMS)
        return _format_obj_info(info, preview_limit=MAX_SUMMARY_ITEMS)
    except Exception as exc:
        return f"<TheaLlvmObj error: {exc}>"


def thea_optional_summary(valobj: Any, _internal_dict: dict[str, Any]) -> str:
    try:
        addr, is_null = _struct_address(valobj)
        if is_null:
            return "NULL"
        process = valobj.GetProcess()
        if addr == 0:
            return "<unavailable Optional>"
        return _format_optional_info(process, _read_optional_value(process, addr), val_mode="auto")
    except Exception as exc:
        return f"<Optional error: {exc}>"


def thea_result_summary(valobj: Any, _internal_dict: dict[str, Any]) -> str:
    try:
        addr, is_null = _struct_address(valobj)
        if is_null:
            return "NULL"
        process = valobj.GetProcess()
        if addr == 0:
            return "<unavailable Result>"
        return _format_result_info(process, _read_result_value(process, addr), val_mode="auto")
    except Exception as exc:
        return f"<Result error: {exc}>"


# ============================================================================
# LLDB Synthetic Children Providers
# ============================================================================


def _find_scalar_type(target: Any, c_name: str) -> Any:
    if target is None or not target.IsValid():
        return None
    ty = target.FindFirstType(c_name)
    if ty and ty.IsValid():
        return ty
    basic_map = {
        "double": lldb.eBasicTypeDouble,
        "float": lldb.eBasicTypeFloat,
        "uint8_t": lldb.eBasicTypeUnsignedChar,
        "int8_t": lldb.eBasicTypeSignedChar,
        "uint16_t": lldb.eBasicTypeUnsignedShort,
        "int16_t": lldb.eBasicTypeShort,
        "uint32_t": lldb.eBasicTypeUnsignedInt,
        "int32_t": lldb.eBasicTypeInt,
        "uint64_t": lldb.eBasicTypeUnsignedLongLong,
        "int64_t": lldb.eBasicTypeLongLong,
        "bool": lldb.eBasicTypeBool,
        "void": lldb.eBasicTypeVoid,
    }
    bt = basic_map.get(c_name)
    if bt is not None:
        ty = target.GetBasicType(bt)
        if ty and ty.IsValid():
            return ty
    return None


class TheaListSyntheticProvider:
    """Exposes flattened `[0..N]` elements (capped at 64) for flat & lazy-rope TheaLlvmList."""

    def __init__(self, valobj: Any, _internal_dict: dict[str, Any]) -> None:
        self.valobj = _non_synthetic(valobj)
        self._items: list[int] = []
        self._length = 0
        self._i64_type: Any = None

    def update(self) -> bool:
        self._items = []
        self._length = 0
        addr, is_null = _struct_address(self.valobj)
        if is_null or addr == 0:
            return False
        process = self.valobj.GetProcess()
        target = self.valobj.GetTarget()
        self._i64_type = _find_scalar_type(target, "int64_t")
        info = _read_list_value(process, addr, max_items=MAX_CHILDREN)
        if "error" not in info:
            self._items = info["items"]
            self._length = info["length"]
        return False

    def num_children(self) -> int:
        return len(self._items)

    def has_children(self) -> bool:
        return self._length > 0

    def get_child_index(self, name: str) -> int:
        m = re.fullmatch(r"\[(\d+)\]", name)
        if not m:
            return -1
        idx = int(m.group(1))
        return idx if 0 <= idx < len(self._items) else -1

    def get_child_at_index(self, index: int) -> Any:
        if index < 0 or index >= len(self._items) or self._i64_type is None:
            return None
        process = self.valobj.GetProcess()
        if process is None or not process.IsValid():
            return None
        byte_order = process.GetByteOrder()
        ptr_size = process.GetAddressByteSize()
        data = lldb.SBData.CreateDataFromUInt64Array(byte_order, ptr_size, [self._items[index]])
        return self.valobj.CreateValueFromData(f"[{index}]", data, self._i64_type)


class TheaArraySyntheticProvider:
    """Exposes typed packed `[0..N]` elements (capped at 64) for TheaLlvmArray."""

    def __init__(self, valobj: Any, _internal_dict: dict[str, Any]) -> None:
        self.valobj = _non_synthetic(valobj)
        self._count = 0
        self._data_ptr = 0
        self._elem_kind = -1
        self._elem_size = 0
        self._elem_type: Any = None

    def update(self) -> bool:
        self._count = 0
        self._data_ptr = 0
        self._elem_kind = -1
        self._elem_size = 0
        self._elem_type = None
        addr, is_null = _struct_address(self.valobj)
        if is_null or addr == 0:
            return False
        process = self.valobj.GetProcess()
        bo = _byte_order_prefix(process)
        hdr = _read_struct(process, addr, f"{bo}qQii")
        if hdr is None:
            return False
        length, data_ptr, elem_kind, elem_size = hdr
        if (
            length <= 0
            or length > MAX_REASONABLE_LEN
            or data_ptr == 0
            or elem_size <= 0
            or elem_size > 65536
        ):
            return False
        spec = ELEM_KINDS.get(elem_kind)
        if spec is not None and spec[1] != 0 and elem_size != spec[1]:
            return False
        if _read_bytes(process, data_ptr, elem_size) is None:
            return False
        self._count = min(length, MAX_CHILDREN)
        self._data_ptr = data_ptr
        self._elem_kind = elem_kind
        self._elem_size = elem_size
        target = self.valobj.GetTarget()
        if spec and spec[3]:
            ty = _find_scalar_type(target, spec[3])
            if spec[3] == "void" and ty and ty.IsValid():
                ty = ty.GetPointerType()
            self._elem_type = ty
        elif elem_kind == 13:
            ty = _find_scalar_type(target, "float")
            self._elem_type = ty.GetArrayType(4) if ty and ty.IsValid() else None
        elif elem_kind == 14:
            ty = _find_scalar_type(target, "float")
            self._elem_type = ty.GetArrayType(8) if ty and ty.IsValid() else None
        elif elem_kind == 15:
            ty = _find_scalar_type(target, "double")
            self._elem_type = ty.GetArrayType(4) if ty and ty.IsValid() else None
        elif elem_kind == 16:
            ty = _find_scalar_type(target, "int32_t")
            self._elem_type = ty.GetArrayType(4) if ty and ty.IsValid() else None
        else:
            ty = _find_scalar_type(target, "uint8_t")
            self._elem_type = ty.GetArrayType(elem_size) if ty and ty.IsValid() else None
        return False

    def num_children(self) -> int:
        return self._count

    def has_children(self) -> bool:
        return self._count > 0

    def get_child_index(self, name: str) -> int:
        m = re.fullmatch(r"\[(\d+)\]", name)
        if not m:
            return -1
        idx = int(m.group(1))
        return idx if 0 <= idx < self._count else -1

    def get_child_at_index(self, index: int) -> Any:
        if index < 0 or index >= self._count or self._elem_type is None:
            return None
        elem_addr = self._data_ptr + index * self._elem_size
        if elem_addr <= 0 or elem_addr > MAX_ADDR:
            return None
        return self.valobj.CreateValueFromAddress(f"[{index}]", elem_addr, self._elem_type)


class TheaObjSyntheticProvider:
    """Exposes `tag`, `field_count`, and `field[0..N]` (capped at 64) for TheaLlvmObj."""

    def __init__(self, valobj: Any, _internal_dict: dict[str, Any]) -> None:
        self.valobj = _non_synthetic(valobj)
        self._addr = 0
        self._tag = 0
        self._field_count = 0
        self._fields: list[int] = []
        self._i64_type: Any = None

    def update(self) -> bool:
        self._addr = 0
        self._fields = []
        self._field_count = 0
        addr, is_null = _struct_address(self.valobj)
        if is_null or addr == 0:
            return False
        process = self.valobj.GetProcess()
        info = _read_obj_value(process, addr, max_fields=MAX_CHILDREN)
        if "error" in info:
            return False
        self._addr = addr
        self._tag = info["tag"]
        self._field_count = info["field_count"]
        self._fields = info["fields"]
        self._i64_type = _find_scalar_type(self.valobj.GetTarget(), "int64_t")
        return False

    def num_children(self) -> int:
        return 0 if self._addr == 0 else (2 + len(self._fields))

    def has_children(self) -> bool:
        return self._addr != 0

    def get_child_index(self, name: str) -> int:
        if name == "tag":
            return 0
        if name == "field_count":
            return 1
        m = re.fullmatch(r"field\[(\d+)\]", name)
        if m:
            idx = int(m.group(1))
            if 0 <= idx < len(self._fields):
                return 2 + idx
        return -1

    def get_child_at_index(self, index: int) -> Any:
        if self._i64_type is None or self._addr == 0:
            return None
        if index == 0:
            return self.valobj.CreateValueFromAddress("tag", self._addr, self._i64_type)
        if index == 1:
            return self.valobj.CreateValueFromAddress("field_count", self._addr + 8, self._i64_type)
        fidx = index - 2
        if 0 <= fidx < len(self._fields):
            return self.valobj.CreateValueFromAddress(
                f"field[{fidx}]", self._addr + 16 + fidx * 8, self._i64_type
            )
        return None


# ============================================================================
# Auto-Detection & `thea-inspect` Command (works on opaque `ptr` / registers!)
# ============================================================================


def _looks_like_text(raw: bytes) -> bool:
    if not raw:
        return True
    try:
        raw.decode("utf-8")
        return True
    except UnicodeDecodeError:
        printable = sum(1 for b in raw if (0x20 <= b <= 0x7E) or b in (0x09, 0x0A, 0x0D))
        return printable >= (len(raw) * 3) // 4


def _detect_opaque_kind(process: Any, addr: int) -> str:
    """Heuristically classify an untyped Thea runtime pointer (`ptr` / `void *`)."""
    bo = _byte_order_prefix(process)
    hdr4 = _read_struct(process, addr, f"{bo}qQQQ")
    hdr2 = hdr4[:2] if hdr4 is not None else _read_struct(process, addr, f"{bo}qQ")
    if hdr2 is None:
        return "unknown"
    length, ptr1 = hdr2
    if not (0 <= length <= MAX_REASONABLE_LEN):
        return "unknown"

    # 1. Packed typed array: `(elem_kind in 0..17, elem_size matching kind)`.
    if hdr4 is not None:
        ek_es = _read_struct(process, addr + 16, f"{bo}ii")
        if ek_es is not None:
            ek, es = ek_es
            spec = ELEM_KINDS.get(ek)
            if spec is not None and es > 0 and (spec[1] == 0 or es == spec[1]):
                if length == 0 and ptr1 == 0:
                    return "array"
                if ptr1 != 0 and (ptr1 % 8 == 0):
                    sample = _read_bytes(process, ptr1, min(length, 2) * es)
                    if sample is not None:
                        return "array"

    # 2. Lazy `+` concat rope (`ptr1 == 0`, `length > 0`, `left != 0`, `right != 0`).
    if length > 0 and ptr1 == 0 and hdr4 is not None:
        left_ptr, right_ptr = hdr4[2], hdr4[3]
        if left_ptr != 0 and right_ptr != 0:
            lh = _read_struct(process, left_ptr, f"{bo}qQ")
            rh = _read_struct(process, right_ptr, f"{bo}qQ")
            if lh is not None and rh is not None and lh[0] >= 0 and rh[0] >= 0 and lh[0] + rh[0] == length:
                # Walk leftmost leaf to distinguish rope list vs rope string.
                cur = left_ptr
                seen_detect: set[int] = {addr}
                for _ in range(MAX_ROPE_DEPTH):
                    if cur in seen_detect:
                        break
                    seen_detect.add(cur)
                    ch = _read_struct(process, cur, f"{bo}qQQQ")
                    if ch is None:
                        break
                    clen, cptr, cleft, _ = ch
                    if clen < 0 or clen > MAX_REASONABLE_LEN:
                        break
                    if cptr != 0:
                        if cptr == cur + 32 and cleft == 0 and ch[3] == 0:
                            return "list"
                        if cptr == cur + 16:
                            return "str"
                        tail = _read_bytes(process, cptr, min(clen, 64))
                        nul = _read_bytes(process, cptr + clen, 1) if clen <= 4096 else None
                        if tail is not None and nul == b"\x00" and _looks_like_text(tail):
                            return "str"
                        return "list"
                    if cleft == 0:
                        break
                    cur = cleft
                return "list"

    # 3. Single-allocation TLAB fast paths (`str` header=16B, `list` header=32B).
    if length > 0 and ptr1 == addr + 16:
        return "str"
    if length > 0 and ptr1 == addr + 32 and hdr4 is not None and hdr4[2] == 0 and hdr4[3] == 0:
        return "list"

    # 4. Empty string vs empty list.
    if length == 0:
        if ptr1 == 0:
            return "list"
        if ptr1 >= 0x1000 and _read_bytes(process, ptr1, 1) == b"\x00":
            return "str"
        if 1 <= ptr1 <= 256 and _read_bytes(process, addr + 16, min(ptr1, 4) * 8) is not None:
            return "obj"
        return "list"

    # 5. Heap ADT / record (`TheaLlvmObj`: `{ i64 tag, i64 field_count, fields[] }`).
    # `field_count` in 1..256 lies in unmapped zero-page and cannot be a valid data pointer.
    if 0 <= length <= 1_000_000 and 1 <= ptr1 <= 256:
        if _read_bytes(process, addr + 16, min(ptr1, 4) * 8) is not None:
            return "obj"

    # 6. Static string literal or zero-copy slice vs flat/sliced list.
    if ptr1 != 0:
        sample = _read_bytes(process, ptr1, min(length, 64))
        if sample is not None:
            nul = _read_bytes(process, ptr1 + length, 1) if length <= 65536 else None
            if nul == b"\x00" and _looks_like_text(sample):
                return "str"
        if hdr4 is not None and hdr4[2] == 0 and hdr4[3] == 0 and (ptr1 % 8 == 0):
            if _read_bytes(process, ptr1, min(length, 4) * 8) is not None:
                return "list"
        if sample is not None and _looks_like_text(sample):
            return "str"

    return "unknown"


def _resolve_lldb_expr(frame: Any, expr: str) -> tuple[int | None, str | None, str | None]:
    """Resolve `<expr>` to `(address, type_name_hint, error_msg)`."""
    s = expr.strip()
    if not s:
        return None, None, "missing expression"

    # 1. Explicit integer / hex address.
    if re.fullmatch(r"0[xX][0-9a-fA-F]+|\d+", s):
        return int(s, 0), None, None

    # 2. Explicit `$reg` lookup (`$x0`, `$rdi`, etc.) — works even with LineTablesOnly!
    if s.startswith("$") and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]*", s[1:]):
        reg = frame.FindRegister(s[1:])
        if reg and reg.IsValid() and not reg.GetError().Fail():
            return reg.GetValueAsUnsigned(0), None, None

    # 3. Direct frame variable lookup before bare register names so locals like `si`/`di`/`sp` aren't shadowed.
    if re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", s):
        var = frame.FindVariable(s)
        if var and var.IsValid() and not var.GetError().Fail():
            ns = _non_synthetic(var)
            tname = ns.GetTypeName() or ""
            addr, is_null = _struct_address(ns)
            if is_null:
                return 0, tname, None
            if addr != 0:
                return addr, tname, None
        reg = frame.FindRegister(s)
        if reg and reg.IsValid() and not reg.GetError().Fail():
            return reg.GetValueAsUnsigned(0), None, None

    # 4. General LLDB expression evaluation.
    val = frame.EvaluateExpression(s)
    if val is None or not val.IsValid() or val.GetError().Fail():
        err = val.GetError().GetCString() if (val and val.IsValid()) else "evaluation failed"
        return None, None, f"cannot evaluate {s!r}: {err}"
    ns = _non_synthetic(val)
    tname = ns.GetTypeName() or ""
    if ns.TypeIsPointerType() or ns.GetType().GetBasicType() in (
        lldb.eBasicTypeUnsignedLongLong,
        lldb.eBasicTypeLongLong,
        lldb.eBasicTypeUnsignedLong,
        lldb.eBasicTypeLong,
    ):
        return ns.GetValueAsUnsigned(0), tname, None
    addr = ns.GetLoadAddress()
    if addr != lldb.LLDB_INVALID_ADDRESS:
        return addr, tname, None
    return ns.GetValueAsUnsigned(0), tname, None


def _kind_from_type_name(type_name: str | None) -> str | None:
    if not type_name:
        return None
    if "TheaLlvmString" in type_name or "TheaLlvmStr" in type_name:
        return "str"
    if "TheaLlvmList" in type_name:
        return "list"
    if "TheaLlvmArray" in type_name:
        return "array"
    if "TheaLlvmObj" in type_name:
        return "obj"
    if "TheaLlvmOptional" in type_name or "Optional_x5B" in type_name:
        return "opt"
    if "TheaLlvmResult" in type_name or "Result_x5B" in type_name:
        return "res"
    return None


def cmd_thea_inspect(
    debugger: Any,
    command: str,
    result: Any,
    _internal_dict: dict[str, Any],
) -> None:
    """Inspect a Thea runtime value (typed or opaque `ptr` / register).

    Usage:
      thea-inspect [--auto|--str|--list|--list-str|--list-f64|--list-u64|--list-ptr|--array|--obj|--opt|--opt-str|--res|--res-str] [--max N] <expr>
    """
    try:
        tokens = shlex.split(command)
    except ValueError as exc:
        result.SetError(f"thea-inspect: {exc}")
        return

    mode = "auto"
    elem_mode = "i64"
    val_mode = "auto"
    max_count: int | None = None
    expr_parts: list[str] = []
    parsing_opts = True

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if parsing_opts and not expr_parts:
            if tok == "--":
                parsing_opts = False
            elif tok in ("--auto", "auto"):
                mode = "auto"
            elif tok in ("--str", "--string", "str"):
                mode = "str"
            elif tok in ("--list", "list"):
                mode = "list"
            elif tok == "--list-str":
                mode = "list"
                elem_mode = "str"
            elif tok == "--list-f64":
                mode = "list"
                elem_mode = "f64"
            elif tok == "--list-u64":
                mode = "list"
                elem_mode = "u64"
            elif tok == "--list-ptr":
                mode = "list"
                elem_mode = "ptr"
            elif tok in ("--array", "array"):
                mode = "array"
            elif tok in ("--obj", "obj"):
                mode = "obj"
            elif tok in ("--opt", "--optional", "opt"):
                mode = "opt"
                val_mode = "auto"
            elif tok == "--opt-str":
                mode = "opt"
                val_mode = "str"
            elif tok == "--opt-f64":
                mode = "opt"
                val_mode = "f64"
            elif tok == "--opt-u64":
                mode = "opt"
                val_mode = "u64"
            elif tok == "--opt-ptr":
                mode = "opt"
                val_mode = "ptr"
            elif tok in ("--res", "--result", "result"):
                mode = "res"
                val_mode = "auto"
            elif tok == "--res-str":
                mode = "res"
                val_mode = "str"
            elif tok == "--res-f64":
                mode = "res"
                val_mode = "f64"
            elif tok == "--res-u64":
                mode = "res"
                val_mode = "u64"
            elif tok == "--res-ptr":
                mode = "res"
                val_mode = "ptr"
            elif tok == "--max":
                if i + 1 >= len(tokens):
                    result.SetError("thea-inspect: --max requires a positive integer")
                    return
                try:
                    parsed_max = int(tokens[i + 1])
                except ValueError:
                    result.SetError(f"thea-inspect: invalid --max value {tokens[i + 1]!r}")
                    return
                if parsed_max <= 0:
                    result.SetError("thea-inspect: --max requires a positive integer")
                    return
                max_count = min(parsed_max, 4096)
                i += 1
            elif tok.startswith("--"):
                result.SetError(f"thea-inspect: unknown option {tok!r}")
                return
            else:
                expr_parts.append(tok)
        else:
            expr_parts.append(tok)
        i += 1

    if not expr_parts:
        result.SetError(
            "usage: thea-inspect [--auto|--str|--list|--list-str|--list-f64|--array|--obj|--opt|--res] [--max N] <expr>"
        )
        return

    expr = " ".join(expr_parts)
    try:
        target = debugger.GetSelectedTarget()
        process = target.GetProcess() if target and target.IsValid() else None
        if process is None or not process.IsValid():
            result.SetError("thea-inspect: no active process")
            return
        thread = process.GetSelectedThread()
        frame = thread.GetSelectedFrame() if thread and thread.IsValid() else None
        if frame is None or not frame.IsValid():
            result.SetError("thea-inspect: no active stack frame")
            return

        addr, type_hint, err = _resolve_lldb_expr(frame, expr)
        if err is not None:
            result.SetError(f"thea-inspect: {err}")
            return
        if addr is None or addr == 0:
            result.PutCString("NULL")
            return

        eff_mode = mode
        if eff_mode == "auto":
            eff_mode = _kind_from_type_name(type_hint) or _detect_opaque_kind(process, addr)

        if eff_mode == "str":
            limit = max_count if max_count is not None else MAX_STR_PREVIEW
            info = _read_string_value(process, addr, max_bytes=limit)
            result.PutCString(_format_string_info(info, prefix="TheaLlvmString"))
        elif eff_mode == "list":
            limit = max_count if max_count is not None else MAX_CHILDREN
            info = _read_list_value(process, addr, max_items=limit)
            result.PutCString(
                _format_list_info(process, info, elem_mode=elem_mode, preview_limit=limit, prefix="TheaLlvmList")
            )
        elif eff_mode == "array":
            limit = max_count if max_count is not None else MAX_CHILDREN
            info = _read_array_value(process, addr, max_items=limit)
            result.PutCString(_format_array_info(info, preview_limit=limit, prefix="TheaLlvmArray"))
        elif eff_mode == "obj":
            limit = max_count if max_count is not None else MAX_CHILDREN
            info = _read_obj_value(process, addr, max_fields=limit)
            result.PutCString(_format_obj_info(info, preview_limit=limit))
        elif eff_mode == "opt":
            info = _read_optional_value(process, addr)
            result.PutCString(_format_optional_info(process, info, val_mode=val_mode))
        elif eff_mode == "res":
            info = _read_result_value(process, addr)
            result.PutCString(_format_result_info(process, info, val_mode=val_mode))
        else:
            raw = _read_struct(process, addr, f"{_byte_order_prefix(process)}QQ")
            if raw is not None:
                result.PutCString(
                    f"ptr {addr:#x} (unclassified; words=[{raw[0]:#x}, {raw[1]:#x}] — pass --str/--list/--array/--obj/--opt/--res)"
                )
            else:
                result.PutCString(f"ptr {addr:#x} (unreadable)")
    except Exception as exc:
        result.SetError(f"thea-inspect: {exc}")


def __lldb_init_module(debugger: Any, _internal_dict: dict[str, Any]) -> None:
    cat = "thea"
    cmds = [
        f'type summary add -w {cat} -F thea_lldb.thea_string_summary -x "^(const )?(struct )?TheaLlvmStr(ing)?$"',
        f'type summary add -w {cat} -e -F thea_lldb.thea_list_summary -x "^(const )?(struct )?TheaLlvmList$"',
        f'type synthetic add -w {cat} -l thea_lldb.TheaListSyntheticProvider -x "^(const )?(struct )?TheaLlvmList$"',
        f'type summary add -w {cat} -e -F thea_lldb.thea_array_summary -x "^(const )?(struct )?TheaLlvmArray$"',
        f'type synthetic add -w {cat} -l thea_lldb.TheaArraySyntheticProvider -x "^(const )?(struct )?TheaLlvmArray$"',
        f'type summary add -w {cat} -e -F thea_lldb.thea_obj_summary -x "^(const )?(struct )?TheaLlvmObj$"',
        f'type synthetic add -w {cat} -l thea_lldb.TheaObjSyntheticProvider -x "^(const )?(struct )?TheaLlvmObj$"',
        f'type summary add -w {cat} -F thea_lldb.thea_optional_summary -x "^(const )?(struct )?(TheaLlvmOptional|enum\\._x40module_x3Aoption_x3AOptional_x5B.*)$"',
        f'type summary add -w {cat} -F thea_lldb.thea_result_summary -x "^(const )?(struct )?(TheaLlvmResult|enum\\._x40module_x3Aoption_x3AResult_x5B.*)$"',
        f"type category enable {cat}",
        "command script add -o -f thea_lldb.cmd_thea_inspect thea-inspect",
    ]
    for cmd in cmds:
        debugger.HandleCommand(cmd)
    print(
        "Loaded Thea LLDB pretty-printers (TheaLlvmString, TheaLlvmList, TheaLlvmArray, TheaLlvmObj, Optional, Result) + 'thea-inspect'."
    )
