"""The subagents a member session started, read from its harness's own records for `tree --subagents`.

Subagents are not members: they are never registered and cannot be messaged. This module only reads: a
directory listing, a small metadata file and the two ends of each transcript, never a whole transcript, and
for Codex one query on its state database. A harness whose records cannot be read gives None, so the member
row carries no `subagents` key; a harness that can be read and has none gives an empty list.

state is decided from the records alone:
- done: the transcript's last conversation record ends the agent's work (Claude Code: a final text answer,
  an interruption or the SubagentStop hook record; Codex: task_complete or turn_aborted), or, when the tail
  says nothing newer, the harness marked it finished;
- running: the last record shows work under way (a tool call, a tool result, a prompt) and the transcript
  was written within RUNNING_SECONDS;
- unknown: anything else, such as work under way in a transcript left untouched for longer.
"""

from contextlib import ExitStack
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from urllib.parse import quote

from .adapters import claude
from .models import Error

# Subagents listed per member, newest activity first; the rest are only counted.
LIMIT = 20
# Directory entries looked at per member, so a huge directory costs a bounded listing.
SCAN_LIMIT = 4096
# Bytes read from the start and the end of a transcript.
HEAD_BYTES = 64 << 10
TAIL_BYTES = 128 << 10
META_BYTES = 64 << 10
# Work under way in a transcript written this recently counts as running. A subagent waiting on a long tool
# call (a test run, a build) writes nothing until it returns.
RUNNING_SECONDS = 900
SUMMARY_CHARS = 200
_AGENT = re.compile(r"agent-([A-Za-z0-9_-]{1,128})\.jsonl")
_STATE_DB = re.compile(r"state_(\d{1,6})\.sqlite")
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def subagents(harness, native_id, now=None):
    """{"subagents": [...], "subagents_total": n when more than LIMIT exist}, or None when unreadable."""
    reader = _READERS.get(harness)
    if reader is None:
        return None
    try:
        rows, total = reader(native_id, time.time() if now is None else now)
    except (Error, OSError, sqlite3.Error, ValueError, RuntimeError):
        return None
    result = {"subagents": rows}
    if total > len(rows):
        result["subagents_total"] = total
    return result


def _iso(value):
    """An ISO 8601 UTC time from a Unix time in seconds or milliseconds or an ISO string, else None."""
    try:
        if isinstance(value, bool) or value is None:
            return None
        if isinstance(value, (int, float)):
            stamp = value / 1000 if abs(value) > 100_000_000_000 else value
            moment = datetime.fromtimestamp(stamp, timezone.utc)
        elif isinstance(value, str) and value.strip():
            text = value.strip()
            moment = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text)
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
        else:
            return None
        return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    except (ValueError, OverflowError, OSError):
        return None


def _summary(text):
    """Plain text on one line, at most SUMMARY_CHARS characters, or None."""
    if not isinstance(text, str):
        return None
    text = " ".join(text.split())
    if not text:
        return None
    return text if len(text) <= SUMMARY_CHARS else text[:SUMMARY_CHARS - 1] + "…"


def _regular(fd):
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        raise Error("invalid_path", "Expected a regular file.")


def _ends(name, directory=None):
    """The first line (None when it does not fit HEAD_BYTES), the parsed records of the last TAIL_BYTES and
    the file's status. Lines cut by the window or not JSON objects are left out."""
    fd = os.open(name, _FILE, dir_fd=directory)
    try:
        _regular(fd)
        info = os.fstat(fd)
        head = os.pread(fd, min(HEAD_BYTES, info.st_size), 0)
        start = max(0, info.st_size - TAIL_BYTES)
        tail = os.pread(fd, info.st_size - start, start)
    finally:
        os.close(fd)
    first = None
    if b"\n" in head:
        first = _record(head.split(b"\n", 1)[0])
    lines = tail.split(b"\n")
    if start:
        lines = lines[1:]
    records = [record for record in map(_record, lines) if record is not None]
    return first, records, info


def _record(line):
    try:
        value = json.loads(line)
    except (ValueError, UnicodeDecodeError):
        return None
    return value if isinstance(value, dict) else None


# Claude Code: <config>/projects/<project>/<session>/subagents/agent-<id>.jsonl with agent-<id>.meta.json.

