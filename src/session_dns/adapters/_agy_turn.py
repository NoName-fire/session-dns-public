"""Run one queued turn of an agy conversation. AgyAdapter.send starts this file as a detached script.

In notice mode (AgyAdapter.send_notice) the runner holds a pending marker, and once it owns the turn lock it
asks session-dns whether a notice is still due: a notice for mail read meanwhile starts no turn.
"""

import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys


def arguments(prompt, model=None, effort=None, conversation=None):
    args = ["--conversation", conversation] if conversation else []
    if model:
        args += ["--model", model]
    if effort:
        args += ["--effort", effort]
    # agy mis-parses a separate -p value after other options; -p=<text> is one element.
    return [*args, "--output-format", "json", f"-p={prompt}"]


# How long the runner waits for session-dns to say whether a notice is due.
CALLBACK_TIMEOUT = 30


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


def drop_marker(state, conversation, held):
    """Remove the pending marker (only the file this runner holds) and release it. held lists its descriptor,
    emptied here, so that a second call never closes a descriptor reused since."""
    if not held:
        return
    descriptor = held.pop()
    try:
        path = Path(state) / f"{conversation}.notice"
        if os.stat(path).st_ino == os.fstat(descriptor).st_ino:
            os.unlink(path)
    except OSError:
        pass
    finally:
        try:
            os.close(descriptor)
        except OSError:
            pass


def main(executable, state, conversation, notice_fd=None, callback=None):
    text = sys.stdin.buffer.read().decode("utf-8")
    state = Path(state)
    marker = [int(notice_fd)] if notice_fd is not None else []
    try:
        return run(executable, state, conversation, text, marker, callback)
    finally:
        drop_marker(state, conversation, marker)


def run(executable, state, conversation, text, marker, callback):
    lock = os.open(state / f"{conversation}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        report = "running"
    except OSError:
        report = "waiting"
    print(report, flush=True)
    # The sender waits for this process; the turn continues in a child that
    # shares the lock's open file description.
    if os.fork():
        os._exit(0)
    devnull = os.open(os.devnull, os.O_RDWR)
    os.dup2(devnull, 0)
    os.dup2(devnull, 1)
    if report == "waiting":
        fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        recorded = json.loads((state / f"{conversation}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        recorded = {}
    note = None
    if marker:
        # Mail sent from here on gets a notice of its own, so the marker goes before the look.
        drop_marker(state, conversation, marker)
        text, note = due(callback, text) if callback else (text, None)
    log = os.open(state / f"{conversation}.log", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    if note:
        os.write(log, f"{note}\n".encode("utf-8"))
    if text is None:
        return 0
    argv = [executable, *arguments(text, recorded.get("model"), recorded.get("effort"), conversation)]
    try:
        # agy inherits the lock, so the conversation stays busy until every process of the turn exits.
        return subprocess.run(argv, cwd=recorded.get("cwd") or os.getcwd(), stdin=devnull, stdout=log,
                              stderr=log, pass_fds=(lock,)).returncode
    except OSError as exc:
        os.write(log, f"Could not run agy: {exc}\n".encode("utf-8"))
        return 127


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
