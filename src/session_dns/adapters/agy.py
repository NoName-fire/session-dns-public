import fcntl
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import select
import subprocess
import sys
from typing import Optional
from urllib.parse import urlsplit
import uuid

from ..models import Error
from . import _agy_turn
from .base import HarnessAdapter


CONVERSATION_PATH = "/product.v1.ConversationService/GetConversation"
MAX_RESPONSE = 1024 * 1024
SOURCE = "agy.ConversationService/GetConversation"
CLI_SOURCE = "session-dns.agy-cli"
# Relative to the user's home directory: where the agy CLI records conversations,
# and the lock an agy process holds while it has a conversation open.
CONVERSATIONS = ".gemini/antigravity-cli/conversations"
PRESENCE = ".gemini/antigravity-cli/presence"
SPAWN_TIMEOUT = 180
REPORT_TIMEOUT = 5
# Sent when a late notice's runner cannot ask session-dns what is due and was given no text.
_LATE_TEXT = "[session-dns] New message(s) may be waiting. Run `session-dns check` to read and handle them."
# What the runner executes to ask for the notice due now; the registry is named in its environment.
_NOTICE_BOOTSTRAP = ("import sys; sys.path.insert(0, sys.argv[1]); "
                     "from session_dns.cli import main; sys.exit(main(['late-notice', sys.argv[2]]))")
_CONVERSATION_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)


def _conversation_id(value):
    return value.lower() if isinstance(value, str) and _CONVERSATION_ID.fullmatch(value) else None


def _result(text):
    for candidate in (text, *reversed(text.strip().splitlines())):
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return {}


def _locked(path):
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except OSError:
        return True
    finally:
        os.close(descriptor)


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


class AgyAdapter(HarnessAdapter):
    """Create and continue conversations with the agy CLI. Inside agy, probe its language server."""

    harness = "agy"
    supports_probe = True
    supports_send = True
    supports_spawn = True
    supports_late_notice = True

    def __init__(self, config):
        self.address = config.agy_address
        self.token = config.agy_token
        self.executable = getattr(config, "agy", None)
        # Turn locks, logs and spawn records live beside the registry.
        self.state = Path(config.db).parent / "agy"
        self.registry = (config.db, getattr(config, "host", None))
        # What a late notice's runner runs to ask session-dns for the notice due now. Replaceable in tests.
        self.notice_command = None

    def probe(self, native_id: str) -> dict:
        def status(state, reason):
            return {"state": state, "source": CLI_SOURCE, "reason": reason}

        conversation = _conversation_id(native_id)
        if not conversation:
            return status("unknown", "A full agy conversation UUID is required.")
        if _locked(self.state / f"{conversation}.lock"):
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
        try:
            done = subprocess.run(
                [executable, *_agy_turn.arguments(prompt, model, effort)], cwd=cwd,
                stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", timeout=SPAWN_TIMEOUT, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise Error("bridge_timeout", "agy did not finish creating the conversation.", unconfirmed=True) from exc
        except (OSError, ValueError) as exc:
            raise Error("bridge_unavailable", "Could not execute agy.") from exc
        result = _result(done.stdout)
        conversation = _conversation_id(result.get("conversation_id"))
        if done.returncode or result.get("status") != "SUCCESS" or not conversation:
            message = (result.get("error") or (done.stderr or "").strip()[-300:]
                       or f"agy exited with status {done.returncode}.")
            details = {"receipt": {"threadId": conversation}} if conversation else {}
            raise Error("bridge_failed", str(message), **details)
        # Later turns run with the directory, model and effort the conversation was created with.
        descriptor = os.open(self._states() / f"{conversation}.json", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with open(descriptor, "w", encoding="utf-8") as record:
            json.dump({"cwd": cwd, "model": model, "effort": effort}, record)
        return {"status": "created", "threadId": conversation, **({"model": model} if model else {})}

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
        receipt = {"status": "queued", "threadId": conversation, "late": True}
        marker = self._states() / f"{conversation}.notice"
        # The runner holds the marker's lock while the notice is pending, so a runner that died leaves none.
        if _locked(marker):
            return {**receipt, "merged": True}
        held = os.open(marker, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            # Another delivery just started one.
            os.close(held)
            return {**receipt, "merged": True}
        try:
            self._check(conversation)
            self._start(conversation, text or _LATE_TEXT, notice=held)
        except BaseException:
            try:
                os.unlink(marker)
            except OSError:
                pass
            raise
        finally:
            os.close(held)
        return receipt

    def _callback(self, conversation):
        """The command the runner runs to ask for the notice due now, as JSON."""
        argv = self.notice_command or [sys.executable, "-I", "-B", "-c", _NOTICE_BOOTSTRAP,
                                       str(Path(__file__).resolve().parents[2]), f"agy:{conversation}"]
        return json.dumps({"argv": list(argv), "env": {
            key: value for key, value in (("SESSION_DNS_DB", self.registry[0]),
                                          ("SESSION_DNS_HOST", self.registry[1])) if value}})

    def _check(self, conversation):
        self._executable()
        if not self._known(conversation):
            raise Error("bridge_failed", f'conversation "{conversation}" not found.')
        # An agy process flocks presence/<id>.lock while it has the conversation
        # open. Our own running turn holds our lock first, so later sends queue.
        if (not _locked(self.state / f"{conversation}.lock")
                and _locked(Path.home() / PRESENCE / f"{conversation}.lock")):
            raise Error("target_busy", "The agy conversation is open in another agy process.")

    def _start(self, conversation, text, notice=None):
        executable = self._executable()
        # In notice mode the runner inherits the pending marker's lock and asks session-dns for the notice
        # due when it owns the turn lock.
        extra = [str(notice), self._callback(conversation)] if notice is not None else []
        # The turn outlives this command, so its runner is detached and does not
        # inherit the routing lock. It reports once it holds or awaits the turn lock.
        try:
            runner = subprocess.Popen(
                [sys.executable, "-I", "-B", str(Path(_agy_turn.__file__).resolve()), executable,
                 str(self._states()), conversation, *extra],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True,
                pass_fds=(notice,) if notice is not None else (),
            )
        except OSError as exc:
            raise Error("bridge_unavailable", "Could not start the agy turn runner.") from exc
        report = b""
        try:
            runner.stdin.write(text.encode("utf-8"))
            runner.stdin.close()
            if select.select([runner.stdout], [], [], REPORT_TIMEOUT)[0]:
                report = runner.stdout.readline().strip()
        except OSError:
            pass
        finally:
            runner.stdout.close()
        if report not in (b"running", b"waiting"):
            timed_out = runner.poll() is None
            runner.kill()
            runner.wait()
            if timed_out:
                raise Error("bridge_timeout", "The agy turn runner did not report in time.", unconfirmed=True)
            raise Error("bridge_unavailable", "The agy turn runner exited before queuing the turn.")
        try:
            runner.wait(timeout=REPORT_TIMEOUT)
        except subprocess.TimeoutExpired:
            pass
        return {"status": "queued", "threadId": conversation, "queue_id": str(uuid.uuid4()),
                "clientUserMessageId": str(uuid.uuid4())}

    def _executable(self):
        if not self.executable:
            raise Error("bridge_unavailable", "agy executable is unavailable.")
        return self.executable

    def _states(self):
        self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        return self.state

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
