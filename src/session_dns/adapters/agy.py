import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Optional
from urllib.parse import urlsplit

from ..models import Error
from ._cli_session import DetachedTurns, locked as _locked, result as _result
from .base import child_environment


CONVERSATION_PATH = "/product.v1.ConversationService/GetConversation"
MAX_RESPONSE = 1024 * 1024
SOURCE = "agy.ConversationService/GetConversation"
CLI_SOURCE = "session-dns.agy-cli"
# Relative to the user's home directory: where the agy CLI records conversations,
# and the lock an agy process holds while it has a conversation open.
CONVERSATIONS = ".gemini/antigravity-cli/conversations"
PRESENCE = ".gemini/antigravity-cli/presence"
SPAWN_TIMEOUT = 180
_CONVERSATION_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
# Inside an ssh login agy on a desktop machine looks for its sign-in in a file store and fails; without these
# variables it uses the desktop's own. A server needs them, so they are dropped only after such a failure.
SSH_VARIABLES = ("SSH_CLIENT", "SSH_CONNECTION")
_AUTHENTICATION = re.compile(r"authenticat", re.IGNORECASE)


def _conversation_id(value):
    return value.lower() if isinstance(value, str) and _CONVERSATION_ID.fullmatch(value) else None


def arguments(prompt, model=None, effort=None, conversation=None):
    args = ["--conversation", conversation] if conversation else []
    if model:
        args += ["--model", model]
    if effort:
        args += ["--effort", effort]
    # agy mis-parses a separate -p value after other options; -p=<text> is one element.
    return [*args, "--output-format", "json", f"-p={prompt}"]


def _loopback_addresses(address):
    # ANTIGRAVITY_LS_ADDRESS is documented as host:port without a scheme.
    url = urlsplit("//" + address)
    if (
        not url.hostname or not url.port or url.username is not None
        or url.password is not None or url.path or url.query or url.fragment
    ):
        raise ValueError("Invalid AGY language-server address.")
    if url.hostname == "localhost":
        return ("127.0.0.1", "::1"), url.port
    host = ipaddress.ip_address(url.hostname)
    if not host.is_loopback:
        raise ValueError("AGY language-server address must use loopback.")
    return (str(host),), url.port


def _without_ssh(env):
    return {key: value for key, value in env.items() if key not in SSH_VARIABLES}


def _one_line(text):
    return " ".join(str(text).split())[:200]


