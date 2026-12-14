"""The native Windows branches, run on any platform: Win32 calls go to a fake that keeps their contracts
(LockFileEx through flock, a job object as a list of processes), and portable.WINDOWS is switched on.

Tests that need Windows itself are in WindowsOnlyTests and skip elsewhere."""

from contextlib import contextmanager, redirect_stderr, redirect_stdout
import errno
import importlib.util
import io
import json
import ntpath
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import tempfile
import shutil
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from session_dns import _windows, digest, portable, remote, scope, service, store as store_module, subagents
from session_dns.adapters import _cli_session, _cli_turn, claude, codex, dsh
from session_dns.adapters._codex_rpc import AppServerRpc
from session_dns import mcp
from session_dns.models import Error

try:
    import fcntl
except ImportError:
    fcntl = None

POSIX = fcntl is not None and hasattr(socket, "AF_UNIX")
_POPEN = subprocess.Popen
# Processes FakePopen started, by the handle the job calls receive.
_PROCESSES = {}
posix_only = unittest.skipUnless(POSIX, "the fake Win32 layer is built on flock and AF_UNIX; on Windows "
                                 "WindowsOnlyTests and the rest of the suite make the real calls")


def tearDownModule():
    """End what FakePopen started and close its pipes. _PROCESSES keeps every such process for the fake job calls,
    so the command of a call that was cut short (McpTests: a timeout, a broken pipe) would otherwise keep its
    pipes open, and perhaps run, until the interpreter exits, which warns of both."""
    for process in _PROCESSES.values():
        if process.poll() is None:
            process.kill()
        try:
            process.wait(5)
        except subprocess.TimeoutExpired:
            pass
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
    _PROCESSES.clear()


def scratch(test, prefix="win-"):
    parent = Path(os.environ.get("TMPDIR") or ROOT / "tmp")
    parent.mkdir(exist_ok=True)
    directory = tempfile.TemporaryDirectory(prefix=prefix, dir=parent)
    test.addCleanup(directory.cleanup)
    return Path(directory.name).resolve()


class FakeWin32:
    """What _windows.Win32 does, on POSIX: LockFileEx on byte 0 as flock, a job object as the processes put in
    it, Winsock AF_UNIX as Python's."""

    def __init__(self):
        self.calls = []
        self.jobs = {}
        self.closed_sockets = []
        self.lock_error = None
        self.is_elevated = False

    def elevated(self):
        if isinstance(self.is_elevated, BaseException):
            raise self.is_elevated
        return self.is_elevated

    def handle(self, fd):
        return fd

    def lock(self, handle, exclusive, wait):
        self.calls.append(("lock", exclusive, wait))
        if self.lock_error:
            return self.lock_error
        try:
            fcntl.flock(handle, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            return _windows.ERROR_LOCK_VIOLATION
        return 0

    def unlock(self, handle):
        self.calls.append(("unlock",))
        fcntl.flock(handle, fcntl.LOCK_UN)
        return 0

    def unix_socket(self):
        # A bare descriptor, as Winsock gives a bare handle: whoever ends with it owns it.
        return socket.socket(socket.AF_UNIX, socket.SOCK_STREAM).detach()

    def start_connect(self, handle, raw, blocking):
        self.calls.append(("connect", blocking))
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM, fileno=handle)
        try:
            connection.setblocking(blocking)
            connection.connect(raw)
            return 0
        except OSError as exc:
            return exc.errno
        finally:
            connection.setblocking(True)
            connection.detach()

    def wait_connected(self, handle, timeout):
        return 0

    def close_socket(self, handle):
        self.closed_sockets.append(handle)
        os.close(handle)

    def error(self, code):
        return OSError(code, os.strerror(code))

    def final_path(self, handle):
        if hasattr(fcntl, "F_GETPATH"):  # macOS
            return fcntl.fcntl(handle, fcntl.F_GETPATH, bytes(1024)).rstrip(b"\0").decode()
        return os.readlink(f"/proc/self/fd/{handle}")

    def alive(self, pid):
        return pid == os.getpid()

    def create_job(self, flags):
        handle = len(self.jobs) + 100
        self.jobs[handle] = {"flags": flags, "processes": [], "closed": False}
        return handle

    def limit_job(self, job, flags):
        self.calls.append(("limit", job, flags))
        self.jobs[job]["flags"] = flags

    def assign(self, job, process):
        self.calls.append(("assign", job))
        self.jobs[job]["processes"].append(_PROCESSES[int(process)])

    def resume(self, process):
        self.calls.append(("resume", _PROCESSES[int(process)]))

    def active(self, job):
        return sum(1 for process in self.jobs[job]["processes"] if process.poll() is None)

    def terminate(self, job, code):
        self.calls.append(("terminate", job))
        self._end(job)

    def _end(self, job):
        # terminate, not kill: a test may patch Popen.kill to see what session-dns itself ends.
        for process in self.jobs[job]["processes"]:
            if process.poll() is None:
                process.terminate()

    def close(self, handle):
        self.jobs[handle]["closed"] = True
        if self.jobs[handle]["flags"] & _windows.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE:
            self.calls.append(("closed-killing", handle))
            self._end(handle)


class FakePopen:
    """subprocess.Popen without CREATE_SUSPENDED (which POSIX lacks): a real process, its handle itself."""

    def __init__(self, record):
        self.record = record

    def __call__(self, argv, creationflags=0, **options):
        self.record.append({"argv": list(argv), "creationflags": creationflags, **options})
        process = _POPEN(argv, **options)
        if not hasattr(process, "_handle"):  # POSIX
            process._handle = id(process)
        _PROCESSES[int(process._handle)] = process
        return process


@contextmanager
def windows(api=None):
    """portable and the turn runner take their Windows branches, with api standing in for Win32."""
    api = api or FakeWin32()
    with patch.object(portable, "WINDOWS", True), patch.object(_cli_turn, "WINDOWS", True), \
            patch.object(_windows, "_API", api):
        yield api


