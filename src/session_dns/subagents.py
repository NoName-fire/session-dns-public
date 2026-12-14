"""The subagents a member session started, read from its harness's own records for `tree --subagents`.

Subagents are not members: they are never registered and cannot be messaged. This module only reads: a
directory listing, a small metadata file and the two ends of each transcript, never a whole transcript, for
Codex queries on its state database, and for agy queries on its conversation summary store. A harness whose
records cannot be read gives None, so the member row carries no `subagents` key; a harness that can be read
and has none gives an empty list.

Subagents nest: a subagent can start its own. Each row carries depth (1 for a subagent the member started
itself, 2 for one a depth-1 subagent started, and so on) and parent (the id of the subagent that started it,
null for depth 1). Rows come in tree order: each subagent is followed by the subagents it started, siblings
ordered by the newest activity in their subtrees. At most LIMIT rows are listed per member, and a subagent is
listed only together with its ancestors, so one whose ancestors would not fit is left out and counted. Running
subagents and their ancestors are taken first, so the cap never hides work under way; an ancestor beyond the
SCAN_LIMIT newest records is looked up by its id. `subagents_running` counts the running subagents among all
that were scanned, listed or not; only those active within RUNNING_SECONDS are read to tell.

state is decided from the records alone:
- done: the transcript's last conversation record ends the agent's work (Claude Code: a final text answer,
  an interruption or the SubagentStop hook record; Codex: task_complete or turn_aborted), or, when the tail
  says nothing newer, the harness marked it finished; agy: the conversation is idle or was killed;
- running: the last record shows work under way (a tool call, a tool result, a prompt; agy: its running
  status) and the record was written within RUNNING_SECONDS;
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

from .adapters import agy, claude
from .models import Error

# Subagents listed per member, newest activity first; the rest are only counted.
LIMIT = 20
# Levels below the member that are followed.
MAX_DEPTH = 8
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
_FRACTION = re.compile(r"(?<=:\d\d)\.(\d{1,9})(?=$|[+-])")
_FILE = claude._FILE


def subagents(harness, native_id, now=None):
    """{"subagents": [...], "subagents_running": n, "subagents_total": n when more than LIMIT exist}, or None
    when unreadable."""
    reader = _READERS.get(harness)
    if reader is None:
        return None
    try:
        rows, total, running = reader(native_id, time.time() if now is None else now)
    except (Error, OSError, sqlite3.Error, ValueError, RuntimeError):
        return None
    result = {"subagents": rows, "subagents_running": running}
    if total > len(rows):
        result["subagents_total"] = total
        result["subagents_truncated"] = total - len(rows)
    return result


def _arrange(order, parent_of, depth_of=None, limit=None, first=(), exists=None):
    """Pick at most limit subagents and put them in tree order.

    order lists subagent ids, newest activity first. parent_of(id) gives the id of the subagent that started
    it, or None when the member did. depth_of(id), when given, is the harness's own depth, used for a row
    whose parent is not known. first lists subagents taken before the others (the running ones). exists(id)
    says whether a parent that is not in order (beyond the scan) is a subagent of the member too; it is then
    taken with its children. Returns [(id, parent, depth)]."""
    limit = LIMIT if limit is None else limit
    rank = {agent: index for index, agent in enumerate(order)}

    def known(agent):
        if agent is None:
            return False
        if agent not in rank and exists is not None and exists(agent):
            rank[agent] = len(rank)
        return agent in rank
    parents = {}

    def parent(agent):
        if agent not in parents:
            value = parent_of(agent)
            parents[agent] = value if isinstance(value, str) and value and value != agent else None
        return parents[agent]

    # Each taken subagent's place: the rank of the newest subagent that brought it in, so a subtree sits
    # where its newest activity puts it.
    taken = {}
    for agent in [agent for agent in first if agent in rank] + list(order):
        if len(taken) >= limit:
            break
        if agent in taken:
            continue
        # The subagent with the ancestors not taken yet, so nothing is listed without the rows above it.
        chain, current = [], agent
        while current is not None and current not in taken and current not in chain and len(chain) <= MAX_DEPTH:
            chain.append(current)
            above = parent(current)
            current = above if known(above) else None
        if len(taken) + len(chain) > limit:
            continue
        for member in chain:
            taken[member] = rank[agent]
    chosen = sorted(taken, key=taken.get)
    children = {}
    roots = []
    for agent in chosen:
        above = parent(agent)
        (children.setdefault(above, []) if above in taken else roots).append(agent)
    arranged, placed = [], set()

    def walk(agent, depth):
        if agent in placed:
            return
        placed.add(agent)
        above = parent(agent)
        if depth is None:
            hint = depth_of(agent) if depth_of else None
            depth = hint if isinstance(hint, int) and not isinstance(hint, bool) and hint >= 1 else (
                2 if above is not None else 1)
        arranged.append((agent, above, depth))
        for child in children.get(agent, ()):
            walk(child, depth + 1)

    for agent in roots:
        walk(agent, None)
    # Rows in a loop of parents reach no root; list them rather than lose them.
    for agent in chosen:
        walk(agent, None)
    return arranged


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
            text = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
            # Python before 3.11 takes only 3 or 6 fractional digits; Go writes 1 to 9.
            text = _FRACTION.sub(lambda match: "." + (match.group(1) + "00000")[:6], text, count=1)
            moment = datetime.fromisoformat(text)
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


def _seek_read(fd, size, offset):
    """os.pread for Windows, which has none: these descriptors are not shared, so a seek and a read do."""
    os.lseek(fd, offset, os.SEEK_SET)
    chunks = []
    while size > 0:
        chunk = os.read(fd, size)
        if not chunk:
            break
        chunks.append(chunk)
        size -= len(chunk)
    return b"".join(chunks)


_pread = getattr(os, "pread", _seek_read)


def _regular(fd):
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        raise Error("invalid_path", "Expected a regular file.")


def _ends(name, directory=None):
    """The first line (None when it does not fit HEAD_BYTES), the parsed records of the last TAIL_BYTES and
    the file's status. Lines cut by the window or not JSON objects are left out."""
    fd = claude._open_at(name, _FILE, directory)
    try:
        _regular(fd)
        info = os.fstat(fd)
        head = _pread(fd, min(HEAD_BYTES, info.st_size), 0)
        start = max(0, info.st_size - TAIL_BYTES)
        tail = _pread(fd, info.st_size - start, start)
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
            return [], 0, 0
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
        metas = {}

        def meta(agent):
            if agent not in metas:
                try:
                    metas[agent] = _claude_meta(directory, agent)
                except (Error, OSError):
                    metas[agent] = ({}, None)
            return metas[agent][0]

        built = {}

        def row_of(agent):
            if agent not in built:
                meta(agent)
                try:
                    built[agent] = _claude_row(directory, agent, now, metas[agent])
                except (Error, OSError):
                    built[agent] = {"id": agent, "name": None, "type": None, "model": None, "state": "unknown",
                                    "started_at": None, "last_active": None, "summary": None}
            return built[agent]

        def exists(agent):
            # A parent beyond the scan: its transcript, looked up by name in the same directory.
            name = f"agent-{agent}.jsonl"
            if not _AGENT.fullmatch(name):
                return False
            try:
                info = claude._stat_at(name, directory)
            except OSError:
                return False
            return stat.S_ISREG(info.st_mode)

        # Only a transcript written within RUNNING_SECONDS can be running; those are read to tell.
        running = [agent for mtime, agent in found
                   if now - mtime <= RUNNING_SECONDS and row_of(agent)["state"] == "running"]
        rows = []
        arranged = _arrange([agent for _mtime, agent in found], lambda agent: meta(agent).get("parentAgentId"),
                            lambda agent: meta(agent).get("spawnDepth"), first=running, exists=exists)
        for agent, parent, depth in arranged:
            row = dict(row_of(agent))
            row.update(depth=depth, parent=parent)
            rows.append(row)
        beyond = {agent for agent, _, _ in arranged} - {agent for _mtime, agent in found}
        return rows, len(found) + len(beyond), len(running)


