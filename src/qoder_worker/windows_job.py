"""Scope forced termination to the CLI and descendants, including orphaned shells."""

import ctypes
import time
from ctypes import wintypes

_BASIC_ACCOUNTING = 1


class _BasicAccounting(ctypes.Structure):
    _fields_ = [
        ("total_user", wintypes.LARGE_INTEGER),
        ("total_kernel", wintypes.LARGE_INTEGER),
        ("period_user", wintypes.LARGE_INTEGER),
        ("period_kernel", wintypes.LARGE_INTEGER),
        ("page_faults", wintypes.DWORD),
        ("total_processes", wintypes.DWORD),
        ("active_processes", wintypes.DWORD),
        ("terminated_processes", wintypes.DWORD),
    ]


_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_create = _kernel.CreateJobObjectW
_create.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
_create.restype = wintypes.HANDLE
_assign = _kernel.AssignProcessToJobObject
_assign.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
_assign.restype = wintypes.BOOL
_terminate = _kernel.TerminateJobObject
_terminate.argtypes = [wintypes.HANDLE, wintypes.UINT]
_terminate.restype = wintypes.BOOL
_query = _kernel.QueryInformationJobObject
_query.argtypes = [
    wintypes.HANDLE,
    ctypes.c_int,
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
]
_query.restype = wintypes.BOOL
_close = _kernel.CloseHandle
_close.argtypes = [wintypes.HANDLE]
_close.restype = wintypes.BOOL


def attach(proc):
    # Use the Popen handle so an exited process's PID cannot select a new process.
    process = getattr(proc, "_handle", None)
    if process is None:
        return None
    handle = _create(None, None)
    if handle and not _assign(handle, int(process)):
        _close(handle)
        return None  # existing job policy may disallow nesting
    return handle


def release(handle, force, timeout=3.0):
    # No kill-on-close on successful completion. A requested service may need to survive.
    try:
        if not force or not _terminate(handle, 1):
            return False
        info = _BasicAccounting()
        deadline = time.monotonic() + timeout
        while _query(handle, _BASIC_ACCOUNTING, ctypes.byref(info), ctypes.sizeof(info), None):
            if info.active_processes == 0 or time.monotonic() >= deadline:
                break
            time.sleep(0.02)
        return True
    finally:
        _close(handle)
