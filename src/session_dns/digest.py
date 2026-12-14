"""`digest`: the evidence pack of a member's subtree or of a room, for someone who audits a team.

Everything here is read from what this machine already records: the registry (members, check-ins), the mailbox
ledger (every task, question, reply, report and stop notice), one live look per member as `tree --live` takes it,
the harness's own subagent records, and a few local `git` commands per working folder. It never writes the
registry, never sends anything, never runs a model and never runs a network command, so two packs of an unchanged
team differ only in their ages and `generated_at`.

build() returns a plain dict with stable top-level keys (see PACK_KEYS); render() turns it into one screen of
text, the most important first. Lists and texts are capped; `truncated` says how many entries each list lost.

Work states (each task or question), with the arrival test report routing and tree share (service.arrived):
- queued: arrived as text in the session's queue; whether a turn has taken it up is not recorded.
- delivered: arrived in the recipient's mailbox (or accepted by the other machine) and not yet read.
- read: the recipient read it with `check`; no answer yet.
- answered: a question the recipient replied to.
- done / failed: the recipient's report bound to it arrived (the latest of several).
- settled: the turn that carried it ended, or its supervisor gave its final word, without an answer.
- failed (no answer) / unconfirmed: it did not arrive: its delivery failed, or is pending or unconfirmed.
Open work is queued, delivered or read, or a settled task, owed to someone who can receive the answer.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import charter as charters, identity, opening, portable
from . import subagents as subagent_records
from .models import Error, Native
from .service import _activity, _can, _host_state, _observed, _spawn_task, _target, arrived
from .store import ACTIVE_MEMBER

SCHEMA = 1
STALE_AFTER = 1800
GIT_TIMEOUT = 5
PACK_KEYS = ("schema_version", "generated_at", "host", "target", "target_kind", "since", "stale_after_seconds",
             "options", "warnings", "counts", "waiting", "stalled", "reports", "members", "work", "truncated",
             "team", "room_id")

# List caps (entries kept) and text caps (characters kept).
MEMBERS_CAP = 200
WORK_CAP = 200
REPORTS_CAP = 50
WAITING_CAP = 100
CHECKINS_CAP = 10
COMMITS_CAP = 10
EVIDENCE_CAP = 20
# Candidates looked at per report, so a report of any size costs a bounded number of checks.
EXTRACT_CAP = 100
STALLED_CAP = 100
VALUE_CHARS = 300
LINE_CHARS = 160
NOTE_CHARS = 300
REPORT_CHARS = 1500
SUBJECT_CHARS = 120

OPEN = ("queued", "delivered", "read")
STATES = ("queued", "delivered", "read", "answered", "done", "failed", "settled", "unconfirmed")
_REST = ("live:idle", "live:loaded", "offline")

_DURATION = re.compile(r"(\d+(?:\.\d+)?)([smhdw])")
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
_URL = re.compile(r"\b[a-z][a-z0-9+.-]*://\S+", re.IGNORECASE)
_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
_TOKEN_SPLIT = re.compile(r"[\s`'\"<>()\[\]{},;]+")
_RELATIVE = re.compile(r"(?:\.{1,2}/)?[\w.@+-]+(?:/[\w.@+-]+)+/?")
_FILE_NAME = re.compile(r"[\w.@+-]*[\w-]\.[A-Za-z][\w]*")
_LINE_SUFFIX = re.compile(r"(?::\d+(?::\d+)?|#L\d+(?:-L?\d+)?)$")
_SHA = re.compile(r"\b[0-9a-f]{7,40}\b")
_DRIVE_PATH = re.compile(r"[A-Za-z]:[\\/]")  # an absolute Windows path: C:\x or C:/x
_TRAILING = ".,:;!?"


# Time

def _utc(dt):
    return dt.astimezone(timezone.utc)


def _iso(dt):
    return _utc(dt).strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def _ledger_time(dt):
    """A time in the registry's own text form, so that it compares with created_at as text."""
    return _utc(dt).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _age(dt, now):
    return max(0, int((now - dt).total_seconds())) if dt else None


def parse_duration(value, label="duration"):
    """Seconds in a duration such as 90, 90s, 30m, 2h, 1d, 1h30m; a bare number is seconds."""
    if isinstance(value, bool):
        raise Error("invalid_duration", f"{label} must be a duration such as 30m or 2h.")
    if isinstance(value, (int, float)):
        seconds = float(value)
    else:
        text = str(value).strip().lower()
        try:
            seconds = float(text)
        except ValueError:
            parts = _DURATION.findall(text)
            if not parts or "".join(number + unit for number, unit in parts) != text:
                raise Error("invalid_duration", f"{label} must be a duration such as 30m, 2h or 1h30m, "
                                                f"or a number of seconds; got {value!r}.") from None
            seconds = sum(float(number) * _UNITS[unit] for number, unit in parts)
    if seconds != seconds or seconds < 0 or seconds == float("inf"):
        raise Error("invalid_duration", f"{label} must be a finite, non-negative duration.")
    return seconds


