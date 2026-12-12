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


# A compaction summary is one long text that can quote injected blocks. Remove whole blocks; anything
# private left after that (an unclosed tag, a key) ends the summary there.
_PRIVATE_BLOCK = re.compile(
    r"<(system-reminder|local-command-[\w-]+|command-(?:name|message|args)|task-notification|teammate-message|"
    r"tool_result|thinking|secret|private_key)\b[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL)


class ClaudeAdapter(HarnessAdapter):
    harness = "claude"


def _config_home():
    # Resolved on every call, so a later CLAUDE_CONFIG_DIR is never answered from an earlier one.
    home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    if not home.is_absolute() or ".." in home.parts:
        raise Error("invalid_path", "Claude configuration directory must be an absolute path.")
    return home


def _uid():
    return os.getuid()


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
        for path in [*reversed(home.parents), home]:
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode) and info.st_uid not in (uid, 0):
                raise Error("invalid_path", f"The link {path} on the way to the Claude configuration directory "
                            "belongs to another user.")
        for path in reversed(real.parents):
            if os.lstat(path).st_uid not in (uid, 0):
                raise Error("invalid_path", f"{path}, above the Claude configuration directory, belongs to "
                            "another user.")
        info = os.lstat(real)
    except OSError as exc:
        raise Error("invalid_path", f"Cannot check the Claude configuration directory {home}.") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise Error("invalid_path", f"The Claude configuration directory {real} is not a directory.")
    if info.st_uid != uid:
        raise Error("invalid_path", f"The Claude configuration directory {real} belongs to another user.")
    return real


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
