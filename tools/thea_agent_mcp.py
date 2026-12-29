#!/usr/bin/env python3
"""Serve newline-delimited MCP requests over stdio, or run a single tool via CLI.

Darwin uses libsandbox and per-job working directories. Windows uses Job
Objects for process lifetime and resource limits. Its restricted environment
and workspace checks alone do not provide kernel filesystem isolation.
"""

from __future__ import annotations

import argparse
import base64
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, suppress
import ctypes
import hashlib
import json
import math
import os
from pathlib import Path
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

IS_WIN = sys.platform == "win32"
BASE = Path(__file__).resolve().parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
import thea_agent_dx as _dx
THEA = Path(os.environ.get("THEA_ROOT", str(BASE.parent))).resolve()
EXTRA_ROOTS = tuple(
    Path(p).resolve() for p in os.environ.get("THEA_MCP_EXTRA_ROOTS", "").split(os.pathsep) if p.strip()
)
LIBRARY = THEA / "library"


def _resolve_build_dir(repo_root: Path, sub: str, probe_name: str) -> Path:
    """Resolve `repo_root/sub`, falling back read-only to the main git checkout in worktrees."""
    local = repo_root / sub
    if (local / probe_name).is_file():
        return local
    git_marker = repo_root / ".git"
    if git_marker.is_file():
        with suppress(OSError):
            txt = git_marker.read_text(encoding="utf-8", errors="replace").strip()
            if txt.startswith("gitdir:"):
                gd = Path(txt.split(":", 1)[1].strip())
                if not gd.is_absolute():
                    gd = (repo_root / gd).resolve()
                common = gd / "commondir"
                if common.is_file():
                    cdir = (gd / common.read_text(encoding="utf-8", errors="replace").strip()).resolve()
                    cand = cdir.parent / sub
                    if (cand / probe_name).is_file():
                        return cand
    return local


if IS_WIN:
    BUILD = _resolve_build_dir(THEA, "build/win", "thea-compiler.exe")
    WORK = Path(os.environ.get("THEA_MCP_WORK", str(THEA / "build/win/.mcp-jobs"))).resolve()
    COMPILER = BUILD / "thea-compiler.exe"
    FAST = BUILD / "thea-fast-win.exe"
    _env_cc = os.environ.get("THEA_WIN_CC", "").strip()
    _default_cc = Path(r"C:\Program Files\LLVM\bin\clang.exe")
    if _env_cc and Path(_env_cc).is_file():
        CLANG = Path(_env_cc)
    elif _default_cc.is_file():
        CLANG = _default_cc
    else:
        CLANG = Path(shutil.which("clang") or _default_cc)
    OBJECTS = [BUILD / "obj" / (name + ".obj") for name in
               ("thea_llvm_runtime", "callback_scope", "threads", "sys", "cuda_bridge", "owned_buffer", "arena")]
    TARGET = "x86_64-pc-windows-msvc"
    UTF8_MANIFEST = THEA / "tools/windows_utf8.manifest"
    LIBC = None
else:
    BUILD = _resolve_build_dir(THEA, "build/mac", "thea-compiler")
    WORK = Path(os.environ.get("THEA_MCP_WORK", str(THEA / "build/mac/.mcp-jobs"))).resolve()
    COMPILER = BUILD / "thea-compiler"
    FAST = BUILD / "thea-fast-m6"
    CLANG = Path("/opt/homebrew/opt/llvm/bin/clang")
    if not CLANG.is_file():
        CLANG = Path("/usr/bin/clang")
    OBJECTS = [BUILD / "obj" / (name + ".o") for name in
               ("thea_llvm_runtime", "callback_scope", "threads", "sys", "owned_buffer", "arena")]
    TARGET = "aarch64-apple-darwin"
    UTF8_MANIFEST = None
    LIBC = ctypes.CDLL(None)
CLOCK = time.perf_counter
MAX_SOURCE = 16 << 20
MAX_STREAM = 1 << 20
MAX_FRAME = 1 << 20
LOCAL = threading.local()
ISOLATED = False
_FAST_DEV_CACHE: dict[tuple[str, int, int], bool] = {}


def ms(start):
    return round((CLOCK() - start) * 1000, 3)


def compact(obj):
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


class ToolError(Exception):
    def __init__(self, message, **details):
        super().__init__(message)
        self.data = {"error": message, **details}


def setup_work():
    if WORK.is_symlink():
        raise ToolError("Refusing a symlink for the job directory")
    WORK.mkdir(parents=True, exist_ok=True, mode=0o700)


_WIN_SEM_FAILCRITICALERRORS = 0x0001
_WIN_SEM_NOGPFAULTERRORBOX = 0x0002
_WIN_SEM_NOOPENFILEERRORBOX = 0x8000
_WIN_NO_WER_ERROR_MODE = (
    _WIN_SEM_FAILCRITICALERRORS
    | _WIN_SEM_NOGPFAULTERRORBOX
    | _WIN_SEM_NOOPENFILEERRORBOX
)
_WIN_CREATE_NO_WINDOW = 0x08000000
_WIN_SPAWN_LOCK = threading.Lock()


@contextmanager
def _win_suppress_wer_error_mode(k32):
    """Temporarily set SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX | SEM_NOOPENFILEERRORBOX
    around Windows child process creation so crashing binaries exit immediately without
    stalling on Windows Error Reporting (WerFault), restoring the exact prior mode on exit.
    Serialized via _WIN_SPAWN_LOCK so concurrent worker threads never clobber process state.
    """
    with _WIN_SPAWN_LOCK:
        prev = k32.SetErrorMode(_WIN_NO_WER_ERROR_MODE)
        combined = prev | _WIN_NO_WER_ERROR_MODE
        if combined != _WIN_NO_WER_ERROR_MODE:
            k32.SetErrorMode(combined)
        try:
            yield combined
        finally:
            k32.SetErrorMode(prev)


def _darwin_read_allowlist():
    """Return canonical macOS subpath allowlist for Seatbelt `file-read-data`."""
    home_real = os.path.realpath(os.path.expanduser("~"))
    unsafe_broad = {"/", "/Users", "/private", "/private/etc", "/etc", "/private/var", "/var", home_real}
    subpaths: list[str] = [
        # System frameworks, dynamic linker cache, standard binaries & toolchain SDKs
        "/System",
        "/usr/lib",
        "/usr/share",
        "/usr/bin",
        "/usr/sbin",
        "/usr/include",
        "/usr/libexec",
        "/bin",
        "/sbin",
        "/dev",
        "/Library/Developer",
        "/Library/Apple",
        "/Library/Frameworks",
        "/Applications/Xcode.app",
        "/opt/homebrew",
        "/private/var/db/dyld",
        "/private/var/db/timezone",
        "/private/var/select",
    ]
    # Active Python runtime prefixes (so in-process sandbox_init keeps stdlib imports working)
    py_candidates = [
        sys.prefix,
        sys.base_prefix,
        sys.exec_prefix,
        str(Path(sys.executable).resolve().parent),
        str(Path(sys.executable).resolve().parent.parent),
    ]
    for p in py_candidates:
        rp = os.path.realpath(p)
        if rp and rp not in unsafe_broad and os.path.exists(rp):
            subpaths.append(rp)
    # Repo, tool directory, resolved build dir (including worktree fallback), job workdir, extra roots
    for root in (THEA, BASE, BUILD, WORK, *EXTRA_ROOTS):
        rp = os.path.realpath(str(root))
        if rp and rp not in unsafe_broad:
            subpaths.append(rp)
    # Deduplicate preserving order
    return list(dict.fromkeys(subpaths))


