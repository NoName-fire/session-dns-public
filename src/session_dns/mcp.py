"""An MCP front for the command line: the same commands as tools, over stdio or loopback HTTP.

The server keeps no routing state. Each tool call runs one `session-dns` command in a child process, against the
same registry the command line uses, and returns what the command printed. The command line stays the contract:
a tool is a fixed way to spell one command, and `run` takes any other command as an argument list.
"""

import argparse
import hmac
import json
import os
import secrets
import shlex
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import identity, portable
from .models import Error

# Two eras of the protocol. Up to 2025-11-25 a client opens with `initialize`; from 2026-07-28 there is no
# handshake and every request names its version in params._meta. Newest first in each.
MODERN = ("2026-07-28",)
LEGACY = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
PROTOCOLS = MODERN + LEGACY
META_VERSION = "io.modelcontextprotocol/protocolVersion"
META_SERVER = "io.modelcontextprotocol/serverInfo"
UNSUPPORTED_VERSION, HEADER_MISMATCH = -32022, -32020
# Tool definitions only change with the program, so a client may keep them for a while.
TOOLS_TTL_MS = 300_000
SERVER = {"name": "session-dns", "version": "1"}
ENDPOINT = "/mcp"
SELF_HEADER = "X-Session-Dns-Self"
# The request field a client may use to name the calling session: params._meta[META_SELF] = "HARNESS:ID".
META_SELF = "session-dns/self"
META_CLIENT = "io.modelcontextprotocol/clientInfo"
# Codex gives its stdio servers no session variable; it names the calling thread in every tools/call instead.
CODEX_META, CODEX_THREAD = "x-codex-turn-metadata", "threadId"
# Antigravity does the same with the conversation, under its own prefix.
AGY_CONVERSATION = "antigravity.google/conversation_id"
MAX_BODY = 4 * 1024 * 1024
MAX_OUTPUT = 100_000
# Under the shortest tool-call limit among the harnesses (60 s); a server for one harness can raise it.
DEFAULT_CALL_TIMEOUT = 55
# The command's own deadline ends this many seconds before the call's, so its ordinary timeout answer is returned.
_GRACE = 10
_BOOTSTRAP = "import sys; sys.path.insert(0, sys.argv.pop(1)); from session_dns.cli import main; sys.exit(main())"

# Commands that never run through this server: they serve a harness or a terminal, not a caller.
_REFUSED = frozenset({"mcp", "hook", "late-notice"})
# Options fixed when the server starts, or that never return.
_REFUSED_OPTIONS = ("--db", "--host", "--watch")
# What --read-only leaves: commands that neither send, create nor change a room.
_READ_COMMANDS = frozenset({
    "whoami", "status", "resolve", "read", "search", "tree", "digest", "inbox", "dispatches", "check-scope",
    "suggest", "version", "charter", "on",
})
_READ_SUBCOMMANDS = {"group": frozenset({"list", "show"}), "machine": frozenset({"list"})}
# Options of those commands that write a file.
_WRITE_OPTIONS = ("--out",)
# How long a command that outran its call gets after an interrupt, and again after its group is killed.
_STOP_PATIENCE = 3
# How long the HTTP server waits on a connection that sends or takes nothing.
_SOCKET_TIMEOUT = 30
# Commands that wait for another session, and those that do with --wait.
_WAITS = frozenset({"ask", "wait"})
_WAITS_WITH_FLAG = frozenset({"send", "spawn", "audit"})

INSTRUCTIONS = (
    "session-dns routes messages between agent sessions (Codex, Claude Code, Antigravity, DSH) on this machine "
    "and on machines registered with it. Each tool runs one session-dns command and returns its output, which "
    "names the next step. On a `[session-dns] N new message(s)` notice call `check`, then answer each message "
    "with `reply`. `send` hands another session a task, `ask` returns its answer, `read` and `tree` show what "
    "sessions did. Every other command goes through `run`, for example run {\"argv\": [\"spawn\", \"--help\"]}. "
    "A call that needs the caller and does not know it says so: pass `self` as HARNESS:ID."
)

_SELF_PROPERTY = {
    "type": "string",
    "description": "Calling session as HARNESS:ID (codex:<thread>, claude:<session>, agy:<id>, dsh:<id>). "
                   "Only needed when a call answers that the caller is unknown.",
}


def _tool(name, description, properties, required=(), read_only=False):
    return {
        "name": name,
        "description": description,
        "inputSchema": {"type": "object", "properties": {**properties, "self": _SELF_PROPERTY},
                        "required": list(required), "additionalProperties": False},
        "annotations": {"readOnlyHint": read_only, "destructiveHint": False, "openWorldHint": False},
    }


_REF = {"type": "string", "description": "room/alias, an alias in the caller's room, HARNESS:ID, or MACHINE:REF"}

