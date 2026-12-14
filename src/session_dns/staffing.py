"""Staff a room from a manifest: the room, then its members level by level, each spawned with its own options.

A manifest is JSON (Python 3.9 has no TOML reader). Staffing is additive: it creates the room when missing and
the members that are not there yet, never removes or rebinds anyone. A member already at its alias with the same
harness and role is `existing`; one with another harness or role is `differs` and is left as it is. The applied
manifest is merged into `teams/<room>.json` beside the registry, where `digest` and `audit` find the contract, the
reports directory and the secretary.
"""

from __future__ import annotations

import copy
import json
import os
import re
import sqlite3
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import charter as charters, identity, portable, scope
from .models import Error

# The harnesses a room member can be spawned on.
HARNESSES = ("codex", "claude", "agy", "dsh")
FRONTS = ("herdr",)
PRINCIPAL, SECRETARY = "principal", "secretary"
# The room's settings in the team file: written when the file is made, never changed by a later manifest.
ROOM_SETTINGS = ("under", "contract", "reports", "lang")

_TOP = {"room", "description", "scope", "under", "contract", "reports", "lang", "defaults", "members"}
_DEFAULTS = {"harness", "model", "effort", "cwd", "scope", "worktree", "base", "front"}
_MEMBER = {"alias", "role", "harness", "model", "effort", "count", "parent", "task", "task_file", "cwd", "scope",
           "worktree", "base", "charter", "charter_file", "front", "name"}
# Member fields that become Service.spawn keywords when set, in the order a plan shows them.
_SPAWN_OPTIONS = ("cwd", "scopes", "worktree", "base", "charter", "charter_file", "front", "name")
# Members on another machine are not staffed; this is the way to get one.
_REMOTE = ("members on another machine are not staffed: create the room on that machine (session-dns group "
           "create ROOM --scope DIR, run there), then from here session-dns spawn MACHINE:ROOM/ALIAS --harness H "
           "--model M --effort E --task-file FILE")

TEMPLATE = {
    "room": "demo",
    "description": "What this team builds, in one line",
    "scope": ["/home/user/project"],
    "under": "hq/root",
    "contract": "/home/user/project/.team/CONTRACT.md",
    "reports": "/home/user/project/.team/reports",
    "lang": "en",
    "defaults": {"cwd": "/home/user/project", "effort": "medium"},
    "members": [
        {"alias": "lead", "role": "principal", "harness": "codex", "model": "gpt-6.3-astra", "effort": "high",
         "task_file": "/home/user/project/.team/lead.md"},
        {"alias": "be", "role": "worker", "harness": "claude", "model": "sonnet", "count": 2, "worktree": True},
        {"alias": "ui", "role": "worker", "harness": "agy", "model": "gemini-4-neon-high", "worktree": True},
        {"alias": "review", "role": "reviewer", "harness": "claude", "model": "opus", "effort": "high"},
        {"alias": "sec", "role": "secretary", "harness": "agy", "model": "gemini-4-hydrogen-medium"},
    ],
}


def team_path(config, room):
    """Where the applied manifest of a room is kept: beside the registry."""
    return Path(config.db).expanduser().parent / "teams" / f"{room}.json"


def room_id(config, room):
    """The registry id of the active room with this name on this machine, or None."""
    try:
        db = sqlite3.connect(Path(config.db).expanduser().resolve().as_uri() + "?mode=ro", uri=True)
        try:
            row = db.execute("SELECT id FROM groups WHERE host=? AND name=? AND archived_at IS NULL",
                             (config.host, room)).fetchone()
        finally:
            db.close()
    except sqlite3.Error:
        return None
    return row[0] if row else None


def _ours(team, config, room):
    """Whether a team file belongs to the room that now has this name: a file that records a room id must name
    that room's (a file written before room ids were recorded is taken as the room's)."""
    return not isinstance(team, dict) or "room_id" not in team or team["room_id"] == room_id(config, room)


def read_team(config, room):
    """The team file of a room, or None when it has never been staffed, or when the file was written for an
    earlier room of the same name (archived since)."""
    path = team_path(config, room)
    try:
        team = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    return team if _ours(team, config, room) else None


def qualified(name, room):
    """A reference from the team file: a short name is a member of the team's own room."""
    return name if not isinstance(name, str) or "/" in name or ":" in name else f"{room}/{name}"


def room_lock_path(config, room):
    """The room's run-lock file, beside its team file."""
    return team_path(config, room).with_name(f"{room}.run.lock")


@contextmanager
def room_lock(config, room, what, wait=0, create=True):
    """Hold the room's run lock for one staff, audit or parent @ROOM run; a second run waits up to `wait` seconds
    (none for staff and audit), then fails instead of interleaving. create=False takes the lock only if its file
    exists (FileNotFoundError if not) and creates nothing."""
    path = room_lock_path(config, room)
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    handle = os.open(str(path), (os.O_CREAT if create else 0) | os.O_RDWR, 0o600)
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                portable.flock(handle, portable.LOCK_EX | portable.LOCK_NB)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise Error("room_busy", f"Another staff, audit or parent @{room} run for room {room} is in "
                                f"progress, so this {what} did not start and nothing changed. Run it again when "
                                "that one has finished.", room=room, lock=str(path)) from exc
                time.sleep(0.05)
        yield
    finally:
        os.close(handle)


REPORT = "report.md"
# The team's working files, under the room's first scope unless the manifest names the contract and reports.
TEAM_DIR = ".team"


def team_files(first_scope, contract=None, reports=None, team=None):
    """Absolute paths of the team's files: contract, board, decision log, handoffs, and the audit reports. The
    paths a team file recorded when it was made (team) come first; the rest are derived from the room's first
    scope, as for a team file written before the paths were recorded."""
    folder = os.path.join(first_scope, TEAM_DIR) if first_scope else None
    recorded = team if isinstance(team, dict) else {}

    def pick(key, given, *derived):
        value = recorded.get(key) or given
        return value or (os.path.join(folder, *derived) if folder else None)
    handoffs = pick("handoffs", None, "handoffs")
    return {"contract": pick("contract", contract, "CONTRACT.md"), "board": pick("board", None, "BOARD.md"),
            "decisions": pick("log", None, "DECISIONS.md"),
            "handoffs": handoffs if not handoffs or handoffs.endswith(os.sep) else handoffs + os.sep,
            "reports": pick("reports", reports, "reports")}


