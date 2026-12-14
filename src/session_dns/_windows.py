"""Native Windows counterparts of what session-dns takes from POSIX: flock, AF_UNIX sockets, a process that
outlives its parent, a process group to stop, and asking whether a process lives.

Only used when os.name == "nt" (see portable.py). Every Win32 call goes through api(), which tests replace with a
fake object, so these functions run on any platform under test. The ctypes declarations live in _win32, which
api() imports on first use: importing this module (as portable does everywhere) loads no ctypes.
"""

import errno
import os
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


_API = None


def api():
    """The Win32 calls (_win32.Win32), made ready on first use."""
    global _API
    if _API is None:
        from . import _win32
        _API = _win32.Win32()
    return _API


def elevated():
    """Whether this process runs elevated (an administrator's full token); True when that cannot be told."""
    try:
        return api().elevated()
    except OSError:
        return True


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