def _sbpl_quote(p: str) -> str:
    """Quote a path as a Darwin Seatbelt (TinyScheme) string literal.

    Darwin SBPL accepts raw UTF-8 bytes and does NOT decode JSON `\\uXXXX` escapes,
    so we emit `ensure_ascii=False` and fail-closed on NUL/CR/LF/control bytes.
    """
    if not isinstance(p, str) or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in p):
        raise ToolError("Invalid control character in Seatbelt path")
    return json.dumps(p, ensure_ascii=False)


def _darwin_sensitive_deny_rules():
    """Defense-in-depth trailing deny rules blocking host secrets even if broad roots are passed."""
    home_real = os.path.realpath(os.path.expanduser("~"))
    literals = [
        "/etc/passwd",
        "/private/etc/passwd",
        "/etc/master.passwd",
        "/private/etc/master.passwd",
        "/etc/sudoers",
        "/private/etc/sudoers",
    ]
    subpaths = [
        "/private/etc/sudoers.d",
        os.path.join(home_real, ".ssh"),
        os.path.join(home_real, ".aws"),
        os.path.join(home_real, ".gnupg"),
        os.path.join(home_real, ".kube"),
        os.path.join(home_real, ".docker"),
        os.path.join(home_real, ".config", "gcloud"),
        os.path.join(home_real, "Library", "Keychains"),
    ]
    home_literals = [
        os.path.join(home_real, ".netrc"),
        os.path.join(home_real, ".git-credentials"),
        os.path.join(home_real, ".npmrc"),
        os.path.join(home_real, ".pypirc"),
    ]
    clauses = [f"(literal {_sbpl_quote(p)})" for p in (*literals, *home_literals)]
    clauses.extend(f"(subpath {_sbpl_quote(p)})" for p in subpaths)
    return " ".join(clauses)


def policy():
    """Return Darwin Seatbelt SBPL profile with strict write MAC, no outbound network,
    and default-deny `file-read-data` allowing only required system/toolchain/repo/job paths.
    """
    work_real = os.path.realpath(str(WORK))
    allow_subpaths = " ".join(f"(subpath {_sbpl_quote(p)})" for p in _darwin_read_allowlist())
    allow_literals = " ".join(
        f"(literal {_sbpl_quote(p)})"
        for p in (
            "/",
            "/private/etc/localtime",
            "/etc/localtime",
            "/dev/null",
            "/dev/urandom",
            "/dev/random",
            "/Library/Preferences/com.apple.dt.Xcode.plist",
        )
    )
    deny_sensitive = _darwin_sensitive_deny_rules()
    return (
        '(version 1)'
        '(allow default)'
        '(deny network-outbound)'
        '(deny file-write*)'
        '(allow file-write* (literal "/dev/null") (subpath "/dev/fd")'
        f' (subpath {_sbpl_quote(work_real)}))'
        '(deny file-read-data)'
        '(deny file-read-xattr)'
        f'(allow file-read-data {allow_literals} {allow_subpaths})'
        f'(allow file-read-xattr {allow_literals} {allow_subpaths})'
        f'(deny file-read-data {deny_sensitive})'
        f'(deny file-read-xattr {deny_sensitive})'
    )


