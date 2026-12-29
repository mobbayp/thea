"""GDB Python pretty-printers and `thea-inspect` command for Thea runtime types.

Matches the exact C11 binary layouts in
`src/compiler/codegen/llvm/runtime/thea_llvm_runtime.c`:
  - `TheaLlvmString` (alias `TheaLlvmStr`): `{ i64 length, char *data }`
    (plus safe bounded traversal if a lazy concat rope node has `data == NULL`)
  - `TheaLlvmList`:  `{ i64 length, uint64_t *items, left *, right * }`
    (flat lists, zero-copy slice views, and lazy `+` concat ropes / DAGs)
  - `TheaLlvmArray`: `{ i64 length, void *data, i32 elem_kind, i32 elem_size }`
    (decodes all 18 `THEA_LL_ELEM_*` packed element kinds)
  - `TheaLlvmObj`:   `{ i64 tag, i64 field_count, uint64_t fields[field_count] }`

Usage inside GDB:
  (gdb) source tools/debug/thea_gdb.py
  (gdb) print my_str
  (gdb) thea-inspect $rdi
  (gdb) thea-inspect --list $rdx
"""

from __future__ import annotations

import re
import shlex
import struct
from typing import Any, Iterator

try:
    import gdb  # type: ignore
    import gdb.printing  # type: ignore
except ImportError:  # pragma: no cover - allows standalone import & unit testing
    gdb = None  # type: ignore

MAX_STR_PREVIEW = 256
MAX_CHILDREN = 64
MAX_SUMMARY_ITEMS = 16
MAX_ROPE_DEPTH = 512
MAX_ROPE_NODES = 2048
MAX_REASONABLE_LEN = 100_000_000
MAX_ADDR = (1 << 64) - 1