def _round(folder):
    """The order of an audit folder: its time, then its number within that second (TIME, TIME-2, ...). A suffix
    that is not plain ASCII digits (isdigit() also accepts such as "²", which int() refuses) counts as 1."""
    name, _, number = folder.name.partition("-")
    return name, int(number) if re.fullmatch(r"[0-9]+", number) else 1


def latest_report(reports):
    """The newest report.md under the reports directory (one folder per audit, named by its time), or None."""
    try:
        folders = sorted((p for p in Path(reports).iterdir() if p.is_dir()), key=_round, reverse=True)
    except OSError:
        return None
    return next((str(folder / REPORT) for folder in folders if (folder / REPORT).is_file()), None)


def team_summary(config, room):
    """What digest and audit need from a room's team file, or None when the room has none."""
    try:
        team = read_team(config, room)
    except (OSError, ValueError):
        team = None
    if not isinstance(team, dict):
        return None
    contract, reports, secretary = team.get("contract"), team.get("reports"), team.get("secretary")
    return {"room": room, "file": str(team_path(config, room)),
            "contract": {"path": contract, "exists": os.path.isfile(contract)} if contract else None,
            "reports": reports, "previous_report": latest_report(reports) if reports else None,
            "secretary": f"{room}/{secretary}" if secretary else None, "lang": team.get("lang"),
            "under": qualified(team.get("under"), room)}


def load(source):
    """Parse a manifest file ('-' reads standard input). Returns (manifest, directory relative paths start from)."""
    import sys
    if source == "-":
        text, base = sys.stdin.read(), os.getcwd()
    else:
        path = Path(source).expanduser()
        try:
            text = path.read_bytes().decode("utf-8")
        except (OSError, UnicodeError) as exc:
            raise Error("invalid_manifest", f"Cannot read the manifest {source}: {exc}") from exc
        base = str(path.resolve().parent)
    try:
        manifest = json.loads(text)
    except ValueError as exc:
        raise Error("invalid_manifest", f"The manifest is not valid JSON: {exc}") from exc
    return manifest, base


class _Problems:
    """Validation problems, each naming the member and the field, raised together."""

    def __init__(self):
        self.items = []

    def add(self, where, field, message):
        self.items.append({"member": where, "field": field, "message": message})

    def raise_any(self):
        if not self.items:
            return
        first = self.items[0]
        label = f"{first['member']}: " if first["member"] else ""
        more = f" (and {len(self.items) - 1} more)" if len(self.items) > 1 else ""
        raise Error("invalid_manifest", f"{label}{first['field']}: {first['message']}{more}", problems=self.items)


def _path(base, value):
    return os.path.abspath(os.path.join(base, os.path.expanduser(value)))


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _validate(manifest, base):
    """Check the manifest's shape and expand `count`. Returns the room's settings and the expanded members."""
    problems = _Problems()
    if not isinstance(manifest, dict):
        raise Error("invalid_manifest", "The manifest must be a JSON object.")
    for key in sorted(set(manifest) - _TOP):
        problems.add(None, key, _REMOTE if key == "machine" else
                     f"unknown key; expected one of {', '.join(sorted(_TOP))}")
    room = manifest.get("room")
    try:
        identity.slug(room)
    except Error:
        problems.add(None, "room", _REMOTE if isinstance(room, str) and ":" in room else
                     "required: 1-64 lowercase letters, digits, dashes or underscores")
    settings = {"room": room}
    for key in ("description", "under", "lang"):
        value = manifest.get(key)
        if value is not None and not _text(value):
            problems.add(None, key, "must be a nonempty string")
        settings[key] = value
    for key in ("contract", "reports"):
        value = manifest.get(key)
        if value is not None and not _text(value):
            problems.add(None, key, "must be a nonempty path")
        settings[key] = _path(base, value) if _text(value) else None
    roots = manifest.get("scope")
    if roots is not None and (not isinstance(roots, list) or not roots or not all(_text(r) for r in roots)):
        problems.add(None, "scope", "must be a nonempty list of paths")
        roots = None
    settings["scope"] = [_path(base, r) for r in roots] if roots else None

    defaults = manifest.get("defaults") or {}
    if not isinstance(defaults, dict):
        problems.add("defaults", "defaults", "must be an object")
        defaults = {}
    for key in sorted(set(defaults) - _DEFAULTS):
        problems.add("defaults", key, f"not a default; defaults may set {', '.join(sorted(_DEFAULTS))}")

    listed = manifest.get("members")
    if not isinstance(listed, list) or not listed:
        problems.add(None, "members", "required: a nonempty list of members")
        listed = []
    members, seen = [], {}
    for index, entry in enumerate(listed):
        where = f"members[{index}]"
        if not isinstance(entry, dict):
            problems.add(where, "member", "must be an object")
            continue
        alias = entry.get("alias")
        if _text(alias):
            where += f" ({alias})"
        for key in sorted(set(entry) - _MEMBER):
            problems.add(where, key, _REMOTE if key == "machine" else
                         f"unknown key; a member may set {', '.join(sorted(_MEMBER))}")
        merged = {**{k: v for k, v in defaults.items() if k in _DEFAULTS}, **entry}
        expanded = _member(where, merged, base, problems)
        if expanded is None:
            continue
        for member in expanded:
            if member["alias"] in seen:
                problems.add(where, "alias", f"{member['alias']} is also {seen[member['alias']]}")
                continue
            seen[member["alias"]] = where
            members.append(member)
    secretaries = [m["alias"] for m in members if m["role"] == SECRETARY]
    if len(secretaries) > 1:
        problems.add(None, "members", f"one secretary per room, found {', '.join(secretaries)}")
    problems.raise_any()
    return settings, members