TOOLS = (
    _tool("whoami", "The caller's address, room, teammates and unread count.",
          {"live": {"type": "boolean", "description": "also probe whether teammates are running"}},
          read_only=True),
    _tool("check", "Read the caller's new mail and mark it read. Each message ends with how to answer it.",
          {"brief": {"type": "boolean", "description": "one line per message"},
           "id": {"type": "string", "description": "read one message by ID"}}),
    _tool("send", "Queue a message for another session at its turn boundary. kind: task (default) is work to do, "
                  "question wants an answer, note only informs and starts no turn.",
          {"to": _REF, "text": {"type": "string"},
           "kind": {"type": "string", "enum": ["task", "question", "note"]},
           "wait": {"type": "boolean", "description": "wait until the target's turn ends"}},
          required=("to", "text")),
    _tool("ask", "Ask a session a question and return its answer. When no answer came in time, the output "
                 "gives the dispatch ID: call ask again with only `dispatch`.",
          {"to": _REF, "question": {"type": "string"},
           "dispatch": {"type": "string", "description": "ID of an earlier ask to look at again"},
           "timeout": {"type": "integer", "description": "seconds to wait (capped by the server)"}}),
    _tool("reply", "Answer a message addressed to the caller.",
          {"id": {"type": "string", "description": "message ID from check"}, "text": {"type": "string"}},
          required=("id", "text")),
    _tool("report", "Report the caller's finished or failed work to whoever gave it.",
          {"summary": {"type": "string"},
           "failed": {"type": "boolean", "description": "the work failed (default: done)"},
           "handoff": {"type": "string", "description": "what the next session should do"},
           "to": _REF},
          required=("summary",)),
    _tool("read", "Read a session's dialogue: its last messages (default), its outline, or a range. A cut page "
                  "ends with a Next: line; pass its words to `run`.",
          {"ref": _REF, "outline": {"type": "boolean"}, "last": {"type": "integer"},
           "first": {"type": "integer"}, "from": {"type": "integer", "description": "outline index to start at"},
           "count": {"type": "integer"}},
          required=("ref",), read_only=True),
    _tool("tree", "Active sessions by who spawned them, with unread counts and last delivery.",
          {"root": {"type": "string", "description": "a member or @room (default: every room)"},
           "live": {"type": "boolean", "description": "probe running state (slower)"},
           "all": {"type": "boolean", "description": "also show rooms with no activity for a week"},
           "subagents": {"type": "boolean"}},
          read_only=True),
    _tool("run", "Run any session-dns command: spawn, wait, status, digest, group, join, checkin, staff, "
                 "dispatches, machine, and the rest. argv is the words after `session-dns`; [\"--help\"] lists "
                 "commands, [COMMAND, \"--help\"] gives one command's options. stdin feeds a `-` argument "
                 "(message text, or --task-file -).",
          {"argv": {"type": "array", "items": {"type": "string"}, "minItems": 1},
           "stdin": {"type": "string"},
           "cwd": {"type": "string", "description": "absolute directory to run in (default: the server's)"}},
          required=("argv",)),
)
_READ_TOOLS = frozenset({"whoami", "read", "tree", "run"})


def _flag(arguments, name, option=None):
    return [option or f"--{name}"] if arguments.get(name) is True else []


def _value(arguments, name, option=None):
    value = arguments.get(name)
    if value is None:
        return []
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise Error("invalid_argument", f"{name} must be text or a whole number.")
    return [f"{option or '--' + name}={value}"]


def _text(arguments, name):
    value = arguments.get(name)
    if not isinstance(value, str) or not value.strip():
        raise Error("invalid_argument", f"{name} must be non-empty text.")
    return value


def _word(arguments, name):
    """A positional word. It follows `--`, so a leading dash cannot turn it into an option."""
    value = _text(arguments, name)
    if value == "-":
        raise Error("invalid_argument", f"{name} cannot be '-'.")
    return value


def command_line(tool, arguments):
    """The command words and standard input a tool call stands for."""
    if tool == "run":
        argv = arguments.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(word, str) for word in argv):
            raise Error("invalid_argument", "argv must be a non-empty list of strings.")
        stdin = arguments.get("stdin")
        if stdin is not None and not isinstance(stdin, str):
            raise Error("invalid_argument", "stdin must be text.")
        return list(argv), stdin
    if tool == "whoami":
        return ["whoami", *_flag(arguments, "live")], None
    if tool == "check":
        return ["check", *_flag(arguments, "brief"), *_value(arguments, "id")], None
    if tool == "send":
        return (["send", *_value(arguments, "kind"), *_flag(arguments, "wait"), "--", _word(arguments, "to"), "-"],
                _text(arguments, "text"))
    if tool == "ask":
        if arguments.get("dispatch") is not None:
            return ["ask", *_value(arguments, "dispatch"), *_value(arguments, "timeout")], None
        return (["ask", *_value(arguments, "timeout"), "--", _word(arguments, "to"), "-"],
                _text(arguments, "question"))
    if tool == "reply":
        return ["reply", "--", _word(arguments, "id"), "-"], _text(arguments, "text")
    if tool == "report":
        outcome = "--failed" if arguments.get("failed") is True else "--done"
        return ([f"report", f"{outcome}={_text(arguments, 'summary')}", *_value(arguments, "handoff"),
                 *_value(arguments, "to")], None)
    if tool == "read":
        return (["read", *_flag(arguments, "outline"), *_value(arguments, "last"), *_value(arguments, "first"),
                 *_value(arguments, "from"), *_value(arguments, "count"), "--", _word(arguments, "ref")], None)
    if tool == "tree":
        root = ["--", _word(arguments, "root")] if arguments.get("root") is not None else []
        return ["tree", *_flag(arguments, "live"), *_flag(arguments, "all"), *_flag(arguments, "subagents"),
                *root], None
    raise Error("unknown_tool", f"No tool named {tool}.")