ELEM_KINDS: dict[int, tuple[str, int, str]] = {
    0: ("F64", 8, "d"),
    1: ("F32", 4, "f"),
    2: ("U8", 1, "B"),
    3: ("I8", 1, "b"),
    4: ("U16", 2, "H"),
    5: ("I16", 2, "h"),
    6: ("U32", 4, "I"),
    7: ("I32", 4, "i"),
    8: ("U64", 8, "Q"),
    9: ("I64", 8, "q"),
    10: ("Int", 8, "q"),
    11: ("Bool", 1, "bool"),
    12: ("Ptr", 8, "ptr"),
    13: ("F32x4", 16, "4f"),
    14: ("F32x8", 32, "8f"),
    15: ("F64x4", 32, "4d"),
    16: ("I32x4", 16, "4i"),
    17: ("Struct", 0, "bytes"),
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


def _u64_to_i64(val: int) -> int:
    return val - (1 << 64) if val >= (1 << 63) else val


def _get_inferior(gdb_mod: Any = None) -> Any:
    mod = gdb_mod if gdb_mod is not None else gdb
    if mod is None:
        return None
    try:
        return mod.selected_inferior()
    except Exception:
        return None


def _byte_order_prefix(gdb_mod: Any = None) -> str:
    mod = gdb_mod if gdb_mod is not None else gdb
    if mod is not None and hasattr(mod, "execute"):
        try:
            out = mod.execute("show endian", to_string=True)
            if "big endian" in out.lower():
                return ">"
        except Exception:
            pass
    return "<"


def _read_bytes(inferior: Any, addr: int, size: int) -> bytes | None:
    if inferior is None or addr <= 0 or addr > MAX_ADDR:
        return None
    if size == 0:
        return b""
    if size < 0 or size > 4 * 1024 * 1024 or addr + size > (1 << 64):
        return None
    try:
        mem = inferior.read_memory(addr, size)
        raw = bytes(mem)
        return raw if len(raw) == size else None
    except Exception:
        return None


def _read_struct(inferior: Any, addr: int, fmt: str) -> tuple[Any, ...] | None:
    sz = struct.calcsize(fmt)
    raw = _read_bytes(inferior, addr, sz)
    if raw is None:
        return None
    return struct.unpack(fmt, raw)


def _read_string_value(
    inferior: Any,
    addr: int,
    *,
    max_bytes: int = MAX_STR_PREVIEW,
    bo: str = "<",
) -> dict[str, Any]:
    hdr = _read_struct(inferior, addr, f"{bo}qQ")
    if hdr is None:
        return {"error": f"<unreadable TheaLlvmString at {addr:#x}>"}
    length, data_ptr = hdr
    if length < 0 or length > MAX_REASONABLE_LEN:
        return {"error": f"<invalid TheaLlvmString len={length}>"}
    if length == 0:
        return {"bytes": b"", "length": 0, "truncated": False, "is_rope": False}
    if data_ptr != 0:
        want = min(length, max_bytes)
        raw = _read_bytes(inferior, data_ptr, want)
        if raw is None:
            return {"error": f"<unreadable TheaLlvmString data={data_ptr:#x} len={length}>"}
        return {"bytes": raw, "length": length, "truncated": length > want, "is_rope": False}

    # Lazy concat rope node (`data == NULL` and `length > 0`).
    ext = _read_struct(inferior, addr + 16, f"{bo}QQ")
    if ext is None:
        return {"error": f"<invalid TheaLlvmString len={length} data=NULL>"}
    if ext[0] == addr or ext[1] == addr:
        return {"error": f"<cyclic TheaLlvmString rope at {addr:#x}>"}
    if ext[0] == 0 or ext[1] == 0:
        return {"error": f"<invalid TheaLlvmString len={length} data=NULL>"}
    lh = _read_struct(inferior, ext[0], f"{bo}qQ")
    rh = _read_struct(inferior, ext[1], f"{bo}qQ")
    if lh is None or rh is None or lh[0] < 0 or rh[0] < 0 or lh[0] + rh[0] != length:
        return {"error": f"<invalid TheaLlvmString len={length} data=NULL>"}

    buf = bytearray()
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
        nh = _read_struct(inferior, node_addr, f"{bo}qQ")
        if nh is None or nh[0] < 0 or nh[0] > MAX_REASONABLE_LEN:
            return {"error": f"<corrupt TheaLlvmString rope node at {node_addr:#x}>"}
        nlen, ndata = nh
        if nlen == 0:
            continue
        if ndata != 0:
            rem = max_bytes - len(buf)
            take = min(nlen, rem)
            chunk = _read_bytes(inferior, ndata, take)
            if chunk is None:
                return {"error": f"<unreadable rope leaf data={ndata:#x}>"}
            buf.extend(chunk)
            if take < nlen:
                truncated = True
                break
        else:
            children = _read_struct(inferior, node_addr + 16, f"{bo}QQ")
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
    inferior: Any,
    addr: int,
    *,
    max_items: int = MAX_CHILDREN,
    bo: str = "<",
) -> dict[str, Any]:
    hdr = _read_struct(inferior, addr, f"{bo}qQQQ")
    if hdr is None:
        return {"error": f"<unreadable TheaLlvmList at {addr:#x}>"}
    length, items_ptr, left_ptr, right_ptr = hdr
    if length < 0 or length > MAX_REASONABLE_LEN:
        return {"error": f"<invalid TheaLlvmList len={length}>"}
    if length == 0:
        return {"items": [], "length": 0, "truncated": False, "is_rope": False}
    if items_ptr != 0:
        want = min(length, max_items)
        raw = _read_bytes(inferior, items_ptr, want * 8)
        if raw is None:
            return {"error": f"<unreadable TheaLlvmList items={items_ptr:#x} len={length}>"}
        vals = list(struct.unpack(f"{bo}{want}Q", raw))
        return {"items": vals, "length": length, "truncated": length > want, "is_rope": False}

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
        nh = _read_struct(inferior, node_addr, f"{bo}qQQQ")
        if nh is None or nh[0] < 0 or nh[0] > MAX_REASONABLE_LEN:
            return {"error": f"<corrupt TheaLlvmList rope node at {node_addr:#x}>"}
        nlen, nitems, nleft, nright = nh
        if nlen == 0:
            continue
        if nitems != 0:
            rem = max_items - len(vals)
            take = min(nlen, rem)
            raw = _read_bytes(inferior, nitems, take * 8)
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


def _decode_array_elem(raw: bytes, elem_kind: int, bo: str) -> Any:
    spec = ELEM_KINDS.get(elem_kind)
    if spec is None:
        return "0x" + raw.hex()
    _, expected_sz, fmt_kind = spec
    if expected_sz != 0 and len(raw) != expected_sz:
        return "0x" + raw.hex()
    if fmt_kind == "d":
        return struct.unpack(f"{bo}d", raw)[0]
    if fmt_kind == "f":
        return struct.unpack(f"{bo}f", raw)[0]
    if fmt_kind == "bool":
        return bool(raw and raw[0] != 0)
    if fmt_kind == "ptr":
        return f"{struct.unpack(f'{bo}Q', raw)[0]:#x}"
    if fmt_kind in ("4f", "8f", "4d", "4i"):
        return struct.unpack(f"{bo}{fmt_kind}", raw)
    if fmt_kind == "bytes":
        return "0x" + raw.hex()
    return struct.unpack(f"{bo}{fmt_kind}", raw)[0]


