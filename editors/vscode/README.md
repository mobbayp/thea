# Thea for Visual Studio Code, Cursor & Devin

Lightweight, zero-dependency editor extension for the **Thea** programming language (`.th` and `.thea`).

## Features

- **Modern TextMate Syntax Highlighting** (`syntaxes/thea.tmLanguage.json` — Oniguruma & GitHub Linguist compatible):
  - Triple-quoted multiline strings (`"""..."""`, `f"""..."""`), f-string interpolation (`f"..."`), and `//` comments
  - Attributes (`@inline`, `@no_alloc`, `@no_block`, `@layout`, `@packed`, `@[A-Za-z_]*`)
  - Declarations (`class`, `layout class`, `opaque class`, `type`, `enum`, `trait`, `impl Trait for Type`, `extern "C"`)
  - Modern Language v2 & GPU types (`Int`, `Float`, `F32`, `F64`, `Bytes`, `ByteBuffer`, `BitSet`, `Deque`, `RingBuffer`, `PriorityQueue`, `Array`, `FixedArray`, `Optional`, `Result`, `Buffer`, `Device`, `Kernel`, `Stream`, `Dim3`, `Size`, `Thread`)
  - Explicit GPU imports (`import metal`, `import cuda`), `mut`/`let`/`pub`/`no_alloc`/`no_block`, and operators (`|>`, `??`, `..=`, `=>`, `->`)
- **Cross-Platform Built-in Language Server (`thea lsp`)**:
  - Automatic toolchain discovery across macOS (`bin/thea-tooling` → `build/mac/thea-tooling` → `build/mac/thea` → `bin/thea`), Linux (`bin/thea-tooling` → `build/linux/thea` → `bin/thea`), Windows (`build/win/thea-tooling.exe` → `build/win/thea.exe` → `bin/thea.exe` → `bin/thea.cmd`), and `PATH`
  - Smooth per-document `didChange` debouncing (`150 ms`, flushed immediately before save or any LSP request)
  - Crash-proof providers (`try/catch` around all LSP requests), bounded auto-restart (up to 3 retries per 60s), and live LSP status bar indicator (`$(sparkle) Thea LSP`)
  - Diagnostics, hover, cross-file go-to-definition, find references, rename, completion, document symbols, and formatting
- **Commands**:
  - `Thea: Run Current File` (`thea.runFile`) — runs the active `.th`/`.thea` file via VS Code Tasks (falling back to the integrated terminal if needed)
  - `Thea: GPU Check Current File` (`thea.gpuCheck`) — runs `tools/thea_agent_mcp.py gpu-check` (requires a source checkout with Python 3) and reports Metal/CUDA hazards in Problems & Output
  - `Thea: Restart Language Server` (`thea.restartServer`)
  - `Thea: Run Toolchain Doctor` (`thea.runDoctor`)

The extension highlights flush-left `public` and `private` headings and `from mod export` for re-exports. In files with visibility sections, the status bar shows the section at the cursor (or first visible line when scrolled off screen). Before the first heading, declarations default to private. The indicator also works with the language server disabled.

## Configuration

| Setting | Default | Description |
| --- | --- | --- |
| `thea.path` | `"thea"` | Path to the `thea` binary. When `"thea"`, auto-discovers native `build/{mac,win}/thea-tooling`, `build/{mac,linux}/thea`, `build/win/thea.exe`, `bin/thea`, `bin/thea.cmd`, or `PATH`. |
| `thea.lsp.enabled` | `true` | Enable the built-in `thea lsp` language server. |
| `thea.lsp.args` | `["lsp"]` | Arguments passed when using an explicit `thea.path` or fallback. |
| `thea.lsp.debounceMs` | `150` | Debounce interval (ms) for `textDocument/didChange` notifications (flushed immediately before save or requests). |

## Local Installation

Package and install the `.vsix` cleanly into VS Code, Cursor, and Devin (modern editors require VSIX registration in `extensions.json` rather than raw symlinks):

```sh
python3 editors/vscode/install_extension.py
```

Or open `editors/vscode` in VS Code / Cursor / Devin and press `F5` to launch an Extension Development Host.
