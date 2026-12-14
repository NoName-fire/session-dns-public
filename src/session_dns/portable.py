"""What differs between POSIX and native Windows, in one place.

On POSIX each function does exactly what its call sites did before Windows was supported. On Windows
(WINDOWS true) it uses session_dns._windows. Tests set WINDOWS to exercise either side.
"""

import ntpath
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import threading
import time

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

from . import _windows


WINDOWS = os.name == "nt"

if WINDOWS:
    # Windows looks for a program named without a path in the current directory before PATH: CPython's
    # shutil.which and CreateProcess alike, unless this variable is set. session-dns runs in its caller's
    # directory (a harness's project, or the cwd an MCP call names), where any file may have been put, so it is
    # set for this process and what it starts. which() and command() below skip the current directory anyway.
    os.environ.setdefault("NoDefaultCurrentDirectoryInExePath", "1")

LOCK_SH, LOCK_EX, LOCK_NB, LOCK_UN = ((fcntl.LOCK_SH, fcntl.LOCK_EX, fcntl.LOCK_NB, fcntl.LOCK_UN) if fcntl else
                                      (_windows.LOCK_SH, _windows.LOCK_EX, _windows.LOCK_NB, _windows.LOCK_UN))


def flock(fd, operation):
    """fcntl.flock, or LockFileEx on Windows (see _windows.flock for how the two differ)."""
    if WINDOWS:
        _windows.flock(fd, _windows_operation(operation))
    else:
        fcntl.flock(fd, operation)


def _windows_operation(operation):
    """The same request in _windows' constants, whatever this platform's fcntl numbers them."""
    return ((_windows.LOCK_SH if operation & LOCK_SH else 0) | (_windows.LOCK_EX if operation & LOCK_EX else 0)
            | (_windows.LOCK_NB if operation & LOCK_NB else 0) | (_windows.LOCK_UN if operation & LOCK_UN else 0))


def close_and_unlink(fd, path):
    """Remove a lock file this process holds through fd, then close it. Windows cannot remove an open file, so
    there it closes first and leaves the file to whoever opened it meanwhile."""
    if not WINDOWS:
        os.unlink(path)
        os.close(fd)
        return
    os.close(fd)
    try:
        os.unlink(path)
    except (FileNotFoundError, PermissionError):
        pass


def replace(source, target, attempts=50):
    """os.replace. On Windows a target another process has open cannot be replaced for that moment, so it is
    retried for about a second."""
    for attempt in range(attempts if WINDOWS else 1):
        try:
            return os.replace(source, target)
        except PermissionError:
            if not WINDOWS or attempt == attempts - 1:
                raise
            time.sleep(0.02)


def python():
    """The start of a command line that runs this Python for a child of session-dns. On Windows the child reads
    and writes UTF-8 whatever the console code page (-X utf8; -I would ignore PYTHONUTF8)."""
    return [sys.executable, "-X", "utf8"] if WINDOWS else [sys.executable]


def alive(pid):
    """Whether a process with this ID exists (on POSIX it may belong to another user)."""
    if WINDOWS:
        return _windows.alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def elevated():
    """Whether this is an elevated (administrator) process on Windows, or one whose elevation cannot be told.
    Always False elsewhere."""
    return WINDOWS and _windows.elevated()


def popen_detached(argv, **options):
    """A child that outlives this command: a new session on POSIX, a detached process group on Windows."""
    if WINDOWS:
        return _windows.popen_detached(argv, **options)
    import subprocess
    return subprocess.Popen(argv, start_new_session=True, **options)


def readline(stream, timeout):
    """One line from a child's pipe, or b"" when none comes within timeout (Windows cannot select() a pipe)."""
    if not WINDOWS:
        import select
        return stream.readline() if select.select([stream], [], [], timeout)[0] else b""
    line = []
    reader = threading.Thread(target=lambda: line.append(stream.readline()), daemon=True)
    reader.start()
    reader.join(timeout)
    return line[0] if line else b""


_SHIM_TARGET = re.compile(r'"%(?:dp0|~dp0)%\\?([^"%]+\.(?:exe|js|cjs|mjs))"', re.IGNORECASE)


_BATCH = (".cmd", ".bat")
_PATHEXT = ".COM;.EXE;.BAT;.CMD"