def _claude_meta(directory, agent):
    try:
        fd = claude._open_at(f"agent-{agent}.meta.json", _FILE, directory)
    except FileNotFoundError:
        return {}, None
    try:
        _regular(fd)
        mtime = os.fstat(fd).st_mtime
        meta = _record(_pread(fd, META_BYTES, 0))
    finally:
        os.close(fd)
    return meta or {}, mtime


def _text(value):
    return value if isinstance(value, str) and value.strip() else None


def _claude_row(directory, agent, now, meta=None):
    meta, meta_mtime = _claude_meta(directory, agent) if meta is None else meta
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
        # Every thread below this one, MAX_DEPTH levels at most. A thread reached twice (a loop of edges)
        # keeps its shallowest place.
        tree = ("WITH RECURSIVE below(id, parent, depth) AS ("
                "SELECT child_thread_id, parent_thread_id, 1 FROM thread_spawn_edges WHERE parent_thread_id = ? "
                "UNION SELECT e.child_thread_id, e.parent_thread_id, b.depth + 1 FROM thread_spawn_edges e "
                "JOIN below b ON e.parent_thread_id = b.id WHERE b.depth < ? AND e.child_thread_id != ?), "
                "nearest AS (SELECT id, parent, min(depth) AS depth FROM below GROUP BY id) ")
        join = "FROM nearest n JOIN threads t ON t.id = n.id"
        select = (f"SELECT t.id, n.parent, n.depth, {column('agent_nickname')}, {column('agent_role')}, "
                  f"{column('model')}, {column('created_at')}, {updated}, t.rollout_path, {column('title')} ")
        arguments = (native_id, MAX_DEPTH, native_id)
        total = db.execute(tree + "SELECT count(*) " + join, arguments).fetchone()[0]
        found = db.execute(tree + select + join + f" ORDER BY {updated} DESC, t.id LIMIT ?",
                           (*arguments, SCAN_LIMIT)).fetchall()
        threads = {record[0]: record for record in found}

        def exists(thread):
            # A parent beyond the scan, looked up in the same tree by its id.
            if thread not in threads:
                record = db.execute(tree + select + join + " WHERE n.id = ?", (*arguments, thread)).fetchone()
                if record is None:
                    return False
                threads[thread] = record
            return True

        try:
            root = home.resolve(strict=True)
        except (OSError, RuntimeError):
            root = None
        facts = {}

        def rollout_facts(thread):
            if thread not in facts:
                try:
                    facts[thread] = _codex_rollout(threads[thread][8], root, now)
                except (Error, OSError):
                    facts[thread] = {}
            return facts[thread]

        # Only a rollout written within RUNNING_SECONDS can be running; those are read to tell.
        running = [record[0] for record in found if _fresh(record[8], now)
                   and rollout_facts(record[0]).get("state") == "running"]
        arranged = _arrange([record[0] for record in found], lambda thread: None if threads[thread][1] == native_id
                            else threads[thread][1], lambda thread: threads[thread][2], first=running,
                            exists=exists)
    finally:
        db.close()
    rows = []
    for thread, parent, depth in arranged:
        _id, _parent, _depth, nickname, role, model, created, updated_at, rollout, title = threads[thread]
        row = {"id": thread, "name": _text(nickname) or _text(title), "type": _text(role), "model": _text(model),
               "state": "unknown", "started_at": _iso(created), "last_active": _iso(updated_at), "summary": None}
        row.update(rollout_facts(thread))
        row.update(depth=depth, parent=parent)
        rows.append(row)
    return rows, total, len(running)


