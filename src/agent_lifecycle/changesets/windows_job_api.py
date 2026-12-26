"""Windows kernel32 bindings for atomic Job Object assignment.

Import only on Windows when assigning a newly created child process
atomically to a Job Object.
"""

from __future__ import annotations

import ctypes
from ctypes import POINTER, c_int64, c_size_t, c_uint64
from ctypes.wintypes import BOOL, DWORD, HANDLE, LPCWSTR, LPVOID, LPWSTR, UINT, WORD
from typing import Any

_dll: Any = vars(ctypes)["WinDLL"]("kernel32", use_last_error=True)


def _bind(name: str, restype: type[object] | None, argtypes: list[type[object]]) -> Any:
    function: Any = getattr(_dll, name)
    function.argtypes = argtypes
    function.restype = restype
    return function


class StartupInfoEx(ctypes.Structure):
    _fields_ = [
        ("cb", DWORD),
        ("reserved", LPWSTR),
        ("desktop", LPWSTR),
        ("title", LPWSTR),
        ("x", DWORD),
        ("y", DWORD),
        ("x_size", DWORD),
        ("y_size", DWORD),
        ("x_count_chars", DWORD),
        ("y_count_chars", DWORD),
        ("fill_attribute", DWORD),
        ("flags", DWORD),
        ("show_window", WORD),
        ("reserved2_size", WORD),
        ("reserved2", LPVOID),
        ("stdin", HANDLE),
        ("stdout", HANDLE),
        ("stderr", HANDLE),
        ("attrs", LPVOID),
    ]


class ProcessInfo(ctypes.Structure):
    _fields_ = [
        ("process", HANDLE),
        ("thread", HANDLE),
        ("pid", DWORD),
        ("tid", DWORD),
    ]


class ExtendedLimit(ctypes.Structure):
    _fields_ = [
        ("per_process_user_time_limit", c_int64),
        ("per_job_user_time_limit", c_int64),
        ("flags", DWORD),
        ("minimum_working_set_size", c_size_t),
        ("maximum_working_set_size", c_size_t),
        ("active_process_limit", DWORD),
        ("affinity", c_size_t),
        ("priority_class", DWORD),
        ("scheduling_class", DWORD),
        ("read_operation_count", c_uint64),
        ("write_operation_count", c_uint64),
        ("other_operation_count", c_uint64),
        ("read_transfer_count", c_uint64),
        ("write_transfer_count", c_uint64),
        ("other_transfer_count", c_uint64),
        ("process_memory_limit", c_size_t),
        ("job_memory_limit", c_size_t),
        ("peak_process_memory_used", c_size_t),
        ("peak_job_memory_used", c_size_t),
    ]


_LPDWORD = POINTER(DWORD)
_LPSIZE_T = POINTER(c_size_t)
_LPStartupInfoEx = POINTER(StartupInfoEx)
_LPProcessInfo = POINTER(ProcessInfo)

close_handle = _bind("CloseHandle", BOOL, [HANDLE])
wait_for_single_object = _bind("WaitForSingleObject", DWORD, [HANDLE, DWORD])
create_process = _bind(
    "CreateProcessW",
    BOOL,
    [LPCWSTR, LPWSTR, LPVOID, LPVOID, BOOL, DWORD, LPVOID, LPCWSTR, _LPStartupInfoEx, _LPProcessInfo],
)
initialize_attributes = _bind("InitializeProcThreadAttributeList", BOOL, [LPVOID, DWORD, DWORD, _LPSIZE_T])
update_attribute = _bind(
    "UpdateProcThreadAttribute", BOOL, [LPVOID, DWORD, c_size_t, LPVOID, c_size_t, LPVOID, _LPSIZE_T]
)
delete_attributes = _bind("DeleteProcThreadAttributeList", None, [LPVOID])
create_job = _bind("CreateJobObjectW", HANDLE, [LPVOID, LPCWSTR])
set_job_info = _bind("SetInformationJobObject", BOOL, [HANDLE, DWORD, LPVOID, DWORD])
get_exit_code = _bind("GetExitCodeProcess", BOOL, [HANDLE, _LPDWORD])
terminate_job = _bind("TerminateJobObject", BOOL, [HANDLE, UINT])
