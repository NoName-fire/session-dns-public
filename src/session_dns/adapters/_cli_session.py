"""What agy and Claude Code share: a CLI that runs one turn per process. Each delivery starts a detached runner
(_cli_turn.py) that queues the turn behind the running one with a per-session flock, so sends run in order and
the lock says whether a turn runs. Turn locks, logs, spawn records and notice markers live beside the registry
in a directory named after the harness."""

import json
import os
from pathlib import Path
import subprocess
import uuid

from .. import portable
from ..models import Error
from . import _cli_turn
from .base import HarnessAdapter, child_environment


REPORT_TIMEOUT = 5
# Sent when a late notice's runner cannot ask session-dns what is due and was given no text.
LATE_TEXT = "[session-dns] New message(s) may be waiting. Run `session-dns check` to read and handle them."
# What the runner executes to ask for the notice due now; the registry is named in its environment.
_NOTICE_BOOTSTRAP = ("import sys; sys.path.insert(0, sys.argv[1]); "
                     "from session_dns.cli import main; sys.exit(main(['late-notice', sys.argv[2]]))")


def locked(path):
    """Whether some process holds a flock on path now."""
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError:
        return False
    try:
        portable.flock(descriptor, portable.LOCK_SH | portable.LOCK_NB)
        return False
    except OSError:
        return True
    finally:
        os.close(descriptor)


def result(text):
    """The JSON object a CLI printed as its result: the whole output, else its last JSON line."""
    for candidate in (text, *reversed(text.strip().splitlines())):
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return {}