def _claude(native_id, now):
    session = claude._session_id(native_id)
    if not session:
        raise Error("invalid_target", "Expected claude:<UUID>.")
    # The same lookup as the transcript reader: the session's one project directory, links refused.
    with claude._transcript(session) as (_fd, path):
        project = path.parent.name
    real = claude._resolved_home(claude._config_home())
    with ExitStack() as stack:
        def enter(name, parent):
            return stack.enter_context(claude._descriptor(name, claude._DIRECTORY, parent))

        directory = enter(real.anchor, None)
        for component in real.parts[1:]:
            directory = enter(component, directory)
        try:
            for component in ("projects", project, session, "subagents"):
                directory = enter(component, directory)
        except FileNotFoundError:
            return [], 0
        found = []
        with os.scandir(directory) as entries:
            for count, entry in enumerate(entries):
                if count >= SCAN_LIMIT:
                    break
                match = _AGENT.fullmatch(entry.name)
                if not match or not entry.is_file(follow_symlinks=False):
                    continue
                found.append((entry.stat(follow_symlinks=False).st_mtime, match.group(1)))
        found.sort(reverse=True)
        rows = []
        for _mtime, agent in found[:LIMIT]:
            try:
                rows.append(_claude_row(directory, agent, now))
            except (Error, OSError):
                rows.append({"id": agent, "name": None, "type": None, "model": None, "state": "unknown",
                             "started_at": None, "last_active": None, "summary": None})
        return rows, len(found)


def _claude_meta(directory, agent):
    try:
        fd = os.open(f"agent-{agent}.meta.json", _FILE, dir_fd=directory)
    except FileNotFoundError:
        return {}, None
    try:
        _regular(fd)
        mtime = os.fstat(fd).st_mtime
        meta = _record(os.pread(fd, META_BYTES, 0))
    finally:
        os.close(fd)
    return meta or {}, mtime


def _text(value):
    return value if isinstance(value, str) and value.strip() else None


def _claude_row(directory, agent, now):
    meta, meta_mtime = _claude_meta(directory, agent)
    first, records, info = _ends(f"agent-{agent}.jsonl", directory)
    summary = model = None
    last = None
    for record in reversed(records):
        kind = record.get("type")
        message = record.get("message") if isinstance(record.get("message"), dict) else {}
        if kind == "assistant":
            if model is None and _text(message.get("model")) and message["model"] != "<synthetic>":
                model = message["model"]
            if summary is None:
                summary = _summary(claude._summary(record))
        if last is None:
            attachment = record.get("attachment")
            if kind == "attachment" and isinstance(attachment, dict) and attachment.get("hookEvent") == "SubagentStop":
                last = "stopped"
            elif kind in ("assistant", "user"):
                last = record
        if last is not None and summary is not None and model is not None:
            break
    finished = meta.get("finished") is True and (meta_mtime is None or info.st_mtime <= meta_mtime + 2)
    state = _claude_state(last, finished, now - info.st_mtime)
    started = first.get("timestamp") if first else None
    return {"id": agent, "name": _text(meta.get("name")) or _text(meta.get("description")),
            "type": _text(meta.get("agentType")), "model": model or _text(meta.get("model")), "state": state,
            "started_at": _iso(started) or _iso(getattr(info, "st_birthtime", None)),
            "last_active": _iso(info.st_mtime), "summary": summary}


