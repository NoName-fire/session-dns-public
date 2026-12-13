import json
import subprocess
from typing import Optional

from ..identity import native
from ..models import Error
from .base import HarnessAdapter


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
                timeout=_PROBE_TIMEOUT + 2, check=False,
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
                                    timeout=timeout + 2, check=False)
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
                timeout=_BRIDGE_TIMEOUT + 5, check=False,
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
            raise Error(
                "bridge_failed", normalized_err["error"], receipt=normalized_err,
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
