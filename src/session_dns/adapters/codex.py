import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from typing import Optional

from .. import portable
from ..models import Error
from ._codex_rpc import AppServerRpc, ProtocolError, RpcError
from .base import HarnessAdapter, child_environment


_THREAD_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
_BRIDGE_TIMEOUT = 15
_SOURCE = "codex.app-server"
# Relative to CODEX_HOME. The managed daemon runs its own Codex package, which
# stays at the version it was pinned to while the CLI is upgraded.
_SOCKET = "app-server-control/app-server-control.sock"
_MANAGED_CODEX = "packages/app-server-daemon/current/bin/codex" + (".exe" if portable.WINDOWS else "")
_UPDATE_TIMEOUT = 300
_DAEMON_VERSION_TIMEOUT = 10
_MODEL_HINT = ("If the model should be available, the App Server that ran the turn may be older than the Codex "
               "CLI: compare cliVersion and appServerVersion in codex app-server daemon version.")
# Seconds a private App Server (CodexAdapter.create) may take to listen.
_PRIVATE_START = 15
# Every text session-dns delivers starts so, except a spawn's own first prompt.
_PREFIX = "[session-dns] "
# Turns per page when checking unread turns: full items can be large.
_TURN_PAGE = 20
_MARK_TIMEOUT = 30
# An unfinished turn in a thread another process holds counts as running for this long after it started.
_ELSEWHERE_TURN_MAX_AGE = 86400
# turn_status: how many pages of turns it reads back, and the clock difference it allows for.
_TURN_STATUS_PAGES = 5
_TURN_SKEW = 120
# queued(): entries per page and how many pages it follows.
_QUEUE_PAGE = 50
_QUEUE_PAGES = 10
_QUEUE_TIMEOUT = 10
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
        if isinstance(flags, list):
            # e.g. waitingOnApproval or waitingOnUserInput: the turn needs an answer before it continues.
            names = ", ".join(str(flag) for flag in flags)
            return "live:blocked", f"App Server reports an active turn waiting on {names}."
        return "live:loaded", "App Server reports an active thread with an unknown step."
    if kind == "idle":
        return "live:idle", "App Server reports an idle thread."
    if kind == "notLoaded":
        elsewhere = _at_work_elsewhere(rpc, thread_id)
        if elsewhere:
            return "live:running", elsewhere
        return "offline", "App Server knows the thread and reports it is not loaded."
    if loaded:
        return "live:loaded", "App Server lists the thread as loaded."
    return "unknown", "App Server did not report a recognized thread status."


def _turn_status(rpc, thread_id, client_id, since=None):
    """turn_status over an open connection."""
    cursor, cursors = None, set()
    for _ in range(_TURN_STATUS_PAGES):
        page = rpc.request("thread/turns/list", {
            "threadId": thread_id, "limit": _TURN_PAGE, "sortDirection": "desc", "itemsView": "full",
            **({"cursor": cursor} if cursor is not None else {})})
        turns = page.get("data") if isinstance(page, dict) else None
        if not isinstance(turns, list):
            return None
        for turn in turns:
            if not isinstance(turn, dict):
                return None
            # A queued message can be taken into a turn another message started.
            if any(isinstance(item, dict) and item.get("type") == "userMessage"
                   and item.get("clientId") == client_id for item in turn.get("items") or []):
                status, started = turn.get("status"), turn.get("startedAt")
                if (status == "interrupted" and turn.get("completedAt") is None
                        and isinstance(started, (int, float))
                        and time.time() - started < _ELSEWHERE_TURN_MAX_AGE):
                    status = "inProgress"
                found = {"turn_id": turn.get("id"), "status": status}
                error = turn.get("error")
                if isinstance(error, dict) and isinstance(error.get("message"), str) and error["message"].strip():
                    # codexErrorInfo is a name ("modelNotFound") or an object keyed by one.
                    info = error.get("codexErrorInfo")
                    if isinstance(info, dict) and len(info) == 1:
                        info = next(iter(info))
                    found["error"] = {"message": error["message"].strip(),
                                      "code": info if isinstance(info, str) else None}
                    if info == "modelNotFound":
                        # An App Server older than the CLI does not know newer models (see app_server_report).
                        found["error"]["hint"] = _MODEL_HINT
                return found
            started = turn.get("startedAt")
            if since is not None and isinstance(started, (int, float)) and started < since - _TURN_SKEW:
                return {"turn_id": None, "status": "absent"}
        cursor = page.get("nextCursor")
        if cursor is None:
            return {"turn_id": None, "status": "absent"}
        if not isinstance(cursor, str) or not cursor or cursor in cursors:
            return None
        cursors.add(cursor)
    return None


