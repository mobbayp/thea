@echo off
setlocal
if /I "%~1"=="bootstrap" goto :bootstrap
if exist "%~dp0thea.exe" goto :run_sibling
if exist "%~dp0..\build\win\thea.exe" goto :run_build
echo thea: native CLI binary is missing; run python tools\build_windows.py --self-host or bin\thea.cmd bootstrap >&2
exit /b 1

:run_sibling
"%~dp0thea.exe" %*
exit /b %ERRORLEVEL%

:run_build
"%~dp0..\build\win\thea.exe" %*
exit /b %ERRORLEVEL%

:bootstrap
if not exist "%~dp0..\tools\build_windows.py" goto :missing_bootstrap
python "%~dp0..\tools\build_windows.py" --self-host
exit /b %ERRORLEVEL%

:missing_bootstrap
echo thea: bootstrap script not found: "%~dp0..\tools\build_windows.py" >&2
exit /b 1