def _member(where, entry, base, problems):
    """One manifest entry as the members it stands for (several with `count`), or None when it is unusable."""
    alias = entry.get("alias")
    try:
        identity.slug(alias)
    except Error:
        problems.add(where, "alias", _REMOTE if isinstance(alias, str) and ":" in alias else
                     "required: 1-64 lowercase letters, digits, dashes or underscores")
        return None
    role = entry.get("role")
    if not _text(role):
        problems.add(where, "role", "required: principal, worker, reviewer, secretary or another role name")
    harness = entry.get("harness")
    if harness not in HARNESSES:
        problems.add(where, "harness", f"required (on the member or in defaults): one of {', '.join(HARNESSES)}")
    for key in ("model", "effort"):
        # Machines have different defaults, so staffing never relies on them.
        if not _text(entry.get(key)):
            problems.add(where, key, "required on the member or in defaults: machines have different defaults")
    count = entry.get("count")
    if count is not None and (isinstance(count, bool) or not isinstance(count, int) or count < 1):
        problems.add(where, "count", "must be a whole number of at least 1")
        count = None
    if count is not None and role == SECRETARY and count > 1:
        problems.add(where, "count", "a room has one secretary")
    member = {"alias": alias, "role": role, "harness": harness, "model": entry.get("model"),
              "effort": entry.get("effort"), "where": where}
    parent = entry.get("parent")
    if parent is not None and not _text(parent):
        problems.add(where, "parent", "must be a member alias or a reference")
    member["parent"] = parent
    task, task_file = entry.get("task"), entry.get("task_file")
    if task is not None and task_file is not None:
        problems.add(where, "task", "give task or task_file, not both")
    elif task is not None:
        if not _text(task):
            problems.add(where, "task", "must be nonempty text")
        member["prompt"], member["prompt_source"] = task, "task"
    elif task_file is not None:
        path = _path(base, task_file) if _text(task_file) else None
        try:
            text = Path(path).read_bytes().decode("utf-8") if path else ""
        except (OSError, UnicodeError) as exc:
            problems.add(where, "task_file", f"cannot read it: {exc}")
        else:
            if not text.strip():
                problems.add(where, "task_file", "must name a nonempty UTF-8 file")
            member["prompt"], member["prompt_source"], member["task_file"] = text, "task_file", path
    options = {}
    cwd = entry.get("cwd")
    if cwd is not None:
        if not _text(cwd):
            problems.add(where, "cwd", "must be a directory")
        else:
            options["cwd"] = _path(base, cwd)
            if not os.path.isdir(options["cwd"]):
                problems.add(where, "cwd", f"{options['cwd']} is not a directory")
    roots = entry.get("scope")
    if roots is not None:
        if not isinstance(roots, list) or not roots or not all(_text(r) for r in roots):
            problems.add(where, "scope", "must be a nonempty list of paths")
        else:
            options["scopes"] = [_path(base, r) for r in roots]
    worktree = entry.get("worktree")
    if worktree is not None and worktree is not False:
        if worktree is True:
            options["worktree"] = True
        elif _text(worktree):
            if count is not None and count > 1:
                problems.add(where, "worktree", "one path for several members; use true for one worktree each")
            options["worktree"] = _path(base, worktree)
        else:
            problems.add(where, "worktree", "must be true, false or a path")
    base_ref = entry.get("base")
    if base_ref is not None:
        if not _text(base_ref):
            problems.add(where, "base", "must be a git reference")
        elif "worktree" not in options:
            problems.add(where, "base", "needs worktree")
        else:
            options["base"] = base_ref
    charter, charter_file = entry.get("charter"), entry.get("charter_file")
    if charter is not None and charter_file is not None:
        problems.add(where, "charter", "give charter or charter_file, not both")
    elif charter is not None:
        if not _text(charter):
            problems.add(where, "charter", "must be a charter name, or none")
        elif charter != charters.OFF and charter not in charters.names():
            problems.add(where, "charter", f"no built-in charter {charter}; built-in: "
                         f"{', '.join(charters.names())}, or none; or give charter_file")
        else:
            options["charter"] = charter
    elif charter_file is not None:
        path = _path(base, charter_file) if _text(charter_file) else ""
        if not path or not os.path.isfile(path):
            problems.add(where, "charter_file", "must name an existing file")
        else:
            options["charter_file"] = path
    front = entry.get("front")
    if front is not None:
        if front not in FRONTS:
            problems.add(where, "front", f"must be null or one of {', '.join(FRONTS)}")
        else:
            options["front"] = front
    name = entry.get("name")
    if name is not None:
        if not _text(name):
            problems.add(where, "name", "must be nonempty text")
        else:
            options["name"] = name
    member["options"] = options
    if count is None:
        return [member]
    expanded = []
    for number in range(1, count + 1):
        copy_ = copy.deepcopy(member)
        copy_["alias"] = f"{alias}-{number}"
        copy_["counted"] = alias
        try:
            identity.slug(copy_["alias"])
        except Error:
            problems.add(where, "alias", f"{copy_['alias']} is too long once numbered")
            return None
        expanded.append(copy_)
    return expanded


def _ref(member):
    return f"{member['group_name']}/{member['alias']}"


def subtree(service, room):
    """References of the room's active members and of everyone below them, in any room."""
    return {_ref(m) for m in _subtree_members(service, room).values()}


def subtree_ids(service, room):
    """Registry ids of the members subtree names."""
    return set(_subtree_members(service, room))


def _subtree_members(service, room):
    if getattr(service, "store", None) is None:
        return {}
    with service.store.snapshot():
        everyone = [m for group in service.store.groups() for m in service.store.members(group["id"])]
    children = {}
    for member in everyone:
        children.setdefault(member.get("spawned_by"), []).append(member)
    chosen, pending = {}, [m for m in everyone if m["group_name"] == room]
    while pending:
        member = pending.pop()
        if member["id"] not in chosen:
            chosen[member["id"]] = member
            pending.extend(children.get(member["id"], []))
    return chosen