@posix_only
class LockTests(unittest.TestCase):
    def setUp(self):
        self.path = scratch(self) / "lock"

    def open(self):
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, fd)
        return fd

    def test_lockfileex_takes_the_place_of_flock(self):
        first, second = self.open(), self.open()
        with windows() as api:
            portable.flock(first, portable.LOCK_EX | portable.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                portable.flock(second, portable.LOCK_SH | portable.LOCK_NB)
            portable.flock(first, portable.LOCK_UN)
            portable.flock(second, portable.LOCK_SH | portable.LOCK_NB)
        self.assertEqual(api.calls[:2], [("lock", True, False), ("lock", False, False)])
        self.assertIn(("unlock",), api.calls)

    def test_other_lock_failures_are_not_contention(self):
        fd = self.open()
        api = FakeWin32()
        api.lock_error = _windows.ERROR_ACCESS_DENIED
        with windows(api):
            with self.assertRaises(OSError) as raised:
                portable.flock(fd, portable.LOCK_EX | portable.LOCK_NB)
        self.assertNotIsInstance(raised.exception, BlockingIOError)
        self.assertEqual(raised.exception.winerror if hasattr(raised.exception, "winerror") else
                         raised.exception.args[-1], _windows.ERROR_ACCESS_DENIED)

    def test_the_registry_locks_a_file_beside_it_instead_of_its_folder(self):
        db = self.path.with_name("registry.sqlite3")
        with windows():
            registry = store_module.Store(db, "box")
            with registry.routing() as routing_fd:
                self.assertIsInstance(routing_fd, int)
            registry.close()
            with store_module._open_close_lock(registry.path, portable.LOCK_EX):
                held = os.open(str(db) + ".open-lock", os.O_RDWR)
                try:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(held, fcntl.LOCK_SH | fcntl.LOCK_NB)
                finally:
                    os.close(held)
        self.assertTrue(Path(str(db) + ".open-lock").is_file())

    def test_a_reader_creates_no_lock_file_and_never_reads_without_the_lock(self):
        db = self.path.with_name("registry.sqlite3")
        with windows():
            empty = store_module.Store(db, "box", readonly=True)
            empty.close()
            self.assertEqual(list(db.parent.iterdir()), [])
            store_module.Store(db, "box").close()  # a writer makes the registry and its lock file
            self.assertTrue(Path(str(db) + ".open-lock").is_file())
            real_open = store_module.os.open

            def refuse_lock(path, flags, *args):
                if str(path).endswith(".open-lock"):
                    raise PermissionError(errno.EACCES, "denied", str(path))
                return real_open(path, flags, *args)

            with patch.object(store_module.os, "open", refuse_lock):
                with self.assertRaises(Error) as raised:
                    store_module.Store(db, "box", readonly=True)
                self.assertEqual(raised.exception.code, "registry_recovery_required")
                with self.assertRaises(PermissionError):
                    store_module.Store(db, "box").close()
            os.remove(str(db) + ".open-lock")  # a registry made before there were lock files, or copied in
            store_module.Store(db, "box", readonly=True).close()
            self.assertTrue(Path(str(db) + ".open-lock").is_file())  # opened as a writer would

    def test_a_reader_racing_the_first_writer_waits_for_its_lock(self):
        db = self.path.with_name("registry.sqlite3")
        finished = self.path.parent / "finished" / "registry.sqlite3"
        with windows():
            store_module.Store(finished, "box").close()
            real_open = store_module.os.open
            ready, writer = threading.Event(), []

            def write():
                # The first writer: lock file, an empty registry, then (slowly) its schema, all under the lock.
                with store_module._open_close_lock(db, portable.LOCK_EX):
                    db.touch()
                    ready.set()
                    time.sleep(0.3)
                    shutil.copyfile(finished, db)

            def lock_made_too_late(path, flags, *args):
                if str(path).endswith(".open-lock") and not writer:
                    writer.append(threading.Thread(target=write))
                    writer[0].start()
                    ready.wait(5)
                    raise FileNotFoundError(errno.ENOENT, "not yet", str(path))
                return real_open(path, flags, *args)

            with patch.object(store_module.os, "open", lock_made_too_late):
                reader = store_module.Store(db, "box", readonly=True)
            writer[0].join(5)
            self.assertEqual(reader.version, store_module.SCHEMA_VERSION)
            reader.close()

    def test_a_reader_that_found_no_registry_reads_none_made_after(self):
        db = self.path.with_name("registry.sqlite3")
        real_exists = store_module.os.path.exists

        def made_just_after(path):
            found = real_exists(path)
            if str(path) == str(db) and not found:
                db.touch()  # an empty registry a writer is still making, under a lock this reader never saw
            return found

        with windows(), patch.object(store_module.os.path, "exists", made_just_after):
            reader = store_module.Store(db, "box", readonly=True)
        self.assertEqual(reader.db.execute("SELECT COUNT(*) FROM groups").fetchone()[0], 0)
        reader.close()

    def test_a_held_lock_file_is_closed_before_it_is_removed(self):
        fd = self.open()
        order = []
        real_close = os.close

        def close(descriptor):
            order.append("close")
            real_close(descriptor)

        def refuse(path):
            order.append("unlink")
            raise PermissionError(errno.EACCES, "in use", path)

        other = os.open(self.path, os.O_RDWR)
        with windows(), patch.object(portable.os, "close", close), patch.object(portable.os, "unlink", refuse):
            portable.close_and_unlink(other, self.path)
        self.assertEqual(order, ["close", "unlink"])
        with self.assertRaises(OSError):
            os.fstat(other)
        os.fstat(fd)


class ReplaceTests(unittest.TestCase):
    def test_a_target_open_elsewhere_is_replaced_once_it_is_free(self):
        attempts = []

        def replace(source, target):
            attempts.append((source, target))
            if len(attempts) < 3:
                raise PermissionError(errno.EACCES, "in use")

        with patch.object(portable, "WINDOWS", True), patch.object(portable.os, "replace", replace), \
                patch.object(portable.time, "sleep"):
            portable.replace("a", "b")
        self.assertEqual(len(attempts), 3)

    def test_posix_does_not_retry(self):
        with patch.object(portable, "WINDOWS", False), \
                patch.object(portable.os, "replace", side_effect=PermissionError(errno.EACCES, "no")) as replace:
            with self.assertRaises(PermissionError):
                portable.replace("a", "b")
        self.assertEqual(replace.call_count, 1)


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.root = scratch(self)

    def write(self, relative, text):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def command(self, path, which=lambda name: f"/found/{name}"):
        with patch.object(portable, "WINDOWS", True):
            return portable.command(path, which=which)

    def test_posix_runs_the_path_itself(self):
        with patch.object(portable, "WINDOWS", False):
            self.assertEqual(portable.command(self.root / "x"), [str(self.root / "x")])

    def test_a_node_tool_runs_its_entry_with_the_configured_node(self):
        launcher = self.write("codex-bridge/bin/codex-bridge", "#!/bin/sh\nexec node ...\n")
        entry = self.write("codex-bridge/lib/entry.mjs", "")
        self.assertEqual(self.command(launcher), ["/found/node.exe", str(entry)])
        self.write("codex-bridge/config/node", "C:\\node\\node.exe\nC:\\other\\node.exe\n")
        self.assertEqual(self.command(launcher), ["C:\\node\\node.exe", str(entry)])

    def test_node_is_node_exe_and_never_a_batch_file(self):
        launcher = self.write("codex-bridge/bin/codex-bridge", "#!/bin/sh\nexec node ...\n")
        self.write("codex-bridge/lib/entry.mjs", "")
        asked = []
        self.command(launcher, which=lambda name: asked.append(name) or f"/found/{name}")
        self.assertEqual(asked, ["node.exe"])  # not "node", which PATHEXT would let find node.cmd first
        with self.assertRaisesRegex(OSError, "node.exe was not found"):
            self.command(launcher, which=lambda name: None)
        for configured in ("C:\\node\\node.bat", "C:\\node\\NODE.CMD", "C:\\node\\node.Cmd.", "C:\\node\\node.bat. ."):
            self.write("codex-bridge/config/node", configured + "\n")
            with self.subTest(configured=configured), self.assertRaisesRegex(OSError, "batch file"):
                self.command(launcher)
        shim = self.write("npm/codex.cmd", '@ECHO off\r\n"%_prog%"  "%dp0%\\node_modules\\codex\\bin\\codex.js" %*\r\n')
        with self.assertRaisesRegex(OSError, "batch file"):
            self.command(shim, which=lambda name: "C:\\tools\\node.cmd")

    def test_a_batch_file_is_known_by_the_name_windows_reads(self):
        # Windows drops trailing dots and spaces from a file name, so each of these runs as a batch file.
        for name in ("node.Cmd.", "node.cmd ", "node.BAT. ."):
            program = self.write("tools/" + name, "@echo off\r\n")
            with self.subTest(name=name), self.assertRaisesRegex(OSError, "batch file"):
                self.command(program)
        self.assertFalse(portable.batch_file("C:\\node\\node.exe"))
        self.assertFalse(portable.batch_file("C:\\tools\\cmd"))

    def test_an_npm_shim_runs_its_target(self):
        exe = self.write("npm/claude.cmd", '@ECHO off\r\n"%dp0%\\node_modules\\@anthropic-ai\\claude-code\\bin\\claude.exe"'
                         '   %*\r\n')
        self.assertEqual(self.command(exe),
                         [str(self.root / "npm" / "node_modules\\@anthropic-ai\\claude-code\\bin\\claude.exe")])
        script = self.write("npm/codex.cmd", '@ECHO off\r\nIF EXIST "%dp0%\\node.exe" (\r\n  SET "_prog=%dp0%\\node.exe"\r\n'
                            ') ELSE (\r\n  SET "_prog=node"\r\n)\r\n"%_prog%"  "%dp0%\\node_modules\\@openai\\codex\\bin\\'
                            'codex.js" %*\r\n')
        target = str(self.root / "npm" / "node_modules\\@openai\\codex\\bin\\codex.js")
        self.assertEqual(self.command(script), ["/found/node.exe", target])
        self.write("npm/node.exe", "")
        self.assertEqual(self.command(script), [str(self.root / "npm" / "node.exe"), target])

    def test_another_batch_file_is_refused(self):
        batch = self.write("tool.bat", "@echo %1\r\n")
        with self.assertRaises(OSError):
            self.command(batch)

    def test_a_python_script_runs_under_this_python(self):
        script = self.write("fake-bridge", f"#!{sys.executable}\nprint('hi')\n")
        self.assertEqual(self.command(script), [sys.executable, "-X", "utf8", str(script)])
        other = self.write("plain", "#!/bin/sh\necho hi\n")
        self.assertEqual(self.command(other), [str(other)])
        self.assertEqual(self.command(self.root / "missing.exe"), [str(self.root / "missing.exe")])

    def enter(self, folder):
        previous = os.getcwd()
        os.chdir(folder)
        self.addCleanup(os.chdir, previous)

    def test_a_program_named_without_a_folder_is_not_taken_from_the_current_directory(self):
        """git, as the worktree and scope code name it: a script called git in the folder session-dns runs in
        (any project it serves) is not read for its shebang and run, and PATH has the last word."""
        self.write("project/git", f"#!{sys.executable}\nprint('planted')\n")
        self.enter(self.root / "project")
        with self.assertRaises(FileNotFoundError):
            self.command("git", which=lambda name: None)
        self.assertEqual(self.command("git", which=lambda name: "C:\\Git\\cmd\\git.exe"), ["C:\\Git\\cmd\\git.exe"])
        with patch.object(portable, "WINDOWS", False):
            self.assertEqual(portable.argv(["git", "status"]), ["git", "status"])

    def test_which_on_windows_looks_only_in_the_absolute_folders_of_path(self):
        """With Windows' path rules wherever the test runs: a folder counts when it has a drive and a root or is a
        UNC share. The current directory and relative, root-relative (on the current drive) and drive-relative
        (in that drive's current directory) entries are skipped, whatever ntpath.isabs says of them."""
        files = {"C:\\bin\\claude.cmd", "C:\\bin\\claude.exe", "\\\\server\\tools\\agy.exe", "D:/tools\\herdr.exe",
                 "codex.exe", ".\\codex.exe", "sub\\codex.exe", "\\tools\\codex.exe", "C:tools\\codex.exe"}
        listed = ";".join(["", ".", "sub", "\\tools", "C:tools", ' "C:\\bin" ', "\\\\server\\tools", "D:/tools"])

        def which(name, **options):
            return portable.which(name, **{"path": listed, "isfile": files.__contains__, **options})

        with patch.object(portable, "WINDOWS", True), patch.dict(os.environ, {"PATHEXT": ".COM;.EXE;.BAT;.CMD"}):
            self.assertEqual(which("claude"), "C:\\bin\\claude.exe")
            self.assertEqual(which("claude.cmd"), "C:\\bin\\claude.cmd")
            self.assertEqual(which("agy"), "\\\\server\\tools\\agy.exe")
            self.assertEqual(which("herdr"), "D:/tools\\herdr.exe")
            self.assertIsNone(which("codex"))
            with patch.dict(os.environ, {"PATH": listed}):
                self.assertEqual(which("claude", path=None), "C:\\bin\\claude.exe")
            # Set but empty is unset, as in shutil.which; the extensions are matched in any case.
            for pathext in ("", " ; ", ".exe;.cmd"):
                with patch.dict(os.environ, {"PATHEXT": pathext}):
                    self.assertEqual(which("claude"), "C:\\bin\\claude.exe", repr(pathext))

    def test_argv_keeps_the_arguments(self):
        script = self.write("fake", f"#!{sys.executable}\n")
        with patch.object(portable, "WINDOWS", True):
            self.assertEqual(portable.argv([str(script), "send", "x y"]),
                             [sys.executable, "-X", "utf8", str(script), "send", "x y"])


class SmallHelperTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "Windows loads ctypes for its Win32 calls")
    def test_commands_on_posix_do_not_load_ctypes(self):
        """portable imports _windows everywhere; its ctypes half (_win32) loads only when a Win32 call is made."""
        code = ("import sys; sys.path.insert(0, sys.argv[1]); sys.modules['ctypes'] = None; "
                "from session_dns import cli, mcp, portable, service, _windows; "
                "from session_dns.adapters import _cli_turn, codex, claude; print('loaded')")
        done = subprocess.run([sys.executable, "-I", "-c", code, str(ROOT / "src")], capture_output=True, text=True,
                              timeout=60, check=False)
        self.assertEqual(done.stdout.strip(), "loaded", done.stderr)

    def test_python_children_read_and_write_utf8_on_windows(self):
        with patch.object(portable, "WINDOWS", True):
            self.assertEqual(portable.python(), [sys.executable, "-X", "utf8"])
        with patch.object(portable, "WINDOWS", False):
            self.assertEqual(portable.python(), [sys.executable])

    def test_no_descriptor_is_handed_to_a_child_on_windows(self):
        with patch.object(portable, "WINDOWS", True):
            self.assertEqual(portable.inherit(7), {})
        with patch.object(portable, "WINDOWS", False):
            self.assertEqual(portable.inherit(7), {"pass_fds": (7,)})
            self.assertEqual(portable.inherit(None), {})

    def test_reparse_points_count_as_links(self):
        info = SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_file_attributes=_windows.FILE_ATTRIBUTE_REPARSE_POINT)
        with patch.object(portable.os, "lstat", return_value=info):
            self.assertTrue(portable.reparse_point("junction"))
        info = SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_file_attributes=0x10)
        with patch.object(portable.os, "lstat", return_value=info):
            self.assertFalse(portable.reparse_point("folder"))
        self.assertFalse(portable.reparse_point(str(ROOT / "no-such-entry")))

    def test_standard_streams_become_utf8_with_line_feeds(self):
        streams = [SimpleNamespace(reconfigure=lambda **options: seen.append(options)) for _ in range(3)]
        seen = []
        with patch.object(portable, "WINDOWS", True), patch.object(portable.sys, "stdin", streams[0]), \
                patch.object(portable.sys, "stdout", streams[1]), patch.object(portable.sys, "stderr", streams[2]):
            portable.utf8_stdio()
        self.assertEqual(seen, [{"encoding": "utf-8"}, {"encoding": "utf-8", "newline": "\n"},
                                {"encoding": "utf-8", "newline": "\n"}])

    def test_a_line_is_read_from_a_pipe_without_select(self):
        # select() takes no pipe on Windows, so only the Windows branch runs there.
        for windows_side in (True, False) if POSIX else (True,):
            with self.subTest(windows=windows_side), patch.object(portable, "WINDOWS", windows_side):
                child = subprocess.Popen([sys.executable, "-c", "import sys, time; print('running', flush=True); "
                                          "time.sleep(5)"], stdout=subprocess.PIPE)
                try:
                    self.assertEqual(portable.readline(child.stdout, 10).strip(), b"running")
                    started = time.monotonic()
                    self.assertEqual(portable.readline(child.stdout, 0.3), b"")
                    self.assertLess(time.monotonic() - started, 3)
                finally:
                    child.kill()
                    child.wait()
                    child.stdout.close()

    def test_seek_read_is_pread(self):
        path = scratch(self) / "data"
        path.write_bytes(b"0123456789")
        fd = os.open(path, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        self.assertEqual(subagents._seek_read(fd, 4, 3), b"3456")
        self.assertEqual(subagents._seek_read(fd, 40, 8), b"89")


class ProcessTests(unittest.TestCase):
    def test_a_detached_child_breaks_away_from_the_job_when_it_may(self):
        calls = []

        def popen(argv, creationflags=0, **options):
            calls.append(creationflags)
            if creationflags & _windows.CREATE_BREAKAWAY_FROM_JOB:
                error = PermissionError(errno.EACCES, "Access is denied")
                error.winerror = _windows.ERROR_ACCESS_DENIED
                raise error
            return "process"

        with patch.object(portable, "WINDOWS", True), patch.object(_windows.subprocess, "Popen", popen):
            self.assertEqual(portable.popen_detached(["x"], stdin=None), "process")
        self.assertEqual(calls, [_windows.DETACHED, _windows.DETACHED & ~_windows.CREATE_BREAKAWAY_FROM_JOB])
        self.assertTrue(calls[0] & _windows.CREATE_NEW_PROCESS_GROUP and calls[0] & _windows.CREATE_NO_WINDOW)

    def test_other_start_failures_are_not_retried(self):
        with patch.object(_windows.subprocess, "Popen", side_effect=FileNotFoundError(errno.ENOENT, "no")) as popen:
            with self.assertRaises(FileNotFoundError):
                _windows.popen_detached(["x"])
        self.assertEqual(popen.call_count, 1)

    def test_a_job_holds_a_process_from_its_start_and_ends_it_whole(self):
        api, record = FakeWin32(), []
        with windows(api), patch.object(_windows.subprocess, "Popen", FakePopen(record)):
            job = _windows.Job()
            process = job.start([sys.executable, "-c", "import time; time.sleep(30)"])
            self.assertEqual(job.active(), 1)
            job.kill(process)
            process.wait(5)
            self.assertEqual(job.active(), 0)
            job.close()
        self.assertTrue(record[0]["creationflags"] & _windows.CREATE_SUSPENDED)
        self.assertEqual([call[0] for call in api.calls], ["assign", "resume", "terminate"])
        self.assertTrue(api.jobs[100]["flags"] & _windows.JOB_OBJECT_LIMIT_BREAKAWAY_OK)
        self.assertTrue(api.jobs[100]["closed"])

    def test_a_process_that_cannot_join_an_observing_job_still_runs(self):
        api = FakeWin32()
        api.assign = lambda job, process: (_ for _ in ()).throw(PermissionError(errno.EACCES, "denied"))
        with windows(api), patch.object(_windows.subprocess, "Popen", FakePopen([])), \
                patch.object(_windows.subprocess, "run") as run:
            job = _windows.Job()
            process = job.start([sys.executable, "-c", "import time; time.sleep(30)"])
            self.assertIsNone(job.handle)
            self.assertIsNone(process.poll())
            run.return_value.returncode = 128  # taskkill found nothing: the process itself is ended
            job.kill(process)
            self.assertEqual(process.wait(5), -9 if os.name != "nt" else 1)
            job.kill(process)  # an ended process is left alone: its ID may be another's by now
        self.assertIn(("resume", process), api.calls)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0][:4], [_windows.taskkill(), "/T", "/F", "/PID"])

    def test_a_job_that_must_end_with_its_caller_is_never_left_out(self):
        marker_code = "import sys, time; time.sleep(1); open(sys.argv[1], 'w').write('ran')"
        with tempfile.TemporaryDirectory() as raw:
            marker = Path(raw) / "ran"
            refused = FakeWin32()
            refused.create_job = lambda flags: (_ for _ in ()).throw(PermissionError(errno.EACCES, "no job"))
            record = []
            with windows(refused), patch.object(_windows.subprocess, "Popen", FakePopen(record)):
                with self.assertRaises(PermissionError):
                    _windows.Job(kill_on_close=True)
                self.assertIsNone(_windows.Job().handle)  # an observing job does without
                with self.assertRaises(PermissionError):
                    portable.run_text([sys.executable, "-c", marker_code, str(marker)], "x", timeout=30)
            self.assertEqual(record, [])  # nothing was started
            unassigned = FakeWin32()
            unassigned.assign = lambda job, process: (_ for _ in ()).throw(PermissionError(errno.EACCES, "denied"))
            with windows(unassigned), patch.object(_windows.subprocess, "Popen", FakePopen(record)):
                with self.assertRaises(PermissionError):
                    portable.run_text([sys.executable, "-c", marker_code, str(marker)], "x", timeout=30)
            (job, state), = unassigned.jobs.items()
            self.assertTrue(state["closed"])
            self.assertNotIn("resume", [call[0] for call in unassigned.calls])
            started, = record
            time.sleep(1.5)
            self.assertFalse(marker.exists())

    def test_a_job_is_empty_once_every_process_exits(self):
        api = FakeWin32()
        with windows(api), patch.object(_windows.subprocess, "Popen", FakePopen([])):
            job = _windows.Job()
            job.start([sys.executable, "-c", "import time; time.sleep(0.3)"])
            started = time.monotonic()
            job.wait_empty(interval=0.05)
        self.assertGreater(time.monotonic() - started, 0.1)

    def test_alive_asks_windows_not_kill(self):
        with windows(), patch.object(portable.os, "kill") as kill:
            self.assertTrue(portable.alive(os.getpid()))
            self.assertFalse(portable.alive(4))
        kill.assert_not_called()