def _format_decoded_array_elem(val: Any, elem_kind: int) -> str:
    if elem_kind == 0:
        return f"{val:.17g}"
    if elem_kind == 1:
        return f"{val:.9g}"
    if elem_kind == 11:
        return "true" if val else "false"
    if isinstance(val, tuple):
        if elem_kind in (13, 14):
            return "(" + ", ".join(f"{v:.9g}" for v in val) + ")"
        if elem_kind == 15:
            return "(" + ", ".join(f"{v:.17g}" for v in val) + ")"
        return "(" + ", ".join(str(v) for v in val) + ")"
    return str(val)


def _read_array_value(
    inferior: Any,
    addr: int,
    *,
    max_items: int = MAX_CHILDREN,
    bo: str = "<",
) -> dict[str, Any]:
    hdr = _read_struct(inferior, addr, f"{bo}qQii")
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
            "values": [],
            "items": [],
            "truncated": False,
        }
    if data_ptr == 0:
        return {"error": f"<invalid TheaLlvmArray[{kind_name}] len={length} data=NULL>"}
    want = min(length, max_items)
    raw = _read_bytes(inferior, data_ptr, want * elem_size)
    if raw is None:
        return {"error": f"<unreadable TheaLlvmArray[{kind_name}] data={data_ptr:#x} len={length}>"}
    values = [
        _decode_array_elem(raw[i * elem_size : (i + 1) * elem_size], elem_kind, bo)
        for i in range(want)
    ]
    items = [_format_decoded_array_elem(v, elem_kind) for v in values]
    return {
        "length": length,
        "data_ptr": data_ptr,
        "elem_kind": elem_kind,
        "kind_name": kind_name,
        "elem_size": elem_size,
        "values": values,
        "items": items,
        "truncated": length > want,
    }


def _read_obj_value(
    inferior: Any,
    addr: int,
    *,
    max_fields: int = MAX_CHILDREN,
    bo: str = "<",
) -> dict[str, Any]:
    hdr = _read_struct(inferior, addr, f"{bo}qq")
    if hdr is None:
        return {"error": f"<unreadable TheaLlvmObj at {addr:#x}>"}
    tag, field_count = hdr
    if field_count < 0 or field_count > 10_000:
        return {"error": f"<invalid TheaLlvmObj tag={tag} field_count={field_count}>"}
    want = min(field_count, max_fields)
    fields: list[int] = []
    if want > 0:
        raw = _read_bytes(inferior, addr + 16, want * 8)
        if raw is None:
            return {"error": f"<unreadable TheaLlvmObj fields at {addr + 16:#x}>"}
        fields = list(struct.unpack(f"{bo}{want}Q", raw))
    return {
        "tag": tag,
        "field_count": field_count,
        "fields": fields,
        "truncated": field_count > want,
    }


def _format_list_elem(inferior: Any, raw_u64: int, elem_mode: str, bo: str) -> str:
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
        info = _read_string_value(inferior, raw_u64, max_bytes=64, bo=bo)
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
    tags = [f"len={info['length']}"]
    if info["is_rope"]:
        tags.append("rope")
    if info["truncated"]:
        tags.append("truncated")
    tag_str = ", ".join(tags)
    return f"{prefix}({tag_str}) {body}" if prefix else f"{body} ({tag_str})"


def _format_list_info(
    inferior: Any,
    info: dict[str, Any],
    *,
    elem_mode: str = "i64",
    preview_limit: int = MAX_SUMMARY_ITEMS,
    prefix: str = "",
    bo: str = "<",
) -> str:
    if "error" in info:
        return info["error"]
    shown = info["items"][:preview_limit]
    formatted = [_format_list_elem(inferior, v, elem_mode, bo) for v in shown]
    if info["truncated"] or len(info["items"]) > preview_limit:
        formatted.append("...")
    tags = [f"len={info['length']}"]
    if info["is_rope"]:
        tags.append("rope")
    tag_str = ", ".join(tags)
    return (
        f"{prefix}({tag_str}) [{', '.join(formatted)}]"
        if prefix
        else f"({tag_str}) [{', '.join(formatted)}]"
    )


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