def _native(member):
    return f"{member['harness']}:{member['native_id']}"


def _caller_member(service):
    try:
        return service.resolve("self")
    except Error:
        return None


def _room_state(service, room):
    """The room as the registry has it: (group or None, active members by alias)."""
    try:
        shown = service.group_show(room)
    except Error as exc:
        if exc.code != "group_not_found":
            raise
        return None, {}
    if shown["group"].get("archived_at"):
        return None, {}
    return shown["group"], {m["alias"]: m for m in shown["members"]}


def plan(service, manifest, *, base_dir=None):
    """Validate a manifest against the registry and decide parents, levels and what each member needs."""
    settings, members = _validate(manifest, base_dir or os.getcwd())
    room = settings["room"]
    problems = _Problems()
    group, present = _room_state(service, room)
    warnings = []
    if group is None and not settings["scope"]:
        problems.add(None, "scope", f"room {room} does not exist yet: give its scope")
    if group is not None and settings["scope"]:
        outside = [p for p in settings["scope"] if not any(
            scope.within(scope.normalize(p), scope.normalize(r)) for r in group["scopes"])]
        if outside:
            warnings.append(f"room {room} exists and its scopes do not cover {', '.join(outside)}; staffing does not "
                            f"change a room: session-dns group update {room} --scope ...")
    try:
        team = read_team(service.config, room) or {}
    except (OSError, ValueError):
        team = {}
    # The room's settings are the team file's once it exists: a later manifest changes none of them.
    room_differs = []
    if settings["under"] is not None:
        # Stored and compared as a full reference: a short name means a member of the caller's room here.
        try:
            found = service.resolve(settings["under"])
        except Error:
            found = {}
        if found.get("id") is not None:
            settings["under"] = _ref(found)
    if team.get("room"):
        for key in ROOM_SETTINGS:
            given, kept = settings[key], team.get(key)
            if key == "under":
                kept = qualified(kept, room)
            if given is not None and given != kept:
                room_differs.append({"field": key, "team": kept, "manifest": given})
            settings[key] = kept
    # Default files sit under the room's first scope, not the manifest's.
    first_scope = ((group or {}).get("scopes") or settings["scope"] or [None])[0]
    files = team_files(first_scope, settings["contract"], settings["reports"], team) if first_scope else None
    if files:
        settings["contract"], settings["reports"] = files["contract"], files["reports"]
        settings["files"] = files
    # One secretary per room, across runs too: the room's active secretary, whatever the team file says.
    sitting = next((a for a, m in sorted(present.items()) if m.get("role") == SECRETARY), None)
    caller = _caller_member(service)
    # The sessions a first task can be sent from: members already registered, by reference.
    natives = {f"{room}/{alias}": _native(m) for alias, m in present.items()}
    if caller is not None:
        natives[_ref(caller)] = _native(caller)
    under = None
    if settings["under"] is not None:
        try:
            found = service.resolve(settings["under"])
        except Error as exc:
            problems.add(None, "under", f"{exc.code}: {exc.message}")
        else:
            if found.get("id") is None:
                problems.add(None, "under", f"{settings['under']} is not a registered member")
            elif found.get("role") == SECRETARY:
                problems.add(None, "under", f"{_ref(found)} is a secretary: it audits a team and has none under it")
            else:
                under = _ref(found)
                natives[under] = _native(found)
                settings["under_native"] = natives[under]
    elif caller is not None:
        under = _ref(caller)

    team_refs = subtree(service, room) if group is not None else set()
    by_alias = {m["alias"]: m for m in members}
    counted = {m["counted"] for m in members if m.get("counted")}
    roles = {alias: m.get("role") for alias, m in present.items()}
    roles.update({m["alias"]: m["role"] for m in members})
    # The default lead of the workers in this manifest: its own principal; without one, the room's.
    leads = [m["alias"] for m in members if m["role"] == PRINCIPAL]
    if not leads:
        leads = sorted(alias for alias, m in present.items() if m.get("role") == PRINCIPAL)
    orphans = []

    for member in members:
        where, parent = member["where"], member["parent"]
        member["parent_alias"] = None
        if parent is not None:
            local = parent.split("/", 1)[1] if parent.startswith(room + "/") else parent
            if "/" not in local and ":" not in local:
                if local == member["alias"]:
                    problems.add(where, "parent", "a member cannot be its own parent")
                    continue
                if local in by_alias or local in present:
                    member["parent_ref"], member["parent_alias"] = f"{room}/{local}", local
                elif local in counted:
                    problems.add(where, "parent", f"{local} has a count: name one of its members, such as {local}-1")
                    continue
                else:
                    problems.add(where, "parent", f"no member {local} in the manifest or in room {room}")
                    continue
            else:
                try:
                    found = service.resolve(parent)
                except Error as exc:
                    problems.add(where, "parent", f"{exc.code}: {exc.message}")
                    continue
                if found.get("id") is None:
                    problems.add(where, "parent", f"{parent} is not a registered member")
                    continue
                member["parent_ref"] = _ref(found)
                natives[member["parent_ref"]] = _native(found)
        elif member["role"] in (PRINCIPAL, SECRETARY):
            member["parent_ref"] = under
        elif len(leads) == 1:
            member["parent_ref"], member["parent_alias"] = f"{room}/{leads[0]}", leads[0]
        else:
            member["parent_ref"] = None
            orphans.append(member)
        if member["parent_alias"] and roles.get(member["parent_alias"]) == SECRETARY:
            problems.add(where, "parent", f"{member['parent_alias']} is the secretary: it audits the team and has none")
        if member["role"] == SECRETARY and (member["parent_alias"] or
                                            (member.get("parent_ref") or "").split("/", 1)[0] == room):
            problems.add(where, "parent", f"{member.get('parent_ref')} is a member of room {room}: a secretary is never "
                         "part of the team it audits. Name \"under\" (or the secretary's \"parent\") outside this "
                         "room; if that is your own root session, register it in a room of its own first "
                         "(session-dns group create hq --scope DIR, then session-dns join hq/root --role owner "
                         "--move)")
        elif member["role"] == SECRETARY and member.get("parent_ref") in team_refs:
            problems.add(where, "parent", f"{member['parent_ref']} works below a member of room {room}: a secretary "
                         "is never part of the team it audits. Give \"under\" or the secretary's \"parent\" outside "
                         "that team")
    if orphans:
        names = ", ".join(m["alias"] for m in orphans)
        reason = (f"the room has several principals ({', '.join(leads)})" if leads
                  else "the manifest and the room have no principal")
        problems.add(None, "parent", f"{names} need an explicit parent: {reason}")
    problems.raise_any()

    # Levels: a member comes after its parent when the parent is in this manifest.
    level, pending = {}, list(members)
    while pending:
        placed = [m for m in pending if m["parent_alias"] not in by_alias or m["parent_alias"] in level]
        if not placed:
            cycle = ", ".join(m["alias"] for m in pending)
            raise Error("invalid_manifest", f"parent: these members are each other's parents: {cycle}",
                        problems=[{"member": m["where"], "field": "parent", "message": "parent cycle"}
                                  for m in pending])
        for member in placed:
            above = member["parent_alias"]
            level[member["alias"]] = level[above] + 1 if above in by_alias else 0
        pending = [m for m in pending if m["alias"] not in level]

    entries = []
    for member in members:
        existing = present.get(member["alias"])
        entry = {
            "alias": member["alias"], "ref": f"{room}/{member['alias']}", "role": member["role"],
            "harness": member["harness"], "model": member["model"], "effort": member["effort"],
            "parent": member["parent_ref"], "level": level[member["alias"]],
            "prompt": member.get("prompt_source", "standby"), "options": member["options"],
        }
        if member.get("task_file"):
            entry["task_file"] = member["task_file"]
        if existing is not None:
            entry["native"] = f"{existing['harness']}:{existing['native_id']}"
            # Only harness and role are compared; staffing never changes an existing member.
            differs = [f"{what} is {has or 'unset'}, the manifest asks {asked}" for what, has, asked in (
                (what, existing.get(what) or "", member[what]) for what in ("harness", "role"))
                if asked != has]
            recorded = ((team.get("members") or {}).get(member["alias"]) or {}).get("native")
            if recorded and recorded != entry["native"]:
                differs.append(f"the alias is bound to {entry['native']}, the team file records {recorded}")
            entry["status"] = "differs" if differs else "existing"
            if differs:
                entry["reason"] = "; ".join(differs)
        elif member["role"] == SECRETARY and sitting:
            entry["status"] = "skipped"
            entry["reason"] = (f"room {room} already has the secretary {room}/{sitting}: one secretary per room, "
                               "so none is created")
        else:
            entry["status"] = "create"
        entry["_prompt_text"], entry["_parent_alias"] = member.get("prompt"), member["parent_alias"]
        entries.append(entry)
    caller_ref = _ref(caller) if caller is not None else None
    by_entry = {e["alias"]: e for e in entries}
    for entry in sorted(entries, key=lambda e: e["level"]):
        # Below a member that differs (or is skipped) nothing is created: it would report to the wrong session.
        above = by_entry.get(entry["_parent_alias"])
        if above is not None and above["status"] in ("differs", "skipped") and entry["status"] == "create":
            entry["status"], entry["reason"] = "skipped", f"parent {above['alias']} {above['status']}"
    for entry in entries:
        # A first task comes from the member's parent, so its report returns there; from the caller when the
        # parent is the caller or there is none.
        parent = entry["parent"]
        entry["sender"] = parent if parent is not None and parent != caller_ref else caller_ref
        entry["_teammates"] = [(e["alias"], e["role"]) for e in entries
                               if e["status"] == "create" and e["alias"] != entry["alias"]]
        if entry["role"] == PRINCIPAL:
            entry["_roster"] = _roster(entry, entries, files)
    depth = max(level.values()) + 1 if level else 0
    levels = [[e["alias"] for e in entries if e["level"] == n] for n in range(depth)]
    return {"room": room, "settings": settings, "group": group, "under": under, "levels": levels,
            "entries": entries, "warnings": warnings, "natives": natives, "caller": caller_ref, "files": files,
            "room_differs": room_differs, "new_team": not team.get("room"), "present": present,
            "caller_member": caller}