def _options(argv):
    """The words that can be options: those before a bare `--`."""
    return argv[:argv.index("--")] if "--" in argv else argv


def _has_option(argv, name):
    return any(word == name or word.startswith(name + "=") for word in _options(argv))


def admit(argv, read_only=False):
    """Refuse what this server never runs. Returns the command word.

    The command must be the first word, and a subcommand the second. Elsewhere the parser can take a word as
    an option's value (`group --self list create ...` runs `group create`), so only that position says which
    command will run; options go after it."""
    for word in argv:
        if "\0" in word:
            raise Error("invalid_argument", "A command word cannot contain a NUL character.")
    if argv in (["--help"], ["-h"]) or not argv:
        return None
    command = argv[0]
    if command.startswith("-"):
        raise Error("invalid_argument", "Put the command first and its options after it, for example "
                    f"{json.dumps([*[w for w in argv if not w.startswith('-')][:1], argv[0]])}.")
    if command in _REFUSED:
        raise Error("not_served", f"`{command}` does not run through the MCP server.")
    # `on` hands the words after its `--` to the same command on another machine.
    checked = argv if command == "on" else _options(argv)
    for option in _REFUSED_OPTIONS:
        if any(word == option or word.startswith(option + "=") for word in checked):
            raise Error("not_served", f"{option} is not available through the MCP server.")
    if read_only:
        words = [command, argv[1]] if command in _READ_SUBCOMMANDS and len(argv) > 1 else [command]
        allowed = command in _READ_COMMANDS or (
            len(words) > 1 and words[1] in _READ_SUBCOMMANDS[command])
        if not allowed:
            raise Error("read_only", f"This server is read-only: `{' '.join(words)}` is not available. "
                        f"Available: {', '.join(sorted(_READ_COMMANDS | set(_READ_SUBCOMMANDS)))}.")
        for option in _WRITE_OPTIONS:
            if any(word == option or word.startswith(option + "=") for word in checked):
                raise Error("read_only", f"This server is read-only: {option} writes a file.")
    return command


def bound(argv, limit, command=None):
    """Give a command that waits for another session a deadline inside the call's own, so the caller gets the
    command's ordinary timeout answer (which says how to look again) and not a killed process. `command` is
    the command word admit returned."""
    if not (command in _WAITS or (command in _WAITS_WITH_FLAG and "--wait" in _options(argv))):
        return argv
    head, tail = _options(argv), argv[len(_options(argv)):]
    asked, kept, skip = None, [], False
    for index, word in enumerate(head):
        if skip:
            skip = False
        elif word == "--timeout" and index + 1 < len(head):
            asked, skip = head[index + 1], True
        elif word.startswith("--timeout="):
            asked = word.partition("=")[2]
        else:
            kept.append(word)
    try:
        seconds = float(asked) if asked is not None else None
    except ValueError:
        return argv  # The command reports the bad value itself.
    if seconds is not None and 0 < seconds <= limit:
        return argv
    return [*kept, f"--timeout={limit:g}", *tail]


def _close_job(job):
    """Close the job of a command that did not give its answer. Its kill_on_close is still set, so whatever of
    the command _stop could not end ends now, rather than running on unwatched."""
    if job is not None:
        try:
            job.close()
        except OSError:
            pass


def _stop(process):
    """End a command that outran its call. An interrupt first, so the command can end what it started (a
    private Codex App Server, an ssh connection); then its whole process group, which holds the ssh and
    session-view children. What the command started in a session of its own is left.

    On Windows the command's job object is ended at once: a console interrupt reaches only processes that
    share a console, which an MCP server need not have. What broke away from the job (detached workers,
    turn runners) is left, as a POSIX session of its own is."""
    job = getattr(process, "job", None)
    if job is not None:
        job.kill(process, _STOP_PATIENCE)
    else:
        try:
            process.send_signal(signal.SIGINT)
            process.wait(timeout=_STOP_PATIENCE)
        except (OSError, subprocess.TimeoutExpired):
            pass
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            pass
    try:
        process.communicate(timeout=_STOP_PATIENCE)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        if portable.WINDOWS:
            # Windows reads the pipes in threads; closing one they read would wait as long as the command runs.
            return
        for stream in (process.stdin, process.stdout, process.stderr):
            try:
                stream.close()
            except (OSError, ValueError):
                pass


