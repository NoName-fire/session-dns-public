"""Offline, text-only view of a native Claude Code main conversation, and turns of the sessions session-dns
created headlessly with the claude CLI."""

from contextlib import ExitStack, contextmanager
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
from typing import Optional
import uuid

from .. import portable
from ..models import Error
from ._cli_session import DetachedTurns, result as _result
from .base import child_environment


DEFAULT_BUDGET = 5000
MAX_BYTES = 64 << 20
MAX_LINE = 8 << 20
MAX_ROWS = 200000
MAX_PROJECTS = 4096
_SESSION = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_UUID = re.compile(_SESSION.pattern, re.IGNORECASE)
_DIRECTORY = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
# A transcript or subagent file: never through a link, never waiting on a FIFO, read as bytes.
_FILE = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
         | getattr(os, "O_BINARY", 0))
_CHAIN_TYPES = {"user", "assistant", "system", "progress", "attachment"}
# Claude Code injects these into text blocks. Omit the containing block even for
# incomplete markup so a cut-off wrapper cannot expose its contents.
_PRIVATE_MARKUP = re.compile(
    r"<(?:/?(?:system-reminder|local-command-[\w-]+|command-(?:name|message|args)|"
    r"task-notification|teammate-message|tool_result|thinking|secret|private_key))(?:[\s>/]|$)"
    r"|-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----", re.IGNORECASE)