@posix_only
class SocketTests(unittest.TestCase):
    def listener(self):
        path = str(scratch(self, "s-") / "s")
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(path)
        server.listen(1)
        self.addCleanup(server.close)
        return path, server

    def test_a_windows_unix_socket_is_a_python_socket(self):
        path, server = self.listener()
        with windows():
            client = portable.connect_unix(path, timeout=2)
        with client, server.accept()[0] as accepted:
            client.sendall(b"ping")
            self.assertEqual(accepted.recv(4), b"ping")
            self.assertEqual(client.gettimeout(), 2)

    def test_bad_paths_are_refused_before_connecting(self):
        with windows() as api, patch.object(api, "unix_socket") as connect:
            for path in ("", "a\0b", "x" * _windows.SUN_PATH):
                with self.subTest(path=path[:10]), self.assertRaises(OSError):
                    portable.connect_unix(path)
        connect.assert_not_called()

    def test_a_timeout_bounds_the_connection_itself(self):
        path, _server = self.listener()
        waited = []

        class Slow(FakeWin32):
            def start_connect(self, handle, raw, blocking):
                self.calls.append(("connect", blocking))
                return 0 if blocking else _windows.WSAEWOULDBLOCK

            def wait_connected(self, handle, timeout):
                waited.append(timeout)
                return None  # nothing came of it within the time

        api = Slow()
        with windows(api):
            started = time.monotonic()
            with self.assertRaises(TimeoutError):
                portable.connect_unix(path, timeout=0.25)
            self.assertLess(time.monotonic() - started, 5)
            self.assertEqual((api.calls, waited, len(api.closed_sockets)), ([("connect", False)], [0.25], 1))
            # Without a timeout the connection blocks, as a socket without one does.
            portable.connect_unix(path).close()
        self.assertEqual(api.calls[-1], ("connect", True))

    def test_a_refused_connection_closes_its_socket(self):
        path, _server = self.listener()
        with windows() as api:
            with self.assertRaises(OSError):
                portable.connect_unix(path + "-missing", timeout=1)
        self.assertEqual(len(api.closed_sockets), 1)

    def test_the_codex_daemon_socket_is_probed_through_it(self):
        path, _server = self.listener()
        with windows():
            self.assertTrue(codex._listening(path))
            self.assertFalse(codex._listening(path + "-missing"))

    def test_the_app_server_rpc_connects_through_it(self):
        path, server = self.listener()
        replies = []

        def serve():
            accepted, _ = server.accept()
            with accepted, accepted.makefile("rb") as stream:
                lines = []
                for line in iter(stream.readline, b"\r\n"):
                    lines.append(line)
                replies.append(lines[0])

        worker = threading.Thread(target=serve, daemon=True)
        worker.start()
        connected = []
        real = portable.connect_unix

        def connect(target, timeout=None):
            connected.append(target)
            return real(target, timeout)

        with windows(), patch.object(portable, "connect_unix", connect):
            with self.assertRaises(Exception):
                with AppServerRpc(path, timeout=2):
                    pass
        worker.join(5)
        self.assertEqual((connected, replies), ([path], [b"GET / HTTP/1.1\r\n"]))


