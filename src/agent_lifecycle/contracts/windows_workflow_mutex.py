"""Cross-profile exclusion for cooperating Windows workflow writers."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from contextlib import contextmanager

from agent_lifecycle.contracts import process_lock
from agent_lifecycle.contracts.errors import LifecycleError

_WAIT_ABANDONED = 0x80
_WAIT_TIMEOUT = 0x102


@contextmanager
def windows_workflow_mutex(digest: str, deadline: float) -> Iterator[None]:
    """Hold a kernel mutex across sessions, including state creation and replacement."""
    if sys.platform != "win32":
        raise LifecycleError("process-lock-unsupported", "Windows mutex requires Windows")
    import ctypes
    from ctypes import wintypes

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    api.CreateMutexW.restype = wintypes.HANDLE
    api.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    api.WaitForSingleObject.restype = wintypes.DWORD
    api.ReleaseMutex.argtypes = [wintypes.HANDLE]
    api.ReleaseMutex.restype = wintypes.BOOL
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    api.CloseHandle.restype = wintypes.BOOL

    handle = api.CreateMutexW(None, False, f"Global\\ALK.Workflow.{digest}")
    if not handle:
        raise LifecycleError("process-lock-unavailable", "workflow mutex unavailable")
    try:
        # Windows transfers ownership on abandonment. The transaction still
        # validates the journal and state before any further mutation.
        while (result := api.WaitForSingleObject(handle, 0)) == _WAIT_TIMEOUT:
            process_lock.wait_for_retry(deadline)
        if result not in (0, _WAIT_ABANDONED):
            raise LifecycleError("process-lock-unavailable", "workflow mutex wait failed")
        try:
            yield
        finally:
            if not api.ReleaseMutex(handle) and sys.exc_info()[0] is None:
                raise LifecycleError("process-lock-unavailable", "workflow mutex release failed")
    finally:
        if not api.CloseHandle(handle) and sys.exc_info()[0] is None:
            raise LifecycleError("process-lock-unavailable", "workflow mutex close failed")