class DetachedTurns(HarnessAdapter):
    """Queue turns of one harness's sessions through detached runners. A subclass says how one turn is run
    (_turn), and may give the turn its own environment (_environment) and keep the lock to the runner."""

    # Shown in errors: "the <label> turn runner".
    label = ""
    # Whether the turn's processes inherit the turn lock (see _cli_turn.run).
    share_lock = True

    def __init__(self, config, executable):
        self.executable = executable
        self.state = Path(config.db).parent / self.harness
        self.registry = (config.db, getattr(config, "host", None))
        # What a late notice's runner runs to ask session-dns for the notice due now. Replaceable in tests.
        self.notice_command = None

    def _turn(self, session, record):
        """The argv of one turn of session; the prompt is appended to its last element."""
        raise NotImplementedError

    def _environment(self):
        """The environment of the runner and the turn: this process's, without the caller's session."""
        return child_environment()

    def _turn_environment(self, record):
        """The environment of one turn of a session, given what spawn recorded about it."""
        return self._environment()

    def _check(self, session):
        """Raise when session cannot take a turn now."""
        self._executable()

    def running(self, session):
        """Whether a session-dns turn runs or waits for the lock in session."""
        return locked(self.state / f"{session}.lock")

    def _record(self, session):
        """What spawn recorded about session (cwd, model, effort), or None when it did not create it."""
        try:
            return json.loads((self.state / f"{session}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def _write_record(self, session, record):
        descriptor = os.open(self._states() / f"{session}.json", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with open(descriptor, "w", encoding="utf-8") as file:
            json.dump(record, file)

    def _late_notice(self, session, text):
        """send_notice for a validated session ID. The runner holds the marker's lock while the notice is
        pending, so a runner that died leaves none."""
        receipt = {"status": "queued", "threadId": session, "late": True}
        marker = self._states() / f"{session}.notice"
        if locked(marker):
            return {**receipt, "merged": True}
        held = os.open(marker, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            portable.flock(held, portable.LOCK_EX | portable.LOCK_NB)
        except OSError:
            # Another delivery just started one.
            os.close(held)
            return {**receipt, "merged": True}
        try:
            self._check(session)
            if portable.WINDOWS:
                # The runner locks the marker itself (Windows cannot hand it the lock), so it is let go first.
                # A delivery in between starts a runner of its own, and the later of the two reports merged.
                os.close(held)
                held = None
                queued = self._start(session, text or LATE_TEXT, notice=str(marker))
            else:
                queued = self._start(session, text or LATE_TEXT, notice=held)
        except BaseException:
            if held is not None and portable.WINDOWS:
                os.close(held)  # Windows removes no file that is open.
                held = None
            try:
                os.unlink(marker)
            except OSError:
                pass
            raise
        finally:
            if held is not None:
                os.close(held)
        return {**receipt, "merged": True} if queued.get("merged") else receipt

    def _callback(self, session):
        """The command the runner runs to ask for the notice due now, as JSON."""
        argv = self.notice_command or [*portable.python(), "-I", "-B", "-c", _NOTICE_BOOTSTRAP,
                                       str(Path(__file__).resolve().parents[2]), f"{self.harness}:{session}"]
        return json.dumps({"argv": list(argv), "env": {
            key: value for key, value in (("SESSION_DNS_DB", self.registry[0]),
                                          ("SESSION_DNS_HOST", self.registry[1])) if value}})

    def _start(self, session, text, notice=None):
        record = self._record(session) or {}
        try:
            turn = portable.argv(self._turn(session, record))
        except OSError as exc:
            raise Error("bridge_unavailable", f"Could not run the {self.label} CLI: {exc}") from exc
        if portable.WINDOWS and not portable.fits_command_line(turn, text):
            # The prompt goes on the CLI's command line: refused here, before anything is queued.
            raise Error("unsupported_send", f"This message is too long to start a {self.label} turn on Windows, "
                        "whose command line holds about 32000 characters. Send it with --form wake (the session "
                        "reads it at its next session-dns check), or put the details in a file and send its path.")
        job = {"argv": turn, "cwd": record.get("cwd") or os.getcwd(), "text": text, "share_lock": self.share_lock}
        # In notice mode the runner inherits the pending marker's lock and asks session-dns for the notice
        # due when it owns the turn lock.
        extra = [str(notice), self._callback(session)] if notice is not None else []
        # The turn outlives this command, so its runner is detached and does not
        # inherit the routing lock. It reports once it holds or awaits the turn lock.
        try:
            runner = portable.popen_detached(
                [*portable.python(), "-I", "-B", str(Path(_cli_turn.__file__).resolve()), str(self._states()),
                 session, *extra],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                **(portable.inherit(notice) if isinstance(notice, int) else {}), env=self._turn_environment(record),
            )
        except OSError as exc:
            raise Error("bridge_unavailable", f"Could not start the {self.label} turn runner.") from exc
        report = b""
        try:
            runner.stdin.write(json.dumps(job).encode("utf-8"))
            runner.stdin.close()
            report = portable.readline(runner.stdout, REPORT_TIMEOUT).strip()
        except OSError:
            pass
        finally:
            if not portable.WINDOWS:
                runner.stdout.close()
            # On Windows a read may still wait in its thread; the pipe closes with the runner's end.
        if report not in (b"running", b"waiting", _cli_turn.MERGED.encode()):
            timed_out = runner.poll() is None
            runner.kill()
            runner.wait()
            if timed_out:
                raise Error("bridge_timeout", f"The {self.label} turn runner did not report in time.", unconfirmed=True)
            raise Error("bridge_unavailable", f"The {self.label} turn runner exited before queuing the turn.")
        if not portable.WINDOWS:
            # The runner exits once its child has the turn. On Windows the runner is the worker.
            try:
                runner.wait(timeout=REPORT_TIMEOUT)
            except subprocess.TimeoutExpired:
                pass
        return {"status": "queued", "threadId": session, "queue_id": str(uuid.uuid4()),
                "clientUserMessageId": str(uuid.uuid4()), **({"merged": True} if report == b"merged" else {})}

    def _executable(self):
        if not self.executable:
            raise Error("bridge_unavailable", f"{self.harness} executable is unavailable.")
        return self.executable

    def _states(self):
        self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        return self.state

    def _run_once(self, argv, cwd, timeout, what, env=None):
        """Run one CLI call to the end (spawn's first turn), in the turns' environment unless env is given.
        Raises bridge_unavailable when it cannot start; subprocess.TimeoutExpired is the caller's to report."""
        try:
            return subprocess.run(portable.argv(argv), cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
                                  encoding="utf-8", timeout=timeout, check=False,
                                  env=self._environment() if env is None else env)
        except (OSError, ValueError) as exc:
            raise Error("bridge_unavailable", f"Could not execute {what}.") from exc