def _format_auto_payload(inferior: Any, raw_u64: int, bo: str) -> str:
    if raw_u64 >= 0x1000:
        kind = _detect_opaque_kind(inferior, raw_u64, bo=bo)
        if kind == "str":
            s_info = _read_string_value(inferior, raw_u64, max_bytes=64, bo=bo)
            if "error" not in s_info:
                esc = escape_thea_bytes(s_info["bytes"])
                return f'"{esc}..."' if s_info["truncated"] else f'"{esc}"'
        if kind == "list":
            l_info = _read_list_value(inferior, raw_u64, max_items=8, bo=bo)
            if "error" not in l_info:
                return _format_list_info(inferior, l_info, preview_limit=8, prefix="List", bo=bo)
        if kind == "array":
            a_info = _read_array_value(inferior, raw_u64, max_items=8, bo=bo)
            if "error" not in a_info:
                return _format_array_info(a_info, preview_limit=8, prefix="Array")
    return str(_u64_to_i64(raw_u64))


def _read_optional_value(inferior: Any, addr: int, *, bo: str = "<") -> dict[str, Any]:
    hdr = _read_struct(inferior, addr, f"{bo}qQ")
    if hdr is None:
        return {"error": f"<unreadable Optional at {addr:#x}>"}
    tag, payload = hdr
    if tag == 1:
        return {"tag": 1, "is_some": False, "payload": 0}
    if tag == 0:
        return {"tag": 0, "is_some": True, "payload": payload}
    return {"error": f"<invalid Optional tag={tag}>"}


def _format_optional_info(
    inferior: Any,
    info: dict[str, Any],
    *,
    val_mode: str = "auto",
    bo: str = "<",
) -> str:
    if "error" in info:
        return info["error"]
    if not info["is_some"]:
        return "None()"
    if val_mode == "auto":
        return f"Some({_format_auto_payload(inferior, info['payload'], bo)})"
    return f"Some({_format_list_elem(inferior, info['payload'], val_mode, bo)})"


def _read_result_value(inferior: Any, addr: int, *, bo: str = "<") -> dict[str, Any]:
    hdr2 = _read_struct(inferior, addr, f"{bo}qQ")
    if hdr2 is None:
        return {"error": f"<unreadable Result at {addr:#x}>"}
    tag, slot1 = hdr2
    slot2_raw = _read_struct(inferior, addr + 16, f"{bo}Q")
    slot2 = slot2_raw[0] if slot2_raw is not None else None
    if tag == 0:
        return {"tag": 0, "is_ok": True, "slot1": slot1, "slot2": slot2}
    if tag == 1:
        return {"tag": 1, "is_ok": False, "slot1": slot1, "slot2": slot2}
    return {"error": f"<invalid Result tag={tag}>"}


def _format_result_info(
    inferior: Any,
    info: dict[str, Any],
    *,
    val_mode: str = "auto",
    bo: str = "<",
) -> str:
    if "error" in info:
        return info["error"]
    if info["is_ok"]:
        raw = info["slot1"]
        val_s = (
            _format_auto_payload(inferior, raw, bo)
            if val_mode == "auto"
            else _format_list_elem(inferior, raw, val_mode, bo)
        )
        return f"Ok({val_s})"
    slot1 = info["slot1"]
    slot2 = info["slot2"]
    err_raw = slot2 if (slot1 == 0 and slot2 is not None and slot2 != 0) else slot1
    err_s = (
        _format_auto_payload(inferior, err_raw, bo)
        if val_mode == "auto"
        else _format_list_elem(inferior, err_raw, val_mode, bo)
    )
    return f"Err({err_s})"


def _looks_like_text(raw: bytes) -> bool:
    if not raw:
        return True
    try:
        raw.decode("utf-8")
        return True
    except UnicodeDecodeError:
        printable = sum(1 for b in raw if (0x20 <= b <= 0x7E) or b in (0x09, 0x0A, 0x0D))
        return printable >= (len(raw) * 3) // 4