class CodexTests(unittest.TestCase):
    def test_an_elevated_process_does_not_update_the_managed_daemon(self):
        """The update restarts the daemon every Codex client shares; Codex refuses an elevated start as well, but
        only after it was asked. Elevation that cannot be told counts as elevated."""
        ran = []
        for elevated in (True, OSError(5, "Access is denied")):
            api = FakeWin32()
            api.is_elevated = elevated
            with self.subTest(elevated=elevated), windows(api), \
                    patch.object(codex, "_busy", return_value=False), \
                    patch.object(codex.subprocess, "run", side_effect=lambda *a, **k: ran.append(a)):
                why = codex._update_daemon("C:\\npm\\codex.exe", "C:\\Users\\u\\.codex", "sock", "0.1")
                self.assertIn("elevated", why)
        self.assertEqual(ran, [])
        with patch.object(portable, "WINDOWS", False):
            self.assertFalse(portable.elevated())

    def test_a_process_that_is_not_elevated_still_updates_the_managed_daemon(self):
        ran = []

        def run(argv, **_options):
            ran.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        with windows(), patch.object(codex, "_busy", return_value=False), \
                patch.object(codex, "_version", return_value="0.2"), \
                patch.object(codex.subprocess, "run", side_effect=run), redirect_stderr(io.StringIO()) as said:
            self.assertFalse(portable.elevated())
            self.assertIsNone(codex._update_daemon("C:\\npm\\codex.exe", "C:\\Users\\u\\.codex", "sock", "0.1"))
        self.assertEqual(ran, [["C:\\npm\\codex.exe", "app-server", "daemon", "update", "--from-cli", "--yes"]])
        self.assertIn("from 0.1 to 0.2", said.getvalue())

    def test_spawn_front_is_refused_on_windows(self):
        adapter = codex.CodexAdapter.__new__(codex.CodexAdapter)
        with patch.object(portable, "WINDOWS", True), patch.object(portable, "which") as which:
            with self.assertRaises(Error) as raised:
                adapter.create("C:\\work")
        self.assertEqual(raised.exception.code, "unsupported_spawn")
        which.assert_not_called()


@posix_only
class TurnRunnerTests(unittest.TestCase):
    def setUp(self):
        self.state = scratch(self)
        self.session = "s1"

    def test_a_runner_that_finds_the_notice_held_is_merged(self):
        marker = self.state / f"{self.session}.notice"
        held = os.open(marker, os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, held)
        fcntl.flock(held, fcntl.LOCK_EX)
        job = {"argv": ["never"], "text": "t", "share_lock": False}
        out = io.StringIO()
        with windows(), redirect_stdout(out), \
                patch.object(_cli_turn.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(json.dumps(job).encode()))), \
                patch.object(_cli_turn, "run", side_effect=AssertionError("no turn")):
            self.assertEqual(_cli_turn.main(str(self.state), self.session, str(marker), "{}"), 0)
        self.assertEqual(out.getvalue(), "merged\n")

    def test_a_windows_runner_reports_and_runs_the_turn_itself(self):
        marker = self.state / f"{self.session}.notice"
        out, log = io.StringIO(), self.state / f"{self.session}.log"
        job = {"argv": [sys.executable, "-c", "import sys; print('turn ' + sys.argv[1])", "x"], "text": "-text",
               "share_lock": False, "cwd": str(self.state)}
        with windows(), redirect_stdout(out), \
                patch.object(_cli_turn.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(json.dumps(job).encode()))), \
                patch.object(_cli_turn.os, "fork", side_effect=AssertionError("no fork"), create=True), \
                patch.object(_cli_turn.os, "dup2"):
            code = _cli_turn.main(str(self.state), self.session, str(marker))
        self.assertEqual((code, out.getvalue()), (0, "running\n"))
        self.assertEqual(log.read_text().strip(), "turn x-text")
        self.assertFalse(marker.exists())

    def test_a_shared_lock_is_kept_until_the_turns_job_is_empty(self):
        events = []

        class Job:
            def start(self, argv, **options):
                events.append(("start", argv))
                return SimpleNamespace(wait=lambda: 3)

            def wait_empty(self):
                events.append(("empty",))

            def close(self):
                events.append(("close",))

        with windows(), patch.object(_cli_turn, "_windows", lambda: SimpleNamespace(Job=Job)):
            self.assertEqual(_cli_turn._run_windows(["agy", "x"], {}, True), 3)
        self.assertEqual(events, [("start", ["agy", "x"]), ("empty",), ("close",)])

    def test_a_dropped_marker_is_closed_before_it_is_removed(self):
        marker = self.state / f"{self.session}.notice"
        held = [os.open(marker, os.O_CREAT | os.O_RDWR, 0o600)]
        order = []
        real_close, real_unlink = os.close, os.unlink
        with windows(), patch.object(_cli_turn.os, "close", lambda fd: (order.append("close"), real_close(fd))), \
                patch.object(_cli_turn.os, "unlink", lambda path: (order.append("unlink"), real_unlink(path))):
            _cli_turn.drop_marker(self.state, self.session, held)
        self.assertEqual((order, held, marker.exists()), (["close", "unlink"], [], False))


class Turns(_cli_session.DetachedTurns):
    harness = "fake"
    label = "fake"

    def _turn(self, session, record):
        return ["C:\\tools\\fake-cli.exe", session, ""]


@posix_only
class DetachedTurnsTests(unittest.TestCase):
    def setUp(self):
        root = scratch(self)
        self.turns = Turns(SimpleNamespace(db=str(root / "registry.sqlite3"), host="box"), "fake-cli")

    def runner(self, report):
        runner = SimpleNamespace(stdin=io.BytesIO(), stdout=io.BytesIO(report), poll=lambda: 0)
        runner.wait = lambda timeout=None: self.fail("a Windows runner is not waited for")
        runner.kill = lambda: None
        runner.stdin.close = lambda: None
        return runner

    def test_the_runner_starts_detached_and_is_not_waited_for(self):
        with windows(), patch.object(portable, "popen_detached", return_value=self.runner(b"running\n")) as start:
            receipt = self.turns._start("s1", "hello")
        self.assertEqual(receipt["status"], "queued")
        self.assertNotIn("merged", receipt)
        argv, options = start.call_args.args[0], start.call_args.kwargs
        self.assertEqual(argv[:5], [sys.executable, "-X", "utf8", "-I", "-B"])
        self.assertNotIn("pass_fds", options)
        job = json.loads(start.return_value.stdin.getvalue())
        self.assertEqual(job["argv"], ["C:\\tools\\fake-cli.exe", "s1", ""])

    def test_a_prompt_too_long_for_a_windows_command_line_is_refused_before_anything_starts(self):
        with windows(), patch.object(portable, "popen_detached") as start:
            with self.assertRaises(Error) as raised:
                self.turns._start("s1", "台" * portable.COMMAND_LINE_LIMIT)
            start.assert_not_called()
            self.assertEqual(raised.exception.code, "unsupported_send")
            self.assertIn("--form wake", raised.exception.message)
        # Windows counts UTF-16 units: 17,000 emoji are 34,000 of them, past the limit at 17,000 characters.
        with windows(), patch.object(portable, "popen_detached") as start:
            with self.assertRaises(Error) as raised:
                self.turns._start("s1", "\U0001F600" * 17000)
            start.assert_not_called()
            self.assertEqual(raised.exception.code, "unsupported_send")
        with windows(), patch.object(portable, "popen_detached", return_value=self.runner(b"running\n")):
            self.assertEqual(self.turns._start("s1", "x" * 20000)["status"], "queued")
        with windows(), patch.object(portable, "popen_detached", return_value=self.runner(b"running\n")):
            self.assertEqual(self.turns._start("s1", "\U0001F600" * 10000)["status"], "queued")
        # POSIX has no such limit: the same prompt goes on to start its runner, as it did.
        with patch.object(portable, "WINDOWS", False), \
                patch.object(portable, "fits_command_line", side_effect=AssertionError("not on POSIX")), \
                patch.object(portable, "popen_detached", side_effect=OSError("stops here")):
            with self.assertRaises(Error) as raised:
                self.turns._start("s1", "x" * 40000)
        self.assertEqual(raised.exception.code, "bridge_unavailable")

    def test_a_late_notice_lets_go_of_the_marker_for_its_runner(self):
        marker = Path(self.turns.state) / "s1.notice"
        seen = {}

        def start(session, text, notice=None):
            seen["notice"], seen["locked"] = notice, _cli_session.locked(marker)
            return {"status": "queued", "merged": True}

        with windows(), patch.object(self.turns, "_start", start):
            receipt = self.turns._late_notice("s1", None)
        self.assertEqual(seen, {"notice": str(marker), "locked": False})
        self.assertTrue(receipt["merged"])

    def test_a_late_notice_that_cannot_start_closes_its_marker_before_removing_it(self):
        marker = Path(self.turns.state) / "s1.notice"
        order = []
        real_close, real_unlink = os.close, os.unlink

        def unlink(path, *args, **kwargs):
            if Path(path) == marker:
                order.append("unlink")
            return real_unlink(path, *args, **kwargs)

        with windows(), patch.object(self.turns, "_check", side_effect=Error("target_busy", "busy")), \
                patch.object(_cli_session.os, "close", lambda fd: (order.append("close"), real_close(fd))), \
                patch.object(_cli_session.os, "unlink", unlink):
            with self.assertRaises(Error):
                self.turns._late_notice("s1", None)
        # Windows removes no open file: the marker is closed first, or it stays behind.
        self.assertEqual((order[-2:], marker.exists()), (["close", "unlink"], False))