if IS_WIN:
    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _CREATE_SUSPENDED = 0x00000004
    _WAIT_OBJECT_0 = 0x00000000
    _WIN_K32 = None
    _WIN_NTDLL = None
    _WIN_API_LOCK = threading.Lock()

    class _WinIoCounters(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _WinJobBasicLimitInfo(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", ctypes.c_uint32),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", ctypes.c_uint32),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", ctypes.c_uint32),
            ("SchedulingClass", ctypes.c_uint32),
        ]

    class _WinJobExtendedLimitInfo(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _WinJobBasicLimitInfo),
            ("IoInfo", _WinIoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    def _win_apis():
        global _WIN_K32, _WIN_NTDLL
        if _WIN_K32 is None:
            with _WIN_API_LOCK:
                if _WIN_K32 is None:
                    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                    k32.CreateJobObjectW.restype = ctypes.c_void_p
                    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
                    k32.SetInformationJobObject.restype = ctypes.c_int
                    k32.SetInformationJobObject.argtypes = [
                        ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32
                    ]
                    k32.AssignProcessToJobObject.restype = ctypes.c_int
                    k32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
                    k32.TerminateJobObject.restype = ctypes.c_int
                    k32.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
                    k32.TerminateProcess.restype = ctypes.c_int
                    k32.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
                    k32.WaitForSingleObject.restype = ctypes.c_uint32
                    k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
                    k32.CloseHandle.restype = ctypes.c_int
                    k32.CloseHandle.argtypes = [ctypes.c_void_p]
                    k32.SetErrorMode.restype = ctypes.c_uint
                    k32.SetErrorMode.argtypes = [ctypes.c_uint]
                    ntdll = ctypes.WinDLL("ntdll")
                    ntdll.NtResumeProcess.restype = ctypes.c_long
                    ntdll.NtResumeProcess.argtypes = [ctypes.c_void_p]
                    _WIN_NTDLL = ntdll
                    _WIN_K32 = k32
        return _WIN_K32, _WIN_NTDLL

    def _win_create_job():
        k32, _ = _win_apis()
        hjob = k32.CreateJobObjectW(None, None)
        if not hjob:
            raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")
        info = _WinJobExtendedLimitInfo()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(
            hjob, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(info), ctypes.sizeof(info)
        ):
            err = ctypes.get_last_error()
            k32.CloseHandle(hjob)
            raise OSError(err, "SetInformationJobObject failed")
        return hjob

    def _win_env(cwd):
        env = {}
        # Preserve only read-only OS/SDK discovery variables needed by Win32 DLLs and Clang/MSVC.
        for key in (
            "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC",
            "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA", "COMMONPROGRAMFILES",
            "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
            "THEA_LLVM_DLL", "INCLUDE", "LIB",
        ):
            val = os.environ.get(key)
            if val:
                env[key] = val
        sysroot = env.get("SYSTEMROOT", r"C:\Windows")
        path_parts = [str(CLANG.parent), str(Path(sysroot) / "System32"), sysroot]
        env["PATH"] = os.pathsep.join(dict.fromkeys(path_parts))
        env["HOME"] = cwd
        env["USERPROFILE"] = cwd
        env["TMP"] = cwd
        env["TEMP"] = cwd
        env["APPDATA"] = cwd
        env["LOCALAPPDATA"] = cwd
        env["XDG_CACHE_HOME"] = cwd
        env["CLANG_MODULE_CACHE_PATH"] = str(Path(cwd) / "clang-cache")
        return env

    class _WinJobDir:
        def __init__(self):
            self._td = tempfile.TemporaryDirectory(dir=WORK, prefix="job-")

        def __enter__(self):
            return self._td.name

        def __exit__(self, *_):
            for attempt in range(8):
                try:
                    self._td.cleanup()
                    return
                except PermissionError:
                    if attempt == 7:
                        shutil.rmtree(self._td.name, ignore_errors=True)
                        return
                    time.sleep(0.015)


def isolate():
    """Initialize platform isolation (Darwin libsandbox MAC on macOS; Win32 Job Objects on Windows)."""
    global ISOLATED
    setup_work()
    if ISOLATED:
        return
    if sys.platform == "darwin":
        lib = ctypes.CDLL("/usr/lib/libsandbox.dylib")
        error = ctypes.c_char_p()
        if lib.sandbox_init(policy().encode(), 0, ctypes.byref(error)):
            raise ToolError("Cannot restrict job writes", reason=(error.value or b"").decode())
        ISOLATED = True
        return
    if IS_WIN:
        k32, _ = _win_apis()
        hjob = _win_create_job()
        k32.CloseHandle(hjob)
        ISOLATED = True
        return
    raise ToolError("This toolchain requires macOS or Windows")


def job():
    setup_work()
    if IS_WIN:
        return _WinJobDir()
    return tempfile.TemporaryDirectory(dir=WORK, prefix="job-")


def source_path(value, *, directory=False):
    path = Path(value).resolve(strict=True)
    if not any(path.is_relative_to(root) for root in (BASE, THEA, *EXTRA_ROOTS)):
        raise ToolError("Path must be within the harness workspace, Thea checkout, or THEA_MCP_EXTRA_ROOTS")
    if directory:
        if not path.is_dir():
            raise ToolError("Expected a directory")
    elif not path.is_file() or path.suffix not in (".th", ".thea"):
        raise ToolError("Expected a regular .th or .thea file")
    elif path.stat().st_size > MAX_SOURCE:
        raise ToolError("Source exceeds 16 MiB")
    return path


def cancelled():
    event = getattr(LOCAL, "cancel", None)
    return event is not None and event.is_set()


def spawn(argv, cwd, env, out_fd, err_fd):
    """Darwin spawn.h. Python's os.posix_spawn lacks the chdir file action.
    Set cwd in the child, keeping other concurrent jobs' directories untouched.
    """
    lib = LIBC
    actions, attr = ctypes.c_void_p(), ctypes.c_void_p()
    pid = ctypes.c_int()

    def check(rc):
        if rc:
            raise OSError(rc, os.strerror(rc), str(argv[0]))

    def vector(strings):
        return (ctypes.c_char_p * (len(strings) + 1))(*map(os.fsencode, strings), None)

    with ExitStack() as cleanup:
        check(lib.posix_spawn_file_actions_init(ctypes.byref(actions)))
        cleanup.callback(lib.posix_spawn_file_actions_destroy, ctypes.byref(actions))
        check(lib.posix_spawnattr_init(ctypes.byref(attr)))
        cleanup.callback(lib.posix_spawnattr_destroy, ctypes.byref(attr))
        # Darwin sys/spawn.h. Start a session and close all unlisted descriptors.
        setsid, cloexec_default = 0x0400, 0x4000
        check(lib.posix_spawnattr_setflags(ctypes.byref(attr), ctypes.c_short(setsid | cloexec_default)))
        files = ctypes.byref(actions)
        check(lib.posix_spawn_file_actions_addchdir(files, os.fsencode(cwd)))
        check(lib.posix_spawn_file_actions_addopen(files, 0, b"/dev/null", os.O_RDONLY, 0))
        check(lib.posix_spawn_file_actions_adddup2(files, out_fd, 1))
        check(lib.posix_spawn_file_actions_adddup2(files, err_fd, 2))
        check(lib.posix_spawn(ctypes.byref(pid), os.fsencode(argv[0]), files, ctypes.byref(attr),
                              vector(argv), vector([f"{k}={v}" for k, v in env.items()])))
    return pid.value


def _execute_win32(argv, cwd, timeout_ms=15000, limit=MAX_STREAM):
    """Windows execution inside a Win32 Job Object (KILL_ON_JOB_CLOSE) with
    race-free suspended assignment, bounded async stream draining, and strict
    wall-clock/cancellation process-tree termination."""
    if cancelled():
        raise ToolError("Cancelled")
    k32, ntdll = _win_apis()
    cwd = str(cwd)
    env = _win_env(cwd)
    start = CLOCK()
    deadline = start + timeout_ms / 1000
    hjob = _win_create_job()
    proc = None
    out_buf, err_buf = bytearray(), bytearray()
    overflow = threading.Event()
    threads = []
    failure = None
    terminated = False
    try:
        with _win_suppress_wer_error_mode(k32):
            proc = subprocess.Popen(
                [str(a) for a in argv],
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                creationflags=(
                    subprocess.CREATE_NEW_PROCESS_GROUP
                    | _CREATE_SUSPENDED
                    | _WIN_CREATE_NO_WINDOW
                ),
            )
        hproc = ctypes.c_void_p(int(proc._handle))
        if not k32.AssignProcessToJobObject(hjob, hproc):
            err_code = ctypes.get_last_error()
            k32.TerminateProcess(hproc, 1)
            raise OSError(err_code, "AssignProcessToJobObject failed")
        if ntdll.NtResumeProcess(hproc) != 0:
            k32.TerminateJobObject(hjob, 1)
            raise OSError("NtResumeProcess failed")

        def drain(stream, target):
            try:
                while True:
                    chunk = stream.read(65536)
                    if not chunk:
                        break
                    if len(target) + len(chunk) > limit:
                        overflow.set()
                        break
                    target.extend(chunk)
            except OSError:
                pass
            finally:
                with suppress(OSError):
                    stream.close()

        for stream, target in ((proc.stdout, out_buf), (proc.stderr, err_buf)):
            t = threading.Thread(target=drain, args=(stream, target), daemon=True)
            t.start()
            threads.append(t)

        while True:
            if cancelled():
                terminated = True
                k32.TerminateJobObject(hjob, 1)
                raise ToolError("Cancelled")
            if overflow.is_set():
                terminated = True
                k32.TerminateJobObject(hjob, 1)
                raise ToolError("Output limit exceeded", limit_bytes=limit)
            left = deadline - CLOCK()
            if left <= 0:
                terminated = True
                failure = f"Timeout after {timeout_ms} ms"
                k32.TerminateJobObject(hjob, 1)
                break
            wait_ms = max(1, min(15, int(left * 1000)))
            res = k32.WaitForSingleObject(hproc, wait_ms)
            if res == _WAIT_OBJECT_0:
                break
    finally:
        if proc is not None:
            # Record exit status first so TerminateJobObject cannot clobber an already-exited child's rc,
            # while still terminating any lingering grandchild holding pipe handles open.
            proc.poll()
            if hjob:
                k32.TerminateJobObject(hjob, 1)
            with suppress(subprocess.TimeoutExpired, OSError):
                proc.wait(timeout=3)
            for t in threads:
                t.join(timeout=1.0)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    with suppress(OSError):
                        stream.close()
        if hjob:
            # Close hjob only after all drain threads have joined (no handle-recycle race).
            k32.CloseHandle(hjob)
    if overflow.is_set():
        raise ToolError("Output limit exceeded", limit_bytes=limit)
    rc = proc.returncode if proc is not None and proc.returncode is not None else 1
    return rc, bytes(out_buf), bytes(err_buf), ms(start), failure


def execute(argv, cwd, timeout_ms=15000, limit=MAX_STREAM):
    """Drain both streams with bounds. Kill the whole process group on failure."""
    if IS_WIN:
        return _execute_win32(argv, cwd, timeout_ms, limit)
    cwd = str(cwd)
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin", "LANG": "en_US.UTF-8",
           "HOME": cwd, "TMPDIR": cwd + "/", "TMP": cwd, "TEMP": cwd,
           "XDG_CACHE_HOME": cwd, "CLANG_MODULE_CACHE_PATH": cwd + "/clang-cache"}
    if not ISOLATED:  # imported calls should not change the caller's sandbox
        argv = ["/usr/bin/sandbox-exec", "-p", policy(), *argv]
    if cancelled():
        raise ToolError("Cancelled")
    start = CLOCK()
    deadline = start + timeout_ms / 1000
    status = failure = None
    with ExitStack() as readers:
        with ExitStack() as writers:
            pipes = []
            for _ in range(2):
                r, w = os.pipe()
                readers.callback(os.close, r)
                writers.callback(os.close, w)
                pipes.append((r, w))
            (out, out_fd), (err, err_fd) = pipes
            pid = spawn(argv, cwd, env, out_fd, err_fd)
        chunks = {out: bytearray(), err: bytearray()}
        reading = list(chunks)
        try:
            while True:
                if cancelled():
                    raise ToolError("Cancelled")
                if not reading:
                    # A program may close both streams and keep running.
                    child, exit_status = os.waitpid(pid, os.WNOHANG)
                    if child:
                        status = exit_status
                        break
                left = deadline - CLOCK()
                if left <= 0:
                    failure = f"Timeout after {timeout_ms} ms"
                    break
                if not reading:
                    time.sleep(min(0.0005, left))
                    continue
                for fd in select.select(reading, [], [], min(left, 0.05))[0]:
                    data = os.read(fd, 65536)
                    if not data:
                        reading.remove(fd)
                    elif len(chunks[fd]) + len(data) > limit:
                        raise ToolError("Output limit exceeded", limit_bytes=limit)
                    else:
                        chunks[fd].extend(data)
        finally:
            if status is None:
                with suppress(ProcessLookupError):
                    os.killpg(pid, signal.SIGKILL)
                _, status = os.waitpid(pid, 0)
    return os.waitstatus_to_exitcode(status), bytes(chunks[out]), bytes(chunks[err]), ms(start), failure