def which(name, path=None, *, isfile=os.path.isfile):
    """shutil.which, except on Windows, where the current directory is never searched: a name without a
    directory is looked up only in the folders of PATH (or of path) that have a drive and a root, or are a UNC
    share, with PATHEXT's extensions when it has none of them (PATHEXT empty counts as unset, as in
    shutil.which). An empty, relative, root-relative (\\tools) or drive-relative (C:tools) entry depends on the
    current directory and is skipped. A name with a directory is checked where it says. isfile tells whether a
    file is there."""
    if not WINDOWS:
        return shutil.which(name, path=path)
    name = os.fspath(name)
    if ntpath.dirname(name):
        return shutil.which(name)
    extensions = [ext.strip().lower() for ext in os.environ.get("PATHEXT", "").split(";") if ext.strip()]
    extensions = extensions or _PATHEXT.lower().split(";")
    names = [name] if ntpath.splitext(name)[1].lower() in extensions else [name + ext for ext in extensions]
    folders = os.environ.get("PATH", "") if path is None else path
    for folder in folders.split(";"):
        folder = folder.strip().strip('"')
        if not _rooted(folder):
            continue
        for candidate in names:
            found = ntpath.join(folder, candidate)
            if isfile(found):
                return found
    return None


def _rooted(folder):
    """Whether a Windows folder is the same wherever the process runs: C:\\tools or \\\\server\\share."""
    drive, rest = ntpath.splitdrive(folder)
    return bool(drive) and (drive.startswith(("\\", "/")) or rest.startswith(("\\", "/")))


def _which(name, path=None):
    return which(name, path)


def command(path, *, which=_which):
    """The argument list that runs the program at path. On POSIX that is [path]. On Windows a program is often
    a launcher CreateProcess cannot run, or should not run with user text in its arguments:
    - <base>/bin/<name> beside <base>/lib/entry.mjs (codex-bridge, dsh-bridge, session-view): node on the
      entry, node named by the first line of <base>/config/node when that exists, else node.exe from PATH;
    - an npm .cmd/.bat shim: its .exe target, or node on its .js target; another .cmd/.bat is refused, since
      cmd.exe would parse the arguments;
    - a script whose first line is a #! naming python: this Python on it.
    A program named without a directory (git) is looked up with which(), never in the current directory:
    FileNotFoundError when PATH has none.
    The program this ends with is never a batch file, whatever named it: OSError instead."""
    path = os.fspath(path)
    if not WINDOWS:
        return [path]
    if not ntpath.dirname(path):
        found = which(path)
        if not found:
            raise FileNotFoundError(f"{path} was not found on PATH.")
        path = found
    resolved = _command(Path(path), path, which)
    if batch_file(resolved[0]):
        raise OSError(f"{Path(resolved[0]).name} is a batch file; it cannot be run safely with these arguments.")
    return resolved


def batch_file(program):
    """Whether Windows would run program as a batch file: it drops trailing dots and spaces from a name and
    matches its extension in any case."""
    return os.path.basename(os.fspath(program)).rstrip(". ").lower().endswith(_BATCH)


def _command(location, path, which):
    base = location.parent.parent
    entry = base / "lib" / "entry.mjs"
    if location.parent.name.lower() == "bin" and entry.is_file():
        return [_node(base / "config" / "node", which), str(entry)]
    suffix = location.suffix.lower()
    if suffix in _BATCH:
        try:
            text = location.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        found = _SHIM_TARGET.findall(text)
        if not found:
            raise OSError(f"{location.name} is a batch file that is not an npm shim; it cannot be run safely.")
        target = location.parent / found[-1].replace("/", "\\")
        if target.suffix.lower() == ".exe":
            return [str(target)]
        local = location.parent / "node.exe"
        return [str(local) if local.is_file() else _node(None, which), str(target)]
    if suffix in ("", ".py"):
        try:
            with open(location, "rb") as file:
                first = file.readline(512)
        except OSError:
            first = b""
        if first.startswith(b"#!") and b"python" in first.lower():
            return [*python(), path]
    return [path]


def _node(config, which):
    if config is not None:
        try:
            lines = config.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
        configured = lines[0].strip() if lines else ""
        if configured:
            return configured
    # node.exe by name: a bare "node" would also find a node.cmd or node.bat earlier on PATH.
    found = which("node.exe")
    if not found:
        raise OSError("node.exe was not found on PATH.")
    return found


# CreateProcess takes a command line of at most 32767 UTF-16 code units. A turn's prompt is its last argument,
# and a notice may be put before it when the turn starts: that much is kept free.
COMMAND_LINE_LIMIT = 32767 - 4096


def fits_command_line(arguments, text):
    """Whether arguments, with text added to the last one, make a Windows command line short enough to start.
    Counted as Windows does, in UTF-16 code units: a character outside the BMP (an emoji) takes two."""
    line = subprocess.list2cmdline([*arguments[:-1], arguments[-1] + text])
    return len(line.encode("utf-16-le", "surrogatepass")) // 2 <= COMMAND_LINE_LIMIT


def argv(arguments):
    """command() applied to the program of an argument list."""
    return [*command(arguments[0]), *arguments[1:]]