class PathTextTests(unittest.TestCase):
    """Paths written in mail and reports, the way Windows spells them."""

    def test_scope_text_finds_drive_and_backslash_paths(self):
        text = 'one: run `cd C:\\w\\a && make`, edit "C:/w/b/has spaces" and see .\\docs\\x; or /posix'
        with patch.object(portable, "WINDOWS", False):
            self.assertEqual(scope.text_signals(text, [])[0], [scope.normalize("/posix")])
        with patch.object(portable, "WINDOWS", True):
            found = scope.text_signals(text, [])[0]
            expected = [scope.normalize(p) for p in ("C:\\w\\a", "C:/w/b/has spaces", ".\\docs\\x", "/posix")]
        self.assertEqual(found, expected)

    def test_report_evidence_takes_drive_paths_and_reads_backslashes_as_slashes(self):
        text = "Wrote C:\\w\\handoffs\\w2.md:12, docs\\notes.md and ~\\x\\y.md; room/alias; C: alone; abc1234"
        with patch.object(portable, "WINDOWS", False):
            self.assertEqual(digest.extract_evidence(text), ([("room/alias", True)], ["abc1234"]))
        with patch.object(portable, "WINDOWS", True):
            self.assertEqual(digest.extract_evidence(text), ([
                ("C:\\w\\handoffs\\w2.md", False), ("docs/notes.md", False), ("~/x/y.md", False),
                ("room/alias", True)], ["abc1234"]))

    def test_a_secretarys_line_names_a_drive_path_report(self):
        for part, posix, nt in (("/r/report.md", True, True), ("~/r.md", True, True), ("C:\\r\\report.md", False, True),
                                ("C:/r/report.md", False, True), ("verified 2 of 3", False, False), ("r.md", False, False)):
            with self.subTest(part=part):
                with patch.object(portable, "WINDOWS", False):
                    self.assertEqual(digest._report_path(part), posix)
                with patch.object(portable, "WINDOWS", True):
                    self.assertEqual(digest._report_path(part), nt)


@posix_only
class ClaudeReaderTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(ROOT / "tests"))
        from test_claude import write_fixture
        self.root = scratch(self)
        self.home = self.root / "claude-home"
        env = patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        self.session = "0b7f3a8e-1c2d-4e5f-8a9b-0c1d2e3f4a5b"
        self.path = write_fixture(self.home / "projects", self.session)
        for patcher in (patch.object(portable, "WINDOWS", True), patch.object(claude, "_uid", return_value=None),
                        patch.object(claude.os, "open", self.no_dir_fd(os.open)),
                        patch.object(_windows, "_API", FakeWin32())):
            patcher.start()
            self.addCleanup(patcher.stop)

    def no_dir_fd(self, real):
        def open_(path, flags, mode=0o777, *, dir_fd=None):
            if dir_fd is not None or flags & getattr(os, "O_DIRECTORY", 0):
                raise AssertionError("Windows has no directory descriptors")
            return real(path, flags, mode)
        return open_

    def test_a_transcript_is_found_by_path(self):
        info, messages = claude.history(self.session)
        self.assertEqual((info["path"], len(messages)), (str(self.path), 3))

    def test_links_are_refused_on_the_way(self):
        other = self.home / "projects" / "-other"
        other.mkdir()
        (other / self.path.name).symlink_to(self.path)
        with self.assertRaises(Error) as raised:
            claude.history(self.session)
        self.assertEqual(raised.exception.code, "invalid_path")
        (other / self.path.name).unlink()
        (self.home / "projects" / "-linked").symlink_to(self.path.parent, target_is_directory=True)
        claude.history(self.session)

    def test_a_file_swapped_while_it_was_opened_is_refused(self):
        real = os.lstat

        def lstat(path, *args, **kwargs):
            info = real(path, *args, **kwargs)
            if str(path).endswith(".jsonl"):
                return os.stat_result((info.st_mode, info.st_ino + 1, *info[2:]))
            return info

        with patch.object(claude.os, "lstat", lstat):
            with self.assertRaises(Error) as raised:
                claude.history(self.session)
        self.assertEqual(raised.exception.code, "invalid_path")

    def test_a_path_given_with_an_extended_length_prefix_is_the_same_path(self):
        cases = [(r"\\?\C:\Users\fixture\.claude\projects\p\s.jsonl", r"C:\Users\fixture\.claude\projects\p\s.jsonl", True),
                 (r"\\?\UNC\server\share\p\s.jsonl", r"\\server\share\p\s.jsonl", True),
                 (r"\\?\unc\server\share\p\s.jsonl", r"\\server\share\p\s.jsonl", True),
                 (r"\\?\unc\server\share\p\s.jsonl", r"\\other\share\p\s.jsonl", False),
                 (r"c:\users\FIXTURE\p\S.jsonl", r"C:\Users\fixture\p\s.jsonl", True),
                 (r"C:\Users\fixture\p\s.jsonl", r"D:\elsewhere\p\s.jsonl", False)]
        for given, opened, same in cases:
            with self.subTest(given=given), patch.object(portable, "os", SimpleNamespace(path=ntpath)), \
                    patch.object(portable, "opened_path", return_value=opened):
                self.assertIs(portable.same_opened_path(3, given), same)

    def test_a_folder_replaced_by_a_link_after_its_check_is_refused(self):
        project = self.path.parent
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / self.path.name).write_bytes(self.path.read_bytes())
        checked = claude._directory_path

        def swap_after_check(name, parent):
            path = checked(name, parent)
            if Path(path) == project:  # checked: now the folder becomes a link to another place
                project.rename(self.root / "moved")
                project.symlink_to(elsewhere, target_is_directory=True)
            return path

        with patch.object(claude, "_directory_path", swap_after_check):
            with self.assertRaises(Error) as raised:
                claude.history(self.session)
        self.assertEqual(raised.exception.code, "invalid_path")

    def test_subagents_are_read_by_path(self):
        folder = self.path.parent / self.session / "subagents"
        folder.mkdir(parents=True)
        (folder / "agent-a1.jsonl").write_text(json.dumps({"type": "user", "message": {"role": "user",
                                                           "content": "look"}}) + "\n")
        (folder / "agent-a1.meta.json").write_text(json.dumps({"agentType": "Explore"}))
        rows, total, _running = subagents._claude(self.session, time.time())
        self.assertEqual((total, rows[0]["id"]), (1, "a1"))


@posix_only
class ManagedCodexTests(unittest.TestCase):
    def test_a_package_junction_an_elevated_process_cannot_follow_has_no_version(self):
        from session_dns.adapters import codex as codex_adapter
        untrusted = OSError(22, "The path cannot be traversed because it contains an untrusted mount point")
        untrusted.winerror = 448
        with tempfile.TemporaryDirectory() as raw, \
                patch.object(codex_adapter.Path, "is_file", side_effect=untrusted), \
                patch.object(codex_adapter, "_version", return_value=None) as version:
            with patch.object(portable, "WINDOWS", True):
                self.assertEqual(codex_adapter._versions(raw, {"PATH": ""}), (None, None, None, False))
            version.assert_not_called()
            with patch.object(portable, "WINDOWS", False), self.assertRaises(OSError):
                codex_adapter._versions(raw, {"PATH": ""})


