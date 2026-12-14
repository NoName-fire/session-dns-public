"""Host-scoped session directory. Public methods return JSON-serializable records."""
import dataclasses
import errno
import hashlib
import inspect
import itertools
import json
import math
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import charter as charters, hosts, identity, opening, portable, reading, remote, scope, worktrees
from .adapters import SessionView, adapters_for
from .adapters.base import HarnessAdapter
from .config import Config, discovery_timeout
from .hosts import herdr_front
from .models import Error, Native
from .store import ACTIVE_MEMBER, NOW, SCHEMA_VERSION, RegistryChanged, Store


_ISO_FRAC = re.compile(r"\.(\d+)(?=[Zz]|[+-]\d{2}:?\d{2}$|$)")
_ACTIVE_WAIT_STATES = frozenset({"live:running"})
_SETTLED_WAIT_STATES = frozenset({"live:idle", "offline", "live:loaded"})
_WAIT_MAX_UNKNOWN_STREAK = 3
_WAIT_DISPATCH_START_GRACE = 2.0
_SEND_KINDS = ("task", "note", "question")
_KINDS = _SEND_KINDS + ("reply", "done", "failed", "settled")
_FORMS = ("auto", "inline", "wake")
_INLINE_LIMIT = 4000
# Put between two messages of one sender that share a queue entry, so that each is handled, not only the last.
_ANOTHER = "[session-dns] Another message from the same sender follows. Handle each message, not only the last."
# ask: its result format, and how much of the target's recent history it reads to find the question.
_ASK_SCHEMA = 1
_AGY_REQUEST = "<USER_REQUEST>"
# tree: its result format, how far back unanswered work counts as in flight, how many items a node lists, and
# how long a queued message may wait before an idle session counts as not having started it.
_TREE_SCHEMA = 1
# `tree` with no REF leaves out a room with no activity for this many days; `tree --all` shows every room.
TREE_QUIET_DAYS = 7
# How long parent @ROOM waits for a staff, audit or parent run of the room that holds its run lock.
TEAM_RUN_WAIT = 10
_IN_FLIGHT_HOURS = 24
_IN_FLIGHT_LIMIT = 5
_QUEUED_GRACE = 60
_QUEUED_WINDOW = 3600
_QUEUED_PROBE_TIMEOUT = 5
_ASK_HISTORY = (60, 20)
_ASK_BUDGET = 64000
_ASK_PAGES = 8
_SUPERVISE_TIMEOUT = 86400.0
# How long a supervisor that cannot observe its target looks for an answer before it says so to the sender.
_UNOBSERVED_GRACE = 900.0
# A target seen only through a front-end: idle this many polls in a row ends its turn, and without having
# been seen working, only once this many seconds passed since delivery (a turn too short to catch).
_HOST_IDLE_POLLS = 2
_HOST_IDLE_GRACE = 20.0
_LIVE = ("live:running", "live:idle", "live:loaded", "live:blocked")
# Ends of a turn after which its unread marker may be cleared: not a timeout, a closed window or a blocked turn.
_READ_ENDS = ("idle", "loaded", "offline")


def _saw_end(waited):
    """Whether a wait saw its targets end: not timed out, not blocked, and observed."""
    return not waited["timed_out"] and all(m.get("observed") is not False and m.get("state") != "blocked"
                                           for m in waited["members"])


def _helper_interval(default):
    """The polling interval of a detached helper: SESSION_DNS_HELPER_INTERVAL (seconds, for tests) or default."""
    try:
        value = float(os.environ.get("SESSION_DNS_HELPER_INTERVAL", ""))
    except ValueError:
        return default
    return value if 0 < value < default else default


# The idempotency key of a spawn's first task is this prefix and the spawn's reservation token; staff's first
# prompt is staff-first:<room>/<alias>:<native id>. A key someone chooses may not start with either, in any case
# (see _user_key).
_FIRST_TASK = "spawn-"
_STAFF_FIRST = "staff-first:"
_RESERVED_KEYS = (_FIRST_TASK, _STAFF_FIRST)
_FIRST_TASK_KEY = re.compile(r"spawn-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
                             r"|staff-first:[^/:]+/[^/:]+:[^:]+(?::again-[0-9]+)?")


def _expect_bound(ref, bound, expected):
    """Refuse a replacement when the alias is no longer bound to the member it was planned against."""
    if expected is None:
        return
    found = {key: (bound or {}).get(key) for key in ("id", "native_id", "role")}
    if found != {key: expected.get(key) for key in ("id", "native_id", "role")}:
        what = (f"now {bound['harness']}:{bound['native_id']} with role {bound.get('role') or 'none'}" if bound
                else "now free")
        raise Error("secretary_conflict" if expected.get("role") == "secretary" else "member_changed",
                    f"{ref} was expected to be member {expected.get('id')} ({expected.get('native_id')}, role "
                    f"{expected.get('role') or 'none'}) and is {what}.", member=ref, held=bound is not None)


def _spawn_task(row):
    """Whether a dispatch is the first task a spawn or a staff run on this machine sent."""
    return bool(_FIRST_TASK_KEY.fullmatch(row["idempotency_key"] or ""))


def _user_key(key):
    """Refuse an idempotency key that would pass for the first task of a spawn or of staff."""
    # Exactly spawn or staff-first too: a broadcast appends ":<recipient>" and the key would start with one.
    if isinstance(key, str) and (key.lower().startswith(_RESERVED_KEYS) or
                                 key.lower() in {prefix.rstrip("-:") for prefix in _RESERVED_KEYS}):
        raise Error("reserved_key", f"Idempotency keys starting with {' or '.join(_RESERVED_KEYS)}, or exactly "
                    f"{' or '.join(prefix.rstrip('-:') for prefix in _RESERVED_KEYS)} (in any case), are reserved "
                    "for the first task of a spawn and of staff. Choose another key.")
    return key


def _routing_wait():
    """Seconds a membership change waits for deliveries in progress: SESSION_DNS_ROUTING_WAIT or 30."""
    try:
        value = float(os.environ.get("SESSION_DNS_ROUTING_WAIT", ""))
    except ValueError:
        return _ROUTING_WAIT
    return value if math.isfinite(value) and value >= 0 else _ROUTING_WAIT


def _scope(foreign):
    """Where the mail check lists comes from, and where a reply goes: facts, not instructions."""
    return ("Mail here is from sessions registered in this machine's registry"
            + (" or on machines registered with session-dns machine add" if foreign else "")
            + ". session-dns reply writes to the same registry; it does not leave these machines.")


def _blocked(seen):
    """Whether an observation shows the target waiting at an approval or a question."""
    return seen.get("adapter") == "live:blocked" or seen.get("host_state") == "blocked"


def _unread_note(row):
    """What a settled mail adds when the message it follows was wake mail its addressee has not read."""
    if _col(row, "form") != "wake" or row["read_at"] is not None:
        return ""
    if row["wake_count"]:
        return f" Message {row['dispatch_id']} is still unread."
    if row["delivery_status"] == "unknown":
        return f" Its notice was not confirmed; message {row['dispatch_id']} is unread."
    return f" No notice reached it; message {row['dispatch_id']} is unread."


def _end_read_work(db, key):
    """Close the tasks and questions the session key names has read from its mail: the turn that read them has
    ended. A Claude Code session's Stop hook is the one sign of that. Unread mail stays open."""
    db.execute(f"UPDATE dispatches SET closed_at=({NOW}) WHERE host=? AND target_harness=? AND target_native_id=? "
               "AND form='wake' AND kind IN ('task','question') AND read_at IS NOT NULL AND closed_at IS NULL", key)


def _backoff(elapsed, interval):
    """Seconds between pulls for a remote dispatch whose target cannot be observed, by its age."""
    return interval if elapsed < 300 else 60.0 if elapsed < 3600 else 300.0


class _Watch:
    """What one watcher has seen of one target, and whether that target's turn has ended.

    An observation is {"adapter": the harness's state or None, "host": a front-end name or None,
    "host_state": what that front-end shows}. The harness decides while it reports a live state. offline only
    proves an end if this watch saw the target live before: a terminal UI may host a thread its app server
    does not load. Otherwise the front-end decides; with neither, the target is unobservable.
    """

    def __init__(self, started, grace, rounds):
        self.started, self.grace, self.rounds = started, grace, rounds
        self.live = self.working = self.blocked = self.shown = False
        self.idle = self.settled = 0

    def see(self, seen, now):
        """Return ("idle"|"loaded"|"offline"|"gone", host or None) for an end, "unobservable", or None."""
        adapter, host, state = seen.get("adapter"), seen.get("host"), seen.get("host_state")
        if state in ("working", "idle", "blocked"):
            self.shown = True
        elif state == "gone" and not self.shown:
            # Closed before this watch ever saw it: the session may have ended before the message.
            host = state = None
        if adapter in _LIVE:
            self.live = True
        if adapter == "mailbox":
            # An application mailbox never runs a turn: it is at rest from the start.
            return "mailbox", None
        if adapter == "live:blocked":
            # Waiting at an approval or question inside a turn: not an end, and the turn was seen working.
            self.working, self.idle, self.settled = True, 0, 0
            return None
        if adapter == "live:running" or state == "working":
            self.working, self.idle, self.settled = True, 0, 0
            return None
        if adapter in ("live:idle", "live:loaded"):
            self.idle = 0
            if self.working or now - self.started >= self.grace:
                self.settled += 1
                if self.settled >= self.rounds:
                    return adapter.removeprefix("live:"), None
            return None
        if state == "gone":
            return "gone", host
        if state == "blocked":
            self.idle = self.settled = 0
            return None
        if state == "idle":
            self.settled = 0
            self.idle += 1
            if self.idle >= _HOST_IDLE_POLLS and (self.working or now - self.started >= _HOST_IDLE_GRACE):
                return "idle", host
            return None
        self.idle = 0
        if adapter == "offline" and self.live:
            self.settled += 1
            return ("offline", None) if self.settled >= self.rounds else None
        self.settled = 0
        return "unobservable"
# A deferred notice waits for a busy target this long, checking every few seconds.
_WAKE_TIMEOUT = 6 * 3600.0
_WAKE_INTERVAL = 5.0
_WAKE_ADAPTER_PAUSE = 60.0
_UNREAD = "host=? AND target_harness=? AND target_native_id=? AND form='wake' AND read_at IS NULL"
# How many members' transcripts one command reads at a time.
_WARM_WORKERS = 10
# How long join, parent, leave, group archive and spawn's registration wait for deliveries in progress.
_ROUTING_WAIT = 30.0
# How many characters of a message's first line check --brief shows.
_HEADER_LINE = 100
# Kinds that answer a message or end a piece of work. Their text must never be lost to a refused queue.
_ANSWERS = ("reply", "done", "failed", "settled")


# Arrival, the one test report routing, tree and digest share. A letter has arrived when it is stored in its
# addressee's mailbox on this machine, whether or not the notice worked (wake mail, which check reads), when a
# harness queued its text (inline), when it waits in this machine's outbox for the other machine to fetch, or
# when the other machine accepted it (remote with that machine's receipt: queued, completed or stored; an answer
# it accepted is always kept there, as wake mail when its notice failed). It has not arrived when the other
# machine refused it or the send failed before storing, and not yet while its delivery is pending or unconfirmed.
# A report record (form record) reaches nobody.
def arrived(row):
    """Whether a dispatch row arrived (see above). The SQL twin is _arrival."""
    form, status = row["form"], row["delivery_status"]
    if form == "wake":
        return True
    if form == "inline":
        return status in ("queued", "completed")
    if form == "outbox":
        return status in ("stored", "fetched")
    if form == "remote":
        return _col(row, "remote_dispatch_id") is not None and (status in ("queued", "completed", "stored")
                                                                 or row["kind"] in _ANSWERS)
    return False


def _arrival(alias="", version=SCHEMA_VERSION, here=False):
    """arrived() as an SQL condition on the dispatch named alias. here: only letters to a session on this
    machine (wake and inline), which is what a session received. Registries before version 4 have no other
    machines."""
    a = f"{alias}." if alias else ""
    local = f"({a}form='wake' OR ({a}form='inline' AND {a}delivery_status IN ('queued','completed'))"
    if here or version < 4:
        return local + ")"
    answers = ",".join(f"'{kind}'" for kind in _ANSWERS)
    return (local + f" OR ({a}form='outbox' AND {a}delivery_status IN ('stored','fetched'))"
            f" OR ({a}form='remote' AND {a}remote_dispatch_id IS NOT NULL"
            f" AND ({a}delivery_status IN ('queued','completed','stored') OR {a}kind IN ({answers}))))")
# A delivered notice announces all unread mail. Notes count in it but never record a notice.
# A note prompts only when it is the first message of a spawn or of staff, sent to start the member's first turn:
# their keys use prefixes no user key may take, so the ledger tells them apart without a column of their own.
_PROMPTS = "(kind!='note' OR idempotency_key LIKE 'spawn-%' OR idempotency_key LIKE 'staff-first:%')"
_COUNT_NOTICE = (f"UPDATE dispatches SET wake_count=wake_count+1,woken_at=({NOW}) "
                 f"WHERE {_UNREAD} AND {_PROMPTS}")
# The detached supervisor imports this package from the same source tree as its parent.
_SUPERVISOR = ("import sys; sys.path.insert(0, sys.argv[1]); "
               "from session_dns.service import _supervise_main; sys.exit(_supervise_main())")
_WAKER = ("import sys; sys.path.insert(0, sys.argv[1]); "
          "from session_dns.service import _wake_main; sys.exit(_wake_main())")
_FOLLOWER = ("import sys; sys.path.insert(0, sys.argv[1]); "
             "from session_dns.service import _follow_main; sys.exit(_follow_main())")
_MARKER = ("import sys; sys.path.insert(0, sys.argv[1]); "
           "from session_dns.service import _mark_main; sys.exit(_mark_main())")
# What this build understands, as `version` reports it. Another machine needs the remote features.
# teams: staff, audit, digest, charter, spawn --worktree/--base/--charter, send @room, check --brief/--id.
FEATURES = ("mailbox", "front-end-hosts", "remote-send", "outbox", "remote-spawn", "teams", "mcp")
_REMOTE_FEATURES = ("remote-send", "outbox", "remote-spawn")
# Commands `on MACHINE --` may run there.
_REMOTE_READABLE = ("status", "tree", "read", "search", "resolve", "whoami", "dispatches", "inbox", "digest",
                    "charter")
# A harness name another machine is asked to spawn; that machine decides whether it has it.
_REMOTE_HARNESS = re.compile(r"[a-z][a-z0-9-]{0,31}")
_MACHINE_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
# A remote dispatch is followed by pulling that machine's outbox this often, for at most a day.
_FOLLOW_INTERVAL = 15.0
_FOLLOW_FAILURES = 20
_USER_REQUEST = re.compile(r"<USER_REQUEST>\s*(.*?)\s*(?:</USER_REQUEST>|$)", re.DOTALL)
_WRAPPER_BLOCK = re.compile(
    r"<(?:ADDITIONAL_METADATA|CONTEXT_SUMMARY)>.*?(?:</(?:ADDITIONAL_METADATA|CONTEXT_SUMMARY)>|$)",
    re.DOTALL,
)
_WRAPPER_TAG = re.compile(r"</?(?:USER_REQUEST|ADDITIONAL_METADATA|CONTEXT_SUMMARY|SYSTEM_MESSAGE)>")
_EMPTY_VIEW_QUERY = re.compile(
    r"(?:(?:(?:codex|dsh|kimi|agy):|dsh-session-)?(?:session-)?/?\s*"
    r"|(?:codex://threads/|conversation://)/*(?:[?#].*)?)", re.DOTALL,
)
_DISCOVERY_ERRORS = {
    "session_view_timeout": "The search timed out.",
    "session_view_unavailable": "The session-view executable is unavailable.",
    "session_view_invalid_output": "The search returned invalid output.",
    "session_view_failed": "The search failed.",
    "session_not_found": "The search could not resolve a session.",
    "ambiguous_session": "The search returned an ambiguity error.",
}


def _clean_snippet(value):
    text = str(value)
    match = _USER_REQUEST.search(text)
    if match and match.group(1).strip():
        text = match.group(1)
    else:
        text = _WRAPPER_BLOCK.sub(" ", text)
        text = _WRAPPER_TAG.sub(" ", text)
    return " ".join(text.split())[:160]


def _target(member):
    return f"{member['harness']}:{member['native_id']}"


def _shown(frontend, where):
    """A front-end name plus the pane or terminal that shows a session."""
    place = where.get("pane_id") or where.get("terminal") or where.get("terminal_handle")
    return f"{frontend} {place}" if place else frontend


def _page(budget, offset, snapshot):
    # Continuation options of the in-process Claude Code reader. Other readers never see them.
    page = {"budget": budget, "offset": offset, "snapshot": snapshot}
    return {key: value for key, value in page.items() if value is not None}


def _attach_subagents(roots, members, nodes):
    """Add the subagents of each member shown in roots, read only from the harness's own records."""
    from . import subagents

    shown, pending = set(), list(roots)
    while pending:
        node = pending.pop()
        shown.add(node.get("id"))
        pending.extend(node["children"])
    for m in members:
        if m["id"] in shown:
            found = subagents.subagents(m["harness"], m["native_id"])
            if found is not None:
                nodes[m["id"]].update(found)


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _require_text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise Error("empty_input", f"{label} must contain text.")
    return value


def _notice(count, senders, number=1):
    """The one-line mail notice. A later notice for the same unread mail carries its number, because
    Claude Code drops an identical message repeated within a short time."""
    names = ", ".join(senders[:3]) + (f" and {len(senders) - 3} more" if len(senders) > 3 else "")
    return (f"[session-dns] {count} new message(s) from {names or 'terminal'}. "
            "Run `session-dns check` to read and handle them." + (f" (notice #{number})" if number > 1 else ""))


def _prompts(row):
    """Whether unread mail asks for a notice: anything but a note, and a spawn's or staff's first note (_PROMPTS)."""
    key = (row["idempotency_key"] or "").lower()
    return row["kind"] != "note" or key.startswith(("spawn-", "staff-first:"))


def _notice_number(rows):
    """Number of the next notice for these unread rows: one more than any of them has had."""
    return 1 + max([row["wake_count"] or 0 for row in rows if _prompts(row)] or [0])


# How many of a target's newest notices are compared with its queue. Older ones started long ago.
_NOTICE_ROWS = 100


def _edits_queue(adapter):
    """Whether the adapter can read and edit the queue entries session-dns made. `is True`: only an adapter
    that declares it, not any object that answers every attribute."""
    return getattr(adapter, "supports_queue_edit", False) is True


def _late(adapter, native_id):
    """Whether the adapter holds a notice for this session itself and asks for its text when the turn can start."""
    return _can(adapter, native_id, "late_notice") is True


def _can(adapter, native_id, capability):
    """Whether adapter can use capability ("send", "late_notice", "probe") for this one session now. A harness
    adapter answers per session (HarnessAdapter.session_supports); any other object is judged by its class flag,
    as before."""
    if isinstance(adapter, HarnessAdapter):
        return adapter.session_supports(native_id, capability)
    return getattr(adapter, f"supports_{capability}", False)


def _observed(adapter, native_id, scan):
    """What adapter observes of a session it cannot probe (HarnessAdapter.observe), or None. Never raises."""
    if not isinstance(adapter, HarnessAdapter):
        return None
    try:
        seen = adapter.observe(native_id, scan)
    except Exception:  # noqa: BLE001 - an observation is best effort.
        return None
    return seen if isinstance(seen, dict) and seen.get("state") in _LIVE else None


# What a front-end shows, in the words of tree --live states.
_SHOWN_STATES = {"working": "live:running", "idle": "live:idle", "blocked": "live:blocked"}


def _host_state(located):
    """The state the first front-end that located a session shows in that answer, or None."""
    for host, where in located:
        try:
            state = _SHOWN_STATES.get(host.located_state(where))
        except Exception:  # noqa: BLE001 - a host is best effort.
            state = None
        if state:
            return {"state": state, "source": host.name, "reason": f"Shown as {state.removeprefix('live:')} "
                                                                   f"in {host.name}."}
    return None


def _mailbox(adapter):
    """Whether the adapter stands for an application mailbox: mail to it is stored for its application to
    read, and nothing about it is a session (no turn, notice, front-end or transcript)."""
    return getattr(adapter, "mailbox", False) is True


def _accepts_due(function):
    """Whether a host's wake takes the optional due callback. Hosts written before it keep working."""
    try:
        return "due" in inspect.signature(function).parameters
    except (TypeError, ValueError):
        return False


def _col(row, name):
    """A column that older registries read as they are may lack."""
    return row[name] if name in row.keys() else None