def parse_since(value, now):
    """The start of the window: a datetime, an ISO time (local time when it has no offset), or a duration
    before now. None stays None."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return _utc(value if value.tzinfo else value.astimezone())
    text = str(value).strip()
    try:
        return now - timedelta(seconds=parse_duration(text, "--since"))
    except Error:
        pass
    stamp = _activity(text)
    if stamp is None:
        try:
            naive = datetime.fromisoformat(text)
        except ValueError:
            raise Error("invalid_since", f"--since must be an ISO time or a duration such as 2h; got {value!r}.") \
                from None
        stamp = _utc(naive.astimezone())
    return stamp


# Text

def _cap(text, limit):
    """(text cut to limit characters, whether it was cut)."""
    if text is None:
        return None, False
    if len(text) <= limit:
        return text, False
    return text[:limit - 1].rstrip() + "…", True


def _first_line(text, limit=LINE_CHARS):
    line = next((part.strip() for part in (text or "").splitlines() if part.strip()), "")
    return _cap(line, limit)[0]


def _split_handoff(body):
    """(summary, handoff) of a report body, as report writes it."""
    body = body or ""
    summary, marker, handoff = body.partition("\n\nHandoff: ")
    return summary, (handoff if marker else None)


def _ago(seconds):
    if seconds is None:
        return "?"
    seconds = int(seconds)
    if seconds < 90:
        return f"{seconds}s"
    if seconds < 5400:
        return f"{seconds // 60}m"
    if seconds < 172800:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


# git

def _git(folder, *args, stdin=None, timeout=GIT_TIMEOUT):
    """(exit status or None, stdout) of a local git command that never prompts and takes no optional lock."""
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}
    try:
        done = subprocess.run(portable.argv(["git", "-C", folder, *args]), input=stdin, capture_output=True,
                              encoding="utf-8", errors="replace", timeout=timeout, check=False, env=env,
                              stdin=None if stdin is not None else subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None, ""
    return done.returncode, done.stdout


def _git_line(folder, *args):
    status, out = _git(folder, *args)
    line = out.strip().splitlines()[0].strip() if status == 0 and out.strip() else None
    return line or None


def _commit_rows(out):
    rows = []
    for line in out.splitlines():
        sha, _, rest = line.partition("\x1f")
        subject, _, when = rest.partition("\x1f")
        if sha:
            stamp = _activity(when)
            rows.append({"sha": sha[:12], "subject": _cap(subject, SUBJECT_CHARS)[0], "time": _iso(stamp)})
    return rows


_LOG_FORMAT = "--format=%H%x1f%s%x1f%cI"


def _status_counts(folder):
    status, out = _git(folder, "status", "--porcelain=v1", "-z", "--untracked-files=normal")
    if status != 0:
        return None, None
    dirty = untracked = 0
    entries = out.split("\0")
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if len(entry) < 3:
            continue
        code = entry[:2]
        if code == "??":
            untracked += 1
        elif code != "!!":
            dirty += 1
            if "R" in code or "C" in code:
                index += 1  # A rename or copy names its source in the next entry.
    return dirty, untracked


def _number(text):
    """A count git printed, or None: plain ASCII digits only (isdigit() accepts more than int() does)."""
    return int(text) if text and re.fullmatch(r"[0-9]+", text) else None


def _ahead_behind(folder, base):
    """(ahead, behind) of HEAD against base, or (None, None)."""
    line = _git_line(folder, "rev-list", "--left-right", "--count", f"{base}...HEAD", "--")
    try:
        behind, ahead = (int(part) for part in line.split())
    except (AttributeError, ValueError):
        return None, None
    return ahead, behind


def _default_ref(folder, branch):
    """The repository's default branch (origin/HEAD, main, master) when it is not the branch itself, or None."""
    candidates = []
    default = _git_line(folder, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    if default:
        candidates.append(default)
    candidates += ["main", "master"]
    for name in candidates:
        if name != branch and _git_line(folder, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}"):
            return name
    return None


def _base(folder, branch):
    """What the branch was cut from and what it is compared with: {ref, source, fork_point, ahead, behind,
    merged} or None.

    The fork point is git's own record of the branch's creation (its reflog says "branch: Created from X"),
    else the merge base with the default branch. ref is X when X is a branch; when X is a commit id or HEAD, as
    `spawn --worktree` creates them, ref is the default branch, so ahead counts the branch's own commits and
    not commits of the default branch merged into it. since_fork counts the commits since the fork point.
    merged: the branch has commits of its own and all of them are in ref (None when it has none, or no ref)."""
    fork = source = ref = None
    if branch:
        status, out = _git(folder, "reflog", "show", "--format=%H%x1f%gs", f"refs/heads/{branch}", "--")
        lines = [line for line in out.splitlines() if line.strip()] if status == 0 else []
        if lines:
            sha, _, subject = lines[-1].partition("\x1f")
            if subject.startswith("branch: Created from ") and \
                    _git(folder, "merge-base", "--is-ancestor", sha, "HEAD")[0] == 0:
                fork, source = sha, "branch_created"
                name = subject[len("branch: Created from "):].strip()
                if name.startswith("refs/heads/"):
                    name = name[len("refs/heads/"):]
                if name and name not in ("HEAD", branch) and not _SHA.fullmatch(name) and \
                        _git_line(folder, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}"):
                    ref = name
    if ref is None:
        ref = _default_ref(folder, branch)
    if fork is None:
        if ref is None:
            return None
        fork = _git_line(folder, "merge-base", ref, "HEAD")
        if not fork:
            return None
        source = "default_branch"
    count = _git_line(folder, "rev-list", "--count", f"{fork}..HEAD", "--")
    own = _number(count)
    ahead, behind = _ahead_behind(folder, ref) if ref else (own, None)
    # Merged only means something for a branch with commits of its own since its fork point.
    merged = None if not own or ahead is None or not ref else ahead == 0
    return {"ref": ref, "source": source, "fork_point": fork[:12], "since_fork": own, "ahead": ahead,
            "behind": behind, "merged": merged}


def git_facts(folder, since=None):
    """The git facts of a working folder: branch, head, dirty and untracked counts, last commit, commits since
    `since` or since the branch's fork point (capped), the base and the upstream with ahead/behind. Never raises;
    {"error": ...} when the folder is not a repository."""
    root = _git_line(folder, "rev-parse", "--show-toplevel")
    if not root:
        return {"error": "not a git repository" if os.path.isdir(folder) else "folder not found"}
    branch = _git_line(folder, "symbolic-ref", "--quiet", "--short", "HEAD")
    head = _git_line(folder, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    dirty, untracked = _status_counts(folder)
    facts = {"root": root, "branch": branch, "detached": branch is None and head is not None,
             "head": head[:12] if head else None, "dirty": dirty, "untracked": untracked, "last_commit": None,
             "base": None, "merged": None, "upstream": None, "commits_basis": None, "commits": [],
             "commits_total": 0}
    if not head:
        return facts
    status, out = _git(folder, "log", "-1", _LOG_FORMAT, "HEAD", "--")
    last = _commit_rows(out) if status == 0 else []
    facts["last_commit"] = last[0] if last else None
    facts["base"] = _base(folder, branch)
    facts["merged"] = facts["base"]["merged"] if facts["base"] else None
    upstream = _git_line(folder, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}") \
        if branch else None
    if upstream:
        ahead, behind = _ahead_behind(folder, upstream)
        facts["upstream"] = {"ref": upstream, "ahead": ahead, "behind": behind}
    if since is not None:
        basis, selection = "since", ["--since", _iso(since), "HEAD"]
    elif facts["base"]:
        basis, selection = "fork_point", [f"{facts['base']['fork_point']}..HEAD"]
    elif facts["upstream"]:
        basis, selection = "upstream", ["@{upstream}..HEAD"]
    else:
        return facts
    status, out = _git(folder, "log", f"-n{COMMITS_CAP}", _LOG_FORMAT, *selection, "--")
    count = _git_line(folder, "rev-list", "--count", *selection, "--")
    facts["commits_basis"] = basis
    facts["commits"] = _commit_rows(out) if status == 0 else []
    total = _number(count)
    facts["commits_total"] = total if total is not None else len(facts["commits"])
    return facts


def _commits_exist(root, shas):
    """{sha: True/False} for commit ids in the repository at root, one git call."""
    if not shas:
        return {}
    status, out = _git(root, "cat-file", "--batch-check", stdin="".join(f"{sha}^{{commit}}\n" for sha in shas))
    lines = out.splitlines() if status == 0 else []
    if len(lines) != len(shas):
        return {sha: None for sha in shas}
    return {sha: line.split()[1:2] == ["commit"] for sha, line in zip(shas, lines)}


# Evidence

def extract_evidence(text):
    """The file paths and commit ids a report names: [(path, weak) ...] and [sha ...], in order, without repeats,
    EXTRACT_CAP of each at most. weak marks a path that is evidence only when it exists (a bare file name, or a
    relative path without an extension such as room/alias). URLs and message IDs are not evidence."""
    cleaned = _UUID.sub(" ", _URL.sub(" ", text or ""))
    paths, kept, seen = [], [], set()
    for raw in _TOKEN_SPLIT.split(cleaned):
        token = raw.lstrip("(").rstrip(_TRAILING)
        token = _LINE_SUFFIX.sub("", token).rstrip(_TRAILING)
        if portable.WINDOWS and not token.startswith("\\\\"):
            # Windows paths: C:\x is absolute; a backslash elsewhere is read as a slash, which Windows takes too.
            if _DRIVE_PATH.match(token) and len(token) > 3:
                if token not in seen and len(paths) < EXTRACT_CAP:
                    seen.add(token)
                    paths.append((token, False))
                continue
            token = token.replace("\\", "/")
        if not token or ":" in token:
            kept.append(raw)
            continue
        if token.startswith(("/", "~/")) and len(token) > 1 and not token.startswith("//"):
            weak = False
        elif _RELATIVE.fullmatch(token):
            weak = not _FILE_NAME.fullmatch(token.rstrip("/").rsplit("/", 1)[-1])
        elif _FILE_NAME.fullmatch(token):
            weak = True  # A bare file name counts only when it is in the sender's folder or repository.
        else:
            kept.append(raw)
            continue
        if token not in seen and len(paths) < EXTRACT_CAP:
            seen.add(token)
            paths.append((token, weak))
    shas = []
    for match in _SHA.finditer(" ".join(kept)):
        sha = match.group(0)
        if re.search(r"\d", sha) and re.search(r"[a-f]", sha) and sha not in shas and len(shas) < EXTRACT_CAP:
            shas.append(sha)
    return paths, shas


def _evidence(text, folders, root):
    """evidence[] of a report text. folders are where a relative path is looked for (the sender's working
    folder and repository root); root is the sender's repository for commit ids."""
    paths, shas = extract_evidence(text)
    items = []
    for token, weak in paths:
        expanded = os.path.expanduser(token)
        if os.path.isabs(expanded):
            candidates = [expanded]
        else:
            candidates = [os.path.normpath(os.path.join(folder, expanded)) for folder in folders if folder]
        found = next((path for path in candidates if os.path.exists(path)), None)
        if weak and found is None:
            continue  # A word with a slash, such as room/alias, is evidence only when it names something here.
        resolved = found or (candidates[0] if candidates else None)
        item = {"kind": "path", "value": _cap(token, VALUE_CHARS)[0], "resolved": _cap(resolved, VALUE_CHARS)[0],
                "exists": found is not None if candidates else None}
        if len(token) > VALUE_CHARS or len(resolved or "") > VALUE_CHARS:
            item["value_truncated"] = True
        if not candidates:
            item["reason"] = "relative path and the sender's folder is unknown"
        items.append(item)
    known = _commits_exist(root, shas) if root else {sha: None for sha in shas}
    for sha in shas:
        item = {"kind": "commit", "value": sha, "exists": known.get(sha)}
        if not root:
            item["reason"] = "the sender's repository is unknown"
        items.append(item)
    return items


def _evidence_folders(entry, root, top):
    """Where a relative path in a member's report is looked for, in this order: the session's latest folder
    (project cwd: a member writes paths relative to where it is) and its repository's root, the session's start
    folder (project home) and its root, then the folder its git state is read from (cwd) and its root (root,
    already known). top(folder) is a folder's repository root or None. Each once; the first is where a path
    found nowhere is said to be."""
    project = entry.get("project") or {}
    folders = []
    for folder, known in ((project.get("cwd"), None), (project.get("home"), None), (entry.get("cwd"), root)):
        if not isinstance(folder, str) or not folder:
            continue
        for candidate in (folder, known or top(folder)):
            if isinstance(candidate, str) and candidate and candidate not in folders:
                folders.append(candidate)
    return folders


# Live look

def _workplace(service, member, project):
    """(folder, source) a member's git state is read from: the worktree spawn made for it, as its charter copy
    records it ("worktree"); else the folder its session works in as its harness records it, where it started and
    otherwise the latest folder its record shows ("session"); else the first scope of its registry card that is still a
    folder here ("card");
    (None, None) when none is a folder here. A folder a report names is never one of them."""
    record = charters.kept(service.config.db, member)
    tree = record.get("worktree") if isinstance(record, dict) else None
    candidates = [(tree.get("path") if isinstance(tree, dict) else None, "worktree")]
    candidates += [((project or {}).get(key), "session") for key in ("home", "cwd")]
    scopes = member.get("scopes")
    if isinstance(scopes, str):
        # A registry row keeps its scopes as JSON text.
        try:
            scopes = json.loads(scopes)
        except ValueError:
            scopes = None
    # The first scope on the card that is still a folder here, not only the first scope.
    candidates += [(scope, "card") for scope in (scopes if isinstance(scopes, list) else [])]
    for folder, source in candidates:
        if isinstance(folder, str) and os.path.isabs(folder) and os.path.isdir(folder):
            return folder, source
    return None, None


def _look(service, member, in_flight, reader, scan, live, opener):
    """One look at a member, as tree --live takes it, but read-only: a turn found over is reported, not closed.
    opener is the opening.Opening that finds the project; without git it runs no git."""
    native = Native(member["harness"], member["native_id"])
    adapter = service.adapters.get(member["harness"])
    look = {"state": "not_probed", "source": None, "last_active": None, "blocked": None, "project": None,
            "ended": [], "problem": None}
    located = []
    probe = {"state": "unknown"}
    at_rest = False
    if live:
        for host in service._hosts_for(native):
            try:
                where = host.locate(native, recorded=service._recorded(native, host.name))
            except Exception:  # noqa: BLE001 - a front-end is best effort.
                where = None
            if where:
                located.append((host, where))
        if adapter is not None and _can(adapter, member["native_id"], "probe"):
            try:
                probe = adapter.probe(member["native_id"])
            except Error as exc:
                probe = {"state": "unknown", "reason": exc.message}
            except Exception as exc:  # noqa: BLE001 - one member's probe never fails the pack.
                probe = {"state": "unknown", "reason": str(exc)}
        at_rest = probe.get("state") in ("live:idle", "live:loaded")
        if probe.get("state", "unknown") == "unknown":
            probe = _observed(adapter, member["native_id"], scan) or _host_state(located) or probe
        elif probe["state"] == "offline":
            probe = _host_state(located) or probe
        look["state"] = probe.get("state", "unknown")
        look["source"] = probe.get("source") or member["harness"]
        if look["state"] == "unknown" and probe.get("reason"):
            look["problem"] = _cap(str(probe["reason"]), NOTE_CHARS)[0]
    try:
        meta = service._metadata(member, reader)
    except Exception:  # noqa: BLE001 - a session record that cannot be read leaves the activity unknown.
        meta = {}
    look["last_active"] = _activity(meta.get("last_active"))
    try:
        look["project"], _ = opening.describe(service, member, meta, [(host.name, where) for host, where in located],
                                              opener)
    except Exception:  # noqa: BLE001 - a folder that cannot be told leaves the project unknown.
        look["project"] = None
    if live:
        turns = {}
        try:
            look["ended"] = list(service._ended_turns(member, at_rest, in_flight, turns))
        except Exception:  # noqa: BLE001 - a turn that cannot be looked up is not over.
            look["ended"] = []
        remaining = [item for item in in_flight if item["dispatch_id"] not in look["ended"]]
        try:
            blocked = service._blocked_at(member, probe, remaining, turns)
        except Exception:  # noqa: BLE001
            blocked = None
        if blocked:
            look["blocked"] = {**blocked, "evidence": _cap(str(blocked["evidence"]), NOTE_CHARS)[0]
                               if blocked.get("evidence") is not None else None}
    return look


# Selection

def _ref(member):
    return f"{member['group_name']}/{member['alias']}"


def _select(service, target):
    """(label, kind, members in tree order with "depth") of a member's subtree or a room and its descendants."""
    db = service.store.db
    active = [dict(row) for row in db.execute(ACTIVE_MEMBER + " ORDER BY g.name, m.alias", (service.config.host,))]
    by_id = {member["id"]: member for member in active}
    children = {}
    for member in active:
        children.setdefault(member.get("spawned_by"), []).append(member)
    if not isinstance(target, str) or not target.strip():
        raise Error("invalid_target", "digest needs a member reference or @room.")
    target = target.strip()
    if target.startswith("@"):
        group = service.store.group(identity.slug(target[1:]))
        label, kind = f"@{group['name']}", "room"
        seeds = [member for member in active if member["group_id"] == group["id"]]
    else:
        root = service._resolve(target)
        if root.get("id") is None or root["id"] not in by_id:
            raise Error("member_not_found", "Target is unregistered.")
        label, kind = _ref(root), "member"
        seeds = [by_id[root["id"]]]
    chosen, pending = {}, list(seeds)
    while pending:
        member = pending.pop()
        if member["id"] in chosen:
            continue
        chosen[member["id"]] = member
        pending.extend(children.get(member["id"], []))
    roots = [member for member in chosen.values() if member.get("spawned_by") not in chosen]
    ordered, visited = [], set()

    def walk(member, depth):
        stack = [(member, depth)]
        while stack:
            current, level = stack.pop()
            if current["id"] in visited:
                continue
            visited.add(current["id"])
            ordered.append({**current, "depth": level})
            below = sorted((child for child in children.get(current["id"], []) if child["id"] in chosen), key=_ref)
            stack.extend((child, level + 1) for child in reversed(below))

    for member in sorted(roots, key=_ref):
        walk(member, 0)
    for member in sorted(chosen.values(), key=_ref):
        if member["id"] not in visited:  # Only a loop in the parent links leaves a member unvisited.
            walk(member, 0)
    return label, kind, ordered, by_id


def _parent_ref(service, member, by_id):
    """(parent's ref or None, whether that parent has left)."""
    parent = member.get("spawned_by")
    if parent is None:
        return None, False
    if parent in by_id:
        return _ref(by_id[parent]), False
    row = service.store.db.execute(
        "SELECT m.alias, g.name FROM members m JOIN groups g ON g.id=m.group_id WHERE m.id=? AND m.host=?",
        (parent, service.config.host)).fetchone()
    return (f"{row['name']}/{row['alias']}", True) if row else (None, True)


# Ledger

def _sender_key(row, member_natives):
    if row["from_harness"] and row["from_native_id"]:
        return row["from_harness"], row["from_native_id"]
    return member_natives.get(row["from_member_id"])


def _work_state(row, answers, ended):
    """(state, (answering row or None, how) or None, the first reply or None) of one task or question.

    As report routes, and with the arrival test they share (service.arrived): a task is closed only by a report
    bound to it (reply_to) that arrived, the latest of several; a reply that arrived is shown but leaves it
    open. A question is closed by a reply or such a report. A report bound to other work closes nothing else.
    A letter that did not arrive is failed when its delivery failed, else unconfirmed, unless an answer to it
    arrived, which shows it did."""
    target = (row["target_harness"], row["target_native_id"])
    own = [answer for answer in answers.get(row["dispatch_id"], ())
           if answer["kind"] != "settled" and answer["_sender"] == target and answer["_arrived"]]
    reply = next((answer for answer in own if answer["kind"] == "reply"), None)
    reports = [answer for answer in own if answer["kind"] in ("done", "failed")]
    if not row["_arrived"] and not own:
        return ("failed" if row["delivery_status"] == "failed" else "unconfirmed"), None, None
    if reports:
        return reports[-1]["kind"], (reports[-1], "reply_to"), reply
    if row["kind"] == "question" and reply is not None:
        return "answered", (reply, "reply_to"), reply
    notices = [answer for answer in answers.get(row["dispatch_id"], ()) if answer["kind"] == "settled"
               and not (answer["idempotency_key"] or "").startswith("blocked-")]
    if notices:
        return "settled", (notices[0], "settled_notice"), reply
    if row["closed_at"]:
        return "settled", (None, "closed"), reply
    if row["dispatch_id"] in ended:
        return "settled", (None, "turn_ended"), reply
    if row["read_at"]:
        return "read", None, reply
    if row["form"] == "inline":
        return "queued", None, reply
    return "delivered", None, reply


def is_open(kind, state, owed=True):
    """Whether work in this state is still owed: not yet answered, and for a task, not yet reported on even
    when the turn that carried it is over. owed: someone can receive the answer (a sender, or the parent for a
    spawn's own first task), as report routes."""
    return owed and (state in OPEN or (kind == "task" and state == "settled"))


# The pack

def build(service, target, *, since=None, git=True, live=True, stale_after=None, subagents=True, now=None):
    """The evidence pack of target (a member: its whole subtree, across rooms; @room: the room's members and
    their descendants). Read-only and without model calls; see the module notes for the states."""
    now = _utc(now) if now else datetime.now(timezone.utc)
    since_at = parse_since(since, now)
    stale = STALE_AFTER if stale_after is None else parse_duration(stale_after, "--stale-after")
    warnings = []

    def warn(code, message):
        warnings.append({"code": code, "message": message})

    host = service.config.host
    with service.store.snapshot():
        version = service.store.version
        db = service.store.db
        label, kind, members, by_id = _select(service, target)
        member_natives = {member["id"]: (member["harness"], member["native_id"]) for member in members}
        natives = {(member["harness"], member["native_id"]): member for member in members}
        cards, parented = {}, set()
        for member in members:
            native = (member["harness"], member["native_id"])
            parent, parent_left = _parent_ref(service, member, by_id)
            if parent is not None:
                parented.add(native)
            total = db.execute("SELECT COUNT(*) FROM checkins WHERE member_id=?" +
                               (" AND created_at>=?" if since_at else ""),
                               (member["id"], _ledger_time(since_at)) if since_at else (member["id"],)).fetchone()[0]
            history = [{"note": _cap(row["status_note"], NOTE_CHARS)[0],
                        "handoff": _cap(row["handoff_note"], NOTE_CHARS)[0], "at": _iso(_activity(row["created_at"]))}
                       for row in db.execute(
                           "SELECT status_note, handoff_note, created_at FROM checkins WHERE member_id=?" +
                           (" AND created_at>=?" if since_at else "") + " ORDER BY id DESC LIMIT ?",
                           ((member["id"], _ledger_time(since_at)) if since_at else (member["id"],)) + (CHECKINS_CAP,))]
            sent = db.execute("SELECT MAX(created_at) FROM dispatches WHERE host=? AND from_harness=? "
                              "AND from_native_id=?", (host, *native)).fetchone()[0] if version >= 3 else None
            last_checkin = _activity(member.get("checked_at"))
            cards[member["id"]] = {
                "parent": parent, "parent_left": parent_left,
                "unread": service._unread(*native), "shown": service._shown(Native(*native)),
                "in_flight": service._work(member)["in_flight"],
                "checkin": {"note": _cap(member.get("status_note"), NOTE_CHARS)[0],
                            "handoff": _cap(member.get("handoff_note"), NOTE_CHARS)[0], "at": _iso(last_checkin),
                            "history": history, "history_total": total},
                "last_sent": _activity(sent), "last_checkin": last_checkin}
        work_rows, answers, report_rows = [], {}, []
        if version >= 3:
            for row in db.execute("SELECT rowid, * FROM dispatches WHERE host=? AND kind IN ('task','question') "
                                  "ORDER BY rowid", (host,)):
                row = dict(row)
                row["_sender"] = _sender_key(row, member_natives)
                row["_arrived"] = arrived(row)
                row.setdefault("closed_at", None)
                if (row["target_harness"], row["target_native_id"]) in natives or row["_sender"] in natives:
                    work_rows.append(row)
            for row in db.execute("SELECT rowid, * FROM dispatches WHERE host=? AND kind IN "
                                  "('reply','done','failed','settled') ORDER BY rowid", (host,)):
                row = dict(row)
                row["_sender"] = _sender_key(row, member_natives)
                row["_arrived"] = arrived(row)
                if row["reply_to"]:
                    answers.setdefault(row["reply_to"], []).append(row)
                if row["kind"] in ("done", "failed") and row["_sender"] is not None:
                    if row["_sender"] in natives and (since_at is None or
                                                      row["created_at"] >= _ledger_time(since_at)):
                        report_rows.append(row)
            labels = {}

            def label_of(row, sender):
                key = (row["dispatch_id"], sender)
                if key not in labels:
                    labels[key] = (service._sender_label(row) or "terminal") if sender else \
                        service._addressee_label(row)
                return labels[key]
        else:
            warn("old_registry", f"The registry is at schema version {version}; it records no mailbox, so work "
                                 "and reports are empty.")

            def label_of(row, sender):
                return None
    # Live looks, records and git, outside the registry snapshot: one look per member.
    reader = service._reader()
    # Without git, the project is found without running git (its branch and repo are then unknown).
    opener = service.opening() if git else opening.Opening(git=lambda argv, timeout: (None, ""))
    scan = {}
    git_cache = {}
    looks = {}
    for member in members:
        looks[member["id"]] = _look(service, member, cards[member["id"]]["in_flight"], reader, scan, live, opener)
    ended = {dispatch_id for look in looks.values() for dispatch_id in look["ended"]}

    # Work.
    work, open_by_target = [], {}
    for row in work_rows:
        state, answer, reply = _work_state(row, answers, ended)
        # Owed to someone: its sender, or for a spawn's own first task without one, the parent, as report routes.
        owed = is_open(row["kind"], state, row["_sender"] is not None or (
            _spawn_task(row) and (row["target_harness"], row["target_native_id"]) in parented))
        created = _activity(row["created_at"])
        if since_at is not None and created is not None and created < since_at and not owed:
            continue  # Outside the window and closed; open work is always listed.
        answer_row, via = answer if answer else (None, None)
        item = {"id": row["dispatch_id"], "from": label_of(row, True), "to": label_of(row, False),
                "kind": row["kind"], "form": row["form"], "created": _iso(created), "age_seconds": _age(created, now),
                "state": state, "delivery": row["delivery_status"], "arrived": row["_arrived"],
                "answer_id": answer_row["dispatch_id"] if answer_row else None, "answered_via": via,
                "answered_at": _iso(_activity(answer_row["created_at"])) if answer_row else None,
                "answer_kind": answer_row["kind"] if answer_row else None, "open": owed,
                "replied": reply is not None, "reply_id": reply["dispatch_id"] if reply else None,
                "first_line": _first_line(row["body"]), "body_length": len(row["body"] or "")}
        if _spawn_task(row):
            item["first_task"] = True
        if row["delivery_status"] == "failed":
            # Stored mail whose notice failed has arrived all the same; check reads it.
            what = "notice failed" if row["_arrived"] else "delivery failed"
            item["reason"] = f"{what}: {_first_line(row['error'])}" if row.get("error") else what
        if any((answer["idempotency_key"] or "").startswith("blocked-")
               for answer in answers.get(row["dispatch_id"], ()) if answer["kind"] == "settled"):
            item["blocked_notice"] = True
        if row["form"] in ("remote", "outbox") or row.get("from_host"):
            item["other_machine"] = True
        item["_row"] = row
        work.append(item)
        if owed:
            open_by_target.setdefault((row["target_harness"], row["target_native_id"]), []).append(item)
    if any(item.get("other_machine") for item in work):
        warn("other_machines", "Some work went to or came from another machine; its sessions are not described "
                               "here. Run `session-dns on MACHINE -- digest ...` there.")

    # Members.
    rows_out, gaps = [], {"time": [], "git": [], "cwd": []}
    member_out = {}
    for member in members:
        card, look = cards[member["id"]], looks[member["id"]]
        native = (member["harness"], member["native_id"])
        state = look["state"]
        activity = [(look["last_active"], "transcript"), (card["last_sent"], "mail"),
                    (card["last_checkin"], "checkin")]
        known = [(stamp, source) for stamp, source in activity if stamp is not None]
        last_at, last_source = max(known, key=lambda pair: pair[0]) if known else (None, None)
        if state in _REST + ("live:blocked",) and last_at is not None:
            # A session at rest or waiting at an approval has been so since the last thing it did.
            state_since, state_basis = last_at, "last_activity"
        else:
            state_since, state_basis = None, None
            if live:
                gaps["time"].append(_ref(member))
        project = look["project"]
        cwd, cwd_source = _workplace(service, member, project)
        facts = None
        if git:
            if cwd:
                if cwd not in git_cache:
                    git_cache[cwd] = git_facts(cwd, since_at)
                facts = git_cache[cwd]
                if facts.get("error"):
                    gaps["git"].append(_ref(member))
            else:
                gaps["cwd"].append(_ref(member))
        found = None
        if subagents:
            found = subagent_records.subagents(member["harness"], member["native_id"])
        sub = None
        if found is not None:
            listed = found.get("subagents") or []
            # running covers every subagent the harness records were scanned for, not only the listed ones.
            sub = {"total": found.get("subagents_total", len(listed)), "listed": len(listed),
                   "running": found.get("subagents_running",
                                        sum(1 for row in listed if row.get("state") == "running")),
                   "unknown": sum(1 for row in listed if row.get("state") == "unknown")}
        opened = open_by_target.get(native, [])
        entry = {"ref": _ref(member), "native": _target(member), "role": member.get("role") or None,
                 "model": member.get("model") or None, "harness": member["harness"], "room": member["group_name"],
                 "parent": card["parent"], "depth": member["depth"],
                 "state": state, "state_source": look["source"], "state_since": _iso(state_since),
                 "state_seconds": _age(state_since, now), "state_since_basis": state_basis,
                 "blocked": look["blocked"],
                 "last_activity": {"at": _iso(last_at), "source": last_source, "seconds": _age(last_at, now)},
                 "last_transcript_activity": _iso(look["last_active"]),
                 "unread": card["unread"], "open_work": len(opened), "shown": card["shown"],
                 "cwd": cwd, "cwd_source": cwd_source, "project": project, "subagents": sub,
                 "checkin": card["checkin"], "git": facts}
        if card["parent_left"]:
            entry["parent_left"] = True
        if look["problem"]:
            entry["state_problem"] = look["problem"]
        rows_out.append(entry)
        member_out[native] = entry
    if gaps["time"]:
        warn("time_in_state", "Time in state is derived only for members at rest or blocked, from their last "
                              "recorded activity; the start of a running turn is not recorded. Without it: "
                              + ", ".join(gaps["time"][:20]) + ".")
    if gaps["cwd"]:
        warn("no_folder", "No working folder is known, so there are no git facts and relative paths in reports "
                          "cannot be checked, for: " + ", ".join(gaps["cwd"][:20]) + ".")
    if gaps["git"]:
        warn("no_repository", "The working folder is not a git repository (or git failed) for: "
                              + ", ".join(gaps["git"][:20]) + ".")
    if not live:
        warn("not_probed", "Live state was not probed (--no-live): states are not_probed and stalled[] relies on "
                           "recorded activity only.")

    # Reports.
    reports = []
    tops = {}

    def top(folder):
        """The repository root of a folder, once per folder; what the git state found when it read the folder."""
        if not git:
            return None
        if folder not in tops:
            facts = git_cache.get(folder)
            if facts is not None:
                tops[folder] = facts.get("root") if not facts.get("error") else None
            else:
                tops[folder] = _git_line(folder, "rev-parse", "--show-toplevel") if os.path.isdir(folder) else None
        return tops[folder]

    for row in reversed(report_rows):
        entry = member_out.get(row["_sender"]) or {}
        summary, handoff = _split_handoff(row["body"])
        facts = entry.get("git") or {}
        root = facts.get("root") if not facts.get("error") else None
        evidence = _evidence(summary, _evidence_folders(entry, root, top), root)
        # Evidence found here comes first, so the rows kept under the cap hold it and every count below, which
        # is over the rows kept, agrees with the whole report.
        evidence.sort(key=lambda item: not item["exists"])
        listed = evidence[:EVIDENCE_CAP]
        found = [item for item in listed if item["exists"]]
        text, cut = _cap(summary, REPORT_CHARS)
        created = _activity(row["created_at"])
        report = {"id": row["dispatch_id"], "from": label_of(row, True), "to": label_of(row, False),
                  "at": _iso(created), "age_seconds": _age(created, now), "outcome": row["kind"],
                  "reply_to": row["reply_to"], "delivery": row["delivery_status"], "text": text,
                  "handoff": _cap(handoff, NOTE_CHARS)[0], "evidence": listed, "evidence_found": len(found),
                  "no_evidence": not listed, "unverified": bool(listed) and not found}
        if cut:
            report["text_truncated"] = True
        if len(evidence) > EVIDENCE_CAP:
            report["evidence_truncated"] = len(evidence) - EVIDENCE_CAP
        reports.append(report)

    # Waiting: open work and tasks whose turn ended without a word, then members waiting at an approval.
    waiting = []
    for item in work:
        if item["open"]:
            waiting.append({"waiter": item["from"], "on": item["to"], "kind": item["kind"], "id": item["id"],
                            "state": item["state"], "since": item["created"], "age_seconds": item["age_seconds"],
                            "first_line": item["first_line"], "_order": item["_row"]["rowid"]})
    for entry in rows_out:
        if entry["blocked"]:
            waiting.append({"waiter": entry["ref"], "on": "input", "kind": entry["blocked"]["reason_code"],
                            "id": None, "state": entry["state"], "since": entry["state_since"],
                            "age_seconds": entry["state_seconds"], "first_line": _first_line(
                                entry["blocked"].get("evidence")), "_order": 0})
    # Oldest first; ages tie within a second, so the ledger's order decides between letters.
    waiting.sort(key=lambda w: (w["state"] == "settled", -(w["age_seconds"] or 0), w["_order"]))
    for entry in waiting:
        del entry["_order"]

    # Stalled: open work, and blocked at an approval or question, or quiet since the work arrived for longer
    # than stale. A blocked member is stalled because it is blocked, whatever its quiet time.
    stalled = []
    for member in members:
        native = (member["harness"], member["native_id"])
        entry, opened = member_out[native], open_by_target.get(native, [])
        if not opened or entry["state"] == "live:running":
            continue
        oldest = max(opened, key=lambda item: item["age_seconds"] or 0)
        came = _activity(oldest["created"])
        last = _activity(entry["last_activity"]["at"])
        quiet_from = max(stamp for stamp in (came, last) if stamp) if (came or last) else None
        quiet = _age(quiet_from, now)
        blocked = entry["blocked"]
        if not blocked and (quiet is None or quiet <= stale):
            continue
        where = f"{len(opened)} open, oldest {oldest['kind']} {_ago(oldest['age_seconds'])} from {oldest['from']}"
        if blocked:
            reason = f"blocked ({blocked['reason_code']}): {_first_line(blocked.get('evidence'), 120)}; {where}"
        elif last is None:
            reason = f"no recorded activity; {where}"
        else:
            reason = f"{entry['state']}, no activity for {_ago(quiet)} since its work arrived; {where}"
        stalled.append({"ref": entry["ref"], "why": "blocked" if blocked else "quiet", "state": entry["state"],
                        "quiet_seconds": quiet,
                        "last_activity": entry["last_activity"]["at"], "open": len(opened),
                        "oldest_open": {"id": oldest["id"], "kind": oldest["kind"], "from": oldest["from"],
                                        "age_seconds": oldest["age_seconds"]}, "reason": reason})
    stalled.sort(key=lambda s: (s["why"] != "blocked", -(s["quiet_seconds"] or 0), s["ref"]))

    # Counts over everything selected, before the caps.
    by_state = {}
    for entry in rows_out:
        by_state[entry["state"]] = by_state.get(entry["state"], 0) + 1
    work_counts = {}
    for item in work:
        bucket = work_counts.setdefault(item["kind"], {"total": 0, "open": 0, "replied": 0,
                                                       **{state: 0 for state in STATES}})
        bucket["total"] += 1
        bucket[item["state"]] += 1
        bucket["open"] += item["open"]
        bucket["replied"] += item["open"] and item["replied"]
    tasks = work_counts.get("task", {})
    counts = {
        "members": len(rows_out), "members_by_state": dict(sorted(by_state.items())),
        "tasks": {"open": tasks.get("open", 0), "replied": tasks.get("replied", 0),
                  "done": tasks.get("done", 0), "failed": tasks.get("failed", 0),
                  "answered": tasks.get("answered", 0), "settled": tasks.get("settled", 0),
                  "total": tasks.get("total", 0)},
        "work": work_counts,
        "reports": {"total": len(reports), "done": sum(r["outcome"] == "done" for r in reports),
                    "failed": sum(r["outcome"] == "failed" for r in reports),
                    "with_evidence": sum(not r["no_evidence"] and not r["unverified"] for r in reports),
                    "no_evidence": sum(r["no_evidence"] for r in reports),
                    "unverified": sum(r["unverified"] for r in reports)},
        "unread": sum(entry["unread"] for entry in rows_out),
        "waiting": len(waiting), "stalled": len(stalled)}

    # Caps: open work is kept before closed work, newest first in each.
    truncated = {}
    work.sort(key=lambda item: item["_row"]["rowid"], reverse=True)
    kept_open = [item for item in work if item["open"]][:WORK_CAP]
    kept = kept_open + [item for item in work if not item["open"]][:WORK_CAP - len(kept_open)]
    kept_ids = {item["id"] for item in kept}
    if len(work) > len(kept):
        truncated["work"] = len(work) - len(kept)
    work = [item for item in work if item["id"] in kept_ids]
    for item in work:
        item.pop("_row", None)
    for name, values, cap in (("reports", reports, REPORTS_CAP), ("waiting", waiting, WAITING_CAP),
                              ("stalled", stalled, STALLED_CAP), ("members", rows_out, MEMBERS_CAP)):
        if len(values) > cap:
            truncated[name] = len(values) - cap
            del values[cap:]
    if truncated:
        warn("truncated", "Lists were capped: " + ", ".join(f"{name} lost {n}" for name, n in truncated.items())
             + ". Narrow the target or use --since.")
    return {"schema_version": SCHEMA, "generated_at": _iso(now), "host": host, "target": label,
            "target_kind": kind, "since": _iso(since_at), "stale_after_seconds": int(stale),
            "options": {"git": bool(git), "live": bool(live), "subagents": bool(subagents)},
            "warnings": warnings, "counts": counts, "waiting": waiting, "stalled": stalled, "reports": reports,
            "members": rows_out, "work": work, "truncated": truncated, "team": _team(service, label, kind, members),
            # The room's registry id: an audit's pack names the room it was made for, even after a room of the
            # same name replaced it.
            "room_id": _room_id(service, label[1:]) if kind == "room" else None}


def _team(service, label, kind, members):
    """The room's team file as audit uses it (contract, reports, previous report, secretary), with the files staff
    names to the principal and the room's audits, or None. A member target uses its own room's."""
    room = label[1:] if kind == "room" else (members[0]["group_name"] if members else None)
    return team_view(service, room) if room else None


AUDITS_CAP = 10
FILE_CHARS = 40000
# A team file read whole (an audit report, for its verdict) larger than this is not a report: it is not read.
WHOLE_BYTES = 4 * 1024 * 1024
# A digest.json larger than this is not an audit's pack.
PACK_BYTES = 16 * 1024 * 1024
# The team files --file prints: what staff tells the principal (contract, board, decision log) and the newest
# audit report. The handoffs folder staff also names is a folder, shown in the team object but not printed.
FILE_KINDS = ("contract", "board", "log", "report")
# A secretary's count, in any decimal digits (\d is Unicode Nd, which int() reads; "²" is neither).
_VERIFIED = re.compile(r"(?i)verified\s+(\d+)\s+of\s+(\d+)")
# The name audit gives a round's folder: its time (UTC), numbered from 2 when rounds share a second.
_AUDIT_NAME = re.compile(r"[0-9]{8}T[0-9]{6}Z(?:-[2-9]|-[1-9][0-9]+)?")


def _room_id(service, room):
    try:
        return service.store.group(room)["id"]
    except Error:
        return None


def _scopes(service, room):
    try:
        return list(service.store.group(room).get("scopes") or [])
    except Error:
        return []


def team_view(service, room, audits=True):
    """team_summary plus board, log and handoffs (the paths staff tells the principal, from staffing.team_files),
    the kinds --file prints, and this room's audits, newest first. previous_report is the newest of this room's
    audits that has a report. audits=False leaves the audits out and opens no report."""
    from .staffing import read_team, team_files, team_summary
    summary = team_summary(service.config, room)
    if summary is None:
        return None
    scopes = _scopes(service, room)
    files = team_files(scopes[0] if scopes else None, (summary["contract"] or {}).get("path"), summary["reports"],
                       read_team(service.config, room))
    allowed = _allowed_roots(scopes, summary["reports"])

    def where(path, folder=False):
        if not path:
            return None
        if folder:
            return {"path": path, "exists": os.path.isdir(path)}
        return {"path": path, "exists": _checked(path, allowed) is not None}

    if summary["contract"]:
        summary["contract"] = where(summary["contract"]["path"])
    summary["board"] = where(files.get("board"))
    summary["log"] = where(files.get("decisions"))
    summary["handoffs"] = where(files.get("handoffs"), folder=True)
    summary["files"] = list(FILE_KINDS)
    rounds = owned_audits(service, room, summary["reports"])
    summary["previous_report"] = latest_report(service, room, summary["reports"], rounds)
    if audits:
        summary["audits"] = _audits(service, room, rounds[:AUDITS_CAP], allowed)
    return summary


def _allowed_roots(scopes, reports):
    """The real folders team files may be read from: the room's scopes and the team's reports folder."""
    roots = []
    for root in list(scopes) + ([reports] if reports else []):
        try:
            roots.append(os.path.realpath(os.path.expanduser(root)))
        except (OSError, ValueError, TypeError):
            continue
    return roots


def _checked(path, allowed):
    """The real path of a regular file inside an allowed folder, after resolving links, or None."""
    try:
        real = os.path.realpath(os.path.expanduser(path))
        if not stat.S_ISREG(os.stat(real).st_mode):
            return None
    except (OSError, ValueError, TypeError):
        return None
    return real if any(real == root or real.startswith(root.rstrip(os.sep) + os.sep) for root in allowed) else None


def _read_checked(real, limit):
    """(text up to limit characters, truncated, modified) of a checked file, opened without following a link
    that replaced it since the check; None when that is no longer a regular file. limit None reads the whole
    file, and one over WHOLE_BYTES not at all: (None, True, modified), never a part of it."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        handle = os.open(real, flags)
    except OSError:
        return None
    # newline="": the file's own line endings, untranslated.
    with os.fdopen(handle, encoding="utf-8", errors="replace", newline="") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            return None
        if limit is None:
            if info.st_size > WHOLE_BYTES:
                return None, True, info.st_mtime
            # Characters are never more than bytes: more than WHOLE_BYTES of them is a file that grew past it.
            text = stream.read(WHOLE_BYTES + 1)
            return (None, True, info.st_mtime) if len(text) > WHOLE_BYTES else (text, False, info.st_mtime)
        text = stream.read(limit + 1)
    return text[:limit], len(text) > limit, info.st_mtime


def owned_audits(service, room, reports):
    """This room's audit rounds under the reports folder, newest first: [(folder name, report path)]. A folder
    counts only when it is a real folder (not a link) named as audit names its rounds, and the digest.json audit
    wrote there names this room, and this room's registry id when the pack records one. audit picks its
    previous report from these too."""
    from .staffing import REPORT, _round
    if not reports:
        return []
    try:
        base = os.path.realpath(os.path.expanduser(reports))
        entries = list(os.scandir(base))
    except (OSError, ValueError, TypeError):
        return []
    room_id = _room_id(service, room)
    rounds = []
    for entry in entries:
        if not _AUDIT_NAME.fullmatch(entry.name) or not entry.is_dir(follow_symlinks=False):
            continue
        pack = os.path.join(base, entry.name, "digest.json")
        real = _checked(pack, [base])
        if real is None or os.path.getsize(real) > PACK_BYTES:
            continue
        read = _read_checked(real, PACK_BYTES)
        try:
            made = json.loads(read[0]) if read else None
        except ValueError:
            made = None
        if not isinstance(made, dict) or made.get("target") != f"@{room}":
            continue
        if made.get("room_id") is not None and made.get("room_id") != room_id:
            continue
        rounds.append(entry.name)
    rounds.sort(key=lambda name: _round(Path(name)), reverse=True)
    # Paths as the team file records them (and as audit told the secretary), checked by their real place.
    recorded = os.path.expanduser(reports)
    return [(name, os.path.join(recorded, name, REPORT)) for name in rounds]


def team_roots(service, room, reports):
    """The real folders a room's team files may be read from: the room's scopes and the reports folder."""
    return _allowed_roots(_scopes(service, room), reports)


def latest_report(service, room, reports, rounds=None):
    """The previous report, for digest's team view and for audit alike: the newest of this room's own audits
    (owned_audits, or rounds when already listed) whose report is a regular file inside team_roots."""
    allowed = team_roots(service, room, reports)
    rounds = owned_audits(service, room, reports) if rounds is None else rounds
    return next((path for _, path in rounds if _checked(path, allowed)), None)


def read_team_file(path, allowed, limit=FILE_CHARS):
    """One team file, read as digest --file and audit --wait read it: {exists, text, truncated, modified}, plus
    refused "outside_team" when the path exists but, links resolved, is not a regular file inside allowed. The
    text keeps the file's own line endings and is cut at limit characters, the most digest --file prints.
    limit None reads the whole file, for a caller that needs all of it (audit's verdict); a file over
    WHOLE_BYTES is then refused "too_large" and not read."""
    result = {"exists": False, "text": "", "truncated": False, "modified": None}
    real = _checked(path, allowed) if path else None
    if real is None:
        if path and os.path.lexists(os.path.expanduser(path)):
            result["refused"] = "outside_team"
        return result
    read = _read_checked(real, limit)
    if read is None:
        result["refused"] = "outside_team"
        return result
    text, cut, modified = read
    result.update(exists=True, text=text or "", truncated=cut,
                  modified=_iso(datetime.fromtimestamp(modified, timezone.utc)))
    if text is None:
        result["refused"] = "too_large"
    return result


def _audits(service, room, rounds, allowed):
    """The audits of the team view. Each verdict is taken from the whole report, as audit --wait takes it."""
    from .audit import verdict_text
    lines = _verified_lines(service, room)
    audits = []
    for name, path in rounds:
        real = _checked(path, allowed)
        read = _read_checked(real, None) if real else None
        audit = {"at": name, "path": path, "exists": real is not None,
                 "verdict": verdict_text(read[0]) if read and read[0] is not None else None,
                 "verified": lines.get(os.path.normpath(path))}
        if read and read[0] is None:
            audit["unreadable"] = "too_large"
        audits.append(audit)
    return audits


def _report_path(part):
    """Whether a part of a secretary's line names the report: an absolute path or one under ~ (on Windows also
    C:\\… or C:/…)."""
    return part.startswith(("/", "~")) or (portable.WINDOWS and bool(_DRIVE_PATH.match(part)))


def _verified_lines(service, room):
    """{report path: {"done", "total"}} from `report --done '<verdict> | verified X of N | <path>'` lines in the
    ledger, the latest for each path, sent by a member that was this room's secretary when it sent the line: the
    member row a report records (from_member_id) never changes its room or role; joining elsewhere makes a new
    row."""
    if service.store.version < 3:
        return {}
    rows = service.store.db.execute(
        "SELECT d.body FROM dispatches d JOIN members m ON m.id=d.from_member_id AND m.host=d.host "
        "JOIN groups g ON g.id=m.group_id WHERE d.host=? AND d.kind='done' AND g.id=? AND m.role='secretary' "
        "ORDER BY d.rowid", (service.config.host, _room_id(service, room))).fetchall()
    found = {}
    for row in rows:
        summary, _ = _split_handoff(row["body"])
        parts = [part.strip() for part in (summary or "").split("|")]
        counted = next((_VERIFIED.fullmatch(part) for part in parts if _VERIFIED.fullmatch(part)), None)
        for part in parts:
            if _report_path(part):
                path = os.path.normpath(os.path.expanduser(part))
                found[path] = {"done": int(counted.group(1)), "total": int(counted.group(2))} if counted else None
    return found


def team_file(service, target, kind, at=None):
    """One team file of a room (or of a member's room): {kind, path, exists, at, modified, text, truncated}.
    Only paths recorded for the team are read; kind never takes a path. A path that, after resolving links, is
    not a regular file inside the room's scopes or the team's reports folder is not opened: exists false,
    refused "outside_team"."""
    if kind not in FILE_KINDS:
        raise Error("invalid_argument", f"Unknown team file {kind!r}: one of {', '.join(FILE_KINDS)}.")
    if at is not None and kind != "report":
        raise Error("invalid_argument", "--at picks an audit report: use it with --file report.")
    with service.store.snapshot():
        if not isinstance(target, str) or not target.strip():
            raise Error("invalid_target", "digest needs a member reference or @room.")
        target = target.strip()
        if target.startswith("@"):
            room = service.store.group(identity.slug(target[1:]))["name"]
        else:
            member = service._resolve(target)
            if member.get("id") is None:
                raise Error("member_not_found", "Target is unregistered.")
            room = member["group_name"]
        team = team_view(service, room, audits=False)
        if team is None:
            raise Error("no_team", f"Room {room} has no team file: it was never staffed with session-dns staff.",
                        room=room)
        stamp = path = None
        if kind == "report":
            rounds = owned_audits(service, room, team["reports"])
            if at is None:
                stamp, path = rounds[0] if rounds else (None, None)
            else:
                stamp, path = next(((name, found) for name, found in rounds if name == at), (None, None))
                if stamp is None:
                    raise Error("invalid_argument", f"Room {room} has no audit {at!r}.", room=room)
        else:
            path = (team.get(kind) or {}).get("path")
    read = read_team_file(path, team_roots(service, room, team["reports"]))
    return {"kind": kind, "path": path, "exists": read["exists"], "at": stamp, "modified": read["modified"],
            "text": read["text"], "truncated": read["truncated"],
            **({"refused": read["refused"]} if "refused" in read else {})}


# Text

_SECTION_LINES = 8


def _clip(text, width):
    text = " ".join(str(text or "").split())
    return text if len(text) <= width else text[:width - 1] + "…"


def _short(dispatch_id):
    return (dispatch_id or "")[:8]


def _commit_text(value):
    """A commit id as people read it (7 characters); anything else as it is."""
    return value[:7] if isinstance(value, str) and _SHA.fullmatch(value) else value


def _evidence_count(report):
    """How many evidence rows a report lists, and how many more the cap left out (the JSON's own counts)."""
    cut = report.get("evidence_truncated")
    return f"{len(report['evidence'])}" + (f" (+{cut} not listed)" if cut else "")


def _git_text(facts):
    if not facts:
        return "-"
    if facts.get("error"):
        return f"git: {facts['error']}"
    parts = [f"{_clip(facts.get('branch') or 'detached', 40)}@{_commit_text(facts.get('head') or 'none')}"]
    base = facts.get("base")
    if base and base.get("ahead") is not None:
        against = f" vs {_clip(_commit_text(base['ref']), 40)}" if base.get("ref") else \
            f" since {_commit_text(base.get('fork_point'))}"
        parts.append(f"+{base['ahead']}" + (f"/-{base['behind']}" if base.get("behind") else "") + against)
    if facts.get("merged"):
        parts.append("merged")
    if facts.get("dirty") is None or facts.get("untracked") is None:
        # git status did not answer: nothing is known about the tree, which is not the same as clean.
        parts.append("status unknown")
    elif facts["dirty"] or facts["untracked"]:
        parts.append(f"dirty {facts['dirty']}/untracked {facts['untracked']}")
    else:
        parts.append("clean")
    return " ".join(parts)


def _section(lines, title, rows, total=None):
    if not rows:
        return
    total = len(rows) if total is None else total
    lines.append(f"{title} ({total})")
    lines.extend("  " + row for row in rows[:_SECTION_LINES])
    if total > _SECTION_LINES:
        lines.append(f"  … {total - _SECTION_LINES} more in --json")


def render(pack):
    """One screen of text: the headline, then waiting, stalled and reports without evidence, then the tables."""
    counts = pack["counts"]
    tasks, reports = counts["tasks"], counts["reports"]
    states = ", ".join(f"{n} {state.removeprefix('live:')}" for state, n in counts["members_by_state"].items())
    lines = [f"digest {pack['target']} · {pack['generated_at']}" + (f" · since {pack['since']}" if pack["since"]
                                                                       else ""),
             f"members {counts['members']} ({states or 'none'}) · tasks {tasks['open']} open, {tasks['done']} done, "
             f"{tasks['failed']} failed, {tasks['settled']} settled · reports {reports['total']} "
             f"({reports['no_evidence'] + reports['unverified']} without evidence) · unread {counts['unread']}"]
    team = pack.get("team")
    if team:
        contract = team["contract"]
        lines.append("team: contract " + (f"{contract['path']}" + ("" if contract["exists"] else " (missing)")
                                          if contract else "none")
                     + f" · reports {team['reports'] or 'none'} · previous report {team['previous_report'] or 'none'}"
                     + f" · secretary {team['secretary'] or 'none'}")
        latest = (team.get("audits") or [None])[0]
        if latest:
            verified = latest["verified"]
            lines.append(f"team: audits {len(team['audits'])} · latest {latest['at']}: "
                         + (_clip(latest["verdict"], 80) if latest["verdict"] else "no report yet")
                         + (f" (verified {verified['done']} of {verified['total']})" if verified else ""))
    _section(lines, "WAITING", [
        f"{w['waiter']} → {w['on']}  {w['kind']} {_short(w['id'])} {w['state']} {_ago(w['age_seconds'])}  "
        f"\"{_clip(w['first_line'], 60)}\"" for w in pack["waiting"]], counts["waiting"])
    _section(lines, f"STALLED (open work; blocked, or quiet > {_ago(pack['stale_after_seconds'])})", [
        f"{s['ref']}  {_clip(s['reason'], 110)}" for s in pack["stalled"]], counts["stalled"])
    weak = [r for r in pack["reports"] if r["no_evidence"] or r["unverified"]]
    _section(lines, "REPORTS WITHOUT EVIDENCE", [
        f"{r['from']} {r['outcome']} {_ago(r['age_seconds'])} ago → {r['to']}: \"{_clip(r['text'], 60)}\""
        + (" (names nothing checkable)" if r["no_evidence"] else
           f" (names {_evidence_count(r)}, none found)") for r in weak])
    lines.append(f"MEMBERS ({counts['members']})")
    for entry in pack["members"][:20]:
        state = (entry["state"] or "").removeprefix("live:")
        if entry["state_seconds"] is not None:
            state += f" {_ago(entry['state_seconds'])}"
        parts = ["  " * entry["depth"] + entry["ref"], entry["role"] or "-", entry["harness"], state]
        if entry["open_work"]:
            parts.append(f"open {entry['open_work']}")
        if entry["unread"]:
            parts.append(f"unread {entry['unread']}")
        if entry["subagents"] and entry["subagents"]["total"]:
            sub = entry["subagents"]
            parts.append(f"subagents {sub['running']} running/{sub['total']}"
                         + (f", {sub['unknown']} unknown" if sub.get("unknown") else ""))
        if entry["checkin"]["note"]:
            parts.append(f"\"{_clip(entry['checkin']['note'], 40)}\"")
        if pack["options"]["git"]:
            parts.append(_git_text(entry["git"]))
        lines.append("  " + " | ".join(parts))
    if counts["members"] > 20:
        lines.append(f"  … {counts['members'] - 20} more in --json")
    _section(lines, "WORK, newest first", [
        f"{_short(item['id'])} {item['from']} → {item['to']} {item['kind']} {item['state']} "
        f"{_ago(item['age_seconds'])}  \"{_clip(item['first_line'], 50)}\"" for item in pack["work"]],
        len(pack["work"]) + pack["truncated"].get("work", 0))
    _section(lines, "REPORTS, newest first", [
        f"{r['from']} {r['outcome']} {_ago(r['age_seconds'])} ago: \"{_clip(r['text'], 60)}\" evidence "
        f"{r['evidence_found']}/{_evidence_count(r)}" for r in pack["reports"]],
        reports["total"])
    for warning in pack["warnings"]:
        lines.append(f"warning {warning['code']}: {_clip(warning['message'], 200)}")
    return "\n".join(lines)


def write(pack, path):
    """Write the pack to path: its text rendering when the name ends in .md or .txt, else its JSON."""
    target = Path(path).expanduser()
    if target.suffix.lower() in (".md", ".txt"):
        content = render(pack) + "\n"
    else:
        content = json.dumps(pack, ensure_ascii=False, indent=2) + "\n"
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    temporary.write_text(content, encoding="utf-8")
    portable.replace(temporary, target)
    return str(target)