def _detect_opaque_kind(inferior: Any, addr: int, bo: str = "<") -> str:
    hdr4 = _read_struct(inferior, addr, f"{bo}qQQQ")
    hdr2 = hdr4[:2] if hdr4 is not None else _read_struct(inferior, addr, f"{bo}qQ")
    if hdr2 is None:
        return "unknown"
    length, ptr1 = hdr2
    if not (0 <= length <= MAX_REASONABLE_LEN):
        return "unknown"

    if hdr4 is not None:
        ek_es = _read_struct(inferior, addr + 16, f"{bo}ii")
        if ek_es is not None:
            ek, es = ek_es
            spec = ELEM_KINDS.get(ek)
            if spec is not None and es > 0 and (spec[1] == 0 or es == spec[1]):
                if length == 0 and ptr1 == 0:
                    return "array"
                if ptr1 != 0 and (ptr1 % 8 == 0):
                    if _read_bytes(inferior, ptr1, min(length, 2) * es) is not None:
                        return "array"

    if length > 0 and ptr1 == 0 and hdr4 is not None:
        left_ptr, right_ptr = hdr4[2], hdr4[3]
        if left_ptr != 0 and right_ptr != 0:
            lh = _read_struct(inferior, left_ptr, f"{bo}qQ")
            rh = _read_struct(inferior, right_ptr, f"{bo}qQ")
            if lh is not None and rh is not None and lh[0] >= 0 and rh[0] >= 0 and lh[0] + rh[0] == length:
                cur = left_ptr
                seen_detect: set[int] = {addr}
                for _ in range(MAX_ROPE_DEPTH):
                    if cur in seen_detect:
                        break
                    seen_detect.add(cur)
                    ch = _read_struct(inferior, cur, f"{bo}qQQQ")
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
                        tail = _read_bytes(inferior, cptr, min(clen, 64))
                        nul = _read_bytes(inferior, cptr + clen, 1) if clen <= 4096 else None
                        if tail is not None and nul == b"\x00" and _looks_like_text(tail):
                            return "str"
                        return "list"
                    if cleft == 0:
                        break
                    cur = cleft
                return "list"

    if length > 0 and ptr1 == addr + 16:
        return "str"
    if length > 0 and ptr1 == addr + 32 and hdr4 is not None and hdr4[2] == 0 and hdr4[3] == 0:
        return "list"

    if length == 0:
        if ptr1 == 0:
            return "list"
        if ptr1 >= 0x1000 and _read_bytes(inferior, ptr1, 1) == b"\x00":
            return "str"
        if 1 <= ptr1 <= 256 and _read_bytes(inferior, addr + 16, min(ptr1, 4) * 8) is not None:
            return "obj"
        return "list"

    if 0 <= length <= 1_000_000 and 1 <= ptr1 <= 256:
        if _read_bytes(inferior, addr + 16, min(ptr1, 4) * 8) is not None:
            return "obj"

    if ptr1 != 0:
        sample = _read_bytes(inferior, ptr1, min(length, 64))
        if sample is not None:
            nul = _read_bytes(inferior, ptr1 + length, 1) if length <= 65536 else None
            if nul == b"\x00" and _looks_like_text(sample):
                return "str"
        if hdr4 is not None and hdr4[2] == 0 and hdr4[3] == 0 and (ptr1 % 8 == 0):
            if _read_bytes(inferior, ptr1, min(length, 4) * 8) is not None:
                return "list"
        if sample is not None and _looks_like_text(sample):
            return "str"

    return "unknown"


# ============================================================================
# GDB Pretty-Printer Classes
# ============================================================================


def _gdb_value_addr(val: Any, gdb_mod: Any = None) -> tuple[int, bool]:
    """Return `(addr, is_null_ptr)` for a `gdb.Value` representing `T` or `T *`."""
    mod = gdb_mod if gdb_mod is not None else gdb
    try:
        ty = val.type.strip_typedefs()
        if mod is not None and ty.code == getattr(mod, "TYPE_CODE_PTR", 1):
            addr = int(val) & MAX_ADDR
            return addr, (addr == 0)
        if val.address is not None:
            return int(val.address) & MAX_ADDR, False
    except Exception:
        pass
    return 0, False


class TheaStringPrinter:
    """GDB pretty-printer for `TheaLlvmString` / `TheaLlvmStr` (flat, slice, or rope)."""

    def __init__(self, val: Any, gdb_mod: Any = None) -> None:
        self.val = val
        self._gdb = gdb_mod if gdb_mod is not None else gdb

    def to_string(self) -> str:
        addr, is_null = _gdb_value_addr(self.val, self._gdb)
        if is_null:
            return "NULL"
        inf = _get_inferior(self._gdb)
        bo = _byte_order_prefix(self._gdb)
        if addr != 0 and inf is not None:
            return _format_string_info(_read_string_value(inf, addr, bo=bo))
        try:
            length = int(self.val["length"])
            data_ptr = int(self.val["data"])
            if length == 0:
                return '"" (len=0)'
            if 0 < length <= MAX_REASONABLE_LEN and data_ptr != 0 and inf is not None:
                want = min(length, MAX_STR_PREVIEW)
                raw = _read_bytes(inf, data_ptr, want)
                if raw is not None:
                    return _format_string_info(
                        {"bytes": raw, "length": length, "truncated": length > want, "is_rope": False}
                    )
        except Exception:
            pass
        return "<unavailable TheaLlvmString>"