def _claude_state(last, finished, age):
    """See the module's description. last is the newest conversation record of the tail, "stopped" for the
    SubagentStop hook record, or None when the tail holds none."""
    if last == "stopped":
        return "done"
    if isinstance(last, dict):
        message = last.get("message") if isinstance(last.get("message"), dict) else {}
        content = message.get("content")
        blocks = [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []
        kinds = {block.get("type") for block in blocks}
        if last.get("type") == "assistant" and "text" in kinds and "tool_use" not in kinds \
                and message.get("stop_reason") != "tool_use":
            return "done"
        texts = [content] if isinstance(content, str) else [block.get("text") for block in blocks]
        if last.get("type") == "user" and any(isinstance(text, str) and text.startswith(
                "[Request interrupted by user") for text in texts):
            return "done"
    if finished:
        return "done"
    if last is not None and age <= RUNNING_SECONDS:
        return "running"
    return "unknown"


# Codex: the threads a thread spawned, from thread_spawn_edges in CODEX_HOME/state_<n>.sqlite, with the
# state and last answer from the end of each child's rollout file.

def _codex_home():
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
    if not home.is_absolute():
        raise Error("invalid_path", "CODEX_HOME must be an absolute path.")
    return home


def _codex_state_db(home):
    newest = None
    with os.scandir(home) as entries:
        for count, entry in enumerate(entries):
            if count >= SCAN_LIMIT:
                break
            match = _STATE_DB.fullmatch(entry.name)
            if match and entry.is_file(follow_symlinks=False) and (newest is None or int(match.group(1)) > newest[0]):
                newest = (int(match.group(1)), Path(entry.path))
    if newest is None:
        raise Error("not_found", "No Codex state database.")
    return newest[1]


def _codex(native_id, now):
    if not isinstance(native_id, str) or not re.fullmatch(r"[0-9A-Za-z-]{1,64}", native_id):
        raise Error("invalid_target", "Expected codex:<thread ID>.")
    home = _codex_home()
    path = _codex_state_db(home)
    db = sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True, timeout=1)
    try:
        columns = {row[1] for row in db.execute("PRAGMA table_info(threads)")}
        edges = {row[1] for row in db.execute("PRAGMA table_info(thread_spawn_edges)")}
        if not {"id", "rollout_path"} <= columns or not {"parent_thread_id", "child_thread_id"} <= edges:
            raise Error("unsupported", "This Codex state database does not record spawned threads.")

        def column(name):
            return f"t.{name}" if name in columns else "NULL"

        updated = ("COALESCE(t.updated_at_ms, t.updated_at * 1000)" if "updated_at_ms" in columns
                   else column("updated_at"))
        join = ("FROM thread_spawn_edges e JOIN threads t ON t.id = e.child_thread_id "
                "WHERE e.parent_thread_id = ?")
        total = db.execute("SELECT count(*) " + join, (native_id,)).fetchone()[0]
        found = db.execute(
            f"SELECT t.id, {column('agent_nickname')}, {column('agent_role')}, {column('model')}, "
            f"{column('created_at')}, {updated}, t.rollout_path, {column('title')} " + join +
            f" ORDER BY {updated} DESC LIMIT ?", (native_id, LIMIT)).fetchall()
    finally:
        db.close()
    try:
        root = home.resolve(strict=True)
    except (OSError, RuntimeError):
        root = None
    rows = []
    for thread, nickname, role, model, created, updated_at, rollout, title in found:
        row = {"id": thread, "name": _text(nickname) or _text(title), "type": _text(role), "model": _text(model),
               "state": "unknown", "started_at": _iso(created), "last_active": _iso(updated_at), "summary": None}
        try:
            row.update(_codex_rollout(rollout, root, now))
        except (Error, OSError):
            pass
        rows.append(row)
    return rows, total


def _codex_rollout(rollout, root, now):
    """State, summary and last activity from the end of a rollout file inside CODEX_HOME."""
    if not isinstance(rollout, str) or root is None:
        return {}
    path = Path(rollout)
    if not path.is_absolute() or root not in path.resolve(strict=True).parents:
        return {}
    _first, records, info = _ends(str(path))
    last = summary = None
    for record in reversed(records):
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        kind = payload.get("type")
        if record.get("type") == "event_msg" and kind in ("task_complete", "turn_aborted", "task_started"):
            if last is None:
                last = kind
            if summary is None and kind == "task_complete":
                summary = _summary(payload.get("last_agent_message"))
        elif summary is None and record.get("type") == "event_msg" and kind == "agent_message":
            summary = _summary(payload.get("message"))
        if last is not None and summary is not None:
            break
    if last in ("task_complete", "turn_aborted"):
        state = "done"
    elif last == "task_started" and now - info.st_mtime <= RUNNING_SECONDS:
        state = "running"
    else:
        state = "unknown"
    return {"state": state, "summary": summary, "last_active": _iso(info.st_mtime)}


_READERS = {"claude": _claude, "codex": _codex}