def checked(argv, cwd, *, limit=MAX_STREAM, timeout_ms=15000):
    rc, out, err, _, failure = execute(argv, cwd, timeout_ms, limit)
    if failure or rc:
        raise ToolError(failure or f"{Path(argv[0]).name} failed", exit_code=rc,
                        detail=(err or out)[:4096].decode(errors="replace"))
    return out


def frontend(path, cwd, *, outline=False):
    args = [COMPILER, "--diagnostics=json", "outline-json" if outline else "check",
            path, "", LIBRARY]
    rc, out, err, _, failure = execute(args, cwd, limit=16 << 20)
    if not failure and rc in (0, 1):
        with suppress(ValueError, UnicodeError):
            value = json.loads(out)
            if outline and rc == 0 and isinstance(value, dict) and "functions" in value:
                return value
            if isinstance(value, list) and all(isinstance(d, dict) for d in value):
                if rc and value and outline:
                    raise ToolError("Outline failed", diagnostics=value)
                if not outline and (not rc or value):
                    return value
    raise ToolError(failure or "Invalid compiler response", exit_code=rc,
                    detail=(err or out)[:2048].decode(errors="replace"))


def thea_outline(path):
    src = source_path(path)
    with job() as cwd:
        data = frontend(src, cwd, outline=True)
    rows = []

    def add(item, kind, signature):
        rows.append([item["line"], item.get("visibility", ""), kind, signature])

    for group, kind in (("functions", "fn"), ("classes", "class"), ("globals", "let"),
                        ("traits", "trait"), ("types", "type"), ("impls", "impl")):
        for symbol in data.get(group, []):
            name = symbol.get("name", "")
            if symbol.get("type_params"):
                name += "[" + ", ".join(symbol["type_params"]) + "]"
            if group == "impls":
                name = symbol["trait"] + " for " + symbol["target"]
            elif symbol.get("target"):
                name += " = " + symbol["target"]
            label = symbol.get("signature", name)
            if symbol.get("async"):
                label = "async " + label
            if symbol.get("opaque"):
                label = "opaque " + label
            add(symbol, "mut" if symbol.get("mutable") else kind, label)
            for field in symbol.get("fields", []):
                add(field, "field", f"{name}.{field['name']}: {field['type']}")
            for variant in symbol.get("variants", []):
                values = ", ".join(f["type"] for f in variant["fields"])
                add(variant, "variant", f"{name}.{variant['name']}({values})")
            for method in symbol.get("methods", []):
                add(method, "method", name + "." + method["signature"])
    result = {"columns": ["line", "visibility", "kind", "signature"], "symbols": sorted(rows)}
    if data["imports"]:
        result["imports"] = [{k: v for k, v in imp.items() if v and k not in ("col", "kind")}
                             for imp in data["imports"]]
    return result


# All spans are one-based UTF-8 byte columns with an exclusive end. An edit
# replaces exactly one span on one line. The replacement may contain a newline.
def candidate(d, lines):
    number, msg = d["line"], d["message"]
    if not 1 <= number <= len(lines):
        return None
    row = lines[number - 1].rstrip(b"\r")
    lo, hi = d["col"] - 1, d["end_col"] - 1
    if not 0 <= lo <= hi <= len(row):
        return None
    if msg == "self is not a mut binding" and re.match(rb" +self\.\w+ *=", row):
        # Walk out through real indentation levels. Never edit a different method.
        indent = len(row) - len(row.lstrip())
        for n in range(number - 1, 0, -1):
            header = lines[n - 1]
            if not header.strip() or header.lstrip().startswith(b"//"):
                continue
            width = len(header) - len(header.lstrip())
            if width >= indent:
                continue
            match = re.match(rb" +(?:private +)?\w+ *\( *(self)\b *(?:,|\))", header)
            if match:
                return n, *match.span(1), b"mut self"
            indent = width
            if not indent:
                break
    if re.fullmatch(rb"export *(?://.*)?", row) and msg == "expected an exported name":
        return number, 0, 6, b"public"
    # Inline 'public fn(...)' and 'export fn(...)' need a line break in v2.
    prefix = re.match(rb"^(export|public|private) +(?=(?:class |trait |type |\w+ *(?:\(|=)))", row)
    if prefix and d["code"] in ("TH100", "TH101"):
        word = b"private" if prefix[1] == b"private" else b"public"
        return number, 0, prefix.end(), word + (b"\r\n" if lines[number-1].endswith(b"\r") else b"\n")
    if "without a colon" in msg and re.fullmatch(rb"(public|private) *: *(?://.*)?", row):
        pos = row.index(b":")
        return number, pos, pos + 1, b""
    if msg == "expected newline, got :" and row[lo:hi] == b":":
        return number, lo, hi, b""
    if msg == "expected newline or ;, got )" and row[lo:hi] == b")":
        return number, lo, hi, b""
    if msg.startswith("expected ), got ") and not row[lo:].strip():
        if not row and number > 1:
            number -= 1
            row = lines[number - 1].rstrip(b"\r")
        pos = len(row.rstrip())
        if pos and b"//" not in row and row.count(b"(") == row.count(b")") + 1:
            return number, pos, pos, b")"
    names = d.get("did_you_mean", [])
    if (msg.startswith("undefined name ") and len(names) == 1
            and re.fullmatch(r"[a-zA-Z_]\w*", names[0], re.ASCII)
            and re.fullmatch(rb"[a-zA-Z_]\w*", row[lo:hi])
            and msg.startswith("undefined name " + row[lo:hi].decode() + ";")):
        return number, lo, hi, names[0].encode()
    return None


