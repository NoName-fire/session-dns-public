"""Run session-dns on another machine through the system ssh.

Users, keys, ProxyJump chains and shared connections come from the user's ssh configuration, which
session-dns never writes. ssh never prompts: BatchMode makes a missing key or host key a failure.
"""

import json
import shlex
import subprocess

from .models import Error

CONNECT_TIMEOUT = 15
# Seconds for one remote call, connection included.
TIMEOUT = 90
# ssh exits with 255 when it fails itself, before or without running the remote command.
SSH_FAILURE = 255


class Reply:
    """Outcome of one remote call. code is None when the call timed out."""

    def __init__(self, code, stdout, stderr):
        self.code = code
        self.stdout = stdout
        self.stderr = stderr

    @property
    def document(self):
        try:
            return json.loads(self.stdout) if self.stdout and self.stdout.strip() else None
        except ValueError:
            return None

    @property
    def error(self):
        """The remote session-dns JSON error ({"code", "message", "details"}), if any."""
        document = self.document
        if isinstance(document, dict) and isinstance(document.get("error"), dict):
            return document["error"]
        return None


def command_line(machine, args):
    """The remote shell command: the machine's command followed by quoted arguments."""
    return " ".join([machine["command"], *(shlex.quote(str(arg)) for arg in args)])


def run(config, machine, args, stdin=None, timeout=None):
    """Run session-dns ARGS on machine. Raises machine_unreachable when ssh could not run the command."""
    executable = config.ssh
    if not executable:
        raise Error("machine_unreachable", "No ssh executable was found. Install OpenSSH or set SESSION_DNS_SSH.",
                    machine=machine["name"], written=False)
    argv = [executable, "-o", "BatchMode=yes", "-o", f"ConnectTimeout={CONNECT_TIMEOUT}", machine["ssh"], "--",
            command_line(machine, args)]
    try:
        done = subprocess.run(argv, input=stdin if stdin is not None else "", capture_output=True,
                              encoding="utf-8", timeout=timeout or TIMEOUT, check=False)
    except subprocess.TimeoutExpired:
        return Reply(None, "", "")
    except OSError as exc:
        raise Error("machine_unreachable", f"Could not run ssh: {exc}", machine=machine["name"],
                    written=False) from exc
    if done.returncode == SSH_FAILURE:
        # ssh's own message, verbatim.
        raise Error("machine_unreachable", done.stderr.strip() or "ssh failed.", machine=machine["name"],
                    written=False)
    return Reply(done.returncode, done.stdout, done.stderr)


def json_call(config, machine, args, stdin=None, timeout=None):
    """Run a remote command that answers JSON. Returns the document; raises an Error otherwise."""
    # --json follows the command word, so it stays an option when the arguments end with "-- REF QUERY".
    reply = run(config, machine, [*args[:1], "--json", *args[1:]], stdin=stdin, timeout=timeout)
    if reply.code is None:
        raise Error("remote_timeout", f"{machine['name']} did not answer in time.", machine=machine["name"],
                    written=None)
    if reply.error:
        error = reply.error
        raise Error(error.get("code", "remote_error"), f"{machine['name']}: {error.get('message', '')}".strip(),
                    machine=machine["name"], remote=error.get("details"), written=None)
    if reply.code != 0 or not isinstance(reply.document, dict):
        detail = (reply.stderr or reply.stdout).strip()
        raise Error("remote_command_failed",
                    f"{machine['name']}: session-dns exited with {reply.code}." + (f" {detail}" if detail else ""),
                    machine=machine["name"], written=None)
    return reply.document