def _roster(lead, entries, files=None):
    """The lines a principal's first prompt ends with: the team's files and its direct reports in this plan."""
    lines = []
    if files:
        lines += ["Team files (absolute paths):",
                  f"- Contract: {files['contract']} (write it there before work starts)",
                  f"- Board: {files['board']}",
                  f"- Decision log: {files['decisions']}",
                  f"- Handoffs: {files['handoffs']} (workers write their handoff files here)",
                  f"- Audit reports: {files['reports']} (the secretary's; the team does not write there)", ""]
    reports = [e for e in entries if e["parent"] == lead["ref"]]
    if not reports:
        return "\n".join(lines + ["Direct reports staffed with you: none."])
    lines.append("Direct reports staffed with you (session-dns staff; they are created after you, and "
                 "session-dns whoami shows them once they exist):")
    for report in reports:
        text = report.get("_prompt_text")
        first = next((line.strip() for line in (text or "").splitlines() if line.strip()), "")
        task = f"first task: {first[:160]}" if text is not None else "no first task: brief it"
        if report["status"] in ("existing", "differs"):
            task = "already in the room"
        elif report["status"] == "skipped":
            task = f"not created: {report.get('reason')}"
        lines.append(f"- {report['ref']} | {report['harness']} {report['model']} | "
                     f"worktree {'yes' if report['options'].get('worktree') else 'no'} | {task}")
    return "\n".join(lines)


def _standby(entry):
    who = entry["parent"] or "the owner"
    return (f"Standby: there is no task for you yet. This message is a note: no report or reply is needed. "
            f"{who} will send your first task as session-dns mail, and it starts a new turn. Do nothing else now; "
            "end this turn.")