def verified_patch(src, original, edit, cwd, *, legacy=False):
    if not edit:
        return None
    # A scratch copy cannot in general reproduce sibling/module resolution.
    if re.search(rb"(?m)^[ \t]*(?:public[ \t]+)?(?:from|import)\b", original):
        return None
    number, lo, hi, new = edit
    lines = original.split(b"\n")
    row = lines[number - 1]
    old = row[lo:hi]
    lines[number - 1] = row[:lo] + new + row[hi:]
    other = Path(cwd) / src.name
    other.write_bytes(b"\n".join(lines))
    if frontend(other, cwd):
        return None
    if legacy:
        # A valid export manifest must keep every declaration's visibility.
        before = frontend(src, cwd, outline=True)
        after = frontend(other, cwd, outline=True)
        for item in (before, after):
            item.pop("file", None)
            item.pop("visibility_sections", None)
        if before != after:
            return None
    elif old.rstrip() in (b"export", b"public", b"private"):
        # An inline marker on a call is not an exported declaration. Also
        # reject a section that would unintentionally expose a second name.
        outline = frontend(other, cwd, outline=True)
        next_section = min((sec["line"] for sec in outline["visibility_sections"]
                            if sec["line"] > number), default=len(lines) + 2)
        scope = [item for group in ("functions", "types", "classes", "globals", "traits")
                 for item in outline[group] if number < item["line"] < next_section]
        if not scope or any(item["visibility"] != new.strip().decode() for item in scope):
            return None
        if b"\n" in new and (len(scope) != 1 or scope[0]["line"] != number + 1):
            return None
    if original != src.read_bytes():
        return None
    return {"line": number, "col": lo + 1, "end_col": hi + 1, "old": old.decode(),
            "new": new.decode(), "verified": True, "sha256": hashlib.sha256(original).hexdigest()}


def thea_check(path):
    src = source_path(path)
    original = src.read_bytes()
    with job() as cwd:
        raw = frontend(src, cwd)
        result = {"ok": not raw, "diagnostics": []}
        if not raw and b"export" not in original:
            return result
        if original != src.read_bytes():
            raise ToolError("Source changed during check. Retry with the current file.")
        lines = original.split(b"\n")
        for d in raw:
            diag = {k: d[k] for k in ("code", "severity", "file", "line", "col", "end_col", "message")}
            diag["snippet"] = d.get("source_line", "")
            if d.get("did_you_mean"):
                diag["did_you_mean"] = d["did_you_mean"]
            same_file = (
                os.path.normcase(os.path.normpath(d["file"])) == os.path.normcase(os.path.normpath(str(src)))
                if IS_WIN else d["file"] == str(src)
            )
            if len(raw) == 1 and same_file and 1 <= d["line"] <= len(lines):
                row = lines[d["line"] - 1].rstrip(b"\r")
                diag["snippet"] = row.decode(errors="replace")
                if not row and d["line"] > 1:
                    diag["previous_line"] = lines[d["line"] - 2].rstrip(b"\r").decode(errors="replace")
                with suppress(ToolError, OSError, UnicodeError):
                    patch = verified_patch(src, original, candidate(d, lines), cwd)
                    if patch:
                        diag["suggested_patch"] = patch
            result["diagnostics"].append(diag)
        if not raw:
            for n, row in enumerate(lines, 1):
                match = re.fullmatch(rb"export +\w+(?: *, *\w+)* *(?://.*)?\r?", row)
                if match:
                    info = {"line": n, "message": "Legacy export manifest"}
                    end = len(row.split(b"//")[0].rstrip())
                    with suppress(ToolError, OSError, UnicodeError):
                        patch = verified_patch(src, original, (n, 0, end, b"public"), cwd, legacy=True)
                        if patch:
                            info["suggested_patch"] = patch
                    result["advisories"] = [info]
                    break
        return result


# Only the final driver footer is metadata. Preserve program output verbatim,
# including trailing whitespace and any earlier timing-like text.
TIMING = re.compile(
    rb"\[thea-fast-(?:m6|win)(?::(?P<tier>[^:\]\n]+)(?::[^\]\n]+)?)?\] compile=(?P<compile>\d+(?:\.\d+)?)ms "
    rb"\([^\n]*\) exec=(?P<run>\d+(?:\.\d+)?)ms total=\d+(?:\.\d+)?ms\r?\n?\Z"
)


def run_result(rc, out, err, wall, failure, *, compile_ms=None, run_ms=None):
    data = {"exit_code": rc, "compile_ms": compile_ms, "run_ms": run_ms, "wall_ms": wall}
    for name, stream in (("stdout", out), ("stderr", err)):
        try:
            data[name] = stream.decode("utf-8")
        except UnicodeDecodeError:
            data[name] = stream.decode(errors="replace")
            data[name + "_base64"] = base64.b64encode(stream).decode("ascii")
    if failure:
        data.update(error=failure, timed_out=True)
    return data


def _fast_supports_dev():
    if not IS_WIN:
        return True
    try:
        st = FAST.stat()
    except OSError:
        return False
    key = (str(FAST), st.st_mtime_ns, st.st_size)
    cached = _FAST_DEV_CACHE.get(key)
    if cached is not None:
        return cached
    supported = False
    with suppress(OSError, ToolError):
        with job() as cwd:
            _, out, err, _, failure = execute([FAST, "--help"], cwd, timeout_ms=5000)
        supported = (not failure) and (b"--dev" in (out + err))
    _FAST_DEV_CACHE[key] = supported
    return supported


def jit(src, mode, timeout_ms):
    if mode not in ("dev", "O3") or type(timeout_ms) is not int or not 1 <= timeout_ms <= 120000:
        raise ToolError("Expected mode dev or O3 and timeout_ms in 1..120000")
    if mode == "dev":
        flag = "--dev" if _fast_supports_dev() else "-O0"
    else:
        flag = "-O3"
    with job() as cwd:
        rc, out, err, wall, failure = execute(
            [FAST, flag, "--timing", "--compiler", COMPILER, "--library", LIBRARY, src],
            cwd, timeout_ms)
    timing = TIMING.search(err)
    compile_ms = run_ms = None
    allowed_tiers = (None, b"dev", b"O0") if mode == "dev" else (None, b"O3")
    if timing and timing["tier"] in allowed_tiers:
        compile_ms, run_ms = float(timing["compile"]), float(timing["run"])
        err = err[:timing.start()]
    return run_result(rc, out, err, wall, failure, compile_ms=compile_ms, run_ms=run_ms)


def thea_fast_run(path, mode="dev", timeout_ms=5000):
    return jit(source_path(path), mode, timeout_ms)


def emit_args(src, output):
    return [COMPILER, "--diagnostics=json", "llvm", src, output, LIBRARY, TARGET, "speed", "none"]


DEFINE = re.compile(rb'^define\s+[^@\n]*@(?:"([^"\n]+)"|([-\w.$]+))\(', re.MULTILINE)
OPCODE = re.compile(r'^\s*(?:%[-\w.$]+\s*=\s*)?(?:(?:musttail|notail|tail)\s+)?'
                    r'(alloca|call|inttoptr|br|switch|indirectbr)\b', re.MULTILINE)


def thea_ir_slice(path, function_name):
    src = source_path(path)
    name = function_name.removeprefix("@")
    if not re.fullmatch(r"[-\w.$]+", name, re.ASCII):
        raise ToolError("Expected a Thea or LLVM function name")
    with job() as cwd:
        ir = checked(emit_args(src, "-" if IS_WIN else "/dev/fd/1"), cwd, limit=64 << 20)
    if IS_WIN:
        ir = ir.replace(b"\r\n", b"\n")
    names = {(m[1] or m[2]).decode(): m.start() for m in DEFINE.finditer(ir)}
    resolved = name if name in names else "thea_fn_" + name
    if resolved not in names:
        raise ToolError("No such emitted function", function_name=name,
                        available=[k for k in names if not k.startswith("thea_ll_")][:12])
    start = names[resolved]
    end = ir.find(b"\n}", start)
    if end < 0:
        raise ToolError("Incomplete LLVM function")
    body = ir[start:end + 2].decode()
    counts = Counter(OPCODE.findall(body))
    metrics = {"ir_lines": body.count("\n") + 1, "alloca_count": counts["alloca"],
               "call_count": counts["call"], "inttoptr_count": counts["inttoptr"],
               "branch_count": sum(counts[k] for k in ("br", "switch", "indirectbr"))}
    return {"function": resolved, "ir": body, "metrics": metrics}


