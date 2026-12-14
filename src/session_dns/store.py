"""SQLite persistence for the local session registry."""

import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from . import portable
from .models import Error


SCHEMA_VERSION = 4
NOW = "strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"

_DISPATCHES = f"""
    CREATE TABLE dispatches (
        dispatch_id TEXT NOT NULL PRIMARY KEY,
        idempotency_key TEXT NOT NULL,
        host TEXT NOT NULL,
        payload_hash TEXT NOT NULL,
        from_member_id INTEGER,
        to_member_id INTEGER,
        delivery_status TEXT NOT NULL,
        queue_id TEXT,
        turn_id TEXT,
        client_user_message_id TEXT,
        error TEXT,
        created_at TEXT NOT NULL DEFAULT ({NOW}),
        updated_at TEXT NOT NULL DEFAULT ({NOW}),
        target_harness TEXT NOT NULL,
        target_native_id TEXT NOT NULL,
        UNIQUE (host, idempotency_key),
        FOREIGN KEY (from_member_id, host) REFERENCES members (id, host),
        FOREIGN KEY (to_member_id, host) REFERENCES members (id, host)
    )
"""
_DISPATCHES_INDEX = "CREATE INDEX dispatches_host_created ON dispatches (host, created_at)"

_V2 = (
    f"""
    CREATE TABLE groups (
        id INTEGER PRIMARY KEY,
        host TEXT NOT NULL,
        name TEXT NOT NULL,
        scopes TEXT NOT NULL DEFAULT '[]',
        description TEXT,
        created_at TEXT NOT NULL DEFAULT ({NOW}),
        updated_at TEXT NOT NULL DEFAULT ({NOW}),
        archived_at TEXT,
        UNIQUE (id, host)
    )
    """,
    """
    CREATE UNIQUE INDEX groups_active_name
    ON groups (host, name) WHERE archived_at IS NULL
    """,
    f"""
    CREATE TABLE members (
        id INTEGER PRIMARY KEY,
        group_id INTEGER NOT NULL,
        host TEXT NOT NULL,
        alias TEXT NOT NULL,
        harness TEXT NOT NULL,
        native_id TEXT NOT NULL,
        role TEXT,
        model TEXT,
        scopes TEXT NOT NULL DEFAULT '[]',
        status_note TEXT,
        handoff_note TEXT,
        checked_at TEXT,
        created_at TEXT NOT NULL DEFAULT ({NOW}),
        updated_at TEXT NOT NULL DEFAULT ({NOW}),
        archived_at TEXT,
        FOREIGN KEY (group_id, host) REFERENCES groups (id, host),
        UNIQUE (id, host)
    )
    """,
    """
    CREATE UNIQUE INDEX members_active_alias
    ON members (group_id, alias) WHERE archived_at IS NULL
    """,
    """
    CREATE UNIQUE INDEX members_active_native
    ON members (host, harness, native_id) WHERE archived_at IS NULL
    """,
    f"""
    CREATE TABLE checkins (
        id INTEGER PRIMARY KEY,
        member_id INTEGER NOT NULL REFERENCES members (id),
        status_note TEXT NOT NULL,
        handoff_note TEXT,
        created_at TEXT NOT NULL DEFAULT ({NOW})
    )
    """,
    "CREATE INDEX checkins_member ON checkins (member_id, id)",
    _DISPATCHES,
    _DISPATCHES_INDEX,
    """
    CREATE TABLE metadata_cache (
        path TEXT NOT NULL,
        mtime_ns INTEGER NOT NULL,
        size INTEGER NOT NULL,
        member_id INTEGER NOT NULL REFERENCES members (id) ON DELETE CASCADE,
        data TEXT NOT NULL,
        PRIMARY KEY (path, mtime_ns, size, member_id)
    )
    """,
    f"""
    CREATE TABLE spawn_reservations (
        group_id INTEGER NOT NULL REFERENCES groups (id) ON DELETE CASCADE,
        alias TEXT NOT NULL,
        token TEXT NOT NULL PRIMARY KEY,
        created_at TEXT NOT NULL DEFAULT ({NOW}),
        UNIQUE (group_id, alias)
    )
    """,
)
# Version 3 adds the mailbox, sender identity and lineage columns in place, so older rows keep their rowids.
_V3_COLUMNS = (
    ("dispatches", "kind", "TEXT NOT NULL DEFAULT 'task'"),
    ("dispatches", "form", "TEXT NOT NULL DEFAULT 'inline'"),
    ("dispatches", "body", "TEXT"),
    ("dispatches", "reply_to", "TEXT"),
    ("dispatches", "read_at", "TEXT"),
    ("dispatches", "wake_count", "INTEGER NOT NULL DEFAULT 0"),
    ("dispatches", "woken_at", "TEXT"),
    ("dispatches", "from_harness", "TEXT"),
    ("dispatches", "from_native_id", "TEXT"),
    ("members", "spawned_by", "INTEGER"),
)
_V3_INDEX = ("CREATE INDEX IF NOT EXISTS dispatches_mailbox "
             "ON dispatches (host, target_harness, target_native_id, form, read_at)")