def _end(process):
    """_stop from a signal handler: the same steps without waiting on the Popen object, whose own wait may be
    the frame this handler interrupted."""
    job = getattr(process, "job", None)
    if job is not None:
        job.kill(process)
        return
    pid = process.pid
    try:
        os.kill(pid, signal.SIGINT)
    except OSError:
        return
    deadline = time.monotonic() + _STOP_PATIENCE
    while time.monotonic() < deadline:
        try:
            if os.waitpid(pid, os.WNOHANG)[0]:
                break
        except OSError:
            break
        time.sleep(0.05)
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass


def _start(argv, **options):
    """Popen argv in a session of its own; on Windows in a job object of its own (process.job), without a
    console window."""
    if not portable.WINDOWS:
        return subprocess.Popen(argv, start_new_session=True, **options)
    # Kill on close: a server its host ends at once (no time to stop a call) takes the call's command with it.
    job = portable.job(kill_on_close=True)
    try:
        process = job.start(portable.argv(argv), creationflags=portable.NO_WINDOW, **options)
    except BaseException:
        job.close()
        raise
    process.job = job
    portable.text_stdin(process)
    return process


class Runner:
    """Runs one command per call. `command` is the argument list that starts session-dns; the default is this
    package under this interpreter. SESSION_DNS_MCP_COMMAND names another, such as an installed entry that
    follows upgrades."""

    def __init__(self, command=None, env=None, cwd=None, call_timeout=DEFAULT_CALL_TIMEOUT, read_only=False,
                 self_ref=None, trust_env=False, fixed_self=False):
        self.command = list(command) if command else [
            *portable.python(), "-I", "-B", "-c", _BOOTSTRAP, str(Path(__file__).resolve().parents[1])]
        self.env = dict(os.environ if env is None else env)
        self.cwd = cwd
        self.call_timeout = float(call_timeout)
        self.read_only = read_only
        self.self_ref = self_ref
        # The host names the caller (`mcp call --self`), and nothing in the call's arguments may name another.
        self.fixed_self = bool(fixed_self and self_ref)
        self.running = None  # the command of the call in flight, for whoever has to end it
        if not trust_env:
            # A long-lived server's own environment names whoever started it, not who calls it.
            for variable in identity.SELF_VARIABLES:
                self.env.pop(variable, None)

    def tools(self):
        return [tool for tool in TOOLS if not self.read_only or tool["name"] in _READ_TOOLS]

    def call(self, tool, arguments, caller=None):
        """Returns (text, is_error)."""
        if not isinstance(arguments, dict):
            raise Error("invalid_argument", "Tool arguments must be an object.")
        if self.read_only and tool not in _READ_TOOLS:
            raise Error("read_only", f"This server is read-only: `{tool}` is not available.")
        arguments = dict(arguments)
        known = next((t["inputSchema"]["properties"] for t in TOOLS if t["name"] == tool), None)
        if known is not None:
            unknown = sorted(set(arguments) - set(known))
            if unknown:
                raise Error("invalid_argument", f"{tool} has no argument {', '.join(unknown)}. "
                            f"It takes: {', '.join(known)}.")
        named = arguments.pop("self", None)
        cwd = arguments.pop("cwd", None) if tool == "run" else None
        argv, stdin = command_line(tool, arguments)
        if self.fixed_self and (named is not None or _has_option(argv, "--self")):
            raise Error("invalid_argument", f"The caller of this call is {self.self_ref}, named by the host. "
                        "Leave out self and --self.")
        if stdin is not None and "\0" in stdin:
            raise Error("invalid_argument", "Text cannot contain a NUL character.")
        command = admit(argv, self.read_only)
        who = named or caller or self.self_ref
        if who is not None and not _has_option(argv, "--self") and argv:
            # After the command word: see admit.
            argv = [argv[0], f"--self={identity.native(str(who))}", *argv[1:]] if command else argv
        if cwd is not None and not (isinstance(cwd, str) and os.path.isabs(cwd) and os.path.isdir(cwd)):
            raise Error("invalid_argument", "cwd must be an existing absolute directory.")
        argv = bound(argv, max(1.0, self.call_timeout - _GRACE), command)
        try:
            # Its own session, so that a command stopped at the deadline takes its ssh and session-view
            # children with it; on Windows a job object holds them.
            process = _start([*self.command, *argv], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", env=self.env,
                             cwd=cwd or self.cwd)
        except (OSError, ValueError) as error:
            return f"session-dns: not_started: {error}", True
        self.running = process
        job = getattr(process, "job", None)
        try:
            out, err = process.communicate(stdin if stdin is not None else "", timeout=self.call_timeout)
        except subprocess.TimeoutExpired:
            _stop(process)
            _close_job(job)
            return (f"session-dns: call_timeout: The command was stopped after {self.call_timeout:g} s. It may "
                    "have taken effect: look with `dispatches` or `read` before sending again."), True
        except BaseException:
            if job is not None:
                # Windows: a call that failed while its command ran does not leave the command running.
                _stop(process)
                _close_job(job)
            raise
        finally:
            self.running = None
        warning = None
        # Only a command that gave its answer lets what it started to outlive it (an App Server daemon) go on.
        kept = job.release() if job is not None else None
        if kept is not None:
            # The command's answer stands; only what it started is at risk.
            warning = (f"session-dns: warning: the command finished, but its job could not be let go ({kept}): "
                       "what it started ends when this server ends.")
        done = subprocess.CompletedProcess(process.args, process.returncode, out, err)
        out, err = done.stdout.strip(), done.stderr.strip()
        parts = [part for part in ((err, out) if done.returncode else (out, err)) if part]
        if done.returncode:
            parts.append(f"(exit {done.returncode})")
        text = "\n".join(parts) or "(no output)"
        if len(text) > MAX_OUTPUT:
            text = text[:MAX_OUTPUT] + f"\n[cut at {MAX_OUTPUT} characters; ask for a smaller page]"
        if warning:
            text += "\n" + warning
        # 1 is a refused or failed command and 2 a usage error; `ask` uses 3 and above for answers that are not
        # failures of the call (no reply yet, stalled).
        return text, done.returncode in (1, 2) or done.returncode < 0