def link_args(ir, exe):
    if IS_WIN:
        cmd = [CLANG, "-O3", "-mavx2", "-ffp-contract=off", "-fno-fast-math", "-Wno-override-module"]
        if (CLANG.parent / "lld-link.exe").is_file() or shutil.which("lld-link"):
            cmd.append("-fuse-ld=lld")
        cmd.extend([ir, *OBJECTS, "-Wl,/STACK:33554432"])
        if UTF8_MANIFEST is not None and UTF8_MANIFEST.is_file():
            cmd.extend(["-Wl,/MANIFEST:EMBED", "-Xlinker", f"/MANIFESTINPUT:{UTF8_MANIFEST}"])
        cmd.extend(["-lws2_32", "-ladvapi32", "-lbcrypt", "-lkernel32", "-o", exe])
        return cmd
    return [CLANG, "-O3", "-mcpu=native", "-ffp-contract=off", "-fno-fast-math",
            "-Wno-override-module", ir, *OBJECTS, "-Wl,-stack_size,0x2000000",
            "-lm", "-lpthread", "-o", exe]


def aot(src, timeout_ms=5000):
    with job() as cwd:
        start = CLOCK()
        ir = Path(cwd) / "program.ll"
        exe = Path(cwd) / ("program.exe" if IS_WIN else "program")
        checked(emit_args(src, ir), cwd)
        checked(link_args(ir, exe), cwd, timeout_ms=30000)
        compile_ms = ms(start)
        rc, out, err, elapsed, failure = execute([exe], cwd, timeout_ms=timeout_ms)
        return run_result(rc, out, err, ms(start), failure, compile_ms=compile_ms, run_ms=elapsed)


def thea_diff_verify(path):
    src = source_path(path)
    original = src.read_bytes()
    results, diffs, timings = {}, {}, {}
    for mode in ("dev", "O3", "aot"):
        start = CLOCK()
        try:
            run = aot(src) if mode == "aot" else jit(src, mode, 5000)
        except (ToolError, OSError) as exc:
            run = {"exit_code": None, "error": exc.data if isinstance(exc, ToolError) else str(exc),
                   "wall_ms": ms(start)}
        results[mode] = run
        timings[mode] = {k: run.get(k) for k in ("compile_ms", "run_ms", "wall_ms")}
        if run.get("error") or run["exit_code"] != 0:
            diffs.setdefault("failures", {})[mode] = run.get("error") or {
                "exit_code": run["exit_code"], "stderr": run["stderr"][:2048]}
    for key in ("exit_code", "stdout", "stderr", "stdout_base64", "stderr_base64"):
        values = {mode: run.get(key) for mode, run in results.items()}
        if len(set(values.values())) > 1:
            diffs[key] = values
    if original != src.read_bytes():
        diffs["source"] = "Source changed during verification"
    return {"parity": not diffs, "diffs": diffs, "timings": timings}


# Guard import declarations, including selective and forwarding imports.
# Thea uses line comments and top-level imports. Normalize package prefixes
# before testing whole path components so e.g. gpu_utils stays independent.
DECLARATION = re.compile(r"^(?:public\s+)?(import|from|export)\s+(.+)$")
PREFIXES = {"thea", "src", "stdlib", "library"}


def guard_lines(data):
    # The three declaration forms all contain "port". Skip entire stretches
    # of code in C, counting their line breaks without allocating every line.
    offset, lineno = 0, 1
    while (hit := data.find(b"port", offset)) >= 0:
        lineno += data.count(b"\n", offset, hit)
        lo = data.rfind(b"\n", offset, hit) + 1
        end = data.find(b"\n", hit)
        row = data[lo:end if end != -1 else None].lstrip()
        if row.startswith((b"import", b"from", b"public", b"export")):
            for part in row.split(b"//", 1)[0].decode().split(";"):
                line = part.strip()
                if line == "export":
                    yield lineno, line, "export", ""
                    continue
                match = DECLARATION.fullmatch(line)
                if not match:
                    break
                yield lineno, line, match[1], match[2]
        if end == -1:
            break
        offset = end


def imported_modules(kind, body):
    body = re.sub(r"(?<=\w)\s+(?=[./])", "", body)
    body = re.sub(r"[./]\s*", ".", body)
    if kind == "import":
        paths = body.split(",")
    elif kind == "from":
        parts = re.split(r"\s+(?:import|export)\s+", body, maxsplit=1)
        paths = [parts[0]]
        if len(parts) == 2 and all(p in PREFIXES for p in parts[0].split(".")):
            paths = parts[1].split(",")
    else:
        return
    for path in paths:
        if path.strip():
            components = path.split()[0].strip("\"'.").split(".")
            while components and components[0] in PREFIXES:
                components.pop(0)
            if components:
                # The HIP binding shares CUDA's folder but has its own vendor API.
                yield "hip" if components == ["cuda", "hip"] else components[0]


def raise_io_error(exc):
    raise exc


def thea_arch_guard(repo_root):
    start = CLOCK()
    root = source_path(repo_root, directory=True)
    counts = dict.fromkeys(("cuda", "metal", "hip"), 0)
    violations = []
    scanned = 0
    for tree in ("src", "library"):
        base = root / tree
        if base.is_symlink():
            raise ToolError(f"Refusing symlink {tree}")
        if not base.exists():
            continue
        for folder, dirs, files in os.walk(base, onerror=raise_io_error):
            for name in dirs:
                if os.path.islink(os.path.join(folder, name)):
                    raise ToolError("Cannot verify symlinked directories", path=os.path.join(folder, name))
            for filename in files:
                if not filename.endswith((".th", ".thea")):
                    continue
                if cancelled():
                    raise ToolError("Cancelled")
                file = Path(folder) / filename
                if file.is_symlink() or not file.is_file() or file.stat().st_size > MAX_SOURCE:
                    raise ToolError("Cannot verify non-regular, linked, or oversized source", path=str(file))
                rel = file.relative_to(root).as_posix()
                language = rel.startswith("src/language/")
                scanned += 1
                for number, statement, kind, body in guard_lines(file.read_bytes()):
                    rules = ["legacy_export"] if kind == "export" else []
                    for module in imported_modules(kind, body):
                        if module in counts:
                            counts[module] += 1
                        if module == "gpu":
                            rules.append("generic_gpu")
                        if language and module == "compiler":
                            rules.append("language_imports_compiler")
                    for rule in rules:
                        violations.append({"rule": rule, "file": rel, "line": number,
                                           "snippet": statement[:240]})
    if not scanned:
        raise ToolError("No Thea sources under src/ or library/")
    violations.sort(key=lambda v: (v["file"], v["line"], v["rule"]))
    return {"ok": not violations, "files_scanned": scanned, "vendor_imports": counts,
            "violations": violations, "wall_ms": ms(start)}


# MCP entry points for thea_agent_dx.

def thea_run(path="", code="", backend="auto", mode="dev", timeout_ms=5000):
    return _dx.run_with_backend(
        sys.modules[__name__], path=path, code=code, backend=backend, mode=mode, timeout_ms=timeout_ms
    )


def thea_diagnose(path="", code="", gpu_lint=True, gpu_only=False):
    return _dx.diagnose_source(
        sys.modules[__name__], path=path, code=code, gpu_lint=gpu_lint, gpu_only=gpu_only
    )


def thea_gpu_check(path="", code="", include_compiler_check=True):
    """Inspect a Thea GPU file/snippet (`metal`/`cuda`) and return structured GPU DX diagnostics."""
    return _dx.gpu_check_source(
        sys.modules[__name__], path=path, code=code, include_compiler_check=include_compiler_check
    )