def _at_work_elsewhere(rpc, thread_id):
    """Why a thread this App Server has not loaded is at work in another process, or None.

    The Desktop app or a terminal session runs the turns of a thread it holds, and this App Server only reads
    them from the saved record. Work shows there as a message waiting in the thread's queue, or as a newest
    turn without an end time, which this App Server reports as interrupted. A process that died in the middle
    of a turn leaves the same record, so an unfinished turn counts only while it is recent. An App Server
    without these methods reports nothing, and the thread reads as not loaded.
    """
    try:
        queued = rpc.request("thread/queue/list", {"threadId": thread_id, "limit": 1})
        if isinstance(queued, dict) and queued.get("data"):
            return "A queued message waits for the process that holds the thread."
        page = rpc.request("thread/turns/list", {
            "threadId": thread_id, "limit": 1, "sortDirection": "desc", "itemsView": "notLoaded"})
    except RpcError:
        return None
    turns = page.get("data") if isinstance(page, dict) else None
    turn = turns[0] if isinstance(turns, list) and turns and isinstance(turns[0], dict) else {}
    started = turn.get("startedAt")
    if (turn.get("status") in ("inProgress", "interrupted") and turn.get("completedAt") is None
            and isinstance(started, (int, float)) and time.time() - started < _ELSEWHERE_TURN_MAX_AGE):
        return "Another process is running a turn in the thread."
    return None


def _started_by_us(turn, ours):
    """Whether session-dns started this turn: its first user message is one session-dns delivered."""
    item = next((item for item in turn.get("items") or [] if isinstance(item, dict)
                 and item.get("type") == "userMessage"), None)
    if item is None:
        return False
    if isinstance(item.get("clientId"), str) and item["clientId"] in ours:
        return True
    # A notice a front-end typed into the terminal has no client ID session-dns knows; all its mail starts so.
    content = item.get("content")
    first = content[0] if isinstance(content, list) and content else None
    return isinstance(first, dict) and isinstance(first.get("text"), str) and first["text"].startswith(_PREFIX)


def _unread_turns(rpc, thread_id, first, ours):
    """Check the unread turns, newest first, and return how many there are, or why the thread stays unread.

    Walking back from the newest turn reads only the unread ones (and the rest of the last page), however long
    the thread is. Every unread turn must have completed and been started by session-dns.
    """
    until = first.get("turnId") if first.get("type") == "turn" else None
    if first.get("type") not in ("turn", "threadStart") or (first.get("type") == "turn" and not until):
        return None, f"Codex reports an unknown first unread position {first.get('type')!r}."
    count, cursor, cursors = 0, None, set()
    while True:
        page = rpc.request("thread/turns/list", {
            "threadId": thread_id, "limit": _TURN_PAGE, "sortDirection": "desc", "itemsView": "full",
            **({"cursor": cursor} if cursor is not None else {}),
        })
        turns = page.get("data") if isinstance(page, dict) else None
        if not isinstance(turns, list) or any(not isinstance(turn, dict) for turn in turns):
            raise ProtocolError("App Server returned an invalid turn page.")
        for turn in turns:
            count += 1
            if turn.get("status") != "completed":
                return None, f"turn {turn.get('id')} is {turn.get('status')}"
            if not _started_by_us(turn, ours):
                return None, f"turn {turn.get('id')} was not started by session-dns"
            if until is not None and turn.get("id") == until:
                return count, None
        cursor = page.get("nextCursor")
        if cursor is None:
            break
        if not isinstance(cursor, str) or not cursor or cursor in cursors:
            raise ProtocolError("App Server returned an invalid turn cursor.")
        cursors.add(cursor)
    if until is not None:
        return None, "the first unread turn was not found"
    return (count, None) if count else (None, "the thread has no turns")


