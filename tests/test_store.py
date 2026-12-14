import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from unittest.mock import MagicMock, patch

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from session_dns.config import Config
from session_dns.models import Error
from session_dns.service import Service
from session_dns import store as store_module
from session_dns.store import _V2, _V3, SCHEMA_VERSION, Store


class StoreTests(unittest.TestCase):
    def setUp(self):
        workspace = Path(__file__).resolve().parents[1]
        parent = Path(os.environ.get("TMPDIR") or workspace / "tmp")
        if not parent.is_dir() and (workspace / ".tmp").is_dir():
            parent = workspace / ".tmp"
        parent.mkdir(exist_ok=True)
        scratch = tempfile.TemporaryDirectory(prefix="store-", dir=parent)
        self.addCleanup(scratch.cleanup)
        # Characters a SQLite URI must escape; Windows allows no "?" in a file name.
        self.path = Path(scratch.name) / ("registry %#.sqlite3" if os.name == "nt" else "registry ?#.sqlite3")

    def open(self, host="mac", readonly=False):
        store = Store(self.path, host, readonly)
        self.addCleanup(store.close)
        return store

    def test_migration_wal_and_transaction_rollback(self):
        store = self.open()
        if os.name != "nt":  # Windows keeps no POSIX modes.
            self.assertEqual(self.path.stat().st_mode & 0o077, 0)
        self.assertEqual(store.db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        self.assertEqual(store.db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(store.db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        self.assertEqual(store.db.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
        with self.assertRaisesRegex(RuntimeError, "abort"), store.write() as db:
            db.execute("INSERT INTO groups(host, name) VALUES ('mac', 'aborted')")
            raise RuntimeError("abort")
        self.assertEqual(store.groups(), [])
        with store.write() as db:
            db.execute("INSERT INTO groups(host, name) VALUES ('mac', 'kept')")
        self.assertEqual(self.open().group("kept")["scopes"], [])

    def test_unsupported_schema(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA user_version=42")
        for readonly in (False, True):
            with self.subTest(readonly=readonly), self.assertRaises(Error) as failure:
                self.open(readonly=readonly)
            self.assertEqual(failure.exception.code, "unsupported_schema")

    def test_v1_receipts_survive_migration_and_replay_without_resend(self):
        with closing(Store(self.path, "mac")) as seed, seed.write() as db:
            db.execute("INSERT INTO groups(id, host, name) VALUES (1, 'mac', 'room')")
            db.execute("""
                INSERT INTO members(id, group_id, host, alias, harness, native_id)
                VALUES (10, 1, 'mac', 'worker', 'codex', 'thread'),
                       (11, 1, 'mac', 'old', 'dsh', 'session-old')
            """)
            db.execute("UPDATE members SET archived_at='archived' WHERE id=11")
            db.execute("INSERT INTO checkins(member_id,status_note) VALUES (10,'before migration')")
            db.execute("DROP TABLE dispatches")
            db.execute("""
                CREATE TABLE dispatches (
                    dispatch_id TEXT NOT NULL PRIMARY KEY, idempotency_key TEXT NOT NULL,
                    host TEXT NOT NULL, payload_hash TEXT NOT NULL, from_member_id INTEGER,
                    to_member_id INTEGER NOT NULL, delivery_status TEXT NOT NULL, queue_id TEXT,
                    turn_id TEXT, client_user_message_id TEXT, error TEXT,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    UNIQUE (host, idempotency_key),
                    FOREIGN KEY (from_member_id, host) REFERENCES members (id, host),
                    FOREIGN KEY (to_member_id, host) REFERENCES members (id, host)
                )
            """)
            db.execute("CREATE INDEX dispatches_host_created ON dispatches(host,created_at)")
            digest = hashlib.sha256(json.dumps(["agy:caller", None, 10, "task"]).encode()).hexdigest()
            db.execute("""
                INSERT INTO dispatches VALUES
                    ('first','key','mac',?,NULL,10,'queued','q',NULL,'m',NULL,'created','updated'),
                    ('second','old','mac','hash',10,11,'unknown',NULL,NULL,'old-m','timeout','c','u')
            """, (digest,))
            db.execute("PRAGMA user_version=1")
        config = Config(str(self.path), "mac", "/unused", "/unused", "/unused")
        with closing(Service(config, self_ref="agy:caller", readonly=True)) as reader:
            self.assertEqual(reader.store.db.execute("PRAGMA user_version").fetchone()[0], 1)
            original = reader.dispatches()["dispatches"]
        with closing(Service(config, self_ref="agy:caller")) as writer:
            bridge = MagicMock(supports_send=True)
            writer.adapters["codex"] = bridge
            dispatch = writer.send("codex:thread", "task", "key")
            self.assertTrue(dispatch["deduplicated"])
            bridge.send.assert_not_called()
            self.assertEqual(writer.store.db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            migrated = writer.dispatches()["dispatches"]
            self.assertEqual([{key: row[key] for key in before} for row, before in zip(migrated, original)],
                             original)
            self.assertEqual([row["target_native_id"] for row in migrated], ["session-old", "thread"])
            self.assertEqual(writer.store.db.execute("SELECT COUNT(*) FROM checkins").fetchone()[0], 1)
            self.assertEqual(writer.store.db.execute("PRAGMA foreign_key_check").fetchall(), [])
        with closing(Service(config, self_ref="agy:caller")) as reopened:
            self.assertEqual(reopened.dispatches()["dispatches"], migrated)

    def test_schema_version_is_four(self):
        self.assertEqual(SCHEMA_VERSION, 4)
        store = self.open()
        columns = {row["name"] for row in store.db.execute("PRAGMA table_info(dispatches)")}
        self.assertLessEqual({"kind", "form", "body", "reply_to", "read_at", "wake_count", "woken_at",
                              "from_harness", "from_native_id"}, columns)
        self.assertIn("spawned_by", {row["name"] for row in store.db.execute("PRAGMA table_info(members)")})
        self.assertEqual([row["name"] for row in store.db.execute("PRAGMA table_info(locations)")],
                         ["host", "harness", "native_id", "frontend", "data", "updated_at"])
        self.assertLessEqual({"from_host", "from_label", "target_host", "fetched_at", "target_machine", "target_ref",
                              "remote_dispatch_id", "remote_status", "follow", "closed_at"},
                             {row["name"] for row in store.db.execute("PRAGMA table_info(dispatches)")})
        self.assertEqual([row["name"] for row in store.db.execute("PRAGMA table_info(machines)")],
                         ["host", "name", "ssh", "command", "remote_host", "created_at", "updated_at"])

    def test_v2_registry_reads_as_is_and_upgrades_on_first_write(self):
        with closing(sqlite3.connect(self.path)) as db:
            for statement in _V2:
                db.execute(statement)
            db.execute("INSERT INTO groups(id, host, name, scopes) VALUES (1, 'mac', 'room', '[\"/repo\"]')")
            db.execute("""
                INSERT INTO members(id, group_id, host, alias, harness, native_id)
                VALUES (10, 1, 'mac', 'lead', 'agy', 'caller'), (11, 1, 'mac', 'worker', 'codex', 'thread')
            """)
            digest = hashlib.sha256(json.dumps(["agy:caller", 10, 11, "task"]).encode()).hexdigest()
            db.execute("""
                INSERT INTO dispatches(dispatch_id, idempotency_key, host, payload_hash, from_member_id,
                    to_member_id, delivery_status, target_harness, target_native_id)
                VALUES ('old', 'key', 'mac', ?, 10, 11, 'queued', 'codex', 'thread')
            """, (digest,))
            db.execute("PRAGMA user_version=2")
            db.commit()
        config = Config(str(self.path), "mac", "/unused", "/unused", "/unused")
        with closing(Service(config, self_ref="codex:thread", readonly=True)) as reader:
            reader.view = MagicMock()
            reader.view.info.side_effect = Error("missing", "unavailable")
            self.assertEqual(reader.store.version, 2)
            self.assertEqual(reader.whoami()["self"]["unread"], 0)
            self.assertEqual(reader.status("@room")["members"][0]["unread"], 0)
            self.assertEqual(reader.check(peek=True)["messages"], [])
            received, = reader.inbox()["messages"]
            self.assertEqual((received["id"], received["from"], received["kind"], received["body"]),
                             ("old", "room/lead", "task", None))
            self.assertEqual([root["ref"] for root in reader.tree()["roots"]], ["room/lead", "room/worker"])
            self.assertEqual(reader.dispatches()["dispatches"][0]["dispatch_id"], "old")
        with closing(Service(config, self_ref="agy:caller", readonly=True)) as reader:
            self.assertEqual(reader.inbox(sent=True)["messages"][0]["to"], "room/worker")
        # A front-end location in the environment is not recorded by a read-only command.
        with patch.dict(os.environ, {"CODEX_THREAD_ID": "thread", "HERDR_PANE_ID": "w1:p1"}), \
                closing(Service(config, readonly=True)) as reader:
            reader.view = MagicMock()
            reader.view.info.side_effect = Error("missing", "unavailable")
            self.assertIsNone(reader.tree()["roots"][1]["shown"])
        self.assertEqual(self.open(readonly=True).db.execute("PRAGMA user_version").fetchone()[0], 2)
        self.assertIsNone(self.open(readonly=True).db.execute(
            "SELECT name FROM sqlite_master WHERE name='locations'").fetchone())

        with closing(Service(config, self_ref="agy:caller")) as writer:
            bridge = MagicMock(supports_send=True)
            writer.adapters["codex"] = bridge
            self.assertTrue(writer.send("worker", "task", "key")["deduplicated"])
            bridge.send.assert_not_called()
            self.assertEqual(writer.store.db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            old, = writer.dispatches()["dispatches"]
            self.assertEqual((old["kind"], old["form"], old["body"], old["read_at"], old["wake_count"]),
                             ("task", "inline", None, None, 0))
            self.assertIsNone(writer.resolve("worker")["spawned_by"])
            self.assertEqual(writer.store.db.execute("PRAGMA foreign_key_check").fetchall(), [])
            bridge.send.return_value = {"status": "queued"}
            self.assertEqual(writer.send("worker", "new task")["body"], "new task")
            self.assertEqual(writer.store.db.execute("SELECT COUNT(*) FROM locations").fetchone()[0], 0)

    def test_v3_registry_reads_as_is_and_gains_other_machines_on_first_write(self):
        with closing(sqlite3.connect(self.path)) as db:
            for statement in _V2 + _V3:
                db.execute(statement)
            db.execute("INSERT INTO groups(id, host, name, scopes) VALUES (1, 'mac', 'room', '[\"/repo\"]')")
            db.execute("INSERT INTO members(id, group_id, host, alias, harness, native_id) "
                       "VALUES (10, 1, 'mac', 'lead', 'agy', 'caller'), (11, 1, 'mac', 'worker', 'codex', 'thread')")
            db.execute("""
                INSERT INTO dispatches(dispatch_id, idempotency_key, host, payload_hash, from_member_id, to_member_id,
                    delivery_status, target_harness, target_native_id, kind, form, body, from_harness, from_native_id)
                VALUES ('mail', 'key', 'mac', 'x', 10, 11, 'stored', 'codex', 'thread', 'note', 'wake', 'fyi',
                    'agy', 'caller')
            """)
            db.execute("PRAGMA user_version=3")
            db.commit()
        config = Config(str(self.path), "mac", "/unused", "/unused", "/unused", hosts="")
        with closing(Service(config, self_ref="codex:thread", readonly=True)) as reader:
            self.assertEqual(reader.store.version, 3)
            message, = reader.inbox()["messages"]
            self.assertEqual((message["from"], message["to"], message["body"]), ("room/lead", "room/worker", "fyi"))
            self.assertEqual(reader.machine_list(), {"machines": []})
            self.assertEqual(reader.outbox("other")["messages"], [])
            self.assertEqual(reader.tree()["roots"][1]["children"], [])
        self.assertEqual(self.open(readonly=True).db.execute("PRAGMA user_version").fetchone()[0], 3)
        with closing(Service(config, self_ref="codex:thread")) as writer:
            self.assertEqual(writer.check()["messages"][0]["id"], "mail")
            self.assertEqual(writer.store.db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            row = writer.store.db.execute("SELECT * FROM dispatches WHERE dispatch_id='mail'").fetchone()
            self.assertEqual((row["from_host"], row["form"], row["follow"], row["closed_at"]), (None, "wake", 0, None))
            self.assertEqual(writer.machine_list(), {"machines": []})

    def test_a_reread_that_fails_keeps_the_old_snapshot_and_its_version(self):
        with closing(sqlite3.connect(self.path)) as db:
            for statement in _V2 + _V3:
                db.execute(statement)
            db.execute("PRAGMA user_version=3")
            db.commit()
        config = Config(str(self.path), "mac", "/unused", "/unused", "/unused", hosts="")
        with closing(Service(config, readonly=True)) as reader:
            store = reader.store
            self.assertEqual(store.version, 3)
            # Another process brings the registry to this release's schema. Checkpointed, and without the test
            # registry's -wal and -shm (some SQLite builds keep them after the last close), so the reread takes the
            # in-memory snapshot the failure is injected into.
            with closing(Store(self.path, "mac")) as writer:
                writer.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            for suffix in ("-wal", "-shm"):
                Path(str(self.path) + suffix).unlink(missing_ok=True)
            connect = store_module._connect

            def failing(path, *args, **kwargs):
                if path == ":memory:":
                    raise sqlite3.OperationalError("no memory")
                return connect(path, *args, **kwargs)
            with patch.object(store_module, "_connect", side_effect=failing):
                with self.assertRaises(sqlite3.OperationalError):
                    store.reread()
            self.assertEqual((store.version, store.db.execute("PRAGMA user_version").fetchone()[0]), (3, 3))
            self.assertEqual(reader.machine_list(), {"machines": []})
            store.reread()
            self.assertEqual((store.version, store.db.execute("PRAGMA user_version").fetchone()[0]),
                             (SCHEMA_VERSION, SCHEMA_VERSION))

    def test_readonly_missing_registry_does_not_create_parent(self):
        self.path = self.path.parent / "missing" / self.path.name
        store = self.open(readonly=True)
        self.assertEqual(store.groups(), [])
        with self.assertRaises(Error):
            with store.write():
                self.fail("read-only Store accepted a transaction")
        with self.assertRaises(sqlite3.OperationalError):
            store.db.execute("INSERT INTO groups(host, name) VALUES ('mac', 'invalid')")
        self.assertFalse(self.path.parent.exists())

    def test_readonly_checkpointed_registry_creates_no_sidecars(self):
        with closing(Store(self.path, "mac")) as writer:
            with writer.write() as db:
                db.execute("INSERT INTO groups(host, name) VALUES ('mac', 'stored')")
            writer.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        # Apple's build can keep these files around after its final checkpoint.
        for suffix in ("-wal", "-shm"):
            Path(str(self.path) + suffix).unlink(missing_ok=True)
        store = self.open(readonly=True)
        self.assertEqual(store.group("stored")["name"], "stored")
        # Windows locks no directory: the writer left the lock file that stands for it, and only that.
        beside = [Path(str(self.path) + ".open-lock")] if os.name == "nt" else []
        self.assertEqual(sorted(self.path.parent.iterdir()), sorted([self.path, *beside]))
        writer = self.open()
        with writer.write() as db:
            db.execute("INSERT INTO groups(host, name) VALUES ('mac', 'newer')")
        self.assertEqual([row["name"] for row in store.groups()], ["stored"])

    def test_readonly_observes_committed_rows_in_live_wal(self):
        writer = self.open()
        with writer.write() as db:
            db.execute("INSERT INTO groups(host, name) VALUES ('mac', 'committed')")
        reader = self.open(readonly=True)
        self.assertEqual(reader.group("committed")["name"], "committed")
        with writer.write() as db:
            db.execute("INSERT INTO groups(host, name) VALUES ('mac', 'still_pending')")
            pending_reader = self.open(readonly=True)
            self.assertEqual([group["name"] for group in pending_reader.groups()], ["committed"])
        self.assertEqual([group["name"] for group in reader.groups()], ["committed"])

    def test_readonly_recovery_and_shm_without_wal(self):
        with closing(Store(self.path, "mac")) as writer:
            with writer.write() as db:
                db.execute("INSERT INTO groups(host, name) VALUES ('mac', 'stored')")
        wal = Path(str(self.path) + "-wal")
        shm = Path(str(self.path) + "-shm")
        # Non-empty WAL without SHM must require write-capable recovery.
        shm.unlink(missing_ok=True)
        wal.write_bytes(b"non-empty-wal-frame")
        with self.assertRaises(Error) as failure:
            self.open(readonly=True)
        self.assertEqual(failure.exception.code, "registry_recovery_required")
        # Orphan -shm without -wal must never fall back to immutable=1. (Windows removes no file SQLite holds
        # open, so no orphan can be made while the writer runs.)
        if os.name != "nt":
            wal.unlink(missing_ok=True)
            writer = self.open()
            wal.unlink(missing_ok=True)
            self.assertTrue(shm.exists())
            with self.assertRaises(Error) as incomplete:
                self.open(readonly=True)
            self.assertEqual(incomplete.exception.code, "registry_recovery_required")
        else:
            writer = self.open()
        # Bounded routing timeout returns routing_busy instead of hanging.
        with writer.routing(membership=False):
            with self.assertRaises(Error) as busy:
                with self.open().routing(membership=True, timeout=0.05):
                    self.fail("routing timeout did not trigger")
            self.assertEqual(busy.exception.code, "routing_busy")

    def test_host_foreign_keys_and_active_uniqueness(self):
        store = self.open()
        with store.write() as db:
            db.execute(
                "INSERT INTO groups(id, host, name, scopes) VALUES (1, 'mac', 'room', ?)",
                ('["/repo"]',),
            )
            db.execute("INSERT INTO groups(id, host, name) VALUES (2, 'mac', 'other')")
            db.execute("INSERT INTO groups(id, host, name) VALUES (3, 'gpu-host', 'room')")
            db.execute(
                "INSERT INTO members(id, group_id, host, alias, harness, native_id) "
                "VALUES (10, 1, 'mac', 'lead', 'codex', 'thread')"
            )
            db.execute(
                "INSERT INTO members(id, group_id, host, alias, harness, native_id) "
                "VALUES (11, 3, 'gpu-host', 'lead', 'codex', 'thread')"
            )
        self.assertEqual(store.group("room")["scopes"], ["/repo"])
        self.assertEqual(store.member_by_native("codex", "thread")["group_name"], "room")
        self.assertEqual(self.open("gpu-host").member_by_native("codex", "thread")["id"], 11)
        self.assertIsNone(store.member_by_alias(3, "lead"))
        self.assertEqual(store.members(3), [])
        invalid_statements = [
            "INSERT INTO groups(host, name) VALUES ('mac', 'room')",
            (
                "INSERT INTO members(group_id, host, alias, harness, native_id) "
                "VALUES (1, 'mac', 'lead', 'dsh', 'different')"
            ),
            (
                "INSERT INTO members(group_id, host, alias, harness, native_id) "
                "VALUES (2, 'mac', 'new', 'codex', 'thread')"
            ),
            (
                "INSERT INTO members(group_id, host, alias, harness, native_id) "
                "VALUES (3, 'mac', 'new', 'codex', 'different')"
            ),
            (
                "INSERT INTO dispatches(dispatch_id, idempotency_key, host, payload_hash, "
                "from_member_id, to_member_id, delivery_status, target_harness, target_native_id) "
                "VALUES ('dispatch', 'key', 'mac', 'hash', 10, 11, 'queued', 'codex', 'thread')"
            ),
        ]
        for sql in invalid_statements:
            with self.subTest(sql=sql), store.write() as db:
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute(sql)
        with store.write() as db:
            db.execute("UPDATE groups SET archived_at='archived' WHERE id=1")
            db.execute("UPDATE members SET archived_at='archived' WHERE id=10")
            db.execute("INSERT INTO groups(id, host, name) VALUES (4, 'mac', 'room')")
            db.execute(
                "INSERT INTO members(group_id, host, alias, harness, native_id) "
                "VALUES (4, 'mac', 'lead', 'codex', 'thread')"
            )
        self.assertEqual(store.group("room")["id"], 4)
        self.assertEqual(len(store.groups(archived=True)), 3)
        self.assertEqual(store.member_by_native("codex", "thread")["group_id"], 4)

    def test_concurrent_creation_and_write(self):
        barrier = Barrier(4)

        def add_group(index):
            barrier.wait(timeout=10)
            store = Store(self.path, "mac")
            try:
                with store.write() as db:
                    db.execute(
                        "INSERT INTO groups(host, name) VALUES ('mac', ?)", (f"room-{index}",)
                    )
            finally:
                store.close()

        with ThreadPoolExecutor(max_workers=4) as executor:
            list(executor.map(add_group, range(4)))
        self.assertEqual(
            [row["name"] for row in self.open().groups()],
            ["room-0", "room-1", "room-2", "room-3"],
        )