class AgyAdapter(DetachedTurns):
    """Create and continue conversations with the agy CLI. Inside agy, probe its language server."""

    harness = "agy"
    label = "agy"
    supports_probe = True
    supports_send = True
    supports_spawn = True
    supports_late_notice = True

    def __init__(self, config):
        super().__init__(config, getattr(config, "agy", None))
        self.address = config.agy_address
        self.token = config.agy_token

    def probe(self, native_id: str) -> dict:
        def status(state, reason):
            return {"state": state, "source": CLI_SOURCE, "reason": reason}

        conversation = _conversation_id(native_id)
        if not conversation:
            return status("unknown", "A full agy conversation UUID is required.")
        if self.running(conversation):
            return status("live:running", "A session-dns turn is running in this conversation.")
        if self.address and self.token:
            return self._probe_server(conversation)
        if self._known(conversation):
            return status("live:idle", "No session-dns turn is running in this conversation.")
        return status("offline", "agy has no record of this conversation.")

    def spawn(
        self, cwd: str, model: Optional[str] = None, effort: Optional[str] = None, *, name: Optional[str] = None
    ) -> dict:
        executable = self._executable()
        named = f' as "{name}"' if name else ""
        prompt = (f"This session was created by session-dns{named}. "
                  "Its task arrives in the next message; reply READY only.")
        argv = [executable, *arguments(prompt, model, effort)]
        done, result, conversation, message = self._create(argv, cwd)
        warnings, without_ssh = [], False
        if message is not None and _AUTHENTICATION.search(message) and any(v in os.environ for v in SSH_VARIABLES):
            # Once, and only for this failure: an ssh login on a desktop machine hides the desktop's sign-in.
            without_ssh = True
            warnings.append(f"agy failed to authenticate ({_one_line(message)}) with {' and '.join(SSH_VARIABLES)} "
                            "set, as in an ssh login; it was run again without them, and so are this "
                            "conversation's later turns.")
            done, result, conversation, message = self._create(argv, cwd, env=_without_ssh(child_environment()))
        if message is not None:
            details = {"receipt": {"threadId": conversation}} if conversation else {}
            if warnings:
                message += " (also after a retry without the ssh variables)"
                details["warnings"] = warnings
            raise Error("bridge_failed", message, **details)
        # Later turns run with the directory, model and effort the conversation was created with.
        record = {"cwd": cwd, "model": model, "effort": effort}
        if without_ssh:
            record["without_ssh"] = True
        self._write_record(conversation, record)
        return {"status": "created", "threadId": conversation, **({"model": model} if model else {}),
                **({"warnings": warnings} if warnings else {})}

    def _create(self, argv, cwd, env=None):
        """Run the creating turn: (process, its JSON result, conversation ID or None, failure message or None)."""
        try:
            done = self._run_once(argv, cwd, SPAWN_TIMEOUT, "agy", env=env)
        except subprocess.TimeoutExpired as exc:
            raise Error("bridge_timeout", "agy did not finish creating the conversation.", unconfirmed=True) from exc
        result = _result(done.stdout)
        conversation = _conversation_id(result.get("conversation_id"))
        message = None
        if done.returncode or result.get("status") != "SUCCESS" or not conversation:
            message = str(result.get("error") or (done.stderr or "").strip()[-300:]
                          or f"agy exited with status {done.returncode}.")
        return done, result, conversation, message

    def _turn_environment(self, record):
        return _without_ssh(child_environment()) if record.get("without_ssh") else self._environment()

    def send(self, native_id: str, text: str, *, routing_fd: Optional[int] = None) -> dict:
        conversation = _conversation_id(native_id)
        if not conversation:
            raise Error("invalid_ref", "Queued delivery requires a full agy conversation UUID.")
        if not text.strip():
            raise Error("invalid_argument", "Queued delivery requires a nonempty prompt.")
        self._check(conversation)
        return self._start(conversation, text)

    def send_notice(self, native_id: str, *, text: Optional[str] = None, routing_fd: Optional[int] = None) -> dict:
        """Queue a notice the runner confirms when the turn can start: it asks session-dns for the notice
        due then and starts no turn when the mail was read meanwhile. text is what it sends if that fails."""
        conversation = _conversation_id(native_id)
        if not conversation:
            raise Error("invalid_ref", "Queued delivery requires a full agy conversation UUID.")
        return self._late_notice(conversation, text)

    def _turn(self, conversation, record):
        return [self._executable(), *arguments("", record.get("model"), record.get("effort"), conversation)]

    def _check(self, conversation):
        self._executable()
        if not self._known(conversation):
            raise Error("bridge_failed", f'conversation "{conversation}" not found.')
        # An agy process flocks presence/<id>.lock while it has the conversation
        # open. Our own running turn holds our lock first, so later sends queue.
        if not self.running(conversation) and _locked(Path.home() / PRESENCE / f"{conversation}.lock"):
            raise Error("target_busy", "The agy conversation is open in another agy process.")

    def _known(self, conversation):
        return ((self.state / f"{conversation}.json").is_file()
                or (Path.home() / CONVERSATIONS / f"{conversation}.db").is_file())

    def _probe_server(self, native_id):
        def status(state, reason):
            return {"state": state, "source": SOURCE, "reason": reason}

        if not (self.address and self.token):
            return status("unknown", "AGY language-server address or CSRF token is missing.")
        try:
            hosts, port = _loopback_addresses(self.address)
        except ValueError:
            return status("unknown", "AGY language-server address must be a loopback host:port.")
        result = None
        response_status = None
        last_error = None
        for host in hosts:
            try:
                # HTTPConnection uses the selected address directly, with no proxies or redirects.
                connection = http.client.HTTPConnection(host, port, timeout=3)
                try:
                    connection.request("POST", CONVERSATION_PATH, json.dumps({"conversationId": native_id}), {
                        "Content-Type": "application/json",
                        "Connect-Protocol-Version": "1",
                        "x-antigravity-csrf-token": self.token,
                    })
                    response = connection.getresponse()
                    response_status = response.status
                    if response_status not in (200, 404):
                        return status("unknown", f"AGY language server returned HTTP {response_status}.")
                    body = response.read(MAX_RESPONSE + 1)
                    if len(body) > MAX_RESPONSE:
                        return status("unknown", "AGY language-server response exceeds the size limit.")
                    result = json.loads(body)
                    last_error = None
                    break
                finally:
                    connection.close()
            except OSError as exc:
                last_error = exc
                continue
            except (http.client.HTTPException, ValueError):
                return status("unknown", "Could not read a valid AGY language-server response.")
        if last_error is not None:
            return status("unknown", "Could not read a valid AGY language-server response.")
        if response_status == 404:
            if isinstance(result, dict) and result.get("code") == "not_found":
                return status("offline", "AGY language server could not find the conversation.")
            return status("unknown", "AGY language server returned HTTP 404.")

        if not isinstance(result, dict) or result.get("id") != native_id:
            return status("unknown", "AGY language server returned a different or missing conversation.")
        state = result.get("state")
        run_state = state.get("runState") if isinstance(state, dict) else None
        if run_state == "RUN_STATE_IDLE":
            return status("live:idle", "AGY conversation is running no turn.")
        if run_state == "RUN_STATE_RUNNING":
            return status("live:running", "AGY conversation is running a turn.")
        if run_state == "RUN_STATE_CANCELLING":
            return status("live:running", "AGY conversation is cancelling a turn.")
        return status("unknown", "AGY language server returned an unknown run state.")