# A compaction summary is one long text that can quote injected blocks. Remove whole blocks; anything
# private left after that (an unclosed tag, a key) ends the summary there.
_PRIVATE_BLOCK = re.compile(
    r"<(system-reminder|local-command-[\w-]+|command-(?:name|message|args)|task-notification|teammate-message|"
    r"tool_result|thinking|secret|private_key)\b[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL)


CLI_SOURCE = "session-dns.claude-cli"
SPAWN_TIMEOUT = 180
# Relative to the Claude configuration directory: each running Claude Code process (interactive, desktop app or
# claude -p) keeps <pid>.json there with its sessionId. A file can outlive its process, so only a live pid counts.
PROCESSES = "sessions"
MAX_PROCESSES = 4096
# The state an open session's process file reports, for tree --live and status cards. The file and its status
# values are Claude Code's own, unpublished: anything else, and a session no live process has open, says nothing.
PROCESS_SOURCE = "claude-code.process"
_PROCESS_STATES = {"busy": "live:running", "idle": "live:idle", "waiting": "live:blocked"}
def _options(model, effort):
    return [*(["--model", model] if model else []), *(["--effort", effort] if effort else [])]


def _charter(record):
    """The option that appends the member's charter to the system prompt, while its copy is there."""
    path = record.get("charter")
    return ["--append-system-prompt-file", path] if isinstance(path, str) and os.path.isfile(path) else []


def _remove(path):
    try:
        os.unlink(path)
    except OSError:
        pass


class ClaudeAdapter(DetachedTurns):
    """Read any Claude Code session. Sessions session-dns created (spawn) also take queued turns, late notices
    and probes, run as claude -p --resume in the recorded directory, while no other Claude Code process has them
    open. Other sessions get mail as stored mail and a notice from the Stop hook or a front-end, as before."""

    harness = "claude"
    label = "Claude Code"
    supports_spawn = True
    # spawn takes the member's charter and every turn appends it to the system prompt (--append-system-prompt-file),
    # so it survives compaction.
    durable_charter = True
    # A turn's processes do not inherit the lock: hooks and MCP servers may leave daemons that outlive the turn.
    share_lock = False

    def __init__(self, config):
        super().__init__(config, getattr(config, "claude", None))

    def session_supports(self, native_id: str, capability: str) -> bool:
        session = _session_id(native_id)
        if capability in ("send", "late_notice", "probe") and session and self._owned(session):
            # Delivery waits while another Claude Code process has the session open: two writers would fork it.
            return capability == "probe" or (bool(self.executable) and not self._open_elsewhere(session))
        return super().session_supports(native_id, capability)

    def probe(self, native_id: str) -> dict:
        session = _session_id(native_id)
        if not session or not self._owned(session):
            return super().probe(native_id)
        if self.running(session):
            return {"state": "live:running", "source": CLI_SOURCE,
                    "reason": "A session-dns turn is running in this session."}
        reason = "No session-dns turn is running in this session."
        if self._open_elsewhere(session):
            reason += " It is open in another Claude Code process."
        return {"state": "live:idle", "source": CLI_SOURCE, "reason": reason}

    def observe(self, native_id: str, scan: dict):
        """The state of a session session-dns did not create, as the live Claude Code process that has it open
        reports it in its process file, or None when no such process says (see HarnessAdapter.observe). Not a
        probe: wait and the supervisor do not judge a turn's end by it."""
        session = _session_id(native_id)
        if not session or self._owned(session):
            return None
        if "claude.processes" not in scan:
            scan["claude.processes"] = _processes()
        found = [process for process in scan["claude.processes"] or () if process["sessionId"] == session]
        if not found:
            return None
        # Two processes with one session open: the one that changed its status last.
        process = max(found, key=lambda item: item["updated"])
        state = _PROCESS_STATES.get(process["status"])
        if state is None:
            return None
        reason = f"Its Claude Code process ({process['entrypoint'] or 'unknown entry point'}) reports {process['status']}"
        if state == "live:blocked" and process["waitingFor"]:
            reason += f": {process['waitingFor']}"
        return {"state": state, "source": PROCESS_SOURCE, "reason": reason + "."}

    def spawn(
        self, cwd: str, model: Optional[str] = None, effort: Optional[str] = None, *, name: Optional[str] = None,
        charter: Optional[str] = None,
    ) -> dict:
        executable = self._executable()
        # The ID is chosen here, so a spawn that times out still names the session it may have created.
        session = str(uuid.uuid4())
        named = f' as "{name}"' if name else ""
        prompt = (f"This session was created by session-dns{named}. "
                  "Its task arrives in the next message; reply READY only.")
        record = {"cwd": cwd, "model": model, "effort": effort}
        if charter:
            # The session's own copy: turns read it from here whatever happens to the file spawn was given.
            try:
                path = self._states() / f"{session}.charter.md"
                descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with open(descriptor, "w", encoding="utf-8") as file:
                    file.write(charter.rstrip("\n") + "\n")
            except OSError as exc:
                raise Error("bridge_unavailable", f"Could not write the session's charter beside the registry: "
                            f"{exc.strerror or exc}. No session was created.") from exc
            record["charter"] = str(path)
        argv = [executable, "-p", "--session-id", session, *_options(model, effort), *(["-n", name] if name else []),
                *_charter(record), "--output-format", "json", "--", prompt]
        try:
            done = self._run_once(argv, cwd, SPAWN_TIMEOUT, "claude")
        except subprocess.TimeoutExpired as exc:
            self._write_record(session, record)
            raise Error("bridge_timeout", "Claude Code did not finish creating the session.", unconfirmed=True,
                        receipt={"threadId": session}) from exc
        result = _result(done.stdout)
        if done.returncode or result.get("is_error") or result.get("session_id") != session:
            message = ((result.get("result") if result.get("is_error") else None)
                       or (done.stderr or "").strip()[-300:] or f"claude exited with status {done.returncode}.")
            # A first turn that failed after the session was written still leaves a session to keep.
            created = _exists(session)
            if created:
                self._write_record(session, record)
            elif charter:
                _remove(record["charter"])
            raise Error("bridge_failed", str(message), **({"receipt": {"threadId": session}} if created else {}))
        # Later turns run with the directory, model and effort the session was created with.
        self._write_record(session, record)
        return {"status": "created", "threadId": session, **({"model": model} if model else {})}

    def send(self, native_id: str, text: str, *, routing_fd: Optional[int] = None) -> dict:
        session = self._deliverable(native_id)
        if not text.strip():
            raise Error("invalid_argument", "Queued delivery requires a nonempty prompt.")
        self._check(session)
        return self._start(session, text)

    def send_notice(self, native_id: str, *, text: Optional[str] = None, routing_fd: Optional[int] = None) -> dict:
        """As AgyAdapter.send_notice: the runner asks session-dns for the notice due when the turn can start."""
        return self._late_notice(self._deliverable(native_id), text)

    def _deliverable(self, native_id):
        session = _session_id(native_id)
        if not session or not self._owned(session):
            raise Error("unsupported_send", "Queued delivery reaches only Claude Code sessions session-dns created; "
                        "other sessions get stored mail and a notice.")
        return session

    def _turn(self, session, record):
        return [self._executable(), "-p", "--resume", session, *_options(record.get("model"), record.get("effort")),
                *_charter(record), "--output-format", "json", "--", ""]

    def _environment(self):
        return child_environment()

    def _check(self, session):
        self._executable()
        # Our own running turn holds our lock first, so later sends queue.
        if self._open_elsewhere(session):
            raise Error("target_busy", "The Claude Code session is open in another Claude Code process.")

    def _owned(self, session):
        return (self.state / f"{session}.json").is_file()

    def _open_elsewhere(self, session):
        """Whether a Claude Code process other than a session-dns turn has session open now. Reads the
        configuration directory's process files; a file whose process is gone does not count."""
        if self.running(session):
            return False
        processes = _process_files()
        if processes is None:
            # Too many to read: assume it is open rather than risk a second writer.
            return True
        return any(process.get("sessionId") == session and _alive(process.get("pid")) for process in processes)


def _process_files():
    """The parsed process files of the configuration directory, or None when it holds more than MAX_PROCESSES
    entries. A file that cannot be read or parsed is left out, and so is a directory that cannot be read."""
    found = []
    try:
        with os.scandir(_config_home() / PROCESSES) as entries:
            for count, entry in enumerate(entries, 1):
                if count > MAX_PROCESSES:
                    return None
                if not entry.name.endswith(".json") or not entry.is_file(follow_symlinks=False):
                    continue
                try:
                    with open(entry.path, "rb") as file:
                        process = json.loads(file.read(1 << 16))
                except (OSError, ValueError, RecursionError):
                    continue
                if isinstance(process, dict):
                    found.append(process)
    except (OSError, Error):
        return []
    return found


_LABEL = re.compile(r"[A-Za-z0-9][\w .:-]{0,63}")


def _processes():
    """What each live Claude Code process reports about the session it has open: a list of {"sessionId",
    "status", "updated", "entrypoint", "waitingFor"}, or None when the files are too many to read. Only short
    plain words are kept from the file; its paths, names and sockets are never read out."""
    files = _process_files()
    if files is None:
        return None
    found = []
    for process in files:
        session, status = _session_id(process.get("sessionId")), process.get("status")
        if not session or status not in _PROCESS_STATES or not _alive(process.get("pid")):
            continue
        updated = process.get("statusUpdatedAt")
        labels = [value if isinstance(value, str) and _LABEL.fullmatch(value) else None
                  for value in (process.get("entrypoint"), process.get("waitingFor"))]
        found.append({"sessionId": session, "status": status, "entrypoint": labels[0], "waitingFor": labels[1],
                      "updated": updated if isinstance(updated, (int, float)) and not isinstance(updated, bool)
                      else 0})
    return found


def _session_id(value):
    return value.lower() if isinstance(value, str) and _UUID.fullmatch(value) else None


def _alive(pid):
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    # A process that belongs to someone else exists too.
    return portable.alive(pid)


def _exists(session):
    """Whether Claude Code wrote a transcript for session."""
    try:
        return any((_config_home() / "projects").glob(f"*/{session}.jsonl"))
    except (OSError, Error):
        return False


def _config_home():
    # Resolved on every call, so a later CLAUDE_CONFIG_DIR is never answered from an earlier one.
    home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    if not home.is_absolute() or ".." in home.parts:
        raise Error("invalid_path", "Claude configuration directory must be an absolute path.")
    return home


def _uid():
    """This user's ID; None on Windows, where files carry no owner ID to compare."""
    return os.getuid() if hasattr(os, "getuid") else None


def _resolved_home(home):
    """The configuration directory with its links followed once, as Claude Code follows them, so a home kept
    on another volume through a link works. Every link on the way and every ancestor of the result belongs to
    this user or root, and the result is a directory of this user; links below it stay refused by the walk."""
    try:
        real = home.resolve(strict=True)
    except FileNotFoundError as exc:
        raise Error("session_not_found", f"No local main transcript: the Claude configuration directory {home} "
                    "does not exist.") from exc
    except (OSError, RuntimeError) as exc:
        raise Error("invalid_path", f"Cannot resolve the Claude configuration directory {home}.") from exc
    uid = _uid()
    try:
        for path in [*reversed(home.parents), home] if uid is not None else ():
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode) and info.st_uid not in (uid, 0):
                raise Error("invalid_path", f"The link {path} on the way to the Claude configuration directory "
                            "belongs to another user.")
        for path in reversed(real.parents) if uid is not None else ():
            if os.lstat(path).st_uid not in (uid, 0):
                raise Error("invalid_path", f"{path}, above the Claude configuration directory, belongs to "
                            "another user.")
        info = os.lstat(real)
    except OSError as exc:
        raise Error("invalid_path", f"Cannot check the Claude configuration directory {home}.") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise Error("invalid_path", f"The Claude configuration directory {real} is not a directory.")
    if uid is not None and info.st_uid != uid:
        raise Error("invalid_path", f"The Claude configuration directory {real} belongs to another user.")
    return real