def thea_symbols(target, include_private=False):
    resolved, label = _dx.resolve_symbol_target(sys.modules[__name__], target)
    return _dx.scan_thea_symbols(resolved, label, include_private=include_private)


def thea_verify_matrix(code="", path="", backends=None, assertions=None, expected_stdout=None, timeout_ms=10000):
    return _dx.verify_matrix(
        sys.modules[__name__],
        code=code,
        path=path,
        backends=backends,
        assertions=assertions,
        expected_stdout=expected_stdout,
        timeout_ms=timeout_ms,
    )


# The same signatures and validators drive discovery, MCP calls and the CLI.
TEXT = {"type": "string", "minLength": 1, "maxLength": 4096}
OPT_TEXT = {"type": "string", "minLength": 0, "maxLength": 4096, "default": ""}
OPT_CODE = {"type": "string", "minLength": 0, "maxLength": 262144, "default": ""}
TOOLS = {}
HANDLERS = {}
MUTATING_TOOLS = frozenset({"thea_fast_run", "thea_run", "thea_diff_verify", "thea_verify_matrix"})


def register(fn, description, **fields):
    HANDLERS[fn.__name__] = fn
    schema_props = {}
    required = []
    for k, v in fields.items():
        if "default" not in v:
            required.append(k)
        prop = {pk: pv for pk, pv in v.items() if not (pk == "default" and pv is None)}
        schema_props[k] = prop
    TOOLS[fn.__name__] = {
        "name": fn.__name__, "description": description,
        "inputSchema": {"type": "object", "properties": schema_props,
                        "required": required,
                        "additionalProperties": False},
        "annotations": {"readOnlyHint": fn.__name__ not in MUTATING_TOOLS}
    }


register(thea_outline, "List declarations, signatures, visibility and imports without bodies.", path=TEXT)
register(thea_check, "Check v2 code. Spans are 1-based UTF-8 bytes, end exclusive. Patches rechecked on copies.", path=TEXT)
register(thea_fast_run, "Execute trusted Thea via LLJIT. Return exit code, streams and timings.", path=TEXT,
         mode={"type": "string", "enum": ["dev", "O3"], "default": "dev"},
         timeout_ms={"type": "integer", "minimum": 1, "maximum": 120000, "default": 5000})
register(thea_ir_slice, "Get one LLVM definition and instruction counts by source or IR name.",
         path=TEXT, function_name=TEXT)
register(thea_diff_verify, "Run trusted code three times. Compare dev, O3 and AOT exit codes and streams.", path=TEXT)
register(thea_arch_guard, "Scan src/ and library/ for forbidden imports and legacy exports.", repo_root=TEXT)
register(
    thea_run,
    "Execute Thea via zero-LLVM direct backend (with transparent fast-jit fallback), fast-jit, or AOT.",
    path=OPT_TEXT,
    code=OPT_CODE,
    backend={"type": "string", "enum": ["auto", "direct", "fast-jit", "aot"], "default": "auto"},
    mode={"type": "string", "enum": ["dev", "O3"], "default": "dev"},
    timeout_ms={"type": "integer", "minimum": 1, "maximum": 120000, "default": 5000},
)
register(
    thea_diagnose,
    "Return structured compiler, architecture, & GPU (metal/cuda) diagnostics with fix-it hints and verified patches.",
    path=OPT_TEXT,
    code=OPT_CODE,
    gpu_lint={"type": "boolean", "default": True},
    gpu_only={"type": "boolean", "default": False},
)
register(
    thea_symbols,
    "Fast lexical/block introspection of public (or all) functions, classes, enums, traits, kernels, and docs.",
    target=TEXT,
    include_private={"type": "boolean", "default": False},
)
register(
    thea_verify_matrix,
    "Verify a Thea snippet or file (with optional assertions & expected stdout) across direct/fast-jit/aot.",
    code=OPT_CODE,
    path=OPT_TEXT,
    backends={
        "type": "array",
        "items": {"type": "string", "enum": ["direct", "fast-jit", "aot"]},
        "minItems": 1,
        "maxItems": 3,
        "default": ["direct", "fast-jit", "aot"],
    },
    assertions={
        "type": "array",
        "items": {"type": "string", "minLength": 1, "maxLength": 2048},
        "maxItems": 64,
        "default": [],
    },
    expected_stdout={"type": "string", "minLength": 0, "maxLength": 262144, "default": None},
    timeout_ms={"type": "integer", "minimum": 1, "maximum": 120000, "default": 10000},
)


class InvalidParams(Exception):
    pass


def invoke(name, args):
    if not isinstance(name, str) or name not in TOOLS:
        raise InvalidParams("Unknown tool")
    spec = TOOLS[name]["inputSchema"]
    if not isinstance(args, dict) or args.keys() - spec["properties"].keys():
        raise InvalidParams("Expected a tool arguments object with known keys")
    for k in spec["required"]:
        if k not in args:
            raise InvalidParams(f"Missing argument {k}")
    for k, v in args.items():
        rule = spec["properties"][k]
        rtype = rule["type"]
        if rtype == "integer":
            if type(v) is not int or not rule["minimum"] <= v <= rule["maximum"]:
                raise InvalidParams(f"{k} must be an integer in {rule['minimum']}..{rule['maximum']}")
        elif rtype == "boolean":
            if type(v) is not bool:
                raise InvalidParams(f"{k} must be a boolean")
        elif rtype == "array":
            if not isinstance(v, list):
                raise InvalidParams(f"{k} must be an array")
            if len(v) < rule.get("minItems", 0) or len(v) > rule.get("maxItems", 128):
                raise InvalidParams(f"{k} length out of bounds")
            item_rule = rule.get("items", {})
            for elem in v:
                if (not isinstance(elem, str) or "\0" in elem
                        or len(elem) < item_rule.get("minLength", 0)
                        or len(elem) > item_rule.get("maxLength", 4096)
                        or (item_rule.get("minLength", 0) >= 1 and not elem.strip())
                        or ("enum" in item_rule and elem not in item_rule["enum"])):
                    raise InvalidParams(f"Invalid item in {k}")
        else:
            min_len = rule.get("minLength", 1)
            if (not isinstance(v, str) or "\0" in v
                    or len(v) < min_len or len(v) > rule.get("maxLength", 4096)
                    or (min_len >= 1 and not v.strip())
                    or ("enum" in rule and v not in rule["enum"])):
                raise InvalidParams(f"Invalid argument {k}")
    try:
        result = HANDLERS[name](**args)
        return result, result.get("exit_code", 0) != 0 or bool(result.get("error"))
    except ToolError as exc:
        return exc.data, True
    except (OSError, UnicodeError) as exc:
        return {"error": str(exc)}, True


INFO = {"name": "thea-agent-mcp", "version": "2.0.0"}
CAPS = {"tools": {"listChanged": False}}
VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MODERN = "2026-07-28"
NS = "io.modelcontextprotocol/"


def error(rid, code, message, **details):
    err = {"code": code, "message": message}
    if details:
        err["data"] = details
    return {"jsonrpc": "2.0", "id": rid, "error": err}


def valid_id(value):
    return value is None or type(value) in (str, int) or (type(value) is float and math.isfinite(value))


def reject_number(value):
    raise ValueError("Non-finite JSON number")


def finite_float(text):
    number = float(text)
    return number if math.isfinite(number) else reject_number(text)


