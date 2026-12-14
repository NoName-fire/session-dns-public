import json
import subprocess
from typing import Optional

from ..identity import native
from ..models import Error
from .base import HarnessAdapter, child_environment


_BRIDGE_TIMEOUT = 15
_PROBE_TIMEOUT = 3
_SOURCE = "dsh.bridge"


def _session_id(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return native(value if value.startswith("dsh:") else f"dsh:{value}").native_id
    except Error:
        return None


def _has_id(value):
    return isinstance(value, str) and bool(value.strip())


def _receipt_from(text):
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


class DshAdapter(HarnessAdapter):
    harness = "dsh"
    supports_probe = True
    supports_send = True
    supports_spawn = True
    supports_turn_status = True
    # Needs a bridge plugin with the queue actions and a session with a live agent; otherwise queued() is None.
    supports_queue_edit = True

    def __init__(self, config):
        self.executable = getattr(config, "dsh_bridge", None)
        self.socket_path = getattr(config, "dsh_socket", None)

    def probe(self, native_id: str) -> dict:
        sid = _session_id(native_id)
        if not sid:
            return {"state": "unknown", "source": _SOURCE, "reason": "A valid DSH session ID is required."}
        if not self.executable:
            return {"state": "unknown", "source": _SOURCE, "reason": "dsh-bridge executable is unavailable."}
        argv = [self.executable, "status", sid, "--json", "--timeout", str(_PROBE_TIMEOUT)]
        if self.socket_path:
            argv.extend(("--socket", self.socket_path))
        try:
            result = subprocess.run(
                argv, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8",
                timeout=_PROBE_TIMEOUT + 2, check=False, env=child_environment(),
            )
        except subprocess.TimeoutExpired:
            return {"state": "unknown", "source": _SOURCE, "reason": "dsh-bridge status probe timed out."}
        except (OSError, ValueError, UnicodeDecodeError):
            return {"state": "unknown", "source": _SOURCE, "reason": "Could not reach the DSH bridge socket."}
        if result.returncode:
            receipt = _receipt_from(result.stderr) or _receipt_from(result.stdout)
            reason = receipt.get("error") if isinstance(receipt, dict) and _has_id(receipt.get("error")) else None
            return {"state": "unknown", "source": _SOURCE, "reason": reason or "DSH host bridge is unreachable."}
        receipt = _receipt_from(result.stdout)
        state = receipt.get("state") if isinstance(receipt, dict) else None
        if _session_id(receipt.get("sessionId") if isinstance(receipt, dict) else None) != sid or state not in (
            "live:running", "live:idle", "offline",
        ):
            return {"state": "unknown", "source": _SOURCE, "reason": "dsh-bridge returned an invalid status payload."}
        reason = receipt.get("reason") if _has_id(receipt.get("reason")) else f"DSH host reports {state}."
        return {"state": state, "source": _SOURCE, "reason": reason}

    def turn_status(self, native_id: str, client_id: str, since=None, timeout=_PROBE_TIMEOUT):
        """How the turn that took a delivered message in ended: {"turn_id", "status"}, or None.

        status is completed, inProgress, or the kind the host gave the turn's end (aborted, error, ...). None
        when the host cannot say: the session is not loaded there, the message is not among its events, or
        its plugin is older than this question.
        """
        sid = _session_id(native_id)
        if not sid or not self.executable or not _has_id(client_id):
            return None
        argv = [self.executable, "turn", sid, client_id, "--json", "--timeout", str(timeout)]
        if self.socket_path:
            argv.extend(("--socket", self.socket_path))
        try:
            result = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8",
                                    timeout=timeout + 2, check=False, env=child_environment())
        except (subprocess.TimeoutExpired, OSError, ValueError, UnicodeDecodeError):
            return None
        receipt = _receipt_from(result.stdout) if not result.returncode else None
        if not isinstance(receipt, dict) or _session_id(receipt.get("sessionId")) != sid \
                or receipt.get("requestId") != client_id:
            return None
        status = receipt.get("status")
        if not _has_id(status) or status in ("absent", "unknown"):
            return None
        turn = receipt.get("turn")
        if turn is None:
            return None  # Taken in but no turn yet: the transcript and the live state say more.
        return {"turn_id": str(turn), "status": "inProgress" if status == "running" else status}

    def queued(self, native_id: str):
        """Queued, not yet started entries session-dns sent, as [{"queue_id", "client_user_message_id", "text"}]
        in queue order; both IDs are the request ID the prompt was sent with. None when the queue cannot be
        read: an older plugin without the action, an offline host, or a session whose host reports no queue.
        Never raises."""
        sid = _session_id(native_id)
        if not sid or not self.executable:
            return None
        try:
            receipt = self._call_bridge(["queue", sid])
            entries = receipt.get("queue")
            if (receipt.get("ok") is not True or _session_id(receipt.get("sessionId")) != sid
                    or receipt.get("known") is not True or not isinstance(entries, list)):
                return None
            found = []
            for entry in entries:
                if (not isinstance(entry, dict) or not _has_id(entry.get("requestId"))
                        or not isinstance(entry.get("text"), str)):
                    return None
                found.append({"queue_id": entry["requestId"], "client_user_message_id": entry["requestId"],
                              "text": entry["text"]})
            return found
        except Exception:  # noqa: BLE001 - reading the queue never fails the delivery around it.
            return None

    def queue_update(self, native_id: str, queue_id: str, text: str) -> bool:
        """Rewrite a queued entry. False when it is gone (started or removed), not ours, or the call failed."""
        return self._edit_queue("queue-update", "updated", native_id, queue_id, text)

    def queue_delete(self, native_id: str, queue_id: str) -> bool:
        """Remove a queued entry. False when it was already gone or the call failed."""
        return self._edit_queue("queue-delete", "deleted", native_id, queue_id)

    def _edit_queue(self, action, key, native_id, queue_id, text=None):
        sid = _session_id(native_id)
        if not sid or not self.executable or not _has_id(queue_id) or (text is not None and not text.strip()):
            return False
        try:
            args = [action, sid, queue_id] + (["-"] if text is not None else [])
            receipt = self._call_bridge(args, text)
            return (receipt.get("ok") is True and receipt.get(key) is True
                    and _session_id(receipt.get("sessionId")) == sid and receipt.get("requestId") == queue_id)
        except Exception:  # noqa: BLE001
            return False

    def spawn(
        self, cwd: str, model: Optional[str] = None, effort: Optional[str] = None, *, name: Optional[str] = None
    ) -> dict:
        args = ["new", "--cwd", cwd]
        if model is not None:
            args.append(f"--model={model}")
        if effort is not None:
            args.append(f"--effort={effort}")
        if name is not None:
            args.append(f"--title={name}")
        receipt = self._call_bridge(args)
        sid = _session_id(receipt.get("sessionId"))
        if receipt.get("status") != "created" or not sid:
            raise self._invalid_receipt("new", receipt)
        return {**receipt, "sessionId": sid, "threadId": sid}

    def send(self, native_id: str, text: str, *, routing_fd: Optional[int] = None) -> dict:
        sid = _session_id(native_id)
        if not sid:
            raise Error("invalid_ref", "Queued delivery requires a valid DSH session ID.")
        if not text.strip():
            raise Error("invalid_argument", "Queued delivery requires a nonempty prompt.")
        receipt = self._call_bridge(["send", sid, "-"], text, routing_fd=routing_fd)
        status = receipt.get("status")
        request_id = receipt.get("requestId")
        if (
            _session_id(receipt.get("sessionId")) != sid
            or status not in ("queued", "completed")
            or not _has_id(request_id)
            or (status == "completed" and receipt.get("turn") is None)
        ):
            raise self._invalid_receipt("send", receipt)
        normalized = {
            **receipt,
            "sessionId": sid,
            "queue_id": request_id,
            "clientUserMessageId": request_id,
        }
        if receipt.get("turn") is not None:
            normalized["turnId"] = str(receipt["turn"])
        return normalized

    def _call_bridge(self, args, text=None, routing_fd=None):
        if not self.executable:
            raise Error("bridge_unavailable", "dsh-bridge executable is unavailable.")
        argv = [self.executable, *args, "--json", "--no-wait", "--timeout", str(_BRIDGE_TIMEOUT)]
        if self.socket_path:
            argv.extend(("--socket", self.socket_path))
        stdin_options = {"input": text} if text is not None else {"stdin": subprocess.DEVNULL}
        try:
            result = subprocess.run(
                argv, **stdin_options, capture_output=True, encoding="utf-8",
                pass_fds=() if routing_fd is None else (routing_fd,),
                timeout=_BRIDGE_TIMEOUT + 5, check=False, env=child_environment(),
            )
        except subprocess.TimeoutExpired as exc:
            raise Error("bridge_timeout", f"dsh-bridge {args[0]} timed out.", unconfirmed=True) from exc
        except UnicodeDecodeError as exc:
            raise self._invalid_receipt(args[0], None) from exc
        except (OSError, ValueError) as exc:
            raise Error("bridge_unavailable", f"Could not execute dsh-bridge {args[0]}.") from exc

        if result.returncode:
            receipt = _receipt_from(result.stderr)
            if receipt is None:
                receipt = _receipt_from(result.stdout)
            stderr_excerpt = (result.stderr or "").strip()[:300]
            if receipt is None and not (result.stdout or "").strip() and result.returncode in (126, 127):
                details = {"exit_code": result.returncode}
                if stderr_excerpt:
                    details["stderr"] = stderr_excerpt
                raise Error(
                    "bridge_unavailable",
                    f"dsh-bridge {args[0]} failed to launch (exit {result.returncode}).",
                    unconfirmed=False,
                    **details,
                )
            if (
                receipt is None
                or receipt.get("status") not in ("error", "timed_out", "failed", "interrupted", "cancelled", "aborted")
                or not _has_id(receipt.get("error"))
                or (args[0] == "send" and "sessionId" in receipt and _session_id(receipt["sessionId"]) != args[1])
            ):
                raise self._invalid_receipt(args[0], receipt, stderr_excerpt)
            normalized_err = dict(receipt)
            if _has_id(normalized_err.get("requestId")) and "clientUserMessageId" not in normalized_err:
                normalized_err["clientUserMessageId"] = normalized_err["requestId"]
            err_sid = _session_id(normalized_err.get("sessionId"))
            if err_sid and "threadId" not in normalized_err:
                normalized_err["threadId"] = err_sid
            unconfirmed = (
                bool(normalized_err.get("unconfirmed"))
                or result.returncode < 0
                or (
                    normalized_err.get("status") in ("timed_out", "aborted", "interrupted", "cancelled")
                    and not _has_id(normalized_err.get("remoteCode"))
                )
            )
            message = str(normalized_err["error"])
            if not unconfirmed and any(code in message for code in ("ENOENT", "ECONNREFUSED")):
                # No bridge socket: the plugin is not loaded. Say what to do, not only what the socket said.
                raise Error(
                    "bridge_unavailable",
                    "The DSH host or its session-dns bridge plugin is not running. Start DSH Desktop or Web with "
                    f"the plugin enabled, then retry. ({message})", receipt=normalized_err, unconfirmed=False,
                )
            raise Error(
                "bridge_failed", message, receipt=normalized_err,
                unconfirmed=unconfirmed,
            )
        receipt = _receipt_from(result.stdout)
        if receipt is None or "error" in receipt or receipt.get("unconfirmed"):
            raise self._invalid_receipt(args[0], receipt, (result.stderr or "").strip()[:300])
        return receipt

    @staticmethod
    def _invalid_receipt(action, receipt, stderr_excerpt=""):
        details = {"receipt": receipt, "unconfirmed": True}
        if stderr_excerpt:
            details["stderr"] = stderr_excerpt
        return Error(
            "bridge_invalid_receipt", f"dsh-bridge {action} did not return a valid confirmation.",
            **details,
        )


class KimiAdapter(HarnessAdapter):
    harness = "kimi"