@contextmanager
def _descriptor(path, flags, parent=None):
    """A directory opened without following a link at path (relative to the directory parent). Windows opens no
    directory as a descriptor: there it is the checked path, and a link of any kind at it is refused."""
    if portable.WINDOWS:
        yield _directory_path(path, parent)
        return
    fd = os.open(path, flags, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _directory_path(name, parent):
    path = Path(name) if parent is None else parent / name
    info = os.lstat(path)
    if portable.reparse_point(path):
        raise OSError(errno.ELOOP, "A link is refused.", str(path))
    if not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError(errno.ENOTDIR, "Not a directory.", str(path))
    return path


def _open_at(name, flags, parent):
    """os.open(name, flags, dir_fd=parent). On Windows parent is a path from _descriptor; the file is opened
    by path, and refused when name is a link or was replaced while it was opened, or when Windows reached it
    by another path: a folder on the way replaced by a link after it was checked."""
    if not portable.WINDOWS:
        return os.open(name, flags, dir_fd=parent)
    path = Path(name) if parent is None else parent / name
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    try:
        opened, found = os.fstat(fd), os.lstat(path)
        if (portable.reparse_point(path) or (opened.st_dev, opened.st_ino) != (found.st_dev, found.st_ino)
                or not portable.same_opened_path(fd, path)):
            raise OSError(errno.ELOOP, "A link is refused.", str(path))
    except BaseException:
        os.close(fd)
        raise
    return fd


def _stat_at(name, parent):
    """os.stat(name, dir_fd=parent, follow_symlinks=False), with parent from _descriptor."""
    if portable.WINDOWS:
        return os.lstat(Path(name) if parent is None else parent / name)
    return os.stat(name, dir_fd=parent, follow_symlinks=False)


@contextmanager
def _transcript(session):
    # Probe just this basename in immediate project directories. Open directory
    # and file descriptors without following links; never recurse into subagents.
    filename = session + ".jsonl"
    home = _config_home()
    # Links in the home itself are followed once; from the resolved path down, nothing is followed, so a
    # link swapped in after resolution is refused too.
    real = _resolved_home(home)
    try:
        with ExitStack() as stack:
            root = stack.enter_context(_descriptor(real.anchor, _DIRECTORY))
            for component in real.parts[1:]:
                root = stack.enter_context(_descriptor(component, _DIRECTORY, root))
            projects = stack.enter_context(_descriptor("projects", _DIRECTORY, root))
            found = None
            with os.scandir(projects) as entries:
                for count, entry in enumerate(entries, 1):
                    if count > MAX_PROJECTS:
                        raise Error("discovery_limit", "Claude project directory exceeds the lookup limit.")
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    try:
                        with _descriptor(entry.name, _DIRECTORY, projects) as project:
                            fd = _open_at(filename, _FILE, project)
                    except FileNotFoundError:
                        continue
                    stack.callback(os.close, fd)
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        raise Error("invalid_path", "Claude transcript must be a regular file.")
                    if found is not None:
                        raise Error("ambiguous_session",
                                    "The same Claude UUID exists in multiple project directories.")
                    found = (fd, home / "projects" / entry.name / filename)
            if found is None:
                raise FileNotFoundError
            yield found
    except FileNotFoundError as exc:
        raise Error("session_not_found", "No local main transcript for this Claude UUID.") from exc
    except OSError as exc:
        reason = ("Claude transcript path contains a symbolic link." if exc.errno == errno.ELOOP
                  else "Cannot open the local Claude transcript.")
        raise Error("invalid_path", reason) from exc


def _field(value):
    return value if isinstance(value, str) and not re.search(r"[\ud800-\udfff]", value) else ""


def _visible(row, kind):
    if kind not in ("user", "assistant") or any(row.get(key) for key in (
            "isMeta", "isCompactSummary", "isApiErrorMessage", "toolUseResult", "sourceToolAssistantUUID")):
        return ""
    return _text(row, kind)


def _summary(row):
    message = row.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, list):
        content = "\n".join(block.get("text") for block in content
                            if isinstance(block, dict) and block.get("type") == "text" and _field(block.get("text")))
    text = _PRIVATE_BLOCK.sub("", _field(content))
    leak = _PRIVATE_MARKUP.search(text)
    return (text[:leak.start()] if leak else text).strip()