def _mark_read(rpc, thread_id, ours):
    result = rpc.request("thread/read", {"threadId": thread_id, "includeTurns": False})
    thread = result.get("thread") if isinstance(result, dict) else None
    if not isinstance(thread, dict) or thread.get("id") != thread_id:
        raise ProtocolError("App Server returned a different or missing thread.")
    state = result.get("readState")
    if not isinstance(state, dict):
        return {"status": "unsupported", "reason": "This Codex App Server does not report read state."}
    first = state.get("firstUnread")
    if first is None:
        return {"status": "read"}
    status = thread.get("status")
    if isinstance(status, dict) and status.get("type") == "active":
        # A running turn, or one waiting at an approval or a question: the owner may need to see it.
        return {"status": "kept", "reason": "active"}
    if not isinstance(first, dict):
        raise ProtocolError("App Server returned an invalid first unread position.")
    count, reason = _unread_turns(rpc, thread_id, first, ours)
    if reason:
        return {"status": "kept", "reason": reason}
    try:
        updated = rpc.request("thread/readState/update", {
            "threadId": thread_id, "operation": {"type": "read"}, "expectedRevision": state.get("revision"),
        })
    except RpcError as exc:
        # Usually a stale revision: something changed since the turns were checked, so they are checked again
        # by the next caller instead of being marked blindly.
        suffix = f": {exc.message}" if exc.message else ""
        return {"status": "kept", "reason": f"App Server refused the update (RPC {exc.code}{suffix})"}
    after = updated.get("readState") if isinstance(updated, dict) else None
    if isinstance(after, dict) and "firstUnread" in after and after["firstUnread"] is None:
        return {"status": "marked", "turns": count}
    return {"status": "kept", "reason": "App Server still reports unread turns after the update"}


def _version(binary):
    try:
        done = subprocess.run(portable.argv([str(binary), "--version"]), stdin=subprocess.DEVNULL, capture_output=True,
                              encoding="utf-8", timeout=10, check=False)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    found = re.search(r"\d+(?:\.\d+)+[0-9A-Za-z.+-]*", done.stdout)
    return found.group(0) if found else None


def _release(version):
    return tuple(int(part) for part in re.match(r"\d+(?:\.\d+)*", version).group(0).split("."))


def _listening(path):
    try:
        portable.connect_unix(str(path), timeout=2).close()
        return True
    except (OSError, ValueError):
        return False


def _is_file(path):
    try:
        return path.is_file()
    except OSError:
        # An elevated process on Windows 11 does not follow a junction a standard user made (WinError 448,
        # ERROR_UNTRUSTED_MOUNT_POINT), and Codex makes `current` as the user. Its version is then unknown,
        # as when the package is missing.
        if portable.WINDOWS:
            return False
        raise


def _versions(codex_home, env):
    cli = portable.which("codex", path=env.get("PATH"))
    managed = Path(codex_home) / _MANAGED_CODEX
    cli_version = _version(cli) if cli else None
    server_version = _version(managed) if _is_file(managed) else None
    stale = bool(cli_version and server_version and _release(server_version) < _release(cli_version))
    return cli, cli_version, server_version, stale


def _stale_advice(server_version, cli_version):
    return (f"The managed Codex app-server is {server_version}, older than the Codex CLI {cli_version}. "
            "Re-pin it with: codex app-server daemon update --from-cli")


def _older(version, than):
    try:
        return bool(version and than) and _release(version) < _release(than)
    except (AttributeError, ValueError):
        return False