class TheaListPrinter:
    """GDB pretty-printer for `TheaLlvmList` (flat, slice, and lazy `+` concat ropes)."""

    def __init__(self, val: Any, gdb_mod: Any = None) -> None:
        self.val = val
        self._gdb = gdb_mod if gdb_mod is not None else gdb

    def _load(self, max_items: int) -> dict[str, Any] | None:
        addr, is_null = _gdb_value_addr(self.val, self._gdb)
        if is_null:
            return None
        inf = _get_inferior(self._gdb)
        if addr == 0 or inf is None:
            return {"error": "<unavailable TheaLlvmList>"}
        return _read_list_value(inf, addr, max_items=max_items, bo=_byte_order_prefix(self._gdb))

    def to_string(self) -> str:
        info = self._load(MAX_SUMMARY_ITEMS)
        if info is None:
            return "NULL"
        return _format_list_info(
            _get_inferior(self._gdb),
            info,
            preview_limit=MAX_SUMMARY_ITEMS,
            prefix="TheaLlvmList",
            bo=_byte_order_prefix(self._gdb),
        )

    def children(self) -> Iterator[tuple[str, Any]]:
        info = self._load(MAX_CHILDREN)
        if not info or "error" in info:
            return
        for i, raw_u64 in enumerate(info["items"]):
            yield f"[{i}]", _u64_to_i64(raw_u64)

    def display_hint(self) -> str:
        return "array"


class TheaArrayPrinter:
    """GDB pretty-printer for `TheaLlvmArray` decoding all `THEA_LL_ELEM_*` kinds."""

    def __init__(self, val: Any, gdb_mod: Any = None) -> None:
        self.val = val
        self._gdb = gdb_mod if gdb_mod is not None else gdb

    def _load(self, max_items: int) -> dict[str, Any] | None:
        addr, is_null = _gdb_value_addr(self.val, self._gdb)
        if is_null:
            return None
        inf = _get_inferior(self._gdb)
        if addr == 0 or inf is None:
            return {"error": "<unavailable TheaLlvmArray>"}
        return _read_array_value(inf, addr, max_items=max_items, bo=_byte_order_prefix(self._gdb))

    def to_string(self) -> str:
        info = self._load(MAX_SUMMARY_ITEMS)
        if info is None:
            return "NULL"
        return _format_array_info(info, preview_limit=MAX_SUMMARY_ITEMS, prefix="TheaLlvmArray")

    def children(self) -> Iterator[tuple[str, Any]]:
        info = self._load(MAX_CHILDREN)
        if not info or "error" in info:
            return
        for i, val in enumerate(info["values"]):
            yield f"[{i}]", val

    def display_hint(self) -> str:
        return "array"


class TheaObjPrinter:
    """GDB pretty-printer for `TheaLlvmObj` heap records/ADTs."""

    def __init__(self, val: Any, gdb_mod: Any = None) -> None:
        self.val = val
        self._gdb = gdb_mod if gdb_mod is not None else gdb

    def _load(self, max_fields: int) -> dict[str, Any] | None:
        addr, is_null = _gdb_value_addr(self.val, self._gdb)
        if is_null:
            return None
        inf = _get_inferior(self._gdb)
        if addr == 0 or inf is None:
            return {"error": "<unavailable TheaLlvmObj>"}
        return _read_obj_value(inf, addr, max_fields=max_fields, bo=_byte_order_prefix(self._gdb))

    def to_string(self) -> str:
        info = self._load(MAX_SUMMARY_ITEMS)
        if info is None:
            return "NULL"
        return _format_obj_info(info, preview_limit=MAX_SUMMARY_ITEMS)

    def children(self) -> Iterator[tuple[str, Any]]:
        info = self._load(MAX_CHILDREN)
        if not info or "error" in info:
            return
        yield "tag", info["tag"]
        yield "field_count", info["field_count"]
        for i, v in enumerate(info["fields"]):
            yield f"field[{i}]", _u64_to_i64(v)


