import json
import re
import subprocess
from typing import Optional

from ..models import Error
from ._codex_rpc import AppServerRpc, ProtocolError, RpcError
from .base import HarnessAdapter


_THREAD_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
_BRIDGE_TIMEOUT = 15
_SOURCE = "codex.app-server"
_LEGACY_NAME_ERRORS = (
    "Unknown option '--name'",
    "Unknown option '--name'.",
    "Unknown option '--name'. To specify a positional argument starting with a '-', "
    "place it at the end of the command after '--', as in '-- \"--name\"'",
)


def _thread_id(value):
    return value.lower() if isinstance(value, str) and _THREAD_ID.fullmatch(value) else None


def _has_id(value):
    return isinstance(value, str) and bool(value.strip())


def _receipt_from(text):
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _probe_thread(rpc, thread_id):
    cursor = None
    cursors = set()
    while True:
        page = rpc.request("thread/loaded/list", {
            **({"cursor": cursor} if cursor is not None else {}), "limit": 100,
        })
        identifiers = page.get("data") if isinstance(page, dict) else None
        if not isinstance(identifiers, list) or any(not isinstance(item, str) for item in identifiers):
            raise ProtocolError("App Server returned an invalid loaded-thread page.")
        if thread_id in identifiers:
            loaded = True
            break
        cursor = page.get("nextCursor")
        if cursor is None:
            loaded = False
            break
        if not isinstance(cursor, str) or not cursor or cursor in cursors:
            raise ProtocolError("App Server returned an invalid loaded-thread cursor.")
        cursors.add(cursor)

    try:
        result = rpc.request("thread/read", {"threadId": thread_id, "includeTurns": False})
    except (RpcError, OSError):
        if loaded:
            return "live:loaded", "App Server lists the thread as loaded but could not read its status."
        raise
    thread = result.get("thread") if isinstance(result, dict) else None
    if not isinstance(thread, dict) or thread.get("id") != thread_id:
        raise ProtocolError("App Server returned a different or missing thread.")
    status = thread.get("status")
    kind = status.get("type") if isinstance(status, dict) else None
    if kind == "active":
        flags = status.get("activeFlags")
        if flags == []:
            return "live:running", "App Server reports an active turn."
        return "live:loaded", "App Server reports an active thread with a pending or unknown step."
    if kind == "idle":
        return "live:idle", "App Server reports an idle thread."
    if kind == "notLoaded":
        return "offline", "App Server knows the thread and reports it is not loaded."
    if loaded:
        return "live:loaded", "App Server lists the thread as loaded."
    return "unknown", "App Server did not report a recognized thread status."


class CodexAdapter(HarnessAdapter):
    harness = "codex"
    supports_probe = True
    supports_send = True
    supports_spawn = True

    def __init__(self, config):
        self.executable = config.codex_bridge
        self.socket_path = config.socket_path

    def probe(self, native_id: str) -> dict:
        thread_id = _thread_id(native_id)
        if not thread_id:
            state, reason = "unknown", "A full Codex thread UUID is required."
        elif not self.socket_path:
            state, reason = "unknown", "The Codex App Server Unix socket is not configured."
        else:
            try:
                with AppServerRpc(self.socket_path) as rpc:
                    state, reason = _probe_thread(rpc, thread_id)
            except ProtocolError as exc:
                state, reason = "unknown", str(exc)
            except RpcError as exc:
                suffix = f": {exc.message}" if exc.message else ""
                state, reason = "unknown", f"App Server rejected a read-only probe (RPC {exc.code}{suffix})."
            except (OSError, ValueError):
                state, reason = "unknown", "Could not reach the Codex App Server Unix socket."
        return {"state": state, "source": _SOURCE, "reason": reason}

    def spawn(
        self, cwd: str, model: Optional[str] = None, effort: Optional[str] = None, *, name: Optional[str] = None
    ) -> dict:
        args = ["new", "--cwd", cwd]
        if model is not None:
            args.append(f"--model={model}")
        if effort is not None:
            args.append(f"--effort={effort}")
        if name is None:
            receipt = self._call_bridge(args)
        else:
            name_args = [f"--name={name}"] if name.startswith("-") else ["--name", name]
            receipt = self._call_bridge([*args, *name_args], legacy_new_args=args)
        if receipt.get("status") != "created" or not _thread_id(receipt.get("threadId")):
            raise self._invalid_receipt("new", receipt)
        return receipt

    def send(self, native_id: str, text: str, *, routing_fd: Optional[int] = None) -> dict:
        thread_id = _thread_id(native_id)
        if not thread_id:
            raise Error("invalid_ref", "Queued delivery requires a full Codex thread UUID.")
        if not text.strip():
            raise Error("invalid_argument", "Queued delivery requires a nonempty prompt.")
        receipt = self._call_bridge(["send", thread_id, "-"], text, routing_fd=routing_fd)
        status = receipt.get("status")
        if (
            _thread_id(receipt.get("threadId")) != thread_id
            or status not in ("queued", "completed")
            or not _has_id(receipt.get("queue_id"))
            or not _has_id(receipt.get("clientUserMessageId"))
            or (status == "completed" and not _has_id(receipt.get("turnId")))
        ):
            raise self._invalid_receipt("send", receipt)
        return receipt

    def _call_bridge(self, args, text=None, routing_fd=None, *, legacy_new_args=None):
        if not self.executable:
            raise Error("bridge_unavailable", "codex-bridge executable is unavailable.")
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
            raise Error("bridge_timeout", f"codex-bridge {args[0]} timed out.", unconfirmed=True) from exc
        except UnicodeDecodeError as exc:
            raise self._invalid_receipt(args[0], None) from exc
        except (OSError, ValueError) as exc:
            raise Error("bridge_unavailable", f"Could not execute codex-bridge {args[0]}.") from exc

        if result.returncode:
            receipt = _receipt_from(result.stderr)
            # The legacy CLI rejects --name during argument parsing, before creating a thread.
            if (
                legacy_new_args is not None and result.returncode == 1 and not result.stdout.strip()
                and receipt is not None and receipt.keys() == {"status", "error"}
                and receipt["status"] == "error" and receipt["error"] in _LEGACY_NAME_ERRORS
            ):
                return self._call_bridge(legacy_new_args)
            if receipt is None:
                receipt = _receipt_from(result.stdout)
            stderr_excerpt = (result.stderr or "").strip()[:300]
            if receipt is None and not (result.stdout or "").strip() and result.returncode in (126, 127):
                details = {"exit_code": result.returncode}
                if stderr_excerpt:
                    details["stderr"] = stderr_excerpt
                raise Error(
                    "bridge_unavailable",
                    f"codex-bridge {args[0]} failed to launch (exit {result.returncode}).",
                    unconfirmed=False,
                    **details,
                )
            if (
                receipt is None
                or receipt.get("status") not in ("error", "timed_out", "failed", "interrupted")
                or not _has_id(receipt.get("error"))
                or (args[0] == "send" and "threadId" in receipt and _thread_id(receipt["threadId"]) != args[1])
            ):
                raise self._invalid_receipt(args[0], receipt, stderr_excerpt)
            raise Error(
                "bridge_failed", receipt["error"], receipt=receipt,
                unconfirmed=bool(receipt.get("unconfirmed") or receipt.get("queue_id")) or result.returncode < 0,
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
            "bridge_invalid_receipt", f"codex-bridge {action} did not return a valid confirmation.",
            **details,
        )