class RunTextTests(unittest.TestCase):
    """portable.run_text: how a bridge or ssh runs, which on Windows is a job that ends with its caller."""

    # The bytes as they arrive: a Windows Python's own text stdin would turn \r\n into \n.
    CHILD = "import sys; data = sys.stdin.buffer.read().decode(); print(repr(data)); sys.stderr.write('note\\n')"

    def test_windows_runs_the_child_in_a_job_that_ends_with_the_caller_and_lets_it_go_when_done(self):
        api, record, piped = FakeWin32(), [], []
        text_stdin = portable.text_stdin
        with windows(api), patch.object(_windows.subprocess, "Popen", FakePopen(record)), \
                patch.object(portable, "text_stdin", side_effect=lambda process: piped.append(process)
                             or text_stdin(process)):
            done = portable.run_text([sys.executable, "-c", self.CHILD], "a\nb\r\n", timeout=30, hold=7)
        # A POSIX pipe translates nothing; on Windows text_stdin keeps the pipe from adding a CR.
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, repr("a\nb\r\n") + "\n", "note\n"))
        self.assertEqual(len(piped), 1)
        self.assertTrue(record[0]["creationflags"] & _windows.CREATE_NO_WINDOW)
        self.assertNotIn("pass_fds", record[0])
        (job, state), = api.jobs.items()
        self.assertIn(("limit", job, _windows.JOB_OBJECT_LIMIT_BREAKAWAY_OK), api.calls)
        self.assertTrue(state["closed"])
        self.assertNotIn("terminate", [call[0] for call in api.calls])
        created = [call for call in api.calls if call[0] == "limit"]
        self.assertEqual(len(created), 1)  # only the release changed the flags set at creation

    def test_a_job_that_cannot_be_let_go_keeps_the_answer_and_says_so(self):
        api = FakeWin32()
        api.limit_job = lambda job, flags: (_ for _ in ()).throw(PermissionError(errno.EACCES, "denied"))
        with windows(api), patch.object(_windows.subprocess, "Popen", FakePopen([])), \
                patch("sys.stderr", new_callable=io.StringIO) as said:
            done = portable.run_text([sys.executable, "-c", "print('queued')"], None, timeout=30)
        self.assertEqual((done.returncode, done.stdout), (0, "queued\n"))
        self.assertIn("job could not be let go", said.getvalue())
        (job, state), = api.jobs.items()
        self.assertFalse(state["closed"])

    def test_a_warning_that_cannot_be_written_keeps_the_answer(self):
        class Broken(io.StringIO):
            def write(self, text):
                raise BrokenPipeError(errno.EPIPE, "the reader went away")
        api = FakeWin32()
        api.limit_job = lambda job, flags: (_ for _ in ()).throw(PermissionError(errno.EACCES, "denied"))
        with windows(api), patch.object(_windows.subprocess, "Popen", FakePopen([])), \
                patch("sys.stderr", new_callable=Broken):
            done = portable.run_text([sys.executable, "-c", "print('queued')"], None, timeout=30)
        self.assertEqual((done.returncode, done.stdout), (0, "queued\n"))

    def test_the_cleanup_after_a_timeout_is_bounded_when_windows_ends_nothing(self):
        api = FakeWin32()
        api.terminate = lambda job, code: (_ for _ in ()).throw(PermissionError(errno.EACCES, "denied"))
        child = "import time; time.sleep(3)"
        before = set(_PROCESSES)
        with windows(api), patch.object(_windows.subprocess, "Popen", FakePopen([])), \
                patch.object(_windows.subprocess, "run", return_value=SimpleNamespace(returncode=1)) as taskkill, \
                patch.object(portable, "REAP_PATIENCE", 0.2), patch.object(_POPEN, "kill") as kill:
            started = time.monotonic()
            with self.assertRaises(subprocess.TimeoutExpired):
                portable.run_text([sys.executable, "-c", child], None, timeout=0.3)
            spent = time.monotonic() - started
        for handle in set(_PROCESSES) - before:  # nothing above ended it
            ended = _PROCESSES[handle]
            ended.kill()
            ended.wait()
            for stream in (ended.stdin, ended.stdout, ended.stderr):
                if stream is not None:
                    stream.close()
        self.assertLess(spent, 1.5)
        self.assertEqual(taskkill.call_count, 1)  # once, not again on the way out
        self.assertEqual(kill.call_count, 1)
        # Windows' own taskkill, given no more time than the cleanup has.
        program = taskkill.call_args[0][0][0]
        self.assertEqual(program.replace("\\", "/").split("/")[-2:], ["System32", "taskkill.exe"])
        self.assertEqual(taskkill.call_args[1]["timeout"], 0.2)

    def test_a_taskkill_that_does_not_return_does_not_hold_the_cleanup(self):
        def hangs(argv, **options):
            # A taskkill that never returns: given no timeout, it holds the cleanup well past the bound below.
            timeout = options.get("timeout")
            time.sleep(10 if timeout is None else timeout)
            raise subprocess.TimeoutExpired(argv, 10 if timeout is None else timeout)
        api = FakeWin32()
        api.terminate = lambda job, code: (_ for _ in ()).throw(PermissionError(errno.EACCES, "denied"))
        with windows(api), patch.object(_windows.subprocess, "Popen", FakePopen([])), \
                patch.object(_windows.subprocess, "run", side_effect=hangs), \
                patch.object(portable, "REAP_PATIENCE", 0.2), patch.object(_POPEN, "kill", _POPEN.terminate):
            started = time.monotonic()
            with self.assertRaises(subprocess.TimeoutExpired):
                portable.run_text([sys.executable, "-c", "import time; time.sleep(5)"], None, timeout=0.3)
            spent = time.monotonic() - started
        self.assertLess(spent, 1.5)  # the command's 0.3 s, taskkill's 0.2 s, then the process itself

    def test_the_job_is_made_to_end_with_its_holder(self):
        api = FakeWin32()
        with windows(api), patch.object(_windows.subprocess, "Popen", FakePopen([])):
            portable.run_text([sys.executable, "-c", "pass"], None, timeout=30)
        flags_at_creation = _windows.JOB_OBJECT_LIMIT_BREAKAWAY_OK | _windows.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        created = []
        real = api.create_job
        with windows(api), patch.object(_windows.subprocess, "Popen", FakePopen([])), \
                patch.object(api, "create_job", side_effect=lambda flags: created.append(flags) or real(flags)):
            portable.run_text([sys.executable, "-c", "pass"], None, timeout=30)
        self.assertEqual(created, [flags_at_creation])

    def test_a_child_that_outruns_its_time_is_ended_with_its_job(self):
        api = FakeWin32()
        with windows(api), patch.object(_windows.subprocess, "Popen", FakePopen([])):
            with self.assertRaises(subprocess.TimeoutExpired):
                portable.run_text([sys.executable, "-c", "import time; time.sleep(30)"], "", timeout=0.5)
        self.assertIn("terminate", [call[0] for call in api.calls])
        self.assertTrue(all(state["closed"] for state in api.jobs.values()))

    def test_posix_hands_the_lock_to_the_child_as_before(self):
        with patch.object(portable, "WINDOWS", False), patch.object(portable.subprocess, "run") as run:
            portable.run_text(["bridge"], "text", timeout=5, env={"A": "1"}, hold=9)
            portable.run_text(["bridge"], None, timeout=5)
        self.assertEqual(run.call_args_list[0].kwargs, {"input": "text", "capture_output": True,
                                                        "encoding": "utf-8", "pass_fds": (9,), "timeout": 5,
                                                        "check": False, "env": {"A": "1"}})
        self.assertEqual(run.call_args_list[1].kwargs["stdin"], subprocess.DEVNULL)

    def test_bridges_and_ssh_run_through_it(self):
        calls = []

        def fake(arguments, text, **options):
            calls.append((arguments, text, options))
            return subprocess.CompletedProcess(arguments, 0, json.dumps({"status": "ok"}), "")

        machine = {"name": "m", "ssh": "m.example", "command": "session-dns"}
        with patch.object(portable, "run_text", fake):
            remote.run(SimpleNamespace(ssh="/usr/bin/ssh"), machine, ["version"], stdin="a\nb")
            for cls in (codex.CodexAdapter, dsh.DshAdapter):
                adapter = cls.__new__(cls)
                adapter.executable, adapter.socket_path, adapter.codex_home = "/x/bin/bridge", None, None
                adapter._call_bridge(["send", "t", "-"], "one\ntwo", routing_fd=5)
        self.assertEqual((calls[0][0][0], calls[0][1], calls[0][2]["timeout"]), ("/usr/bin/ssh", "a\nb", remote.TIMEOUT))
        for arguments, text, options in calls[1:]:
            self.assertEqual((arguments[:4], text, options["hold"]), (["/x/bin/bridge", "send", "t", "-"], "one\ntwo", 5))
        self.assertEqual(len(calls), 3)

    def test_ssh_that_is_a_batch_file_is_refused(self):
        root = scratch(self)
        ssh = root / "ssh.cmd"
        ssh.write_text("@ssh.exe %*\r\n", encoding="utf-8")
        machine = {"name": "m", "ssh": "m.example", "command": "session-dns"}
        with patch.object(portable, "WINDOWS", True), patch.object(portable.subprocess, "Popen") as popen:
            with self.assertRaises(Error) as raised:
                remote.run(SimpleNamespace(ssh=str(ssh)), machine, ["version"])
        popen.assert_not_called()
        self.assertEqual(raised.exception.code, "machine_unreachable")


class TokenTests(unittest.TestCase):
    def test_windows_uses_no_token_file(self):
        path = scratch(self) / "state" / "mcp-token"
        with patch.object(portable, "WINDOWS", True):
            with self.assertRaises(Error) as raised:
                mcp.read_token(path)
        self.assertEqual((raised.exception.code, path.exists(), path.parent.exists()), ("unsupported", False, False))