class TheaOptionalPrinter:
    """GDB pretty-printer for unboxed `Optional[T]` / `TheaLlvmOptional`."""

    def __init__(self, val: Any, gdb_mod: Any = None) -> None:
        self.val = val
        self._gdb = gdb_mod if gdb_mod is not None else gdb

    def to_string(self) -> str:
        addr, is_null = _gdb_value_addr(self.val, self._gdb)
        if is_null:
            return "NULL"
        inf = _get_inferior(self._gdb)
        if addr == 0 or inf is None:
            return "<unavailable Optional>"
        bo = _byte_order_prefix(self._gdb)
        return _format_optional_info(inf, _read_optional_value(inf, addr, bo=bo), val_mode="auto", bo=bo)


class TheaResultPrinter:
    """GDB pretty-printer for unboxed `Result[T, E]` / `TheaLlvmResult`."""

    def __init__(self, val: Any, gdb_mod: Any = None) -> None:
        self.val = val
        self._gdb = gdb_mod if gdb_mod is not None else gdb

    def to_string(self) -> str:
        addr, is_null = _gdb_value_addr(self.val, self._gdb)
        if is_null:
            return "NULL"
        inf = _get_inferior(self._gdb)
        if addr == 0 or inf is None:
            return "<unavailable Result>"
        bo = _byte_order_prefix(self._gdb)
        return _format_result_info(inf, _read_result_value(inf, addr, bo=bo), val_mode="auto", bo=bo)


def _strip_type_name(val: Any, gdb_mod: Any = None) -> str:
    mod = gdb_mod if gdb_mod is not None else gdb
    try:
        ty = val.type.strip_typedefs()
        if mod is not None and ty.code == getattr(mod, "TYPE_CODE_PTR", 1):
            ty = ty.target().strip_typedefs()
        tag = getattr(ty, "tag", None) or getattr(ty, "name", None) or str(ty)
        tag = re.sub(r"^(const|volatile|struct)\s+", "", str(tag)).strip()
        return tag
    except Exception:
        return ""


def lookup_thea_printer(val: Any, gdb_mod: Any = None) -> Any:
    try:
        name = _strip_type_name(val, gdb_mod)
    except Exception:
        return None
    if name in ("TheaLlvmString", "TheaLlvmStr"):
        return TheaStringPrinter(val, gdb_mod=gdb_mod)
    if name == "TheaLlvmList":
        return TheaListPrinter(val, gdb_mod=gdb_mod)
    if name == "TheaLlvmArray":
        return TheaArrayPrinter(val, gdb_mod=gdb_mod)
    if name == "TheaLlvmObj":
        return TheaObjPrinter(val, gdb_mod=gdb_mod)
    if name == "TheaLlvmOptional" or name.startswith("enum._x40module_x3Aoption_x3AOptional_x5B"):
        return TheaOptionalPrinter(val, gdb_mod=gdb_mod)
    if name == "TheaLlvmResult" or name.startswith("enum._x40module_x3Aoption_x3AResult_x5B"):
        return TheaResultPrinter(val, gdb_mod=gdb_mod)
    return None


def build_pretty_printer(gdb_mod: Any = None) -> Any:
    mod = gdb_mod if gdb_mod is not None else gdb
    base = mod.printing.PrettyPrinter if (mod is not None and hasattr(mod, "printing")) else object

    class TheaPrettyPrinter(base):  # type: ignore[misc,valid-type]
        def __init__(self) -> None:
            if base is not object:
                super().__init__("thea")
            self.name = "thea"
            self.enabled = True

        def __call__(self, val: Any) -> Any:
            if not self.enabled:
                return None
            return lookup_thea_printer(val, gdb_mod=mod)

    return TheaPrettyPrinter()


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