def _text(row, kind):
    message = row.get("message")
    if not isinstance(message, dict) or message.get("role") != kind:
        return ""
    content = message.get("content")
    if isinstance(content, str):
        texts = [content]
    elif isinstance(content, list):
        if kind == "user" and any(isinstance(block, dict) and block.get("type") == "tool_result"
                                  for block in content):
            return ""
        texts = [block.get("text") for block in content if isinstance(block, dict) and block.get("type") == "text"]
    else:
        return ""
    return "\n".join(text for text in texts if _field(text) and not _PRIVATE_MARKUP.search(text))


def history(session):
    """Return the descriptor and visible messages of one main conversation, read from disk now."""
    if not isinstance(session, str) or not _SESSION.fullmatch(session):
        raise Error("invalid_target", "Expected claude:<UUID>.")
    nodes = {}
    parents = set()
    cwd = title = None
    snapshot = hashlib.sha256()
    with _transcript(session) as (fd, path):
        start = os.fstat(fd)
        if start.st_size > MAX_BYTES:
            raise Error("snapshot_limit", "Claude transcript exceeds the 64 MiB snapshot limit.")
        remaining = start.st_size
        with os.fdopen(fd, "rb", closefd=False) as source:
            line = 0
            while remaining:
                line += 1
                raw = source.readline(min(remaining, MAX_LINE + 1))
                if not raw:
                    raise Error("snapshot_changed", "Claude transcript changed while reading.")
                if len(raw) > MAX_LINE or line > MAX_ROWS:
                    raise Error("snapshot_limit", "Claude transcript exceeds a record or row limit.")
                remaining -= len(raw)
                snapshot.update(raw)
                if not raw.strip():
                    continue
                try:
                    row = json.loads(raw)
                except (ValueError, RecursionError) as exc:
                    raise Error("invalid_snapshot",
                                "Claude transcript contains an incomplete or invalid record.") from exc
                if not isinstance(row, dict) or _field(row.get("sessionId")).lower() != session:
                    continue
                if any(row.get(key) for key in ("isSidechain", "teamName", "agentId", "parentToolUseID")):
                    continue
                kind = _field(row.get("type"))
                if kind == "custom-title":
                    name = _field(row.get("customTitle"))
                    if name and not _PRIVATE_MARKUP.search(name):
                        title = name[:256]
                uid = _field(row.get("uuid"))
                if kind not in _CHAIN_TYPES or not _UUID.fullmatch(uid):
                    continue
                uid = uid.lower()
                if uid in nodes:
                    continue
                response = row.get("message")
                response_id = _field(response.get("id")) if isinstance(response, dict) else ""
                eligible = kind in ("user", "assistant") and not row.get("isMeta")
                parent = _field(row.get("parentUuid")).lower()
                # A compaction starts a new chain at a boundary row whose logical parent ends the one before;
                # the summary that follows it is shown as the compaction itself.
                logical = (_field(row.get("logicalParentUuid")).lower() or None
                           if kind == "system" and row.get("subtype") == "compact_boundary" else False)
                summary = _summary(row) if kind == "user" and row.get("isCompactSummary") else None
                nodes[uid] = (parent, line, kind, _field(row.get("timestamp")), _visible(row, kind),
                              _field(row.get("cwd")), response_id, eligible, logical, summary)
                parents.add(parent)
        end = os.fstat(fd)
        if (start.st_size, start.st_mtime_ns) != (end.st_size, end.st_mtime_ns):
            raise Error("snapshot_changed", "Claude transcript changed while reading.")
    if not nodes:
        raise Error("session_not_found", "Transcript has no matching main-session records.")
    # As in the native SDK, choose the latest conversation leaf by file order,
    # following parentUuid through bookkeeping entries. A rewind can leave old
    # sibling branches in the same JSONL file.
    def latest(limit=None, used=()):
        """The latest eligible leaf, of rows before line limit when given."""
        if limit is None:
            leaves, below = nodes.keys() - parents, nodes
        else:
            below = {uid: node for uid, node in nodes.items() if node[1] < limit and uid not in used}
            leaves = below.keys() - {node[0] for node in below.values()}
        tip, visited = None, set()
        for leaf in leaves:
            while leaf in below and leaf not in visited:
                visited.add(leaf)
                if below[leaf][7]:
                    if tip is None or below[leaf][1] > below[tip][1]:
                        tip = leaf
                    break
                leaf = below[leaf][0]
        return tip

    # Walk back from the tip. At a compaction boundary continue with the chain before it: its logical
    # parent, or else the latest leaf written before the boundary. Segments are collected newest first.
    segments, used, boundaries = [], set(), set()
    tip = latest()
    while tip in nodes:
        chain, seen, summary, root = [], set(), None, None
        while tip in nodes and tip not in used:
            if tip in seen:
                raise Error("invalid_snapshot", "Claude transcript contains a parent cycle.")
            seen.add(tip)
            node = nodes[tip]
            if node[5] and not cwd:
                cwd = node[5]
            if node[9] is not None:
                summary = node[9]
            elif node[4]:
                chain.append((node[1], node[2], node[3], node[4], node[6], "message"))
            root = tip
            tip = node[0]
        used |= seen
        boundary = nodes[root] if root is not None else None
        if boundary is None or boundary[8] is False or root in boundaries:
            segments.append(chain)
            break
        boundaries.add(root)
        chain.append((boundary[1], "summary", boundary[3], summary or "", "", "compaction"))
        segments.append(chain)
        logical = boundary[8]
        tip = logical if logical in nodes and logical not in used else latest(boundary[1], used)
        if tip is None:
            segments.append([(boundary[1], "event", None, "[earlier history not in this transcript]", "", "gap")])
            break
    messages = []
    chunks = set()
    shown = set()
    for line, role, stamp, body, response, kind in (entry for chain in reversed(segments) for entry in reversed(chain)):
        if role == "assistant" and response:
            key = (response, body)
            if key in chunks:
                continue
            chunks.add(key)
        if kind == "message":
            # A message the harness kept verbatim across a compaction is listed once.
            key = (role, stamp, body)
            if key in shown:
                continue
            shown.add(key)
        messages.append({"role": role, "text": body, "line": line, "timestamp": stamp or None, "kind": kind})
    info = {"harness": "claude", "session": session, "path": str(path), "cwd": cwd, "title": title,
            "snapshot_sha256": snapshot.hexdigest(), "message_count": len(messages),
            "last_time": messages[-1]["timestamp"] if messages else None}
    return info, messages