def _spawn_arguments(entry):
    """The Service.spawn keywords for one member: what it sets, nothing it leaves to the defaults."""
    arguments = {"harness": entry["harness"], "model": entry["model"], "effort": entry["effort"],
                 "role": entry["role"], "cross_group": True, "staff_first": True}
    if entry["parent"] is not None:
        arguments["parent"] = entry["parent"]
    for key in _SPAWN_OPTIONS:
        if key in entry["options"]:
            arguments[key] = entry["options"][key]
    if entry.get("_teammates"):
        arguments["planned_teammates"] = entry["_teammates"]
    text = entry.get("_prompt_text")
    if text is None:
        text = _standby(entry)
        # A note that still starts the first turn: nothing waits on it, no report answers it, nothing to watch.
        arguments["first_kind"], arguments["notify"] = "note", False
    if entry.get("_roster"):
        text = text.rstrip("\n") + "\n\n" + entry["_roster"]
    arguments["prompt"] = text
    return arguments


def _fork(service, sender=None):
    """A service for one worker thread (SQLite connections belong to the thread that opened them), acting as
    sender (HARNESS:ID) when given, else as the caller."""
    fork = getattr(service, "fork", None)
    if callable(fork):
        return fork(sender), False
    clone = type(service)(service.config, self_ref=sender or service.self_ref)
    clone.remember = False
    clone.adapters, clone.hosts, clone.view = service.adapters, service.hosts, service.view
    return clone, True


def _spawn_one(service, entry, sender):
    worker, owned = _fork(service, sender)
    try:
        return worker.spawn(entry["ref"], **_spawn_arguments(entry))
    finally:
        if owned:
            worker.close()


def first_key(ref, native_id):
    """The idempotency key of staff's first prompt to a member: one per member and session."""
    return f"staff-first:{ref}:{native_id}"


def _owed(service, entry, member):
    """Whether a registered member is owed its first prompt: a staff run created it (spawn kept staff's first key
    with the session's charter copy) and no letter with that key, or a resend of it, has arrived. Returns the key
    to send with, or None. A member that was registered by other means is never owed one."""
    store = getattr(service, "store", None)
    if store is None or member is None:
        return None
    key = first_key(entry["ref"], member["native_id"])
    made = charters.kept(service.config.db, member) or {}
    if made.get("first_key") != key:
        return None
    with store.snapshot():
        rows = store.db.execute(
            "SELECT idempotency_key, (" + service._arrived(here=True) + ") AS arrived FROM dispatches WHERE host=? AND "
            "target_harness=? AND target_native_id=? AND substr(idempotency_key, 1, ?)=?",
            (service.config.host, member["harness"], member["native_id"], len(key), key)).fetchall()
    tries = [row for row in rows if row["idempotency_key"] == key or
             row["idempotency_key"].startswith(key + ":again-")]
    if any(row["arrived"] for row in tries):
        return None
    # The key itself when nothing was sent (a run stopped between registration and sending); else a new one.
    return key if not tries else f"{key}:again-{len(tries)}"


def _registered_parent(service, member):
    """(sender ref or None, problem or None): the member's registered parent, which sends its first prompt."""
    if not member.get("spawned_by"):
        return None, None
    with service.store.snapshot():
        row = service.store.db.execute("SELECT m.*, g.name AS group_name FROM members m JOIN groups g ON "
                                       "g.id = m.group_id AND g.host = m.host WHERE m.id=? AND m.host=?",
                                       (member["spawned_by"], service.config.host)).fetchone()
    if row is None or row["archived_at"] is not None:
        who = f"{row['group_name']}/{row['alias']}" if row is not None else f"member {member['spawned_by']}"
        return None, f"its registered parent {who} is no longer active"
    return dict(row), None


def _parent_problem(service, room, entry, parent):
    """The rule a parent is checked with when a member is planned, applied to the parent a member actually has:
    nobody is under a secretary, and a secretary's parent is outside the team it audits."""
    ref = f"{parent['group_name']}/{parent['alias']}"
    if parent.get("role") == SECRETARY:
        return f"its parent {ref} is a secretary, which has nobody under it"
    if entry["role"] == SECRETARY and (parent["group_name"] == room or ref in subtree(service, room)):
        return f"its parent {ref} is part of the team of room {room}, which a secretary audits"
    return None


def _resend_one(service, entry, sender, key):
    """Send an existing member's first prompt, framed as spawn frames it: room, identity, role, charter."""
    worker, owned = _fork(service, sender)
    try:
        member = worker.resolve(entry["ref"])
        arguments = _spawn_arguments(entry)
        standing = charters.of(worker.config.db, member)
        framing = (f"Room {entry['ref']}. Identity {entry['native']}. Role {entry['role']}.\n"
                   "This is your first message from session-dns staff, sent again: the first attempt did not "
                   "arrive.")
        if standing["text"]:
            framing += "\n\n" + charters.framed(standing["text"])
        first = {"kind": "note", "starts_turn": True} if arguments.get("first_kind") == "note" else {}
        return worker._send(entry["ref"], arguments["prompt"], key, True, expected=member["id"], preamble=framing,
                            **first)
    finally:
        if owned:
            worker.close()


def _outcome(entry, result):
    member = result.get("member") or {}
    if member.get("native_id"):
        entry["native"] = f"{member['harness']}:{member['native_id']}"
    dispatch = result.get("dispatch")
    if dispatch:
        entry["dispatch"] = {"dispatch_id": dispatch.get("dispatch_id"),
                             "delivery_status": dispatch.get("delivery_status")}
    for key in ("worktree", "charter", "front"):
        if result.get(key) is not None:
            entry[key] = result[key]
    entry["status"] = "existing" if result.get("spawn") == "reused" else "created"


