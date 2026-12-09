"""Host-scoped session directory. Public methods return JSON-serializable records."""
import errno
import hashlib
import json
import math
import os
import re
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import identity, scope
from .adapters import SessionView, adapters_for
from .config import discovery_timeout
from .models import Error
from .store import NOW, Store


_ISO_FRAC = re.compile(r"\.(\d+)(?=[Zz]|[+-]\d{2}:?\d{2}$|$)")
_ACTIVE_WAIT_STATES = frozenset({"live:running"})
_SETTLED_WAIT_STATES = frozenset({"live:idle", "offline", "live:loaded"})
_WAIT_MAX_UNKNOWN_STREAK = 3
_WAIT_DISPATCH_START_GRACE = 2.0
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


def _page(budget, offset, snapshot):
    # Continuation options of the in-process Claude Code reader. Other readers never see them.
    page = {"budget": budget, "offset": offset, "snapshot": snapshot}
    return {key: value for key, value in page.items() if value is not None}


def _require_text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise Error("empty_input", f"{label} must contain text.")
    return value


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

    @property
    def store(self):
        if self._store is None:
            self._store = Store(self.config.db, self.config.host, readonly=self.readonly)
        return self._store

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
        with self.store.routing(membership=True, wait=False), self.store.write() as db:
            group = self.store.group(identity.slug(name))
            self._available(group["id"])
            db.execute(f"UPDATE members SET archived_at=({NOW}),updated_at=({NOW}) "
                       "WHERE group_id=? AND archived_at IS NULL", (group["id"],))
            db.execute(f"UPDATE groups SET archived_at=({NOW}),updated_at=({NOW}) WHERE id=?", (group["id"],))
            return self.store.group(name, archived=True)

    def _retire(self, member):
        self._available(member["group_id"], member["alias"])
        self.store.db.execute(f"UPDATE members SET archived_at=({NOW}),updated_at=({NOW}) WHERE id=?", (member["id"],))

    def _register(self, group, alias, native, role, model, roots, note, replace, move):
        by_alias = self.store.member_by_alias(group["id"], alias)
        by_native = self.store.member_by_native(native.harness, native.native_id)
        if by_alias and not replace:
            raise Error("alias_exists", f"{group['name']}/{alias} already exists. Use --replace to retire it.")
        if by_native and (not by_alias or by_native["id"] != by_alias["id"]) and not move:
            raise Error("already_registered", f"{native} is registered as {by_native['group_name']}/{by_native['alias']}.")
        for old in {m["id"]: m for m in (by_alias, by_native) if m}.values():
            self._retire(old)
        self.store.db.execute(
            "INSERT INTO members(group_id,host,alias,harness,native_id,role,model,scopes) VALUES(?,?,?,?,?,?,?,?)",
            (group["id"], self.config.host, alias, native.harness, native.native_id, role, model, json.dumps(roots)))
        member = self.store.member_by_native(native.harness, native.native_id)
        if note:
            self._record_note(member, note, None)
            return self.store.member_by_native(native.harness, native.native_id)
        return member

    def join(self, ref, target="self", role="", model="", scopes=None, note="", replace=False, move=False):
        name, alias = identity.qualified(ref)
        native = self._caller() if target == "self" else identity.native(target)
        if not native:
            raise Error("missing_self", "Set --self or supply an explicit harness:id.")
        with self.store.routing(membership=True, wait=False), self.store.write():
            group = self.store.group(name)
            self._available(group["id"], alias)
            return self._register(group, alias, native, role, model, scope.narrow(scopes, group["scopes"]),
                                  note, replace, move)

    def resolve(self, ref):
        with self.store.snapshot():
            return self._resolve(ref)

    def _resolve(self, ref):
        if ref == "self":
            return self._self(required=True)
        if ":" in ref:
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
                raise Error("ambiguous_alias" if len(candidates) > 1 else "alias_not_in_room",
                            "Bare aliases resolve inside the caller's group. Use group/alias.", candidates=candidates)
        if not member:
            raise Error("member_not_found", f"No active member at {ref}.")
        return member

    def leave(self, ref="self"):
        with self.store.routing(membership=True, wait=False), self.store.write():
            member = self.resolve(ref)
            if member["id"] is None:
                raise Error("member_not_found", "Target is unregistered.")
            self._retire(member)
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

    def read(self, ref, last=5, budget=None, offset=None, snapshot=None):
        if not isinstance(last, int) or last < 1:
            raise Error("invalid_last", "--last must be positive.")
        page = _page(budget, offset, snapshot)
        return self.view.read(_target(self.resolve(ref)), last=last, scope=self._reader(), **page)

    def search(self, ref, query, budget=None, offset=None, snapshot=None):
        _require_text(query, "Query")
        reader = self._reader()
        page = _page(budget, offset, snapshot)
        if not ref.startswith("@"):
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
                    "snippet": _clean_snippet(messages[0]["text"]) if messages else None}
        db = self.store.db
        cached = db.execute("SELECT * FROM metadata_cache WHERE member_id=?", (member["id"],)).fetchone()
        if cached:
            try:
                stat = os.stat(cached["path"])
                data = json.loads(cached["data"])
                age = time.time() - data["fetched_at"]
                if (stat.st_mtime_ns, stat.st_size) == (cached["mtime_ns"], cached["size"]) and 0 <= age < 60:
                    return data
            except OSError:
                pass
        target = _target(member)
        info = self.view.info(target, scope=reader)
        path = info.get("path")
        stamp = _activity(info.get("last_time")) or _activity(info.get("view_last_time"))
        data = {"last_active": stamp.isoformat() if stamp else None, "fetched_at": time.time()}
        if not path:
            return data
        try:
            before = os.stat(path)
        except OSError:
            return data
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
            return data
        if not self.readonly and member.get("id") is not None and (before.st_mtime_ns, before.st_size) == (after.st_mtime_ns, after.st_size):
            try:
                with self.store.write():
                    db.execute("DELETE FROM metadata_cache WHERE member_id=?", (member["id"],))
                    db.execute("INSERT INTO metadata_cache(path,mtime_ns,size,member_id,data) VALUES(?,?,?,?,?)",
                               (path, after.st_mtime_ns, after.st_size, member["id"], json.dumps(data)))
            except sqlite3.OperationalError:
                pass
        return data

    def _enrich(self, member, live, reader, probe=None):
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
                try:
                    probe = self.adapters[member["harness"]].probe(member["native_id"])
                except Error as exc:
                    probe = {"state": "unknown", "reason": exc.message, "source": member["harness"]}
            if probe["state"] != "unknown":
                state = probe
            else:
                state["probe"] = probe
                state["reason"] += " " + probe["reason"]
        return {**member, **state, "last_active": meta.get("last_active"), "snippet": meta.get("snippet")}

    def _wait_targets(self, refs):
        if isinstance(refs, str):
            refs = [refs]
        if not refs:
            raise Error("no_wait_targets", "Provide at least one session or @group reference to wait on.")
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
                member = self._resolve(ref)
                key = (member["harness"], member["native_id"])
                if key not in seen:
                    seen.add(key)
                    targets.append(member)
        if not targets:
            raise Error("no_wait_targets", "No target sessions to wait on.")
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

        for member in targets:
            adapter = self.adapters.get(member["harness"])
            if not adapter or not getattr(adapter, "supports_probe", False):
                raise Error("unsupported_wait", f"{member['harness']} does not support live state probing.")

        started = time.monotonic()
        deadline = started + timeout
        grace_until = started + min(start_grace, timeout)
        saw_running = {}
        unknown_streaks = {}
        last_probes = {}
        settled_keys = set()
        timed_out = False

        while True:
            now = time.monotonic()
            for member in targets:
                key = (member["harness"], member["native_id"])
                if key in settled_keys:
                    continue
                try:
                    probe = self.adapters[member["harness"]].probe(member["native_id"])
                except Error as exc:
                    probe = {"state": "unknown", "reason": exc.message, "source": member["harness"]}
                last_probes[key] = probe
                state = probe.get("state", "unknown")
                if state in _ACTIVE_WAIT_STATES:
                    saw_running[key] = True
                    unknown_streaks[key] = 0
                elif state in _SETTLED_WAIT_STATES:
                    unknown_streaks[key] = 0
                    if saw_running.get(key) or now >= grace_until:
                        settled_keys.add(key)
                else:
                    streak = unknown_streaks.get(key, 0) + 1
                    unknown_streaks[key] = streak
                    if streak >= _WAIT_MAX_UNKNOWN_STREAK:
                        raise Error(
                            "wait_probe_failed",
                            f"Live probe for {self._wait_ref_label(member)} returned unknown "
                            f"{streak} consecutive times: {probe.get('reason', 'unknown error')}",
                            target=self._wait_ref_label(member),
                            probe=probe,
                        )

            if (mode == "all" and len(settled_keys) == len(targets)) or (mode == "any" and settled_keys):
                break
            now = time.monotonic()
            if now >= deadline:
                timed_out = True
                break
            in_grace = now < grace_until and any(
                (m["harness"], m["native_id"]) not in settled_keys
                and not saw_running.get((m["harness"], m["native_id"]))
                for m in targets
            )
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
            card = self._enrich(member, True, reader, probe=last_probes.get(key))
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

    def status(self, ref=None, live=False):
        reader = self._reader()
        with self.store.snapshot():
            members = self._status_members(ref)
        return {"members": [self._enrich(m, live, reader) for m in members]}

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
            member = self._self(required=True)
            group = self.store.group(member["group_name"])
            others = [{"name": g["name"], "scopes": g["scopes"]} for g in self.store.groups() if g["id"] != group["id"]]
            peers = [m for m in self.store.members(group["id"]) if m["id"] != member["id"]]
        return {"self": {**member, "scopes": member["scopes"] or group["scopes"]},
                "teammates": [self._enrich(m, live, reader) for m in peers], "other_groups": others}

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

    def send(self, ref, text, idempotency_key=None, cross_group=False, wait=False, timeout=1800.0, interval=5.0):
        if wait:
            self._validate_positive_number(timeout, "invalid_timeout", "--timeout")
            self._validate_positive_number(interval, "invalid_interval", "--interval")
        saved = self._send(ref, text, idempotency_key, cross_group, expected=None)
        if wait:
            saved["wait"] = self.wait(
                [f"{saved['target_harness']}:{saved['target_native_id']}"],
                mode="all", timeout=timeout, interval=interval, start_grace=_WAIT_DISPATCH_START_GRACE,
            )
        return saved

    def _send(self, ref, text, idempotency_key, cross_group, expected):
        with self.store.routing() as routing_fd:
            return self._deliver(ref, text, idempotency_key, cross_group, expected, routing_fd)

    def _deliver(self, ref, text, idempotency_key, cross_group, expected, routing_fd):
        _require_text(text, "Message")
        key = str(uuid.uuid4()) if idempotency_key is None else _require_text(idempotency_key, "Idempotency key")
        with self.store.write() as db:
            sender = self._self()
            member = self.resolve(ref)
            if expected is not None and member["id"] != expected:
                raise Error("unregistered_target", "Sending requires an active registration for this target.")
            if member["id"] is not None:
                self._cross_guard(sender, member["group_id"], cross_group)
            adapter = self.adapters[member["harness"]]
            if not adapter.supports_send:
                raise Error("unsupported_send", f"{member['harness']} supports transcript reads only for routing.")
            caller = self._caller()
            target = member["id"] if member["id"] is not None else _target(member)
            payload = json.dumps([str(caller) if caller else None, sender["id"] if sender else None,
                                  target, text], ensure_ascii=False)
            digest = hashlib.sha256(payload.encode()).hexdigest()
            previous = db.execute("SELECT * FROM dispatches WHERE host=? AND idempotency_key=?",
                                  (self.config.host, key)).fetchone()
            if previous:
                if previous["payload_hash"] != digest:
                    raise Error("idempotency_conflict", "This key identifies a different sender, target or message.",
                                dispatch_id=previous["dispatch_id"])
                if previous["delivery_status"] in ("queued", "completed"):
                    return {**dict(previous), "deduplicated": True}
                raise Error("dispatch_already_attempted", "Inspect the existing receipt before retrying.",
                            dispatch=dict(previous))
            dispatch_id = str(uuid.uuid4())
            db.execute("INSERT INTO dispatches(dispatch_id,idempotency_key,host,payload_hash,"
                       "from_member_id,to_member_id,delivery_status,target_harness,target_native_id)"
                       " VALUES(?,?,?,?,?,?,'pending',?,?)",
                       (dispatch_id, key, self.config.host, digest, sender["id"] if sender else None, member["id"],
                        member["harness"], member["native_id"]))
        failure = None
        try:
            receipt = adapter.send(member["native_id"], text, routing_fd=routing_fd)
            status = receipt["status"]
        except Error as exc:
            failure = exc
            receipt = exc.details.get("receipt") or {}
            status = "unknown" if exc.details.get("unconfirmed", False) or receipt.get("unconfirmed") else "failed"
        with self.store.write() as db:
            db.execute(f"UPDATE dispatches SET delivery_status=?,queue_id=?,turn_id=?,client_user_message_id=?,"
                       f"error=?,updated_at=({NOW}) WHERE dispatch_id=?",
                       (status, receipt.get("queue_id"), receipt.get("turnId"), receipt.get("clientUserMessageId"),
                        failure.message if failure else None, dispatch_id))
            saved = dict(db.execute("SELECT * FROM dispatches WHERE dispatch_id=?", (dispatch_id,)).fetchone())
        if failure:
            raise Error(failure.code, failure.message, dispatch=saved) from failure
        return saved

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
              *, name=None):
        group_name, alias = identity.qualified(ref)
        adapter = self.adapters.get(harness)
        if not adapter or not adapter.supports_spawn:
            raise Error("unsupported_spawn", f"Session creation is unavailable for {harness}.")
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
        token = str(uuid.uuid4())
        with self.store.write() as db:
            group = self.store.group(group_name)
            sender = self._self()
            if prompt is not None:
                self._cross_guard(sender, group["id"], cross_group)
            self._available(group["id"], alias)
            if self.store.member_by_alias(group["id"], alias) and not replace:
                raise Error("alias_exists", f"{ref} already exists. Use --replace to retire it.")
            roots = scope.narrow(scopes, group["scopes"])
            directory = scope.normalize(cwd or (roots or group["scopes"])[0])
            if not os.path.isdir(directory) or not any(scope.within(directory, r) for r in (roots or group["scopes"])):
                raise Error("invalid_cwd", "Spawn needs an existing directory within the member's effective scopes.")
            db.execute("INSERT INTO spawn_reservations(group_id,alias,token) VALUES(?,?,?)",
                       (group["id"], alias, token))
        try:
            receipt = adapter.spawn(directory, model=model, effort=effort, name=name)
        except Error as exc:
            if exc.details.get("unconfirmed", False) or (exc.details.get("receipt") or {}).get("threadId"):
                raise Error(exc.code, exc.message, **{**exc.details, "reservation": token, "ref": ref}) from exc
            self.spawn_cancel(ref, token)
            raise
        native = identity.native(f"{harness}:{receipt['threadId']}")
        try:
            with self.store.routing(membership=True, timeout=10.0), self.store.write() as db:
                if not db.execute("DELETE FROM spawn_reservations WHERE token=?", (token,)).rowcount:
                    raise Error("reservation_lost", f"The reservation for {ref} was released.")
                member = self._register(group, alias, native, role, receipt.get("model") or model or "", roots, "", replace, False)
                teammates = [f"{m['alias']} ({m['role'] or m['harness']})" for m in self.store.members(group["id"])
                             if m["id"] != member["id"]]
        except (Error, OSError, sqlite3.Error) as exc:
            raise Error("spawn_registration_failed", str(exc), target=str(native), reservation=token, ref=ref) from exc
        result = {"member": member}
        if prompt is not None:
            if preamble:
                prompt = (f"Room {ref}. Identity {native}. Role {role or 'unspecified'}.\n"
                          f"Scopes: {', '.join(roots or group['scopes'])}. Teammates: {', '.join(teammates) or 'none'}.\n"
                          "Use session-dns whoami, check-scope before work, and checkin at milestones.\n\n" + prompt)
            try:
                result["dispatch"] = self._send(str(native), prompt, "spawn-" + token, cross_group, expected=member["id"])
            except Error as exc:
                raise Error(exc.code, exc.message, **{**exc.details, "member": member}) from exc
            if wait:
                result["wait"] = self.wait(
                    [ref], mode="all", timeout=timeout, interval=interval, start_grace=_WAIT_DISPATCH_START_GRACE,
                )
        return result
