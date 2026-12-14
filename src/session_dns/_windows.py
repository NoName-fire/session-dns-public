"""Native Windows counterparts of what session-dns takes from POSIX: flock, AF_UNIX sockets, a process that
outlives its parent, a process group to stop, and asking whether a process lives.

Only used when os.name == "nt" (see portable.py). Every Win32 call goes through api(), which tests replace with a
fake object, so these functions run on any platform under test.
"""

import ctypes
import errno
import os
import select
import socket
import subprocess
import time


LOCK_SH, LOCK_EX, LOCK_NB, LOCK_UN = 1, 2, 4, 8

ERROR_ACCESS_DENIED = 5
ERROR_INVALID_PARAMETER = 87
ERROR_LOCK_VIOLATION = 33
ERROR_IO_PENDING = 997
WSAEWOULDBLOCK = 10035
WSAECONNREFUSED = 10061
LOCKFILE_FAIL_IMMEDIATELY = 0x1
LOCKFILE_EXCLUSIVE_LOCK = 0x2

CREATE_SUSPENDED = 0x00000004
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
CREATE_NO_WINDOW = 0x08000000

JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x00000800
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

AF_UNIX = 1
FIONBIO = 0x8004667E
SOL_SOCKET = 0xFFFF
SO_ERROR = 0x1007
# sockaddr_un.sun_path on Windows, NUL included.
SUN_PATH = 108
FILE_ATTRIBUTE_REPARSE_POINT = 0x400

# A process that outlives the command that started it: its own process group and a console of its own without
# a window (so the console programs it starts open none), out of the caller's job when that job allows it.
DETACHED = CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW | CREATE_BREAKAWAY_FROM_JOB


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


_API = None


def api():
    global _API
    if _API is None:
        _API = Win32()
    return _API


def flock(fd, operation):
    """fcntl.flock on Windows: LockFileEx on byte 0 of the file behind fd. Like flock, a lock is held until it
    is released or its file is closed; unlike flock, a second lock of the same file through the same handle
    blocks, and a child process does not share the lock through an inherited handle."""
    handle = api().handle(fd)
    if operation & LOCK_UN:
        error = api().unlock(handle)
        if error:
            raise OSError(errno.EINVAL, "UnlockFileEx failed", None, error)
        return
    wait = not operation & LOCK_NB
    error = api().lock(handle, bool(operation & LOCK_EX), wait)
    if not error:
        return
    if not wait and error in (ERROR_LOCK_VIOLATION, ERROR_IO_PENDING):
        raise BlockingIOError(errno.EAGAIN, "The file is locked by another process.")
    raise OSError(errno.EIO, "LockFileEx failed", None, error)


def connect_unix(path, timeout=None):
    """A Python socket connected to the AF_UNIX socket at path (Python on Windows has no AF_UNIX of its own).
    With a timeout the connection must be made within it, as socket.connect after settimeout does; TimeoutError
    otherwise."""
    raw = os.fsencode(os.fspath(path))
    if not raw or b"\0" in raw or len(raw) >= SUN_PATH:
        raise OSError(errno.EINVAL, "Invalid AF_UNIX socket path.", os.fspath(path))
    win = api()
    handle = win.unix_socket()
    try:
        error = win.start_connect(handle, raw, blocking=timeout is None)
        if error == WSAEWOULDBLOCK:
            error = win.wait_connected(handle, max(timeout, 0.0))
            if error is None:
                raise TimeoutError(errno.ETIMEDOUT, "Connecting to the AF_UNIX socket timed out.", os.fspath(path))
        if error:
            raise win.error(error)
    except BaseException:
        win.close_socket(handle)
        raise
    return socket.socket(fileno=handle)


def plain_path(path):
    """A Windows path in the usual form: an extended-length \\\\?\\ or \\\\?\\UNC\\ prefix taken off."""
    if path[:8].upper() == "\\\\?\\UNC\\":
        return "\\\\" + path[8:]
    return path[4:] if path.startswith("\\\\?\\") else path


def final_path(fd):
    """The path of the file open as fd as Windows resolved it, in the usual form (see plain_path)."""
    return plain_path(api().final_path(api().handle(fd)))


