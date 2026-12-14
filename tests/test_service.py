import json
import os
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import ANY, MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from session_dns.config import Config
from session_dns.models import Error
from session_dns.service import Service


class ServiceTests(unittest.TestCase):
    def setUp(self):
        parent = Path(os.environ.get("TMPDIR") or ROOT / "tmp")
        parent.mkdir(exist_ok=True)
        scratch = tempfile.TemporaryDirectory(dir=parent)
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name).resolve()
        self.a = self.path / "a"
        self.b = self.path / "b"
        self.a.mkdir()
        self.b.mkdir()
        self.config = Config(str(self.path / "db"), "test", "/missing/view", "/missing/bridge", "/missing/sock")
        self.service = self.open()
        self.service.group_create("a", [self.a])
        self.service.group_create("b", [self.b])
        self.lead = self.service.join("a/lead", role="lead", note="ready")
        self.worker = self.service.join("a/worker", "codex:worker")
        self.service.join("b/worker", "codex:foreign")
        self.bridge = MagicMock(supports_spawn=True, supports_send=True)
        self.bridge.send.return_value = {"status": "queued", "queue_id": "q", "clientUserMessageId": "m"}
        self.bridge.spawn.return_value = {"status": "created", "threadId": "new-id"}
        self.service.adapters["codex"] = self.bridge
        self.service.view = MagicMock()
        self.service.view.info.side_effect = Error("missing", "Transcript unavailable.")

    def open(self, caller="agy:lead"):
        service = Service(self.config, self_ref=caller)
        self.addCleanup(service.close)
        return service

    def error(self, code, method, *args, **kwargs):
        with self.assertRaises(Error) as ctx:
            method(*args, **kwargs)
        self.assertEqual(ctx.exception.code, code)
        return ctx.exception.details

    def test_status_reads_transcripts_side_by_side(self):
        """Each member's transcript facts cost two session-view runs. A command that shows several members
        fetches them at once, uses each result once, and keeps one member's failure to that member."""
        for alias in ("w2", "w3", "w4"):
            self.service.join(f"a/{alias}", f"codex:{alias}")
        both_running, calls = Event(), []
        records = {}

        def info(target, scope=None):
            calls.append(("info", target))
            if len({t for kind, t in calls if kind == "info"}) > 1:
                both_running.set()
            if target == "codex:w3":
                raise Error("session_not_found", "No such session.")
            # Fails unless another member's fetch started while this one was still waiting.
            self.assertTrue(both_running.wait(10), "fetches ran one after another")
            record = self.path / (target.replace(":", "-") + ".jsonl")
            record.write_text("x", encoding="utf-8")
            records[target] = record
            return {"path": str(record), "last_time": "2026-12-14T00:00:00Z", "cwd": str(self.a)}

        def read(target, last=None, scope=None):
            calls.append(("read", target))
            return {"path": str(records[target]), "messages": [{"text": f"last words of {target}"}]}

        self.service.view.info.side_effect = info
        self.service.view.read.side_effect = read
        cards = {card["alias"]: card for card in self.service.status("@a")["members"]}
        self.assertEqual(cards["worker"]["snippet"], "last words of codex:worker")
        self.assertEqual(cards["w4"]["snippet"], "last words of codex:w4")
        self.assertEqual(cards["w3"]["reason"], "No such session.")
        self.assertIsNone(cards["w3"]["snippet"])
        fetched = sorted(target for kind, target in calls if kind == "info")
        self.assertEqual(fetched, ["agy:lead", "codex:w2", "codex:w3", "codex:w4", "codex:worker"])
        self.assertEqual(self.service._fetched, {})
        # What was fetched is cached like a fetch made in turn: a second look within the minute reads nothing,
        # except for the member whose fetch failed.
        calls.clear()
        self.service.status("@a")
        self.assertEqual(calls, [("info", "codex:w3")])

    def test_routing_alias_and_history(self):
        self.assertEqual(self.service.resolve("worker")["id"], self.worker["id"])
        other = self.open("agy:unknown")
        details = self.error("ambiguous_alias", other.resolve, "worker")
        self.assertEqual(details["candidates"], ["a/worker", "b/worker"])
        self.error("alias_exists", self.service.join, "a/worker", "codex:new")
        self.error("already_registered", self.service.join, "b/x", "codex:worker")
        self.service.join("b/x", "codex:worker", move=True)
        self.error("member_not_found", self.service.resolve, "a/worker")
        replacement = self.service.join("b/x", "kimi:other", replace=True)
        self.assertNotEqual(replacement["id"], self.worker["id"])
        self.service.checkin("done", "next step")
        self.assertEqual(self.service.whoami()["self"]["handoff_note"], "next step")
        self.assertEqual(self.service.store.db.execute("SELECT COUNT(*) FROM checkins").fetchone()[0], 2)
        self.service.group_archive("b")
        self.assertIsNone(self.service.send("codex:foreign", "one-off")["to_member_id"])
        self.assertIsNone(self.service.resolve("kimi:other")["id"])
        self.assertNotEqual(self.service.group_create("b", [self.b])["id"], replacement["group_id"])

    def test_group_updates_narrow_scope_and_wrong_room(self):
        sub = self.a / "docs"
        self.service.join("a/writer", "dsh:writer", scopes=[sub])
        self.error("invalid_scope", self.service.group_update, "a", scopes=[self.b])
        self.assertEqual(self.service.group_show("a")["group"]["scopes"], [str(self.a)])
        self.service.group_update("a", description="new description")
        result = self.service.check_scope([self.b])
        self.assertEqual(result["verdict"], "outside_scope_known_group")
        self.assertEqual(result["matches"][0]["teammates"][0]["alias"], "worker")
        self.assertEqual(self.open("agy:unknown").check_scope([self.a])["verdict"], "unregistered_self")

    def test_scope_uses_one_membership_snapshot(self):
        other = self.open("agy:foreign-self")
        other.join("b/guest")
        current_groups = other.store.groups
        def interleave():
            old = current_groups()
            self.service.group_update("a", scopes=[self.path / "new"])
            self.service.join("a/guest", "agy:foreign-self", move=True)
            return old
        with patch.object(other.store, "groups", side_effect=interleave):
            self.assertEqual(other.check_scope([self.a])["verdict"], "outside_scope_known_group")
        self.assertEqual(other.check_scope([self.a])["verdict"], "outside_scope_unknown")

    def assertInline(self, send, target, text, dispatch_id, sender):
        """One inline task: the text after the header that tells the target whom to answer and how."""
        send.assert_called_once_with(target, ANY, routing_fd=ANY)
        self.assertEqual(send.call_args.args[1], (
            f"[session-dns] task {dispatch_id} from {sender}. Answer: session-dns reply {dispatch_id} '<text>'. "
            f"When finished: session-dns report --done '<summary>'.\n\n{text}"))

    def test_dedup_cross_group_and_unsupported(self):
        self.error("cross_group", self.service.send, "b/worker", "task")
        self.error("cross_group", self.service.send, "codex:foreign", "task")
        self.service.join("a/reader", "kimi:reader")
        self.error("unsupported_send", self.service.send, "a/reader", "task")
        self.error("unsupported_spawn", self.service.spawn, "a/test", harness="kimi")
        self.assertEqual(self.service.dispatches()["dispatches"], [])
        first = self.service.send("b/worker", "task", "milestone", cross_group=True)
        again = self.service.send("codex:foreign", "task", "milestone", cross_group=True)
        self.assertEqual(again["dispatch_id"], first["dispatch_id"])
        self.assertTrue(again["deduplicated"])
        self.error("idempotency_conflict", self.service.send, "worker", "task", "milestone")
        self.assertInline(self.bridge.send, "foreign", "task", first["dispatch_id"], "a/lead")

    def test_unregistered_native_delivery_deduplicates_normalized_target(self):
        native_id = "12345678-abcd-1234-1234-123456789abc"
        first = self.service.send(f"codex://threads/{native_id.upper()}", "task", "direct")
        self.assertIsNone(first["to_member_id"])
        self.assertEqual(first["from_member_id"], self.lead["id"])
        self.assertEqual((first["target_harness"], first["target_native_id"]), ("codex", native_id))
        again = self.service.send(f"codex:{native_id}", "task", "direct")
        self.assertTrue(again["deduplicated"])
        self.assertEqual(again["dispatch_id"], first["dispatch_id"])
        self.assertEqual(self.open().dispatches()["dispatches"], [first])
        self.error("idempotency_conflict", self.service.send, "codex:other", "task", "direct")
        self.error("unsupported_send", self.service.send, "kimi:unregistered", "task")
        self.assertIsNone(self.service.resolve(f"codex:{native_id}")["id"])
        self.service.join("b/direct", f"codex:{native_id}")
        self.error("cross_group", self.service.send, f"codex://threads/{native_id}", "task", "direct")
        self.error("idempotency_conflict", self.service.send, f"codex:{native_id}", "task", "direct",
                   cross_group=True)
        self.assertInline(self.bridge.send, native_id, "task", first["dispatch_id"], "a/lead")

    def test_unregistered_dsh_crash_leaves_pending_receipt_without_a_room(self):
        session = self.open("dsh:unregistered")
        dsh = MagicMock(supports_send=True)
        session.adapters["dsh"] = dsh
        dsh.send.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            session.send("dsh:direct", "task", "crash")
        receipt, = session.dispatches()["dispatches"]
        self.assertEqual((receipt["target_harness"], receipt["target_native_id"]), ("dsh", "session-direct"))
        self.assertIsNone(receipt["from_member_id"])
        self.assertIsNone(receipt["to_member_id"])
        self.assertEqual(receipt["delivery_status"], "pending")
        self.error("dispatch_already_attempted", session.send, "dsh:session-direct", "task", "crash")
        self.assertInline(dsh.send, "session-direct", "task", receipt["dispatch_id"], "dsh:session-unregistered")

    def test_send_wait_pins_native_target_if_alias_was_replaced(self):
        wait = self.service.wait
        self.bridge.probe.return_value = {"state": "live:idle", "source": "test", "reason": "settled"}

        def replace_then_wait(*args, **kwargs):
            self.open().join("a/worker", "codex:replacement", replace=True)
            return wait(*args, **kwargs)

        with patch.object(self.service, "wait", side_effect=replace_then_wait), patch(
            "session_dns.service._WAIT_DISPATCH_START_GRACE", 0.0,
        ):
            receipt = self.service.send("worker", "task", wait=True)
        self.bridge.probe.assert_called_once_with("worker")
        self.assertEqual(receipt["wait"]["settled"], ["codex:worker"])

    def test_concurrent_dispatch_and_rebinding(self):
        entered, release = Event(), Event()
        def deliver(target, prompt, *, routing_fd):
            entered.set()
            self.assertTrue(release.wait(4))
            return {"status": "queued", "queue_id": "q", "clientUserMessageId": "m"}
        self.bridge.send.side_effect = deliver
        def first():
            own = Service(self.config, self_ref="agy:lead")
            own.adapters["codex"] = self.bridge
            try:
                return own.send("worker", "go", "key")
            finally:
                own.close()
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(first)
            try:
                self.assertTrue(entered.wait(4))
                self.error("dispatch_already_attempted", self.service.send, "worker", "go", "key")
                # A membership change waits for the delivery, here only briefly.
                with patch.dict(os.environ, {"SESSION_DNS_ROUTING_WAIT": "0.1"}):
                    self.error("routing_busy", self.service.join, "b/moved", "codex:worker", move=True)
                    self.error("routing_busy", self.service.group_archive, "a")
                self.assertEqual(self.service.checkin("in progress")["status_note"], "in progress")
            finally:
                release.set()
            receipt = future.result(timeout=5)
        self.service.join("b/moved", "codex:worker", move=True)
        self.assertEqual(receipt["to_member_id"], self.worker["id"])
        self.assertInline(self.bridge.send, "worker", "go", receipt["dispatch_id"], "a/lead")

    def test_membership_changes_wait_for_deliveries_in_progress(self):
        def hold(seconds):
            other = Service(self.config, self_ref="agy:lead")
            try:
                with other.store.routing():
                    held.set()
                    time.sleep(seconds)
            finally:
                other.close()
        for change in (lambda: self.service.join("a/extra", "codex:extra"),
                       lambda: self.service.set_parent("extra", "lead"),
                       lambda: self.service.leave("extra")):
            held = Event()
            with ThreadPoolExecutor(1) as pool:
                pool.submit(hold, 0.4)
                self.assertTrue(held.wait(4))
                started = time.monotonic()
                change()
                self.assertGreater(time.monotonic() - started, 0.2)
        # The wait is bounded; 0 fails at once, as before.
        for wait in ("0.1", "0"):
            held = Event()
            with ThreadPoolExecutor(1) as pool, patch.dict(os.environ, {"SESSION_DNS_ROUTING_WAIT": wait}):
                pool.submit(hold, 0.6)
                self.assertTrue(held.wait(4))
                started = time.monotonic()
                self.error("routing_busy", self.service.join, "a/extra", "codex:extra")
                self.assertLess(time.monotonic() - started, 0.5)

    def test_a_spawn_that_cannot_register_says_how_to_claim_the_session(self):
        held, release = Event(), Event()
        def busy():
            other = Service(self.config, self_ref="agy:lead")
            try:
                with other.store.routing():
                    held.set()
                    release.wait(10)
            finally:
                other.close()
        with ThreadPoolExecutor(1) as pool, patch.dict(os.environ, {"SESSION_DNS_ROUTING_WAIT": "0.1"}):
            pool.submit(busy)
            self.assertTrue(held.wait(4))
            try:
                failure = self.error("spawn_registration_failed", self.service.spawn, "a/new", role="Fixer",
                                     model="m1", prompt="go", notify=False)
            finally:
                release.set()
        join = f"session-dns join a/new codex:new-id --role Fixer --model m1 --parent a/lead"
        self.assertEqual(failure["claim"], [join])
        self.bridge.send.assert_not_called()
        # The reservation is released, so the one command is enough.
        self.assertEqual(self.service.group_show("a")["reservations"], [])
        claimed = self.service.join("a/new", "codex:new-id", role="Fixer", model="m1", parent="a/lead")
        self.assertEqual(claimed["spawned_by"], self.lead["id"])
        # A parent in another room is claimed with --cross-group.
        self.bridge.spawn.return_value = {"status": "created", "threadId": "other-id"}
        held.clear()
        release.clear()
        with ThreadPoolExecutor(1) as pool, patch.dict(os.environ, {"SESSION_DNS_ROUTING_WAIT": "0"}):
            pool.submit(busy)
            self.assertTrue(held.wait(4))
            try:
                failure = self.error("spawn_registration_failed", self.service.spawn, "b/new", parent="a/lead",
                                     cross_group=True, notify=False)
            finally:
                release.set()
        self.assertEqual(failure["claim"], ["session-dns join b/new codex:other-id --parent a/lead --cross-group"])

    def test_uncertain_dispatch_preserves_ids(self):
        self.bridge.send.side_effect = Error("timeout", "no ack", unconfirmed=True, receipt={"clientUserMessageId": "m"})
        details = self.error("timeout", self.service.send, "worker", "task", "retry")
        self.assertEqual(details["dispatch"]["delivery_status"], "unknown")
        self.assertEqual(details["dispatch"]["client_user_message_id"], "m")
        self.error("dispatch_already_attempted", self.open().send, "worker", "task", "retry")
        self.bridge.send.assert_called_once()

    def test_spawn_commits_before_dispatch_and_keeps_failed_member(self):
        # The worker a failed spawn starts is not what this test checks; one left running keeps its log open past
        # the cleanup on Windows.
        detach = patch.object(Service, "_detach", return_value={"status": "started"})
        detach.start()
        self.addCleanup(detach.stop)
        observed = []
        def send(target, text, *, routing_fd):
            peer = self.open()
            observed.append(peer.resolve("a/new")["native_id"])
            self.assertIn("Room a/new", text)
            self.assertIn("lead (lead)", text)
            self.assertTrue(text.endswith("first task"))
            self.assertEqual(peer.dispatches()["dispatches"][0]["delivery_status"], "pending")
            raise Error("timeout", "unknown", unconfirmed=True)
        self.bridge.send.side_effect = send
        failure = self.error("timeout", self.service.spawn, "a/new", prompt="first task", model="chosen")
        self.assertEqual(observed, ["new-id"])
        self.assertEqual(self.open().resolve("a/new"), failure["member"])
        self.bridge.spawn.assert_called_once_with(str(self.a), model="chosen", effort=None, name="a/new")
        self.assertEqual(self.service.group_show("a")["reservations"], [])

    def test_spawn_contention_and_recovery(self):
        class ProcessDeath(BaseException):
            pass
        def crash(*args, **kwargs):
            observer = self.open()
            for method, args in [(observer.spawn, ("a/new",)), (observer.join, ("a/new", "agy:x")),
                                 (observer.group_archive, ("a",))]:
                self.error("spawn_reserved", method, *args)
            raise ProcessDeath()
        self.bridge.spawn.side_effect = crash
        with self.assertRaises(ProcessDeath):
            self.service.spawn("a/new", prompt="go")
        outstanding = self.service.group_show("a")["reservations"]
        self.assertEqual(len(outstanding), 1)
        self.error("reservation_not_found", self.service.spawn_cancel, "a/new", "stale-token")
        self.service.spawn_cancel("a/new", outstanding[0]["token"])
        self.bridge.spawn.side_effect = Error("bridge_failed", "refused")
        self.error("bridge_failed", self.service.spawn, "a/worker", replace=True)
        self.assertEqual(self.service.resolve("worker"), self.worker)
        self.assertEqual(self.service.group_show("a")["reservations"], [])
        self.bridge.send.assert_not_called()

    def test_guard_before_external_creation(self):
        self.error("invalid_cwd", self.service.spawn, "a/new", cwd=self.b)
        self.error("alias_exists", self.service.spawn, "a/worker")
        self.error("cross_group", self.service.spawn, "b/new", prompt="go")
        self.bridge.spawn.assert_not_called()
        self.bridge.spawn.side_effect = Error("lost", "no ack", unconfirmed=True)
        details = self.error("lost", self.service.spawn, "a/new")
        self.assertEqual(self.service.group_show("a")["reservations"][0]["token"], details["reservation"])

    def test_snapshot_cache_and_probe_fallback(self):
        log = self.path / "log"
        log.write_text("one")
        view = self.service.view
        view.info.side_effect = None
        view.info.return_value = {"path": str(log), "last_time": int(time.time() * 1000)}
        view.read.return_value = {"path": str(log), "messages": [{"text": "latest"}]}
        self.bridge.probe.return_value = {"state": "unknown", "source": "socket", "reason": "unavailable"}
        def status(live=False):
            return self.service.status("worker", live=live)["members"][0]
        self.assertEqual(status()["state"], "recent")
        self.assertEqual(status(True)["snippet"], "latest")
        view.info.assert_called_once()
        self.bridge.probe.return_value = {"state": "live:idle", "source": "socket", "reason": "idle"}
        self.assertEqual(status(True)["state"], "live:idle")
        log.write_text("new content")
        view.info.return_value["last_time"] = 1
        self.assertEqual(status()["state"], "unknown")
        self.assertEqual(view.info.call_count, 2)

    def test_claude_member_reads_history_without_cache_or_delivery(self):
        native = "02345678-1234-1234-1234-123456789abc"
        target = f"claude:{native}"
        member = self.service.join("a/claude", target.upper().replace("CLAUDE", "claude"))
        self.assertEqual((member["harness"], member["native_id"]), ("claude", native))
        self.error("invalid_target", self.service.join, "a/bad", "claude:abc")
        view = self.service.view
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
        view.read.return_value = {"last_time": stamp, "messages": [{"text": "latest  reply"}]}
        for _ in range(2):
            card = self.service.status("claude", live=True)["members"][0]
            self.assertEqual((card["state"], card["snippet"]), ("recent", "latest reply"))
            self.assertEqual(card["probe"]["state"], "unknown")
        # Each card reads the transcript again and leaves no text in the registry.
        self.assertEqual(view.read.call_args_list, [((target,), {"last": 1})] * 2)
        view.info.assert_not_called()
        self.assertEqual(self.service.store.db.execute("SELECT COUNT(*) FROM metadata_cache").fetchone()[0], 0)
        view.read.return_value = {"last_time": None, "messages": []}
        self.assertIsNone(self.service.status("claude")["members"][0]["snippet"])
        view.read.side_effect = Error("session_not_found", "No local main transcript for this Claude UUID.")
        self.assertIn("No local main transcript", self.service.status("claude")["members"][0]["reason"])

        self.error("unsupported_send", self.service.send, "claude", "task")
        self.error("unsupported_send", self.service.send, f"claude:{native[:-1]}0", "task")
        self.error("unsupported_wait", self.service.wait, ["claude"])
        # Claude Code sessions can be created; this service has no claude executable, and keeps no reservation.
        self.error("bridge_unavailable", self.service.spawn, "a/new", harness="claude")
        self.assertEqual(self.service.store.db.execute("SELECT COUNT(*) FROM spawn_reservations").fetchone()[0], 0)
        self.assertEqual(self.service.store.db.execute("SELECT COUNT(*) FROM dispatches").fetchone()[0], 0)

    def test_claude_caller_scope_and_page_continuation(self):
        native = "02345678-1234-1234-1234-123456789abc"
        caller = self.open(f"claude:{native}")
        caller.join("a/claude")
        caller.view = view = MagicMock()
        view.info.side_effect = Error("missing", "Transcript unavailable.")
        self.assertEqual(caller.whoami()["self"]["alias"], "claude")
        view.page.return_value = {"harness": "codex", "session": "worker", "messages": [], "has_more": False}
        caller.read("worker", last=2)
        view.page.assert_called_with("codex:worker", scope=f"manual:dns-claude-{native}", last=2)
        # A Claude Code page is read in this process and checked against the snapshot it continues.
        info = {"harness": "claude", "session": native, "snapshot_sha256": "other", "last_time": None}
        with patch("session_dns.reading.claude.history", return_value=(info, [])):
            self.error("snapshot_changed", caller.read, "claude", offset=256, snapshot="digest")
        caller.search("claude", "needle", budget=512)
        view.search.assert_called_with(f"claude:{native}", "needle", scope=ANY, budget=512)
        view.search.reset_mock()
        self.error("invalid_argument", caller.search, "@a", "needle", offset=256)
        view.search.assert_not_called()

    def test_suggest_no_registry_side_effects_and_partial_search(self):
        db = self.path / "missing" / "db"
        svc = Service(Config(str(db), "test", "view", "bridge", "sock"), self_ref="agy:lead")
        svc.view = self.service.view
        svc.view.find.return_value = {
            "candidates": [
                {"harness": "codex", "session": "x", "cwd": str(self.a), "path": "/p/old.jsonl"},
                {"harness": "codex", "session": "x", "cwd": str(self.a), "path": "/p/head.jsonl"},
            ],
            "lineage": {"groups": [{"session": "x", "candidate_heads": ["/p/head.jsonl"]}]},
        }
        suggested = svc.suggest("a", self.a)["sessions"]
        self.assertEqual(len(suggested), 1)
        self.assertEqual(suggested[0]["path"], "/p/head.jsonl")
        self.assertFalse(db.parent.exists())
        # Auto-derived empty query (e.g. cwd="/") skips session-view find cleanly.
        svc.view.find.reset_mock()
        root_result = svc.suggest(cwd="/")
        self.assertEqual(root_result["sessions"], [])
        self.assertTrue(root_result["discovery_complete"])
        self.assertEqual(root_result["warnings"], [])
        svc.view.find.assert_not_called()
        # Auto-discovery merges --cwd discovery with title search and deduplicates.
        svc.view.find.side_effect = [
            {"candidates": [{"harness": "dsh", "session": "session-1", "cwd": str(self.a), "path": "/dsh/1"}]},
            {"candidates": [
                {"harness": "dsh", "session": "session-1", "cwd": str(self.a), "path": "/dsh/1"},
                {"harness": "agy", "session": "conv-1", "cwd": None, "path": "/agy/1", "title": "a notes"},
            ]},
        ]
        with patch("session_dns.service.scope.repo_root", return_value=None):
            merged = svc.suggest(cwd=self.a)["sessions"]
        self.assertEqual([(s["harness"], s["session"]) for s in merged], [("dsh", "session-1"), ("agy", "conv-1")])
        self.assertEqual(svc.view.find.call_args_list[0].kwargs["cwd"], str(self.a))
        self.assertEqual(svc.view.find.call_args_list[1].args, ("a",))
        svc.view.find.side_effect = None
        self.service.view.search.side_effect = [Error("missing", "gone"), {"matches": []}]
        result = self.service.search("@a", "look")["results"]
        self.assertEqual([r["alias"] for r in result], ["lead", "worker"])
        self.assertIn("error", result[0])
        self.assertEqual(result[1]["result"], {"matches": []})
        self.service.view.page.return_value = {"messages": [], "has_more": False}
        self.service.read("worker", 2)
        self.service.view.page.assert_called_with("codex:worker", scope="agy:lead", last=2)

    def test_suggest_reports_truncation_independently_from_failed_stages(self):
        self.service.view.find.return_value = {
            "candidates": [{"harness": "codex", "session": "worker", "path": "/p"}],
            "truncated": True,
        }
        result = self.service.suggest("topic")
        self.assertEqual(result["sessions"], [])  # Registered sessions stay filtered.
        self.assertTrue(result["truncated"])
        self.assertFalse(result["discovery_complete"])
        self.assertEqual(result["warnings"], [])

    def test_suggest_partial_pages_and_shared_budget(self):
        page = {"candidates": [{"harness": "agy", "session": "peer", "path": "/p"}]}
        for errors, stage in (([page, Error("session_view_timeout", "private")], "query"),
                              ([Error("session_view_invalid_output", "private"), page], "cwd")):
            with self.subTest(stage=stage), patch("session_dns.service.time.monotonic", side_effect=[10, 11, 13]):
                find = self.service.view.find
                find.reset_mock()
                find.side_effect = errors
                with patch("session_dns.service.scope.repo_root", return_value=None):
                    result = self.service.suggest(cwd=self.a, timeout=6)
                self.assertEqual([call.kwargs["timeout"] for call in find.call_args_list], [5, 3])
                self.assertEqual([s["session"] for s in result["sessions"]], ["peer"])
                self.assertEqual([g["name"] for g in result["groups"]], ["a"])
                self.assertFalse(result["discovery_complete"])
                self.assertFalse(result["truncated"])
                self.assertEqual([w["stage"] for w in result["warnings"]], [stage])
                self.assertNotIn("private", json.dumps(result["warnings"]))

    def test_suggest_skips_stage_after_deadline(self):
        self.service.view.find.side_effect = Error("session_view_timeout", "private")
        # Isolate the discovery clock from git's own subprocess timeout.
        with patch("session_dns.service.scope.repo_root", return_value=None), \
             patch("session_dns.service.time.monotonic", side_effect=[10, 10, 25]):
            result = self.service.suggest(cwd=self.a)
        self.service.view.find.assert_called_once_with(None, cwd=str(self.a), timeout=15)
        self.assertEqual([(w["stage"], w["code"]) for w in result["warnings"]],
                         [("cwd", "session_view_timeout"), ("query", "budget_exhausted")])
        self.assertFalse(result["discovery_complete"])

    def test_suggest_subagent_fallback_shares_budget_and_preserves_stages(self):
        unsupported = Error("include_subagents_unsupported", "private")
        page = {"candidates": [{"harness": "codex", "session": "peer", "path": "/p"}]}
        find = self.service.view.find
        find.side_effect = [unsupported, page, unsupported]
        with patch("session_dns.service.scope.repo_root", return_value=None), \
             patch("session_dns.service.time.monotonic", side_effect=[10, 11, 12, 13, 15]):
            result = self.service.suggest(cwd=self.a, timeout=5, include_subagents=True)

        self.assertEqual([(c.args, c.kwargs) for c in find.call_args_list], [
            ((None,), {"cwd": str(self.a), "timeout": 4, "include_subagents": True}),
            ((None,), {"cwd": str(self.a), "timeout": 3}),
            (("a",), {"cwd": None, "timeout": 2, "include_subagents": True}),
        ])
        self.assertEqual([s["session"] for s in result["sessions"]], ["peer"])
        self.assertEqual([(w["stage"], w["code"]) for w in result["warnings"]], [
            ("cwd", "include_subagents_unsupported"), ("query", "include_subagents_unsupported"),
            ("query", "budget_exhausted"),
        ])
        self.assertFalse(result["discovery_complete"])

    def test_suggest_a_separate_legacy_cwd_rejection_falls_back_to_query(self):
        unsupported = Error("include_subagents_unsupported", "private")
        cwd_error = Error("session_view_failed", "private", session_view_error="ARGUMENT")
        find = self.service.view.find
        find.side_effect = [unsupported, cwd_error, unsupported, {"candidates": []}]
        result = self.service.suggest("topic", self.a, include_subagents=True)
        self.assertEqual([(c.kwargs["cwd"], c.kwargs.get("include_subagents")) for c in find.call_args_list], [
            (str(self.a), True), (str(self.a), None), (None, True), (None, None),
        ])
        self.assertEqual([(w["stage"], w["code"]) for w in result["warnings"]], [
            ("query_cwd", "include_subagents_unsupported"), ("query_cwd", "cwd_unsupported"),
            ("query", "include_subagents_unsupported"),
        ])

    def test_suggest_legacy_fallback_and_strict_directory_on_other_failures(self):
        old = Error("session_view_failed", "private", session_view_error="ARGUMENT")
        page = {"candidates": [{"harness": "codex", "session": "elsewhere", "cwd": str(self.b), "path": "/p"}]}
        for query, stage in [(None, "cwd"), ("topic", "query_cwd")]:
            with self.subTest(stage=stage):
                self.service.view.find.side_effect = [old, page]
                result = self.service.suggest(query, self.a)
                self.assertEqual([s["session"] for s in result["sessions"]], ["elsewhere"])
                warning, = result["warnings"]
                self.assertEqual((warning["stage"], warning["code"]), (stage, "cwd_unsupported"))
                if query:
                    self.assertIn("outside", warning["message"])
                self.assertFalse(result["discovery_complete"])
        self.service.view.find.reset_mock()
        self.service.view.find.side_effect = Error("session_view_timeout", "private")
        result = self.service.suggest("topic", self.a)
        self.assertEqual(self.service.view.find.call_count, 1)
        self.assertFalse(result["discovery_complete"])

    def test_suggest_preserves_failures_outside_discovery(self):
        for error in [Error("unknown_bug", "internal"), RuntimeError("internal")]:
            self.service.view.find.side_effect = error
            with self.assertRaises(type(error)):
                self.service.suggest("topic")
        self.service.view.find.side_effect = Error("session_view_failed", "private", session_view_error="EMPTY_QUERY")
        self.error("invalid_argument", self.service.suggest, "upstream-rejected-selector")
        for timeout in (1e8, 10**400):
            self.error("invalid_timeout", self.service.suggest, timeout=timeout)

    def test_suggest_warns_when_directory_name_looks_like_option(self):
        directory = self.a / "--option"
        directory.mkdir()
        self.service.view.find.return_value = {"candidates": []}
        with patch("session_dns.service.scope.repo_root", return_value=None):
            result = self.service.suggest(cwd=directory)
        self.assertEqual([g["name"] for g in result["groups"]], ["a"])
        self.assertFalse(result["discovery_complete"])
        self.assertEqual([(w["stage"], w["code"]) for w in result["warnings"]], [("query", "query_skipped")])
        self.service.view.find.assert_called_once_with(None, cwd=str(directory), timeout=ANY)

    def test_py39_variable_precision_timestamps_and_dispatches_limit(self):
        from session_dns.service import _activity
        self.assertIsNone(_activity(True))
        self.assertIsNotNone(_activity("2026-11-25T10:00:00.5Z"))
        self.assertIsNotNone(_activity("2026-11-25T10:00:00.123456789Z"))
        self.error("no_changes", self.service.group_update, "a")
        self.service.send("worker", "m1", "k1")
        self.service.send("worker", "m2", "k2")
        self.assertEqual(len(self.service.dispatches(limit=1)["dispatches"]), 1)
        self.error("invalid_limit", self.service.dispatches, 0)

    def test_snippet_strips_agy_request_wrapper_tags(self):
        from session_dns.service import _clean_snippet
        wrapped = (
            "<CONTEXT_SUMMARY>\nold summary\n</CONTEXT_SUMMARY>"
            "<USER_REQUEST>\n帮我检查一下 data-foundation\n</USER_REQUEST>\n"
            "<ADDITIONAL_METADATA>\nThe current local time is: 2026-11-27\n</ADDITIONAL_METADATA>"
        )
        self.assertEqual(_clean_snippet(wrapped), "帮我检查一下 data-foundation")
        self.assertEqual(_clean_snippet("<USER_REQUEST>\nunclosed prompt"), "unclosed prompt")
        self.assertEqual(_clean_snippet("plain assistant reply"), "plain assistant reply")

    def test_wait_all_any_room_skip_self_and_refreshes_checkin(self):
        self.service.join("a/second", "codex:second")
        peer = self.open("codex:worker")
        calls = {"worker": 0, "second": 0}
        def probe(native_id):
            calls[native_id] += 1
            if native_id == "worker":
                if calls[native_id] == 1:
                    return {"state": "live:running", "source": "codex.app-server", "reason": "active"}
                peer.checkin("worker finished", "read report")
                return {"state": "live:idle", "source": "codex.app-server", "reason": "idle"}
            return {"state": "live:running", "source": "codex.app-server", "reason": "still running"}
        self.bridge.probe.side_effect = probe

        any_result = self.service.wait(["@a"], mode="any", timeout=5.0, interval=0.01)
        self.assertFalse(any_result["timed_out"])
        self.assertEqual(any_result["settled"], ["a/worker"])
        self.assertEqual(any_result["pending"], ["a/second"])
        worker_card = next(m for m in any_result["members"] if m["alias"] == "worker")
        self.assertEqual(worker_card["status_note"], "worker finished")
        self.assertEqual(worker_card["handoff_note"], "read report")

        # Waiting on all transitions second to offline and completes cleanly.
        self.bridge.probe.side_effect = lambda nid: {"state": "offline" if nid == "second" else "live:idle",
                                                     "source": "codex.app-server", "reason": "done"}
        all_result = self.service.wait(["@a"], mode="all", timeout=5.0, interval=0.01)
        self.assertFalse(all_result["timed_out"])
        self.assertEqual(all_result["settled"], ["a/second", "a/worker"])
        self.assertEqual(all_result["pending"], [])

    def test_wait_timeout_unknown_handling_and_guards(self):
        # Unsupported harness fails fast.
        self.service.join("a/kimi", "kimi:k1")
        self.error("unsupported_wait", self.service.wait, ["a/kimi"])

        # Room with only caller has no wait targets.
        only_self = self.open("codex:foreign")
        self.error("no_wait_targets", only_self.wait, ["@b"])

        # Transient unknown (<3) recovers cleanly.
        seq = iter([
            {"state": "unknown", "source": "codex.app-server", "reason": "blip 1"},
            {"state": "unknown", "source": "codex.app-server", "reason": "blip 2"},
            {"state": "live:idle", "source": "codex.app-server", "reason": "back"},
        ])
        self.bridge.probe.side_effect = lambda _: next(seq)
        ok = self.service.wait(["worker"], timeout=5.0, interval=0.01)
        self.assertFalse(ok["timed_out"])
        self.assertEqual(ok["settled"], ["a/worker"])

        # Three consecutive unknowns raise wait_probe_failed.
        self.bridge.probe.side_effect = None
        self.bridge.probe.return_value = {"state": "unknown", "source": "codex.app-server", "reason": "down"}
        self.error("wait_probe_failed", self.service.wait, ["worker"], timeout=5.0, interval=0.01)

        # Timeout returns timed_out=True and pending target.
        self.bridge.probe.return_value = {"state": "live:running", "source": "codex.app-server", "reason": "busy"}
        timed = self.service.wait(["worker"], timeout=0.04, interval=0.01)
        self.assertTrue(timed["timed_out"])
        self.assertEqual(timed["settled"], [])
        self.assertEqual(timed["pending"], ["a/worker"])

    def test_send_and_spawn_wait_release_routing_lock_and_use_start_grace(self):
        self.error("invalid_argument", self.service.spawn, "a/no-prompt", wait=True)
        # First probe sees live:idle during start grace, second sees live:running, third sees live:idle.
        states = iter([
            {"state": "live:idle", "source": "codex.app-server", "reason": "not started yet"},
            {"state": "live:running", "source": "codex.app-server", "reason": "running"},
            {"state": "live:idle", "source": "codex.app-server", "reason": "finished"},
        ])
        peer = self.open("agy:lead")
        probed = []
        def probe(nid):
            st = next(states)
            probed.append(st["state"])
            if st["state"] == "live:running":
                # Routing lock must already be released while waiting.
                peer.join("a/side", "codex:side")
            return st
        self.bridge.probe.side_effect = probe

        with patch("session_dns.service._WAIT_DISPATCH_START_GRACE", 0.5):
            receipt = self.service.send("worker", "do work", "k-wait", wait=True, timeout=5.0, interval=0.01)
        self.assertEqual(receipt["delivery_status"], "queued")
        self.assertFalse(receipt["wait"]["timed_out"])
        self.assertEqual(probed, ["live:idle", "live:running", "live:idle"])
        self.assertEqual(self.service.resolve("a/side")["native_id"], "side")

        # spawn --wait returns member, dispatch, and wait block.
        self.bridge.probe.side_effect = None
        self.bridge.probe.return_value = {"state": "live:idle", "source": "codex.app-server", "reason": "done"}
        with patch("session_dns.service._WAIT_DISPATCH_START_GRACE", 0.02):
            spawned = self.service.spawn("a/fresh", prompt="hello", wait=True, timeout=5.0, interval=0.01)
        self.assertEqual(spawned["dispatch"]["delivery_status"], "queued")
        self.assertFalse(spawned["wait"]["timed_out"])
        self.assertEqual(spawned["wait"]["settled"], ["a/fresh"])
