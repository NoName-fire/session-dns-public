"""Run one queued turn of an agy conversation. AgyAdapter.send starts this file as a detached script."""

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


def main(executable, state, conversation):
    text = sys.stdin.buffer.read().decode("utf-8")
    state = Path(state)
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
    log = os.open(state / f"{conversation}.log", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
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