def staff(service, manifest, *, dry_run=False, jobs=3, base_dir=None):
    """Create the room and members a manifest names. See the module docstring."""
    if isinstance(jobs, bool) or not isinstance(jobs, int) or jobs < 1:
        raise Error("invalid_argument", "--jobs must be a whole number of at least 1.")
    if dry_run:
        return _staff(service, manifest, True, jobs, base_dir)
    room = manifest.get("room") if isinstance(manifest, dict) else None
    try:
        identity.slug(room)
    except Error:
        return _staff(service, manifest, False, jobs, base_dir)  # Validation names the problem.
    with room_lock(service.config, room, "staff"):
        return _staff(service, manifest, False, jobs, base_dir)


def _staff(service, manifest, dry_run, jobs, base_dir):
    planned = plan(service, manifest, base_dir=base_dir)
    room, settings, entries = planned["room"], planned["settings"], planned["entries"]
    result = {"room": room, "dry_run": dry_run, "under": planned["under"], "jobs": jobs,
              "levels": planned["levels"], "warnings": planned["warnings"],
              "team_file": str(team_path(service.config, room)), "files": planned["files"]}
    if planned["room_differs"]:
        # The team file keeps the room's settings it was created with.
        result["room_settings"] = {"status": "differs", "fields": planned["room_differs"]}
    if dry_run:
        result["room_status"] = "create" if planned["group"] is None else "existing"
        if planned["group"] is None:
            result["room_scope"] = settings["scope"]
        for entry in entries:
            # Everything spawn would be given except the first prompt, which `prompt` names.
            entry["arguments"] = {k: v for k, v in _spawn_arguments(entry).items() if k not in ("prompt", "staff_first")}
        return _finish(result, entries)

    if planned["group"] is None:
        try:
            service.group_create(room, settings["scope"], settings["description"] or "")
            result["room_status"] = "created"
        except Error as exc:
            if exc.code != "group_exists":
                raise
            result["room_status"] = "existing"
    else:
        result["room_status"] = "existing"

    present = planned["present"]
    by_alias = {e["alias"]: e for e in entries}
    natives = planned["natives"]
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        for aliases in planned["levels"]:
            work = {}
            for alias in aliases:
                entry = by_alias[alias]
                above = by_alias.get(entry["_parent_alias"])
                if above is not None and above["status"] in ("failed", "skipped", "differs"):
                    entry["status"], entry["reason"] = "skipped", f"parent {above['alias']} {above['status']}"
                    continue
                resend = None
                if entry["status"] == "existing":
                    member = present.get(alias)
                    resend = _owed(service, entry, member)
                    if resend is None:
                        continue
                    # Sent as the member's registered parent, whoever runs staff now.
                    parent, problem = _registered_parent(service, member)
                    if parent is not None and problem is None:
                        problem = _parent_problem(service, room, entry, parent)
                    if problem:
                        entry["status"], entry["reason"] = "skipped", f"first prompt not sent: {problem}"
                        continue
                    caller = planned["caller_member"]
                    sender = None if parent is None or (caller and caller["id"] == parent["id"]) else \
                        f"{parent['harness']}:{parent['native_id']}"
                    entry["sender"] = f"{parent['group_name']}/{parent['alias']}" if parent else planned["caller"]
                    work[alias] = pool.submit(_resend_one, service, entry, sender, resend), True
                    continue
                if entry["status"] != "create":
                    continue
                sender = None if entry["sender"] == planned["caller"] else natives.get(entry["sender"])
                if entry["sender"] != planned["caller"] and sender is None:
                    entry["status"], entry["reason"] = "failed", f"no session known for {entry['sender']}"
                    continue
                work[alias] = pool.submit(_spawn_one, service, entry, sender), False
            for alias, (future, resend) in work.items():
                entry = by_alias[alias]
                try:
                    done = future.result()
                    if resend:
                        entry["first_prompt"] = "resent"
                        entry["dispatch"] = {"dispatch_id": done.get("dispatch_id"),
                                             "delivery_status": done.get("delivery_status")}
                    else:
                        _outcome(entry, done)
                    if entry.get("native"):
                        natives[entry["ref"]] = entry["native"]
                except Error as exc:
                    entry["status"], entry["reason"] = "failed", f"{exc.code}: {exc.message}"
                    entry["error"] = {"code": exc.code, "message": exc.message}
                    made = exc.details.get("member") if isinstance(exc.details, dict) else None
                    if isinstance(made, dict) and made.get("native_id") and not resend:
                        # Registered, but its first prompt failed: a re-run sends it again.
                        entry["native"] = f"{made['harness']}:{made['native_id']}"
                except Exception as exc:  # noqa: BLE001 - one member failing never stops its siblings.
                    entry["status"], entry["reason"] = "failed", f"{type(exc).__name__}: {exc}"
                    entry["error"] = {"code": "spawn_error", "message": str(exc)}
    for entry in entries:
        if entry.get("parent") and natives.get(entry["parent"]):
            entry["parent_native"] = natives[entry["parent"]]
    _remember(service.config, settings, entries)
    return _finish(result, entries)


def _finish(result, entries):
    statuses = ("create", "created", "existing", "differs", "failed", "skipped")
    for entry in entries:
        entry.pop("_prompt_text", None)
        entry.pop("_parent_alias", None)
        entry.pop("_roster", None)
        entry.pop("_teammates", None)
    result["members"] = entries
    result["counts"] = {s: sum(e["status"] == s for e in entries) for s in statuses
                        if any(e["status"] == s for e in entries)}
    return result


def exit_status(result):
    """Non-zero when a member failed or differs from what the manifest asks."""
    return int(any(e["status"] in ("failed", "differs") for e in result["members"]) or
               bool(result.get("room_settings")))


