import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import ANY, MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from session_dns import hosts
from session_dns.config import Config
from session_dns.models import Error, Native
from session_dns.service import Service

CLAUDE = "claude:02345678-1234-1234-1234-123456789abc"
NOTICE = ("[session-dns] {count} new message(s) from {sender}. "
          "Run `session-dns check` to read and handle them.")


class FakeHost(hosts.Host):
    name = "fake"

    def __init__(self, located=(), status="queued"):
        self.located = set(located)
        self.status = status
        self.woken = []
        self.annotations = []

    def locate(self, native):
        return {"pane": "1"} if str(native) in self.located else None

    def wake(self, native, text):
        self.woken.append((str(native), text))
        return {"status": self.status}

    def annotate(self, native, tokens):
        self.annotations.append((str(native), tokens))


class MailboxTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        for name in ("CODEX_THREAD_ID", "DSH_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID", "CLAUDE_CODE_SESSION_ID"):
            os.environ.pop(name, None)
        parent = Path(os.environ.get("TMPDIR") or ROOT / "tmp")
        parent.mkdir(exist_ok=True)
        scratch = tempfile.TemporaryDirectory(dir=parent)
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name).resolve()
        (self.path / "a").mkdir()
        (self.path / "b").mkdir()
        self.config = Config(str(self.path / "db"), "test", "/missing/view", "/missing/bridge", "/missing/sock")
        self.bridge = MagicMock(supports_spawn=True, supports_send=True, supports_probe=True)
        self.bridge.send.return_value = {"status": "queued", "queue_id": "q", "clientUserMessageId": "m"}
        self.bridge.spawn.return_value = {"status": "created", "threadId": "child"}
        self.lead_bridge = MagicMock(supports_send=True, supports_probe=True)
        self.lead_bridge.send.return_value = {"status": "queued", "queue_id": "q2", "clientUserMessageId": "m2"}
        self.lead = self.open("agy:lead")
        self.lead.group_create("a", [self.path / "a"])
        self.lead.group_create("b", [self.path / "b"])
        self.lead.join("a/lead", role="lead")
        self.lead.join("a/worker", "codex:worker")
        self.lead.join("a/claude", CLAUDE)
        self.lead.join("b/foreign", "codex:foreign")
        self.worker = self.open("codex:worker")

    def open(self, caller):
        service = Service(self.config, self_ref=caller)
        service.adapters["codex"] = self.bridge
        service.adapters["agy"] = self.lead_bridge
        service.view = MagicMock()
        service.view.info.side_effect = Error("missing", "Transcript unavailable.")
        self.addCleanup(service.close)
        return service

    def error(self, code, method, *args, **kwargs):
        with self.assertRaises(Error) as ctx:
            method(*args, **kwargs)
        self.assertEqual(ctx.exception.code, code)
        return ctx.exception.details

    def row(self, dispatch_id):
        return dict(self.lead.store.db.execute("SELECT * FROM dispatches WHERE dispatch_id=?",
                                               (dispatch_id,)).fetchone())

    def test_inline_keeps_todays_delivery_and_records_body_kind_and_sender(self):
        receipt = self.lead.send("worker", "short task")
        self.bridge.send.assert_called_once_with("worker", "short task", routing_fd=ANY)
        self.assertNotIn("notice", receipt)
        self.assertEqual((receipt["form"], receipt["kind"], receipt["body"]), ("inline", "task", "short task"))
        self.assertEqual((receipt["from_harness"], receipt["from_native_id"]), ("agy", "lead"))
        self.assertEqual(receipt["delivery_status"], "queued")
        self.assertEqual(self.worker.check()["messages"], [])
        received, = self.worker.inbox()["messages"]
        self.assertEqual((received["id"], received["from"], received["form"]), (receipt["dispatch_id"], "a/lead", "inline"))
        # Other kinds carry a header so an inline recipient can answer.
        note = self.lead.send("worker", "fyi", kind="note")
        text = self.bridge.send.call_args.args[1]
        self.assertTrue(text.startswith(f"[session-dns] note from a/lead (message {note['dispatch_id']})."))
        self.assertTrue(text.endswith("\n\nfyi"))
        self.assertEqual(note["body"], "fyi")
        self.error("invalid_kind", self.lead.send, "worker", "x", kind="settled")

    def test_auto_selects_wake_for_long_bodies_and_unread_mail_then_coalesces(self):
        long = self.lead.send("worker", "x" * 4001)
        self.assertEqual((long["form"], long["delivery_status"], long["wake_count"]), ("wake", "queued", 1))
        self.bridge.send.assert_called_once_with("worker", NOTICE.format(count=1, sender="a/lead"), routing_fd=ANY)
        self.assertEqual(long["notice"]["route"], "adapter")
        self.assertIsNotNone(long["woken_at"])

        # Unread wake mail turns a short message into wake mail. A delivered notice already covers it.
        short = self.lead.send("worker", "short")
        self.assertEqual((short["form"], short["delivery_status"], short["wake_count"]), ("wake", "stored", 0))
        self.assertTrue(short["notice"]["coalesced"])
        self.assertEqual(self.bridge.send.call_count, 1)
        again = self.open("codex:foreign").send("a/worker", "from b", cross_group=True, rewake=True)
        self.assertEqual(again["delivery_status"], "queued")
        self.bridge.send.assert_called_with(
            "worker", NOTICE.format(count=3, sender="a/lead, b/foreign"), routing_fd=ANY)

        nudged = self.lead.nudge("worker")
        self.assertEqual((nudged["unread"], nudged["delivery_status"], nudged["route"]), (3, "queued", "adapter"))
        self.assertEqual(self.row(short["dispatch_id"])["wake_count"], 1)
        self.assertEqual(self.row(long["dispatch_id"])["wake_count"], 2)
        self.assertEqual(len(self.worker.check()["messages"]), 3)
        self.error("no_unread_mail", self.lead.nudge, "worker")
        # With the mailbox empty, a short message goes inline again.
        self.assertEqual(self.lead.send("worker", "next")["form"], "inline")

    def test_explicit_forms_and_targets_without_a_route(self):
        stored = self.lead.send("claude", "read later", form="wake")
        self.assertEqual((stored["delivery_status"], stored["notice"]["route"]), ("stored", None))
        self.assertEqual(stored["notice"]["text"], NOTICE.format(count=1, sender="a/lead"))
        # A task to a session that cannot be woken still fails; other kinds wait for check.
        self.error("unsupported_send", self.lead.send, "claude", "task")
        self.error("unsupported_send", self.lead.send, "claude", "task", form="inline")
        self.assertEqual(self.lead.send("claude", "question?", kind="question")["delivery_status"], "stored")
        # Explicit wake to a queue-capable target delivers only the notice.
        wake = self.lead.send("worker", "body stays in the mailbox", form="wake")
        self.assertEqual(wake["form"], "wake")
        self.assertNotIn("body stays", self.bridge.send.call_args.args[1])
        self.error("invalid_form", self.lead.send, "worker", "x", form="loud")
        # Deduplication returns the stored receipt without another notice.
        first = self.lead.send("claude", "once", form="wake", idempotency_key="k")
        again = self.lead.send("claude", "once", form="wake", idempotency_key="k")
        self.assertEqual((again["dispatch_id"], again["deduplicated"]), (first["dispatch_id"], True))

    def test_check_marks_read_peeks_and_isolates_addressees(self):
        sent = self.lead.send("worker", "first", form="wake")
        self.lead.send("claude", "for someone else", form="wake")
        peeked = self.worker.check(peek=True)["messages"]
        self.assertEqual(self.worker.check(peek=True)["messages"], peeked)
        message, = peeked
        self.assertEqual({key: message[key] for key in ("id", "kind", "from", "body", "reply_to")},
                         {"id": sent["dispatch_id"], "kind": "task", "from": "a/lead", "body": "first",
                          "reply_to": None})
        self.assertEqual(message["reply_command"], f"session-dns reply {sent['dispatch_id']} '<text>'")
        self.assertEqual(self.worker.check()["messages"], peeked)
        self.assertIsNotNone(self.row(sent["dispatch_id"])["read_at"])
        self.assertEqual(self.worker.check()["messages"], [])
        self.assertEqual(len(self.open(CLAUDE).check()["messages"]), 1)
        self.error("missing_self", Service(self.config).check)
        # A terminal sender has no identity to answer.
        anonymous = Service(self.config)
        self.addCleanup(anonymous.close)
        anonymous.adapters["codex"] = self.bridge
        anonymous.send("codex:worker", "anonymous", form="wake")
        message, = self.worker.check()["messages"]
        self.assertEqual((message["from"], message["reply_command"]), (None, None))

    def test_alias_takeover_does_not_expose_mail_and_moves_keep_it(self):
        self.lead.send("a/worker", "for the old holder", form="wake")
        self.lead.join("a/worker", "codex:replacement", replace=True)
        self.assertEqual(self.open("codex:replacement").check(peek=True)["messages"], [])
        self.assertEqual(len(self.worker.check(peek=True)["messages"]), 1)
        self.lead.join("b/moved", "codex:worker", move=True)
        self.lead.join("a/elsewhere", CLAUDE, move=True)
        message, = self.worker.check()["messages"]
        self.assertEqual(message["to"], "b/moved")

    def test_reply_reaches_the_original_sender_without_cross_group(self):
        foreign = self.open("codex:foreign")
        self.error("cross_group", foreign.send, "a/worker", "question?")
        asked = foreign.send("a/worker", "question?", kind="question", form="wake", cross_group=True)
        answer = self.worker.reply(asked["dispatch_id"], "the answer")
        self.assertEqual((answer["kind"], answer["reply_to"], answer["target_native_id"]),
                         ("reply", asked["dispatch_id"], "foreign"))
        self.assertEqual(answer["form"], "inline")
        self.assertIn(f"(message {answer['dispatch_id']})", self.bridge.send.call_args.args[1])
        self.error("not_addressee", self.lead.reply, asked["dispatch_id"], "not mine")
        self.error("dispatch_not_found", self.worker.reply, "missing", "x")
        self.assertEqual(foreign.inbox()["messages"][0]["reply_to"], asked["dispatch_id"])

    def test_inbox_lists_received_sent_and_read_mail_without_marking(self):
        inline = self.lead.send("worker", "inline")
        wake = self.lead.send("worker", "wake", form="wake")
        self.assertEqual([m["id"] for m in self.worker.inbox()["messages"]], [wake["dispatch_id"], inline["dispatch_id"]])
        self.assertEqual(self.worker.check(peek=True)["messages"][0]["id"], wake["dispatch_id"])
        self.worker.check()
        self.assertEqual([m["id"] for m in self.worker.inbox()["messages"]], [inline["dispatch_id"]])
        self.assertEqual(len(self.worker.inbox(all=True)["messages"]), 2)
        self.assertEqual(len(self.worker.inbox(all=True, limit=1)["messages"]), 1)
        sent = self.lead.inbox(sent=True)["messages"]
        self.assertEqual([(m["to"], m["delivery_status"]) for m in sent], [("a/worker", "queued")] * 2)
        self.assertIsNotNone(sent[0]["read_at"])
        self.error("invalid_limit", self.lead.inbox, limit=0)

    def test_tree_report_and_spawn_lineage(self):
        with patch.object(Service, "_start_supervisor") as supervisor:
            spawned = self.lead.spawn("a/child", prompt="build it")
        supervisor.assert_called_once_with(spawned["dispatch"]["dispatch_id"])
        self.assertEqual(spawned["member"]["spawned_by"], self.lead.whoami()["self"]["id"])
        self.assertEqual((spawned["dispatch"]["from_harness"], spawned["dispatch"]["from_native_id"]), ("agy", "lead"))
        preamble = self.bridge.send.call_args.args[1]
        self.assertIn("session-dns report --done '<summary>'", preamble)
        self.assertIn("run session-dns check", preamble)
        child = self.open("codex:child")
        self.bridge.spawn.return_value = {"status": "created", "threadId": "grandchild"}
        with patch.object(Service, "_start_supervisor") as supervisor:
            child.spawn("a/grandchild", harness="codex", notify=False, prompt="part")
        supervisor.assert_not_called()

        forest = self.lead.tree()["roots"]
        lead = next(node for node in forest if node["ref"] == "a/lead")
        self.assertEqual([node["ref"] for node in lead["children"]], ["a/child"])
        self.assertEqual(lead["children"][0]["children"][0]["ref"], "a/grandchild")
        self.assertEqual(lead["children"][0]["last_dispatch"], "queued")
        self.assertEqual([node["ref"] for node in self.lead.tree("child")["roots"]], ["a/child"])
        self.assertEqual({node["ref"] for node in self.lead.tree("@b")["roots"]}, {"b/foreign"})
        self.bridge.probe.return_value = {"state": "live:idle"}
        self.assertEqual(self.lead.tree("child", live=True)["roots"][0]["state"], "live:idle")

        report = child.report("built", handoff="run the tests")
        self.assertEqual(report["member"]["status_note"], "Done: built")
        self.assertEqual(report["member"]["handoff_note"], "run the tests")
        self.assertEqual((report["dispatch"]["kind"], report["dispatch"]["target_native_id"]), ("done", "lead"))
        self.assertEqual(report["dispatch"]["body"], "built\n\nHandoff: run the tests")
        lead = next(node for node in self.lead.tree()["roots"] if node["ref"] == "a/lead")
        self.assertEqual(lead["children"][0]["status_note"], "Done: built")
        self.error("no_parent", self.worker.report, "nothing")
        failed = self.worker.report("blocked", failed=True, to="lead")
        self.assertEqual(failed["dispatch"]["kind"], "failed")
        # The spawner still receives a report after it left its room.
        self.lead.leave()
        self.assertEqual(self.open("codex:grandchild").report("ok")["dispatch"]["target_native_id"], "child")
        self.assertEqual(child.report("again")["dispatch"]["target_native_id"], "lead")

    def test_notify_defaults_and_wait_skips_the_supervisor(self):
        self.bridge.probe.return_value = {"state": "live:idle"}
        with patch.object(Service, "_start_supervisor") as supervisor, \
                patch("session_dns.service._WAIT_DISPATCH_START_GRACE", 0.0):
            self.lead.send("worker", "no notify")
            supervisor.assert_not_called()
            receipt = self.lead.send("worker", "notify", notify=True)
            supervisor.assert_called_once_with(receipt["dispatch_id"])
            self.lead.send("worker", "settled while waiting", notify=True, wait=True, interval=0.01)
            self.assertEqual(supervisor.call_count, 1)
            self.lead.spawn("a/quiet", prompt="go", wait=True, interval=0.01)
            self.assertEqual(supervisor.call_count, 1)
            anonymous = Service(self.config)
            self.addCleanup(anonymous.close)
            anonymous.adapters["codex"] = self.bridge
            self.error("missing_self", anonymous.send, "codex:worker", "x", notify=True)
            self.bridge.spawn.return_value = {"status": "created", "threadId": "other"}
            anonymous.spawn("a/unnotified", prompt="go")
            self.assertEqual(supervisor.call_count, 1)

    def test_supervisor_sends_settled_only_when_no_report_arrived(self):
        dispatch = self.lead.send("worker", "work")
        states = iter([{"state": "live:running"}, {"state": "live:idle"}])
        self.bridge.probe.side_effect = lambda _: next(states)
        self.worker.view.info.side_effect = None
        self.lead.view = self.worker.view
        self.lead.view.info.return_value = {"path": None, "last_time": None}
        self.lead.view.read.return_value = {"messages": []}
        result = self.lead.supervise(dispatch["dispatch_id"], timeout=5, interval=0.01, start_grace=0)
        self.assertEqual((result["status"], result["state"]), ("settled", "idle"))
        settled = result["settled"]
        self.assertEqual((settled["kind"], settled["form"], settled["reply_to"]),
                         ("settled", "wake", dispatch["dispatch_id"]))
        self.assertEqual((settled["from_native_id"], settled["target_native_id"]), ("worker", "lead"))
        self.assertEqual(settled["body"], f"a/worker stopped (idle) after message {dispatch['dispatch_id']}.")
        self.lead_bridge.send.assert_called_once_with("lead", NOTICE.format(count=1, sender="a/worker"),
                                                      routing_fd=ANY)
        message, = self.lead.check()["messages"]
        self.assertEqual((message["kind"], message["from"]), ("settled", "a/worker"))
        # A second supervisor for the same dispatch does not repeat the message.
        self.bridge.probe.side_effect = None
        self.bridge.probe.return_value = {"state": "offline"}
        repeat = self.lead.supervise(dispatch["dispatch_id"], timeout=5, interval=0.01, start_grace=0)
        self.assertEqual((repeat["status"], repeat["settled"]["dispatch_id"]), ("duplicate", settled["dispatch_id"]))

        # A target that reported done is not reported again.
        second = self.lead.send("worker", "more work")
        self.worker.report("finished", to="lead")
        result = self.lead.supervise(second["dispatch_id"], timeout=5, interval=0.01, start_grace=0)
        self.assertEqual(result["status"], "reported")
        self.assertEqual(self.lead.store.db.execute("SELECT COUNT(*) FROM dispatches WHERE kind='settled'")
                         .fetchone()[0], 1)

        # Timeouts are reported with the last visible message; probe failures are not reported as stops.
        self.bridge.probe.return_value = {"state": "live:running"}
        self.lead.view.read.return_value = {"path": None, "messages": [{"text": "still  compiling"}]}
        self.lead.view.info.return_value = {"path": str(self.path / "log"), "last_time": None}
        (self.path / "log").write_text("x")
        self.lead.view.read.return_value = {"path": str(self.path / "log"), "messages": [{"text": "still  compiling"}]}
        third = self.lead.send("worker", "slow work")
        result = self.lead.supervise(third["dispatch_id"], timeout=0.05, interval=0.01, start_grace=0)
        self.assertEqual(result["state"], "timeout")
        self.assertEqual(result["settled"]["body"], f"a/worker is still running (timeout) after message "
                                                    f"{third['dispatch_id']}.\nLast message: still compiling")
        self.bridge.probe.return_value = {"state": "unknown", "reason": "down"}
        fourth = self.lead.send("worker", "unreachable")
        self.assertEqual(self.lead.supervise(fourth["dispatch_id"], interval=0.01)["status"], "unobserved")
        anonymous = Service(self.config)
        self.addCleanup(anonymous.close)
        anonymous.adapters["codex"] = self.bridge
        fifth = anonymous.send("codex:worker", "anonymous")
        self.assertEqual(self.lead.supervise(fifth["dispatch_id"])["status"], "no_sender")

    def test_hosts_wake_unreachable_sessions_and_receive_annotations(self):
        self.lead.hosts = [FakeHost(located={CLAUDE})]
        receipt = self.lead.send("claude", "task for a host-shown session")
        self.assertEqual((receipt["form"], receipt["delivery_status"]), ("wake", "queued"))
        self.assertEqual(receipt["notice"]["route"], "host:fake")
        self.assertEqual(self.lead.hosts[0].woken, [(CLAUDE, NOTICE.format(count=1, sender="a/lead"))])
        self.assertIn((CLAUDE, {"dns": "a/claude", "unread": 1, "parent": None}), self.lead.hosts[0].annotations)
        self.open(CLAUDE).check()
        # Adapter queues come first, so the host never sees a codex session.
        self.lead.send("worker", "x" * 5000)
        self.assertEqual(len(self.lead.hosts[0].woken), 1)
        # A busy host leaves the mail stored without a delivered notice.
        self.lead.hosts = [FakeHost(located={CLAUDE}, status="busy")]
        self.assertEqual(self.lead.send("claude", "later")["delivery_status"], "stored")
        self.assertEqual(self.lead.send("claude", "again")["notice"]["coalesced"], False)
        failing = FakeHost(located={CLAUDE}, status="failed")
        self.lead.hosts = [failing]
        details = self.error("wake_failed", self.lead.send, "claude", "fails")
        self.assertEqual(details["dispatch"]["delivery_status"], "failed")
        self.assertEqual(len(self.open(CLAUDE).check(peek=True)["messages"]), 3)

        # Annotations follow joins, leaves and checks, and never break the command.
        broken = FakeHost()
        broken.annotate = MagicMock(side_effect=RuntimeError("display gone"))
        recorder = FakeHost()
        self.lead.hosts = [broken, recorder]
        self.lead.join("a/extra", "dsh:extra")
        self.lead.leave("a/extra")
        self.assertEqual([tokens["dns"] for _, tokens in recorder.annotations], ["a/extra", None])

    def test_selected_hosts_come_from_configuration(self):
        with patch.dict(hosts.HOSTS, {"fake": lambda config: FakeHost()}):
            self.assertEqual([host.name for host in hosts.enabled(Config("db", "h", "v", "b", "s", hosts="fake"))],
                             ["fake"])
            self.assertEqual(hosts.enabled(Config("db", "h", "v", "b", "s", hosts="")), [])
            self.assertEqual(hosts.enabled(Config("db", "h", "v", "b", "s")), [])
            with self.assertRaises(Error) as ctx:
                hosts.enabled(Config("db", "h", "v", "b", "s", hosts="fake, missing"))
        self.assertEqual(ctx.exception.code, "unknown_host")
        self.assertEqual(hosts.Host().wake(Native("codex", "x"), "text")["status"], "failed")

    def test_whoami_and_status_report_unread_mail(self):
        self.lead.send("worker", "one", form="wake")
        self.lead.send("worker", "two", form="wake")
        self.assertEqual(self.worker.whoami()["self"]["unread"], 2)
        worker_card = next(m for m in self.lead.whoami()["teammates"] if m["alias"] == "worker")
        self.assertEqual(worker_card["unread"], 2)
        self.assertEqual(self.lead.status("worker")["members"][0]["unread"], 2)
        self.worker.check()
        self.assertEqual(self.lead.status("@a")["members"][-1]["unread"], 0)


if __name__ == "__main__":
    unittest.main()
