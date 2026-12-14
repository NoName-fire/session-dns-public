"""The ctypes side of session_dns._windows: the Win32 structures and calls, loaded only on Windows (by
_windows.api()) so that importing session-dns elsewhere does not need ctypes."""

import ctypes
import errno
import select
import socket

from ._windows import (AF_UNIX, ERROR_ACCESS_DENIED, FIONBIO, LOCKFILE_EXCLUSIVE_LOCK, LOCKFILE_FAIL_IMMEDIATELY,
                       SO_ERROR, SOL_SOCKET, SUN_PATH)


class _Overlapped(ctypes.Structure):
    _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t), ("Offset", ctypes.c_uint32),
                ("OffsetHigh", ctypes.c_uint32), ("hEvent", ctypes.c_void_p)]


class _SockaddrUn(ctypes.Structure):
    _fields_ = [("sun_family", ctypes.c_ushort), ("sun_path", ctypes.c_char * SUN_PATH)]


class _BasicLimits(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", ctypes.c_uint32), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", ctypes.c_uint32),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", ctypes.c_uint32),
                ("SchedulingClass", ctypes.c_uint32)]


class _IoCounters(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint64) for name in ("ReadOperationCount", "WriteOperationCount",
                                                     "OtherOperationCount", "ReadTransferCount",
                                                     "WriteTransferCount", "OtherTransferCount")]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", _BasicLimits), ("IoInfo", _IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]


class _Accounting(ctypes.Structure):
    _fields_ = [("TotalUserTime", ctypes.c_int64), ("TotalKernelTime", ctypes.c_int64),
                ("ThisPeriodTotalUserTime", ctypes.c_int64), ("ThisPeriodTotalKernelTime", ctypes.c_int64),
                ("TotalPageFaultCount", ctypes.c_uint32), ("TotalProcesses", ctypes.c_uint32),
                ("ActiveProcesses", ctypes.c_uint32), ("TotalTerminatedProcesses", ctypes.c_uint32)]