def inspect_expression(arg_str: str, gdb_mod: Any = None) -> str:
    """Core implementation of GDB's `thea-inspect` command (also directly unit-testable)."""
    mod = gdb_mod if gdb_mod is not None else gdb
    try:
        tokens = shlex.split(arg_str)
    except ValueError as exc:
        return f"thea-inspect: {exc}"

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
                    return "thea-inspect: --max requires a positive integer"
                try:
                    parsed_max = int(tokens[i + 1])
                except ValueError:
                    return f"thea-inspect: invalid --max value {tokens[i + 1]!r}"
                if parsed_max <= 0:
                    return "thea-inspect: --max requires a positive integer"
                max_count = min(parsed_max, 4096)
                i += 1
            elif tok.startswith("--"):
                return f"thea-inspect: unknown option {tok!r}"
            else:
                expr_parts.append(tok)
        else:
            expr_parts.append(tok)
        i += 1

    if not expr_parts:
        return "usage: thea-inspect [--auto|--str|--list|--list-str|--list-f64|--array|--obj|--opt|--res] [--max N] <expr>"

    expr = " ".join(expr_parts)
    inf = _get_inferior(mod)
    if inf is None:
        return "thea-inspect: no active inferior"
    bo = _byte_order_prefix(mod)

    type_hint: str | None = None
    if re.fullmatch(r"0[xX][0-9a-fA-F]+|\d+", expr):
        addr = int(expr, 0)
    else:
        if mod is None or not hasattr(mod, "parse_and_eval"):
            return f"thea-inspect: cannot evaluate {expr!r}: no active gdb context"
        try:
            val = mod.parse_and_eval(expr)
            type_hint = _strip_type_name(val, mod)
            ty = val.type.strip_typedefs()
            if ty.code == getattr(mod, "TYPE_CODE_PTR", 1) or ty.code == getattr(mod, "TYPE_CODE_INT", 8):
                raw_int = int(val)
                addr = (raw_int & MAX_ADDR) if raw_int < 0 else raw_int
            elif val.address is not None:
                addr = int(val.address) & MAX_ADDR
            else:
                raw_int = int(val)
                addr = (raw_int & MAX_ADDR) if raw_int < 0 else raw_int
        except Exception as exc:
            return f"thea-inspect: cannot evaluate {expr!r}: {exc}"

    if addr == 0:
        return "NULL"
    if addr < 0 or addr > MAX_ADDR:
        return f"ptr {addr:#x} (unreadable)"

    eff_mode = mode
    if eff_mode == "auto":
        eff_mode = _kind_from_type_name(type_hint) or _detect_opaque_kind(inf, addr, bo=bo)

    if eff_mode == "str":
        limit = max_count if max_count is not None else MAX_STR_PREVIEW
        return _format_string_info(_read_string_value(inf, addr, max_bytes=limit, bo=bo), prefix="TheaLlvmString")
    if eff_mode == "list":
        limit = max_count if max_count is not None else MAX_CHILDREN
        info = _read_list_value(inf, addr, max_items=limit, bo=bo)
        return _format_list_info(
            inf, info, elem_mode=elem_mode, preview_limit=limit, prefix="TheaLlvmList", bo=bo
        )
    if eff_mode == "array":
        limit = max_count if max_count is not None else MAX_CHILDREN
        info = _read_array_value(inf, addr, max_items=limit, bo=bo)
        return _format_array_info(info, preview_limit=limit, prefix="TheaLlvmArray")
    if eff_mode == "obj":
        limit = max_count if max_count is not None else MAX_CHILDREN
        info = _read_obj_value(inf, addr, max_fields=limit, bo=bo)
        return _format_obj_info(info, preview_limit=limit)
    if eff_mode == "opt":
        info = _read_optional_value(inf, addr, bo=bo)
        return _format_optional_info(inf, info, val_mode=val_mode, bo=bo)
    if eff_mode == "res":
        info = _read_result_value(inf, addr, bo=bo)
        return _format_result_info(inf, info, val_mode=val_mode, bo=bo)

    raw = _read_struct(inf, addr, f"{bo}QQ")
    if raw is not None:
        return f"ptr {addr:#x} (unclassified; words=[{raw[0]:#x}, {raw[1]:#x}] — pass --str/--list/--array/--obj/--opt/--res)"
    return f"ptr {addr:#x} (unreadable)"


def register_printers(gdb_mod: Any = None) -> Any:
    """Register Thea GDB pretty-printers and `thea-inspect` command."""
    mod = gdb_mod if gdb_mod is not None else gdb
    if mod is None:
        return None
    printer = build_pretty_printer(mod)
    mod.printing.register_pretty_printer(None, printer, replace=True)

    if hasattr(mod, "Command"):
        class TheaInspectCommand(mod.Command):  # type: ignore[misc,valid-type]
            """Inspect a Thea runtime value (typed or opaque `ptr` / register)."""

            def __init__(self) -> None:
                super().__init__("thea-inspect", mod.COMMAND_DATA)

            def invoke(self, arg: str, _from_tty: bool) -> None:
                print(inspect_expression(arg, gdb_mod=mod))

        TheaInspectCommand()
    return printer


if gdb is not None:  # pragma: no cover - executes automatically when sourced in GDB
    register_printers(gdb)
    print(
        "Loaded Thea GDB pretty-printers (TheaLlvmString, TheaLlvmList, TheaLlvmArray, TheaLlvmObj, Optional, Result) + 'thea-inspect'."
    )