def _remember(config, settings, entries):
    """Merge the applied manifest into the room's team file, under a lock so concurrent runs both land."""
    path = team_path(config, settings["room"])
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = os.open(str(path) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        portable.flock(lock, portable.LOCK_EX)
        try:
            team = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            team = {}
        current = room_id(config, settings["room"])
        if not _ours(team, config, settings["room"]):
            # Written for an earlier room of this name: kept beside, and this room starts its own.
            aside, number = path.with_name(f"{path.name}.room-{team.get('room_id')}"), 1
            while aside.exists():
                number += 1
                aside = path.with_name(f"{path.name}.room-{team.get('room_id')}-{number}")
            os.replace(path, aside)
            team = {}
        fresh = not team.get("room")
        team["room"] = settings["room"]
        if fresh and current is not None:
            team["room_id"] = current
        for key in ("description", "scope") + (ROOM_SETTINGS if fresh else ()):
            if settings.get(key) is not None and (fresh or key not in team):
                team[key] = settings[key]
        if fresh:
            if settings.get("under_native") and team.get("under"):
                team["under_native"] = settings["under_native"]
            files = settings.get("files") or {}
            for key, name in (("board", "board"), ("log", "decisions"), ("handoffs", "handoffs")):
                if files.get(name):
                    team[key] = files[name]
        known = team.setdefault("members", {})
        for entry in entries:
            old = known.get(entry["alias"])
            status = entry["status"]
            # A member that differs is not the manifest's; a failed or skipped attempt never replaces a member
            # that was made (by an earlier run, or by another run meanwhile).
            if status == "differs" or (status in ("failed", "skipped") and old and
                                       old.get("status") in ("created", "existing")):
                continue
            record = {k: entry[k] for k in ("role", "harness", "model", "effort", "parent", "status")}
            for key in ("native", "parent_native", "task_file"):
                if entry.get(key):
                    record[key] = entry[key]
            record.update(entry["options"])
            # What spawn made, apart from what the manifest asked: the worktree's path and branch, the charter.
            made = {key: entry[key] for key in ("worktree", "charter") if entry.get(key) is not None}
            if made:
                record["spawned"] = made
            if status == "existing" and old:
                # A re-run finds the member: what the run that made it recorded stays.
                record["status"] = old.get("status") or status
                if "spawned" in old and "spawned" not in record:
                    record["spawned"] = old["spawned"]
                if old.get("status") == "failed" and entry.get("first_prompt") == "resent":
                    record["status"] = "created"
            elif status == "existing" and entry.get("first_prompt") == "resent":
                # No record (the run that made it stopped first), but staff made it: its prompt just went.
                record["status"] = "created"
            known[entry["alias"]] = record
            if entry["role"] == SECRETARY and status in ("created", "existing"):
                team["secretary"] = entry["alias"]
        team["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
        temporary.write_text(json.dumps(team, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        portable.replace(temporary, path)
    finally:
        os.close(lock)


@contextmanager
def team_locked(config, room):
    """Hold the team file's lock, the one _remember and record_native take, and yield the file's path."""
    path = team_path(config, room)
    lock = os.open(str(path) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        portable.flock(lock, portable.LOCK_EX)
        yield path
    finally:
        os.close(lock)


def write_team(path, team):
    """Write a team file whole, as _remember does: a temporary file beside it, then a rename."""
    temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
    try:
        temporary.write_text(json.dumps(team, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise


def record_native(config, room, alias, native):
    """Point the team file's record of alias at the session now bound to it (audit's new secretary)."""
    path = team_path(config, room)
    if not path.exists():
        return
    lock = os.open(str(path) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        portable.flock(lock, portable.LOCK_EX)
        try:
            team = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not _ours(team, config, room):
            return
        record = (team.get("members") or {}).get(alias)
        if not isinstance(record, dict) or record.get("native") == native:
            return
        record["native"] = native
        temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
        temporary.write_text(json.dumps(team, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        portable.replace(temporary, path)
    finally:
        os.close(lock)


def render(result):
    """The text form of a staffing result or plan."""
    room = result["room"]
    if result["dry_run"]:
        lines = [f"Plan for room {room} (dry run: nothing created)"]
        if result["room_status"] == "create":
            lines.append(f"room {room}: create, scope {', '.join(result.get('room_scope') or [])}")
        else:
            lines.append(f"room {room}: exists")
    else:
        lines = [f"room {room}: {result['room_status']}"]
    lines.append(f"under: {result['under'] or 'nobody'} | up to {result['jobs']} at a time per level")
    by_alias = {m["alias"]: m for m in result["members"]}
    for number, aliases in enumerate(result["levels"]):
        lines.append(f"level {number}:")
        for alias in aliases:
            member = by_alias[alias]
            parts = [f"  {alias} ({member['role']}, {member['harness']} {member['model']} {member['effort']})",
                     f"under {member['parent'] or 'nobody'}", member["status"]]
            if member.get("native"):
                parts.append(member["native"])
            if member.get("reason"):
                parts.append(member["reason"])
            if member["status"] in ("create", "created"):
                parts.append(f"first prompt {member['prompt']} from {member['sender'] or 'this terminal'}")
            elif member.get("first_prompt") == "resent":
                parts.append(f"first prompt {member['prompt']} sent again from {member['sender'] or 'this terminal'}")
            if result["dry_run"]:
                parts += [k if v is True else f"{k} {', '.join(v) if isinstance(v, list) else v}"
                          for k, v in member["options"].items()]
            lines.append(" | ".join(parts))
    for warning in result["warnings"]:
        lines.append(f"warning: {warning}")
    lines.append(("would write " if result["dry_run"] else "team file: ") + result["team_file"])
    if result.get("room_settings"):
        lines.append("room: differs (" + "; ".join(
            f"{f['field']}: team {f['team'] or 'none'}, manifest {f['manifest']}"
            for f in result["room_settings"]["fields"]) + "); the team file keeps what it was created with")
        under = next((f for f in result["room_settings"]["fields"] if f["field"] == "under"), None)
        if under is not None:
            lines[-1] += f"; session-dns parent @{room} {under['manifest']} changes under"
    if result.get("files"):
        lines.append(f"contract: {result['files']['contract']} | audit reports: {result['files']['reports']}")
    lines.append(", ".join(f"{status} {count}" for status, count in result["counts"].items()))
    return "\n".join(lines)