# Where a front-end (Herdr, Orca) shows a session, as its own environment reported it.
_V3_LOCATIONS = f"""
    CREATE TABLE IF NOT EXISTS locations (
        host TEXT NOT NULL,
        harness TEXT NOT NULL,
        native_id TEXT NOT NULL,
        frontend TEXT NOT NULL,
        data TEXT NOT NULL,
        updated_at TEXT NOT NULL DEFAULT ({NOW}),
        PRIMARY KEY (host, harness, native_id, frontend)
    )
"""
_V3 = (tuple(f"ALTER TABLE {table} ADD COLUMN {column} {kind}" for table, column, kind in _V3_COLUMNS)
       + (_V3_INDEX, _V3_LOCATIONS))
# Version 4 adds other machines: foreign senders and addressees, outbound dispatches and the outbox.
_V4_COLUMNS = (
    # A sender on another machine: its host name and its alias reference there.
    ("dispatches", "from_host", "TEXT"),
    ("dispatches", "from_label", "TEXT"),
    # An addressee on another machine (form 'outbox'); the other machine fetches the row.
    ("dispatches", "target_host", "TEXT"),
    ("dispatches", "fetched_at", "TEXT"),
    # A dispatch to another machine (form 'remote'), and the receipt that machine returned.
    ("dispatches", "target_machine", "TEXT"),
    ("dispatches", "target_ref", "TEXT"),
    ("dispatches", "remote_dispatch_id", "TEXT"),
    ("dispatches", "remote_status", "TEXT"),
    ("dispatches", "follow", "INTEGER NOT NULL DEFAULT 0"),
    ("dispatches", "closed_at", "TEXT"),
)
_V4_INDEX = ("CREATE INDEX IF NOT EXISTS dispatches_outbox "
             "ON dispatches (host, form, target_host, fetched_at)")
_V4_MACHINES = f"""
    CREATE TABLE IF NOT EXISTS machines (
        host TEXT NOT NULL,
        name TEXT NOT NULL,
        ssh TEXT NOT NULL,
        command TEXT NOT NULL DEFAULT 'session-dns',
        remote_host TEXT,
        created_at TEXT NOT NULL DEFAULT ({NOW}),
        updated_at TEXT NOT NULL DEFAULT ({NOW}),
        PRIMARY KEY (host, name)
    )
"""
_V4 = (tuple(f"ALTER TABLE {table} ADD COLUMN {column} {kind}" for table, column, kind in _V4_COLUMNS)
       + (_V4_INDEX, _V4_MACHINES))
SCHEMA = _V2 + _V3 + _V4

ACTIVE_MEMBER = """
    SELECT m.*, g.name AS group_name
    FROM members AS m JOIN groups AS g ON g.id = m.group_id
    WHERE m.host = ? AND m.archived_at IS NULL AND g.archived_at IS NULL
"""