class Server:
    def __init__(self):
        self.version = None
        self.pending = {}
        self.lock = threading.Lock()
        self.output_lock = threading.Lock()

    def request(self, msg):
        if (not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0"
                or not isinstance(msg.get("method"), str) or not valid_id(msg.get("id"))):
            return error(None, -32600, "Invalid Request")
        method, params, rid = msg["method"], msg.get("params", {}), msg.get("id")
        if "id" not in msg:
            if method == "notifications/cancelled" and isinstance(params, dict):
                target = params.get("requestId")
                if target is not None and valid_id(target):
                    with self.lock:
                        if target in self.pending:
                            self.pending[target].set()
            return None
        if not isinstance(params, dict) or not isinstance(params.get("_meta", {}), dict):
            return error(rid, -32602, "Expected named parameters")
        meta = params.get("_meta", {})
        modern = NS + "protocolVersion" in meta or method == "server/discover"
        try:
            if modern:
                requested = meta.get(NS + "protocolVersion")
                if not isinstance(requested, str) or not isinstance(meta.get(NS + "clientCapabilities"), dict):
                    raise InvalidParams("Missing MCP protocolVersion or clientCapabilities in _meta")
                if requested != MODERN:
                    return error(rid, -32022, "Unsupported protocol version",
                                 supported=[MODERN, *VERSIONS], requested=requested)
            if method == "initialize" and not modern:
                requested = params.get("protocolVersion", VERSIONS[0])
                if (not isinstance(requested, str) or not isinstance(params.get("capabilities", {}), dict)
                        or not isinstance(params.get("clientInfo", {}), dict)):
                    raise InvalidParams("Invalid initialization parameters")
                self.version = requested if requested in VERSIONS else VERSIONS[0]
                result = {"protocolVersion": self.version, "capabilities": CAPS, "serverInfo": INFO}
            elif method == "server/discover":
                result = {"supportedVersions": [MODERN, *VERSIONS], "capabilities": CAPS}
            elif method == "ping":
                result = {}
            elif method not in ("tools/list", "tools/call"):
                return error(rid, -32601, "Method not found")
            elif not modern and self.version is None:
                return error(rid, -32002, "Initialize first")
            elif method == "tools/list":
                if "cursor" in params:
                    raise InvalidParams("No continuation cursor is available")
                result = {"tools": list(TOOLS.values())}
            else:
                data, failed = invoke(params.get("name"), params.get("arguments", {}))
                result = {"content": [{"type": "text", "text": compact(data)}], "isError": failed}
                if modern or self.version >= "2025-06-18":
                    result["structuredContent"] = data
            if modern:
                result.update(resultType="complete", _meta={NS + "serverInfo": INFO})
                if method in ("tools/list", "server/discover"):
                    result.update(ttlMs=60000, cacheScope="public")
            return {"jsonrpc": "2.0", "id": rid, "result": result}
        except InvalidParams as exc:
            return error(rid, -32602, str(exc))
        except Exception as exc:
            print(f"{method} failed ({type(exc).__name__})", file=sys.stderr, flush=True)
            return error(rid, -32603, "Internal error")

    def send(self, reply):
        if reply is not None:
            frame = compact(reply).encode("utf-8", errors="backslashreplace") + b"\n"
            with self.output_lock:
                sys.stdout.buffer.write(frame)
                sys.stdout.buffer.flush()

    def worker(self, msg, event):
        LOCAL.cancel = event
        rid = msg["id"]
        reply = None
        send_reply = False
        try:
            if not event.is_set():
                reply = self.request(msg)
        finally:
            with self.lock:
                if self.pending.get(rid) is event:
                    self.pending.pop(rid, None)
                send_reply = reply is not None and not event.is_set()
        if send_reply:
            self.send(reply)

    def dispatch(self, msg, pool):
        if isinstance(msg, list):
            # JSON-RPC batches are a compatibility extension to ordinary MCP framing.
            if not msg:
                self.send(error(None, -32600, "Invalid Request"))
            else:
                replies = [r for item in msg if (r := self.request(item)) is not None]
                self.send(replies or None)
        elif (isinstance(msg, dict) and msg.get("method") == "tools/call"
              and "id" in msg and valid_id(msg["id"])):
            rid = msg["id"]
            with self.lock:
                if rid in self.pending:
                    self.send(error(rid, -32600, "Duplicate in-flight id"))
                elif len(self.pending) >= 16:
                    self.send(error(rid, -32000, "Too many pending requests"))
                else:
                    event = self.pending[rid] = threading.Event()
                    pool.submit(self.worker, msg, event)
        else:
            self.send(self.request(msg))

    def serve(self):
        stream = sys.stdin.buffer
        with ThreadPoolExecutor(max_workers=3) as pool:
            try:
                while line := stream.readline(MAX_FRAME + 1):
                    if len(line) > MAX_FRAME:
                        while line and not line.endswith(b"\n"):
                            line = stream.readline(MAX_FRAME + 1)
                        self.send(error(None, -32600, "Frame exceeds 1 MiB"))
                        continue
                    try:
                        msg = json.loads(line.decode("utf-8"), parse_float=finite_float,
                                         parse_constant=reject_number)
                    except (ValueError, RecursionError):
                        self.send(error(None, -32700, "Parse error"))
                        continue
                    self.dispatch(msg, pool)
            except (KeyboardInterrupt, BrokenPipeError):
                with self.lock:
                    for event in self.pending.values():
                        event.set()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("serve", help="serve MCP over stdio (default)")
    sub.add_parser("list", help="print tool schemas")
    for name, tool in TOOLS.items():
        short = name.removeprefix("thea_").replace("_", "-")
        p = sub.add_parser(short, aliases=[name], help=tool["description"])
        p.set_defaults(tool=name)
        req_set = set(tool["inputSchema"]["required"])
        for k, rule in tool["inputSchema"]["properties"].items():
            if k not in req_set:
                flag = "--" + k.replace("_", "-")
                if rule["type"] == "boolean":
                    if rule.get("default", False):
                        p.add_argument(flag, action=argparse.BooleanOptionalAction, default=True)
                    else:
                        p.add_argument(flag, action="store_true", default=False)
                elif rule["type"] == "array":
                    p.add_argument(flag, nargs="+", default=rule.get("default"))
                else:
                    p.add_argument(flag, default=rule.get("default"),
                                   type=int if rule["type"] == "integer" else str, choices=rule.get("enum"))
            else:
                p.add_argument(k)
    pg = sub.add_parser(
        "gpu-check",
        aliases=["thea_gpu_check"],
        help="Inspect a Thea GPU file/snippet (metal/cuda) for GPU agent-DX hazards and fix-its.",
    )
    pg.set_defaults(tool="_gpu_check")
    pg.add_argument("--path", default="", type=str)
    pg.add_argument("--code", default="", type=str)
    pg.add_argument(
        "--compiler-check",
        dest="include_compiler_check",
        action=argparse.BooleanOptionalAction,
        default=True,
    )
    options = vars(parser.parse_args())
    command = options.pop("command")
    if command == "list":
        print(compact({"tools": list(TOOLS.values())}))
        return 0
    try:
        isolate()
        if command in (None, "serve"):
            def stop(*_):
                raise KeyboardInterrupt
            signal.signal(signal.SIGTERM, stop)
            Server().serve()
            return 0
        tool_name = options.pop("tool")
        clean_opts = {k: v for k, v in options.items() if v is not None}
        if tool_name == "_gpu_check":
            data = thea_gpu_check(**clean_opts)
            failed = bool(data.get("error")) or data.get("ok") is False
        else:
            data, failed = invoke(tool_name, clean_opts)
        print(compact(data))
        return int(failed or data.get("ok") is False or data.get("parity") is False)
    except (InvalidParams, ToolError, OSError) as exc:
        print(compact({"error": str(exc)}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
