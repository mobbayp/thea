<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="editors/assets/thea-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="editors/assets/thea-light.svg">
    <img src="editors/assets/thea-light.svg" alt="Thea" width="330">
  </picture>
</h1>

Thea is a general-purpose programming language for scripts, native apps and GPU kernels. This early release includes a compiler, command-line tools, a standard library and [examples](examples/). Keep the extracted files together.

## Run your first program

Open a terminal in this directory. These commands run [hello.th](examples/hello.th), which prints `Hello from Thea!`.

**macOS and Linux**

```sh
./bin/thea run examples/hello.th
```

**Windows PowerShell**

```powershell
.\bin\thea.exe run examples\hello.th
```

## Set up the command line

On macOS or Linux, run `./tools/install.sh` to create a symlink. Add `$HOME/.local/bin` to your PATH. Use `./tools/install.sh --uninstall` to remove the symlink. On Windows, add this directory’s `bin` folder to your user PATH.

Run `thea doctor --json` to check the installation. The installed tools run without Python. Building a native executable requires LLVM 23 Clang and the platform tools below. Linux ARM64 also uses these tools for `thea run`.

| Platform | Native build tools |
| --- | --- |
| macOS on Apple Silicon | Xcode Command Line Tools and LLVM 23 with libLTO |
| Linux | LLD and system development files |
| Windows x86-64 | LLD, MSVC x64 tools and Windows SDK in a developer shell |

## Try the examples

Run `thea check examples/iris.th` to check the [Iris animation](examples/iris.th). With the native tools installed, run `thea run examples/iris.th --release -- 42 iris.ppm` to render one frame to a PPM image.

To build your own executable, run `thea build examples/hello.th --release`. Use `thea --help` for available commands.

[MIT license](LICENSE)