def _open_reader_lock(path):
    """Windows: the registry's lock file opened for a reader, or None when there is no registry to read.

    A reader makes no file where there is no registry, as on POSIX: a registry made from then on is not read
    without its lock. A writer makes the lock file before the registry, so a registry with no lock file is one a
    writer is making this instant, or one made before lock files (or copied in): the reader opens the lock file
    as a writer would and waits for its lock. A lock file it cannot open is never read past."""
    lock = str(path) + ".open-lock"
    try:
        return os.open(lock, os.O_RDONLY)
    except FileNotFoundError:
        if not os.path.exists(path):
            return None
        try:
            return os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
        except OSError as exc:
            problem = exc
    except OSError as exc:
        problem = exc
    raise Error("registry_recovery_required",
                f"Cannot open the lock file of the registry {Path(path).name} ({problem.strerror or problem}). Open "
                "the registry with a write-capable command before using read-only discovery.")


@contextmanager
def _open_close_lock(path, mode):
    # Coordinate database opens and closes, when SQLite can create or unlink
    # WAL sidecars. Lock the directory so read-only calls need no lock file.
    # Windows cannot lock a directory: a lock file beside the registry stands for it (see _open_reader_lock).
    # Yields whether the lock is held: only a Windows reader with no registry to read goes without.
    if portable.WINDOWS:
        fd = (_open_reader_lock(path) if mode == portable.LOCK_SH
              else os.open(str(path) + ".open-lock", os.O_CREAT | os.O_RDWR, 0o600))
        if fd is None:
            yield False
            return
    else:
        fd = os.open(path.parent, os.O_RDONLY)
    try:
        portable.flock(fd, mode)
        yield True
    finally:
        os.close(fd)


def _connect(path, *, uri=False):
    db = sqlite3.connect(path, isolation_level=None, timeout=5, uri=uri)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA busy_timeout=5000")
    return db


class RegistryChanged(BaseException):
    """The registry a helper process works on was removed or holds another schema version.

    A BaseException, so best-effort handlers on the way out cannot swallow it: the helper must stop.
    """

    def __init__(self, version, message):
        super().__init__(message)
        self.version = version
        self.message = message


def _file_version(path):
    """The schema version of the registry file at path, read without creating anything; None if unreadable."""
    wal, shm = Path(str(path) + "-wal"), Path(str(path) + "-shm")
    uri = path.as_uri() + "?mode=ro" + ("" if wal.exists() and shm.exists() else "&immutable=1")
    try:
        db = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            return db.execute("PRAGMA user_version").fetchone()[0]
        finally:
            db.close()
    except sqlite3.Error:
        return None


def _as_record(row):
    record = dict(row)
    record["scopes"] = json.loads(record["scopes"])
    return record