def _running(cli, codex_home, env):
    """What `codex app-server daemon version` says of the App Server on the default socket, or None.

    It reports the CLI, the managed package and the running App Server. A server that the daemon did not start
    (another client ran `codex app-server --listen unix://` itself) is reported without a backend. None when
    nothing listens, the CLI has no such command or its answer is not understood.
    """
    if not cli:
        return None
    try:
        done = subprocess.run(portable.argv([cli, "app-server", "daemon", "version"]), stdin=subprocess.DEVNULL,
                              capture_output=True, encoding="utf-8", timeout=_DAEMON_VERSION_TIMEOUT, check=False,
                              env={**child_environment(env), "CODEX_HOME": str(codex_home)})
        info = json.loads(done.stdout) if done.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if not isinstance(info, dict) or info.get("status") != "running":
        return None
    if not all(isinstance(info.get(key), str) and info[key] for key in ("cliVersion", "appServerVersion")):
        return None
    return {"cli_version": info["cliVersion"], "running_version": info["appServerVersion"],
            "managed": isinstance(info.get("backend"), str) and bool(info["backend"]),
            "managed_version": info.get("managedCodexVersion") if isinstance(info.get("managedCodexVersion"), str)
            else None}


def _unmanaged(cli, codex_home, socket_path):
    """Whether a server that codex app-server daemon did not start listens on the default socket."""
    if not _listening(socket_path):
        return False
    running = _running(cli, codex_home, os.environ)
    return bool(running and not running["managed"])


def _running_advice(path, running):
    """Advice about the App Server that runs on the default socket, or None when it is managed and current."""
    server, cli = running["running_version"], running["cli_version"]
    older = _older(server, cli)
    if not running["managed"]:
        version = f"runs Codex {server}, older than the Codex CLI {cli}," if older else f"runs Codex {server}"
        risk = (" Threads session-dns creates or messages run there and can fail, for example with "
                "model_not_found for a model that version does not know." if older
                else " It will not follow Codex CLI upgrades.")
        return (f"The Codex App Server on {path} {version} and was not started by codex app-server daemon, "
                f"so nothing updates it.{risk} session-dns does not stop it: another client may be attached. "
                "Once no Codex session uses it, stop that process and run: codex app-server daemon start")
    if not older:
        return None
    remedy = ("codex app-server daemon update --from-cli" if _older(running["managed_version"], cli)
              else "codex app-server daemon restart")
    return (f"The running Codex App Server is {server}, older than the Codex CLI {cli}. Threads session-dns "
            "creates or messages run there and can fail, for example with model_not_found. "
            f"When no Codex turn is running, run: {remedy}")


def app_server_report(codex_home, env=None):
    """Describe the App Server that queued Codex delivery depends on, with advice when it needs attention."""
    env = os.environ if env is None else env
    override = env.get("SESSION_DNS_CODEX_SOCKET")
    path = Path(override) if override else Path(codex_home) / _SOCKET
    report = {"socket": str(path), "listening": _listening(path), "advice": []}
    if override:
        if not report["listening"]:
            report["advice"].append("Nothing is listening on SESSION_DNS_CODEX_SOCKET. "
                                    "Start that app-server before send or spawn.")
        return report
    cli, cli_version, server_version, stale = _versions(codex_home, env)
    report["cli_version"], report["app_server_version"] = cli_version, server_version
    running = _running(cli, codex_home, env) if report["listening"] else None
    if running:
        report["running_version"], report["managed"] = running["running_version"], running["managed"]
    advice = _running_advice(path, running) if running else None
    if stale and not (advice and running["managed"]):
        # The running server's own advice names the same repair and more, so it replaces this one.
        report["advice"].append(_stale_advice(server_version, cli_version))
    if advice:
        report["advice"].append(advice)
    return report


def _busy(socket_path):
    """Whether a thread loaded by the App Server at socket_path may be running a turn."""
    if not _listening(socket_path):
        return False
    try:
        with AppServerRpc(str(socket_path), timeout=10) as rpc:
            threads, cursor, cursors = [], None, set()
            while True:
                page = rpc.request("thread/loaded/list", {**({"cursor": cursor} if cursor else {}), "limit": 100})
                threads.extend(page["data"])
                cursor = page.get("nextCursor")
                if not cursor:
                    break
                if cursor in cursors:
                    return True
                cursors.add(cursor)
            return any(_probe_thread(rpc, thread)[0] not in ("live:idle", "offline") for thread in threads)
    except Exception:
        # An App Server that cannot be inspected is not restarted under its threads.
        return True


