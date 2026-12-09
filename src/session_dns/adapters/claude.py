"""Offline, text-only view of a native Claude Code main conversation."""

from contextlib import ExitStack, contextmanager
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat

from ..models import Error
from .base import HarnessAdapter


DEFAULT_BUDGET = 5000
MAX_BYTES = 64 << 20
MAX_LINE = 8 << 20
MAX_ROWS = 200000
MAX_PROJECTS = 4096
_SESSION = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_UUID = re.compile(_SESSION.pattern, re.IGNORECASE)
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_CHAIN_TYPES = {"user", "assistant", "system", "progress", "attachment"}
# Claude Code injects these into text blocks. Omit the containing block even for
# incomplete markup so a cut-off wrapper cannot expose its contents.
_PRIVATE_MARKUP = re.compile(
    r"<(?:/?(?:system-reminder|local-command-[\w-]+|command-(?:name|message|args)|"
    r"task-notification|teammate-message|tool_result|thinking|secret|private_key))(?:[\s>/]|$)"
    r"|-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----", re.IGNORECASE)


class ClaudeAdapter(HarnessAdapter):
    harness = "claude"


def _config_home():
    # Resolved on every call, so a later CLAUDE_CONFIG_DIR is never answered from an earlier one.
    home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    if not home.is_absolute() or ".." in home.parts:
        raise Error("invalid_path", "Claude configuration directory must be an absolute path.")
    return home


@contextmanager
def _descriptor(path, flags, parent=None):
    fd = os.open(path, flags, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _transcript(session):
    # Probe just this basename in immediate project directories. Open directory
    # and file descriptors without following links; never recurse into subagents.
    filename = session + ".jsonl"
    home = _config_home()
    try:
        with ExitStack() as stack:
            root = stack.enter_context(_descriptor(home.anchor, _DIRECTORY))
            for component in home.parts[1:]:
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
                            fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=project)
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
                nodes[uid] = (parent, line, kind, _field(row.get("timestamp")), _visible(row, kind),
                              _field(row.get("cwd")), response_id, eligible)
                parents.add(parent)
        end = os.fstat(fd)
        if (start.st_size, start.st_mtime_ns) != (end.st_size, end.st_mtime_ns):
            raise Error("snapshot_changed", "Claude transcript changed while reading.")
    if not nodes:
        raise Error("session_not_found", "Transcript has no matching main-session records.")
    # As in the native SDK, choose the latest conversation leaf by file order,
    # following parentUuid through bookkeeping entries. A rewind can leave old
    # sibling branches in the same JSONL file.
    tip = None
    visited = set()
    for leaf in nodes.keys() - parents:
        while leaf in nodes and leaf not in visited:
            visited.add(leaf)
            if nodes[leaf][-1]:
                if tip is None or nodes[leaf][1] > nodes[tip][1]:
                    tip = leaf
                break
            leaf = nodes[leaf][0]
    chain = []
    seen = set()
    while tip in nodes:
        if tip in seen:
            raise Error("invalid_snapshot", "Claude transcript contains a parent cycle.")
        seen.add(tip)
        parent, line, role, stamp, body, directory, response, _eligible = nodes[tip]
        if directory and not cwd:
            cwd = directory
        if body:
            chain.append((line, role, stamp, body, response))
        tip = parent
    messages = []
    chunks = set()
    for line, role, stamp, body, response in reversed(chain):
        if role == "assistant" and response:
            key = (response, body)
            if key in chunks:
                continue
            chunks.add(key)
        messages.append({"role": role, "text": body, "line": line, "timestamp": stamp or None})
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