def page(action, session, query=None, last=5, budget=None, offset=None, snapshot=None):
    """Answer one session-view style info, read or search request for a Claude conversation."""
    budget = DEFAULT_BUDGET if budget is None else budget
    offset = 0 if offset is None else offset
    if last < 1 or not 256 <= budget <= 64000 or offset < 0:
        raise Error("invalid_argument",
                    "Expected a positive last count, budget 256–64000 and nonnegative offset.")
    if action == "search" and (not query or not query.strip()):
        raise Error("invalid_argument", "A nonempty search string is required.")
    info, messages = history(session)
    if snapshot and snapshot != info["snapshot_sha256"]:
        raise Error("snapshot_changed", "Claude transcript has changed since the previous page.")
    if action == "info":
        return info
    if action == "read":
        selected = messages[-last:]
    else:
        needle = query.casefold()
        selected = [message for message in messages if needle in message["text"].casefold()]
    # Offset and budget count Unicode code points in the concatenated selection.
    output = []
    position = 0
    for message in selected:
        end = position + len(message["text"])
        begin = max(0, offset - position)
        cut = min(len(message["text"]), offset + budget - position)
        if begin < cut:
            output.append({**message, "text": message["text"][begin:cut], "char_offset": begin,
                           "has_more_in_message": cut < len(message["text"])})
        position = end
    result = {**info, "messages" if action == "read" else "matches": output,
              "truncated": position > offset + budget}
    if result["truncated"]:
        paging = ["--budget-chars", str(budget), "--offset", str(offset + budget),
                  "--snapshot", info["snapshot_sha256"]]
        if action == "read":
            paging += ["--last", str(last)]
        # A query that looks like an option has to follow the options.
        target = [f"claude:{session}"] if action == "read" else [f"claude:{session}", query]
        command = [*paging, "--", *target] if query and query.startswith("-") else [*target, *paging]
        result["next_command"] = shlex.join(["session-dns", action, *command])
    return result
