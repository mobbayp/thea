#!/usr/bin/env python3
"""Zero-dependency VSIX packager & installer for the Thea VS Code / Cursor / Devin extension.

Modern VS Code, Cursor, and Devin ignore raw symlinks in ~/.<editor>/extensions/ unless
registered in extensions.json via `--install-extension <file.vsix>`. This script builds a
standards-compliant .vsix archive from `editors/vscode/` and installs it into every
detected editor CLI on macOS, Windows, or Linux.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

EXT_DIR = Path(__file__).resolve().parent
REPO_ROOT = EXT_DIR.parents[1]

CONTENT_TYPES_XML = """<?xml version="1.0" encoding="utf-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension=".json" ContentType="application/json"/>
  <Default Extension=".js" ContentType="application/javascript"/>
  <Default Extension=".md" ContentType="text/markdown"/>
  <Default Extension=".vsixmanifest" ContentType="text/xml"/>
</Types>
"""

BUNDLE_FILES = [
    "package.json",
    "extension.js",
    "language-configuration.json",
    "README.md",
    "syntaxes/thea.tmLanguage.json",
]


def build_vsix(out_path: Path) -> Path:
    pkg = json.loads((EXT_DIR / "package.json").read_text(encoding="utf-8"))
    publisher = pkg["publisher"]
    name = pkg["name"]
    version = pkg["version"]
    display_name = pkg.get("displayName", name)
    description = pkg.get("description", "")
    categories = ",".join(pkg.get("categories", ["Programming Languages"]))
    engine = pkg.get("engines", {}).get("vscode", "^1.80.0")

    manifest = f"""<?xml version="1.0" encoding="utf-8"?>
<PackageManifest Version="2.0.0" xmlns="http://schemas.microsoft.com/developer/vsx-schema/2011" xmlns:d="http://schemas.microsoft.com/developer/vsx-schema-design/2011">
  <Metadata>
    <Identity Language="en-US" Id="{escape(name)}" Version="{escape(version)}" Publisher="{escape(publisher)}"/>
    <DisplayName>{escape(display_name)}</DisplayName>
    <Description xml:space="preserve">{escape(description)}</Description>
    <Tags>thea,metal,cuda,lsp</Tags>
    <Categories>{escape(categories)}</Categories>
    <GalleryFlags>Public</GalleryFlags>
    <Properties>
      <Property Id="Microsoft.VisualStudio.Code.Engine" Value="{escape(engine)}"/>
      <Property Id="Microsoft.VisualStudio.Code.ExtensionDependencies" Value=""/>
      <Property Id="Microsoft.VisualStudio.Code.ExtensionPack" Value=""/>
      <Property Id="Microsoft.VisualStudio.Code.ExtensionKind" Value="ui,workspace"/>
      <Property Id="Microsoft.VisualStudio.Code.LocalizedLanguages" Value=""/>
    </Properties>
  </Metadata>
  <Installation>
    <InstallationTarget Id="Microsoft.VisualStudio.Code"/>
  </Installation>
  <Dependencies/>
  <Assets>
    <Asset Type="Microsoft.VisualStudio.Code.Manifest" Path="extension/package.json" Addressable="true"/>
    <Asset Type="Microsoft.VisualStudio.Services.Content.Details" Path="extension/README.md" Addressable="true"/>
  </Assets>
</PackageManifest>
"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", CONTENT_TYPES_XML)
        zf.writestr("extension.vsixmanifest", manifest)
        for rel in BUNDLE_FILES:
            src = EXT_DIR / rel
            if not src.is_file():
                raise FileNotFoundError(f"Missing extension file: {src}")
            zf.write(src, f"extension/{rel}")
    return out_path


def find_editor_clis() -> list[tuple[str, str, Path | None]]:
    found: list[tuple[str, str, Path | None]] = []
    home = Path.home()
    sys_name = platform.system()

    candidates: list[tuple[str, list[str], Path | None]] = []
    if sys_name == "Darwin":
        candidates = [
            ("Cursor", [
                "/Applications/Cursor.app/Contents/Resources/app/bin/cursor",
                shutil.which("cursor") or "",
            ], home / ".cursor" / "extensions"),
            ("Devin", [
                "/Applications/Devin.app/Contents/Resources/app/bin/devin-desktop",
                shutil.which("devin-desktop") or "",
            ], home / ".devin" / "extensions"),
            ("VS Code", [
                "/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code",
                shutil.which("code") or "",
            ], home / ".vscode" / "extensions"),
        ]
    elif sys_name == "Windows":
        local_app = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
        candidates = [
            ("VS Code", [
                shutil.which("code.cmd") or "",
                shutil.which("code") or "",
                str(local_app / "Programs" / "Microsoft VS Code" / "bin" / "code.cmd"),
            ], home / ".vscode" / "extensions"),
            ("Cursor", [
                shutil.which("cursor.cmd") or "",
                shutil.which("cursor") or "",
                str(local_app / "Programs" / "cursor" / "resources" / "app" / "bin" / "cursor.cmd"),
            ], home / ".cursor" / "extensions"),
        ]
    else:
        candidates = [
            ("VS Code", [shutil.which("code") or ""], home / ".vscode" / "extensions"),
            ("Cursor", [shutil.which("cursor") or ""], home / ".cursor" / "extensions"),
        ]

    for label, paths, ext_root in candidates:
        for p in paths:
            if p and Path(p).is_file():
                found.append((label, p, ext_root))
                break
    return found


def clean_stale_symlinks(ext_root: Path | None, ext_id_prefix: str) -> None:
    if not ext_root or not ext_root.is_dir():
        return
    for entry in ext_root.iterdir():
        if entry.name.startswith(ext_id_prefix) and entry.is_symlink():
            entry.unlink()


def install_into_editor(label: str, cli: str, ext_root: Path | None, vsix: Path, ext_id: str) -> bool:
    clean_stale_symlinks(ext_root, ext_id)
    cmd = [cli, "--install-extension", str(vsix), "--force"]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if res.returncode != 0:
        print(f"  [WARN] {label} install failed (rc={res.returncode}): {res.stderr.strip() or res.stdout.strip()}")
        return False
    listed = subprocess.run([cli, "--list-extensions"], capture_output=True, text=True, timeout=30)
    ok = ext_id.lower() in {line.strip().lower() for line in listed.stdout.splitlines()}
    print(f"  [{'OK' if ok else 'WARN'}] {label}: {ext_id} installed via {cli} (listed={ok})")
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description="Package & install Thea VS Code/Cursor/Devin VSIX")
    parser.add_argument("--out", type=Path, default=None, help="Output .vsix path")
    parser.add_argument("--package-only", action="store_true", help="Only build .vsix without installing")
    args = parser.parse_args()

    pkg = json.loads((EXT_DIR / "package.json").read_text(encoding="utf-8"))
    ext_id = f"{pkg['publisher']}.{pkg['name']}"
    out_path = args.out or (REPO_ROOT / "build" / f"{pkg['name']}-{pkg['version']}.vsix")
    vsix = build_vsix(out_path)
    print(f"Packaged VSIX: {vsix} ({vsix.stat().st_size:,} bytes)")

    if args.package_only:
        return 0

    clis = find_editor_clis()
    if not clis:
        print("No supported editor CLIs (Cursor, Devin, VS Code) found on this machine.")
        return 0

    installed_any = False
    for label, cli, ext_root in clis:
        if install_into_editor(label, cli, ext_root, vsix, ext_id):
            installed_any = True
    return 0 if installed_any else 1


if __name__ == "__main__":
    raise SystemExit(main())