def _update_daemon(cli, codex_home, socket_path, before):
    """Re-pin the managed package from the CLI. Return why it was not, or None once updated."""
    if portable.elevated():
        # The update restarts the daemon, which every Codex client of the user shares: not from an elevated
        # process. This asks Windows for TokenElevation; codex-bridge, before it starts the daemon, looks for the
        # High or System mandatory label instead. Both answer yes for an elevated administrator and for SYSTEM,
        # and both refuse when they cannot tell.
        return "this process is elevated (administrator); run it from a non-elevated terminal"
    if _busy(socket_path):
        return "a Codex turn may be running on the app-server"
    try:
        done = subprocess.run(portable.argv([cli, "app-server", "daemon", "update", "--from-cli", "--yes"]),
                              stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8",
                              timeout=_UPDATE_TIMEOUT, check=False, env=child_environment())
    except (OSError, ValueError, subprocess.SubprocessError):
        return "codex app-server daemon update could not run"
    if done.returncode:
        return f"codex app-server daemon update failed (exit {done.returncode})"
    after = _version(Path(codex_home) / _MANAGED_CODEX)
    print(f"session-dns: updated the managed Codex app-server from {before} to {after}.", file=sys.stderr)
    return None


class CodexAdapter(HarnessAdapter):
    harness = "codex"
    supports_probe = True
    supports_send = True
    supports_spawn = True
    supports_mark_read = True
    supports_turn_status = True
    supports_queue_edit = True

    def __init__(self, config):
        self.executable = config.codex_bridge
        self.socket_path = config.socket_path
        # Set when socket_path is the managed daemon's default socket, not a socket the user selected.
        self.codex_home = getattr(config, "codex_home", None)
        # Whether this command talked to the App Server on the default socket, and what advice() found once.
        self.used = False
        self._advice = None

    def _use(self):
        if self.codex_home:
            self.used = True

    def advice(self):
        """What the person running the command should know about the App Server it used, as sentences.

        Only after the command talked to the App Server on the default socket, and checked once per command:
        a server older than the Codex CLI, or one that codex app-server daemon did not start. Empty when there
        is nothing to say or it cannot be checked. It never raises, and never stops or restarts a server.
        """
        if not self.used:
            return []
        if self._advice is None:
            try:
                self._advice = app_server_report(self.codex_home, os.environ)["advice"]
            except Exception:  # Best effort: advice must never fail the command around it.
                self._advice = []
        return list(self._advice)

    def probe(self, native_id: str) -> dict:
        self._use()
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

    def turn_status(self, native_id: str, client_id: str, since=None, timeout=_MARK_TIMEOUT):
        """The turn that carries a delivered message: {"turn_id", "status"}.

        status is the App Server's, except that a turn without an end time that it calls interrupted is
        inProgress while recent: so it reports a turn another process is still running. {"status": "absent"}
        means every turn since the message was sent (epoch seconds `since`) was read and none carries it.
        None means the App Server could not say. It only talks to an App Server that is already listening.
        """
        thread_id = _thread_id(native_id)
        if not thread_id or not self.socket_path or not client_id:
            return None
        self._use()
        try:
            with AppServerRpc(self.socket_path, timeout=timeout) as rpc:
                return _turn_status(rpc, thread_id, client_id, since)
        except (ProtocolError, RpcError, OSError, ValueError):
            return None

    def queued(self, native_id: str):
        """Queued, not yet started entries as [{"queue_id", "client_user_message_id", "text"}] in queue order.

        None when the queue cannot be read. Like mark_read it only talks to an App Server that is already
        listening and never raises.
        """
        thread_id = _thread_id(native_id)
        if not thread_id or not self.socket_path:
            return None
        found, cursor, seen = [], None, set()
        try:
            with AppServerRpc(self.socket_path, timeout=_QUEUE_TIMEOUT) as rpc:
                for _ in range(_QUEUE_PAGES):
                    params = {"threadId": thread_id, "limit": _QUEUE_PAGE}
                    if cursor:
                        params["cursor"] = cursor
                    page = rpc.request("thread/queue/list", params)
                    if not isinstance(page, dict) or not isinstance(page.get("data"), list):
                        return None
                    for entry in page["data"]:
                        if not isinstance(entry, dict) or not _has_id(entry.get("id")):
                            return None
                        parts = entry.get("input")
                        text = "".join(part.get("text") or "" for part in parts if isinstance(part, dict)
                                       and part.get("type") == "text") if isinstance(parts, list) else ""
                        found.append({"queue_id": entry["id"], "text": text,
                                      "client_user_message_id": entry.get("clientUserMessageId")})
                    cursor = page.get("nextCursor")
                    if not cursor:
                        return found
                    if cursor in seen:
                        return None
                    seen.add(cursor)
        except Exception:  # Best effort: a queue that cannot be read is left alone.
            return None
        # More pages than it follows: the list is incomplete, so it is not trusted.
        return None

    def queue_update(self, native_id: str, queue_id: str, text: str) -> bool:
        """Rewrite a queued entry. False when it is gone (started or deleted) or the call failed."""
        thread_id = _thread_id(native_id)
        if not thread_id or not self.socket_path or not _has_id(queue_id) or not _has_id(text):
            return False
        try:
            with AppServerRpc(self.socket_path, timeout=_QUEUE_TIMEOUT) as rpc:
                rpc.request("thread/queue/update", {"threadId": thread_id, "queuedSubmissionId": queue_id,
                                                    "input": [{"type": "text", "text": text}]})
            return True
        except Exception:
            return False

    def queue_delete(self, native_id: str, queue_id: str) -> bool:
        """Remove a queued entry. False when it was already gone or the call failed."""
        thread_id = _thread_id(native_id)
        if not thread_id or not self.socket_path or not _has_id(queue_id):
            return False
        try:
            with AppServerRpc(self.socket_path, timeout=_QUEUE_TIMEOUT) as rpc:
                done = rpc.request("thread/queue/delete", {"threadId": thread_id, "queuedSubmissionId": queue_id})
            return isinstance(done, dict) and done.get("deleted") is True
        except Exception:
            return False

    def mark_read(self, native_id: str, ours) -> dict:
        """Mark the thread read when every unread turn completed and was started by session-dns.

        ours holds the client message IDs of what session-dns delivered to it. Returns {"status": "marked",
        "turns": n}, "read", "unsupported", or "kept" with a reason. It never raises, and it only talks to an
        App Server that is already listening: it never starts or updates the daemon.
        """
        thread_id = _thread_id(native_id)
        if not thread_id:
            return {"status": "kept", "reason": "A full Codex thread UUID is required."}
        if not self.socket_path:
            return {"status": "kept", "reason": "The Codex App Server Unix socket is not configured."}
        try:
            with AppServerRpc(self.socket_path, timeout=_MARK_TIMEOUT) as rpc:
                return _mark_read(rpc, thread_id, frozenset(ours))
        except ProtocolError as exc:
            return {"status": "kept", "reason": str(exc)}
        except RpcError as exc:
            suffix = f": {exc.message}" if exc.message else ""
            return {"status": "kept", "reason": f"App Server rejected a read (RPC {exc.code}{suffix})."}
        except (OSError, ValueError):
            return {"status": "kept", "reason": "Could not reach the Codex App Server Unix socket."}
        except Exception as exc:  # Best effort: marking read must never fail the command around it.
            return {"status": "kept", "reason": f"Unexpected error: {exc}"}

    def spawn(
        self, cwd: str, model: Optional[str] = None, effort: Optional[str] = None, *, name: Optional[str] = None
    ) -> dict:
        self._use()
        return self._managed(lambda: self._spawn(cwd, model, effort, name))

    def send(self, native_id: str, text: str, *, routing_fd: Optional[int] = None) -> dict:
        self._use()
        return self._managed(lambda: self._send(native_id, text, routing_fd))

    def _managed(self, call):
        """Run a bridge call. After a failure against a daemon older than the CLI, update it and retry once."""
        if not self.codex_home:
            return call()
        try:
            return call()
        except Error as exc:
            if not exc.code.startswith("bridge_"):
                raise
            cli, cli_version, server_version, stale = _versions(self.codex_home, os.environ)
            if not stale:
                raise
            if exc.details.get("unconfirmed"):
                why = "the failed call may already have taken effect"
            elif _unmanaged(cli, self.codex_home, self.socket_path):
                why = "the App Server on the socket was not started by codex app-server daemon"
            else:
                why = _update_daemon(cli, self.codex_home, self.socket_path, server_version)
                if why is None:
                    try:
                        return call()
                    except Error:
                        why = "the call failed again after the update"
            raise Error(exc.code, f"{exc.message} {_stale_advice(server_version, cli_version)} "
                        f"It was not repaired automatically because {why}.", **exc.details) from exc

    def create(
        self, cwd: str, model: Optional[str] = None, effort: Optional[str] = None, *, name: Optional[str] = None
    ) -> dict:
        """Create a thread that no process keeps loaded, for a Codex CLI to resume in a terminal (spawn --front).

        The managed daemon keeps a thread it created loaded, and a Codex CLI does not resume a thread another
        process has loaded ("open in another app") until the daemon unloads it, about a minute after its last
        client leaves. So a private App Server of the Codex CLI creates the thread and stops right after.
        """
        if portable.WINDOWS:
            # Its socket would need a folder only this user can open, which mkdtemp does not make on Windows.
            raise Error("unsupported_spawn", "spawn --front is not available on Windows: spawn the Codex thread "
                        "without --front and resume it in the Codex app.")
        cli = portable.which("codex")
        if not cli:
            raise Error("bridge_unavailable", "The codex CLI is not on PATH.")
        folder = tempfile.mkdtemp(prefix="sdns-codex-")
        path = os.path.join(folder, "app-server.sock")
        try:
            server = subprocess.Popen([cli, "app-server", "--listen", f"unix://{path}"], cwd=cwd,
                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                      start_new_session=True, env=child_environment())
        except OSError as exc:
            shutil.rmtree(folder, ignore_errors=True)
            raise Error("bridge_unavailable", "Could not start a private Codex App Server.") from exc
        try:
            deadline = time.monotonic() + _PRIVATE_START
            while not _listening(path):
                if server.poll() is not None or time.monotonic() >= deadline:
                    raise Error("bridge_unavailable", "A private Codex App Server did not start listening.")
                time.sleep(0.1)
            return self._spawn(cwd, model, effort, name, socket=path)
        finally:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()
            shutil.rmtree(folder, ignore_errors=True)

    def _spawn(self, cwd, model, effort, name, socket=None):
        args = ["new", "--cwd", cwd]
        if model is not None:
            args.append(f"--model={model}")
        if effort is not None:
            args.append(f"--effort={effort}")
        if name is None:
            receipt = self._call_bridge(args, socket=socket)
        else:
            name_args = [f"--name={name}"] if name.startswith("-") else ["--name", name]
            receipt = self._call_bridge([*args, *name_args], legacy_new_args=args, socket=socket)
        if receipt.get("status") != "created" or not _thread_id(receipt.get("threadId")):
            raise self._invalid_receipt("new", receipt)
        return receipt

    def _send(self, native_id, text, routing_fd):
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

    def _call_bridge(self, args, text=None, routing_fd=None, *, legacy_new_args=None, socket=None):
        if not self.executable:
            raise Error("bridge_unavailable", "codex-bridge executable is unavailable.")
        argv = [self.executable, *args, "--json", "--no-wait", "--timeout", str(_BRIDGE_TIMEOUT)]
        # The bridge starts the managed daemon only when it selects the default socket itself.
        if socket:
            argv.extend(("--socket", socket))
        elif self.socket_path and not self.codex_home:
            argv.extend(("--socket", self.socket_path))
        try:
            result = portable.run_text(portable.argv(argv), text, hold=routing_fd, timeout=_BRIDGE_TIMEOUT + 5,
                                       env=child_environment())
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
                return self._call_bridge(legacy_new_args, socket=socket)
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