@posix_only
class McpTests(unittest.TestCase):
    def runner(self, code, timeout=30):
        return mcp.Runner(command=[sys.executable, "-c", code], call_timeout=timeout)

    def test_a_call_runs_in_a_job_and_the_job_is_closed(self):
        api, record = FakeWin32(), []
        with windows(api), patch.object(_windows.subprocess, "Popen", FakePopen(record)):
            text, failed = self.runner("print('answer')").call("run", {"argv": ["version"]})
        self.assertEqual((text, failed), ("answer", False))
        self.assertTrue(record[0]["creationflags"] & _windows.CREATE_NO_WINDOW)
        self.assertNotIn("start_new_session", record[0])
        (job, state), = api.jobs.items()
        self.assertTrue(state["closed"])
        # Made to end with the server (a host that ends it at once takes the command along), and let go after a
        # call that finished, so what the command started to outlive it goes on.
        self.assertEqual([call for call in api.calls if call[0] in ("limit", "terminate")],
                         [("limit", job, _windows.JOB_OBJECT_LIMIT_BREAKAWAY_OK)])

    def test_the_call_job_ends_with_the_server(self):
        created = []
        api = FakeWin32()
        real = api.create_job
        with windows(api), patch.object(_windows.subprocess, "Popen", FakePopen([])), \
                patch.object(api, "create_job", side_effect=lambda flags: created.append(flags) or real(flags)):
            self.runner("print('answer')").call("run", {"argv": ["version"]})
        self.assertTrue(created[0] & _windows.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)

    def test_a_call_whose_command_cannot_be_held_by_a_job_does_not_run(self):
        for failing in ("create_job", "assign"):
            api, record = FakeWin32(), []
            setattr(api, failing, lambda *args: (_ for _ in ()).throw(PermissionError(errno.EACCES, "denied")))
            with self.subTest(failing=failing), windows(api), \
                    patch.object(_windows.subprocess, "Popen", FakePopen(record)):
                text, failed = self.runner("print('answer')").call("run", {"argv": ["version"]})
                self.assertTrue(failed)
                self.assertTrue(text.startswith("session-dns: not_started:"), text)
                self.assertNotIn("resume", [call[0] for call in api.calls])
                self.assertEqual(len(record), 0 if failing == "create_job" else 1)

    def test_a_job_that_cannot_be_let_go_is_kept_and_said(self):
        api = FakeWin32()
        real = api.limit_job

        def limit(job, flags):
            if flags == _windows.JOB_OBJECT_LIMIT_BREAKAWAY_OK:  # the release: kill-on-close stays set
                raise PermissionError(errno.EACCES, "denied")
            real(job, flags)
        api.limit_job = limit
        with windows(api), patch.object(_windows.subprocess, "Popen", FakePopen([])):
            text, failed = self.runner("print('answer')").call("run", {"argv": ["version"]})
        self.assertFalse(failed)
        answer, warning = text.split("\n")
        self.assertEqual(answer, "answer")
        self.assertIn("job could not be let go", warning)
        (job, state), = api.jobs.items()
        self.assertFalse(state["closed"])  # closing would end what the command started
        self.assertNotIn("terminate", [call[0] for call in api.calls])

    def test_a_call_that_outruns_its_time_ends_its_job(self):
        api = FakeWin32()
        with windows(api), patch.object(_windows.subprocess, "Popen", FakePopen([])), \
                patch.object(mcp.os, "killpg", side_effect=AssertionError("no process groups")):
            text, failed = self.runner("import time; time.sleep(30)", timeout=1.5).call("run", {"argv": ["version"]})
        self.assertTrue(failed)
        self.assertIn("call_timeout", text)
        self.assertIn("terminate", [call[0] for call in api.calls])

    LATE = "import sys, time; time.sleep(1.0); open({marker!r}, 'w').write('ran on')"

    def unstoppable(self):
        """Windows ends nothing on request: the job refuses to end, taskkill fails, the process ignores kill."""
        api = FakeWin32()
        api.terminate = lambda job, code: (_ for _ in ()).throw(PermissionError(errno.EACCES, "denied"))
        return api, [patch.object(_windows.subprocess, "Popen", FakePopen([])),
                     patch.object(_windows.subprocess, "run", return_value=SimpleNamespace(returncode=1)),
                     patch.object(_POPEN, "kill"), patch.object(mcp, "_STOP_PATIENCE", 0.1)]

    def assert_held_to_the_end(self, api, marker):
        (job, state), = api.jobs.items()
        self.assertIn(("closed-killing", job), api.calls)  # kill_on_close was still set when it was closed
        self.assertNotIn(("limit", job, _windows.JOB_OBJECT_LIMIT_BREAKAWAY_OK), api.calls)
        time.sleep(1.5)
        self.assertFalse(marker.exists(), "the command ran on after its call ended")

    def test_a_call_that_outruns_its_time_does_not_let_its_command_go(self):
        marker = scratch(self) / "ran-on"
        api, patches = self.unstoppable()
        with windows(api), patches[0], patches[1], patches[2], patches[3]:
            text, failed = self.runner(self.LATE.format(marker=str(marker)), timeout=0.3).call(
                "run", {"argv": ["version"]})
        self.assertTrue(failed)
        self.assertIn("call_timeout", text)
        self.assert_held_to_the_end(api, marker)

    def test_a_call_whose_pipes_fail_does_not_let_its_command_go(self):
        marker = scratch(self) / "ran-on"
        real, seen = _POPEN.communicate, []

        def communicate(process, *args, **kwargs):
            seen.append(process)
            if len(seen) == 1:
                raise OSError(errno.EPIPE, "the pipe broke")
            return real(process, *args, **kwargs)
        api, patches = self.unstoppable()
        with windows(api), patches[0], patches[1], patches[2], patches[3], \
                patch.object(_POPEN, "communicate", communicate):
            with self.assertRaises(OSError):
                self.runner(self.LATE.format(marker=str(marker))).call("run", {"argv": ["version"]})
        self.assert_held_to_the_end(api, marker)

    def test_a_warning_survives_a_cut_answer(self):
        api = FakeWin32()
        real = api.limit_job

        def limit(job, flags):
            if flags == _windows.JOB_OBJECT_LIMIT_BREAKAWAY_OK:
                raise PermissionError(errno.EACCES, "denied")
            real(job, flags)
        api.limit_job = limit
        with windows(api), patch.object(_windows.subprocess, "Popen", FakePopen([])):
            text, failed = self.runner(f"print('x' * {mcp.MAX_OUTPUT + 10})").call("run", {"argv": ["version"]})
        self.assertFalse(failed)
        self.assertIn("[cut at", text)
        self.assertIn("job could not be let go", text.splitlines()[-1])

    def test_a_signal_ends_the_job_of_the_call_in_flight(self):
        killed = []
        process = SimpleNamespace(pid=1, job=SimpleNamespace(kill=lambda p: killed.append(p)))
        with patch.object(mcp.os, "kill", side_effect=AssertionError("no signals")):
            mcp._end(process)
        self.assertEqual(killed, [process])


class ServiceTests(unittest.TestCase):
    def test_a_detached_worker_is_started_and_not_waited_for(self):
        root = scratch(self)
        stdin = io.BytesIO()
        stdin.close = lambda: None
        runner = SimpleNamespace(stdin=stdin, communicate=lambda *a, **k: self.fail("not waited for"))
        with patch.object(portable, "WINDOWS", True), \
                patch.object(portable, "popen_detached", return_value=runner) as start:
            result = service.Service._detach(None, "pass", {"job": 1}, root / "logs" / "w.log", "the waker")
        self.assertEqual(result, {"status": "started"})
        self.assertEqual(json.loads(stdin.getvalue()), {"job": 1})
        self.assertEqual(start.call_args.args[0][:3], [sys.executable, "-X", "utf8"])

    def test_a_windows_worker_does_not_fork(self):
        with patch.object(portable, "WINDOWS", True), \
                patch.object(service.os, "fork", side_effect=AssertionError("no fork"), create=True), \
                patch.object(service.os, "dup2") as dup2:
            service._detached()
        self.assertEqual(dup2.call_args.args[1], 0)


