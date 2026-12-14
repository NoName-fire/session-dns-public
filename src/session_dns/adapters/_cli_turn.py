"""Run one queued turn of a session whose harness CLI runs one turn per process (agy, Claude Code).

DetachedTurns._start (in _cli_session.py) starts this file as a detached script with the state directory and
the session ID as arguments, and writes one JSON job to its stdin: {"argv": the turn's command, whose last
element the prompt is appended to, "cwd": where it runs, "text": the prompt, "share_lock": whether the turn's
processes inherit the turn lock}.

In notice mode (send_notice) the runner holds a pending marker, and once it owns the turn lock it asks
session-dns whether a notice is still due: a notice for mail read meanwhile starts no turn.
"""

import json
import os
from pathlib import Path
import subprocess
import sys

try:
    import fcntl
except ImportError:  # Windows: see _windows()
    fcntl = None

WINDOWS = os.name == "nt"


# How long the runner waits for session-dns to say whether a notice is due.
CALLBACK_TIMEOUT = 30
# What the runner prints when, on Windows, another runner already holds the pending notice.
MERGED = "merged"


def _windows():
    """session_dns._windows. This file runs as a script under -I, so the package's folder is added first."""
    root = str(Path(__file__).resolve().parents[2])
    if root not in sys.path:
        sys.path.insert(0, root)
    from session_dns import _windows as module
    return module


def lock(descriptor, wait=True):
    """An exclusive lock on the file behind descriptor; without wait, OSError when another process holds one."""
    if WINDOWS:
        module = _windows()
        module.flock(descriptor, module.LOCK_EX | (0 if wait else module.LOCK_NB))
    else:
        fcntl.flock(descriptor, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))


def due(callback, given):
    """(text, note): the notice to send now, or None when none is due. callback is a JSON object with the
    command to run ("argv") and extra environment ("env"); it prints one JSON line {"notice": text or null}.
    Any failure sends the text the runner was given: a notice is better late than lost."""
    try:
        spec = json.loads(callback)
        done = subprocess.run(spec["argv"], stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8",
                              env={**os.environ, **(spec.get("env") or {})}, timeout=CALLBACK_TIMEOUT, check=False)
        if done.returncode == 0:
            for line in reversed(done.stdout.strip().splitlines()):
                try:
                    value = json.loads(line)
                except ValueError:
                    continue
                if isinstance(value, dict) and "notice" in value:
                    notice = value["notice"]
                    if notice is None:
                        return None, "No notice was due; no turn was started."
                    if isinstance(notice, str) and notice.strip():
                        return notice, None
                break
        note = f"The notice callback failed (exit {done.returncode}); sending the notice as given."
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        note = f"The notice callback failed ({exc.__class__.__name__}); sending the notice as given."
    return given, note


def drop_marker(state, session, held):
    """Remove the pending marker (only the file this runner holds) and release it. held lists its descriptor,
    emptied here, so that a second call never closes a descriptor reused since."""
    if not held:
        return
    descriptor = held.pop()
    path = Path(state) / f"{session}.notice"
    try:
        ours = os.stat(path).st_ino == os.fstat(descriptor).st_ino
    except OSError:
        ours = False
    if ours and not WINDOWS:
        try:
            os.unlink(path)
        except OSError:
            pass
    try:
        os.close(descriptor)
    except OSError:
        pass
    if ours and WINDOWS:
        # Windows removes no file that is open: closed first, and left when another runner opened it meanwhile.
        try:
            os.unlink(path)
        except OSError:
            pass


def main(state, session, notice=None, callback=None):
    """notice: on POSIX the descriptor of the pending marker, whose lock this runner inherits; on Windows,
    which cannot hand a lock to a child, the marker's path, locked here."""
    job = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    state = Path(state)
    marker = []
    if notice is not None and WINDOWS:
        held = os.open(notice, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            lock(held, wait=False)
        except OSError:
            # Another runner holds the pending notice and has not yet looked for what is due: this one is merged.
            os.close(held)
            print(MERGED, flush=True)
            return 0
        marker = [held]
    elif notice is not None:
        marker = [int(notice)]
    try:
        return run(state, session, job, marker, callback)
    finally:
        drop_marker(state, session, marker)


def run(state, session, job, marker, callback):
    held = os.open(state / f"{session}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        lock(held, wait=False)
        report = "running"
    except OSError:
        report = "waiting"
    print(report, flush=True)
    # The sender waits for this process; the turn continues in a child that
    # shares the lock's open file description. On Windows the sender started
    # this runner detached and stops reading after the report, so it goes on.
    if not WINDOWS and os.fork():
        os._exit(0)
    devnull = os.open(os.devnull, os.O_RDWR)
    os.dup2(devnull, 0)
    os.dup2(devnull, 1)
    if report == "waiting":
        lock(held)
    text, note = job["text"], None
    if marker:
        # Mail sent from here on gets a notice of its own, so the marker goes before the look.
        drop_marker(state, session, marker)
        text, note = due(callback, text) if callback else (text, None)
    log = os.open(state / f"{session}.log", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    if note:
        os.write(log, f"{note}\n".encode("utf-8"))
    if text is None:
        return 0
    argv = list(job["argv"])
    argv[-1] += text
    options = {"cwd": job.get("cwd") or os.getcwd(), "stdin": devnull, "stdout": log, "stderr": log}
    try:
        if WINDOWS:
            return _run_windows(argv, options, job.get("share_lock"))
        # With share_lock the turn's processes inherit the lock, so the session stays busy until every one of
        # them exits; otherwise this runner alone holds it until the CLI exits.
        return subprocess.run(argv, **options, pass_fds=(held,) if job.get("share_lock") else ()).returncode
    except OSError as exc:
        os.write(log, f"Could not run {Path(argv[0]).name}: {exc}\n".encode("utf-8"))
        return 127


def _run_windows(argv, options, share_lock):
    """With share_lock the turn runs in a job object and the runner keeps the lock until every process of the
    job has exited: what a POSIX turn gets by inheriting the lock. A process that breaks away from the job
    does not keep the session busy, as a POSIX process that closes the inherited descriptor does not."""
    if not share_lock:
        return subprocess.run(argv, **options).returncode
    job = _windows().Job()
    try:
        code = job.start(argv, **options).wait()
        job.wait_empty()
        return code
    finally:
        job.close()


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