def alive(pid):
    """Whether a process with this ID runs. os.kill(pid, 0) on Windows would terminate it instead."""
    return api().alive(pid)


def popen_detached(argv, **options):
    """subprocess.Popen for a process that outlives the caller. Breaking away from the caller's job is asked
    for and dropped when that job does not allow it."""
    try:
        return subprocess.Popen(argv, creationflags=DETACHED, **options)
    except OSError as exc:
        if getattr(exc, "winerror", None) != ERROR_ACCESS_DENIED:
            raise
        return subprocess.Popen(argv, creationflags=DETACHED & ~CREATE_BREAKAWAY_FROM_JOB, **options)


def _end_unstarted(process):
    """End a process that was made suspended and never ran, and let go of its pipes."""
    try:
        process.kill()
    except OSError:
        pass
    for stream in (process.stdin, process.stdout, process.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def taskkill():
    """Windows' own taskkill, from System32 rather than the first one on PATH or in the working folder."""
    return os.path.join(os.environ.get("SystemRoot") or os.environ.get("windir") or "C:\\Windows", "System32",
                        "taskkill.exe")


class Job:
    """A process and everything it starts, except what breaks away (detached workers). Used to stop a command
    with its whole tree, and to wait until a turn's every process has ended.

    A job made with kill_on_close is required: a command that must end with its caller never runs outside it.
    Making the job raises OSError when Windows refuses one, and start() raises when the process cannot be put in
    it, ending the process before it ran. A job without kill_on_close only observes, and without one a command
    runs as it would have."""

    def __init__(self, kill_on_close=False):
        self.required = kill_on_close
        flags = JOB_OBJECT_LIMIT_BREAKAWAY_OK | (JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE if kill_on_close else 0)
        try:
            self.handle = api().create_job(flags)
        except OSError:
            if kill_on_close:
                raise
            self.handle = None

    def start(self, argv, creationflags=0, **options):
        """Popen argv suspended, put it in the job, then let it run, so nothing it starts escapes the job."""
        process = subprocess.Popen(argv, creationflags=creationflags | CREATE_SUSPENDED, **options)
        try:
            if self.handle is not None:
                api().assign(self.handle, process._handle)
        except OSError:
            if self.required:
                _end_unstarted(process)
                raise
            self.close()
        except BaseException:
            _end_unstarted(process)
            raise
        try:
            api().resume(process._handle)
        except BaseException:
            self.kill(process)
            _end_unstarted(process)
            raise
        self.pid = process.pid
        return process

    def active(self):
        if self.handle is None:
            return 0
        try:
            return api().active(self.handle)
        except OSError:
            return 0

    def wait_empty(self, interval=0.5):
        while self.active():
            time.sleep(interval)

    def kill(self, process=None, patience=5):
        """End every process in the job. Without a job, or when Windows does not end it, the process tree by its
        parent IDs (taskkill, given at most patience seconds), and failing that the process itself."""
        if self.handle is not None:
            try:
                api().terminate(self.handle, 1)
                return
            except OSError:
                pass
        if process is None or process.poll() is not None:
            return
        try:
            ended = subprocess.run([taskkill(), "/T", "/F", "/PID", str(process.pid)], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
                                   timeout=patience).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            ended = False
        if not ended:
            try:
                process.kill()
            except OSError:
                pass

    def close(self):
        if self.handle is not None:
            api().close(self.handle)
            self.handle = None

    def release(self):
        """Close the job and let what still runs in it go on: a job made with kill_on_close ends its processes
        only when its holder ends without coming here (killed, or an error before it could).

        Returns None, or the OSError that kept Windows from clearing kill_on_close. The handle is then kept
        rather than closed, which would end what the command started to outlive it (an App Server daemon):
        that ends with this process instead."""
        if self.handle is None:
            return None
        try:
            api().limit_job(self.handle, JOB_OBJECT_LIMIT_BREAKAWAY_OK)
        except OSError as exc:
            self.kept, self.handle = self.handle, None
            return exc
        self.close()
        return None