@contextmanager
def _sole(path):
    """Hold an exclusive lock file for the life of a single background worker. Yields False if taken."""
    while True:
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            portable.flock(fd, portable.LOCK_EX | portable.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            yield False
            return
        try:
            if os.fstat(fd).st_ino == os.stat(path).st_ino:
                break
        except FileNotFoundError:
            pass
        # Another worker removed this file after we opened it. Lock the current one instead.
        os.close(fd)
    try:
        yield True
    finally:
        portable.close_and_unlink(fd, path)


def _held(path):
    """Whether a worker holds this lock file now."""
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        return False
    try:
        portable.flock(fd, portable.LOCK_EX | portable.LOCK_NB)
        portable.flock(fd, portable.LOCK_UN)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


def _reply_command(dispatch_id):
    return f"session-dns reply {dispatch_id} '<text>'"


def _suggest_directory(value):
    path = scope.normalize(value)
    try:
        path.encode("utf-8")
        # Newer pathlib versions leave a symlink loop unresolved in non-strict mode.
        os.stat(path)
    except UnicodeEncodeError as exc:
        raise Error("invalid_path", "The directory path contains invalid Unicode.") from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise Error("invalid_path", "The directory path contains a symbolic link loop.") from exc
    return path


def _delivered_header(harness, text):
    """The first line of a message session-dns delivered, as the session's record holds it; "" for other text.

    agy records a prompt inside <USER_REQUEST>, followed by metadata of its own; text quoted further down in
    a message is not what session-dns sent.
    """
    if harness == "agy" and text.startswith(_AGY_REQUEST):
        text = text[len(_AGY_REQUEST):].lstrip("\r\n")
    return text.split("\n", 1)[0] if text.startswith("[session-dns]") else ""


def _turn_failure(turn):
    """The harness's own words on why a turn failed, with its error code and hint, or None."""
    error = (turn or {}).get("error")
    if not isinstance(error, dict) or not error.get("message"):
        return None
    text = error["message"].rstrip()
    if error.get("code"):
        text += f" ({error['code']})"
    if error.get("hint"):
        text += f" {error['hint']}"
    return text


def _activity(value):
    try:
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            # DSH/view timestamps are Unix milliseconds. Also accept Unix seconds.
            stamp = value / 1000 if abs(value) > 100_000_000_000 else value
            return datetime.fromtimestamp(stamp, timezone.utc)
        if isinstance(value, str):
            text = value.strip()
            if text.endswith(("Z", "z")):
                text = text[:-1] + "+00:00"
            # Python 3.9 fromisoformat() only accepts 0, 3, or 6 fractional digits.
            text = _ISO_FRAC.sub(lambda m: "." + m.group(1)[:6].ljust(6, "0"), text)
            dt = datetime.fromisoformat(text)
            if dt.tzinfo:
                return dt.astimezone(timezone.utc)
    except (ValueError, OSError, OverflowError):
        pass
    return None


class Service:
    def __init__(self, config, self_ref=None, readonly=False):
        self.config = config
        self.self_ref = self_ref
        self.readonly = readonly
        self._store = None
        self.view = SessionView(config)
        self.adapters = adapters_for(config)
        self.hosts = hosts.enabled(config)
        # Whether opening the registry records the caller's front-end location.
        self.remember = True
        # A detached helper never creates or upgrades the registry; see _helper.
        self.helper = False
        # The clock of the supervisor's and the follower's polls, and the follower's back-off; tests replace them.
        self.clock, self.sleep, self.backoff = time.monotonic, time.sleep, _backoff
        # Transcript facts _warm fetched ahead of the _metadata calls that use them, by (harness, native ID).
        self._fetched = {}

    @property
    def store(self):
        if self._store is None:
            self._store = Store(self.config.db, self.config.host, readonly=self.readonly, upgrade=not self.helper)
            self._remember_location()
        return self._store

    def advice(self):
        """What the adapters this command used advise about their harness's service, without repeats."""
        found = []
        for adapter in self.adapters.values():
            try:
                found.extend(line for line in adapter.advice() if line not in found)
            except Exception:  # Advice is best effort and never fails a command.
                continue
        return found

    def close(self):
        if self._store:
            self._store.close()
            self._store = None

    def _caller(self):
        return identity.caller(self.self_ref)

    def _self(self, required=False):
        caller = self._caller()
        member = self.store.member_by_native(caller.harness, caller.native_id) if caller else None
        if required and not member:
            raise Error("unregistered_self", "Join an active group or select a registered --self.",
                        caller=str(caller) if caller else None)
        return member

    def _reader(self):
        caller = self._caller()
        return identity.reader_scope(caller)

    def group_create(self, name, scopes, description=""):
        name = identity.slug(name)
        roots = scope.scopes(scopes or [])
        if not roots:
            raise Error("missing_scope", "A group needs at least one scope.")
        with self.store.write() as db:
            if any(g["name"] == name for g in self.store.groups()):
                raise Error("group_exists", f"Group {name} already exists.")
            db.execute("INSERT INTO groups(host,name,scopes,description) VALUES(?,?,?,?)",
                       (self.config.host, name, json.dumps(roots), description))
            return self.store.group(name)

    def group_list(self, archived=False):
        return {"groups": self.store.groups(archived)}

    def group_show(self, name):
        with self.store.snapshot():
            return self._group_show(name)

    def _group_show(self, name):
        group = self.store.group(identity.slug(name), archived=True)
        reservations = self.store.db.execute(
            "SELECT alias,token,created_at FROM spawn_reservations WHERE group_id=? ORDER BY alias", (group["id"],))
        return {"group": group, "members": self.store.members(group["id"]),
                "reservations": [dict(row) for row in reservations]}

    def _available(self, group_id, alias=None):
        sql = "SELECT alias FROM spawn_reservations WHERE group_id=?"
        args = [group_id]
        if alias is not None:
            sql += " AND alias=?"
            args.append(alias)
        row = self.store.db.execute(sql, args).fetchone()
        if row:
            raise Error("spawn_reserved", f"Spawn reservation for {row['alias']} is still open. Inspect group show.")

    def group_update(self, name, scopes=None, description=None):
        if scopes is None and description is None:
            raise Error("no_changes", "Provide --scope or --description to update a group.")
        with self.store.write() as db:
            group = self.store.group(identity.slug(name))
            roots = group["scopes"] if scopes is None else scope.scopes(scopes)
            if not roots:
                raise Error("missing_scope", "A group needs at least one scope.")
            if scopes is not None:
                self._available(group["id"])
                for member in self.store.members(group["id"]):
                    scope.narrow(member["scopes"], roots)
            db.execute(f"UPDATE groups SET scopes=?,description=?,updated_at=({NOW}) WHERE id=?",
                       (json.dumps(roots), group["description"] if description is None else description, group["id"]))
            return self.store.group(name)

    def group_archive(self, name):
        with self._membership(), self.store.write() as db:
            group = self.store.group(identity.slug(name))
            self._available(group["id"])
            db.execute(f"UPDATE members SET archived_at=({NOW}),updated_at=({NOW}) "
                       "WHERE group_id=? AND archived_at IS NULL", (group["id"],))
            db.execute(f"UPDATE groups SET archived_at=({NOW}),updated_at=({NOW}) WHERE id=?", (group["id"],))
            return self.store.group(name, archived=True)

    def _retire(self, member):
        self._available(member["group_id"], member["alias"])
        self.store.db.execute(f"UPDATE members SET archived_at=({NOW}),updated_at=({NOW}) WHERE id=?", (member["id"],))

    def _register(self, group, alias, native, role, model, roots, note, replace, move, spawned_by=None,
                  inherit=True):
        by_alias = self.store.member_by_alias(group["id"], alias)
        by_native = self.store.member_by_native(native.harness, native.native_id)
        if by_alias and not replace:
            raise Error("alias_exists", f"{group['name']}/{alias} already exists. Use --replace to retire it.")
        if by_native and (not by_alias or by_native["id"] != by_alias["id"]) and not move:
            raise Error("already_registered", f"{native} is registered as {by_native['group_name']}/{by_native['alias']}.")
        retired = {m["id"]: m for m in (by_alias, by_native) if m}
        if spawned_by is None and inherit:
            # A re-registered session keeps its parent, and a session taking over an alias takes that alias's parent.
            spawned_by = next((m["spawned_by"] for m in (by_native, by_alias) if m and m.get("spawned_by")
                               and not retired.keys() & self._lineage(m["spawned_by"])), None)
        above = self._lineage(spawned_by)
        for old in retired.values():
            self._retire(old)
        self.store.db.execute(
            "INSERT INTO members(group_id,host,alias,harness,native_id,role,model,scopes,spawned_by)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (group["id"], self.config.host, alias, native.harness, native.native_id, role, model, json.dumps(roots),
             spawned_by))
        member = self.store.member_by_native(native.harness, native.native_id)
        for old in retired:
            # Members under the retired binding stay under its successor, except those the successor is under.
            for row in self.store.db.execute(
                    "SELECT id FROM members WHERE spawned_by=? AND archived_at IS NULL", (old,)).fetchall():
                if row["id"] not in above:
                    self.store.db.execute(f"UPDATE members SET spawned_by=?,updated_at=({NOW}) WHERE id=?",
                                          (member["id"], row["id"]))
        if note:
            self._record_note(member, note, None)
            return self.store.member_by_native(native.harness, native.native_id)
        return member

    def _lineage(self, member_id):
        """The ids of an active member and of every active member above it."""
        ids = []
        while member_id is not None and member_id not in ids:
            row = self.store.db.execute(ACTIVE_MEMBER + " AND m.id = ?", (self.config.host, member_id)).fetchone()
            if row is None:
                break
            ids.append(member_id)
            member_id = row["spawned_by"]
        return ids

    def _parent_of(self, parent, group_id, cross_group, *below):
        """The active member REF names as a parent. It may not be one of the members in `below` or under one."""
        record = self._resolve(parent)
        if record["id"] is None:
            raise Error("member_not_found", f"{parent} is not registered. A parent must be a member of a group.")
        if record["group_id"] != group_id and not cross_group:
            raise Error("cross_group", "The parent belongs to another group. Confirm it with --cross-group.")
        if {m["id"] for m in below if m} & set(self._lineage(record["id"])):
            raise Error("parent_cycle", f"{parent} is the session itself or works under it.")
        return record

    def join(self, ref, target="self", role="", model="", scopes=None, note="", replace=False, move=False,
             parent=None, cross_group=False):
        name, alias = identity.qualified(ref)
        native = self._caller() if target == "self" else identity.native(target)
        if not native:
            raise Error("missing_self", "Set --self or supply an explicit harness:id.")
        with self._membership(), self.store.write():
            group = self.store.group(name)
            self._available(group["id"], alias)
            above = None
            if parent is not None:
                above = self._parent_of(parent, group["id"], cross_group,
                                        self.store.member_by_alias(group["id"], alias),
                                        self.store.member_by_native(native.harness, native.native_id))
            member = self._register(group, alias, native, role, model, scope.narrow(scopes, group["scopes"]),
                                    note, replace, move, spawned_by=above["id"] if above else None)
        self._annotate(native)
        return member

    def set_parent(self, ref="self", parent=None, none=False, cross_group=False, dry_run=False, from_ref=None):
        """Put a registered member under another member, or under nobody. @ROOM moves the room's team
        (set_team_parent)."""
        if isinstance(ref, str) and ref.startswith("@"):
            return self.set_team_parent(ref, parent, none=none, dry_run=dry_run, from_ref=from_ref)
        if (parent is None) == (not none):
            raise Error("invalid_parent", "Name the parent, or pass --none to clear it.")
        if dry_run or from_ref is not None:
            raise Error("invalid_argument", "--dry-run and --from are for parent @ROOM.")
        with self._membership(), self.store.write():
            member = self._resolve(ref)
            if member["id"] is None:
                raise Error("member_not_found", "Target is unregistered.")
            above = None if none else self._parent_of(parent, member["group_id"], cross_group, member)
            self.store.db.execute(f"UPDATE members SET spawned_by=?,updated_at=({NOW}) WHERE id=?",
                                  (above["id"] if above else None, member["id"]))
            member = self.store.member_by_native(member["harness"], member["native_id"])
        self._annotate(Native(member["harness"], member["native_id"]))
        return {"member": member, "parent": f"{above['group_name']}/{above['alias']}" if above else None}

    def set_team_parent(self, room, parent=None, none=False, dry_run=False, from_ref=None):
        """Put a room's team under another member (or under nobody).

        The team is the room's active members and everyone below them. Its top level is each active member of the
        room without a parent, or whose parent is not in the team; a member under someone in the team is never
        touched. The upper level being replaced is one session: --from REF, else the team file's under_native,
        else (a file written without under_native) the session at its under now. A top-level member follows the
        team when it has no parent, when its parent has left, or when its parent is that session; any other is
        kept and named with the command that moves it.

        Under the room's run lock (the one staff and audit hold from planning to spawning) and the team file's
        lock: the registry first, then the team file, written from what the registry then holds."""
        from . import staffing
        if (parent is None) == (not none):
            raise Error("invalid_parent", "Name the parent, or pass --none to clear it.")
        room = identity.slug(room[1:] if isinstance(room, str) and room.startswith("@") else room)
        for given, what in ((parent, "The parent"), (from_ref, "--from")):
            if isinstance(given, str) and given.startswith("@"):
                raise Error("invalid_parent", f"{what} {given} is a room; name one member: <room>/<alias>.")
        with self.store.snapshot():
            # The room as found now, by its registry id: the one this command changes once it holds the locks.
            room_id = self.store.group(room)["id"]
        # A room without a team file: no_team at once, creating nothing, unless a first staff of the room holds its
        # run lock and has not written the file yet; then wait for that run as for any other, and look again.
        staffed = self._team_of(staffing, room, absent_ok=True) is not None
        if not staffed and not staffing.room_lock_path(self.config, room).exists():
            self._team_of(staffing, room)
        with ExitStack() as held:
            try:
                held.enter_context(staffing.room_lock(self.config, room, f"parent @{room}", wait=TEAM_RUN_WAIT,
                                                      create=staffed))
            except FileNotFoundError:
                # The run-lock file went away meanwhile: no team file still means no_team.
                self._team_of(staffing, room)
                held.enter_context(staffing.room_lock(self.config, room, f"parent @{room}", wait=TEAM_RUN_WAIT))
            return self._set_team_parent_locked(staffing, room, room_id, parent, none, dry_run, from_ref)

    def _set_team_parent_locked(self, staffing, room, room_id, parent, none, dry_run, from_ref):
        """set_team_parent under the room's run lock."""
        self._team_of(staffing, room)
        with staffing.team_locked(self.config, room) as path:
            if dry_run or self.readonly:
                # The same locks as a change, and the registry read only now that they are held: the plan is a
                # state that existed.
                self.store.reread()
                with self.store.snapshot():
                    team = self._team_of(staffing, room)
                    planned = self._team_parent_plan(staffing, room, team, parent, none, from_ref, room_id)
                return self._team_parent_result(planned, room, True)
            try:
                with self._membership(), self.store.write():
                    team = self._team_of(staffing, room)
                    planned = self._team_parent_plan(staffing, room, team, parent, none, from_ref, room_id)
                    for move in planned["moves"]:
                        self.store.db.execute(f"UPDATE members SET spawned_by=?,updated_at=({NOW}) WHERE id=?",
                                              (planned["target_id"], move["id"]))
            except sqlite3.Error as exc:
                raise Error("registry_error", f"The registry could not be written ({exc}). Nothing changed: no "
                            "member was moved (the registry rolled back) and the team file was not written.",
                            room=room) from exc
            result = self._team_parent_result(planned, room, False)
            if planned["team"] is not None:
                try:
                    staffing.write_team(path, planned["team"])
                except OSError as exc:
                    moved = [m["ref"] for m in result["members"] if m["status"] == "moved"]
                    done = (f"The registry has {len(moved)} member(s) moved under {planned['under'] or 'nobody'} "
                            f"({', '.join(moved)}), but" if moved else "No member needed moving, but")
                    before = planned["previous"]["under"] or "none"
                    raise Error("team_write_failed", f"{done} the team file {path} could not be written: "
                                f"{exc.strerror or exc}. It still records under {before}. "
                                "Run the same command again to write it.", room=room, moved=moved,
                                team_file=str(path)) from exc
        self._annotate(*(Native(*m["native"].split(":", 1)) for m in result["members"] if m["status"] == "moved"))
        return result

    def _team_of(self, staffing, room, absent_ok=False):
        """The room's team file, or no_team: missing (None with absent_ok), unreadable, or with fields of the wrong
        type."""
        path = staffing.team_path(self.config, room)
        try:
            team = staffing.read_team(self.config, room)
        except (OSError, ValueError) as exc:
            raise Error("no_team", f"Room {room}'s team file {path} cannot be read: {exc}.", room=room,
                        team_file=str(path)) from exc
        if team is None:
            if absent_ok:
                return None
            raise Error("no_team", f"Room {room} has no team file: it was never staffed with session-dns staff. To "
                        "put one member under another, use session-dns parent REF PARENT.", room=room)
        problem = None
        if not isinstance(team, dict):
            problem = "it is not a JSON object"
        else:
            records = team.get("members")
            problem = next((f"{key} is not a string" for key in ("under", "under_native")
                            if team.get(key) is not None and not isinstance(team[key], str)), None)
            if problem is None and records is not None and not isinstance(records, dict):
                problem = "members is not an object"
            for alias, record in (records or {}).items() if problem is None else ():
                if not isinstance(record, dict):
                    problem = f"members.{alias} is not an object"
                else:
                    problem = next((f"members.{alias}.{key} is not a string" for key in ("parent", "parent_native")
                                    if record.get(key) is not None and not isinstance(record[key], str)), None)
                if problem:
                    break
        if problem:
            raise Error("no_team", f"Room {room}'s team file {path} cannot be read: {problem}. Fix the file, or move "
                        "it aside and run session-dns staff again.", room=room, team_file=str(path))
        return team

    def _member_row(self, member_id):
        """A member row by id, active or retired, with its room's name and whether it is still active."""
        row = self.store.db.execute(
            "SELECT m.id, m.alias, m.harness, m.native_id, m.archived_at, g.name AS group_name, "
            "g.archived_at AS group_archived_at FROM members m JOIN groups g ON g.id=m.group_id AND g.host=m.host "
            "WHERE m.id=? AND m.host=?", (member_id, self.config.host)).fetchone()
        if row is None:
            return None
        return {"id": row["id"], "ref": f"{row['group_name']}/{row['alias']}",
                "native": f"{row['harness']}:{row['native_id']}",
                "active": row["archived_at"] is None and row["group_archived_at"] is None}

    def _replaced_session(self, staffing, room, team, from_ref, team_ids):
        """(session, label): the upper level being replaced, as one harness:id, or (None, None)."""
        if from_ref is not None:
            found = self._resolve(from_ref)
            if found.get("id") is None:
                known = self.store.db.execute("SELECT 1 FROM members WHERE host=? AND harness=? AND native_id=?",
                                              (self.config.host, found["harness"], found["native_id"])).fetchone()
                if not known:
                    raise Error("member_not_found", f"{from_ref} is not a session the registry knows. --from names "
                                "the upper level being replaced: a member, or the HARNESS:ID of one that left.")
                native = f"{found['harness']}:{found['native_id']}"
                return native, native
            if found["id"] in team_ids:
                raise Error("invalid_parent", f"{found['group_name']}/{found['alias']} is part of the team of room "
                            f"{room}: --from names the upper level being replaced, outside the team.")
            return f"{found['harness']}:{found['native_id']}", f"{found['group_name']}/{found['alias']}"
        if team.get("under_native"):
            return team["under_native"], team.get("under") or team["under_native"]
        if team.get("under"):
            # Written before under_native was kept: the session at that reference now.
            try:
                found = self._resolve(staffing.qualified(team["under"], room))
            except Error:
                found = {}
            if found.get("id") is not None:
                return f"{found['harness']}:{found['native_id']}", f"{found['group_name']}/{found['alias']}"
        return None, None

    def _team_parent_plan(self, staffing, room, team, parent, none, from_ref=None, room_id=None):
        """What parent @ROOM changes, read in the caller's transaction (see set_team_parent). Checks PARENT as
        staff and audit do, and that the room is still the one found before waiting (room_id): the team file was
        already checked to be the current room's."""
        group = self.store.group(room)
        if room_id is not None and group["id"] != room_id:
            raise Error("room_replaced", f"Room {room} was archived and another room named {room} was made while "
                        f"this parent @{room} waited for the room's lock. Nothing changed. Look at the new room "
                        f"(session-dns group show {room}) and run the command again if it is meant for it.",
                        room=room)
        team_ids = staffing.subtree_ids(self, room)
        team_refs = staffing.subtree(self, room)
        above = None
        if not none:
            above = self._resolve(parent)
            if above["id"] is None:
                raise Error("member_not_found", f"{parent} is not a registered member. A team's upper level must be "
                            "a member of a room.")
            ref = f"{above['group_name']}/{above['alias']}"
            if above.get("role") == staffing.SECRETARY:
                raise Error("invalid_parent", f"{ref} is a secretary: it audits a team and has none under it.")
            if ref in team_refs:
                raise Error("invalid_parent", f"{ref} is part of the team of room {room} (its members and everyone "
                            "below them): a team's upper level is outside it.")
        under = f"{above['group_name']}/{above['alias']}" if above else None
        under_native = f"{above['harness']}:{above['native_id']}" if above else None
        target = above["id"] if above else None
        old, old_label = self._replaced_session(staffing, room, team, from_ref, team_ids)
        moves, kept, settled = [], [], []
        for member in self.store.members(group["id"]):
            current = member.get("spawned_by")
            if current is not None and current in team_ids:
                continue  # Under a member of the team: never touched.
            entry = {"id": member["id"], "ref": f"{room}/{member['alias']}", "alias": member["alias"],
                     "native": f"{member['harness']}:{member['native_id']}"}
            above_row = self._member_row(current) if current is not None else None
            if current == target:
                settled.append(entry)
            elif above_row is None or not above_row["active"] or above_row["native"] == old:
                moves.append({**entry, "from": above_row["ref"] if above_row else None,
                              "from_native": above_row["native"] if above_row else None})
            else:
                single = (f"session-dns parent {entry['ref']} {under} --cross-group" if under
                          else f"session-dns parent {entry['ref']} --none")
                whole = f"session-dns parent @{room} {under or '--none'} --from {above_row['ref']}"
                kept.append({**entry, "parent": above_row["ref"], "parent_native": above_row["native"],
                             "move_with": [single, whole]})
        # The team file from what the registry holds after this run: under, and the parent of every top-level
        # member that follows the team (moved now or already there), whether or not the file lists it.
        changed = dict(team)
        if under is None:
            changed.pop("under", None)
            changed.pop("under_native", None)
        else:
            changed["under"], changed["under_native"] = under, under_native
        records = team.get("members") or {}
        members = {alias: dict(record) for alias, record in records.items()}
        for entry in moves + settled:
            record = members.get(entry["alias"])
            if record is None or record.get("native") not in (None, entry["native"]):
                # Not listed, or the record of an earlier holder of the alias: left as it is.
                continue
            record["parent"] = under
            if under_native:
                record["parent_native"] = under_native
            else:
                record.pop("parent_native", None)
        if records:
            changed["members"] = members
        unchanged = {k: v for k, v in team.items() if k != "updated_at"} == \
            {k: v for k, v in changed.items() if k != "updated_at"}
        if unchanged:
            changed = None
        else:
            changed["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        return {"under": under, "under_native": under_native, "target_id": target, "moves": moves, "kept": kept,
                "previous": {"under": staffing.qualified(team.get("under"), room) if team.get("under") else None,
                             "under_native": team.get("under_native")},
                "replaced": {"session": old, "ref": old_label}, "team": changed,
                "path": str(staffing.team_path(self.config, room))}

    @staticmethod
    def _team_parent_result(planned, room, dry_run):
        members = [{"ref": m["ref"], "native": m["native"], "status": "move" if dry_run else "moved",
                    "from": m["from"], "from_native": m["from_native"], "to": planned["under"]}
                   for m in planned["moves"]]
        members += [{"ref": m["ref"], "native": m["native"], "status": "kept", "parent": m["parent"],
                     "parent_native": m["parent_native"],
                     "reason": "its parent is outside the team and is not the upper level being replaced",
                     "move_with": m["move_with"]} for m in planned["kept"]]
        changed = bool(planned["moves"]) or planned["team"] is not None
        status = ("update" if dry_run else "updated") if planned["team"] is not None else "unchanged"
        return {"room": room, "dry_run": dry_run, "under": planned["under"], "under_native": planned["under_native"],
                "previous": planned["previous"], "replaced": planned["replaced"],
                "members": sorted(members, key=lambda m: m["ref"]),
                "team_file": {"path": planned["path"], "status": status}, "changed": changed}

    def resolve(self, ref):
        with self.store.snapshot():
            return self._resolve(ref)

    def _resolve(self, ref):
        if ref == "self":
            return self._self(required=True)
        if ":" in ref:
            self._refuse_remote(ref, "Use `session-dns on MACHINE -- COMMAND` to look at another machine.")
            native = identity.native(ref)
            record = self.store.member_by_native(native.harness, native.native_id)
            return record or {"id": None, "host": self.config.host, "harness": native.harness,
                              "native_id": native.native_id, "group_name": None}
        if "/" in ref:
            name, alias = identity.qualified(ref)
            member = self.store.member_by_alias(self.store.group(name)["id"], alias)
        else:
            alias = identity.slug(ref)
            caller = self._self()
            member = self.store.member_by_alias(caller["group_id"], alias) if caller else None
            if not member:
                rows = self.store.db.execute(
                    "SELECT g.name FROM members m JOIN groups g ON g.id=m.group_id WHERE m.host=? "
                    "AND m.alias=? AND m.archived_at IS NULL AND g.archived_at IS NULL ORDER BY g.name",
                    (self.config.host, alias))
                candidates = [f"{r['name']}/{alias}" for r in rows]
                message = "Bare aliases resolve inside the caller's group. Use group/alias."
                if any(g["name"] == alias for g in self.store.groups()):
                    # A room's name given where a member was expected, as in `tree ROOM`.
                    message += f" {alias} is a room: @{alias} names the whole room."
                raise Error("ambiguous_alias" if len(candidates) > 1 else "alias_not_in_room", message,
                            candidates=candidates)
        if not member:
            raise Error("member_not_found", f"No active member at {ref}.")
        return member

    def leave(self, ref="self"):
        with self._membership(), self.store.write():
            member = self.resolve(ref)
            if member["id"] is None:
                raise Error("member_not_found", "Target is unregistered.")
            self._retire(member)
        self._annotate(Native(member["harness"], member["native_id"]))
        return {"retired": f"{member['group_name']}/{member['alias']}", "id": member["id"]}

    def _record_note(self, member, note, handoff):
        _require_text(note, "Check-in")
        self.store.db.execute("INSERT INTO checkins(member_id,status_note,handoff_note) VALUES(?,?,?)",
                              (member["id"], note, handoff))
        self.store.db.execute(f"UPDATE members SET checked_at=({NOW}),updated_at=({NOW}),"
                              "status_note=?,handoff_note=? WHERE id=?", (note, handoff, member["id"]))

    def checkin(self, note, handoff=None):
        with self.store.write():
            member = self._self(required=True)
            self._record_note(member, note, handoff)
            return self._self(required=True)

    def check_scope(self, paths=None, text=None):
        with self.store.snapshot():
            return self._check_scope(paths, text)

    def _check_scope(self, paths=None, text=None):
        groups = self.store.groups()
        result = scope.evaluate(self._self(), groups, paths, text)
        ids = {g["name"]: g["id"] for g in groups}
        for match in result["matches"]:
            match["teammates"] = [{"alias": m["alias"], "harness": m["harness"], "role": m["role"]}
                                  for m in self.store.members(ids[match["group"]])]
        return result

    def suggest(self, query=None, cwd=None, timeout=15, *, include_subagents=False):
        if not self.readonly:
            reader = Service(self.config, self_ref=self.self_ref, readonly=True)
            reader.view = self.view
            try:
                return reader.suggest(query, cwd, timeout, include_subagents=include_subagents)
            finally:
                reader.close()
        timeout = discovery_timeout(timeout)
        derived = query is None
        if not derived:
            _require_text(query, "Query")
            if query.startswith("--") or "\0" in query:
                raise Error("invalid_argument", "Query cannot start with -- or contain NUL.")
            if _EMPTY_VIEW_QUERY.fullmatch(query):
                raise Error("invalid_argument", "Provide a session ID, prefix or title after the selector.")
        here = _suggest_directory(os.getcwd() if cwd is None else cwd)
        repo = scope.repo_root(here)
        search_root = repo or here
        query = query if query is not None else Path(search_root).name
        all_groups = self.store.groups()
        groups = [g for g in all_groups if any(scope.within(here, r) or (repo and scope.within(r, repo))
                                               for r in g["scopes"])]
        if derived:
            directory = search_root
        else:
            directory = here if cwd is not None else None
        pages, warnings = self._suggest_pages(query, directory, derived, timeout, all_groups, include_subagents)
        heads = set()
        candidates = []
        truncated = False
        for page in pages:
            truncated = truncated or bool(page.get("truncated", False))
            for lineage_group in (page.get("lineage") or {}).get("groups", []):
                if isinstance(lineage_group, dict):
                    heads.update(p for p in lineage_group.get("candidate_heads", []) if isinstance(p, str))
            candidates.extend(page.get("candidates", []))
        deduped = {}
        for item in candidates:
            native = identity.native(f"{item['harness']}:{item['session']}")
            if self.store.member_by_native(native.harness, native.native_id):
                continue
            key = (native.harness, native.native_id)
            existing = deduped.get(key)
            if existing is None or (item.get("path") in heads and existing.get("path") not in heads):
                deduped[key] = item
        return {"cwd": here, "repo_root": repo, "query": query, "groups": groups, "sessions": list(deduped.values()),
                "truncated": truncated, "discovery_complete": not warnings and not truncated, "warnings": warnings}

    @staticmethod
    def _match_suggestion_groups(page, groups):
        candidates = []
        for item in page["candidates"]:
            related = []
            candidate_path = item.get("cwd")
            if candidate_path and os.path.isabs(candidate_path):
                try:
                    path = _suggest_directory(candidate_path)
                except Error as exc:
                    if exc.code != "invalid_path":
                        raise
                    raise Error("session_view_invalid_output", "Invalid candidate directory.") from exc
                related = [g["name"] for g in groups if any(scope.within(path, r) for r in g["scopes"])]
            candidates.append({**item, "matched_groups": related})
        return {**page, "candidates": candidates}

    def _suggest_pages(self, query, directory, derived, timeout, groups, include_subagents):
        pages, warnings = [], []
        deadline = time.monotonic() + timeout

        def find(stage, phrase, cwd, include=include_subagents):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                code, message = "budget_exhausted", "The discovery budget expired before this search started."
            else:
                try:
                    options = {"include_subagents": True} if include else {}
                    page = self.view.find(phrase, cwd=cwd, timeout=remaining, **options)
                    pages.append(self._match_suggestion_groups(page, groups))
                    return None
                except Error as exc:
                    code = exc.code
                    upstream = exc.details.get("session_view_error")
                    if code == "include_subagents_unsupported" and include:
                        warnings.append({"source": "session-view", "stage": stage, "code": code,
                                         "message": "This session-view version rejected --include-subagents. "
                                                    "Retrying with its default discovery behavior if time remains."})
                        return find(stage, phrase, cwd, include=False)
                    if code == "session_view_failed" and upstream == "ARGUMENT" and cwd is not None:
                        code = "cwd_unsupported"
                        message = "This session-view version rejected the directory filter."
                        if not derived:
                            message += " Query-only fallback can include sessions outside the requested directory."
                    elif (not derived and code == "session_view_failed"
                          and upstream in ("ARGUMENT", "EMPTY_QUERY", "MISSING_TARGET", "INVALID_LINK")):
                        raise Error("invalid_argument", "session-view rejected the supplied query.") from exc
                    elif code in _DISCOVERY_ERRORS:
                        message = _DISCOVERY_ERRORS[code]
                    else:
                        raise
            warnings.append({"source": "session-view", "stage": stage, "code": code, "message": message})
            return code

        if derived:
            if query:  # The filesystem root has no basename to discover.
                find("cwd", None, directory)
                if query.startswith("--"):
                    warnings.append({"source": "session-view", "stage": "query", "code": "query_skipped",
                                     "message": "Skipped the directory-name search because it starts with --."})
                else:
                    find("query", query, None)
        elif directory is None:
            find("query", query, None)
        else:
            failure = find("query_cwd", query, directory)
            if failure == "cwd_unsupported":
                find("query", query, None)
        return pages, warnings

    def read(self, ref, last=None, budget=None, offset=None, snapshot=None, outline=False, first=None, start=None,
             count=None, cursor=None, pages=1, compactions=False):
        """Pages of a session's main dialogue: the last messages (default), the outline, the first messages or
        a range from an outline index. A truncated answer carries next_command, a session-dns read command
        for the following page; MACHINE:REF reads on that machine and keeps the prefix in it."""
        sel = reading.selection(outline, first, start, count, last, cursor, offset, snapshot, compactions)
        reading.check_paging(budget, pages)
        with self.store.snapshot():
            destination = self._destination(ref) if ":" in ref else None
        if destination and destination[0] == "remote":
            _, machine, rest = destination
            result = remote.json_call(self.config, machine, ["read", rest, *reading.arguments(sel, budget, pages)],
                                      timeout=120)
            return self._remote_page(result, "read", machine["name"], rest)
        member = self.resolve(ref)
        result = reading.read(self.view, _target(member), sel, budget, pages, scope=self._reader())
        result["ref"] = ref
        if result.get("next"):
            result["next_command"] = reading.command("read", ref, result["next"])
        return result

    @staticmethod
    def _remote_page(result, action, machine, ref):
        """A page another machine read: its continuation runs from here, with the MACHINE: prefix."""
        prefixed = f"{machine}:{ref}"
        result.update(ref=prefixed, machine=machine)
        if isinstance(result.get("next"), list):
            result["next_command"] = reading.command(action, prefixed, result["next"])
        elif isinstance(result.get("next_command"), str):
            # A Claude Code search page names the session natively; prefix that reference.
            words = shlex.split(result["next_command"])
            if words[:2] == ["session-dns", action]:
                native = f"{result.get('harness')}:{result.get('session')}"
                words = [f"{machine}:{word}" if word in (native, ref) else word for word in words]
                result["next_command"] = shlex.join(words)
        return result

    def search(self, ref, query, budget=None, offset=None, snapshot=None):
        _require_text(query, "Query")
        reader = self._reader()
        page = _page(budget, offset, snapshot)
        if not ref.startswith("@"):
            with self.store.snapshot():
                destination = self._destination(ref) if ":" in ref else None
            if destination and destination[0] == "remote":
                _, machine, rest = destination
                args = ["search"]
                for key, flag in (("budget", "--budget-chars"), ("offset", "--offset"), ("snapshot", "--snapshot")):
                    if key in page:
                        args += [flag, str(page[key])]
                result = remote.json_call(self.config, machine, [*args, "--", rest, query], timeout=120)
                for entry in result.get("results", []):
                    if isinstance(entry.get("result"), dict):
                        self._remote_page(entry["result"], "search", machine["name"], rest)
                        entry["target"] = f"{machine['name']}:{entry.get('target')}"
                return result
            member = self.resolve(ref)
            return {"results": [{"target": _target(member),
                                 "result": self.view.search(_target(member), query, scope=reader, **page)}]}
        if page:
            raise Error("invalid_argument", "Continue a page with the session it names, not @GROUP.")
        with self.store.snapshot():
            group = self.store.group(identity.slug(ref[1:]))
            members = self.store.members(group["id"])
        results = []
        for m in members:
            item = {"alias": m["alias"], "target": _target(m)}
            try:
                item["result"] = self.view.search(item["target"], query, scope=reader)
            except Error as exc:
                item["error"] = {"code": exc.code, "message": exc.message, **exc.details}
            results.append(item)
        return {"results": results}

    def _metadata(self, member, reader):
        if member["harness"] == "claude":
            # Never cache Claude Code text, and resolve its configuration directory on every call.
            page = self.view.read(_target(member), last=1)
            messages = page["messages"]
            return {"last_active": page["last_time"],
                    "snippet": _clean_snippet(messages[0]["text"]) if messages else None,
                    "cwd": page.get("cwd"), "path": page.get("path")}
        cached = self._cached_metadata(member)
        if cached is not None:
            return cached
        fetched = self._fetched.pop((member["harness"], member["native_id"]), None)
        if fetched is None:
            fetched = self._fetch_metadata(member, reader)
        elif isinstance(fetched, BaseException):
            raise fetched
        data, stamp = fetched
        if stamp and not self.readonly and member.get("id") is not None:
            path, mtime_ns, size = stamp
            try:
                with self.store.write() as db:
                    db.execute("DELETE FROM metadata_cache WHERE member_id=?", (member["id"],))
                    db.execute("INSERT INTO metadata_cache(path,mtime_ns,size,member_id,data) VALUES(?,?,?,?,?)",
                               (path, mtime_ns, size, member["id"], json.dumps(data)))
            except sqlite3.OperationalError:
                pass
        return data

    def _cached_metadata(self, member):
        """A member's transcript facts from the registry's cache, while its transcript is unchanged and the
        facts are under a minute old."""
        cached = self.store.db.execute("SELECT * FROM metadata_cache WHERE member_id=?", (member["id"],)).fetchone()
        if cached:
            try:
                stat = os.stat(cached["path"])
                data = json.loads(cached["data"])
                age = time.time() - data["fetched_at"]
                if (stat.st_mtime_ns, stat.st_size) == (cached["mtime_ns"], cached["size"]) and 0 <= age < 60:
                    return data
            except OSError:
                pass
        return None

    def _fetch_metadata(self, member, reader):
        """(facts, cache stamp) of a member's transcript from session-view. It does not touch the registry, so
        _warm can run it on another thread. The stamp is None when the facts must not be cached."""
        target = _target(member)
        info = self.view.info(target, scope=reader)
        path = info.get("path")
        stamp = _activity(info.get("last_time")) or _activity(info.get("view_last_time"))
        data = {"last_active": stamp.isoformat() if stamp else None, "fetched_at": time.time()}
        # Where the session works and its record, for tree --live's project and open (see opening).
        data.update(cwd=info.get("cwd"), path=path)
        if not path:
            return data, None
        try:
            before = os.stat(path)
        except OSError:
            return data, None
        try:
            page = self.view.read(target, last=1, scope=reader)
            messages = page.get("messages", [])
            if page.get("path") == path and messages:
                snippet = _clean_snippet(messages[-1].get("text", ""))
                if snippet:
                    data["snippet"] = snippet
        except Error:
            pass
        try:
            after = os.stat(path)
        except OSError:
            return data, None
        unchanged = (before.st_mtime_ns, before.st_size) == (after.st_mtime_ns, after.st_size)
        return data, ((path, after.st_mtime_ns, after.st_size) if unchanged else None)

    def _warm(self, members, reader):
        """Fetch the transcript facts of several members side by side. Each one costs two session-view runs, so
        a command that shows many members waits for the slowest instead of for all of them in turn. The next
        _metadata call for each member uses what was fetched here, once."""
        todo = [m for m in members if m["harness"] != "claude" and m.get("id") is not None
                and self._cached_metadata(m) is None]
        if len(todo) < 2:
            return

        def fetch(member):
            try:
                return self._fetch_metadata(member, reader)
            except BaseException as exc:  # noqa: B902 - raised again by the _metadata call that uses it.
                return exc

        with ThreadPoolExecutor(max_workers=min(_WARM_WORKERS, len(todo))) as pool:
            for member, fetched in zip(todo, pool.map(fetch, todo)):
                self._fetched[(member["harness"], member["native_id"])] = fetched

    def _enrich(self, member, live, reader, probe=None, scan=None):
        """A member's card. live adds the harness's state: probe when given (wait passes what it saw), else
        the adapter's probe, or for a session it cannot probe what it observes (scan is shared by the cards of
        one command)."""
        state = {"state": "unknown", "source": "session-view", "reason": "No recent transcript timestamp."}
        try:
            meta = self._metadata(member, reader)
        except Error as exc:
            meta = {}
            state["reason"] = exc.message
        stamp = _activity(meta.get("last_active"))
        if stamp and 0 <= time.time() - stamp.timestamp() <= 86400:
            state.update(state="recent", reason="Transcript activity within the last 24 hours.")
        if live:
            if probe is None:
                adapter = self.adapters[member["harness"]]
                if not _can(adapter, member["native_id"], "probe"):
                    probe = _observed(adapter, member["native_id"], {} if scan is None else scan)
            if probe is None:
                try:
                    probe = adapter.probe(member["native_id"])
                except Error as exc:
                    probe = {"state": "unknown", "reason": exc.message, "source": member["harness"]}
            if probe["state"] != "unknown":
                state = probe
            else:
                state["probe"] = probe
                state["reason"] += " " + probe["reason"]
        return {**member, **state, "last_active": meta.get("last_active"), "snippet": meta.get("snippet")}

    def _wait_targets(self, refs, command="wait"):
        if isinstance(refs, str):
            refs = [refs]
        purpose = "to wait on" if command == "wait" else f"for {command}"
        if not refs:
            raise Error("no_wait_targets", f"Provide at least one session or @group reference {purpose}.")
        caller = self._self()
        targets = []
        seen = set()
        for ref in refs:
            if ref.startswith("@"):
                group = self.store.group(identity.slug(ref[1:]))
                members = self.store.members(group["id"])
                for member in members:
                    if caller and member["id"] == caller["id"]:
                        continue
                    key = (member["harness"], member["native_id"])
                    if key not in seen:
                        seen.add(key)
                        targets.append(member)
            else:
                self._refuse_remote(ref, None, command=command)
                member = self._resolve(ref)
                key = (member["harness"], member["native_id"])
                if key not in seen:
                    seen.add(key)
                    targets.append(member)
        if not targets:
            raise Error("no_wait_targets", f"No target sessions {purpose}.")
        return targets

    @staticmethod
    def _validate_positive_number(value, code, label):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise Error(code, f"{label} must be a positive number.")
        return float(value)

    @staticmethod
    def _wait_ref_label(member):
        if member.get("group_name") and member.get("alias"):
            return f"{member['group_name']}/{member['alias']}"
        return _target(member)

    def wait(self, refs, mode="all", timeout=1800.0, interval=5.0, start_grace=0.0):
        if mode not in ("all", "any"):
            raise Error("invalid_mode", "Wait mode must be 'all' or 'any'.")
        timeout = self._validate_positive_number(timeout, "invalid_timeout", "--timeout")
        interval = self._validate_positive_number(interval, "invalid_interval", "--interval")
        if isinstance(start_grace, bool) or not isinstance(start_grace, (int, float)) or start_grace < 0:
            raise Error("invalid_grace", "start_grace must be non-negative.")
        start_grace = float(start_grace)

        with self.store.snapshot():
            targets = self._wait_targets(refs)

        # The same end-of-turn rule as the supervisor: the harness while it reports a live state, else the
        # front-ends; offline proves an end only after this wait saw the target live.
        started = time.monotonic()
        deadline = started + timeout
        grace_until = started + min(start_grace, timeout)
        watches = {(m["harness"], m["native_id"]): {"watch": _Watch(started, start_grace, 1), "unknown": 0,
                                                     "shown": False, "probe": None, "end": None} for m in targets}
        settled_keys = set()
        timed_out = False

        while True:
            for member in targets:
                key = (member["harness"], member["native_id"])
                if key in settled_keys:
                    continue
                native = Native(*key)
                entry = watches[key]
                with self.store.snapshot():
                    recorded = {h.name: self._recorded(native, h.name) for h in self.hosts}
                seen = self._observation(native, recorded)
                now = time.monotonic()
                entry["probe"] = seen.get("probe")
                entry["shown"] = entry["shown"] or seen["host"] is not None
                if _blocked(seen):
                    # Waiting at an approval or question: the caller has to act, so the wait returns.
                    entry["end"] = {"state": "blocked", "observed": seen["host"]}
                    settled_keys.add(key)
                    continue
                verdict = entry["watch"].see(seen, now)
                if isinstance(verdict, tuple):
                    entry["end"] = {"state": verdict[0], "observed": verdict[1]} if verdict[1] else None
                    settled_keys.add(key)
                    if verdict[0] in _READ_ENDS:
                        entry["read"] = self._settle_read(native)
                        self._settle_turns(native, verdict[0])
                    continue
                if verdict != "unobservable":
                    entry["unknown"] = 0
                    continue
                label = self._wait_ref_label(member)
                if seen["adapter"] is None and not entry["shown"]:
                    raise Error("unsupported_wait", f"{label}: {member['harness']} does not support live state "
                                                    "probing, and no front-end shows it.", target=label)
                if seen["adapter"] == "unknown":
                    entry["unknown"] += 1
                    if entry["unknown"] >= _WAIT_MAX_UNKNOWN_STREAK:
                        raise Error(
                            "wait_probe_failed",
                            f"Live probe for {label} returned unknown {entry['unknown']} consecutive times: "
                            f"{seen.get('reason') or 'unknown error'}", target=label, probe=entry["probe"])
                elif seen["adapter"] == "offline" or seen["host_state"] == "gone":
                    # Offline and never seen live, or a front-end that no longer shows it: an unloaded finished
                    # thread is the common case, so the wait ends, and says the end was not observed.
                    if now >= grace_until:
                        entry["end"] = {"state": seen["host_state"] or "offline", "observed": False}
                        settled_keys.add(key)

            if (mode == "all" and len(settled_keys) == len(targets)) or (mode == "any" and settled_keys):
                break
            now = time.monotonic()
            if now >= deadline:
                timed_out = True
                break
            in_grace = now < grace_until and any(
                key not in settled_keys and not watches[key]["watch"].working for key in watches)
            step = min(interval, 0.25) if in_grace else interval
            sleep_for = min(step, max(0.0, deadline - now))
            if sleep_for > 0:
                time.sleep(sleep_for)

        elapsed = round(time.monotonic() - started, 3)
        reader = self._reader()
        with self.store.snapshot():
            refreshed = []
            for member in targets:
                if member.get("id") is not None:
                    latest = self.store.member_by_native(member["harness"], member["native_id"])
                    refreshed.append(latest or member)
                else:
                    refreshed.append(member)

        enriched = []
        settled = []
        pending = []
        for member in refreshed:
            key = (member["harness"], member["native_id"])
            entry = watches[key]
            end = entry["end"]
            probe = entry["probe"] or {"state": "unknown", "source": member["harness"],
                                       "reason": "The harness cannot report its state."}
            if end and end["state"] == "blocked":
                probe = {"state": "blocked", "source": end["observed"] or probe.get("source"),
                         "reason": "Waiting at an approval or a question."}
                if end["observed"]:
                    probe["observed"] = end["observed"]
            elif end:
                probe = {"state": end["state"], "source": end["observed"] or probe.get("source"),
                         "reason": "Seen through the front-end." if end["observed"]
                         else "Not seen live in this wait.", "observed": end["observed"]}
            card = self._enrich(member, True, reader, probe=probe)
            if entry.get("read"):
                card["read"] = entry["read"]
            enriched.append(card)
            label = self._wait_ref_label(member)
            if key in settled_keys:
                settled.append(label)
            else:
                pending.append(label)

        return {
            "mode": mode,
            "timed_out": timed_out,
            "elapsed_seconds": elapsed,
            "settled": settled,
            "pending": pending,
            "members": enriched,
        }

    def _marks_read(self, target):
        """Whether a turn of target that session-dns started is marked read once it ends."""
        adapter = self.adapters.get(target.harness)
        # `is True`: only an adapter that declares the capability, not any object that answers every attribute.
        return bool(self.config.mark_read) and getattr(adapter, "supports_mark_read", False) is True

    @contextmanager
    def _ledger(self):
        """The registry as it is now. A read-only store keeps one snapshot for its life, so a read-only helper
        that must see mail delivered after it started opens the registry again for each look."""
        if not self.readonly:
            with self.store.snapshot():
                yield self.store.db
            return
        store = Store(self.config.db, self.config.host, readonly=True, upgrade=not self.helper)
        try:
            with store.snapshot():
                yield store.db
        finally:
            store.close()

    def _settle_read(self, target):
        """Clear the harness's unread marker of target when session-dns started every unread turn, or None
        when the harness has none or marking is off. Best effort: a failure is reported as kept."""
        if not self._marks_read(target):
            return None
        try:
            with self._ledger() as db:
                ours = {row[0] for row in db.execute(
                    "SELECT client_user_message_id FROM dispatches WHERE host=? AND target_harness=? "
                    "AND target_native_id=? AND client_user_message_id IS NOT NULL",
                    (self.config.host, target.harness, target.native_id))}
            return self.adapters[target.harness].mark_read(target.native_id, ours)
        except Exception as exc:  # noqa: BLE001 - marking read never fails what it follows.
            return {"status": "kept", "reason": f"Could not mark read: {exc}"}

    def mark_read(self, refs):
        """Mark sessions read in their harness when session-dns started every unread turn."""
        with self.store.snapshot():
            targets = self._wait_targets(refs, command="mark-read")
        results = []
        for member in targets:
            target = Native(member["harness"], member["native_id"])
            adapter = self.adapters.get(target.harness)
            if not self.config.mark_read:
                read = {"status": "kept", "reason": "SESSION_DNS_MARK_READ=0 turns marking read off."}
            elif self._marks_read(target):
                read = self._settle_read(target)
            else:
                read = adapter.mark_read(target.native_id, set()) if adapter else {
                    "status": "unsupported", "reason": f"{target.harness} keeps no unread marker."}
            results.append({"target": self._wait_ref_label(member), "native": str(target), **read})
        return {"targets": results}

    def status(self, ref=None, live=False):
        reader = self._reader()
        with self.store.snapshot():
            members = self._status_members(ref)
            unread = [self._unread(m["harness"], m["native_id"]) for m in members]
        scan = {}
        self._warm(members, reader)
        return {"members": [{**self._enrich(m, live, reader, scan=scan), "unread": count}
                            for m, count in zip(members, unread)]}

    def _status_members(self, ref):
        if ref is None:
            caller = self._self()
            groups = [self.store.group(caller["group_name"])] if caller else self.store.groups()
            members = [m for g in groups for m in self.store.members(g["id"])]
        elif ref.startswith("@"):
            members = self.store.members(self.store.group(identity.slug(ref[1:]))["id"])
        else:
            members = [self._resolve(ref)]
        return members

    def whoami(self, live=False):
        reader = self._reader()
        with self.store.snapshot():
            member = self._self()
            if member is None:
                # A session in no room still has an address and a mailbox: that is an answer, not an error.
                caller = self._require_caller("whoami")
                return {"self": None, "caller": str(caller), "unread": self._unread(caller.harness, caller.native_id),
                        "teammates": [],
                        "other_groups": [{"name": g["name"], "scopes": g["scopes"]} for g in self.store.groups()]}
            group = self.store.group(member["group_name"])
            others = [{"name": g["name"], "scopes": g["scopes"]} for g in self.store.groups() if g["id"] != group["id"]]
            peers = [m for m in self.store.members(group["id"]) if m["id"] != member["id"]]
            unread = self._unread(member["harness"], member["native_id"])
            peer_unread = [self._unread(m["harness"], m["native_id"]) for m in peers]
        scan = {}
        return {"self": {**member, "scopes": member["scopes"] or group["scopes"], "unread": unread,
                         "charter": charters.of(self.config.db, member)["charter"]},
                "teammates": [{**self._enrich(m, live, reader, scan=scan), "unread": count}
                              for m, count in zip(peers, peer_unread)],
                "other_groups": others}

    def charter(self, ref=None, listing=False):
        """The charter a member was given (default: the caller's), or the built-in charters with --list."""
        if listing:
            if ref is not None:
                raise Error("invalid_argument", "charter --list takes no member.")
            found = []
            for name in charters.names():
                text = charters.builtin(name)
                found.append({"name": name, "summary": text.splitlines()[0] if text else ""})
            return {"charters": found}
        with self.store.snapshot():
            member = self._resolve(ref or "self")
        if member.get("id") is None:
            raise Error("member_not_found", f"{ref} is not a registered member.")
        given = charters.of(self.config.db, member)
        return {"ref": f"{member['group_name']}/{member['alias']}", "role": member.get("role") or None, **given}

    def _unread(self, harness, native_id):
        if self.store.version < 3:
            return 0
        return self.store.db.execute(f"SELECT COUNT(*) FROM dispatches WHERE {_UNREAD}",
                                     (self.config.host, harness, native_id)).fetchone()[0]

    def _label(self, native):
        """Alias reference of an active member, else the native reference."""
        member = self.store.member_by_native(native.harness, native.native_id)
        return f"{member['group_name']}/{member['alias']}" if member else str(native)

    def _sender(self, row):
        """The native identity that sent a dispatch, or None for an anonymous terminal."""
        if row["from_harness"] and row["from_native_id"]:
            return Native(row["from_harness"], row["from_native_id"])
        if row["from_member_id"] is None:
            return None
        member = self.store.db.execute("SELECT harness,native_id FROM members WHERE id=? AND host=?",
                                       (row["from_member_id"], self.config.host)).fetchone()
        return Native(member["harness"], member["native_id"]) if member else None

    def _senders(self, rows):
        """Distinct sender labels of these dispatches, in order."""
        senders = []
        for row in rows:
            name = self._sender_label(row) or "terminal"
            if name not in senders:
                senders.append(name)
        return senders

    def _machine_for_host(self, host_name):
        """The registered machine that reports this host name, or None."""
        if self.store.version < 4 or not host_name:
            return None
        row = self.store.db.execute(
            "SELECT name FROM machines WHERE host=? AND (remote_host=? OR (remote_host IS NULL AND name=?)) "
            "ORDER BY remote_host IS NULL, name LIMIT 1", (self.config.host, host_name, host_name)).fetchone()
        return row["name"] if row else None

    def _foreign_label(self, host_name, native, label=None):
        """MACHINE:label when the origin host is a registered machine here, else host:harness:native-id."""
        machine = self._machine_for_host(host_name)
        if machine:
            return f"{machine}:{label or native}"
        return f"{host_name}:{native}" if native else host_name

    def _sender_label(self, row):
        sender = self._sender(row)
        if _col(row, "from_host"):
            return self._foreign_label(row["from_host"], sender, _col(row, "from_label"))
        return self._label(sender) if sender else None

    def _addressee_label(self, row):
        if _col(row, "form") == "remote":
            return f"{row['target_machine']}:{row['target_ref']}"
        if _col(row, "form") == "outbox":
            return f"{row['target_host']}:{row['target_harness']}:{row['target_native_id']}"
        return self._label(Native(row["target_harness"], row["target_native_id"]))

    def _member_ref(self, native):
        """group/alias of the active member bound to native, or None."""
        member = self.store.member_by_native(native.harness, native.native_id)
        return f"{member['group_name']}/{member['alias']}" if member else None

    def _message(self, row):
        sender = self._sender(row)
        foreign = _col(row, "from_host")
        away = _col(row, "form") in ("remote", "outbox")
        addressee = Native(row["target_harness"], row["target_native_id"])
        message = {"id": row["dispatch_id"], "dispatch_id": row["dispatch_id"], "kind": row["kind"],
                   "form": row["form"],
                   "from": self._sender_label(row), "to": self._addressee_label(row),
                   # Identities a program can match on, whatever the labels say: the native address and,
                   # for an active member here, its group/alias.
                   "from_native": (f"{foreign}:{sender}" if foreign else str(sender)) if sender else None,
                   "from_ref": self._member_ref(sender) if sender and not foreign else None,
                   "to_native": self._addressee_label(row) if away else str(addressee),
                   "to_ref": None if away else self._member_ref(addressee),
                   "created_at": row["created_at"], "body": row["body"], "reply_to": row["reply_to"],
                   "read_at": row["read_at"], "delivery_status": row["delivery_status"],
                   "reply_command": _reply_command(row["dispatch_id"]) if sender else None}
        # The room the message belongs to, for a program that groups mail by room: the addressee's, else the sender's.
        ref = message["to_ref"] or message["from_ref"]
        message["room"] = ref.split("/", 1)[0] if ref else None
        if _col(row, "remote_dispatch_id"):
            message["remote_dispatch_id"] = row["remote_dispatch_id"]
        return message

    def _dispatch(self, dispatch_id):
        row = self.store.db.execute("SELECT * FROM dispatches WHERE host=? AND dispatch_id=?",
                                    (self.config.host, dispatch_id)).fetchone()
        if row is None:
            raise Error("dispatch_not_found", f"No message {dispatch_id} on this host.")
        return row

    def _require_caller(self, action):
        caller = self._caller()
        if caller is None:
            raise Error("missing_self", f"{action} needs a caller identity. Run it in a session or pass --self.")
        return caller

    def _recorded(self, native, frontend):
        """The location a front-end last reported for this session, or None."""
        if self.store.version < 3:
            return None
        row = self.store.db.execute(
            "SELECT data FROM locations WHERE host=? AND harness=? AND native_id=? AND frontend=?",
            (self.config.host, native.harness, native.native_id, frontend)).fetchone()
        return json.loads(row["data"]) if row else None

    def _remember_location(self):
        """Record where front-ends show the caller, from its own environment. Best effort."""
        if self.readonly or not self.remember or self.self_ref is not None or self._store.version < 3:
            # An explicit --self may name another session than the terminal this command runs in.
            return
        try:
            caller = self._caller()
            found = hosts.locations(os.environ, caller.harness, [host.name for host in self.hosts]) if caller else {}
            if not found:
                return
            db = self._store.db
            for frontend, values in found.items():
                data = json.dumps(values, sort_keys=True)
                key = (self.config.host, caller.harness, caller.native_id, frontend)
                row = db.execute("SELECT data FROM locations WHERE host=? AND harness=? AND native_id=? "
                                 "AND frontend=?", key).fetchone()
                old = json.loads(row["data"]) if row else {}
                if old.get(herdr_front.OPENED) and old.get("pane_id") == values.get("pane_id"):
                    # Still the pane spawn --front opened for it.
                    data = json.dumps({**values, herdr_front.OPENED: old[herdr_front.OPENED]}, sort_keys=True)
                if row and row["data"] == data:
                    continue
                with self._store.write():
                    db.execute(f"INSERT INTO locations(host,harness,native_id,frontend,data) VALUES(?,?,?,?,?) "
                               f"ON CONFLICT(host,harness,native_id,frontend) DO UPDATE SET "
                               f"data=excluded.data,updated_at=({NOW})", (*key, data))
        except (Error, sqlite3.Error, OSError):
            pass

    def _route(self, adapter, native):
        """Routes that can show a notice: the native queue, else every host that locates the session."""
        if self._takes_turns(adapter, native):
            return "adapter", None
        found = self._showing(native)
        return ("host", found) if found else (None, None)

    def _takes_turns(self, adapter, native):
        """Whether the harness may start a turn in this session now: it can (_can "send"), and no pane that
        spawn --front opened still shows the session. There the CLI in the pane drives it, so its mail is stored
        and the pane is told; once the pane no longer shows it, it is an ordinary session of its harness again."""
        if not _can(adapter, native.native_id, "send"):
            return False
        for host in self._hosts_for(native):
            recorded = self._recorded(native, host.name)
            if (recorded or {}).get(herdr_front.OPENED):
                try:
                    if host.locate(native, recorded=recorded):
                        return False
                except Exception:  # A host is best effort.
                    continue
        return True

    def _hosts_for(self, native):
        """The front-ends that may show native. None shows an application mailbox, so none is asked."""
        return [] if _mailbox(self.adapters.get(native.harness)) else self.hosts

    def _showing(self, native):
        """(host, location) of every front-end that locates the session now."""
        found = []
        for host in self._hosts_for(native):
            try:
                where = host.locate(native, recorded=self._recorded(native, host.name))
            except Exception:  # A host is best effort; an unusable one is skipped.
                continue
            if where:
                found.append((host, where))
        return found

    def _hand_off(self, route, adapter, native, text, routing_fd, fallback=True, refused=None, notice=False):
        """Deliver text by route. Returns (delivery_status, receipt, error or None).

        When every host that located the session is busy, nothing is typed and the status is stored with
        receipt["deferred"] set. A notice the harness refuses goes to the front-ends that show the session
        (fallback); when none does, the mail is stored and deferred, so the waker tries again later. refused
        is a harness refusal that happened before this call; it is kept in the receipt. notice marks text as a
        mail notice: an adapter that holds notices itself gets no text, and a front-end is asked again right
        before it types whether the notice is still due.
        """
        kind, found = route
        if kind == "adapter":
            try:
                if notice and _late(adapter, native.native_id):
                    receipt = {**adapter.send_notice(native.native_id, text=text, routing_fd=routing_fd), "late": True}
                else:
                    receipt = adapter.send(native.native_id, text, routing_fd=routing_fd)
            except Error as exc:
                receipt = exc.details.get("receipt") or {}
                status = "unknown" if exc.details.get("unconfirmed", False) or receipt.get("unconfirmed") else "failed"
                found = self._showing(native) if fallback else []
                if not found:
                    if status == "unknown" or not fallback:
                        # It may have arrived: never repeat it every few seconds through the waker.
                        return status, {**receipt, "route": "adapter"}, exc
                # e.g. another client holds the thread ("already has an active writer").
                refused = {"route": "adapter", "status": status, "code": exc.code, "message": exc.message}
            else:
                return receipt["status"], {**receipt, "route": "adapter"}, None
        if notice and found and _edits_queue(adapter):
            # A notice of ours may still wait in the harness queue: it says the same, so keep one.
            merged = self._rewrite_notice(adapter, native, text, prune=True)
            if merged:
                return "queued", {"route": "adapter", "status": "queued", "queue_id": merged[0],
                                  "clientUserMessageId": merged[1], "merged": True,
                                  **({"refused": refused} if refused else {})}, None
            self._remove_notices(adapter, native)
        status, receipt, failure = self._wake_hosts(found or [], native, text,
                                                    (lambda: self._notice_due(native)) if notice else None)
        if refused:
            receipt["refused"] = refused
            if status == "stored" and not receipt.get("withdrawn"):
                receipt["deferred"] = True
        return status, receipt, failure

    def _notice_entries(self, adapter, target):
        """Notice entries session-dns queued for target that are still waiting there, in queue order, as
        (queue entry, recorded client message id). None when the queue cannot be read. Only queue IDs recorded
        on wake mail count: what the person typed and what other senders queued is never looked at."""
        with self.store.snapshot():
            recorded = {row[0]: row[1] for row in self.store.db.execute(
                "SELECT queue_id, client_user_message_id FROM dispatches WHERE host=? AND target_harness=? "
                "AND target_native_id=? AND form='wake' AND delivery_status='queued' AND queue_id IS NOT NULL "
                "ORDER BY rowid DESC LIMIT ?", (self.config.host, target.harness, target.native_id, _NOTICE_ROWS))}
        if not recorded:
            return []
        queue = adapter.queued(target.native_id)
        if queue is None:
            return None
        return [(entry, recorded[entry["queue_id"]]) for entry in queue if entry["queue_id"] in recorded]

    def _forget_queue(self, target, queue_ids):
        """Clear the queue records of notices that were removed from the queue, so that nothing later waits for
        a turn they will never start. The mail they announced keeps its delivery status."""
        if not queue_ids:
            return
        try:
            with self.store.write() as db:
                for queue_id in queue_ids:
                    db.execute(f"UPDATE dispatches SET queue_id=NULL,client_user_message_id=NULL,"
                               f"updated_at=({NOW}) WHERE host=? AND target_harness=? AND target_native_id=? "
                               "AND form='wake' AND queue_id=?",
                               (self.config.host, target.harness, target.native_id, queue_id))
        except (Error, sqlite3.Error, OSError):
            pass

    def _rewrite_notice(self, adapter, target, text, prune):
        """Put text in the newest notice of ours still waiting in target's queue. Returns (queue_id, client
        message id) or None when none could be rewritten. With prune, the other waiting notices are removed, as
        the one left says it all. Best effort: any failure leaves delivery as it would have been."""
        if not _edits_queue(adapter):
            return None
        try:
            entries = self._notice_entries(adapter, target)
            for index in range(len(entries or []) - 1, -1, -1):
                entry, client_id = entries[index]
                if not adapter.queue_update(target.native_id, entry["queue_id"], text):
                    continue
                if prune:
                    gone = [other["queue_id"] for other, _ in entries[:index] + entries[index + 1:]
                            if adapter.queue_delete(target.native_id, other["queue_id"])]
                    self._forget_queue(target, gone)
                return entry["queue_id"], client_id
        except Exception:  # noqa: BLE001 - editing the queue never fails the delivery around it.
            return None
        return None

    def _hand_off_notice(self, route, adapter, target, text, routing_fd):
        """_hand_off for a notice: one still waiting in the target's queue is rewritten instead of adding a
        second line to it."""
        if route[0] == "adapter":
            merged = self._rewrite_notice(adapter, target, text, prune=True)
            if merged:
                return "queued", {"route": "adapter", "status": "queued", "queue_id": merged[0],
                                  "clientUserMessageId": merged[1], "merged": True}, None
        return self._hand_off(route, adapter, target, text, routing_fd, notice=True)

    def _withdraw_notices(self, target):
        """Remove the notices of ours still waiting in target's queue once it has read all its mail: they would
        each start a turn that has nothing to do. Best effort. Deliveries wait meanwhile, so that mail arriving
        now is not left without a notice."""
        adapter = self.adapters.get(target.harness)
        if not _edits_queue(adapter):
            return
        try:
            with self.store.routing(membership=True, timeout=5.0):
                with self.store.snapshot():
                    _, rows = self._pending_notice(target)
                if any(_prompts(row) for row in rows):
                    return
                self._remove_notices(adapter, target)
        except Exception:  # noqa: BLE001 - withdrawing never fails the check around it.
            pass

    def _remove_notices(self, adapter, target):
        """Delete every notice of ours waiting in target's queue. Best effort."""
        try:
            entries = self._notice_entries(adapter, target)
            gone = [entry["queue_id"] for entry, _ in entries or []
                    if adapter.queue_delete(target.native_id, entry["queue_id"])]
            self._forget_queue(target, gone)
        except Exception:  # noqa: BLE001
            pass

    def _notice_due(self, target):
        """Whether target still has unread mail a notice would announce. Fails open: when the registry cannot
        be read the notice is delivered as it would have been."""
        try:
            with self.store.snapshot():
                _, rows = self._pending_notice(target)
            return any(_prompts(row) for row in rows)
        except Exception:  # noqa: BLE001
            return True

    def _append_queued(self, adapter, target, caller, origin_host, payload, dispatch_id):
        """Add payload to the sender's own full-text message that still waits in target's queue. Returns
        (queue_id, client message id, base dispatch id) or None, and then the message is queued on its own."""
        if not _edits_queue(adapter) or caller is None:
            return None
        try:
            with self.store.snapshot():
                rows = self.store.db.execute(
                    "SELECT dispatch_id, kind, queue_id, client_user_message_id FROM dispatches WHERE host=? "
                    "AND target_harness=? AND target_native_id=? AND form='inline' AND delivery_status='queued' "
                    "AND queue_id IS NOT NULL AND from_harness=? AND from_native_id=? AND from_host IS ? "
                    "AND dispatch_id!=? ORDER BY rowid",
                    (self.config.host, target.harness, target.native_id, caller.harness, caller.native_id,
                     origin_host, dispatch_id)).fetchall()
            if not rows:
                return None
            queue = adapter.queued(target.native_id)
            waiting = {entry["queue_id"]: entry for entry in queue or []}
            # The newest entry of this sender that is still waiting. Its first message is the base.
            newest = next((row["queue_id"] for row in reversed(rows) if row["queue_id"] in waiting), None)
            if newest is None:
                return None
            chain = [row for row in rows if row["queue_id"] == newest]
            if any(row["kind"] == "question" for row in chain):
                # An ask reads its answer from the turn that starts with its own header.
                return None
            entry = waiting[newest]
            combined = f"{entry['text']}\n\n{_ANOTHER}\n\n{payload}"
            if not entry["text"].strip() or len(combined) > _INLINE_LIMIT:
                return None
            if not adapter.queue_update(target.native_id, newest, combined):
                return None
            return newest, chain[0]["client_user_message_id"] or entry.get("client_user_message_id"), \
                chain[0]["dispatch_id"]
        except Exception:  # noqa: BLE001 - editing the queue never fails the delivery around it.
            return None

    def _wake_hosts(self, found, native, text, due=None):
        """Type text through the first host that can. due says whether the notice is still due: it is asked
        right before each host types, and a host that takes it asks again after its own wait."""
        busy, failures, skipped = [], [], []
        for host, where in found:
            name = f"host:{host.name}"
            if due is not None and not due():
                return "stored", {"route": None, "withdrawn": True}, None
            try:
                if due is not None and _accepts_due(host.wake):
                    result = host.wake(native, text, where, due=due) or {}
                else:
                    result = host.wake(native, text, where) or {}
            except Exception as exc:
                failures.append(({"route": name}, Error("wake_failed", f"{name} could not wake the session: {exc}")))
                continue
            receipt = {key: value for key, value in result.items() if key not in ("unlocated", "forget")}
            receipt["route"] = name
            status = result.get("status")
            reason = str(result.get("reason") or f"{name} could not wake the session.")
            if status in ("queued", "completed"):
                self._record_location(native, host, where)
                return status, receipt, None
            if status == "withdrawn":
                # The host saw the mail read while it waited, and typed nothing.
                return "stored", {"route": None, "withdrawn": True}, None
            if status == "busy":
                busy.append({"host": host.name, "reason": result.get("reason")})
                continue
            if status == "unknown":
                # The text may have been shown. Never type it again through another host.
                return "unknown", receipt, Error("wake_unconfirmed", f"{name} could not confirm the notice. {reason}")
            if result.get("forget"):
                self._forget_location(native, host.name)
            if result.get("unlocated"):
                skipped.append({"host": host.name, "reason": result.get("reason")})
                continue
            # A failed host lets the next host that located the session try.
            failures.append((receipt, Error("wake_failed", reason)))
        if busy:
            return "stored", {"route": None, "deferred": True, "busy": busy}, None
        if failures:
            receipt, error = failures[0]
            return "failed", receipt, error
        # Every host that located the session turned out unable to reach it: the mail waits for check.
        return "stored", {"route": None, "unlocated": skipped}, None

    def _record_location(self, native, host, where, **extra):
        """Record where a host just delivered a notice. Refreshed on every delivered notice, merged into what
        the session's own environment recorded. Best effort."""
        try:
            fields = host.location(where)
            if not fields:
                return
            fields.update(extra)
            with self.store.write() as db:
                row = db.execute("SELECT data FROM locations WHERE host=? AND harness=? AND native_id=? AND frontend=?",
                                 (self.config.host, native.harness, native.native_id, host.name)).fetchone()
                data = json.dumps({**(json.loads(row["data"]) if row else {}), **fields}, sort_keys=True)
                if row and row["data"] == data:
                    return
                db.execute(f"INSERT INTO locations(host,harness,native_id,frontend,data) VALUES(?,?,?,?,?) "
                           f"ON CONFLICT(host,harness,native_id,frontend) DO UPDATE SET "
                           f"data=excluded.data,updated_at=({NOW})",
                           (self.config.host, native.harness, native.native_id, host.name, data))
        except (Error, sqlite3.Error, ValueError, TypeError):
            pass

    def _forget_location(self, native, frontend):
        try:
            with self.store.write() as db:
                db.execute("DELETE FROM locations WHERE host=? AND harness=? AND native_id=? AND frontend=?",
                           (self.config.host, native.harness, native.native_id, frontend))
        except (Error, sqlite3.Error):
            pass

    def _annotate(self, *natives):
        """Tell enabled hosts the display tokens of these sessions. Best effort."""
        if not self.hosts:
            return
        for native in natives:
            if not self._hosts_for(native):
                continue
            try:
                with self.store.snapshot():
                    member = self.store.member_by_native(native.harness, native.native_id)
                    parent = None
                    if member and member.get("spawned_by"):
                        parent = self.store.db.execute(
                            "SELECT m.alias, g.name FROM members m JOIN groups g ON g.id=m.group_id WHERE m.id=?",
                            (member["spawned_by"],)).fetchone()
                    tokens = {"dns": f"{member['group_name']}/{member['alias']}" if member else None,
                              "unread": self._unread(native.harness, native.native_id),
                              "parent": f"{parent['name']}/{parent['alias']}" if parent else None}
                    recorded = {host.name: self._recorded(native, host.name) for host in self.hosts}
            except (Error, sqlite3.Error):
                continue
            for host in self.hosts:
                try:
                    host.annotate(native, tokens, recorded=recorded[host.name])
                except Exception:
                    pass

    @staticmethod
    def _cross_guard(sender, group_id, cross_group):
        if sender and sender["group_id"] != group_id and not cross_group:
            raise Error("cross_group", "Target belongs to another group. Confirm the destination with --cross-group.")

    def dispatches(self, limit=None):
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
            raise Error("invalid_limit", "--limit must be a positive integer.")
        sql = "SELECT * FROM dispatches WHERE host=? ORDER BY rowid DESC"
        args = [self.config.host]
        if limit is not None:
            sql += " LIMIT ?"
            args.append(limit)
        rows = self.store.db.execute(sql, args)
        return {"dispatches": [dict(row) for row in rows]}

    def send(self, ref, text, idempotency_key=None, cross_group=False, wait=False, timeout=1800.0, interval=5.0,
             form="auto", kind=None, rewake=False, notify=None, from_host=None, from_ref=None, from_label=None,
             reply_to=None, from_dispatch=None):
        """Send one message. kind defaults to task; to @room or @room:role, one letter per member, as a note
        unless kind is given (see _broadcast)."""
        _user_key(idempotency_key)
        if ref.startswith("@") and from_host is None:
            return self._broadcast(ref, text, idempotency_key, cross_group, wait, notify, form, kind or "note",
                                   rewake, (from_ref, from_label, reply_to, from_dispatch))
        kind = kind or "task"
        _user_key(idempotency_key)
        if from_host is not None:
            # Another machine delivers for its own session: the sender is that foreign identity.
            return self._send_for(ref, text, idempotency_key, form, kind, rewake, from_host, from_ref, from_label,
                                  reply_to, from_dispatch, wait or notify)
        if any(value is not None for value in (from_ref, from_label, reply_to, from_dispatch)):
            raise Error("invalid_argument", "--from, --from-label, --from-dispatch and --reply-to need --from-host.")
        if kind not in _SEND_KINDS:
            raise Error("invalid_kind", f"--kind must be one of {', '.join(_SEND_KINDS)}.")
        if wait:
            self._validate_positive_number(timeout, "invalid_timeout", "--timeout")
            self._validate_positive_number(interval, "invalid_interval", "--interval")
        with self.store.snapshot():
            away = self._destination(ref)
        if away is not None:
            if wait:
                raise Error("unsupported_wait", "--wait is unavailable for another machine. The sender is told "
                            "when the target reports or stops unless --no-notify is given.")
            # The origin has no other way to hear back, so a caller follows its remote dispatches by default.
            # A note starts no turn and asks for no answer, so there is nothing to follow.
            if notify is None:
                notify = kind != "note" and self._caller() is not None
            elif notify:
                self._require_caller("send --notify")
            try:
                saved = self._send_away(away, text, idempotency_key, kind=kind, form=form, rewake=rewake,
                                        follow=notify)
            except Error as exc:
                raise self._watching(exc, notify) from exc
            if notify and saved.get("form") == "remote" and not saved.get("deduplicated"):
                saved["watch"] = self._start_follower(saved["target_machine"])
            return saved
        if notify:
            self._require_caller("send --notify")
        try:
            # A call that watches the turn needs its message to be the turn's own, so it is never appended.
            saved = self._send(ref, text, idempotency_key, cross_group, None, kind=kind, form=form, rewake=rewake,
                               mark=False, merge=not wait and not notify)
        except Error as exc:
            raise self._watching(exc, notify) from exc
        if wait:
            saved["wait"] = self.wait(
                [f"{saved['target_harness']}:{saved['target_native_id']}"],
                mode="all", timeout=timeout, interval=interval, start_grace=_WAIT_DISPATCH_START_GRACE,
            )
        if notify and not saved.get("deduplicated") and not (wait and _saw_end(saved["wait"])):
            saved["watch"] = self._start_supervisor(saved["dispatch_id"])
        elif not (wait and _saw_end(saved["wait"])):
            # The supervisor, or a wait that saw the end, marks the turn read itself.
            self._mark_after(saved)
        return saved

    def _broadcast(self, ref, text, idempotency_key, cross_group, wait, notify, form, kind, rewake, plumbing):
        """One letter per active member of a room, or of the members whose role is ROLE (@room:role, compared
        without case), never to the caller. Each letter is an ordinary send with its own result; one that fails
        does not stop the others. An idempotency key becomes KEY:HARNESS:ID for each member."""
        if any(value is not None for value in plumbing):
            raise Error("invalid_argument", "--from, --from-label, --from-dispatch and --reply-to need --from-host.")
        if kind not in _SEND_KINDS:
            raise Error("invalid_kind", f"--kind must be one of {', '.join(_SEND_KINDS)}.")
        if wait or notify:
            raise Error("invalid_argument", "--wait and --notify take one recipient. After sending to a room, "
                        f"run session-dns wait {ref.partition(':')[0]}.")
        if kind == "note" and form == "inline":
            raise Error("invalid_form", "A note is always stored for the next check. Drop --form inline.")
        _require_text(text, "Message")
        room, _, role = ref[1:].partition(":")
        role = role.strip()
        with self.store.snapshot():
            group = self.store.group(identity.slug(room))
            caller = self._caller()
            sender = self._self()
            self._cross_guard(sender, group["id"], cross_group)
            members = [m for m in self.store.members(group["id"])
                       if not (caller and (m["harness"], m["native_id"]) == (caller.harness, caller.native_id))
                       and (not role or (m["role"] or "").strip().casefold() == role.casefold())]
        if not members:
            raise Error("no_recipients", f"No active member of {group['name']}"
                        + (f" with role {role!r}" if role else "") + " other than the caller.")
        results, errors = [], []
        for member in members:
            native = f"{member['harness']}:{member['native_id']}"
            entry = {"to": f"{member['group_name']}/{member['alias']}", "native": native}
            key = None if idempotency_key is None else f"{idempotency_key}:{native}"
            try:
                entry["dispatch"] = self._send(native, text, key, cross_group, member["id"], kind=kind, form=form,
                                               rewake=rewake, merge=True)
            except Error as exc:
                entry["error"] = {"code": exc.code, "message": exc.message}
                if exc.details.get("dispatch"):
                    entry["dispatch"] = exc.details["dispatch"]
                errors.append({"to": entry["to"], **entry["error"]})
            results.append(entry)
        return {"broadcast": ref, "room": group["name"], "role": role or None, "kind": kind,
                "sent": len(results) - len(errors), "results": results, "errors": errors}

    def ask(self, ref=None, text=None, idempotency_key=None, cross_group=False, timeout=120.0, interval=5.0,
            expect_native=None, dispatch=None):
        """Send a question and return the answer bound to that dispatch.

        The answer is the target's reply to this message, else the final message of the turn the message
        started. A call that repeats an idempotency key sends nothing: it looks at the earlier dispatch again.
        """
        if dispatch is not None:
            if ref is not None or text is not None:
                raise Error("invalid_argument", "--dispatch looks at an earlier ask. Give no target or text with it.")
            with self.store.snapshot():
                row = dict(self._dispatch(dispatch))
            if row["kind"] != "question" or row["form"] not in ("inline", "wake"):
                raise Error("not_a_question", f"{dispatch} is not a question sent to a session on this machine.")
            return self._asked(row, lookup=True)
        if ref is None or text is None:
            raise Error("invalid_argument", "ask needs a target and a question, or --dispatch ID.")
        _user_key(idempotency_key)
        self._validate_positive_number(timeout, "invalid_timeout", "--timeout")
        self._validate_positive_number(interval, "invalid_interval", "--interval")
        with self.store.snapshot():
            if self._destination(ref) is not None:
                raise Error("unsupported_ask", "ask reads the answer on this machine. For a session on another "
                            "machine use send --kind question; its reply comes back as mail.")
            member = self._resolve(ref)
        caller = self._caller()
        if caller and (member["harness"], member["native_id"]) == (caller.harness, caller.native_id):
            raise Error("invalid_target", "A session cannot ask itself.")
        expected = str(identity.native(expect_native)) if expect_native is not None else None
        adapter = self.adapters[member["harness"]]
        form = "inline" if self._takes_turns(adapter, Native(member["harness"], member["native_id"])) \
            and len(text) <= _INLINE_LIMIT else "auto"
        try:
            saved = self._send(ref, text, idempotency_key, cross_group, None, mark=False, kind="question",
                               form=form, answer_in_turn=True, expect_native=expected)
        except Error as exc:
            saved = exc.details.get("dispatch")
            if not saved:
                raise
            if saved.get("delivery_status") == "failed":
                return self._asked(saved, failure=exc)
            # Not confirmed either way: the harness may hold the message, so the history decides.
        target = Native(saved["target_harness"], saved["target_native_id"])
        state = shown = unobserved = None
        deadline = self.clock() + timeout
        # A repeated key looks at a turn that may have ended long ago.
        grace = 0.0 if saved.get("deduplicated") else _WAIT_DISPATCH_START_GRACE
        try:
            while True:
                state, shown = self._observe(target, max(0.001, deadline - self.clock()), interval, grace)
                if state not in _READ_ENDS or saved["form"] != "inline" or self.clock() >= deadline:
                    break
                exchange, _, moving = self._steady_exchange(target, saved["dispatch_id"])
                if exchange is None or (exchange["found"] and not moving):
                    break
                # Idle and not yet shown the question, or a turn began while this looked: keep watching.
                grace = _WAIT_DISPATCH_START_GRACE
                self.sleep(min(interval, max(0.0, deadline - self.clock())))
        except Error as exc:
            unobserved = exc
        if state in _READ_ENDS:
            self._settle_read(target)
        return self._asked(saved, state=state, shown=shown, unobserved=unobserved)

    def _exchange(self, target, dispatch_id):
        """Where the question sits in the target's recent history and what the turn it started says last.

        None when the history cannot be read. `whole` is False when older messages lie outside the window.
        """
        for window in _ASK_HISTORY:
            try:
                page = self.read(str(target), last=window, budget=_ASK_BUDGET, pages=_ASK_PAGES)
            except Error:
                return None
            # A cut read keeps the older messages and drops the newest, which are the ones that matter here.
            if not page.get("truncated"):
                break
        else:
            return None
        messages = []
        for row in page.get("messages") or []:
            if row.get("kind", "message") != "message" or row.get("role") not in ("user", "assistant"):
                continue  # A compaction or other marker is no part of the dialogue.
            if messages and row.get("index") is not None and messages[-1]["index"] == row.get("index"):
                # A long message arrives in pieces.
                messages[-1]["text"] += row.get("text") or ""
                messages[-1]["cut"] = bool(row.get("has_more_in_message"))
                continue
            messages.append({"index": row.get("index"), "role": row["role"], "text": row.get("text") or "",
                             "cut": bool(row.get("has_more_in_message"))})
        # session-dns writes the message ID into the first line of what it delivers.
        at = next((i for i in range(len(messages) - 1, -1, -1) if messages[i]["role"] == "user"
                   and dispatch_id in _delivered_header(target.harness, messages[i]["text"])), None)
        if at is None:
            return {"found": False, "whole": len(page.get("messages") or []) < window}
        turn = messages[at + 1:]
        following = next((i for i, m in enumerate(turn) if m["role"] == "user"), None)
        if following is not None:
            turn = turn[:following]
        said = [m for m in turn if m["role"] == "assistant" and m["text"].strip()]
        last = said[-1] if said else None
        return {"found": True, "followed": following is not None, "answer": last["text"] if last else None,
                "cut": bool(last and last["cut"])}

    def _steady_exchange(self, target, dispatch_id):
        """The exchange read twice with a look at the target in between: (exchange, observation, moving).

        moving is True when the target is at work or the history changed between the reads, so what was
        read may be the middle of a turn.
        """
        first = self._exchange(target, dispatch_id)
        with self.store.snapshot():
            recorded = {h.name: self._recorded(target, h.name) for h in self.hosts}
        seen = self._observation(target, recorded)
        if first is None:
            return None, seen, False
        second = self._exchange(target, dispatch_id)
        busy = seen["adapter"] in ("live:running", "live:blocked") or seen["host_state"] in ("working", "blocked")
        return second, seen, busy or second != first

    def _asked(self, row, state=None, shown=None, unobserved=None, failure=None, lookup=False):
        """The outcome of a question, from its receipt, the mail that answers it and the target's history."""
        dispatch_id = row["dispatch_id"]
        target = Native(row["target_harness"], row["target_native_id"])
        with self.store.snapshot():
            current = dict(self._dispatch(dispatch_id))
            member = self.store.member_by_native(target.harness, target.native_id)
            sender = self._sender(current)
            reply = self.store.db.execute(
                "SELECT * FROM dispatches WHERE host=? AND reply_to=? AND kind IN ('reply','done','failed') "
                f"AND from_harness=? AND from_native_id=? AND {self._arrived()} ORDER BY rowid LIMIT 1",
                (self.config.host, dispatch_id, target.harness, target.native_id)).fetchone() if sender else None
            recorded = {h.name: self._recorded(target, h.name) for h in self.hosts}
        result = {
            "schema_version": _ASK_SCHEMA, "status": None, "reason_code": None, "retryable": False,
            "dispatch_id": dispatch_id, "idempotency_key": current["idempotency_key"],
            "deduplicated": bool(row.get("deduplicated")),
            "target": {"host": self.config.host,
                       "ref": f"{member['group_name']}/{member['alias']}" if member else None,
                       "harness": target.harness, "native_id": target.native_id},
            "delivery_status": current["delivery_status"], "form": current["form"],
            "queue_id": current["queue_id"], "client_user_message_id": current["client_user_message_id"],
            "turn_id": current["turn_id"], "turn_state": None, "turn_status": None,
            "reply_id": None, "answer": None, "answer_source": None, "partial_answer": None,
            "observed": None, "error": None, "asked_at": current["created_at"], "checked_at": _now(),
        }
        caller = self._caller()
        # A later look closes the question only for the session that asked it.
        own = not lookup or (str(caller) if caller else None) == (str(sender) if sender else None)

        def outcome(status, reason=None, retryable=False, **fields):
            if not retryable and own and not self.readonly and self.store.version >= 4 and not current["closed_at"]:
                # The question is settled for good, so tree stops listing it as in flight. The result does
                # not depend on this record.
                try:
                    with self.store.write() as db:
                        db.execute(f"UPDATE dispatches SET closed_at=({NOW}) WHERE dispatch_id=? "
                                   "AND closed_at IS NULL", (dispatch_id,))
                except (Error, OSError, sqlite3.Error):
                    pass
            return {**result, "status": status, "reason_code": reason, "retryable": retryable, **fields}

        if failure is not None or current["delivery_status"] == "failed":
            return outcome("failed", "delivery-failed", error={
                "code": failure.code if failure else "delivery", "message": failure.message if failure
                else current["error"]})
        # pending or unknown: the hand-off was not confirmed, and the harness may still hold the message.
        unconfirmed = current["delivery_status"] in ("pending", "unknown")
        inline = current["form"] == "inline"
        if inline:
            exchange, seen, moving = self._steady_exchange(target, dispatch_id)
        else:
            exchange, seen, moving = None, self._observation(target, recorded), False
        adapter = self.adapters.get(target.harness)
        turn = None
        if current["client_user_message_id"] and getattr(adapter, "supports_turn_status", False) is True:
            asked = _activity(current["created_at"])
            turn = adapter.turn_status(target.native_id, current["client_user_message_id"],
                                       since=asked.timestamp() if asked else None)
        status = (turn or {}).get("status")
        if turn and turn.get("turn_id"):
            result["turn_id"] = turn["turn_id"]
        result["turn_status"] = None if status == "absent" else status
        if unobserved is not None:
            result["turn_state"] = "unknown"
            result["error"] = {"code": unobserved.code, "message": unobserved.message}
        elif seen["adapter"] == "live:blocked" or seen["host_state"] == "blocked":
            result["turn_state"] = "blocked"
        elif (seen["adapter"] == "live:running" or seen["host_state"] == "working" or moving
              or status == "inProgress" or state == "timeout"):
            # What the target does now outranks an end seen a moment ago: its next turn may be this question's.
            result["turn_state"] = "running"
        elif state in _READ_ENDS:
            result["turn_state"] = "ended"
        elif state == "gone":
            result["turn_state"] = "gone"
        elif lookup and seen["adapter"] in ("live:idle", "live:loaded", "offline"):
            # A later look has no watch behind it: the harness's word on now, which the history must bear out.
            result["turn_state"] = "idle"
        else:
            result["turn_state"] = "unknown"
        result["observed"] = {"state": state or seen["adapter"] or seen["host_state"],
                              "source": shown.name if shown else seen["host"] or target.harness}
        said = (exchange or {}).get("answer")
        if reply is not None and (reply["body"] or "").strip():
            if reply["kind"] == "failed":
                return outcome("failed", "reported-failed", reply_id=reply["dispatch_id"], answer=reply["body"],
                               answer_source="report", partial_answer=said)
            return outcome("answered", reply_id=reply["dispatch_id"], answer=reply["body"],
                           answer_source="reply" if reply["kind"] == "reply" else "report")
        if status not in (None, "absent", "completed", "inProgress"):
            # The harness says the turn did not finish: text written before that is not an answer.
            failure = _turn_failure(turn)
            return outcome("failed", f"turn-{status}", partial_answer=said,
                           **({"error": {"code": f"turn_{status}", "message": failure}} if failure else {}))
        found = bool(exchange and exchange["found"])
        # The end of the question's own turn: the harness's record of that turn, a later message after it in
        # the history, or a target that is not at work once the history shows the question.
        ended = status == "completed" or (status != "inProgress" and (
            bool(found and exchange.get("followed"))
            or (result["turn_state"] in ("ended", "idle") and (found or not inline))))
        if not inline and current["read_at"] and _col(current, "closed_at"):
            # The turn that read it from the mail has ended: a Claude Code session's Stop hook says so.
            ended = True
        if ended:
            result["turn_state"], result["error"] = "ended", None
        elif result["turn_state"] == "gone":
            return outcome("failed", "target-gone", partial_answer=said)
        waiting = "needs-input" if result["turn_state"] == "blocked" else None
        if not inline:
            # The target reads the question from its mail: only its reply answers it, and a turn that ended
            # before it read the question says nothing about it.
            if ended and current["read_at"]:
                return outcome("settled-no-reply", "no-reply")
            if unobserved is not None and not ended:
                return outcome("unknown", "unobserved", retryable=True)
            return outcome("stalled", waiting or "no-reply-yet", retryable=True)
        if exchange is None:
            return outcome("unknown", "delivery-unconfirmed" if unconfirmed else "history-unreadable",
                           retryable=True)
        if not found:
            if status in ("completed", "inProgress") or not exchange["whole"]:
                # The turn exists, or older messages lie outside what was read.
                return outcome("unknown", "question-not-in-recent-history", retryable=True)
            if waiting:
                return outcome("stalled", waiting, retryable=True)
            if unconfirmed:
                return outcome("unknown", "delivery-unconfirmed", retryable=True)
            if result["turn_state"] in ("ended", "idle", "running"):
                # Accepted by the harness and never shown to the session: nothing is consuming its queue, or
                # it is still behind the turn that is running.
                return outcome("stalled", "queued-not-started", retryable=True)
            return outcome("unknown", "unobserved", retryable=True)
        if ended:
            if said:
                return outcome("answered", answer=said, answer_source="turn",
                               **({"answer_truncated": True} if exchange.get("cut") else {}))
            return outcome("settled-no-reply", "no-final-message")
        if waiting:
            return outcome("stalled", waiting, retryable=True, partial_answer=said)
        if result["turn_state"] == "unknown":
            return outcome("unknown", "unobserved", retryable=True, partial_answer=said)
        return outcome("stalled", "turn-end-missing" if said else "turn-running", retryable=True, partial_answer=said)

    def _watching(self, exc, notify):
        """A delivery error, with the watcher started when the message may still have arrived."""
        dispatch = exc.details.get("dispatch")
        if not notify or not dispatch or dispatch.get("delivery_status") in (None, "failed", "pending"):
            return exc
        if dispatch.get("form") == "remote":
            watch = self._start_follower(dispatch["target_machine"]) if dispatch.get("follow") else None
        elif dispatch.get("form") == "outbox":
            watch = None
        else:
            watch = self._start_supervisor(dispatch["dispatch_id"])
        return Error(exc.code, exc.message, **{**exc.details, "watch": watch}) if watch else exc

    def _send_for(self, ref, text, idempotency_key, form, kind, rewake, from_host, from_ref, from_label, reply_to,
                  from_dispatch, waiting):
        """Store and deliver a message another machine sends for one of its sessions."""
        if kind not in _KINDS:
            raise Error("invalid_kind", f"--kind must be one of {', '.join(_KINDS)}.")
        if waiting:
            raise Error("invalid_argument", "--wait and --notify are unavailable with --from-host.")
        if not isinstance(from_host, str) or not from_host.strip() or ":" in from_host:
            raise Error("invalid_argument", "--from-host must be a host name.")
        if from_host == self.config.host:
            raise Error("invalid_argument", "--from-host names this host. Send without it.")
        origin = identity.native(from_ref) if from_ref else None
        if reply_to is not None:
            with self.store.snapshot():
                self._dispatch(reply_to)
        # The sending machine's dispatch ID lets a reply sent back there name the message it answers.
        return self._send(ref, text, idempotency_key, True, None, kind=kind, form=form, rewake=rewake,
                          reply_to=reply_to, origin=origin, origin_host=from_host, from_label=from_label,
                          remote_dispatch_id=from_dispatch)

    def _send(self, ref, text, idempotency_key, cross_group, expected, mark=True, **options):
        """Deliver on this machine, or hand to another. mark=False when the caller watches the turn itself."""
        with self.store.snapshot():
            away = self._destination(ref)
        if away is not None:
            return self._send_away(away, text, idempotency_key, **options)
        with self.store.routing() as routing_fd:
            saved = self._deliver(ref, text, idempotency_key, cross_group, expected, routing_fd, **options)
        target = Native(saved["target_harness"], saved["target_native_id"])
        notice = saved.get("notice") or {}
        if notice.get("deferred"):
            notice["waker"] = self._start_waker(target)
        self._annotate(target)
        if mark:
            self._mark_after(saved)
        return saved

    def _mark_after(self, saved):
        """Start the read marker after a delivery that may have started a turn in a harness with an unread marker.

        Not for a note, a duplicate, mail only stored, a notice a delivered one already covers, or a notice the
        waker delivers later: the waker starts the marker once it has.
        """
        notice = saved.get("notice") or {}
        if (saved.get("deduplicated") or (saved.get("kind") == "note" and not saved.get("idempotency_key", "").lower()
                                          .startswith(("spawn-", "staff-first:")))
                or saved.get("form") not in ("inline", "wake")
                or saved.get("delivery_status") not in ("queued", "completed")
                or notice.get("coalesced") or notice.get("deferred")):
            return
        started = self._start_marker(Native(saved["target_harness"], saved["target_native_id"]))
        if started:
            saved["mark_read"] = started

    # Other machines

    def _machine(self, name):
        if self.store.version < 4:
            raise Error("machine_not_found", f"No machine {name} is registered.")
        row = self.store.db.execute("SELECT * FROM machines WHERE host=? AND name=?",
                                    (self.config.host, name)).fetchone()
        if row is None:
            raise Error("machine_not_found", f"No machine {name} is registered. Add it with machine add.")
        return dict(row)

    def _refuse_remote(self, ref, hint, code="remote_ref", command=None):
        """Commands other than send and reply work on this machine only."""
        prefix = ref.partition(":")[0]
        if ":" in ref and prefix not in identity.PREFIXES and self.store.version >= 4 and self.store.db.execute(
                "SELECT 1 FROM machines WHERE host=? AND name=?", (self.config.host, prefix)).fetchone():
            if command:
                # Not a lookup that `on` could answer: the command itself does not reach other machines.
                raise Error(code, f"{command} is not available for a session on another machine ({ref}).",
                            machine=prefix)
            raise Error(code, f"{prefix} is another machine. {hint}", machine=prefix)

    def _destination(self, ref):
        """("remote", machine, ref) for MACHINE:ref, ("foreign", host, native) for a known foreign identity
        written host:harness:native-id, or None for a local reference."""
        prefix, sep, rest = ref.partition(":")
        if not sep or prefix in identity.PREFIXES or self.store.version < 4:
            return None
        row = self.store.db.execute("SELECT * FROM machines WHERE host=? AND name=?",
                                    (self.config.host, prefix)).fetchone()
        if row is not None:
            if not rest:
                raise Error("invalid_ref", "Expected MACHINE:group/alias or MACHINE:harness:native-id.")
            return "remote", dict(row), rest
        try:
            native = identity.native(rest)
        except Error:
            native = None
        known = native and self.store.db.execute(
            "SELECT 1 FROM dispatches WHERE host=? AND from_host=? AND from_harness=? AND from_native_id=? LIMIT 1",
            (self.config.host, prefix, native.harness, native.native_id)).fetchone()
        if not known:
            raise Error("unknown_machine", f"{prefix} is neither a registered machine nor a host that sent mail here.")
        return "foreign", prefix, native

    def _send_away(self, away, text, idempotency_key, kind="task", form="auto", rewake=False, reply_to=None,
                   remote_reply_to=None, follow=False, origin=None, **_):
        """Send to another machine, or leave mail for a foreign identity in the outbox."""
        _require_text(text, "Message")
        if origin is not None:
            raise Error("invalid_argument", "Mail for another machine is sent by a session on this one.")
        if away[0] == "foreign":
            _, host_name, native = away
            with self.store.snapshot():
                machine = self._machine_for_host(host_name)
                machine = self._machine(machine) if machine else None
            if machine is None:
                return self._outbox(host_name, native, text, idempotency_key, kind, reply_to)
            try:
                return self._send_remote(machine, str(native), text, idempotency_key, kind, form, rewake, reply_to,
                                         remote_reply_to, follow)
            except Error as exc:
                if exc.details.get("written") is not False or not exc.details.get("dispatch"):
                    raise
                # Nothing reached that machine. Its follower or sync fetches the mail from the outbox instead.
                return self._into_outbox(exc.details["dispatch"]["dispatch_id"], host_name, exc)
        _, machine, ref = away
        return self._send_remote(machine, ref, text, idempotency_key, kind, form, rewake, reply_to,
                                 remote_reply_to, follow)

    def _into_outbox(self, dispatch_id, host_name, push):
        """Turn a remote dispatch whose push failed before reaching the other machine into outbox mail."""
        with self.store.write() as db:
            db.execute(f"UPDATE dispatches SET form='outbox',target_host=?,delivery_status='stored',follow=0,"
                       f"error=?,updated_at=({NOW}) WHERE dispatch_id=?", (host_name, push.message, dispatch_id))
            saved = dict(db.execute("SELECT * FROM dispatches WHERE dispatch_id=?", (dispatch_id,)).fetchone())
        return {**saved, "notice": {"route": "outbox", "text": None, "coalesced": False,
                                    "push": {"code": push.code, "message": push.message}}}

    def _outbox(self, host_name, native, text, idempotency_key, kind, reply_to):
        """Store mail for a session on another machine. That machine fetches it with outbox."""
        caller = self._caller()
        key = str(uuid.uuid4()) if idempotency_key is None else _require_text(idempotency_key, "Idempotency key")
        request = [str(caller) if caller else None, f"{host_name}:{native}", text, kind, reply_to]
        digest = hashlib.sha256(json.dumps(request, ensure_ascii=False).encode()).hexdigest()
        with self.store.write() as db:
            sender = self.store.member_by_native(caller.harness, caller.native_id) if caller else None
            previous = db.execute("SELECT * FROM dispatches WHERE host=? AND idempotency_key=?",
                                  (self.config.host, key)).fetchone()
            if previous:
                if previous["payload_hash"] != digest:
                    raise Error("idempotency_conflict", "This key identifies a different sender, target or message.",
                                dispatch_id=previous["dispatch_id"])
                return {**dict(previous), "deduplicated": True}
            dispatch_id = str(uuid.uuid4())
            db.execute("INSERT INTO dispatches(dispatch_id,idempotency_key,host,payload_hash,from_member_id,"
                       "delivery_status,target_harness,target_native_id,target_host,kind,form,body,reply_to,"
                       "from_harness,from_native_id) VALUES(?,?,?,?,?,'stored',?,?,?,?,'outbox',?,?,?,?)",
                       (dispatch_id, key, self.config.host, digest, sender["id"] if sender else None,
                        native.harness, native.native_id, host_name, kind, text, reply_to,
                        caller.harness if caller else None, caller.native_id if caller else None))
            saved = dict(db.execute("SELECT * FROM dispatches WHERE dispatch_id=?", (dispatch_id,)).fetchone())
        return {**saved, "notice": {"route": "outbox", "text": None, "coalesced": False}}

    def _send_remote(self, machine, ref, text, idempotency_key, kind, form, rewake, reply_to, remote_reply_to,
                     follow):
        """Record a dispatch to another machine once, then run send there with this caller as the sender."""
        caller = self._caller()
        key = str(uuid.uuid4()) if idempotency_key is None else _require_text(idempotency_key, "Idempotency key")
        request = [str(caller) if caller else None, f"{machine['name']}:{ref}", text, kind, reply_to]
        digest = hashlib.sha256(json.dumps(request, ensure_ascii=False).encode()).hexdigest()
        try:
            native = identity.native(ref)
        except Error:
            native = Native("", "")
        with self.store.write() as db:
            sender = self.store.member_by_native(caller.harness, caller.native_id) if caller else None
            previous = db.execute("SELECT * FROM dispatches WHERE host=? AND idempotency_key=?",
                                  (self.config.host, key)).fetchone()
            if previous:
                if previous["payload_hash"] != digest:
                    raise Error("idempotency_conflict", "This key identifies a different sender, target or message.",
                                dispatch_id=previous["dispatch_id"])
                if previous["delivery_status"] in ("queued", "completed", "stored"):
                    return {**dict(previous), "deduplicated": True}
                # The other machine keeps the same key, so a retry cannot deliver twice.
                dispatch_id = previous["dispatch_id"]
            else:
                dispatch_id = str(uuid.uuid4())
                db.execute("INSERT INTO dispatches(dispatch_id,idempotency_key,host,payload_hash,from_member_id,"
                           "delivery_status,target_harness,target_native_id,kind,form,body,reply_to,from_harness,"
                           "from_native_id,target_machine,target_ref,follow)"
                           " VALUES(?,?,?,?,?,'pending',?,?,?,'remote',?,?,?,?,?,?,?)",
                           (dispatch_id, key, self.config.host, digest, sender["id"] if sender else None,
                            native.harness, native.native_id, kind, text, reply_to,
                            caller.harness if caller else None, caller.native_id if caller else None,
                            machine["name"], ref, int(bool(follow))))
            label = f"{sender['group_name']}/{sender['alias']}" if sender else None
        args = ["send", ref, "-", "--idempotency-key", key, "--kind", kind, "--form", form]
        if caller:
            args += ["--from-host", self.config.host, "--from", str(caller), "--from-dispatch", dispatch_id]
            if label:
                args += ["--from-label", label]
        if rewake:
            args.append("--rewake")
        if remote_reply_to:
            args += ["--reply-to", remote_reply_to]
        receipt, failure = {}, None
        written = None
        try:
            reply = remote.run(self.config, machine, [*args, "--json"], stdin=text)
        except Error as exc:
            status, failure, written = "failed", exc, exc.details.get("written")
        else:
            document, error = reply.document, reply.error
            if reply.code is None:
                status = "unknown"
                failure = Error("remote_unconfirmed", f"{machine['name']} did not answer in time. Retry with "
                                f"--idempotency-key {key}; the other machine delivers it once.")
            elif error is not None:
                receipt = (error.get("details") or {}).get("dispatch") or {}
                # Without a receipt the other machine refused the message before storing it.
                status = receipt.get("delivery_status") or "failed"
                failure = Error(error.get("code", "remote_error"), f"{machine['name']}: {error.get('message', '')}")
            elif isinstance(document, dict) and document.get("dispatch_id"):
                receipt = document
                status = receipt.get("delivery_status") or "unknown"
                if status not in ("queued", "completed", "stored"):
                    failure = Error("remote_delivery_failed", f"{machine['name']} stored the message, delivery "
                                    f"status {status}. {receipt.get('error') or ''}".strip())
            else:
                status = "unknown"
                detail = (reply.stderr or reply.stdout).strip()
                failure = Error("remote_unconfirmed", f"{machine['name']}: unexpected answer (exit {reply.code})."
                                + (f" {detail}" if detail else ""))
        with self.store.write() as db:
            db.execute(f"UPDATE dispatches SET delivery_status=?,remote_status=?,remote_dispatch_id="
                       f"COALESCE(?,remote_dispatch_id),target_harness=COALESCE(?,target_harness),"
                       f"target_native_id=COALESCE(?,target_native_id),error=?,updated_at=({NOW}) WHERE dispatch_id=?",
                       (status, receipt.get("delivery_status"), receipt.get("dispatch_id"),
                        receipt.get("target_harness"), receipt.get("target_native_id"),
                        failure.message if failure else None, dispatch_id))
            if receipt.get("host"):
                db.execute(f"UPDATE machines SET remote_host=?,updated_at=({NOW}) WHERE host=? AND name=? "
                           "AND remote_host IS NOT ?", (receipt["host"], self.config.host, machine["name"],
                                                        receipt["host"]))
            saved = dict(db.execute("SELECT * FROM dispatches WHERE dispatch_id=?", (dispatch_id,)).fetchone())
        saved["notice"] = {"route": f"machine:{machine['name']}", "remote": receipt.get("notice")}
        if failure:
            extra = {} if written is None else {"written": written}
            raise Error(failure.code, failure.message, dispatch=saved, machine=machine["name"], **extra) from failure
        return saved

    def _deliver(self, ref, text, idempotency_key, cross_group, expected, routing_fd,
                 kind="task", form="auto", reply_to=None, rewake=False, origin=None, origin_host=None,
                 from_label=None, remote_dispatch_id=None, preamble=None, answer_in_turn=False, expect_native=None,
                 merge=False, starts_turn=False, **_):
        """Store a message and hand it over. preamble is framing for the session (a spawn's room and identity):
        it follows the task's header line in the text the session is shown, and is kept with the body only when
        the session reads the body from its mail."""
        _require_text(text, "Message")
        if kind not in _KINDS:
            raise Error("invalid_kind", f"Unknown message kind {kind!r}.")
        if form not in _FORMS:
            raise Error("invalid_form", f"--form must be one of {', '.join(_FORMS)}.")
        if kind == "note" and starts_turn:
            # A spawn's or staff's standby message: a note, so nothing waits on it, that still gives the session
            # its first turn (and its charter): the whole text when it fits the queue, else stored with the
            # one-line notice, as a task would be. Its key marks it (_PROMPTS), so later notices count it too.
            if not (idempotency_key or "").lower().startswith(("spawn-", "staff-first:")):
                raise Error("invalid_argument", "Only a spawn's or staff's first message is a note that starts a turn.")
            form = "auto"
        elif kind == "note":
            # A note never notifies or starts a turn. It waits for the next check.
            if form == "inline":
                raise Error("invalid_form", "A note is always stored for the next check. Drop --form inline.")
            form = "wake"
        key = str(uuid.uuid4()) if idempotency_key is None else _require_text(idempotency_key, "Idempotency key")
        # Hosts run front-end commands, so they are asked before the write transaction.
        # The routing lock keeps the binding resolved here until delivery ends.
        with self.store.snapshot():
            target = Native(*_target(self.resolve(ref)).split(":", 1))
        adapter = self.adapters[target.harness]
        mailbox = _mailbox(adapter)
        if mailbox:
            # An application reads its mailbox itself: whatever form was asked, the mail is only stored.
            form = "wake"
        quiet = kind == "note" and not starts_turn
        route = (None, None) if mailbox or quiet or form == "inline" else self._route(adapter, target)
        turns = route[0] == "adapter" if route[0] is not None else self._takes_turns(adapter, target)
        coalesced = False
        with self.store.write() as db:
            # origin sends on behalf of another session, as the supervisor does for the session that settled.
            # With origin_host that session is on another machine and has no member row here.
            caller = origin if origin_host else origin or self._caller()
            sender = self.store.member_by_native(caller.harness, caller.native_id) if caller and not origin_host \
                else None
            member = self.resolve(ref)
            if (member["harness"], member["native_id"]) != (target.harness, target.native_id):
                raise Error("routing_busy", "The target binding changed during delivery. Retry the send.")
            if expected is not None and member["id"] != expected:
                raise Error("unregistered_target", "Sending requires an active registration for this target.")
            if expect_native is not None and _target(member) != expect_native:
                raise Error("binding_mismatch", f"{ref} is bound to {_target(member)}, not {expect_native}.",
                            bound=_target(member), expected=expect_native)
            if member["id"] is not None:
                self._cross_guard(sender, member["group_id"], cross_group)
            unread = self._unread(target.harness, target.native_id)
            if form == "auto":
                if turns and len(text) <= _INLINE_LIMIT and not unread:
                    form = "inline"
                else:
                    form = "wake"
                    # A task needs a session that can be woken now. Other kinds may wait for check.
                    if route[0] is None and kind == "task":
                        raise Error("unsupported_send", f"{member['harness']} sessions cannot be handed a task and "
                                    "no front-end shows this one, so nothing can start it now. Use --form wake to "
                                    "leave the message: the session reads it at its next session-dns check (a "
                                    "Claude Code session is told when its current turn ends).")
            if form == "inline" and not turns:
                raise Error("unsupported_send", f"{member['harness']} supports transcript reads only for routing.")
            target_key = member["id"] if member["id"] is not None else _target(member)
            who = (f"{origin_host}:{caller}" if origin_host else str(caller)) if caller else origin_host
            request = [who, sender["id"] if sender else None, target_key, text]
            if kind != "task" or reply_to is not None:
                request += [kind, reply_to]
            digest = hashlib.sha256(json.dumps(request, ensure_ascii=False).encode()).hexdigest()
            previous = db.execute("SELECT * FROM dispatches WHERE host=? AND idempotency_key=?",
                                  (self.config.host, key)).fetchone()
            if previous:
                if previous["payload_hash"] != digest:
                    raise Error("idempotency_conflict", "This key identifies a different sender, target or message.",
                                dispatch_id=previous["dispatch_id"])
                if previous["delivery_status"] in ("queued", "completed", "stored"):
                    return {**dict(previous), "deduplicated": True}
                raise Error("dispatch_already_attempted", "Inspect the existing receipt before retrying.",
                            dispatch=dict(previous))
            if form == "wake" and route[0] is not None and not rewake:
                # One delivered notice covers later mail until the addressee runs check.
                coalesced = bool(db.execute(f"SELECT 1 FROM dispatches WHERE {_UNREAD} AND wake_count > 0",
                                            (self.config.host, target.harness, target.native_id)).fetchone())
            delivering = form == "inline" or (route[0] is not None and not coalesced)
            framed = f"{preamble}\n\n{text}" if preamble else text
            dispatch_id = str(uuid.uuid4())
            db.execute("INSERT INTO dispatches(dispatch_id,idempotency_key,host,payload_hash,"
                       "from_member_id,to_member_id,delivery_status,target_harness,target_native_id,"
                       "kind,form,body,reply_to,from_harness,from_native_id,from_host,from_label,remote_dispatch_id)"
                       " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (dispatch_id, key, self.config.host, digest, sender["id"] if sender else None, member["id"],
                        "pending" if delivering else "stored", member["harness"], member["native_id"],
                        kind, form, text if form == "inline" else framed, reply_to,
                        caller.harness if caller else None, caller.native_id if caller else None, origin_host,
                        from_label, remote_dispatch_id))
            if origin_host:
                label = self._foreign_label(origin_host, caller, from_label)
            else:
                label = self._label(caller) if caller else "terminal"
            if form == "inline":
                payload = framed
                if kind == "task" and caller:
                    # Whom to answer and how, as other mail has; a spawn's first task too.
                    payload = (f"[session-dns] task {dispatch_id} from {label}. Answer: {_reply_command(dispatch_id)}. "
                               f"When finished: session-dns report --done '<summary>'.\n\n{framed}")
                elif kind == "question" and answer_in_turn:
                    # ask reads the answer from the turn this message starts, so a target that cannot write
                    # mail still answers.
                    payload = (f"[session-dns] question from {label} (message {dispatch_id}). The asker is waiting: "
                               f"give the answer as your final message of this turn.\n\n{text}")
                elif kind == "note" and starts_turn:
                    payload = f"[session-dns] note from {label} (message {dispatch_id}); no answer needed.\n\n{framed}"
                elif kind != "task":
                    answer = f" Answer with `{_reply_command(dispatch_id)}`." if caller else ""
                    payload = f"[session-dns] {kind} from {label} (message {dispatch_id}).{answer}\n\n{text}"
            elif quiet:
                payload = None
            else:
                rows = db.execute(f"SELECT * FROM dispatches WHERE {_UNREAD} ORDER BY rowid",
                                  (self.config.host, target.harness, target.native_id)).fetchall()
                payload = _notice(len(rows), self._senders(rows), _notice_number(rows))
                # The notice already waiting keeps its number: nothing new is announced.
                current = _notice(len(rows), self._senders(rows), max(1, _notice_number(rows) - 1))
            if not delivering:
                saved = dict(db.execute("SELECT * FROM dispatches WHERE dispatch_id=?", (dispatch_id,)).fetchone())
        if not delivering:
            name = f"host:{route[1][0][0].name}" if route[0] == "host" else route[0]
            notice = {"route": name, "text": payload, "coalesced": coalesced}
            if mailbox:
                notice.update(text=None, mailbox=True)
            elif quiet or payload is None:
                notice["quiet"] = True
            elif coalesced and route[0] == "adapter" and _edits_queue(adapter):
                # A notice still waiting in the queue says how much mail there is and from whom.
                notice["rewritten"] = bool(self._rewrite_notice(adapter, target, current, prune=False))
                if notice["rewritten"]:
                    notice["text"] = current
            return {**saved, "notice": notice}
        merged = None
        if form == "inline" and merge and kind != "question":
            merged = self._append_queued(adapter, target, caller, origin_host, payload, dispatch_id)
        if merged:
            status, failure = "queued", None
            receipt = {"route": "adapter", "status": "queued", "queue_id": merged[0],
                       "clientUserMessageId": merged[1], "merged": True, "merged_into": merged[2]}
        elif form == "wake":
            status, receipt, failure = self._hand_off_notice(route, adapter, target, payload, routing_fd)
        else:
            status, receipt, failure = self._hand_off(("adapter", None), adapter, target, payload, routing_fd,
                                                      fallback=False)
        found = None
        if form == "inline" and status in ("failed", "unknown"):
            # An answer is always kept; other mail only when a front-end shows the session, since a target the
            # harness refuses and nothing shows may not exist at all.
            found = self._showing(target) if kind in _ANSWERS or status == "failed" else []
        if found is not None and (kind in _ANSWERS or found):
            # The harness refused the text (another client may hold the thread) or cannot confirm an answer:
            # keep it as wake mail, which check reads, and announce it through a front-end or the waker.
            refused = {"route": "adapter", "status": status, "code": failure.code, "message": failure.message}
            form = "wake"
            with self.store.write() as db:
                # The session now reads the body from its mail, so the body carries the framing.
                db.execute(f"UPDATE dispatches SET form='wake',body=?,error=?,updated_at=({NOW}) WHERE dispatch_id=?",
                           (framed, failure.message, dispatch_id))
                rows = db.execute(f"SELECT * FROM dispatches WHERE {_UNREAD} ORDER BY rowid",
                                  (self.config.host, target.harness, target.native_id)).fetchall()
                payload = _notice(len(rows), self._senders(rows), _notice_number(rows))
            status, receipt, failure = self._hand_off(("host", found), adapter, target, payload, routing_fd,
                                                      refused=refused, notice=True)
        refusal = (receipt.get("refused") or {}).get("message")
        with self.store.write() as db:
            db.execute(f"UPDATE dispatches SET delivery_status=?,queue_id=?,turn_id=?,client_user_message_id=?,"
                       f"error=?,updated_at=({NOW}) WHERE dispatch_id=?",
                       (status, receipt.get("queue_id"), receipt.get("turnId"), receipt.get("clientUserMessageId"),
                        failure.message if failure else refusal, dispatch_id))
            # A late notice is counted when its text is made, not when it is queued.
            if form == "wake" and status in ("queued", "completed") and not receipt.get("late"):
                db.execute(_COUNT_NOTICE, (self.config.host, target.harness, target.native_id))
            saved = dict(db.execute("SELECT * FROM dispatches WHERE dispatch_id=?", (dispatch_id,)).fetchone())
        if receipt.get("merged_into"):
            saved["merged_into"] = receipt["merged_into"]
        if form == "wake":
            saved["notice"] = {"route": receipt.get("route"), "text": payload, "coalesced": False}
            if receipt.get("merged"):
                saved["notice"]["merged"] = True
            if receipt.get("late"):
                saved["notice"]["late"] = True
            if receipt.get("withdrawn"):
                saved["notice"]["withdrawn"] = True
            if receipt.get("deferred"):
                saved["notice"].update(deferred=True, busy=receipt.get("busy"))
            if receipt.get("refused"):
                saved["notice"]["refused"] = receipt["refused"]
            if receipt.get("receipt"):
                # The host's own word on confirmation, e.g. none when queued only means written.
                saved["notice"]["receipt"] = receipt["receipt"]
        if failure:
            raise Error(failure.code, failure.message, dispatch=saved) from failure
        return saved

    def nudge(self, ref):
        """Deliver the mail notice again to a target with unread wake mail."""
        with self.store.routing() as routing_fd:
            with self.store.snapshot():
                self._refuse_remote(ref, None, command="nudge")
                member = self.resolve(ref)
                target = Native(member["harness"], member["native_id"])
                if _mailbox(self.adapters.get(target.harness)):
                    raise Error("mailbox_target", f"{self._label(target)} is an application mailbox: its "
                                "application reads it with session-dns inbox or check. There is no session to "
                                "notify.")
                rows = [] if self.store.version < 3 else self.store.db.execute(
                    f"SELECT * FROM dispatches WHERE {_UNREAD} ORDER BY rowid",
                    (self.config.host, target.harness, target.native_id)).fetchall()
                if not rows:
                    raise Error("no_unread_mail", f"{self._label(target)} has no unread mail.")
                text = _notice(len(rows), self._senders(rows), _notice_number(rows))
            adapter = self.adapters[target.harness]
            route = self._route(adapter, target)
            result = {"target": str(target), "unread": len(rows), "route": None, "notice": text}
            if route[0] is None:
                return {**result, "delivery_status": "stored"}
            status, receipt, failure = self._hand_off_notice(route, adapter, target, text, routing_fd)
            if status in ("queued", "completed") and not receipt.get("late"):
                with self.store.write() as db:
                    db.execute(_COUNT_NOTICE, (self.config.host, target.harness, target.native_id))
        if status in ("queued", "completed") and not receipt.get("deferred"):
            started = self._start_marker(target)
            if started:
                result["mark_read"] = started
        result.update(route=receipt.get("route"), delivery_status=status, queue_id=receipt.get("queue_id"),
                      client_user_message_id=receipt.get("clientUserMessageId"))
        if receipt.get("merged"):
            result["merged"] = True
        if receipt.get("withdrawn"):
            result["withdrawn"] = True
        if receipt.get("refused"):
            result["refused"] = receipt["refused"]
        if receipt.get("deferred"):
            result.update(deferred=True, busy=receipt.get("busy"), waker=self._start_waker(target))
        if failure:
            raise Error(failure.code, failure.message, nudge=result) from failure
        self._annotate(target)
        return result

    def _header(self, row, now):
        """One line's worth of a message: who, what kind, how old, its first line and how long it is."""
        body = row["body"] or ""
        first = next((line.strip() for line in body.splitlines() if line.strip()), "")
        if len(first) > _HEADER_LINE:
            first = first[:_HEADER_LINE - 1] + "…"
        sent = _activity(row["created_at"])
        message = self._message(row)
        return {**{key: message[key] for key in ("id", "kind", "from", "from_ref", "from_native", "created_at",
                                                 "reply_to", "room")},
                "age_seconds": int((now - sent).total_seconds()) if sent else None,
                "first_line": first, "body_length": len(body)}

    def check(self, peek=False, brief=False, message_id=None):
        """Return the caller's unread wake mail, oldest first, and mark it read unless peeking.

        brief lists the same mail one header each (see _header) and marks nothing. message_id returns that one
        message, whole, and marks only it read.
        """
        caller = self._require_caller("check")
        if brief and message_id is not None:
            raise Error("invalid_argument", "--brief lists the unread mail; --id opens one message. Pick one.")
        if message_id is not None:
            return self._open_message(caller, message_id, peek)
        if self.store.version < 3:
            return {"self": str(caller), "messages": [], "scope": _scope(False)}
        if brief:
            with self.store.snapshot():
                rows = self.store.db.execute(f"SELECT * FROM dispatches WHERE {_UNREAD} ORDER BY rowid",
                                             (self.config.host, caller.harness, caller.native_id)).fetchall()
                now = datetime.now(timezone.utc)
                return {"self": self._label(caller), "brief": True, "messages": [self._header(r, now) for r in rows],
                        "scope": _scope(any(_col(row, "from_host") for row in rows))}
        mark = not peek and not self.readonly
        with (self.store.write() if mark else self.store.snapshot()):
            db = self.store.db
            where = (self.config.host, caller.harness, caller.native_id)
            rows = db.execute(f"SELECT * FROM dispatches WHERE {_UNREAD} ORDER BY rowid", where).fetchall()
            messages = [self._message(row) for row in rows]
            if mark and rows:
                db.execute(f"UPDATE dispatches SET read_at=({NOW}) WHERE {_UNREAD}", where)
            label = self._label(caller)
        if mark:
            # Also when nothing was unread: a notice may outlive mail that an earlier check read.
            self._withdraw_notices(caller)
            self._annotate(caller)
        return {"self": label, "messages": messages, "scope": _scope(any(_col(row, "from_host") for row in rows))}

    def _open_message(self, caller, message_id, peek):
        """One message addressed to the caller, whole; marked read when it is unread wake mail, unless peeking."""
        mark = not peek and not self.readonly
        with (self.store.write() if mark else self.store.snapshot()):
            row = self._dispatch(message_id)
            received = self.store.db.execute(f"SELECT 1 FROM dispatches WHERE dispatch_id=? AND "
                                             f"{self._arrived(here=True)}",
                                             (message_id,)).fetchone()
            if (row["target_harness"], row["target_native_id"]) != (caller.harness, caller.native_id) \
                    or not received:
                raise Error("not_addressee", f"Message {message_id} is not addressed to this session, or did not "
                            "reach it.")
            marked = mark and row["form"] == "wake" and row["read_at"] is None
            if marked:
                self.store.db.execute(f"UPDATE dispatches SET read_at=({NOW}) WHERE dispatch_id=?", (message_id,))
                row = self._dispatch(message_id)
            message = self._message(row)
            label = self._label(caller)
            unread = self._unread(caller.harness, caller.native_id)
        if marked:
            # Withdrawn only once nothing that a notice announces is left unread.
            self._withdraw_notices(caller)
            self._annotate(caller)
        return {"self": label, "opened": message_id, "messages": [message], "unread": unread,
                "scope": _scope(bool(_col(row, "from_host")))}

    def inbox(self, sent=False, all=False, limit=20, since=None):
        """List the caller's mail without marking it. Read wake mail is hidden unless all is set.

        Newest first; with since (a message ID), only what was written after that message, oldest first, so
        that a program can poll with the last ID it saw instead of reading everything again.
        """
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise Error("invalid_limit", "--limit must be a positive integer.")
        caller = self._require_caller("inbox")
        version = self.store.version
        if version < 2:
            return {"self": str(caller), "sent": sent, "messages": [], "unread": 0}
        # Older registries are read as they are, with the defaults version 3 gives existing rows.
        columns = "*" if version >= 3 else ("*, 'task' AS kind, 'inline' AS form, NULL AS body, NULL AS reply_to, "
                                            "NULL AS read_at, NULL AS from_harness, NULL AS from_native_id")
        host = self.config.host
        if sent:
            # Rows written before version 3 name the sender only through its member row.
            where = "host=? AND from_member_id IN (SELECT id FROM members WHERE host=? AND harness=? AND native_id=?)"
            args = [host, host, caller.harness, caller.native_id]
            if version >= 3:
                where = f"({where}) OR (host=? AND from_harness=? AND from_native_id=?)"
                args += [host, caller.harness, caller.native_id]
        else:
            where = "host=? AND target_harness=? AND target_native_id=?"
            if version >= 3:
                # A report nobody received is the caller's own record, and mail for another machine is
                # this machine's copy of it: neither is mail the caller received.
                where += " AND form NOT IN ('record','remote','outbox')"
            if not all and version >= 3:
                where += " AND NOT (form='wake' AND read_at IS NOT NULL)"
            args = [host, caller.harness, caller.native_id]
        order = "DESC"
        with self.store.snapshot():
            if since is not None:
                after = self.store.db.execute("SELECT rowid FROM dispatches WHERE host=? AND dispatch_id=?",
                                              (host, since)).fetchone()
                if after is None:
                    raise Error("dispatch_not_found", f"No message {since} on this host.")
                where, args, order = f"({where}) AND rowid>?", [*args, after[0]], "ASC"
            rows = self.store.db.execute(f"SELECT {columns} FROM dispatches WHERE {where} "
                                         f"ORDER BY rowid {order} LIMIT ?", [*args, limit]).fetchall()
            return {"self": self._label(caller), "sent": sent, "messages": [self._message(row) for row in rows],
                    "unread": self._unread(caller.harness, caller.native_id)}

    def reply(self, message_id, text, notify=None):
        """Answer a message addressed to the caller. The reply goes to the original sender.

        notify watches the sender afterwards, as send --notify does. It is on by default when the message was a
        question, a settled or a done from a session the caller spawned: the answer restarts that session's work.
        """
        caller = self._require_caller("reply")
        with self.store.snapshot():
            row = self._dispatch(message_id)
            if (row["target_harness"], row["target_native_id"]) != (caller.harness, caller.native_id) \
                    or _col(row, "form") == "record":
                raise Error("not_addressee", "Only the session a message was addressed to can reply to it.")
            sender = self._sender(row)
            if notify is None:
                notify = False
                if sender is not None and row["kind"] in ("question", "settled", "done") and not _col(row, "from_host"):
                    child = self.store.member_by_native(sender.harness, sender.native_id)
                    parent = self.store.member_by_native(caller.harness, caller.native_id)
                    notify = bool(child and parent and child.get("spawned_by") == parent["id"])
        if sender is None:
            raise Error("no_sender", "The message has no sender identity to answer.")
        try:
            if _col(row, "from_host"):
                # The sender is on another machine: send it there, or leave it in the outbox for that machine.
                saved = self._send_away(("foreign", row["from_host"], sender), text, None, kind="reply",
                                        reply_to=row["dispatch_id"], remote_reply_to=row["remote_dispatch_id"],
                                        follow=notify)
            else:
                # An answer joins the caller's own message still waiting in the sender's queue, unless the
                # turn it starts is watched.
                saved = self._send(str(sender), text, None, True, None, kind="reply", reply_to=row["dispatch_id"],
                                   mark=not notify, merge=not notify)
        except Error as exc:
            raise self._watching(exc, notify) from exc
        if notify and saved.get("form") == "remote":
            saved["watch"] = self._start_follower(saved["target_machine"])
        elif notify and saved.get("form") != "outbox":
            saved["watch"] = self._start_supervisor(saved["dispatch_id"])
        return saved

    def _arrived(self, alias="", here=False):
        """The arrival test (arrived()) as SQL for this registry's version."""
        return _arrival(alias, self.store.version, here)

    def _open_items(self, db, caller, kind, parent=None):
        """The open tasks or questions the caller received from a session, newest first.

        Only letters that arrived at the caller count (arrived()). A task is open until a report of the caller
        bound to it (reply_to) arrived; a reply alone does not end it, nor does a report that was refused or
        failed on the way. A question is open until such a report or a reply arrived, or until its turn is
        closed. A spawn's own first task
        counts as a task; with a parent it counts even without a sender, as the parent stands for whoever spawned
        the session.
        """
        answered = "AND kind IN ('done','failed') " if kind == "task" else "AND kind IN ('reply','done','failed') "
        for row in db.execute(
                "SELECT * FROM dispatches WHERE host=? AND target_harness=? AND target_native_id=? AND kind=? "
                f"AND {self._arrived(here=True)} ORDER BY rowid DESC",
                (self.config.host, caller.harness, caller.native_id, kind)).fetchall():
            if self._sender(row) is None and not (parent is not None and _spawn_task(row)):
                continue
            if db.execute(f"SELECT 1 FROM dispatches WHERE host=? AND reply_to=? {answered}"
                          f"AND from_harness=? AND from_native_id=? AND {self._arrived()}",
                          (self.config.host, row["dispatch_id"], caller.harness, caller.native_id)).fetchone():
                continue
            if kind == "question" and self.store.version >= 4 and row["closed_at"]:
                continue
            yield row

    def _task_recipient(self, row, parent):
        """Who receives a report bound to this task: ("local", native) or ("foreign", host, native)."""
        if parent is not None and _spawn_task(row):
            return ("local", parent)
        sender = self._sender(row)
        return ("foreign", row["from_host"], sender) if _col(row, "from_host") else ("local", sender)

    def _named_recipient(self, to, parent):
        """What --to names, in _task_recipient's terms plus ("label", host, ref) for MACHINE:room/alias, or None
        when it names nothing a task could come from (the send then says what is wrong)."""
        if to == "parent":
            return ("local", parent)
        try:
            away = self._destination(to)
            if away is None:
                member = self._resolve(to)
                return ("local", Native(member["harness"], member["native_id"]))
            if away[0] == "foreign":
                return away
            _, machine, ref = away
            host = machine.get("remote_host") or machine["name"]
            try:
                return ("foreign", host, identity.native(ref))
            except Error:
                return ("label", host, ref)
        except Error:
            return None

    def _sent_by(self, row, parent, named):
        if named is None:
            return False
        if named[0] == "label":
            return _col(row, "from_host") == named[1] and _col(row, "from_label") == named[2]
        return self._task_recipient(row, parent) == named

    def report(self, summary, failed=False, handoff=None, to=None):
        """Record a final checkin and tell whoever gave the caller its work that it is done or failed.

        The recipient, in order: to (the word parent names the caller's parent); else the sender of the newest
        open task to the caller (the parent, for the spawn's own first task when there is a parent); else the
        sender of the newest unanswered question; else its parent; else nobody. A report bound to a task leaves
        a newer question open, and the result names it. With to, the report is bound to the newest open task
        whose report would go to that recipient, if any. A report that reaches someone other than an existing
        parent sends the parent a one-line note as well. With nobody to tell, the outcome is only recorded: the
        checkin card and a ledger row that tree reads.
        """
        _require_text(summary, "Summary")
        caller = self._require_caller("report")
        task, target, question = None, None, None
        with self.store.write() as db:
            member = self.store.member_by_native(caller.harness, caller.native_id)
            if member:
                self._record_note(member, ("Failed: " if failed else "Done: ") + summary, handoff)
            parent = None
            if member and member.get("spawned_by"):
                # The parent's session receives the report even after it left its room.
                parent = db.execute("SELECT harness,native_id FROM members WHERE id=? AND host=?",
                                    (member["spawned_by"], self.config.host)).fetchone()
            parent = Native(parent["harness"], parent["native_id"]) if parent else None
            question = next(self._open_items(db, caller, "question"), None)
            tasks = self._open_items(db, caller, "task", parent=parent)
            if to == "parent" and parent is None:
                raise Error("no_parent", "No parent is recorded for this session. Name the recipient with "
                            "--to REF (a member in a room called parent: --to ROOM/parent).")
            if to is not None:
                target = str(parent) if to == "parent" else to
                named = self._named_recipient(to, parent)
                task = next((row for row in tasks if self._sent_by(row, parent, named)), None)
            else:
                task = next(tasks, None)
                if task is not None and _spawn_task(task) and parent is not None:
                    # The parent stands for whoever spawned the session; the report still closes that task.
                    target = str(parent)
                elif task is None and question is not None:
                    task, question = question, None
                elif task is None and parent is not None:
                    target = str(parent)
            if question is not None:
                question = {"id": question["dispatch_id"], "from": self._sender_label(question),
                            "reply_command": _reply_command(question["dispatch_id"])}
            card = self.store.member_by_native(caller.harness, caller.native_id)
        body = summary + (f"\n\nHandoff: {handoff}" if handoff else "")
        kind = "failed" if failed else "done"
        if task is None and target is None:
            result = {"member": card, "dispatch": self._record_report(caller, member, kind, body),
                      "notified": None,
                      "hint": "Nobody was notified: no open task or question names a sender and no parent is "
                              f"recorded. The outcome is recorded. To tell someone: session-dns report --{kind} "
                              "'<summary>' --to REF."}
            self._annotate(caller)
            return result
        if task is not None and target is not None:
            # A recipient named or standing in for the sender: the report is bound to that task wherever it goes.
            dispatch = self._send(target, body, None, True, None, kind=kind, reply_to=task["dispatch_id"],
                                  remote_reply_to=_col(task, "remote_dispatch_id"), merge=True)
        elif task is not None and _col(task, "from_host"):
            dispatch = self._send_away(("foreign", task["from_host"], self._sender(task)), body, None, kind=kind,
                                       reply_to=task["dispatch_id"], remote_reply_to=task["remote_dispatch_id"])
        elif task is not None:
            dispatch = self._send(str(self._sender(task)), body, None, True, None, kind=kind,
                                  reply_to=task["dispatch_id"], merge=True)
        else:
            dispatch = self._send(target, body, None, True, None, kind=kind, merge=True)
        result = {"member": card, "dispatch": dispatch}
        if question is not None:
            result["unanswered"] = question
        reached = Native(dispatch["target_harness"], dispatch["target_native_id"])
        if parent is not None and (dispatch.get("form") in ("remote", "outbox") or reached != parent):
            result["parent_copy"] = self._copy_to_parent(caller, parent, kind, summary, dispatch)
        self._annotate(caller)
        return result

    def _record_report(self, caller, member, kind, body):
        """Keep a report nobody receives in the ledger: a row from and to the caller, already read, form record,
        so that tree and wait show the outcome while no mailbox lists it as mail."""
        request = [str(caller), kind, body]
        digest = hashlib.sha256(json.dumps(request, ensure_ascii=False).encode()).hexdigest()
        dispatch_id = str(uuid.uuid4())
        with self.store.write() as db:
            db.execute("INSERT INTO dispatches(dispatch_id,idempotency_key,host,payload_hash,from_member_id,"
                       "to_member_id,delivery_status,target_harness,target_native_id,kind,form,body,read_at,"
                       f"from_harness,from_native_id) VALUES(?,?,?,?,?,?,'recorded',?,?,?,'record',?,({NOW}),?,?)",
                       (dispatch_id, "report-" + dispatch_id, self.config.host, digest,
                        member["id"] if member else None, None, caller.harness,
                        caller.native_id, kind, body, caller.harness, caller.native_id))
            return dict(db.execute("SELECT * FROM dispatches WHERE dispatch_id=?", (dispatch_id,)).fetchone())

    def _copy_to_parent(self, caller, parent, kind, summary, dispatch):
        """Tell the parent in one line that the caller reported to someone else. Never fails the report."""
        first = next((line.strip() for line in summary.splitlines() if line.strip()), "")
        if len(first) > 160:
            first = first[:159] + "…"
        with self.store.snapshot():
            who = self._label(caller)
            to = self._addressee_label(dispatch)
        text = f"{who} reported {kind} to {to} (message {dispatch['dispatch_id']}): {first}"
        try:
            saved = self._send(str(parent), text, None, True, None, kind="note")
        except Error as exc:
            return {"error": {"code": exc.code, "message": exc.message}}
        return saved

    def tree(self, ref=None, live=False, subagents=False, everything=False):
        """The forest of active members by spawner. Roots have no active parent in the selection. With subagents,
        each member row also lists the subagents its harness records show (see the subagents module). With no
        REF, a room nobody wrote to, wrote from or changed for TREE_QUIET_DAYS is left out and named in `quiet`
        (everything=True keeps it): finished work nobody archived would otherwise fill the view and be probed."""
        with self.store.snapshot():
            members = [dict(row) for row in self.store.db.execute(
                ACTIVE_MEMBER + " ORDER BY g.name, m.alias", (self.config.host,))]
            outside = {m["id"]: f"{m['group_name']}/{m['alias']}" for m in members}
            quiet = [] if ref is not None or everything else self._quiet_rooms(members)
            if quiet:
                names = {room["group"] for room in quiet}
                members = [m for m in members if m["group_name"] not in names]
            root = None
            if ref is not None and ref.startswith("@"):
                group = self.store.group(identity.slug(ref[1:]))
                members = [m for m in members if m["group_id"] == group["id"]]
            elif ref is not None:
                root = self._resolve(ref)
                if root["id"] is None:
                    raise Error("member_not_found", "Target is unregistered.")
            nodes = {}
            for m in members:
                last = self.store.db.execute(
                    "SELECT delivery_status FROM dispatches WHERE to_member_id=? ORDER BY rowid DESC LIMIT 1",
                    (m["id"],)).fetchone()
                nodes[m["id"]] = {"ref": f"{m['group_name']}/{m['alias']}", "native": _target(m),
                                  "role": m["role"], "status_note": m["status_note"],
                                  "unread": self._unread(m["harness"], m["native_id"]),
                                  "shown": self._shown(Native(m["harness"], m["native_id"])),
                                  "last_dispatch": last["delivery_status"] if last else None,
                                  "id": m["id"], "host": self.config.host, "parent": None,
                                  **self._work(m), "children": []}
                if self.store.version >= 4:
                    # Sessions on other machines this member sent to, as leaves with the last status.
                    leaves = {}
                    for row in self.store.db.execute(
                            "SELECT target_machine, target_ref, target_harness, target_native_id, delivery_status "
                            "FROM dispatches WHERE host=? AND form='remote' AND from_harness=? AND from_native_id=? "
                            "ORDER BY rowid", (self.config.host, m["harness"], m["native_id"])):
                        native = f"{row['target_harness']}:{row['target_native_id']}" if row["target_harness"] \
                            else row["target_ref"]
                        earlier = leaves.get((row["target_machine"], native))
                        # One leaf per session there, named by an alias reference when one was used.
                        ref = earlier["ref"] if earlier and "/" in earlier["ref"] else \
                            f"{row['target_machine']}:{row['target_ref']}"
                        leaves[(row["target_machine"], native)] = {
                            "ref": ref, "native": f"{row['target_machine']}:{native}", "remote": True, "unread": 0,
                            "last_dispatch": row["delivery_status"], "children": []}
                    nodes[m["id"]]["remote"] = list(leaves.values())
        roots = []
        for m in members:
            parent = nodes.get(m.get("spawned_by"))
            if parent:
                nodes[m["id"]]["parent"] = parent["ref"]
            elif m.get("spawned_by") in outside:
                # The parent is active but not in this selection, as with a parent in another group.
                nodes[m["id"]]["parent"] = outside[m["spawned_by"]]
            (parent["children"] if parent else roots).append(nodes[m["id"]])
        for node in nodes.values():
            node["children"].extend(node.pop("remote", []))
        if root is not None:
            roots = [nodes[root["id"]]]
        if live:
            reader = self._reader()
            scan = {}
            self._warm(members, reader)
            for m in members:
                adapter = self.adapters.get(m["harness"])
                native = Native(m["harness"], m["native_id"])
                found, located = [], []
                for host in self._hosts_for(native):
                    try:
                        where = host.locate(native, recorded=self._recorded(native, host.name))
                    except Exception:
                        where = None
                    if where:
                        found.append(_shown(host.name, where))
                        located.append((host, where))
                probe = {"state": "unknown"}
                if adapter is not None and _can(adapter, m["native_id"], "probe"):
                    try:
                        probe = adapter.probe(m["native_id"])
                    except Error as exc:
                        probe = {"state": "unknown", "reason": exc.message}
                # Only a probe ends turns below; a state that is only shown does not.
                at_rest = probe.get("state") in ("live:idle", "live:loaded")
                if probe.get("state", "unknown") == "unknown":
                    probe = _observed(adapter, m["native_id"], scan) or _host_state(located) or probe
                elif probe["state"] == "offline":
                    # Not loaded where the harness looks (a Codex CLI in a terminal runs its own App Server),
                    # while a front-end shows it live.
                    probe = _host_state(located) or probe
                nodes[m["id"]]["state"] = probe.get("state", "unknown")
                # What reported the state; a harness that could not say leaves it to the transcript's time.
                nodes[m["id"]]["source"] = probe.get("source") or m["harness"]
                try:
                    meta = self._metadata(m, reader)
                except (Error, OSError, sqlite3.Error):
                    meta = {}
                nodes[m["id"]]["last_active"] = meta.get("last_active")
                turns = {}
                ended = self._ended_turns(m, at_rest, nodes[m["id"]]["in_flight"], turns)
                if ended:
                    nodes[m["id"]]["in_flight"] = [item for item in nodes[m["id"]]["in_flight"]
                                                   if item["dispatch_id"] not in ended]
                    self._close(native, ended)
                nodes[m["id"]]["blocked"] = self._blocked_at(m, probe, nodes[m["id"]]["in_flight"], turns)
                if found:
                    nodes[m["id"]]["shown"] = ", ".join(found)
                nodes[m["id"]]["project"], nodes[m["id"]]["open"] = self._opened(
                    m, meta, [(host.name, where) for host, where in located])
        if subagents:
            _attach_subagents(roots, members, nodes)
        return {"schema_version": _TREE_SCHEMA, "host": self.config.host, "generated_at": _now(), "roots": roots,
                "quiet": quiet}

    def _quiet_rooms(self, members):
        """Rooms of these members with no activity for TREE_QUIET_DAYS, as [{"group", "last_activity"}] by name.
        Activity is a member row changing (join, report, parent), a dispatch to or from a member, or a member's
        transcript changing: a session that works on its own and writes nothing through session-dns is not
        finished. The transcript is the file an earlier tree --live or status found; one stat, no probe. Read
        inside the caller's snapshot."""
        cutoff = self.store.db.execute(
            f"SELECT strftime('%Y-%m-%dT%H:%M:%fZ', 'now', '-{TREE_QUIET_DAYS} days')").fetchone()[0]
        sent = {}
        for row in self.store.db.execute(
                "SELECT to_member_id, from_member_id, MAX(created_at) FROM dispatches WHERE host=? "
                "GROUP BY to_member_id, from_member_id", (self.config.host,)):
            for member in row[:2]:
                if member is not None:
                    sent[member] = max(sent.get(member, ""), row[2] or "")
        written = {}
        for member, path in self.store.db.execute("SELECT member_id, path FROM metadata_cache"):
            try:
                at = datetime.fromtimestamp(os.stat(path).st_mtime, timezone.utc)
            except (OSError, ValueError, OverflowError):
                continue
            stamp = at.strftime("%Y-%m-%dT%H:%M:%S.") + f"{at.microsecond // 1000:03d}Z"
            written[member] = max(written.get(member, ""), stamp)
        last = {}
        for m in members:
            seen = max(m.get("updated_at") or "", m.get("created_at") or "", sent.get(m["id"], ""),
                       written.get(m["id"], ""))
            last[m["group_name"]] = max(last.get(m["group_name"], ""), seen)
        return [{"group": name, "last_activity": at or None} for name, at in sorted(last.items()) if at < cutoff]

    def opening(self):
        """This run's project and open lookups (opening.Opening), made on first use."""
        if getattr(self, "_opening", None) is None:
            self._opening = opening.Opening()
        return self._opening

    def _opened(self, member, meta, located):
        """(project, open) of a local member for tree --live. Never raises."""
        try:
            return opening.describe(self, member, meta, located, self.opening())
        except Exception as exc:  # noqa: BLE001 - extra fields never fail the tree.
            return None, {"kind": "none", "app": None, "url": None, "reason": f"Could not tell: {exc}"}

    def open_session(self, ref, print_only=False):
        """Bring the session at ref in front of the person (see opening.open_member)."""
        return opening.open_member(self, ref, print_only)

    def digest(self, target, since=None, git=True, live=True, stale_after=None, out=None, file=None, at=None):
        """The evidence pack of a member's subtree or of @room (see the digest module). Read-only; out also
        writes the pack to that file (its text when the name ends in .md or .txt). file names one team file of
        the room to print instead (contract, board, log, report; at picks an audit report): nothing is probed
        and no git runs."""
        from . import digest
        if file is not None:
            if out:
                raise Error("invalid_argument", "--out writes the evidence pack; it does not go with --file.")
            return digest.team_file(self, target, file, at)
        if at is not None:
            raise Error("invalid_argument", "--at picks an audit report: use it with --file report.")
        pack = digest.build(self, target, since=since, git=git, live=live, stale_after=stale_after)
        if out:
            digest.write(pack, out)
        return pack

    def _work(self, member):
        """What a member still owes and last reported: `in_flight` holds the tasks and questions of the last day
        that arrived (arrived()) and whose turn is not over, newest first; text is never included.

        As report routes: a task ends with a report bound to it (reply_to) that arrived, a question with such a
        report or a reply that arrived; a reply to a task is shown (replied, reply_id) and leaves it in flight. A
        report bound to other work ends nothing else. A stop notice or a closed turn ends it too."""
        if self.store.version < 3:
            return {"in_flight": [], "last_report": None}
        who = (self.config.host, member["harness"], member["native_id"])
        since = (datetime.now(timezone.utc) - timedelta(hours=_IN_FLIGHT_HOURS)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        report = self.store.db.execute(
            "SELECT rowid, dispatch_id, kind, created_at, body FROM dispatches WHERE host=? AND from_harness=? "
            "AND from_native_id=? AND kind IN ('done','failed') ORDER BY rowid DESC LIMIT 1", who).fetchone()
        rows = self.store.db.execute(
            "SELECT d.* FROM dispatches d WHERE d.host=? AND d.target_harness=? AND d.target_native_id=? "
            f"AND d.kind IN ('task','question') AND {self._arrived('d', here=True)} AND d.created_at>=? "
            + ("AND d.closed_at IS NULL " if self.store.version >= 4 else "") +
            "AND NOT EXISTS (SELECT 1 FROM dispatches r WHERE r.host=d.host AND r.reply_to=d.dispatch_id "
            "AND r.from_harness=d.target_harness AND r.from_native_id=d.target_native_id "
            f"AND {self._arrived('r')} "
            "AND (r.kind IN ('done','failed') OR (d.kind='question' AND r.kind='reply'))) "
            "AND NOT EXISTS (SELECT 1 FROM dispatches s WHERE s.host=d.host AND s.reply_to=d.dispatch_id "
            "AND s.kind='settled' AND s.idempotency_key NOT LIKE 'blocked-%') "
            "ORDER BY d.rowid DESC LIMIT ?", (*who, since, _IN_FLIGHT_LIMIT))
        now = datetime.now(timezone.utc)
        waiting = []
        for row in rows:
            asked = _activity(row["created_at"])
            reply = self.store.db.execute(
                "SELECT dispatch_id FROM dispatches WHERE host=? AND reply_to=? AND kind='reply' "
                f"AND from_harness=? AND from_native_id=? AND {self._arrived()} ORDER BY rowid LIMIT 1",
                (self.config.host, row["dispatch_id"], member["harness"], member["native_id"])).fetchone() \
                if row["kind"] == "task" else None
            waiting.append({
                "dispatch_id": row["dispatch_id"], "idempotency_key": row["idempotency_key"], "kind": row["kind"],
                "from": self._sender_label(row), "delivery_status": row["delivery_status"], "form": row["form"],
                # A stored message waits for check; one that was read is being worked on, as a queued one may be.
                "stage": "read" if row["read_at"] else row["delivery_status"],
                "queue_id": row["queue_id"], "turn_id": row["turn_id"],
                "client_user_message_id": row["client_user_message_id"], "sent_at": row["created_at"],
                "age_seconds": int((now - asked).total_seconds()) if asked else None,
                "replied": reply is not None, "reply_id": reply["dispatch_id"] if reply else None})
        return {"in_flight": waiting,
                "last_report": {"id": report["dispatch_id"], "kind": report["kind"], "at": report["created_at"],
                                "handoff": "\n\nHandoff: " in (report["body"] or "")} if report else None}

    def _turn(self, adapter, member, item, turns):
        """turn_status of the turn that carries an in-flight item, asked once per client message ID."""
        client = item["client_user_message_id"]
        if client not in turns:
            asked = _activity(item["sent_at"])
            turns[client] = adapter.turn_status(member["native_id"], client, since=asked.timestamp() if asked
                                                else None, timeout=_QUEUED_PROBE_TIMEOUT)
        return turns[client]

    def _ended_turns(self, member, at_rest, in_flight, turns):
        """The IDs of the full-text messages in flight to member (newest first) whose turn is over, newest first.

        A queue runs in order, so once the turn that carries a message has ended, or a later queue entry's turn
        has begun, every message queued before that entry is past too. The harness says so where it can
        (turn_status), one queue entry at a time from the newest until it gives an answer; otherwise a session
        at rest whose history holds the message has finished with it. Mail read by check is left to its reply
        or report.
        """
        inline = [item for item in in_flight if item["form"] == "inline"]
        if not inline:
            return []
        adapter = self.adapters.get(member["harness"])
        if getattr(adapter, "supports_turn_status", False) is True:
            for item in inline:
                client = item["client_user_message_id"]
                if not client:
                    continue
                status = (self._turn(adapter, member, item, turns) or {}).get("status")
                if status is None:
                    return []  # A look that failed says nothing, and the next would likely fail too.
                if status == "absent":
                    continue
                # Messages merged into one queue entry share its turn; the entry took the place of its oldest.
                entry = [other for other in inline if other["client_user_message_id"] == client]
                before = inline[inline.index(entry[-1]) + 1:]
                return [other["dispatch_id"] for other in (before if status == "inProgress" else entry + before)]
            return []
        if not at_rest:
            return []
        ids = [item["dispatch_id"] for item in inline]
        found = self._newest_delivered(Native(member["harness"], member["native_id"]), ids)
        return ids[ids.index(found):] if found else []

    def _newest_delivered(self, target, ids):
        """The first of ids whose message the target's recent history shows delivered, or None."""
        try:
            page = self.read(str(target), last=_ASK_HISTORY[0], budget=_ASK_BUDGET, pages=_ASK_PAGES)
        except Exception:  # noqa: BLE001 - a history that cannot be read proves nothing.
            return None
        # Messages merged into one queue entry carry their headers further down its text.
        delivered = [row.get("text") or "" for row in page.get("messages") or []
                     if row.get("role") == "user" and _delivered_header(target.harness, row.get("text") or "")]
        return next((dispatch_id for dispatch_id in ids if any(dispatch_id in text for text in delivered)), None)

    def _close(self, target, ids):
        """Close full-text tasks and questions to target whose turn is over, so that tree stops listing them in
        flight, as ask does for a settled question. Best effort, from read-only commands too."""
        if self.store.version < 4 or not ids:
            return
        writer = self
        if self.readonly:
            writer = Service(self.config, self_ref=self.self_ref)
            writer.helper, writer.remember = True, False
        try:
            with writer.store.write() as db:
                db.execute(f"UPDATE dispatches SET closed_at=({NOW}) WHERE host=? AND target_harness=? "
                           "AND target_native_id=? AND form='inline' AND kind IN ('task','question') "
                           f"AND closed_at IS NULL AND dispatch_id IN ({','.join('?' * len(ids))})",
                           (self.config.host, target.harness, target.native_id, *ids))
        except (Error, OSError, sqlite3.Error):
            pass
        finally:
            if writer is not self:
                writer.close()

    def _settle_turns(self, target, state):
        """After target was seen at the end of a turn: close the messages whose turns are over. Never raises."""
        if state not in _READ_ENDS:
            return
        try:
            looker = self
            if self.readonly:
                # A read-only helper keeps an old snapshot; the messages delivered since must count.
                looker = Service(self.config, self_ref=self.self_ref, readonly=True)
                looker.adapters, looker.view, looker.hosts, looker.helper = (self.adapters, self.view, self.hosts,
                                                                             self.helper)
            try:
                with looker.store.snapshot():
                    in_flight = looker._work({"harness": target.harness, "native_id": target.native_id})["in_flight"]
                ended = looker._ended_turns({"harness": target.harness, "native_id": target.native_id},
                                            state in ("idle", "loaded"), in_flight, {})
                looker._close(target, ended)
            finally:
                if looker is not self:
                    looker.close()
        except Exception:  # noqa: BLE001 - tidying the ledger never fails the watch it follows.
            pass

    def _blocked_at(self, member, probe, in_flight, turns=None):
        """Why a member is not getting on, when that can be shown: {"reason_code", "evidence", "observed_at"}.
        turns holds the turn_status answers already asked in this look."""
        state = probe.get("state")
        if state == "live:blocked":
            return {"reason_code": "needs-input", "evidence": probe.get("reason"), "observed_at": _now()}
        adapter = self.adapters.get(member["harness"])
        # One look per member, at the newest message old enough to have started and young enough to matter.
        waiting = next((item for item in in_flight if item["form"] == "inline" and item["client_user_message_id"]
                        and _QUEUED_GRACE <= (item["age_seconds"] or 0) <= _QUEUED_WINDOW), None)
        if waiting and state in ("live:idle", "live:loaded", "offline") \
                and getattr(adapter, "supports_turn_status", False) is True:
            turn = self._turn(adapter, member, waiting, {} if turns is None else turns)
            # Only a complete look that found no turn with the message counts; a failed look says nothing.
            if turn and turn.get("status") == "absent":
                return {"reason_code": "queued-not-started", "observed_at": _now(),
                        "evidence": f"message {waiting['dispatch_id']} was accepted {waiting['age_seconds']} s ago, "
                                    "the session is not running, and no turn since then carries it"}
        return None

    def _shown(self, native):
        """Where front-ends last reported showing this session, as text, or None."""
        if self.store.version < 3:
            return None
        rows = self.store.db.execute(
            "SELECT frontend, data FROM locations WHERE host=? AND harness=? AND native_id=? ORDER BY frontend",
            (self.config.host, native.harness, native.native_id)).fetchall()
        return ", ".join(_shown(row["frontend"], json.loads(row["data"])) for row in rows) or None

    def supervise(self, dispatch_id, timeout=_SUPERVISE_TIMEOUT, interval=5.0, start_grace=_WAIT_DISPATCH_START_GRACE):
        """Wait until a dispatch's target settles. Tell the sender unless the target already reported.

        A target that cannot be observed is never reported as stopped: unless it answers within a while, the
        sender is told once that no stop notice will follow. A target waiting at an approval or question is
        reported once, and watched on. An application mailbox has no turn, so its sender is told nothing.
        """
        with self.store.snapshot():
            row = self._dispatch(dispatch_id)
            sender = self._sender(row)
        target = Native(row["target_harness"], row["target_native_id"])
        result = {"dispatch_id": dispatch_id, "target": str(target)}
        if sender is None:
            return {**result, "status": "no_sender"}
        writer = self
        if self.readonly:
            # Created on first use: until it has something to send, the supervisor writes nothing.
            writer = Service(self.config, self_ref=self.self_ref)
            writer.adapters, writer.view, writer.hosts = self.adapters, self.view, self.hosts
            writer.helper = self.helper

        def tell(body, key):
            try:
                return writer._send(str(sender), body, key, True, None, kind="settled", form="wake",
                                    reply_to=dispatch_id, origin=target)
            except Error as exc:
                return exc.details.get("dispatch") or {"error": exc.message}

        def blocked(seen):
            with writer.store.snapshot():
                label = writer._label(target)
            tell(f"{label} is waiting at an approval or question after message {dispatch_id}; still watching.",
                 f"blocked-{dispatch_id}")

        try:
            unobserved = None
            try:
                state, shown = self._observe(target, timeout, interval, start_grace, on_blocked=blocked)
            except Error as exc:
                # A state that could not be observed is not reported as a stop.
                unobserved, state, shown = exc, None, None
                result.update(status="unobserved", error={"code": exc.code, "message": exc.message})
            else:
                result["state"] = state
                if state == "mailbox":
                    # An application mailbox has no turn to end: there is nothing to tell its sender.
                    return {**result, "status": "mailbox"}
                if shown:
                    result["observed"] = shown.name
                if state in _READ_ENDS:
                    read = self._settle_read(target)
                    if read:
                        result["read"] = read
                        self._log({"event": "read", "target": str(target), **read})
                    self._settle_turns(target, state)
            closed = False
            if unobserved:
                # Its end cannot be seen, but its answer can. A session that is reached only through its mail
                # (Claude Code) often answers soon after it reads: a letter saying it cannot be observed would
                # then follow the answer it already gave. The end of the turn that read the mail is seen too.
                closed = self._await_answer(dispatch_id, target, sender, min(timeout, _UNOBSERVED_GRACE),
                                            interval) == "ended"
            # The last visible message comes from the session's history, whoever observed the end.
            with self.store.snapshot():
                member = self._wait_targets([str(target)])[0]
            card = self._enrich(member, False, self._reader())
            # Read after the ending observation: a reply is often the last thing a turn does.
            with writer.store.snapshot():
                # The target reported, or answered this very message.
                reported = writer._answer(dispatch_id, target, sender)
                earlier = writer.store.db.execute("SELECT * FROM dispatches WHERE host=? AND idempotency_key=?",
                                                  (self.config.host, f"settled-{dispatch_id}")).fetchone()
                label = writer._label(target)
                current = writer._dispatch(dispatch_id)
            if reported:
                return {**result, "status": result.get("status", "reported"), "report": reported["dispatch_id"]}
            if earlier:
                # Another supervisor of this dispatch already told the sender.
                return {**result, "status": result.get("status", "duplicate"), "settled": dict(earlier)}
            if closed:
                body = (f"{label} read message {dispatch_id} and ended the turn that read it without a reply or "
                        "report.")
                result["status"] = "ended"
            elif unobserved:
                body = (f"{label} cannot be observed after message {dispatch_id}: {unobserved.message.rstrip('.')}. "
                        f"No stop notice will follow; check with session-dns status {label} --live or "
                        f"session-dns read {label}.")
            elif shown and state == "gone":
                body = f"{label} is gone: its {shown.name} {shown.WINDOW} closed after message {dispatch_id}."
            elif shown and state != "timeout":
                body = f"{label} stopped ({state}, observed in {shown.name}) after message {dispatch_id}."
            else:
                action = "is still running" if state == "timeout" else "stopped"
                body = f"{label} {action} ({state}) after message {dispatch_id}."
            if not unobserved and state in _READ_ENDS:
                failed = self._failed_turn(target, current)
                if failed:
                    body += f"\nIts turn failed: {failed}"
            body += _unread_note(current)
            if card.get("snippet"):
                body += f"\nLast message: {card['snippet']}"
            # What the harness's service needs, such as an App Server older than the Codex CLI, reaches the
            # sender here: the supervisor runs detached, and this letter is all the sender sees of it.
            body += "".join(f"\nWarning: {line}" for line in self.advice())
            settled = tell(body, f"settled-{dispatch_id}")
            return {**result, "status": result.get("status", "settled"), "settled": settled}
        finally:
            if writer is not self:
                writer.close()

    def _failed_turn(self, target, row):
        """Why the turn that carried a dispatch failed, when its harness reports that it did; else None."""
        adapter = self.adapters.get(target.harness)
        client = _col(row, "client_user_message_id")
        if not client or getattr(adapter, "supports_turn_status", False) is not True:
            return None
        asked = _activity(row["created_at"])
        turn = adapter.turn_status(target.native_id, client, since=asked.timestamp() if asked else None)
        status = (turn or {}).get("status")
        if status in (None, "absent", "completed", "inProgress"):
            return None
        return _turn_failure(turn) or f"{target.harness} reports the turn as {status}."

    def _observation(self, target, recorded):
        """What the harness and, unless it reports a live state, the front-ends show of target now."""
        seen = {"adapter": None, "host": None, "host_state": None}
        adapter = self.adapters.get(target.harness)
        if adapter is not None and _can(adapter, target.native_id, "probe"):
            try:
                probe = adapter.probe(target.native_id)
            except Error as exc:
                probe = {"state": "unknown", "reason": exc.message, "source": target.harness}
            seen["adapter"], seen["reason"], seen["probe"] = probe.get("state", "unknown"), probe.get("reason"), probe
        if seen["adapter"] not in _LIVE:
            for host in self._hosts_for(target):
                try:
                    state = host.state(target, recorded.get(host.name))
                except Exception:  # A host is best effort.
                    state = None
                if state:
                    seen.update(host=host.name, host_state=state, window=host.WINDOW)
                    break
        return seen

    def _observe(self, target, timeout, interval, start_grace, on_blocked=None):
        """Follow a target until its turn ends. Returns (state, host or None) with state idle, loaded, offline,
        gone or timeout. Raises an Error when the target cannot be observed."""
        started = self.clock()
        deadline = started + timeout
        watch = _Watch(started, start_grace, 1)
        unknown = 0
        shown = False
        while True:
            # Every poll reads the registry, so a helper stops at once when it was rolled back.
            with self.store.snapshot():
                recorded = {h.name: self._recorded(target, h.name) for h in self.hosts}
            seen = self._observation(target, recorded)
            now = self.clock()
            verdict = watch.see(seen, now)
            host = next((h for h in self.hosts if h.name == seen["host"]), None)
            shown = shown or host is not None or seen["adapter"] not in (None, "unknown")
            if isinstance(verdict, tuple):
                return verdict[0], host if verdict[1] else None
            if _blocked(seen) and not watch.blocked:
                watch.blocked = True
                self._log({"event": "blocked", "target": str(target), "host": seen["host"]})
                if on_blocked:
                    on_blocked(seen)
            if verdict == "unobservable":
                if seen["adapter"] is None and not shown:
                    raise Error("unsupported_wait", f"{target.harness} does not support live state probing, and "
                                                    "no front-end shows the session.")
                if seen["adapter"] == "unknown":
                    unknown += 1
                    if unknown >= _WAIT_MAX_UNKNOWN_STREAK:
                        raise Error("wait_probe_failed", f"Live probe for {target} returned unknown {unknown} "
                                                         f"consecutive times: {seen.get('reason') or 'unknown error'}")
                elif seen["adapter"] == "offline" and now - started >= start_grace:
                    raise Error("offline_unobserved", f"{target.harness} reports {target} offline, it was not seen "
                                                      "live, and no front-end shows it.")
                elif seen["host_state"] == "gone" and not watch.shown and now - started >= start_grace:
                    raise Error("closed_unobserved", f"{seen['host']} no longer shows {target}, and this watch never "
                                                     "saw it.")
            else:
                unknown = 0
            if now >= deadline:
                return "timeout", host
            self.sleep(min(interval, max(0.0, deadline - now)))

    def _await_answer(self, dispatch_id, target, sender, timeout, interval):
        """Look for target's answer to dispatch_id (as _answer) until it comes ("answered"), the turn that read it
        from the mail ended without one ("ended"), or timeout seconds pass (None)."""
        deadline = self.clock() + timeout
        while True:
            with self._ledger() as db:
                if self._answer(dispatch_id, target, sender, db) is not None:
                    return "answered"
                row = db.execute("SELECT * FROM dispatches WHERE dispatch_id=?", (dispatch_id,)).fetchone()
                if row["form"] == "wake" and row["read_at"] and _col(row, "closed_at"):
                    return "ended"
            now = self.clock()
            if now >= deadline:
                return None
            self.sleep(min(interval, deadline - now))

    def _answer(self, dispatch_id, target, sender, db=None):
        """The first report of target to sender, or answer to dispatch_id, written since that dispatch and able
        to reach the sender, or None. A report or reply that failed on the way does not count."""
        return (db or self.store.db).execute(
            "SELECT dispatch_id FROM dispatches WHERE host=? "
            "AND (kind IN ('done','failed') OR (reply_to=? AND kind!='settled')) "
            "AND rowid > (SELECT rowid FROM dispatches WHERE dispatch_id=?) "
            f"AND from_harness=? AND from_native_id=? AND target_harness=? AND target_native_id=? AND "
            f"{self._arrived()} "
            "ORDER BY rowid LIMIT 1",
            (self.config.host, dispatch_id, dispatch_id, target.harness, target.native_id,
             sender.harness, sender.native_id)).fetchone()

    def _log(self, event):
        """One line in a detached helper's log; nothing in other processes."""
        if self.helper:
            print(json.dumps(event, ensure_ascii=False, default=str), flush=True)

    def _start_supervisor(self, dispatch_id):
        """Start a detached process that runs supervise for this dispatch and logs under watch/."""
        watch = Path(self.config.db).parent / "watch"
        log_path = watch / f"{dispatch_id}.log"
        caller = self._caller()
        job = {"config": dataclasses.asdict(self.config), "self": str(caller) if caller else None,
               "dispatch_id": dispatch_id, "timeout": _SUPERVISE_TIMEOUT, "interval": _helper_interval(5.0)}
        record = {"dispatch_id": dispatch_id, "log": str(log_path)}
        return {**record, **self._detach(_SUPERVISOR, job, log_path, "the supervisor")}

    def _wake_lock_path(self, target):
        digest = hashlib.sha256(f"{self.config.host}:{target}".encode()).hexdigest()[:16]
        return f"{self.config.db}.wake-{digest}.lock"

    def _pending_notice(self, target):
        """Unread mail of target that still waits for its first notice, and all unread wake mail."""
        rows = self.store.db.execute(f"SELECT * FROM dispatches WHERE {_UNREAD} ORDER BY rowid",
                                     (self.config.host, target.harness, target.native_id)).fetchall()
        return [row for row in rows if _prompts(row) and not row["wake_count"]], rows

    def wake_later(self, target, timeout=_WAKE_TIMEOUT, interval=_WAKE_INTERVAL):
        """Deliver one notice to a busy target once a host can show it.

        Only one waker runs per target. It ends when a notice was delivered, when no unread mail waits for a
        notice, when the timeout passes, or when a host fails.
        """
        target = identity.native(str(target))
        with _sole(self._wake_lock_path(target)) as sole:
            if not sole:
                return {"target": str(target), "status": "duplicate"}
            return self._wake_later(target, timeout, interval)

    def _wake_later(self, target, timeout, interval):
        deadline = time.monotonic() + timeout
        adapter = self.adapters[target.harness]
        attempts = 0
        notified = None
        adapter_after = 0.0
        if not _can(adapter, target.native_id, "send") and not self.hosts:
            return {"target": str(target), "status": "unroutable", "attempts": attempts}
        while True:
            if not self.store.path.exists():
                return {"target": str(target), "status": "registry_gone", "attempts": attempts}
            with self.store.snapshot():
                waiting, rows = self._pending_notice(target)
            if not waiting:
                # After a notice, look again before ending: mail sent meanwhile found this waker running.
                return notified or {"target": str(target), "status": "nothing_waiting", "attempts": attempts}
            route = self._route(adapter, target)
            if route[0] == "adapter" and time.monotonic() < adapter_after:
                # The harness refused lately: ask it again only once a minute, the front-ends every round.
                found = self._showing(target)
                route = ("host", found) if found else (None, None)
            if route[0] is not None:
                attempts += 1
                with self.store.routing() as routing_fd:
                    with self.store.snapshot():
                        waiting, rows = self._pending_notice(target)
                    if not waiting:
                        return notified or {"target": str(target), "status": "nothing_waiting", "attempts": attempts}
                    text = _notice(len(rows), self._senders(rows), _notice_number(rows))
                    status, receipt, failure = self._hand_off_notice(route, adapter, target, text, routing_fd)
                    if receipt.get("refused") and route[0] == "adapter":
                        adapter_after = time.monotonic() + _WAKE_ADAPTER_PAUSE
                    if status != "stored":
                        with self.store.write() as db:
                            # Recorded as an immediate notice is: the delivery status on the mail it announces
                            # for the first time, and one more notice on all unread mail.
                            db.executemany(
                                f"UPDATE dispatches SET delivery_status=?,queue_id=?,client_user_message_id=?,"
                                f"error=?,updated_at=({NOW}) WHERE dispatch_id=?",
                                [(status, receipt.get("queue_id"), receipt.get("clientUserMessageId"),
                                  failure.message if failure else None, row["dispatch_id"]) for row in waiting])
                            if status in ("queued", "completed") and not receipt.get("late"):
                                db.execute(_COUNT_NOTICE, (self.config.host, target.harness, target.native_id))
                if status != "stored":
                    self._annotate(target)
                    marker = self._start_marker(target) if status in ("queued", "completed") else None
                    result = {"target": str(target), "status": "notified" if not failure else status,
                              "route": receipt.get("route"), "notice": text, "attempts": attempts,
                              "dispatches": [row["dispatch_id"] for row in waiting]}
                    if marker:
                        result["mark_read"] = marker
                    if failure:
                        result["error"] = {"code": failure.code, "message": failure.message}
                        return result
                    if notified:
                        result["dispatches"] = notified["dispatches"] + result["dispatches"]
                    notified = result
                    if receipt.get("late"):
                        # The adapter counts the notice when it makes its text and merges mail sent meanwhile.
                        return notified
                    continue
            if time.monotonic() + interval > deadline:
                return {"target": str(target), "status": "timed_out", "attempts": attempts}
            time.sleep(interval)

    def _start_waker(self, target):
        """Start one detached waker for target unless one is running. Logs under watch/."""
        path = self._wake_lock_path(target)
        log_path = Path(self.config.db).parent / "watch" / f"wake-{Path(path).name.split('.wake-')[1][:16]}.log"
        record = {"target": str(target), "log": str(log_path)}
        if _held(path):
            return {**record, "status": "running"}
        job = {"config": dataclasses.asdict(self.config), "target": str(target),
               "interval": _helper_interval(_WAKE_INTERVAL)}
        return {**record, **self._detach(_WAKER, job, log_path, "the waker")}

    def _mark_lock_path(self, target):
        digest = hashlib.sha256(f"{self.config.host}:{target}".encode()).hexdigest()[:16]
        return f"{self.config.db}.read-{digest}.lock"

    def _start_marker(self, target):
        """Start one detached read marker for target unless one is running, or None when target's harness has
        no unread marker or marking is off. Logs under watch/."""
        if not self._marks_read(target):
            return None
        path = self._mark_lock_path(target)
        log_path = Path(self.config.db).parent / "watch" / f"read-{Path(path).name.split('.read-')[1][:16]}.log"
        record = {"target": str(target), "log": str(log_path)}
        if _held(path):
            # The running marker sees this delivery: it looks at the ledger again before it ends.
            return {**record, "status": "running"}
        job = {"config": dataclasses.asdict(self.config), "target": str(target),
               "interval": _helper_interval(5.0)}
        return {**record, **self._detach(_MARKER, job, log_path, "the read marker")}

    def _delivered(self, target):
        """What session-dns has delivered to target so far. It changes with every delivery that may start a turn."""
        with self._ledger() as db:
            return tuple(db.execute(
                "SELECT COUNT(*), MAX(updated_at) FROM dispatches WHERE host=? AND target_harness=? "
                "AND target_native_id=? AND delivery_status IN ('queued','completed')",
                (self.config.host, target.harness, target.native_id)).fetchone())

    def mark_when_done(self, target, timeout=_SUPERVISE_TIMEOUT, interval=5.0,
                       start_grace=_WAIT_DISPATCH_START_GRACE):
        """Watch target until its turn ends, then mark it read in its harness.

        One marker runs per target, not one per delivery: a burst of mail to one session would otherwise start
        a process per message that all watch the same turns. So the marker keeps watching while deliveries go
        on. After each end it compares the ledger with what it saw before watching, and watches again when
        another delivery arrived or the thread went active again. A sender that found the marker running just
        before it let go is caught by one more look at the ledger after the lock is released.
        """
        target = identity.native(str(target))
        deadline = self.clock() + timeout
        result = {"target": str(target), "rounds": 0}
        while True:
            with _sole(self._mark_lock_path(target)) as sole:
                if not sole:
                    return {**result, "status": result.get("status", "duplicate")}
                while True:
                    before = self._delivered(target)
                    try:
                        state, _ = self._observe(target, max(0.0, deadline - self.clock()), interval, start_grace)
                    except Error as exc:
                        return {**result, "status": "unobserved", "error": {"code": exc.code, "message": exc.message}}
                    if state not in _READ_ENDS:
                        return {**result, "status": state}
                    read = self._settle_read(target) or {"status": "unsupported"}
                    self._settle_turns(target, state)
                    result.update(rounds=result["rounds"] + 1, status=read["status"], read=read)
                    self._log({"event": "read", "target": str(target), **read})
                    again = self._delivered(target) != before
                    if not again and read.get("reason") != "active":
                        break
            if self._delivered(target) == before:
                return result

    def _detach(self, bootstrap, job, log_path, what):
        """Run bootstrap in a new session that outlives the CLI. Returns {"status": "started"}, or
        {"status": "failed", "error": ...}."""
        try:
            log_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            log = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                # A new session survives the CLI. The routing lock was released before this point,
                # and close_fds keeps every other descriptor out of the child.
                runner = portable.popen_detached(
                    [*portable.python(), "-I", "-B", "-c", bootstrap, str(Path(__file__).resolve().parents[1])],
                    stdin=subprocess.PIPE, stdout=log, stderr=log, cwd=log_path.parent,
                )
            finally:
                os.close(log)
            if portable.WINDOWS:
                # Windows has no fork: the runner is the worker, detached already, so it is not waited for.
                runner.stdin.write(json.dumps(job).encode("utf-8"))
                runner.stdin.close()
                return {"status": "started"}
            # The runner reads the job, forks the worker and exits.
            try:
                runner.communicate(json.dumps(job).encode("utf-8"), timeout=10)
            except subprocess.TimeoutExpired:
                runner.kill()
                runner.wait()
                raise
        except (OSError, subprocess.SubprocessError) as exc:
            return {"status": "failed", "error": f"Could not start {what}: {exc}"}
        return {"status": "started"}

    # Other machines: registration, the outbox, pulling it, following remote dispatches

    @classmethod
    def hook_notice(cls, config, session_id):
        """The notice for a Claude Code session's hook, or None.

        Mail still waiting for its first notice (as for the deferred waker) gets one, counted on all unread
        mail like a notice a front-end delivered, so the next hook of the same session passes. Without one the
        turn ends here, and with it the work of the mail it read: see _end_read_work. One registry open, no
        adapter or host calls; the registry is never created or upgraded.
        """
        return cls._due_notice(config, identity.native(f"claude:{session_id}"), fresh=True, turn_end=True)

    @classmethod
    def late_notice(cls, config, native_id):
        """The notice due now for a session whose adapter holds a notice until its turn can start, or None
        when its mail was read meanwhile. Unlike a hook, a notice that was asked for is due while any mail is
        unread, so that a later notice (nudge) works. Counted when made, in the same way."""
        return cls._due_notice(config, identity.native(native_id), fresh=False)

    @classmethod
    def _due_notice(cls, config, target, fresh, turn_end=False):
        service = cls(config, self_ref=str(target))
        service.helper, service.remember = True, False
        try:
            key = (config.host, target.harness, target.native_id)
            with service.store.write() as db:
                rows = db.execute(f"SELECT * FROM dispatches WHERE {_UNREAD} ORDER BY rowid", key).fetchall()
                waiting = [row for row in rows if _prompts(row) and not (fresh and row["wake_count"])]
                if not waiting:
                    if turn_end:
                        _end_read_work(db, key)
                    return None
                text = _notice(len(rows), service._senders(rows), _notice_number(rows))
                db.executemany(f"UPDATE dispatches SET delivery_status='queued',updated_at=({NOW}) "
                               f"WHERE dispatch_id=? AND delivery_status='stored'",
                               [(row["dispatch_id"],) for row in waiting])
                db.execute(_COUNT_NOTICE, key)
            return text
        finally:
            service.close()

    def version(self):
        """What this build understands. Another machine runs this through ssh to check it."""
        return {"host": self.config.host, "schema": SCHEMA_VERSION, "features": list(FEATURES)}

    def machine_add(self, name, ssh, remote_command="session-dns"):
        command = remote_command
        if not isinstance(name, str) or not _MACHINE_NAME.fullmatch(name) or name in identity.PREFIXES \
                or name == "self":
            raise Error("invalid_name", "A machine name uses lowercase letters, digits and dashes, starts with a "
                        "letter or digit, and is neither a harness name, app nor self.")
        if not isinstance(ssh, str) or not ssh.strip() or ssh.startswith("-") or any(c.isspace() for c in ssh):
            raise Error("invalid_argument", "--ssh must be one ssh destination, such as a Host alias.")
        _require_text(command, "Command")
        with self.store.write() as db:
            if db.execute("SELECT 1 FROM machines WHERE host=? AND name=?", (self.config.host, name)).fetchone():
                raise Error("machine_exists", f"Machine {name} is already registered. Remove it first.")
            db.execute("INSERT INTO machines(host,name,ssh,command) VALUES(?,?,?,?)",
                       (self.config.host, name, ssh, command))
            return self._machine(name)

    def machine_list(self):
        if self.store.version < 4:
            return {"machines": []}
        rows = self.store.db.execute("SELECT * FROM machines WHERE host=? ORDER BY name", (self.config.host,))
        return {"machines": [dict(row) for row in rows]}

    def machine_remove(self, name):
        with self.store.write() as db:
            machine = self._machine(name)
            db.execute("DELETE FROM machines WHERE host=? AND name=?", (self.config.host, name))
        return {"removed": machine}

    def machine_check(self, name):
        """Run version on the machine, record the host name it reports and list missing features."""
        with self.store.snapshot():
            machine = self._machine(name)
        reply = remote.run(self.config, machine, ["version", "--json"], timeout=60)
        result = {"machine": name, "ssh": machine["ssh"], "reachable": True}
        document = reply.document if reply.code == 0 else None
        if reply.code is None:
            raise Error("remote_timeout", f"{name} did not answer in time.", machine=name)
        if reply.code in (126, 127):
            raise Error("remote_command_missing", f"{name}: {(reply.stderr or reply.stdout).strip()}", machine=name)
        if not isinstance(document, dict) or not document.get("host"):
            # A build from before this round has no version command.
            return {**result, "remote_host": machine["remote_host"], "schema": None, "features": [],
                    "missing": list(_REMOTE_FEATURES)}
        with self.store.write() as db:
            db.execute(f"UPDATE machines SET remote_host=?,updated_at=({NOW}) WHERE host=? AND name=?",
                       (document["host"], self.config.host, name))
        features = [str(feature) for feature in document.get("features") or []]
        return {**result, "remote_host": document["host"], "schema": document.get("schema"), "features": features,
                "missing": [feature for feature in _REMOTE_FEATURES if feature not in features]}

    def on(self, machine, args, json_output=False):
        """Run a read-only session-dns command on another machine and return its output unchanged."""
        args = list(args)
        if args[:1] == ["--"]:
            args = args[1:]
        if not args or args[0] not in _REMOTE_READABLE:
            raise Error("not_remote_readable", f"on runs only {', '.join(_REMOTE_READABLE)} on another machine.",
                        command=args[0] if args else None)
        if args[0] == "digest" and any(arg == "--out" or arg.startswith("--out=") for arg in args):
            raise Error("not_remote_readable", "on does not write files there: drop --out and save the output "
                        "here, e.g. session-dns on MACHINE -- digest @ROOM > digest.md.", command="digest")
        if json_output and "--json" not in args:
            args.append("--json")
        with self.store.snapshot():
            row = self._machine(machine)
        reply = remote.run(self.config, row, args, timeout=120)
        if reply.code is None:
            raise Error("remote_timeout", f"{machine} did not answer in time.", machine=machine)
        return {"machine": machine, "returncode": reply.code, "stdout": reply.stdout, "stderr": reply.stderr}

    def outbox(self, for_host, ack=None, probe=None):
        """Mail stored here for sessions on another host, which that host fetches. ack marks rows fetched;
        probe adds the live state of local sessions so one call can serve the fetching side's supervisor."""
        _require_text(for_host, "Host")
        states, observed = {}, {}
        for ref in probe or []:
            native = identity.native(ref)
            with self.store.snapshot():
                recorded = {h.name: self._recorded(native, h.name) for h in self.hosts}
            seen = self._observation(native, recorded)
            seen.pop("reason", None)
            seen.pop("probe", None)
            observed[str(native)] = {**seen, "on": self.config.host}
            snippet = self._snippet(native)
            if snippet:
                # The last visible message, for the settled mail the fetching side may write.
                observed[str(native)]["snippet"] = snippet
            # states keeps the older answer: one state word, the front-end's mapped onto the harness's words.
            states[str(native)] = {"working": "live:running", "blocked": "live:running", "idle": "live:idle",
                                   "gone": "offline"}.get(seen["host_state"], {"live:blocked": "live:running"}.get(
                                       seen["adapter"], seen["adapter"] or "unknown"))
        # The probe runs before the outbox is read, so a reply written before a stop is in this answer.
        result = {"host": self.config.host, "messages": [], "states": states, "observed": observed, "acked": 0}
        if self.store.version < 4:
            return result
        with (self.store.write() if ack else self.store.snapshot()) as db:
            db = self.store.db
            if ack:
                marks = ",".join("?" for _ in ack)
                result["acked"] = db.execute(
                    f"UPDATE dispatches SET fetched_at=({NOW}),delivery_status='fetched',updated_at=({NOW}) "
                    f"WHERE host=? AND form='outbox' AND target_host=? AND fetched_at IS NULL "
                    f"AND dispatch_id IN ({marks})", (self.config.host, for_host, *ack)).rowcount
            rows = db.execute("SELECT * FROM dispatches WHERE host=? AND form='outbox' AND target_host=? "
                              "AND fetched_at IS NULL ORDER BY rowid", (self.config.host, for_host)).fetchall()
            for row in rows:
                sender = self._sender(row)
                result["messages"].append({
                    "id": row["dispatch_id"], "kind": row["kind"], "body": row["body"], "reply_to": row["reply_to"],
                    "from": self._label(sender) if sender else None, "from_identity": str(sender) if sender else None,
                    "to": f"{row['target_harness']}:{row['target_native_id']}", "created_at": row["created_at"]})
        return result

    def _snippet(self, native):
        """The session's last visible message, or None."""
        try:
            with self.store.snapshot():
                member = self._resolve(str(native))
            return self._metadata(member, self._reader()).get("snippet")
        except (Error, sqlite3.Error, OSError):
            return None

    def sync(self, machines=None):
        """Fetch mail other machines hold for sessions here, import it as wake mail, and acknowledge it."""
        with self.store.snapshot():
            names = list(machines or [])
            if not names:
                # Every registered machine: mail for a session here may wait there without an open dispatch.
                names = [row["name"] for row in self.store.db.execute(
                    "SELECT name FROM machines WHERE host=? ORDER BY name", (self.config.host,))] \
                    if self.store.version >= 4 else []
            selected = [self._machine(name) for name in names]
        results = []
        for machine in selected:
            try:
                pulled = self._pull(machine)
                if pulled["ack"]:
                    remote.json_call(self.config, machine, ["outbox", "--for-host", self.config.host,
                                                            *[f"--ack={item}" for item in pulled["ack"]]])
            except Error as exc:
                results.append({"machine": machine["name"], "error": {"code": exc.code, "message": exc.message}})
                continue
            results.append({key: pulled[key] for key in ("machine", "imported", "duplicates", "errors")})
        return {"machines": results, "errors": [r for r in results if r.get("error") or r.get("errors")]}

    def _pull(self, machine, probe=(), ack=()):
        """One outbox call to machine: acknowledge earlier imports, fetch new mail, and import it."""
        document = remote.json_call(self.config, machine, [
            "outbox", "--for-host", self.config.host, *[f"--probe={ref}" for ref in probe],
            *[f"--ack={item}" for item in ack]])
        remote_host = document.get("host") or machine["remote_host"] or machine["name"]
        if document.get("host") and document["host"] != machine["remote_host"]:
            with self.store.write() as db:
                db.execute(f"UPDATE machines SET remote_host=?,updated_at=({NOW}) WHERE host=? AND name=?",
                           (document["host"], self.config.host, machine["name"]))
            machine = {**machine, "remote_host": document["host"]}
        result = {"machine": machine["name"], "imported": [], "duplicates": 0, "ack": [], "errors": [],
                  "states": document.get("states") or {}, "observed": document.get("observed") or {}}
        for message in document.get("messages") or []:
            try:
                saved = self._import(machine, remote_host, message)
            except Error as exc:
                result["errors"].append({"id": message.get("id"), "code": exc.code, "message": exc.message})
                continue
            if saved.get("deduplicated"):
                result["duplicates"] += 1
            else:
                result["imported"].append(saved["dispatch_id"])
            result["ack"].append(message["id"])
        return result

    def _import(self, machine, remote_host, message):
        """Store one outbox message as wake mail for its local addressee. Importing it again does nothing."""
        addressee = identity.native(message["to"])
        sender = identity.native(message["from_identity"]) if message.get("from_identity") else None
        reply_to = None
        if message.get("reply_to"):
            with self.store.snapshot():
                row = self.store.db.execute(
                    "SELECT dispatch_id FROM dispatches WHERE host=? AND form='remote' AND target_machine=? "
                    "AND remote_dispatch_id=?", (self.config.host, machine["name"], message["reply_to"])).fetchone()
            reply_to = row["dispatch_id"] if row else None
        try:
            saved = self._send(str(addressee), message["body"], f"import:{remote_host}:{message['id']}", True, None,
                               kind=message["kind"], form="wake", reply_to=reply_to, origin=sender,
                               origin_host=remote_host, from_label=message.get("from"),
                               remote_dispatch_id=message["id"])
        except Error as exc:
            if exc.code == "dispatch_already_attempted":
                saved = {**exc.details["dispatch"], "deduplicated": True}
            elif exc.details.get("dispatch"):
                # Stored, but the notice failed; check still shows it.
                saved = exc.details["dispatch"]
            else:
                raise
        if message["kind"] in ("done", "failed") and sender is not None:
            # A report ends the dispatches to that session.
            with self.store.write() as db:
                db.execute(f"UPDATE dispatches SET closed_at=({NOW}) WHERE host=? AND form='remote' "
                           "AND target_machine=? AND target_harness=? AND target_native_id=? AND closed_at IS NULL",
                           (self.config.host, machine["name"], sender.harness, sender.native_id))
        return saved

    def _follow_lock_path(self, machine):
        digest = hashlib.sha256(f"{self.config.host}:{machine}".encode()).hexdigest()[:16]
        return f"{self.config.db}.follow-{digest}.lock"

    def follow(self, machine, timeout=_SUPERVISE_TIMEOUT, interval=_FOLLOW_INTERVAL, max_failures=_FOLLOW_FAILURES):
        """Serve every open, followed dispatch to machine: pull its outbox each round, end a dispatch when its
        target reported or settled, after timeout seconds, or for all of them after max_failures failed calls."""
        with _sole(self._follow_lock_path(machine)) as sole:
            if not sole:
                return {"machine": machine, "status": "duplicate"}
            return self._follow(machine, timeout, interval, max_failures)

    def _open_remote(self, machine):
        return self.store.db.execute(
            "SELECT *, (julianday('now') - julianday(created_at)) * 86400.0 AS age FROM dispatches "
            "WHERE host=? AND form='remote' AND target_machine=? AND follow=1 AND closed_at IS NULL "
            "AND delivery_status NOT IN ('pending','failed') ORDER BY rowid",
            (self.config.host, machine)).fetchall()

    def _follow(self, machine, timeout, interval, max_failures):
        failures, rounds, pending, watches = 0, 0, [], {}
        ended = []
        while True:
            with self.store.snapshot():
                row = self._machine(machine)
                rows = self._open_remote(machine)
            if not rows:
                if not pending:
                    return {"machine": machine, "status": "done", "rounds": rounds, "ended": ended}
                # Acknowledge, then look again: a dispatch followed meanwhile found this follower running.
                try:
                    pending = self._pull(row, ack=pending)["ack"]
                except Error:
                    pending = []  # The next sync imports them again, which is a no-op.
                continue
            probe = sorted({f"{r['target_harness']}:{r['target_native_id']}" for r in rows if r["target_harness"]})
            rounds += 1
            try:
                pulled = self._pull(row, probe=probe, ack=pending)
            except Error as exc:
                failures += 1
                if failures >= max_failures:
                    for open_row in rows:
                        ended.append(self._settle_remote(row, open_row, "unreachable", exc.message, failures))
                    return {"machine": machine, "status": "unreachable", "rounds": rounds, "ended": ended,
                            "error": {"code": exc.code, "message": exc.message}}
                self.sleep(interval)
                continue
            failures, pending = 0, pulled["ack"]
            with self.store.snapshot():
                rows = self._open_remote(machine)
            now = self.clock()
            waits = []
            for open_row in rows:
                if self._answered(open_row):
                    ended.append(self._close_remote(open_row, "answered"))
                    continue
                ref = f"{open_row['target_harness']}:{open_row['target_native_id']}"
                # An older build answers with states only.
                seen = pulled["observed"].get(ref) or {"adapter": pulled["states"].get(ref, "unknown")}
                watch = watches.setdefault(open_row["dispatch_id"], _Watch(now - open_row["age"], 0.0, 2))
                verdict = watch.see(seen, now)
                if _blocked(seen) and not watch.blocked:
                    watch.blocked = True
                    self._remote_mail(row, open_row, f"{row['name']}:{open_row['target_ref']} is waiting at an "
                                      f"approval or question after message {open_row['dispatch_id']}; still watching.",
                                      f"blocked-{open_row['dispatch_id']}")
                if now - watch.started > timeout:
                    verdict = ("unobserved", None) if verdict == "unobservable" else ("timeout", None)
                if not isinstance(verdict, tuple):
                    waits.append(self.backoff(now - watch.started, interval) if verdict == "unobservable"
                                 else interval)
                    continue
                state = verdict[0]
                # A reply is often the last thing a turn does: fetch once more before telling the sender, and ask
                # for the last visible message there.
                try:
                    again = self._pull(row, probe=[ref], ack=pending)
                except Error:
                    waits.append(interval)
                    continue
                pending = again["ack"]
                snippet = (again["observed"].get(ref) or {}).get("snippet")
                if self._answered(open_row):
                    ended.append(self._close_remote(open_row, "answered"))
                elif state == "unobserved":
                    self._log({"event": "unobserved", "dispatch_id": open_row["dispatch_id"], "target": ref})
                    reason = (f"for a day its harness there reported {seen.get('adapter') or 'no state'} and no "
                              "front-end there showed it")
                    ended.append(self._settle_remote(row, open_row, state, reason=reason, snippet=snippet))
                else:
                    ended.append(self._settle_remote(row, open_row, state, where=seen if verdict[1] else None,
                                                     snippet=snippet))
            if waits:
                # Every dispatch still followed waits; with none left the next round returns.
                self.sleep(min(waits))

    def _answered(self, row):
        """Whether the target of a dispatch has reported to its sender since, or answered it."""
        with self.store.snapshot():
            return self._answer(row["dispatch_id"], Native(row["target_harness"], row["target_native_id"]),
                                Native(row["from_harness"], row["from_native_id"])) is not None

    def _close_remote(self, row, state):
        """End following a remote dispatch without telling its sender."""
        with self.store.write() as db:
            db.execute(f"UPDATE dispatches SET closed_at=({NOW}) WHERE dispatch_id=?", (row["dispatch_id"],))
        return {"dispatch_id": row["dispatch_id"], "state": state, "settled": None}

    def _settle_remote(self, machine, row, state, reason=None, attempts=None, where=None, snippet=None):
        """Tell the sender of a remote dispatch that its target stopped, timed out, cannot be observed or cannot
        be reached. where is the observation when a front-end on that machine showed the end."""
        label = f"{machine['name']}:{row['target_ref']}"
        if state == "unobserved":
            there = f"session-dns on {machine['name']} --"
            body = (f"{label} cannot be observed after message {row['dispatch_id']}: {reason}. No stop notice will "
                    f"follow; check with {there} status {row['target_ref']} --live or {there} read {row['target_ref']}.")
        elif state == "unreachable":
            body = f"{machine['name']} could not be reached {attempts} times in a row while following message " \
                   f"{row['dispatch_id']} to {label}. Last error: {reason}"
        elif where and state == "gone":
            body = f"{label} is gone: its {where['host']} {where.get('window') or 'window'} on {machine['name']} " \
                   f"closed after message {row['dispatch_id']}."
        elif where:
            body = f"{label} stopped ({state}, observed in {where['host']} on {machine['name']}) after message " \
                   f"{row['dispatch_id']}."
        else:
            action = "is still running" if state == "timeout" else "stopped"
            body = f"{label} {action} ({state}) after message {row['dispatch_id']}."
        if snippet:
            body += f"\nLast message: {snippet}"
        settled = self._remote_mail(machine, row, body, f"settled-{row['dispatch_id']}")
        with self.store.write() as db:
            db.execute(f"UPDATE dispatches SET closed_at=({NOW}) WHERE dispatch_id=?", (row["dispatch_id"],))
        return {"dispatch_id": row["dispatch_id"], "state": state,
                "settled": settled.get("dispatch_id") if isinstance(settled, dict) else None}

    def _remote_mail(self, machine, row, body, key):
        """Send the sender of a remote dispatch a settled mail from its target there."""
        sender = self._sender(row)
        if sender is None:
            return None
        target = Native(row["target_harness"], row["target_native_id"]) if row["target_harness"] else None
        try:
            return self._send(str(sender), body, key, True, None, kind="settled", form="wake",
                              reply_to=row["dispatch_id"], origin=target,
                              origin_host=machine["remote_host"] or machine["name"], from_label=row["target_ref"])
        except Error as exc:
            return exc.details.get("dispatch") or {"error": exc.message}

    def _start_follower(self, machine):
        """Start one detached follower for machine unless one is running. Logs under watch/."""
        path = self._follow_lock_path(machine)
        log_path = Path(self.config.db).parent / "watch" / f"machine-{machine}.log"
        record = {"machine": machine, "log": str(log_path)}
        if _held(path):
            return {**record, "status": "running"}
        job = {"config": dataclasses.asdict(self.config), "machine": machine,
               "interval": _helper_interval(_FOLLOW_INTERVAL)}
        return {**record, **self._detach(_FOLLOWER, job, log_path, "the follower")}

    # spawn on another machine. The machine that runs the session creates it, with its own registry, harness CLIs,
    # Herdr and rules; the origin asks with one request and follows the first task like a remote send.

    def _spawn_away(self, away, harness, prompt, idempotency_key, notify, wait, parent, options):
        """spawn MACHINE:room/alias: run spawn there for the caller and record its first task as a remote dispatch."""
        if away[0] != "remote":
            raise Error("unsupported_spawn", f"{away[1]} is not a registered machine. Register it with machine add "
                        "to create sessions there.", machine=away[1])
        _, machine, ref = away
        identity.qualified(ref)
        if wait:
            raise Error("unsupported_wait", "--wait is unavailable for another machine. The sender is told when the "
                        "target reports or stops unless --no-notify is given.")
        if parent is not None:
            raise Error("invalid_argument", "--parent names a member on this machine. A session spawned on another "
                        "machine reports to the caller here.")
        if prompt is None:
            raise Error("invalid_argument", "spawn on another machine needs --prompt or --task-file: the first task "
                        "is how the new session knows whom to answer and report to.")
        _require_text(prompt, "Prompt")
        if options["if_absent"] and options["replace"]:
            raise Error("invalid_argument", "--if-absent keeps an existing member; --replace retires it. Pick one.")
        if options["charter_file"] is not None:
            raise Error("invalid_argument", f"--charter-file names a file on this machine. Copy the file to "
                        f"{machine['name']} and run the spawn on {machine['name']} itself, or use --charter NAME.")
        if not isinstance(harness, str) or not _REMOTE_HARNESS.fullmatch(harness):
            raise Error("invalid_argument", "--harness must be a harness name.")
        team_options = [flag for flag, given in (("--worktree", options["worktree"]), ("--base", options["base"]),
                                                 ("--charter", options["charter"])) if given]
        if team_options:
            self._require_feature(machine, "teams", ", ".join(team_options))
        if notify is None:
            notify = self._caller() is not None
        elif notify:
            self._require_caller("spawn --notify")
        # Only spawn runs there, and every value travels as --option=value, so none can become another option.
        args = ["spawn", ref, f"--harness={harness}"]
        for option in ("cwd", "model", "effort", "role", "name", "front", "herdr_session", "herdr_workspace",
                       "base", "charter"):
            if options[option]:
                args.append(f"--{option.replace('_', '-')}={options[option]}")
        if options["worktree"]:
            # A path is a path there.
            args.append("--worktree" if options["worktree"] is True else f"--worktree={options['worktree']}")
        args += [f"--scope={path}" for path in options["scopes"] or []]
        args += [flag for flag, on in (("--no-preamble", not options["preamble"]), ("--replace", options["replace"]),
                                       ("--if-absent", options["if_absent"])) if on]
        try:
            result = self._spawn_remote(machine, ref, args, prompt, idempotency_key, notify)
        except Error as exc:
            raise self._watching(exc, notify) from exc
        dispatch = result.get("dispatch") or {}
        if notify and dispatch.get("form") == "remote" and not dispatch.get("deduplicated"):
            result["watch"] = self._start_follower(machine["name"])
        return result

    def _require_feature(self, machine, feature, what):
        """Refuse before anything is recorded when the machine's session-dns lacks a feature `what` needs."""
        name = machine["name"]
        reply = remote.run(self.config, machine, ["version", "--json"], timeout=60)
        if reply.code is None:
            raise Error("remote_timeout", f"{name} did not answer in time.", machine=name)
        document = reply.document if reply.code == 0 else None
        features = (document.get("features") or []) if isinstance(document, dict) else []
        if feature not in features:
            raise Error("remote_spawn_unsupported", f"{name} runs a session-dns without the {feature} feature, which "
                        f"{what} needs. Update session-dns there, or spawn without {what}.", machine=name,
                        missing=[feature])

    def _warnings_path(self, key):
        digest = hashlib.sha256(f"{self.config.host}:{key}".encode("utf-8")).hexdigest()[:40]
        return Path(self.config.db).parent / "spawn-warnings" / f"{digest}.json"

    def _keep_warnings(self, key, warnings):
        """Keep the warnings of a spawn on another machine with its idempotency key, beside the registry, so that
        a same-key replay returns them. Best effort: a spawn never fails for it."""
        path = self._warnings_path(key)
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            temporary = path.with_name(f".{path.name}.{os.getpid()}")
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with open(descriptor, "w", encoding="utf-8") as file:
                json.dump({"key": key, "warnings": list(warnings)}, file, ensure_ascii=False)
            portable.replace(temporary, path)
        except OSError:
            pass

    def _kept_warnings(self, key):
        try:
            record = json.loads(self._warnings_path(key).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        return list(record.get("warnings") or []) if isinstance(record, dict) and record.get("key") == key else []

    def _spawn_remote(self, machine, ref, args, prompt, idempotency_key, follow):
        """Record the first task once, then run spawn there with the task on stdin and this caller as its sender."""
        name = machine["name"]
        caller = self._caller()
        key = str(uuid.uuid4()) if idempotency_key is None else _require_text(idempotency_key, "Idempotency key")
        request = [str(caller) if caller else None, f"{name}:{ref}", prompt, "spawn", args]
        digest = hashlib.sha256(json.dumps(request, ensure_ascii=False).encode()).hexdigest()
        with self.store.write() as db:
            sender = self.store.member_by_native(caller.harness, caller.native_id) if caller else None
            previous = db.execute("SELECT * FROM dispatches WHERE host=? AND idempotency_key=?",
                                  (self.config.host, key)).fetchone()
            if previous:
                if previous["payload_hash"] != digest:
                    raise Error("idempotency_conflict", "This key identifies a different sender, target or request.",
                                dispatch_id=previous["dispatch_id"])
                if previous["delivery_status"] in ("queued", "completed", "stored"):
                    member = {"ref": f"{name}:{ref}", "machine": name, "harness": previous["target_harness"],
                              "native_id": previous["target_native_id"]}
                    replay = {"machine": name, "member": member, "spawn": "deduplicated",
                              "dispatch": {**dict(previous), "deduplicated": True}}
                    warnings = self._kept_warnings(key)
                    if warnings:
                        replay["warnings"] = warnings
                    return replay
                # The other machine keeps the same key, so a retry cannot create a second session.
                dispatch_id = previous["dispatch_id"]
            else:
                dispatch_id = str(uuid.uuid4())
                db.execute("INSERT INTO dispatches(dispatch_id,idempotency_key,host,payload_hash,from_member_id,"
                           "delivery_status,target_harness,target_native_id,kind,form,body,from_harness,"
                           "from_native_id,target_machine,target_ref,follow)"
                           " VALUES(?,?,?,?,?,'pending','','','task','remote',?,?,?,?,?,?)",
                           (dispatch_id, key, self.config.host, digest, sender["id"] if sender else None, prompt,
                            caller.harness if caller else None, caller.native_id if caller else None, name, ref,
                            int(bool(follow))))
        args = [*args, "--task-file=-", f"--idempotency-key={key}", f"--from-host={self.config.host}",
                f"--from-dispatch={dispatch_id}"]
        if caller:
            args.append(f"--from={caller}")
        if sender:
            args.append(f"--from-label={sender['group_name']}/{sender['alias']}")
        document, member, receipt, failure, refused, there = {}, None, {}, None, False, None
        try:
            reply = remote.run(self.config, machine, [*args, "--json"], stdin=prompt)
        except Error as exc:
            status, failure = "failed", Error(exc.code, f"{exc.message} Retry with --idempotency-key {key}; "
                                              f"{name} creates the session once.")
        else:
            document, error = reply.document if isinstance(reply.document, dict) else {}, reply.error
            if reply.code is None:
                status = "unknown"
                failure = Error("remote_unconfirmed", f"{name} did not answer in time. Retry with --idempotency-key "
                                f"{key}; {name} creates the session once.")
            elif error is not None:
                details = there = error.get("details") or {}
                member, receipt = details.get("member"), details.get("dispatch") or {}
                status = receipt.get("delivery_status") or "failed"
                message = error.get("message", "")
                if error.get("code") == "usage_error":
                    # A build from before remote spawn rejects the request's options before doing anything.
                    failure = Error("remote_spawn_unsupported", f"{name} runs a session-dns that cannot create "
                                    f"sessions for another machine ({message}). Update session-dns there.")
                else:
                    failure = Error(error.get("code", "remote_error"), f"{name}: {message}")
                # Without a member there, nothing was created: no dispatch is kept here either.
                refused = member is None
            elif isinstance(document.get("member"), dict):
                member, receipt = document["member"], document.get("dispatch") or {}
                status = receipt.get("delivery_status") or "unknown"
                refused = document.get("spawn") == "reused"  # It sent nothing; neither did this side.
                if not refused and status not in ("queued", "completed", "stored"):
                    failure = Error("remote_delivery_failed", f"{name} created the session; its first task's "
                                    f"delivery status is {status}. {receipt.get('error') or ''}".strip())
            else:
                status = "unknown"
                detail = (reply.stderr or reply.stdout).strip()
                failure = Error("remote_unconfirmed", f"{name}: unexpected answer (exit {reply.code})."
                                + (f" {detail}" if detail else "") + f" Retry with --idempotency-key {key}.")
        shown = None
        if member:
            shown = {"ref": f"{name}:{member.get('group_name')}/{member.get('alias')}", "machine": name,
                     **{field: member.get(field) for field in ("id", "harness", "native_id", "role", "model",
                                                               "scopes")}}
        with self.store.write() as db:
            if refused:
                db.execute("DELETE FROM dispatches WHERE dispatch_id=?", (dispatch_id,))
                saved = None
            else:
                db.execute(f"UPDATE dispatches SET delivery_status=?,remote_status=?,remote_dispatch_id="
                           f"COALESCE(?,remote_dispatch_id),target_harness=COALESCE(?,target_harness),"
                           f"target_native_id=COALESCE(?,target_native_id),error=?,updated_at=({NOW}) "
                           "WHERE dispatch_id=?",
                           (status, receipt.get("delivery_status"), receipt.get("dispatch_id"),
                            (member or {}).get("harness"), (member or {}).get("native_id"),
                            failure.message if failure else None, dispatch_id))
                saved = dict(db.execute("SELECT * FROM dispatches WHERE dispatch_id=?", (dispatch_id,)).fetchone())
                saved["notice"] = {"route": f"machine:{name}", "remote": receipt.get("notice")}
            if receipt.get("host"):
                db.execute(f"UPDATE machines SET remote_host=?,updated_at=({NOW}) WHERE host=? AND name=? "
                           "AND remote_host IS NOT ?", (receipt["host"], self.config.host, name, receipt["host"]))
        if failure:
            extra = {**({"dispatch": saved} if saved else {}), **({"member": shown} if shown else {}),
                     **({"remote": there} if there else {})}
            raise Error(failure.code, failure.message, machine=name, **extra) from failure
        result = {"machine": name, "member": shown, "spawn": document.get("spawn")}
        for field in ("front", "worktree", "charter", "warnings"):
            if document.get(field):
                result[field] = document[field]
        if result.get("warnings"):
            self._keep_warnings(key, result["warnings"])
        if saved:
            result["dispatch"] = saved
        return result

    def _spawn_for(self, ref, prompt, wait, notify, parent, idempotency_key, from_host, from_ref, from_label,
                   from_dispatch):
        """Check a spawn another machine asks for. Returns the first task's key, the sender options for its
        delivery, and the earlier answer when the same request already created the session here."""
        if from_host is None:
            raise Error("invalid_argument", "--idempotency-key is for spawn on another machine. Use --if-absent "
                        "to keep a member that exists.")
        if not isinstance(from_host, str) or not from_host.strip() or ":" in from_host:
            raise Error("invalid_argument", "--from-host must be a host name.")
        if from_host == self.config.host:
            raise Error("invalid_argument", "--from-host names this host. Spawn without it.")
        if wait or notify or parent is not None:
            raise Error("invalid_argument", "--wait, --notify and --parent are unavailable with --from-host.")
        if prompt is None:
            raise Error("invalid_argument", "spawn --from-host needs the first task.")
        _require_text(idempotency_key, "Idempotency key")
        origin = identity.native(from_ref) if from_ref else None
        group_name, alias = identity.qualified(ref)
        # Not spawn-: report treats the first task as work given by its sender, the only parent it has here.
        key = f"from:{from_host}:{idempotency_key}"
        with self.store.snapshot():
            row = self.store.db.execute("SELECT * FROM dispatches WHERE host=? AND idempotency_key=?",
                                        (self.config.host, key)).fetchone()
            member = self.store.member_by_native(row["target_harness"], row["target_native_id"]) if row else None
        options = dict(origin=origin, origin_host=from_host, from_label=from_label, remote_dispatch_id=from_dispatch)
        if row is None:
            return key, options, None
        if not member or (member["group_name"], member["alias"]) != (group_name, alias):
            raise Error("idempotency_conflict", "This key already created another session, or one that is gone.",
                        dispatch_id=row["dispatch_id"])
        done = {"member": member, "spawn": "deduplicated", "dispatch": {**dict(row), "deduplicated": True}}
        warnings = self._kept_warnings(key)
        if warnings:
            done["warnings"] = warnings
        return key, options, done

    def _membership(self):
        """The routing lock for a membership change. Deliveries hold it shared while they run, so a change waits
        for them up to SESSION_DNS_ROUTING_WAIT seconds (default 30; 0 fails at once) before routing_busy."""
        wait = _routing_wait()
        return self.store.routing(membership=True, wait=wait > 0, timeout=wait if wait > 0 else None)

    def _unclaimed(self, exc, ref, native, token, *, harness, role, model, roots, scopes, above, group, **kept):
        """The error for a session created for an alias that a live member other than the planned one now holds:
        the session stays unregistered, and the hint never retires that member. A secretary is left (a second one
        would split the room's audits); any other role is joined under a free alias."""
        alias = ref.rsplit("/", 1)[1]
        if exc.code == "secretary_conflict":
            claim = self._claim(ref, native, token, role=role, model=model, roots=roots, scopes=scopes,
                                replace=False, above=above, group=group)[:-1]
            advice = (f"Leave it: the room keeps the member it has, and an audit run again plans against that. "
                      f"Stop the session in {harness} if it is not needed.")
            if claim:
                advice += f" Release the reservation with: {' && '.join(claim)}"
        else:
            with self.store.snapshot():
                taken = {member["alias"] for member in self.store.members(group["id"])}
            free = next(f"{alias}-{number}" for number in itertools.count(2) if f"{alias}-{number}" not in taken)
            claim = self._claim(ref, native, token, role=role, model=model, roots=roots, scopes=scopes,
                                replace=False, above=above, group=group, as_ref=f"{group['name']}/{free}")
            advice = f"To keep it, join it under a new alias: {' && '.join(claim)}. Otherwise leave it."
        return Error(exc.code, f"{exc.message} Nothing was retired: {ref} keeps that member. The {harness} session "
                     f"{native} was created and is not registered. {advice}", target=str(native), reservation=token,
                     ref=ref, claim=claim, **kept)

    def _claim(self, ref, native, token, *, role, model, roots, scopes, replace, above, group, as_ref=None):
        """The commands that register a session spawn created but could not register: release the reservation
        here when possible, so that one join is enough. as_ref joins it under another alias."""
        commands = []
        try:
            self.spawn_cancel(ref, token)
        except Error as exc:
            if exc.code != "reservation_not_found":
                commands.append(shlex.join(["session-dns", "spawn-cancel", ref, "--token", token]))
        except (OSError, sqlite3.Error):
            commands.append(shlex.join(["session-dns", "spawn-cancel", ref, "--token", token]))
        return commands + [self._join_command(as_ref or ref, native, role=role, model=model, roots=roots,
                                              scopes=scopes, replace=replace, above=above, group=group)]

    def _join_command(self, ref, native, *, role, model, roots, scopes, replace, above, group):
        """The join that registers a session spawn created as the spawn would have: role, model, the scopes it
        asked for (moved into its worktree), --replace and the parent."""
        join = ["session-dns", "join", ref, str(native)]
        if role:
            join += ["--role", role]
        if model:
            join += ["--model", model]
        for root in (roots if scopes else ()):
            join += ["--scope", root]
        if replace:
            join.append("--replace")
        parent = above
        if parent is None:
            try:
                with self.store.snapshot():
                    parent = self._self()
            except (Error, OSError, sqlite3.Error):
                parent = None
        if parent is not None:
            join += ["--parent", f"{parent['group_name']}/{parent['alias']}"]
            if parent["group_id"] != group["id"]:
                join.append("--cross-group")
        return shlex.join(join)

    def _cover(self, group_name, path):
        """Add path to the room's scopes unless they cover it, so check-scope finds the room there."""
        with self.store.write() as db:
            group = self.store.group(group_name)
            if not any(scope.within(path, root) for root in group["scopes"]):
                db.execute(f"UPDATE groups SET scopes=?,updated_at=({NOW}) WHERE id=?",
                           (json.dumps([*group["scopes"], path]), group["id"]))

    def _worktree_locks(self):
        """The folder of the claims on worktree paths (worktrees.prepare), beside the registry."""
        return Path(self.config.db).parent / "worktrees"

    def _spawn_failed(self, exc, ref, token, prepared, shown_worktree, harness, claim_as):
        """The error for a spawn that failed after its reservation and before the session was registered.

        A session that may exist keeps the reservation, for spawn-cancel or join, and so does an interrupt (a
        BaseException such as KeyboardInterrupt), which stands for a process that dies there. A start that may
        still come up (the error names a pane or a session: a front-end waiting at a prompt) keeps the worktree
        and branch for the join the error describes, and releases the reservation so that join can claim it. Only
        when nothing was started is what this spawn made taken back (worktrees.discard), while the reservation
        still holds the alias; then the reservation is released. Whatever is left is named in the error.

        When the error names the session (native, or the threadId of the start receipt), it also gives the
        commands that claim it as the spawn would have registered it (claim_as, see _join_command); a worktree
        kept for it is added to the room's scopes first, as a registered spawn's is, so the join passes the
        scope check."""
        if not isinstance(exc, Exception):
            return exc
        details = dict(exc.details) if isinstance(exc, Error) else {}
        kept = {"worktree": shown_worktree} if prepared else {}
        thread = (details.get("receipt") or {}).get("threadId")
        named = details.get("native") or (f"{harness}:{thread}" if thread else None)

        def claimed(left, reserved):
            """The error, with the commands that claim the session it names."""
            message, extra = exc.message, {}
            if named:
                if left.get("worktree_kept"):
                    try:
                        self._cover(identity.qualified(ref)[0], left["worktree_kept"])
                    except (Error, OSError, sqlite3.Error):
                        pass
                claim = ([shlex.join(["session-dns", "spawn-cancel", ref, "--token", token])] if reserved else []) \
                    + [self._join_command(ref, named, **claim_as)]
                message, extra = f"{message} Claim the session with: {' && '.join(claim)}", {"claim": claim}
            return Error(exc.code, message, **{**details, **kept, **left, **extra})

        if isinstance(exc, Error) and (details.get("unconfirmed", False) or thread):
            return claimed({**worktrees.kept(prepared), "reservation": token, "ref": ref}, True)
        started = isinstance(exc, Error) and any(details.get(key) for key in ("pane_id", "native"))
        left = {}
        if prepared and isinstance(exc, Error) and not started:
            try:
                left = worktrees.discard(prepared, self._worktree_locks())
            except (Error, OSError):
                left = worktrees.kept(prepared)
        elif prepared:
            # Started and perhaps coming up, or something unexpected: what was made stays for the session.
            left = worktrees.kept(prepared)
        try:
            self.spawn_cancel(ref, token)
        except (Error, OSError, sqlite3.Error):
            left["reservation"] = token
        if isinstance(exc, Error):
            return claimed(left, "reservation" in left) if left or named else exc
        return Error("spawn_failed", f"The session was not created: {type(exc).__name__}: {exc}", ref=ref,
                     **kept, **left)

    def spawn_cancel(self, ref, token):
        name, alias = identity.qualified(ref)
        with self.store.write() as db:
            group = self.store.group(name)
            deleted = db.execute("DELETE FROM spawn_reservations WHERE group_id=? AND alias=? AND token=?",
                                 (group["id"], alias, token))
            if not deleted.rowcount:
                raise Error("reservation_not_found", "No matching spawn reservation.")
        return {"released": ref}

    def spawn(self, ref, harness="codex", cwd=None, model=None, effort=None, role="", scopes=None,
              prompt=None, preamble=True, replace=False, cross_group=False, wait=False, timeout=1800.0, interval=5.0,
              *, name=None, notify=None, parent=None, if_absent=False, front=None, herdr_session=None,
              herdr_workspace=None, worktree=False, base=None, charter=None, charter_file=None,
              idempotency_key=None, from_host=None, from_ref=None, from_label=None, from_dispatch=None,
              first_kind="task", planned_teammates=None, staff_first=False, replacing=None, no_parent=False):
        """Create, register and brief a session; see the spawn command. first_kind "note" sends the first prompt
        as a note that still starts the session's first turn (a member on standby: nothing waits on it and no
        report answers it). planned_teammates: (alias, role) of the members staff creates alongside this one,
        named in the preamble until they exist. staff_first: the first prompt's key is
        staff-first:<room>/<alias>:<native id>, also kept with the charter copy, so a later staff run can tell
        from the ledger whether it arrived. replacing: {id, native_id, role} the member under the alias must
        still have when it is retired, checked in the transaction that retires it. no_parent: register the session
        with no parent, never the one the alias had."""
        _user_key(idempotency_key)
        if no_parent and parent is not None:
            raise Error("invalid_argument", "A spawn with no parent takes no --parent.")
        if replacing is not None and not replace:
            raise Error("invalid_argument", "replacing names the member a --replace retires.")
        if first_kind not in ("task", "note"):
            raise Error("invalid_argument", "The first message of a spawn is a task or a note.")
        if base is not None and not worktree:
            raise Error("invalid_argument", "--base is the start of the --worktree branch; give --worktree too.")
        if worktree is not False and worktree is not True and (not isinstance(worktree, str) or not worktree.strip()):
            raise Error("invalid_argument", "--worktree takes no value or a path.")
        with self.store.snapshot():
            away = self._destination(ref) if from_host is None else None
        if away is not None:
            # MACHINE:room/alias: that machine's session-dns creates the session; see _spawn_away.
            return self._spawn_away(away, harness, prompt, idempotency_key, notify, wait, parent, dict(
                cwd=cwd, model=model, effort=effort, role=role, name=name, front=front, herdr_session=herdr_session,
                herdr_workspace=herdr_workspace, scopes=scopes, preamble=preamble, replace=replace,
                if_absent=if_absent, worktree=worktree, base=base, charter=charter, charter_file=charter_file))
        sent_for, first_key = {}, None
        if from_host is not None or idempotency_key is not None:
            # Another machine asks for this spawn for one of its sessions; a retry returns what it created.
            first_key, sent_for, done = self._spawn_for(ref, prompt, wait, notify, parent, idempotency_key,
                                                        from_host, from_ref, from_label, from_dispatch)
            if done is not None:
                return done
            notify, cross_group = False, True
        elif any(value is not None for value in (from_ref, from_label, from_dispatch)):
            raise Error("invalid_argument", "--from, --from-label and --from-dispatch need --from-host.")
        group_name, alias = identity.qualified(ref)
        if if_absent and replace:
            raise Error("invalid_argument", "--if-absent keeps an existing member; --replace retires it. Pick one.")
        adapter = self.adapters.get(harness)
        if not adapter or not adapter.supports_spawn:
            refusal = getattr(adapter, "spawn_refusal", None)
            raise Error("unsupported_spawn", refusal if isinstance(refusal, str) else (
                f"Session creation is unavailable for {harness}. Start the session in {harness} itself and "
                f"register it with session-dns join <room>/<alias> {harness}:<ID>."))
        # A front-end to open the session in is checked before anything is created.
        shown = herdr_front.check(harness, front, self.hosts, herdr_session) if front is not None else None
        if name is not None:
            _require_text(name, "Session name")
        elif harness == "codex":
            name = f"{group_name}/{alias} · {role}" if role.strip() else f"{group_name}/{alias}"
        if wait and prompt is None:
            raise Error("invalid_argument", "spawn --wait requires --prompt or --task-file.")
        if wait:
            self._validate_positive_number(timeout, "invalid_timeout", "--timeout")
            self._validate_positive_number(interval, "invalid_interval", "--interval")
        if prompt is not None:
            _require_text(prompt, "Prompt")
        if notify is None:
            notify = self._caller() is not None
        elif notify:
            self._require_caller("spawn --notify")
        # The charter is read now, so a missing file stops the spawn before anything is created.
        label, standing = charters.choose(role, harness, charter, charter_file)
        token = str(uuid.uuid4())
        with self.store.write() as db:
            group = self.store.group(group_name)
            sender = self._self()
            if prompt is not None:
                self._cross_guard(sender, group["id"], cross_group)
            self._available(group["id"], alias)
            existing = self.store.member_by_alias(group["id"], alias)
            roots = scope.narrow(scopes, group["scopes"])
            above = self._parent_of(parent, group["id"], cross_group, existing) if parent is not None else None
            if existing and if_absent:
                # The member is already there: reuse it when it is what was asked for, and send it nothing.
                asked_roots = roots
                if worktree and roots:
                    # Scopes as spawn --worktree registered them: moved into the worktree.
                    planned = worktrees.plan(scope.normalize(cwd or roots[0]), group_name, alias, worktree, base)
                    asked_roots = worktrees.moved(roots, planned, planned)
                differs = [what for what, asked, has in (
                    ("harness", harness, existing["harness"]), ("role", role or None, existing["role"]),
                    ("scope", sorted(asked_roots or group["scopes"]) if scopes else None,
                     sorted(existing["scopes"] or group["scopes"])),
                    ("parent", above["id"] if above else None, existing["spawned_by"]),
                ) if asked is not None and asked != has]
                if differs:
                    raise Error("spawn_conflict", f"{ref} exists with another {' and '.join(differs)}.",
                                differs=differs, member=existing)
                return {"member": existing, "spawn": "reused",
                        "charter": charters.of(self.config.db, existing)["charter"]}
            if existing and not replace:
                raise Error("alias_exists", f"{ref} already exists. Use --replace to retire it.")
            _expect_bound(ref, existing, replacing)
            directory = scope.normalize(cwd or (roots or group["scopes"])[0])
            if not os.path.isdir(directory) or not any(scope.within(directory, r) for r in (roots or group["scopes"])):
                raise Error("invalid_cwd", "Spawn needs an existing directory within the member's effective scopes.")
            db.execute("INSERT INTO spawn_reservations(group_id,alias,token) VALUES(?,?,?)",
                       (group["id"], alias, token))
        prepared, shown_worktree = None, {}
        try:
            if worktree:
                # The worktree is made outside the registry lock; the reservation holds the alias meanwhile, and
                # until a failed spawn has taken back what it made.
                planned = worktrees.plan(directory, group_name, alias, worktree, base)
                prepared = worktrees.prepare(planned, self._worktree_locks())
                shown_worktree = {key: prepared[key] for key in ("path", "branch", "base", "created", "base_commit")
                                  if key in prepared}
                directory = worktrees.directory(planned, prepared)
                roots = worktrees.moved(roots, planned, prepared)
            durable = {"charter": standing} if standing and not shown and \
                getattr(adapter, "durable_charter", False) is True else {}
            if shown:
                receipt = herdr_front.start(*shown, group_name, alias, directory, harness, model=model, effort=effort,
                                            name=name, workspace=herdr_workspace, adapter=adapter)
            else:
                receipt = adapter.spawn(directory, model=model, effort=effort, name=name, **durable)
        except BaseException as exc:
            failure = self._spawn_failed(exc, ref, token, prepared, shown_worktree, harness, dict(
                role=role, model=model, roots=roots, scopes=scopes, replace=replace, above=above, group=group))
            if failure is exc:
                raise
            raise failure from exc
        native = identity.native(f"{harness}:{receipt['threadId']}")
        warnings = list(receipt.get("warnings") or ())
        try:
            # Before registration, each in its own write: a session that is not registered in the end can still be
            # claimed with join as printed, in a room that covers its worktree, and keeps its charter.
            if staff_first:
                first_key = f"{_STAFF_FIRST}{group_name}/{alias}:{native.native_id}"
            charters.keep(self.config.db, {"harness": harness, "native_id": native.native_id}, label, standing,
                          **({"worktree": shown_worktree} if prepared else {}),
                          **({"first_key": first_key} if staff_first else {}))
        except OSError as exc:
            warnings.append(f"The charter copy for session-dns charter was not kept: {exc}.")
        try:
            if prepared:
                self._cover(group_name, prepared["path"])
            with self._membership(), self.store.write() as db:
                if not db.execute("DELETE FROM spawn_reservations WHERE token=?", (token,)).rowcount:
                    raise Error("reservation_lost", f"The reservation for {ref} was released.")
                group = self.store.group(group_name)
                # In the transaction that retires it: the member a replacement was planned against.
                _expect_bound(ref, self.store.member_by_alias(group["id"], alias), replacing)
                spawner = None if no_parent else above or self._self()
                member = self._register(group, alias, native, role, receipt.get("model") or model or "", roots, "",
                                        replace, False, spawned_by=spawner["id"] if spawner else None,
                                        inherit=not no_parent)
                present = self.store.members(group["id"])
                teammates = [f"{m['alias']} ({m['role'] or m['harness']})" for m in present if m["id"] != member["id"]]
                known = {m["alias"] for m in present}
                teammates += [f"{other} ({other_role or 'member'}, being created)"
                              for other, other_role in planned_teammates or () if other not in known]
        except (Error, OSError, sqlite3.Error) as exc:
            kept = {"worktree": shown_worktree} if prepared else {}
            if isinstance(exc, Error) and exc.code in ("secretary_conflict", "member_changed") and \
                    exc.details.get("held"):
                # The alias is held by a live member that was not the one planned: never retire it from here.
                raise self._unclaimed(exc, ref, native, token, harness=harness, role=role,
                                      model=receipt.get("model") or model, roots=roots, scopes=scopes, above=above,
                                      group=group, **kept) from exc
            claim = self._claim(ref, native, token, role=role, model=receipt.get("model") or model, roots=roots,
                                scopes=scopes, replace=replace, above=above, group=group)
            raise Error("spawn_registration_failed", f"{exc} The {harness} session {native} exists but is not "
                        f"registered. Claim it with: {' && '.join(claim)}", target=str(native), reservation=token,
                        ref=ref, claim=claim, **kept) from exc
        result = {"member": member, "spawn": "created", "charter": label}
        if prepared:
            result["worktree"] = shown_worktree
        if warnings:
            result["warnings"] = warnings
            if first_key is not None:
                # Another machine asked: a retry with its key returns these too.
                self._keep_warnings(first_key, warnings)
        if shown:
            # The pane is where the member is shown: delivery, wait and tree find it there.
            self._record_location(native, shown[0], receipt["where"], **{herdr_front.OPENED: True})
            result["front"] = {**receipt["where"], "agent": receipt["agent"],
                               "session_reported": receipt["session_reported"]}
        if prompt is not None:
            framing = None
            if preamble:
                # The first task is mail like any other: its header line names it, whom to answer and how to
                # report. Only a spawn from no session has no header, so the preamble says how to report.
                framing = (f"Room {ref}. Identity {native}. Role {role or 'unspecified'}.\n"
                           f"Scopes: {', '.join(roots or group['scopes'])}. "
                           f"Teammates: {', '.join(teammates) or 'none'}.\n"
                           "Use session-dns whoami, check-scope before work, and checkin at milestones. "
                           + ("" if self._caller() else "When finished, run session-dns report --done '<summary>' "
                              "(or --failed). ")
                           + "When a [session-dns] notice line arrives, run session-dns check.")
                if standing:
                    framing += "\n\n" + charters.framed(standing)
            try:
                first = {"kind": "note", "starts_turn": True} if first_kind == "note" else {}
                result["dispatch"] = self._send(str(native), prompt, first_key or "spawn-" + token, cross_group,
                                                expected=member["id"], preamble=framing, mark=False, **first,
                                                **sent_for)
            except Error as exc:
                watched = self._watching(exc, notify)
                raise Error(exc.code, exc.message, **{**watched.details, "member": member}) from exc
            if shown:
                result["front"]["session_reported"] = herdr_front.confirm(*shown, receipt, harness)
            if wait:
                result["wait"] = self.wait(
                    [ref], mode="all", timeout=timeout, interval=interval, start_grace=_WAIT_DISPATCH_START_GRACE,
                )
            # A settled --wait already told the caller; otherwise a supervisor reports the end later.
            if notify and not result["dispatch"].get("deduplicated") and not (wait and _saw_end(result["wait"])):
                result["watch"] = self._start_supervisor(result["dispatch"]["dispatch_id"])
            elif not (wait and _saw_end(result["wait"])):
                self._mark_after(result["dispatch"])
        return result


def _helper(service, work):
    """Run a detached helper's work on service and return the log line that ends it.

    A helper may outlive its release: an installer that rolls back restores the older registry. So it never
    creates or upgrades the registry; once the file is gone, replaced or at another schema version it stops
    without writing and logs registry_changed with the version it found.
    """
    service.helper = True
    try:
        result = {"event": "finished", **work(service)}
    except RegistryChanged as exc:
        result = {"event": "registry_changed", "version": exc.version, "reason": exc.message}
    except Error as exc:
        result = {"event": "finished", "status": "error",
                  "error": {"code": exc.code, "message": exc.message, **exc.details}}
    finally:
        try:
            service.close()
        except (Error, OSError):
            pass
    print(json.dumps(result, ensure_ascii=False, default=str), flush=True)
    return result


def _supervise_main():
    """Entry point of the detached supervisor process started by Service._start_supervisor."""
    job = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    _detached()
    print(json.dumps({"event": "started", "dispatch_id": job["dispatch_id"], "pid": os.getpid()}), flush=True)
    # Wait on a read-only registry, so the supervisor creates no files until it has something to send.
    service = Service(Config(**job["config"]), self_ref=job["self"], readonly=True)
    _helper(service, lambda s: s.supervise(job["dispatch_id"], timeout=job["timeout"],
                                           interval=job.get("interval") or 5.0))
    return 0


def _detached():
    """Common start of a detached worker: fork away from the runner and detach stdin. On Windows the runner was
    started detached and is not waited for (Service._detach), so it is the worker."""
    if not portable.WINDOWS and os.fork():
        os._exit(0)
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)


def _wake_main():
    """Entry point of the detached waker started by Service._start_waker."""
    job = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    _detached()
    print(json.dumps({"event": "started", "target": job["target"], "pid": os.getpid()}), flush=True)
    # The waker acts for no session. An explicit self keeps the inherited environment from naming one.
    _helper(Service(Config(**job["config"]), self_ref=job["target"]),
            lambda s: s.wake_later(job["target"], interval=job.get("interval") or _WAKE_INTERVAL))
    return 0


def _mark_main():
    """Entry point of the detached read marker started by Service._start_marker."""
    job = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    _detached()
    print(json.dumps({"event": "started", "target": job["target"], "pid": os.getpid()}), flush=True)
    # The marker acts for no session and sends no mail, so it opens the registry read-only.
    service = Service(Config(**job["config"]), self_ref=job["target"], readonly=True)
    service.remember = False
    _helper(service, lambda s: s.mark_when_done(job["target"], interval=job.get("interval") or 5.0))
    return 0


def _follow_main():
    """Entry point of the detached follower started by Service._start_follower."""
    job = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    _detached()
    print(json.dumps({"event": "started", "machine": job["machine"], "pid": os.getpid()}), flush=True)
    service = Service(Config(**job["config"]))
    service.remember = False
    _helper(service, lambda s: s.follow(job["machine"], interval=job.get("interval") or _FOLLOW_INTERVAL))
    return 0