def _error(request_id, code, message, data=None):
    error = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


def named_caller(meta, client=None):
    """The caller a request names in its _meta: an explicit session-dns/self, else the session a harness
    reports there (Codex its thread, Antigravity its conversation; a subagent's call carries the subagent's
    own). `client` is the client name from an earlier initialize on the same connection, if any. Claude Code
    reports none: it sets CLAUDE_CODE_SESSION_ID for a server it starts."""
    named = meta.get(META_SELF)
    if isinstance(named, str) and named:
        return named
    info = meta.get(META_CLIENT)
    name = info.get("name") if isinstance(info, dict) else client
    found = None
    thread, conversation = meta.get(CODEX_THREAD), meta.get(AGY_CONVERSATION)
    if isinstance(thread, str) and (CODEX_META in meta or str(name or "").startswith("codex")):
        found = f"codex:{thread}"
    elif isinstance(conversation, str):
        found = f"agy:{conversation}"
    try:
        return str(identity.native(found)) if found else None
    except Error:
        return None


def handle(runner, message, caller=None, client=None):
    """One JSON-RPC message in, its response out; None for a notification or a response. `caller` is who the
    transport says is calling; `client` the client name an earlier initialize gave on this connection."""
    if isinstance(message, list):
        return _error(None, -32600, "Batches are not supported: send one message at a time.")
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _error(None, -32600, "Expected a JSON-RPC 2.0 message.")
    method, request_id = message.get("method"), message.get("id")
    if not isinstance(method, str):
        return None if "result" in message or "error" in message else _error(request_id, -32600, "No method.")
    if "id" not in message:
        return None
    params = message.get("params")
    params = params if isinstance(params, dict) else {}
    meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
    version = meta.get(META_VERSION)
    if version is not None and version not in PROTOCOLS:
        return _error(request_id, UNSUPPORTED_VERSION, "Unsupported protocol version",
                      {"supported": list(PROTOCOLS), "requested": version})
    modern = version in MODERN

    def result(value):
        if modern:
            value = {"resultType": "complete", **value, "_meta": {META_SERVER: SERVER}}
        return {"jsonrpc": "2.0", "id": request_id, "result": value}

    if method == "initialize":
        asked = params.get("protocolVersion")
        return result({
            "protocolVersion": asked if asked in LEGACY else LEGACY[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER,
            "instructions": INSTRUCTIONS,
        })
    if method == "server/discover":
        modern = True
        return result({"supportedVersions": list(PROTOCOLS), "capabilities": {"tools": {}},
                       "instructions": INSTRUCTIONS, "ttlMs": TOOLS_TTL_MS, "cacheScope": "public"})
    if method == "ping":
        return result({})
    if method == "tools/list":
        listing = {"tools": runner.tools()}
        if modern:
            listing.update(ttlMs=TOOLS_TTL_MS, cacheScope="public")
        return result(listing)
    if method == "tools/call":
        name, arguments = params.get("name"), params.get("arguments")
        if not isinstance(name, str) or name not in {tool["name"] for tool in TOOLS}:
            return _error(request_id, -32602, f"Unknown tool: {name}")
        try:
            text, failed = runner.call(name, {} if arguments is None else arguments,
                                       caller=named_caller(meta, client) or caller)
        except Error as error:
            text, failed = f"session-dns: {error.code}: {error.message}", True
        except Exception as error:  # noqa: BLE001 - a call always gets an answer.
            text, failed = f"session-dns: internal_error: {type(error).__name__}: {error}", True
        return result({"content": [{"type": "text", "text": text}], "isError": failed})
    return _error(request_id, -32601, f"Method not found: {method}")


def serve_stdio(runner, source=None, sink=None):
    """Newline-delimited JSON-RPC on standard input and output. Calls run side by side; replies are whole lines."""
    source = sys.stdin.buffer if source is None else source
    sink = sys.stdout.buffer if sink is None else sink
    lock, workers, client = threading.Lock(), [], None

    def answer(reply):
        if reply is not None:
            with lock:
                sink.write(json.dumps(reply, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n")
                sink.flush()

    for line in source:
        if not line.strip():
            continue
        try:
            message = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            answer(_error(None, -32700, "Parse error."))
            continue
        if isinstance(message, dict) and message.get("method") == "initialize":
            info = (message.get("params") or {}).get("clientInfo") if isinstance(message.get("params"), dict) else None
            client = info.get("name") if isinstance(info, dict) and isinstance(info.get("name"), str) else None
        if isinstance(message, dict) and message.get("method") == "tools/call":
            worker = threading.Thread(target=lambda m=message, c=client: answer(handle(runner, m, client=c)),
                                      daemon=True)
            worker.start()
            workers.append(worker)
            workers = [w for w in workers if w.is_alive()]
        else:
            answer(handle(runner, message))
    for worker in workers:
        worker.join()
    return 0


def read_token(path, create=True):
    """The bearer token in a file only its owner reads. A missing file is created with a fresh token."""
    if portable.WINDOWS:
        # Windows keeps no POSIX mode and nothing here reads a file's access list, so whether others can read the
        # token cannot be checked: no token file, and so no HTTP server, there.
        raise Error("unsupported", "The HTTP MCP server and its token file are not offered on Windows, where the "
                    "file's privacy cannot be checked. Harnesses run `session-dns mcp` over standard input/output.")
    path = Path(path).expanduser()
    if not path.exists():
        if not create:
            raise Error("token_missing", f"No token file at {path}.")
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="ascii") as handle_:
            handle_.write(secrets.token_urlsafe(32) + "\n")
    status = path.stat()
    if status.st_mode & 0o077:
        raise Error("token_exposed", f"{path} is readable by others. Run: chmod 600 {shlex.quote(str(path))}")
    token = path.read_text(encoding="ascii").strip()
    if len(token) < 16:
        raise Error("token_short", f"The token in {path} is shorter than 16 characters.")
    return token


def _loopback(host):
    return host in ("127.0.0.1", "::1", "localhost")


def _host_only(value):
    """The host of a Host header or an origin, without port or brackets."""
    value = value.strip().lower()
    if "://" in value:
        value = value.split("://", 1)[1]
    value = value.split("/", 1)[0]
    if value.startswith("["):
        return value[1:].split("]", 1)[0]
    return value.rsplit(":", 1)[0] if value.count(":") == 1 else value


def make_http_server(runner, host, port, token, allowed_hosts=(), log=None):
    """A Streamable HTTP endpoint at /mcp that answers each POST with JSON. It opens no stream of its own."""
    names = {"127.0.0.1", "::1", "localhost", host.lower(), *(name.lower() for name in allowed_hosts)}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "session-dns-mcp"
        sys_version = ""
        # For reading a request and writing its answer, not for the command a call runs.
        timeout = _SOCKET_TIMEOUT

        def log_message(self, *_):  # Requests are logged by `note`, without bodies.
            pass

        def note(self, text):
            if log is not None:
                log(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {self.client_address[0]} {text}")

        def reply(self, status, body=None, headers=()):
            data = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            for name, value in headers:
                self.send_header(name, value)
            if body is not None:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def refuse(self, status, message, headers=()):
            self.note(f"{self.command} {self.path} -> {status} {message}")
            # A refused request's body is not read, so the connection cannot carry another request.
            self.close_connection = True
            self.reply(status, {"error": message}, [*headers, ("Connection", "close")])

        def named(self):
            # A page in a browser can reach a loopback port under a name it controls: only known names pass.
            if _host_only(self.headers.get("Host", "")) not in names:
                self.refuse(403, "host not allowed")
                return False
            origin = self.headers.get("Origin")
            if origin is not None and _host_only(origin) not in names:
                self.refuse(403, "origin not allowed")
                return False
            return True

        def admitted(self):
            if not self.named():
                return False
            given = self.headers.get("Authorization", "")
            if not (given.startswith("Bearer ") and hmac.compare_digest(given[7:].strip().encode(), token.encode())):
                self.refuse(401, "missing or wrong bearer token", [("WWW-Authenticate", "Bearer")])
                return False
            return True

        def do_GET(self):
            if self.path == "/healthz":
                if self.named():
                    self.reply(200, {"ok": True})
            elif self.path.split("?", 1)[0] == ENDPOINT:
                # No server-initiated stream: the specification's answer is 405.
                self.refuse(405, "this endpoint answers POST only", [("Allow", "POST")])
            else:
                self.refuse(404, "not found")

        def do_DELETE(self):
            self.refuse(405, "sessions are not kept", [("Allow", "POST")])

        def do_POST(self):
            if self.path.split("?", 1)[0] != ENDPOINT:
                self.refuse(404, "not found")
                return
            if not self.admitted():
                return
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                self.refuse(411, "Content-Length required")
                return
            if not 0 < length <= MAX_BODY:
                self.refuse(413, f"body must be 1 to {MAX_BODY} bytes")
                return
            try:
                message = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self.reply(400, _error(None, -32700, "Parse error."))
                return
            caller = (self.headers.get(SELF_HEADER) or "").strip() or None
            started = time.monotonic()
            reply = self.mismatch(message) or handle(runner, message, caller)
            if isinstance(message, dict) and message.get("method") == "tools/call":
                params = message.get("params") if isinstance(message.get("params"), dict) else {}
                self.note(f"tools/call {params.get('name')} {time.monotonic() - started:.2f}s")
            if reply is None:
                self.reply(202)
                return
            status = 200
            if "error" in reply:
                code = reply["error"]["code"]
                modern = self.headers.get("MCP-Protocol-Version") in MODERN
                status = 400 if code in (UNSUPPORTED_VERSION, HEADER_MISMATCH, -32600) else (
                    404 if code == -32601 and modern else 200)
            self.reply(status, reply)

        def mismatch(self, item):
            """From 2026-07-28 the headers repeat parts of the body, and a request whose two copies differ is
            refused. Earlier versions send no such headers."""
            stated = self.headers.get("MCP-Protocol-Version")
            if not isinstance(item, dict) or "id" not in item:
                return None
            request_id = item.get("id")
            params = item.get("params") if isinstance(item.get("params"), dict) else {}
            meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
            if stated is not None and stated not in PROTOCOLS:
                return _error(request_id, UNSUPPORTED_VERSION, "Unsupported protocol version",
                              {"supported": list(PROTOCOLS), "requested": stated})
            if stated not in MODERN and meta.get(META_VERSION) not in MODERN:
                return None
            if meta.get(META_VERSION) != stated:
                return _error(request_id, HEADER_MISMATCH, "Header mismatch: MCP-Protocol-Version differs from "
                              "the version in the request body's _meta")
            if self.headers.get("Mcp-Method") != item.get("method"):
                return _error(request_id, HEADER_MISMATCH, "Header mismatch: Mcp-Method is missing or differs "
                              "from the request body's method")
            name = self.headers.get("Mcp-Name")
            if item.get("method") == "tools/call" and name != params.get("name"):
                # Tool names here are plain ASCII, so an encoded header can only be a different name.
                return _error(request_id, HEADER_MISMATCH, "Header mismatch: Mcp-Name is missing or differs "
                              "from the tool name in the request body")
            return None

    class Server(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    if ":" in host:
        import socket
        Server.address_family = socket.AF_INET6
    return Server((host, port), Handler)


def _once(runner, action, tool, source=None, sink=None):
    """`mcp tools` and `mcp call TOOL`: what a server would answer, for a host that registers the tools itself
    and names the caller with --self. Returns the exit status: 0 when an answer was printed."""
    source = sys.stdin if source is None else source
    sink = sys.stdout if sink is None else sink
    if action == "tools":
        json.dump({"tools": runner.tools(), "instructions": INSTRUCTIONS}, sink, ensure_ascii=False)
        sink.write("\n")
        return 0
    if tool not in {known["name"] for known in TOOLS}:
        raise Error("unknown_tool", f"No tool named {tool}. Tools: {', '.join(t['name'] for t in runner.tools())}.")
    try:
        raw = source.read()
        arguments = json.loads(raw) if raw.strip() else {}
    except ValueError:
        raise Error("invalid_argument", "The arguments on standard input are not JSON.") from None
    def ended(number, _frame):
        # The host gave up on this call (a cancelled turn, its own deadline). The command runs in a session
        # of its own and would outlive this process, so end it first.
        process = runner.running
        if process is not None:
            _end(process)
        os._exit(128 + number)

    for name in ("SIGTERM", "SIGHUP", "SIGINT"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), ended)
    try:
        text, failed = runner.call(tool, arguments)
    except Error as error:
        text, failed = f"session-dns: {error.code}: {error.message}", True
    json.dump({"text": text, "isError": failed}, sink, ensure_ascii=False)
    sink.write("\n")
    return 0


def _listen_address(value):
    host, separator, port = value.rpartition(":")
    host = host.strip("[]")
    if not separator or not host or not port.isdigit() or not 0 <= int(port) < 65536:
        raise Error("invalid_argument", "--listen takes HOST:PORT, such as 127.0.0.1:8787 (port 0 picks one).")
    return host, int(port)


def _parser():
    parser = argparse.ArgumentParser(
        prog="session-dns mcp", allow_abbrev=False,
        description="Serve the session-dns commands as MCP tools. Without --listen the server speaks MCP on "
                    "standard input and output, for a harness that starts it per session. With --listen it is "
                    "one HTTP endpoint (/mcp) for every client on this machine, guarded by a bearer token.",
        epilog="examples:\n"
               "  session-dns mcp\n"
               "  session-dns mcp --listen 127.0.0.1:8787\n"
               "  session-dns mcp --listen 127.0.0.1:8787 --read-only --token-file ~/.config/session-dns/view-token\n"
               "  session-dns mcp --print-token\n\n"
               "one call without a server, for a host that registers the tools itself (the DSH bridge plugin):\n"
               "  session-dns mcp tools                      the tool definitions, as JSON\n"
               "  session-dns mcp call send --self dsh:ID    arguments as JSON on standard input; prints\n"
               "                                             {\"text\": ..., \"isError\": ...}",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("action", nargs="?", choices=("tools", "call"), help=argparse.SUPPRESS)
    parser.add_argument("tool", nargs="?", help=argparse.SUPPRESS)
    parser.add_argument("--listen", metavar="HOST:PORT", help="serve HTTP here instead of standard input/output")
    parser.add_argument("--token-file", metavar="FILE",
                        help="bearer token for --listen; created if missing (default: mcp-token beside the registry)")
    parser.add_argument("--print-token", action="store_true",
                        help="print the token file's path, creating the token if missing, and exit")
    parser.add_argument("--allow-host", action="append", default=[], metavar="NAME",
                        help="another Host or Origin name to accept, such as a tailnet name (repeatable)")
    parser.add_argument("--read-only", action="store_true",
                        help="serve only commands that read: no send, spawn, reply or room change")
    parser.add_argument("--self", dest="self_ref", metavar="HARNESS:ID",
                        help="the caller of every call that names none, such as app:<name> for a front-end")
    parser.add_argument("--identity", choices=("env", "none"),
                        help="env: the session variables this server was started with name the caller "
                             "(default without --listen); none: they are dropped (default with --listen)")
    parser.add_argument("--call-timeout", type=float, default=DEFAULT_CALL_TIMEOUT, metavar="SECONDS",
                        help=f"longest one call may run (default: {DEFAULT_CALL_TIMEOUT})")
    parser.add_argument("--db", metavar="FILE", help="registry database of every call")
    parser.add_argument("--host", help="local host name of every call")
    return parser


def main(argv=None):
    from .config import Config
    words = list(sys.argv[1:] if argv is None else argv)
    args = _parser().parse_args(words)
    try:
        if args.action is not None and words[:1] != [args.action]:
            # A launcher decides by this position whether it is starting a server.
            raise Error("usage_error", f"Put {args.action} right after mcp: session-dns mcp {args.action} ...")
        if not args.call_timeout > _GRACE:
            raise Error("invalid_timeout", f"--call-timeout must be more than {_GRACE} seconds.")
        if args.self_ref is not None:
            identity.native(args.self_ref)
        env = dict(os.environ)
        if args.db:
            env["SESSION_DNS_DB"] = str(Path(args.db).expanduser().absolute())
        if args.host:
            env["SESSION_DNS_HOST"] = args.host
        # This server's own setting: the commands it runs, and the sessions they start, do not inherit it.
        named_command = env.pop("SESSION_DNS_MCP_COMMAND", None)
        command = shlex.split(named_command) if named_command else None
        trust_env = (args.identity or ("none" if args.listen else "env")) == "env"
        if args.action is not None:
            if args.listen or args.print_token or (args.action == "call") != (args.tool is not None):
                raise Error("usage_error", "Use `session-dns mcp tools` or `session-dns mcp call TOOL`, without "
                            "--listen or --print-token.")
            # One call in a process of its own: the command runs from this installation, and a named caller
            # replaces whatever session variables the host process carries.
            runner = Runner(env=env, call_timeout=args.call_timeout, read_only=args.read_only,
                            self_ref=args.self_ref, fixed_self=True,
                            trust_env=args.identity == "env" or (args.identity is None and args.self_ref is None))
            return _once(runner, args.action, args.tool)
        runner = Runner(command=command, env=env, call_timeout=args.call_timeout, read_only=args.read_only,
                        self_ref=args.self_ref, trust_env=trust_env)
        token_file = args.token_file or str(Path(Config.from_env(db=args.db).db).parent / "mcp-token")
        if args.print_token:
            read_token(token_file)
            print(Path(token_file).expanduser())
            return 0
        if not args.listen:
            return serve_stdio(runner)
        host, port = _listen_address(args.listen)
        token = read_token(token_file)
        if not _loopback(host):
            print(f"session-dns mcp: listening on {host}, which other machines can reach. Whoever holds the token "
                  "can do what these commands do.", file=sys.stderr)
        server = make_http_server(runner, host, port, token, args.allow_host,
                                  log=lambda line: print(line, file=sys.stderr, flush=True))
    except Error as error:
        print(f"session-dns: {error.code}: {error.message}", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"session-dns: listen_failed: {error}", file=sys.stderr)
        return 1
    bound_host, bound_port = server.server_address[:2]
    shown = f"[{bound_host}]" if ":" in bound_host else bound_host
    print(f"session-dns mcp: http://{shown}:{bound_port}{ENDPOINT} | token file {Path(token_file).expanduser()}"
          f"{' | read-only' if args.read_only else ''}", file=sys.stderr, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
