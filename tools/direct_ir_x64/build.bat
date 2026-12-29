@echo off
setlocal
set "SCRIPT_DIR=%~dp0"
for %%I in ("%SCRIPT_DIR%..\..") do set "REPO_ROOT=%%~fI"
set "OUT_DIR=%REPO_ROOT%\build\win"
set "OUT_EXE=%OUT_DIR%\thea-direct-x64.exe"
set "MANIFEST=%REPO_ROOT%\tools\windows_utf8.manifest"

if not exist "%OUT_DIR%" mkdir "%OUT_DIR%"

set "CLANG="
if defined THEA_WIN_CC if exist "%THEA_WIN_CC%" set "CLANG=%THEA_WIN_CC%"
if not defined CLANG if exist "C:\Program Files\LLVM\bin\clang.exe" set "CLANG=C:\Program Files\LLVM\bin\clang.exe"
if not defined CLANG (
    for %%P in (clang.exe) do if not "%%~$PATH:P"=="" set "CLANG=%%~$PATH:P"
)

if defined CLANG (
    "%CLANG%" -std=c11 -O3 -ffp-contract=off -fno-fast-math ^
        -Wall -Wextra -Werror -D_CRT_SECURE_NO_WARNINGS ^
        "%SCRIPT_DIR%main.c" "%SCRIPT_DIR%parser.c" "%SCRIPT_DIR%opt.c" ^
        "%SCRIPT_DIR%regalloc.c" "%SCRIPT_DIR%x64_emit.c" "%SCRIPT_DIR%pe_writer.c" "%SCRIPT_DIR%elf_writer.c" ^
        -fuse-ld=lld -Wl,/STACK:16777216 ^
        -Wl,/MANIFEST:EMBED -Xlinker "/MANIFESTINPUT:%MANIFEST%" ^
        -lkernel32 -o "%OUT_EXE%"
    if errorlevel 1 exit /b 1
    exit /b 0
)

if defined VSCMD_VER goto :msvc_ready
set "VCVARS="
set "VSWHERE=%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe"
if exist "%VSWHERE%" (
    for /f "usebackq tokens=*" %%I in (`"%VSWHERE%" -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath`) do (
        if exist "%%I\VC\Auxiliary\Build\vcvars64.bat" set "VCVARS=%%I\VC\Auxiliary\Build\vcvars64.bat"
    )
)
if defined VCVARS goto :call_vcvars
for %%P in (
    "%ProgramFiles%\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars64.bat"
    "%ProgramFiles%\Microsoft Visual Studio\2022\Community\VC\Auxiliary\Build\vcvars64.bat"
    "%ProgramFiles%\Microsoft Visual Studio\2022\Professional\VC\Auxiliary\Build\vcvars64.bat"
    "%ProgramFiles%\Microsoft Visual Studio\2022\Enterprise\VC\Auxiliary\Build\vcvars64.bat"
    "%ProgramFiles(x86)%\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars64.bat"
    "%ProgramFiles%\Microsoft Visual Studio\18\BuildTools\VC\Auxiliary\Build\vcvars64.bat"
    "%ProgramFiles%\Microsoft Visual Studio\18\Community\VC\Auxiliary\Build\vcvars64.bat"
    "%ProgramFiles%\Microsoft Visual Studio\18\Professional\VC\Auxiliary\Build\vcvars64.bat"
    "%ProgramFiles%\Microsoft Visual Studio\18\Enterprise\VC\Auxiliary\Build\vcvars64.bat"
    "%ProgramFiles%\Microsoft Visual Studio\2026\BuildTools\VC\Auxiliary\Build\vcvars64.bat"
    "%ProgramFiles%\Microsoft Visual Studio\2026\Community\VC\Auxiliary\Build\vcvars64.bat"
    "%ProgramFiles%\Microsoft Visual Studio\2026\Professional\VC\Auxiliary\Build\vcvars64.bat"
    "%ProgramFiles%\Microsoft Visual Studio\2026\Enterprise\VC\Auxiliary\Build\vcvars64.bat"
    "C:\BuildTools\VC\Auxiliary\Build\vcvars64.bat"
) do (
    if not defined VCVARS if exist %%P set "VCVARS=%%~P"
)
if not defined VCVARS (
    echo ERROR: Neither clang.exe nor Visual Studio C++ Build Tools ^(vcvars64.bat^) was found. 1>&2
    echo Install LLVM/Clang or Visual Studio C++ Build Tools, or run from a Developer Command Prompt. 1>&2
    exit /b 1
)
:call_vcvars
call "%VCVARS%" >nul
if errorlevel 1 exit /b 1
:msvc_ready
set "OBJ_DIR=%OUT_DIR%\direct_x64_obj"
if not exist "%OBJ_DIR%" mkdir "%OBJ_DIR%"
cl /nologo /std:c17 /O2 /MT /W3 /WX /D_CRT_SECURE_NO_WARNINGS "/Fo:%OBJ_DIR%\\" ^
    "%SCRIPT_DIR%main.c" "%SCRIPT_DIR%parser.c" "%SCRIPT_DIR%opt.c" ^
    "%SCRIPT_DIR%regalloc.c" "%SCRIPT_DIR%x64_emit.c" "%SCRIPT_DIR%pe_writer.c" "%SCRIPT_DIR%elf_writer.c" ^
    "/Fe:%OUT_EXE%" /link /incremental:no /STACK:16777216 kernel32.lib
exit /b %errorlevel%