class Store:
    def __init__(self, path, host, readonly=False, upgrade=True):
        """upgrade=False is for detached helpers: never create or upgrade the file, and raise RegistryChanged
        from open, snapshot and write once the file is gone, replaced or not at SCHEMA_VERSION."""
        self.path = Path(path).expanduser().resolve()
        self.host = host
        self.readonly = readonly
        self.upgrade = upgrade
        self.version = SCHEMA_VERSION
        self._identity = None
        if not upgrade:
            self._identity = self._file_identity()
        if readonly:
            self.db = self._open_readonly()
        else:
            if upgrade:
                self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with _open_close_lock(self.path, portable.LOCK_EX):
                # SQLite derives sidecar permissions from the main database file.
                if upgrade:
                    try:
                        fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
                    except FileExistsError:
                        pass
                    else:
                        os.close(fd)
                self.db = _connect(self.path)
                try:
                    if upgrade:
                        self._migrate()
                    else:
                        self.guard()
                except BaseException:
                    self.db.close()
                    raise

    def _file_identity(self):
        try:
            stat = os.stat(self.path)
        except FileNotFoundError:
            raise RegistryChanged(None, f"The registry {self.path.name} is gone.") from None
        return stat.st_dev, stat.st_ino

    def guard(self):
        """For a helper's store: stop unless the file opened is still in place at this release's schema."""
        if self.upgrade:
            return
        if self._file_identity() != self._identity:
            version, why = _file_version(self.path), "was replaced"
        else:
            # A write-capable connection inside a transaction sees the current header; a read-only
            # snapshot does not, so it reads the file again.
            version = _file_version(self.path) if self.readonly else \
                self.db.execute("PRAGMA user_version").fetchone()[0]
            why = None if version == SCHEMA_VERSION else "changed"
        if why:
            raise RegistryChanged(version, f"The registry {self.path.name} {why} (schema version {version}).")

    def _open_readonly(self):
        if self.path.parent.is_dir():
            with _open_close_lock(self.path, portable.LOCK_SH) as locked:
                if locked and self.path.exists():
                    return self._read_existing()
        db = _connect(":memory:")
        for statement in SCHEMA:
            db.execute(statement)
        db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        db.execute("PRAGMA query_only=ON")
        return db

    def _read_existing(self):
        uri = self.path.as_uri() + "?mode=ro"
        wal = Path(str(self.path) + "-wal")
        shm = Path(str(self.path) + "-shm")
        wal_exists = wal.exists()
        shm_exists = shm.exists()
        if (wal_exists and not shm_exists and wal.stat().st_size) or (shm_exists and not wal_exists):
            raise Error(
                "registry_recovery_required",
                "Registry WAL/SHM sidecars are incomplete. Open the registry "
                "with a write-capable command to recover it before using read-only discovery.",
            )
        live_wal = wal_exists and shm_exists
        if not live_wal:
            # A closed, cleanly checkpointed WAL database can be read without creating sidecars.
            # Never use immutable mode while active WAL/SHM sidecars exist.
            uri += "&immutable=1"
        db = _connect(uri, uri=True)
        try:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (1, 2, 3, SCHEMA_VERSION):
                self._schema_error(version)
            if not self.upgrade and version != SCHEMA_VERSION:
                raise RegistryChanged(version, f"The registry {self.path.name} changed (schema version {version}).")
            if not live_wal:
                # Keep a stable snapshot after releasing the directory lock,
                # which lets other Store instances start writing again.
                db = self._snapshot(db)
        except BaseException:
            db.close()
            raise
        # Read-only commands see an older file as it is. Callers check version before using newer columns. Set only
        # once the connection is in place: a reread that fails keeps the old connection and its version.
        self.version = version
        return db

    def _snapshot(self, source):
        snapshot = _connect(":memory:")
        try:
            source.backup(snapshot)
            snapshot.execute("PRAGMA query_only=ON")
        except BaseException:
            snapshot.close()
            raise
        finally:
            source.close()
        return snapshot

    def _schema_error(self, version):
        raise Error(
            "unsupported_schema",
            f"Registry schema version {version} is unsupported",
            version=version,
        )

    def _migrate(self):
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, 1, 2, 3, SCHEMA_VERSION):
            self._schema_error(version)
        mode = self.db.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        if mode != "wal":
            raise Error("wal_unavailable", f"Could not enable SQLite WAL mode ({mode})")
        if version == SCHEMA_VERSION:
            return
        with self.write() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                for statement in SCHEMA:
                    db.execute(statement)
            elif version == 1:
                db.execute("ALTER TABLE dispatches RENAME TO dispatches_v1")
                db.execute(_DISPATCHES)
                # Preserve every receipt, including ordering, the original idempotency hash,
                # and references to members that have since been archived.
                db.execute("""
                    INSERT INTO dispatches (
                        rowid, dispatch_id, idempotency_key, host, payload_hash, from_member_id,
                        to_member_id, delivery_status, queue_id, turn_id, client_user_message_id,
                        error, created_at, updated_at, target_harness, target_native_id
                    )
                    SELECT d.rowid, d.dispatch_id, d.idempotency_key, d.host, d.payload_hash,
                        d.from_member_id, d.to_member_id, d.delivery_status, d.queue_id, d.turn_id,
                        d.client_user_message_id, d.error, d.created_at, d.updated_at, m.harness, m.native_id
                    FROM dispatches_v1 d
                    LEFT JOIN members m ON m.id = d.to_member_id AND m.host = d.host
                """)
                db.execute("DROP TABLE dispatches_v1")
                db.execute(_DISPATCHES_INDEX)
            elif version not in (2, 3, SCHEMA_VERSION):
                self._schema_error(version)
            if version in (1, 2, 3):
                # Each step skips what an earlier build already added, so one path upgrades every version.
                for table, column, kind in _V3_COLUMNS + _V4_COLUMNS:
                    if column not in {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
                for statement in (_V3_INDEX, _V3_LOCATIONS, _V4_INDEX, _V4_MACHINES):
                    db.execute(statement)
            db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    def reread(self):
        """A read-only store reads the registry again: its snapshot is taken when it opens, and a caller that waited
        for a lock after that wants the state once it holds it. A write-capable store reads the live file anyway."""
        if self.readonly:
            fresh = self._open_readonly()
            self.db.close()
            self.db = fresh

    @contextmanager
    def snapshot(self):
        if self.db.in_transaction:
            # A read-only store over a live WAL keeps one read transaction for its lifetime.
            self.guard()
            yield
            return
        self.db.execute("BEGIN")
        try:
            self.guard()
            yield
        finally:
            self.db.rollback()

    @contextmanager
    def write(self):
        if self.readonly:
            raise Error("readonly", "Registry was opened read-only")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.guard()
            yield self.db
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    @contextmanager
    def routing(self, *, membership=False, wait=True, timeout=None):
        """Pin registered routes across bridge I/O without holding a SQLite writer lock."""
        if self.readonly:
            raise Error("readonly", "Registry was opened read-only")
        lock_path = str(self.path) + ".routing-lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            mode = portable.LOCK_EX if membership else portable.LOCK_SH
            if not wait:
                try:
                    portable.flock(fd, mode | portable.LOCK_NB)
                except BlockingIOError as exc:
                    raise Error("routing_busy", "A delivery or membership update is in progress. Retry the edit.") from exc
            elif timeout is not None:
                deadline = time.monotonic() + timeout
                while True:
                    try:
                        portable.flock(fd, mode | portable.LOCK_NB)
                        break
                    except BlockingIOError as exc:
                        if time.monotonic() >= deadline:
                            raise Error("routing_busy", f"Timed out after {timeout:g} s waiting for active "
                                        "deliveries to finish. Retry the edit.") from exc
                        time.sleep(0.02)
            else:
                portable.flock(fd, mode)
            yield fd
        finally:
            os.close(fd)

    def close(self):
        if self.readonly:
            self.db.close()
        else:
            with _open_close_lock(self.path, portable.LOCK_EX):
                self.db.close()

    def group(self, name, archived=False):
        sql = "SELECT * FROM groups WHERE host = ? AND name = ?"
        if not archived:
            sql += " AND archived_at IS NULL"
        sql += " ORDER BY archived_at IS NOT NULL, id DESC LIMIT 1"
        row = self.db.execute(sql, (self.host, name)).fetchone()
        if row is None:
            raise Error("group_not_found", f"Group {name!r} was not found", group=name)
        return _as_record(row)

    def groups(self, archived=False):
        sql = "SELECT * FROM groups WHERE host = ?"
        if not archived:
            sql += " AND archived_at IS NULL"
        sql += " ORDER BY name, archived_at IS NOT NULL, id DESC"
        return [_as_record(row) for row in self.db.execute(sql, (self.host,))]

    def member_by_native(self, harness, native_id):
        row = self.db.execute(
            ACTIVE_MEMBER + " AND m.harness = ? AND m.native_id = ?",
            (self.host, harness, native_id),
        ).fetchone()
        return _as_record(row) if row else None

    def member_by_alias(self, group_id, alias):
        row = self.db.execute(
            ACTIVE_MEMBER + " AND m.group_id = ? AND m.alias = ?",
            (self.host, group_id, alias),
        ).fetchone()
        return _as_record(row) if row else None

    def members(self, group_id):
        rows = self.db.execute(
            ACTIVE_MEMBER + " AND m.group_id = ? ORDER BY m.alias",
            (self.host, group_id),
        )
        return [_as_record(row) for row in rows]
