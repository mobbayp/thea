# Thea Debugger Pretty-Printers (`lldb` & `gdb`)

Format `TheaLlvmString` (flat, sliced, and lazy ropes), `TheaLlvmList` (flat and lazy `+` concat ropes), packed `TheaLlvmArray` (all `THEA_LL_ELEM_*` kinds), and `TheaLlvmObj` in LLDB and GDB.

## Build with DWARF v5 Debug Info

```sh
thea build app.th --debug
```

## LLDB (macOS & Linux)

```lldb
(lldb) command script import tools/debug/thea_lldb.py
(lldb) breakpoint set -n thea_fn_my_func --skip-prologue false
(lldb) run
(lldb) thea-inspect $x0            # ARM64: auto-detect opaque ptr/register
(lldb) thea-inspect --list $x2     # Force List (flat or lazy + rope)
(lldb) thea-inspect --array $x3    # Packed typed Array (F64, I64, Bool, ...)
```

## GDB (Linux)

```gdb
(gdb) source tools/debug/thea_gdb.py
(gdb) print my_list                # Automatic pretty-printer on typed values
(gdb) thea-inspect $rdi            # x86-64: auto-detect opaque ptr/register
(gdb) thea-inspect --str $rsi      # Force String with control/NUL escaping
```