class Win32:
    """The Win32 calls session-dns makes, each returning plain values. Errors come back as Windows error codes
    (lock, unlock) or OSError (the rest)."""

    def __init__(self):
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.LockFileEx.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                 wintypes.DWORD, ctypes.POINTER(_Overlapped))
        k.UnlockFileEx.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                   ctypes.POINTER(_Overlapped))
        k.OpenProcess.restype = wintypes.HANDLE
        k.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        k.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        k.CloseHandle.argtypes = (wintypes.HANDLE,)
        k.CreateJobObjectW.restype = wintypes.HANDLE
        k.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
        k.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
        k.QueryInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                                ctypes.c_void_p)
        k.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        k.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
        k.GetFinalPathNameByHandleW.argtypes = (wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD)
        k.GetFinalPathNameByHandleW.restype = wintypes.DWORD
        self.kernel32 = k
        k.GetCurrentProcess.restype = wintypes.HANDLE
        a = ctypes.WinDLL("advapi32", use_last_error=True)
        a.OpenProcessToken.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
        a.GetTokenInformation.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                          ctypes.POINTER(wintypes.DWORD))
        self.advapi32 = a
        n = ctypes.WinDLL("ntdll")
        n.NtResumeProcess.argtypes = (wintypes.HANDLE,)
        self.ntdll = n
        w = ctypes.WinDLL("ws2_32", use_last_error=True)
        w.socket.restype = ctypes.c_size_t
        w.socket.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_int)
        w.connect.argtypes = (ctypes.c_size_t, ctypes.c_void_p, ctypes.c_int)
        w.closesocket.argtypes = (ctypes.c_size_t,)
        w.ioctlsocket.argtypes = (ctypes.c_size_t, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong))
        w.getsockopt.argtypes = (ctypes.c_size_t, ctypes.c_int, ctypes.c_int, ctypes.c_void_p,
                                 ctypes.POINTER(ctypes.c_int))
        self.ws2_32 = w

    def handle(self, fd):
        import msvcrt
        return msvcrt.get_osfhandle(fd)

    def lock(self, handle, exclusive, wait):
        """0, or the Windows error code. Locks byte 0, which session-dns never reads or writes in a lock file."""
        flags = (LOCKFILE_EXCLUSIVE_LOCK if exclusive else 0) | (0 if wait else LOCKFILE_FAIL_IMMEDIATELY)
        if self.kernel32.LockFileEx(handle, flags, 0, 1, 0, ctypes.byref(_Overlapped())):
            return 0
        return ctypes.get_last_error()

    def unlock(self, handle):
        if self.kernel32.UnlockFileEx(handle, 0, 1, 0, ctypes.byref(_Overlapped())):
            return 0
        return ctypes.get_last_error()

    def unix_socket(self):
        """A new AF_UNIX stream socket handle, or OSError."""
        socket.socket(socket.AF_INET).close()  # WSAStartup has run, as it does when the socket module loads.
        handle = self.ws2_32.socket(AF_UNIX, socket.SOCK_STREAM, 0)
        if handle == ctypes.c_size_t(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        return handle

    def start_connect(self, handle, raw, blocking):
        """0, or the Winsock error of connecting handle to the path bytes raw; WSAEWOULDBLOCK when not blocking
        and the connection is still being made."""
        if not blocking:
            mode = ctypes.c_ulong(1)
            if self.ws2_32.ioctlsocket(handle, FIONBIO, ctypes.byref(mode)):
                return ctypes.get_last_error()
        address = _SockaddrUn(AF_UNIX, raw)
        if self.ws2_32.connect(handle, ctypes.byref(address), ctypes.sizeof(address)):
            return ctypes.get_last_error()
        return 0

    def wait_connected(self, handle, timeout):
        """0 or the error of a connection being made, once it is made; None if timeout seconds pass first."""
        _readable, writable, failed = select.select([], [handle], [handle], timeout)
        if not writable and not failed:
            return None
        error, size = ctypes.c_int(0), ctypes.c_int(ctypes.sizeof(ctypes.c_int))
        if self.ws2_32.getsockopt(handle, SOL_SOCKET, SO_ERROR, ctypes.byref(error), ctypes.byref(size)):
            return ctypes.get_last_error()
        return error.value

    def close_socket(self, handle):
        self.ws2_32.closesocket(handle)

    def error(self, code):
        return ctypes.WinError(code)

    def final_path(self, handle):
        """The path Windows reached the open file handle by, every link and junction resolved (\\\\?\\ form)."""
        size = 512
        while True:
            buffer = ctypes.create_unicode_buffer(size)
            length = self.kernel32.GetFinalPathNameByHandleW(handle, buffer, size, 0)
            if not length:
                raise ctypes.WinError(ctypes.get_last_error())
            if length < size:
                return buffer.value
            size = length + 1

    def alive(self, pid):
        # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
        handle = self.kernel32.OpenProcess(0x00100000 | 0x1000, False, pid)
        if not handle:
            # Another user's process exists but cannot be opened; a pid that names nothing is invalid.
            return ctypes.get_last_error() == ERROR_ACCESS_DENIED
        try:
            return self.kernel32.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT: still running
        finally:
            self.kernel32.CloseHandle(handle)

    def create_job(self, limit_flags):
        handle = self.kernel32.CreateJobObjectW(None, None)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            self.limit_job(handle, limit_flags)
        except OSError:
            self.kernel32.CloseHandle(handle)
            raise
        return handle

    def limit_job(self, job, limit_flags):
        limits = _ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = limit_flags
        if not self.kernel32.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())

    def assign(self, job, process):
        if not self.kernel32.AssignProcessToJobObject(job, process):
            raise ctypes.WinError(ctypes.get_last_error())

    def resume(self, process):
        status = self.ntdll.NtResumeProcess(process)
        if status:
            raise OSError(errno.EIO, f"NtResumeProcess failed (NTSTATUS {status & 0xFFFFFFFF:#x})")

    def active(self, job):
        info = _Accounting()
        if not self.kernel32.QueryInformationJobObject(job, 1, ctypes.byref(info), ctypes.sizeof(info), None):
            raise ctypes.WinError(ctypes.get_last_error())
        return info.ActiveProcesses

    def terminate(self, job, code):
        if not self.kernel32.TerminateJobObject(job, code):
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self, handle):
        self.kernel32.CloseHandle(handle)

    def elevated(self):
        """Whether this process's token is elevated (TokenElevation), or OSError."""
        from ctypes import wintypes
        token = wintypes.HANDLE()
        if not self.advapi32.OpenProcessToken(self.kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
            raise ctypes.WinError(ctypes.get_last_error())  # 0x0008: TOKEN_QUERY
        try:
            value, size = wintypes.DWORD(), wintypes.DWORD()
            if not self.advapi32.GetTokenInformation(token, 20, ctypes.byref(value), ctypes.sizeof(value),
                                                     ctypes.byref(size)):  # 20: TokenElevation
                raise ctypes.WinError(ctypes.get_last_error())
            return bool(value.value)
        finally:
            self.kernel32.CloseHandle(token)