def load_release():
    spec = importlib.util.spec_from_file_location("release_under_test", ROOT / "scripts" / "release.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ReleaseTests(unittest.TestCase):
    def test_windows_installs_are_serialized_by_a_lock_file(self):
        release = load_release()
        releases = scratch(self) / "releases"
        releases.mkdir()
        attempts = []

        def locking(fd, mode, size):
            attempts.append((mode, size))
            if len(attempts) == 1:
                raise PermissionError(errno.EACCES, "locked")

        fake = SimpleNamespace(LK_NBLCK=2, locking=locking)
        with patch.object(release, "WINDOWS", True), patch.dict(sys.modules, {"msvcrt": fake}), \
                patch.object(release.time, "sleep"):
            with release.releases_lock(releases, True):
                pass
        self.assertEqual(attempts, [(2, 1), (2, 1)])
        self.assertEqual((list(releases.iterdir()), (releases.parent / ".releases.lock").is_file()), ([], True))

    def test_an_interpreter_that_cannot_start_keeps_its_posix_error(self):
        release = load_release()
        missing = scratch(self) / "no-python"
        with patch.object(release, "WINDOWS", False):
            with self.assertRaises(FileNotFoundError):
                release.smoke_test(scratch(self), missing)
        with patch.object(release, "WINDOWS", True):
            with self.assertRaisesRegex(release.ReleaseError, "interpreter must run Python 3.9"):
                release.smoke_test(scratch(self), missing)

    def test_windows_checks_contents_but_not_modes(self):
        release = load_release()
        root = scratch(self)
        files = {"bin/tool": release.ReleaseFile(b"#!x\n", release.EXECUTABLE_MODE)}
        release.write_release(root, files)
        (root / "bin" / "tool").chmod(0o600)
        if POSIX:  # Windows keeps no such mode to differ.
            with self.assertRaises(release.ReleaseError):
                release.verify_contents(root, files)
        with patch.object(release, "WINDOWS", True):
            release.verify_contents(root, files)
            (root / "bin" / "tool").write_bytes(b"changed")
            with self.assertRaises(release.ReleaseError):
                release.verify_contents(root, files)


@unittest.skipUnless(os.name == "nt", "Win32 itself")
class WindowsOnlyTests(unittest.TestCase):
    """The real Win32 calls, on Windows."""

    def test_programs_named_without_a_folder_are_not_run_from_the_current_directory(self):
        """Windows searches the current directory before PATH (shutil.which and CreateProcess alike). Look-alikes
        of claude, ssh, codex and git put in the folder session-dns runs in are neither chosen nor run, even with
        NoDefaultCurrentDirectoryInExePath unset."""
        from session_dns import config, worktrees
        here = scratch(self)
        stand_in = Path(os.environ.get("SystemRoot") or "C:\\Windows") / "System32" / "whoami.exe"
        for name in ("claude.exe", "ssh.exe", "codex.exe", "git.exe"):
            shutil.copy(stand_in, here / name)
        previous = os.getcwd()
        os.chdir(here)
        self.addCleanup(os.chdir, previous)

        def in_here(found):
            return bool(found) and os.path.normcase(os.path.dirname(os.path.abspath(found))) == os.path.normcase(str(here))

        with patch.dict(os.environ):
            os.environ.pop("NoDefaultCurrentDirectoryInExePath", None)
            settings = config.Config.from_env(db=str(here / "registry.sqlite3"))
            self.assertFalse(in_here(settings.claude), settings.claude)
            self.assertFalse(in_here(settings.ssh), settings.ssh)
            try:
                status, out, _err = worktrees._git(["--version"], here)
            except Error as exc:
                self.assertEqual(exc.code, "worktree_failed")  # no git on PATH: not the one here either
            else:
                self.assertTrue(out.startswith("git version"), out)
            for name in ("claude", "ssh", "codex", "git"):
                self.assertFalse(in_here(portable.which(name)), name)

    def test_a_daemon_started_as_codex_starts_it_outlives_a_call_that_timed_out(self):
        """codex app-server daemon start launches the daemon with CREATE_BREAKAWAY_FROM_JOB and never retries
        inside the job (codex-rs/app-server-daemon/src/backend/pid_start.rs). The job a timed-out bridge call is
        ended with lets such a process go; one started without breakaway ends with the call."""
        here = scratch(self)
        survived = {}
        for breakaway in (True, False):
            pid_file = here / f"daemon-{breakaway}.pid"
            flags = 0x08000000 | 0x00000008 | (0x01000000 if breakaway else 0)  # NO_WINDOW, DETACHED[, BREAKAWAY]
            # The pid appears whole or not at all; a daemon ended before it wrote one did not survive.
            daemon = (f"import os, time; p = {str(pid_file)!r}; open(p + '.part', 'w').write(str(os.getpid())); "
                      f"os.replace(p + '.part', p); time.sleep(60)")
            launcher = (f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {daemon!r}], "
                        f"creationflags={flags}, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, "
                        f"stderr=subprocess.DEVNULL); time.sleep(60)")
            with self.assertRaises(subprocess.TimeoutExpired):
                portable.run_text([sys.executable, "-c", launcher], None, timeout=5)
            deadline = time.monotonic() + 5
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.1)
            if not pid_file.exists():
                survived[breakaway] = False
                continue
            pid = int(pid_file.read_text())
            time.sleep(1)
            survived[breakaway] = portable.alive(pid)
            if survived[breakaway]:
                subprocess.run([_windows.taskkill(), "/PID", str(pid), "/F"], capture_output=True, check=False)
        self.assertEqual(survived, {True: True, False: False})

    def test_children_of_session_dns_do_not_search_the_current_directory_either(self):
        env = {key: value for key, value in os.environ.items()
               if key.lower() != "nodefaultcurrentdirectoryinexepath"}
        done = subprocess.run([sys.executable, "-I", "-c", "import os, sys; sys.path.insert(0, sys.argv[1]); "
                               "from session_dns import portable; "
                               "print(os.environ.get('NoDefaultCurrentDirectoryInExePath'))", str(ROOT / "src")],
                              env=env, capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(done.stdout.strip(), "1", done.stderr)

    def test_lockfileex_contention_between_two_handles(self):
        path = scratch(self) / "lock"
        first = os.open(path, os.O_CREAT | os.O_RDWR)
        second = os.open(path, os.O_RDWR)
        try:
            _windows.flock(first, _windows.LOCK_EX | _windows.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                _windows.flock(second, _windows.LOCK_SH | _windows.LOCK_NB)
            _windows.flock(first, _windows.LOCK_UN)
            _windows.flock(second, _windows.LOCK_SH | _windows.LOCK_NB)
            _windows.flock(first, _windows.LOCK_SH | _windows.LOCK_NB)
        finally:
            os.close(first)
            os.close(second)

    def test_alive(self):
        self.assertTrue(_windows.alive(os.getpid()))
        done = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True,
                              text=True, check=True)
        self.assertFalse(_windows.alive(int(done.stdout)))

    def test_a_job_ends_a_process_tree(self):
        job = _windows.Job()
        try:
            process = job.start([sys.executable, "-c", "import subprocess, sys, time; subprocess.Popen([sys.executable, "
                                 "'-c', 'import time; time.sleep(60)']); time.sleep(60)"])
            deadline = time.monotonic() + 10
            while job.active() < 2 and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertEqual(job.active(), 2)
            job.kill(process)
            process.wait(10)
            deadline = time.monotonic() + 10
            while job.active() and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertEqual(job.active(), 0)
        finally:
            job.close()

    def test_a_detached_child_outlives_its_job(self):
        job = _windows.Job()
        marker = scratch(self) / "pid"
        try:
            process = job.start([sys.executable, "-c", (
                "import subprocess, sys; sys.path.insert(0, sys.argv[1]); from session_dns import _windows; "
                "child = _windows.popen_detached([sys.executable, '-c', 'import time; time.sleep(20)']); "
                "open(sys.argv[2], 'w').write(str(child.pid))"), str(ROOT / "src"), str(marker)])
            process.wait(20)
            job.kill(process)
            time.sleep(0.5)
            pid = int(marker.read_text())
            self.assertTrue(_windows.alive(pid))
            subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, check=False)
        finally:
            job.close()

    def test_a_bridge_ends_with_its_caller(self):
        """The routing lock dies with its holder, so what delivers under it must too (see portable.run_text)."""
        pids = scratch(self) / "pids"
        child = ("import os, subprocess, sys, time; grandchild = subprocess.Popen([sys.executable, '-c', "
                 "'import time; time.sleep(60)']); open(sys.argv[1], 'w').write(f'{os.getpid()} {grandchild.pid}'); "
                 "time.sleep(60)")
        caller = subprocess.Popen([sys.executable, "-c", (
            "import sys; sys.path.insert(0, sys.argv[1]); from session_dns import portable; "
            "portable.run_text([sys.executable, '-c', sys.argv[2], sys.argv[3]], 'x', timeout=120)"),
            str(ROOT / "src"), child, str(pids)])
        started = []
        deadline = time.monotonic() + 30
        while len(started) < 2 and time.monotonic() < deadline:
            time.sleep(0.1)
            started = pids.read_text().split() if pids.exists() else []
        self.assertEqual(len(started), 2)
        caller.kill()
        caller.wait(10)
        deadline = time.monotonic() + 10
        while any(_windows.alive(int(pid)) for pid in started) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertEqual([_windows.alive(int(pid)) for pid in started], [False, False])

    def test_what_a_bridge_starts_to_outlive_it_goes_on(self):
        """An App Server daemon a bridge starts is not ended with the bridge's job once the bridge is done."""
        child = ("import subprocess, sys; daemon = subprocess.Popen([sys.executable, '-c', 'import time; "
                 "time.sleep(30)'], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
                 "print(daemon.pid)")
        done = portable.run_text([sys.executable, "-c", child], None, timeout=60)
        pid = int(done.stdout)
        try:
            time.sleep(0.5)
            self.assertTrue(_windows.alive(pid))
        finally:
            subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, check=False)

    def test_text_reaches_a_child_with_its_line_ends(self):
        text = "a\nb\r\n台\n"
        done = portable.run_text([sys.executable, "-c", "import sys; print(sys.stdin.buffer.read().hex())"], text,
                                 timeout=60)
        self.assertEqual((done.returncode, bytes.fromhex(done.stdout.strip())), (0, text.encode("utf-8")))

    def test_the_final_path_of_a_file_resolves_a_junction(self):
        import _winapi
        root = scratch(self)
        (root / "target").mkdir()
        (root / "target" / "f").write_text("x")
        _winapi.CreateJunction(str(root / "target"), str(root / "link"))
        fd = os.open(root / "link" / "f", os.O_RDONLY)
        try:
            self.assertEqual(os.path.normcase(_windows.final_path(fd)), os.path.normcase(str(root / "target" / "f")))
        finally:
            os.close(fd)

    def test_unix_socket_refused_where_nothing_listens(self):
        with self.assertRaises(OSError):
            _windows.connect_unix(str(scratch(self) / "nothing.sock"))

    def test_unix_socket_round_trip(self):
        """What the Codex probe and RPC client do: connect, send, read the answer, time out on silence."""
        import ctypes
        ws2 = ctypes.WinDLL("ws2_32", use_last_error=True)
        ws2.socket.restype = ws2.accept.restype = ctypes.c_size_t
        ws2.socket.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int]
        ws2.bind.argtypes = [ctypes.c_size_t, ctypes.c_void_p, ctypes.c_int]
        ws2.listen.argtypes = [ctypes.c_size_t, ctypes.c_int]
        ws2.accept.argtypes = [ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p]
        ws2.recv.argtypes = ws2.send.argtypes = [ctypes.c_size_t, ctypes.c_char_p, ctypes.c_int, ctypes.c_int]
        ws2.closesocket.argtypes = [ctypes.c_size_t]
        path = scratch(self) / "listener.sock"
        socket.socket(socket.AF_INET).close()
        listener = ws2.socket(_windows.AF_UNIX, socket.SOCK_STREAM, 0)
        self.addCleanup(ws2.closesocket, listener)
        from session_dns import _win32
        address = _win32._SockaddrUn(_windows.AF_UNIX, os.fsencode(str(path)))
        self.assertEqual(ws2.bind(listener, ctypes.byref(address), ctypes.sizeof(address)), 0, ctypes.get_last_error())
        self.assertEqual(ws2.listen(listener, 1), 0, ctypes.get_last_error())
        heard = []

        def serve():
            peer = ws2.accept(listener, None, None)
            buffer = ctypes.create_string_buffer(64)
            count = ws2.recv(peer, buffer, 64, 0)
            heard.append(buffer.raw[:count])
            ws2.send(peer, b"pong\n", 5, 0)
            time.sleep(1.5)  # then silence, so the client's timeout shows
            ws2.closesocket(peer)

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        connection = portable.connect_unix(path, timeout=0.5)
        with connection:
            connection.sendall(b"ping\n")
            self.assertEqual(connection.recv(64), b"pong\n")
            with self.assertRaises(socket.timeout):
                connection.recv(64)
        thread.join(5)
        self.assertEqual(heard, [b"ping\n"])


if __name__ == "__main__":
    unittest.main()
