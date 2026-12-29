#!/usr/bin/env python3
"""Build the direct x64 backend. No LLVM libraries are linked into the driver."""
from __future__ import annotations

import argparse
import hashlib
import os
import platform
import subprocess
import sys
from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parent
ROOT = TOOL_DIR.parents[1]
sys.path.insert(0, str(ROOT / "tools"))

if sys.platform == "win32":
    from build_windows import (
        OBJ_DIR,
        UTF8_MANIFEST,
        WIN_BUILD,
        WIN_LIBS,
        _generate_fast_win_exports_def,
        build_llvm_runtime_objects,
        find_clang,
        find_llvm_nm,
        has_lld,
    )
elif sys.platform == "linux":
    from build_linux import LINUX_BUILD, LINUX_LIBS, build_llvm_runtime_objects, find_clang

C_SOURCES = [
    TOOL_DIR / "main.c",
    TOOL_DIR / "parser.c",
    TOOL_DIR / "opt.c",
    TOOL_DIR / "regalloc.c",
    TOOL_DIR / "x64_emit.c",
    TOOL_DIR / "pe_writer.c",
    TOOL_DIR / "elf_writer.c",
]
HEADERS = [TOOL_DIR / "ir.h"]


def _hash_inputs(tag: str, paths: list[Path]) -> str:
    h = hashlib.sha256(tag.encode("utf-8"))
    for p in paths:
        h.update(p.name.encode("utf-8"))
        h.update(b"\0")
        h.update(p.read_bytes())
        h.update(b"\0")
    return h.hexdigest()


def build_thea_direct_x64(
    clang: str | None = None,
    *,
    rt_objs: list[Path] | None = None,
    force: bool = False,
) -> Path:
    """Use the repository's cached PIC runtime objects on native Linux x64."""
    flags = [
        "-std=c11",
        "-O3",
        "-ffp-contract=off",
        "-fno-fast-math",
        "-Wall",
        "-Wextra",
        "-Werror",
        f"-ffile-prefix-map={ROOT}=.",
    ]
    inputs = [*C_SOURCES, *HEADERS]
    link: list[str] = []
    if sys.platform == "win32":
        cc = clang or find_clang()
        out = WIN_BUILD / "thea-direct-x64.exe"
        inputs.append(UTF8_MANIFEST)
        flags.append("-D_CRT_SECURE_NO_WARNINGS")
        manifest_rel = str(UTF8_MANIFEST.relative_to(ROOT))
        link = [
            *(["-fuse-ld=lld"] if has_lld(cc) else []),
            "-Wl,/STACK:16777216",
            "-Wl,/MANIFEST:EMBED",
            "-Xlinker",
            f"/MANIFESTINPUT:{manifest_rel}",
            "-lkernel32",
        ]
    elif sys.platform == "linux":
        # The runtime cache also emits bitcode and requires Clang. CC may
        # independently select GCC for the C11 backend itself.
        cc = clang or os.getenv("CC") or find_clang()
        out = LINUX_BUILD / "thea-direct-x64"
        if platform.machine().lower() in ("x86_64", "amd64"):
            objects = rt_objs if rt_objs is not None else build_llvm_runtime_objects(find_clang(), force=False, quiet=True)
            inputs.extend(objects)
            rel_objs = [str(o.relative_to(ROOT)) for o in objects]
            link.extend(["-rdynamic", *rel_objs, "-Wl,--no-as-needed"])
        link.extend(LINUX_LIBS)
    elif sys.platform == "darwin":
        cc = clang or os.getenv("CC") or "clang"
        out = ROOT / "build" / "mac" / "thea-direct-x64"
    else:
        raise RuntimeError(f"Unsupported build host {sys.platform}")

    out.parent.mkdir(parents=True, exist_ok=True)
    stamp = out.with_suffix(out.suffix + ".sha256")
    rel_sources = [str(p.relative_to(ROOT)) for p in C_SOURCES]
    rel_out = str(out.relative_to(ROOT))
    cmd = [cc, *flags, *rel_sources, *link, "-o", rel_out]
    key = _hash_inputs("\0".join(cmd), inputs)
    if not force and out.is_file() and stamp.is_file() and stamp.read_text(encoding="utf-8").strip() == key:
        return out

    res = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(
            f"Failed to build {out} (rc={res.returncode}):\n{res.stdout}\n{res.stderr}"
        )
    if res.stderr.strip():
        raise RuntimeError(f"Expected zero compiler warnings building {out}, got:\n{res.stderr}")
    stamp.write_text(key + "\n", encoding="utf-8")
    return out


def build_thea_runtime_win_dll(
    clang: str | None = None,
    rt_objs: list[Path] | None = None,
    *,
    force: bool = False,
) -> Path:
    """Build `build/win/thea_runtime_win.dll` exporting all `thea_*` runtime symbols."""
    cc = clang or find_clang()
    objs = rt_objs if rt_objs is not None else build_llvm_runtime_objects(cc, force=False)
    llvm_nm = find_llvm_nm(cc)
    if llvm_nm is None:
        raise RuntimeError("llvm-nm.exe not found; required to export runtime symbols for thea_runtime_win.dll")

    WIN_BUILD.mkdir(parents=True, exist_ok=True)
    OBJ_DIR.mkdir(parents=True, exist_ok=True)
    def_path = _generate_fast_win_exports_def(llvm_nm, objs, OBJ_DIR / "thea_runtime_win_exports.def")
    out_dll = WIN_BUILD / "thea_runtime_win.dll"
    stamp = out_dll.with_suffix(".dll.sha256")
    key = _hash_inputs(f"{cc}|dll", [def_path, *objs])
    if not force and out_dll.is_file() and stamp.is_file() and stamp.read_text(encoding="utf-8").strip() == key:
        return out_dll

    rel_objs = [str(o.relative_to(ROOT)) for o in objs]
    rel_def = str(def_path.relative_to(ROOT))
    rel_dll = str(out_dll.relative_to(ROOT))
    cmd = [
        cc,
        "-shared",
        *rel_objs,
        *(["-fuse-ld=lld"] if has_lld(cc) else []),
        f"-Wl,/DEF:{rel_def}",
        *WIN_LIBS,
        "-o",
        rel_dll,
    ]
    res = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(
            f"Failed to link {out_dll} (rc={res.returncode}):\n{res.stdout}\n{res.stderr}"
        )
    stamp.write_text(key + "\n", encoding="utf-8")
    return out_dll


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--force", action="store_true", help="Force rebuild even if content hash matches")
    ap.add_argument("--with-runtime", action="store_true", help="Also build the Windows runtime DLL")
    ap.add_argument("--cc", help="C compiler for the driver (Clang on Windows)")
    args = ap.parse_args()

    exe = build_thea_direct_x64(args.cc, force=args.force)
    print(f"Built {exe} ({exe.stat().st_size} bytes)")
    if args.with_runtime and sys.platform == "win32":
        dll = build_thea_runtime_win_dll(args.cc, force=args.force)
        print(f"Built {dll} ({dll.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
