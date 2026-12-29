"""Optional single-CPU scheduling for benchmark drivers and their child processes."""
import os
import sys


def pin_cpu(cpu):
    """Leave scheduling alone by default. Change only the benchmark process."""
    if cpu is None:
        return None
    if cpu < 0:
        raise ValueError("CPU index must be nonnegative")
    if sys.platform == "win32":
        import ctypes as ct
        from ctypes import wintypes as wt

        kernel = ct.WinDLL("kernel32", use_last_error=True)
        kernel.GetCurrentProcess.restype = wt.HANDLE
        kernel.GetProcessAffinityMask.argtypes = [wt.HANDLE, ct.POINTER(ct.c_size_t), ct.POINTER(ct.c_size_t)]
        kernel.SetProcessAffinityMask.argtypes = [wt.HANDLE, ct.c_size_t]
        proc = kernel.GetCurrentProcess()
        current, system = ct.c_size_t(), ct.c_size_t()

        def allowed():
            if not kernel.GetProcessAffinityMask(proc, ct.byref(current), ct.byref(system)):
                raise ct.WinError(ct.get_last_error())
            return current.value

        if cpu >= ct.sizeof(ct.c_size_t) * 8 or not (allowed() & (1 << cpu)):
            raise ValueError(f"CPU {cpu} unavailable in the process group")
        if not kernel.SetProcessAffinityMask(proc, 1 << cpu):
            raise ct.WinError(ct.get_last_error())
        if allowed() != 1 << cpu:
            raise RuntimeError("processor affinity did not take effect")
    elif hasattr(os, "sched_setaffinity"):
        if cpu not in os.sched_getaffinity(0):
            raise ValueError(f"CPU {cpu} unavailable in this process")
        os.sched_setaffinity(0, {cpu})
        if os.sched_getaffinity(0) != {cpu}:
            raise RuntimeError("processor affinity did not take effect")
    else:
        raise ValueError("--pin-cpu requires Windows or Linux")
    return cpu