def _fresh(path, now):
    """Whether a file was written within RUNNING_SECONDS; False when it cannot be looked at."""
    try:
        return isinstance(path, str) and now - os.stat(path).st_mtime <= RUNNING_SECONDS
    except (OSError, ValueError):
        return False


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


# agy: the conversations a conversation started, from conversation_summaries in the agy CLI's summary store
# (columns parent_conversation_id and nesting_depth). Its status, killed flag and last modification time
# give the state; agy records no model and no start time there.

AGY_SUMMARIES = ".gemini/antigravity-cli/conversation_summaries.db"
_AGY_COLUMNS = {"conversation_id", "parent_conversation_id", "status", "last_modified_time"}


def _agy(native_id, now):
    conversation = agy._conversation_id(native_id)
    if not conversation:
        raise Error("invalid_target", "Expected agy:<conversation ID>.")
    path = Path.home() / AGY_SUMMARIES
    try:
        info = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        raise Error("not_found", "No agy conversation summary store.") from None
    if not stat.S_ISREG(info.st_mode):
        raise Error("invalid_path", "Expected a regular file.")
    db = sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True, timeout=1)
    try:
        columns = {row[1] for row in db.execute("PRAGMA table_info(conversation_summaries)")}
        if not _AGY_COLUMNS <= columns:
            raise Error("unsupported", "This agy summary store does not record parent conversations.")

        def column(name):
            return f"s.{name}" if name in columns else "NULL"

        tree = ("WITH RECURSIVE below(id, parent, depth) AS ("
                "SELECT conversation_id, parent_conversation_id, 1 FROM conversation_summaries "
                "WHERE lower(parent_conversation_id) = ? "
                "UNION SELECT c.conversation_id, c.parent_conversation_id, b.depth + 1 FROM conversation_summaries c "
                "JOIN below b ON lower(c.parent_conversation_id) = lower(b.id) "
                "WHERE b.depth < ? AND lower(c.conversation_id) != ?), "
                "nearest AS (SELECT id, parent, min(depth) AS depth FROM below GROUP BY id) ")
        join = "FROM nearest n JOIN conversation_summaries s ON s.conversation_id = n.id"
        select = (f"SELECT s.conversation_id, n.parent, n.depth, {column('title')}, {column('agent_name')}, "
                  f"s.status, {column('killed')}, s.last_modified_time, {column('preview')} ")
        arguments = (conversation, MAX_DEPTH, conversation)
        total = db.execute(tree + "SELECT count(*) " + join, arguments).fetchone()[0]
        scanned = db.execute(tree + select + join + " ORDER BY s.last_modified_time DESC, s.conversation_id LIMIT ?",
                             (*arguments, SCAN_LIMIT)).fetchall()
        found = {record[0]: record for record in scanned}

        def exists(child):
            # A parent beyond the scan, looked up in the same tree by its id.
            if child not in found:
                record = db.execute(tree + select + join + " WHERE n.id = ?", (*arguments, child)).fetchone()
                if record is None:
                    return False
                found[child] = record
            return True

        def state(child):
            _id, _parent, _depth, _title, _agent, status, killed, modified, _preview = found[child]
            return _agy_state(status, killed, _iso(modified), now)

        running = [record[0] for record in scanned if state(record[0]) == "running"]
        arranged = _arrange([record[0] for record in scanned],
                            lambda child: None if str(found[child][1]).lower() == conversation else found[child][1],
                            lambda child: found[child][2], first=running, exists=exists)
    finally:
        db.close()
    rows = []
    for child, parent, depth in arranged:
        _id, _parent, _depth, title, agent_name, status, killed, modified, preview = found[child]
        last_active = _iso(modified)
        rows.append({"id": child, "name": _text(title) or _text(agent_name), "type": _text(agent_name),
                     "model": None, "state": _agy_state(status, killed, last_active, now), "started_at": None,
                     "last_active": last_active, "summary": _summary(preview), "depth": depth, "parent": parent})
    return rows, total, len(running)


def _agy_state(status, killed, last_active, now):
    """done when killed or idle; running when agy says running and the record changed within RUNNING_SECONDS."""
    if killed not in (None, 0, False, "0", "false", ""):
        return "done"
    if status == "CASCADE_RUN_STATUS_IDLE":
        return "done"
    if status == "CASCADE_RUN_STATUS_RUNNING" and last_active is not None:
        moment = datetime.fromisoformat(last_active.replace("Z", "+00:00")).timestamp()
        if now - moment <= RUNNING_SECONDS:
            return "running"
    return "unknown"


_READERS = {"claude": _claude, "codex": _codex, "agy": _agy}