def reparse_point(path):
    """Whether path itself is a link of any kind: a symbolic link, or on Windows a junction or another reparse
    point. False when it does not exist."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0)
                                               & _windows.FILE_ATTRIBUTE_REPARSE_POINT)


def opened_path(fd):
    """Windows: the path the file open as fd was reached by, links and junctions resolved."""
    return _windows.final_path(fd)


def same_opened_path(fd, path):
    """Windows: whether the file open as fd was reached by path itself, with no link or junction on the way.
    Both are compared in the usual form, so a path given with a \\\\?\\ prefix matches as well."""
    expected = _windows.plain_path(os.path.abspath(path))
    return os.path.normcase(opened_path(fd)) == os.path.normcase(expected)


def utf8_stdio():
    """On Windows, make the standard streams UTF-8 whatever the console or pipe code page."""
    if not WINDOWS:
        return
    for stream, options in ((sys.stdin, {}), (sys.stdout, {"newline": "\n"}), (sys.stderr, {"newline": "\n"})):
        try:
            # JSON lines go out as they are on POSIX: a line feed, not CR LF.
            stream.reconfigure(encoding="utf-8", **options)
        except (AttributeError, ValueError):
            pass


def connect_unix(path, timeout=None):
    """A stream socket connected to the AF_UNIX socket at path; OSError when nothing listens there. The timeout
    bounds the connection as well as each later operation."""
    if WINDOWS:
        connection = _windows.connect_unix(path, timeout)
    else:
        import socket
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            connection.settimeout(timeout)
            connection.connect(os.fspath(path))
        except BaseException:
            connection.close()
            raise
    connection.settimeout(timeout)
    return connection


def inherit(fd):
    """Popen options that hand the descriptor fd (when not None) to the child. Windows cannot hand a lock to
    a child: there the caller keeps holding it until the child exits."""
    return {"pass_fds": (fd,)} if fd is not None and not WINDOWS else {}


# Windows Popen creationflags for a console program started without a window of its own.
NO_WINDOW = _windows.CREATE_NO_WINDOW


def job(kill_on_close=False):
    """A Windows job object (see _windows.Job) for a command and everything it starts."""
    return _windows.Job(kill_on_close)


REAP_PATIENCE = 5


def _reap(process, patience=None):
    """Collect an ended child's output for at most patience seconds. A child that is still running keeps its
    pipes: on Windows communicate reads them in threads, and closing a pipe one of them is reading would wait
    for that read, as long as the child runs. The threads are daemons and end with the child."""
    try:
        process.communicate(timeout=REAP_PATIENCE if patience is None else patience)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass


def text_stdin(process):
    """On Windows, let a child's text stdin pass line feeds as they are: a Windows text pipe turns each \\n into
    \\r\\n, which would change a message on its way to a bridge or a command."""
    if WINDOWS and process.stdin is not None and hasattr(process.stdin, "reconfigure"):
        process.stdin.reconfigure(newline="\n")


def run_text(arguments, text, *, timeout, env=None, hold=None):
    """subprocess.run(arguments) for a program that reads text (None: nothing) and answers UTF-8 text, such as a
    bridge or ssh. hold is the descriptor of a lock the program must keep while it runs (the routing lock): on
    POSIX the child gets it. Windows gives no lock to a child (it ends with the caller, inherited handle or not),
    so there the child runs in a job that ends when the caller ends: a delivery the caller can no longer guard is
    stopped rather than finished unguarded. Where Windows cannot make that job or put the child in it, the child
    does not run (OSError). A normal return lets what the child started (a daemon) go on."""
    stdin_options = {"input": text} if text is not None else {"stdin": subprocess.DEVNULL}
    if not WINDOWS:
        return subprocess.run(arguments, **stdin_options, capture_output=True, encoding="utf-8",
                              **inherit(hold), timeout=timeout, check=False, env=env)
    work = job(kill_on_close=True)
    try:
        process = work.start(arguments, creationflags=NO_WINDOW,
                             stdin=subprocess.PIPE if text is not None else subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", env=env)
    except BaseException:
        work.close()
        raise
    try:
        text_stdin(process)
        stdout, stderr = process.communicate(text, timeout=timeout)
    except BaseException:
        # Timed out, interrupted or failed: the child and what it started end now, and the wait for them is
        # bounded even when Windows does not end them.
        work.kill(process, REAP_PATIENCE)
        _reap(process)
        work.close()
        raise
    problem = work.release()
    if problem is not None:
        # The answer stands (a delivery may have happened); only what the child started is at risk.
        try:
            print(f"session-dns: warning: {os.path.basename(str(arguments[0]))} finished, but its job could not be "
                  f"let go ({problem}): what it started ends when this command ends.", file=sys.stderr)
        except (OSError, ValueError):
            pass  # A closed or broken stderr must not turn a delivered answer into a failure.
    return subprocess.CompletedProcess(arguments, process.returncode, stdout, stderr)
