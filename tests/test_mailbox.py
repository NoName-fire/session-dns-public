import contextlib
import io
import json
import os
import shlex
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import ANY, MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from session_dns import hosts
from session_dns.adapters import SessionView
from session_dns.config import Config
from session_dns.models import Error, Native
from session_dns.service import Service, _ANOTHER, _helper
from test_opening import git, repository  # noqa: E402

CLAUDE = "claude:02345678-1234-1234-1234-123456789abc"
LOCATION_VARIABLES = ("HERDR_PANE_ID", "HERDR_WORKSPACE_ID", "HERDR_TAB_ID", "HERDR_SESSION",
                      "ORCA_TERMINAL_HANDLE", "ORCA_PANE_KEY", "ORCA_WORKTREE_ID")
NOTICE = ("[session-dns] {count} new message(s) from {sender}. "
          "Run `session-dns check` to read and handle them.")


class FakeHost(hosts.Host):
    name = "fake"

    def __init__(self, located=(), status="queued", name="fake"):
        self.name = name
        self.located = set(located)
        # One status per wake; the last one repeats.
        self.statuses = [status] if isinstance(status, str) else list(status)
        self.woken = []
        self.annotations = []
        self.recorded = []

    def locate(self, native, recorded=None):
        self.recorded.append(recorded)
        return {"pane_id": "1"} if str(native) in self.located else None

    def wake(self, native, text, where):
        self.woken.append((str(native), text))
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return {"status": status, "pane_id": where["pane_id"]}

    def annotate(self, native, tokens, recorded=None):
        self.annotations.append((str(native), tokens))


class MailboxTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        for name in ("CODEX_THREAD_ID", "DSH_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID", "CLAUDE_CODE_SESSION_ID",
                     *LOCATION_VARIABLES, "CLAUDE_CODE_MESSAGING_SOCKET"):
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

    def anonymous(self, **options):
        service = Service(self.config, **options)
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
        # A task from a session says whom to answer and how to report, like other mail.
        dispatch = receipt["dispatch_id"]
        self.bridge.send.assert_called_once_with("worker", (
            f"[session-dns] task {dispatch} from a/lead. Answer: session-dns reply {dispatch} '<text>'. "
            "When finished: session-dns report --done '<summary>'.\n\nshort task"), routing_fd=ANY)
        self.assertNotIn("notice", receipt)
        self.assertEqual((receipt["form"], receipt["kind"], receipt["body"]), ("inline", "task", "short task"))
        self.assertEqual((receipt["from_harness"], receipt["from_native_id"]), ("agy", "lead"))
        self.assertEqual(receipt["delivery_status"], "queued")
        self.assertEqual(self.worker.check()["messages"], [])
        received, = self.worker.inbox()["messages"]
        self.assertEqual((received["id"], received["from"], received["form"]), (receipt["dispatch_id"], "a/lead", "inline"))
        # Other kinds carry a header so an inline recipient can answer.
        question = self.lead.send("worker", "which branch?", kind="question")
        text = self.bridge.send.call_args.args[1]
        self.assertTrue(text.startswith(f"[session-dns] question from a/lead (message {question['dispatch_id']})."))
        self.assertTrue(text.endswith("\n\nwhich branch?"))
        self.assertEqual(question["body"], "which branch?")
        self.error("invalid_kind", self.lead.send, "worker", "x", kind="settled")
        # Without a sender identity there is nothing to answer: the text goes as it is.
        anonymous = self.anonymous()
        anonymous.adapters["codex"] = self.bridge
        anonymous.send("codex:worker", "from a terminal")
        self.assertEqual(self.bridge.send.call_args.args[1], "from a terminal")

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
        # A notice sent again for the same unread mail carries its number, and counts on all of it.
        self.bridge.send.assert_called_with(
            "worker", NOTICE.format(count=3, sender="a/lead, b/foreign") + " (notice #2)", routing_fd=ANY)
        self.assertEqual(self.row(short["dispatch_id"])["wake_count"], 1)

        nudged = self.lead.nudge("worker")
        self.assertEqual((nudged["unread"], nudged["delivery_status"], nudged["route"]), (3, "queued", "adapter"))
        self.assertEqual(nudged["notice"], NOTICE.format(count=3, sender="a/lead, b/foreign") + " (notice #3)")
        self.assertEqual(self.row(short["dispatch_id"])["wake_count"], 2)
        self.assertEqual(self.row(long["dispatch_id"])["wake_count"], 3)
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
        # A terminal sender has no identity to answer.
        anonymous = Service(self.config)
        self.addCleanup(anonymous.close)
        self.error("missing_self", anonymous.check)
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
        # No work from a session and no parent: the outcome is recorded and nobody is told.
        self.assertIsNone(self.worker.report("nothing")["notified"])
        failed = self.worker.report("blocked", failed=True, to="lead")
        self.assertEqual(failed["dispatch"]["kind"], "failed")
        # The spawner still receives a report after it left its room.
        self.lead.leave()
        self.assertEqual(self.open("codex:grandchild").report("ok")["dispatch"]["target_native_id"], "child")
        self.assertEqual(child.report("again")["dispatch"]["target_native_id"], "lead")

    def test_a_spawned_session_answers_its_first_task_as_any_other_message(self):
        self.lead.join("a/ui", "app:hud", role="front-end")
        app = self.open("app:hud")
        with patch.object(Service, "_start_supervisor") as supervisor:
            spawned = app.spawn("a/child", prompt="build it")
        first = spawned["dispatch"]["dispatch_id"]
        supervisor.assert_called_once_with(first)
        # The ordinary header names the message; the room follows it, then the task. Nothing says report twice.
        shown = self.bridge.send.call_args.args[1]
        self.assertTrue(shown.startswith(
            f"[session-dns] task {first} from a/ui. Answer: session-dns reply {first} '<text>'. "
            "When finished: session-dns report --done '<summary>'.\n\nRoom a/child. Identity codex:child. "), shown)
        self.assertTrue(shown.endswith("Use session-dns whoami, check-scope before work, and checkin at milestones. "
                                       "When a [session-dns] notice line arrives, run session-dns check.\n\nbuild it"))
        self.assertEqual(shown.count("report --done"), 1)
        self.assertEqual((spawned["dispatch"]["kind"], spawned["dispatch"]["body"]), ("task", "build it"))
        # The answer reaches the spawner's mailbox, bound to the first task, and ends its work.
        child = self.open("codex:child")
        self.assertEqual([m["id"] for m in child.inbox()["messages"]], [first])
        node = lambda: self.lead.tree("child")["roots"][0]
        self.assertEqual([item["dispatch_id"] for item in node()["in_flight"]], [first])
        answer = child.reply(first, "built")
        self.assertEqual((answer["kind"], answer["reply_to"], answer["target_native_id"], answer["delivery_status"]),
                         ("reply", first, "hud", "stored"))
        # A reply is shown on the task, which stays in flight until the report bound to it.
        item, = node()["in_flight"]
        self.assertEqual((item["dispatch_id"], item["replied"], item["reply_id"]), (first, True, answer["dispatch_id"]))
        self.assertEqual([(m["kind"], m["reply_to"]) for m in app.inbox()["messages"]], [("reply", first)])
        # One message, listed once wherever it appears.
        sent, = app.inbox(sent=True)["messages"]
        self.assertEqual((sent["id"], sent["body"], sent["to"]), (first, "build it", "a/child"))
        self.assertEqual([d["dispatch_id"] for d in self.lead.dispatches()["dispatches"]
                          if d["target_native_id"] == "child"], [first])
        self.assertEqual(child.report("all built")["dispatch"]["target_native_id"], "hud")
        self.assertEqual(node()["in_flight"], [])

        # --no-preamble leaves out the room, not the header.
        self.bridge.spawn.return_value = {"status": "created", "threadId": "bare"}
        with patch.object(Service, "_start_supervisor"):
            bare = self.lead.spawn("a/bare", prompt="just this", preamble=False)["dispatch"]["dispatch_id"]
        self.assertEqual(self.bridge.send.call_args.args[1], (
            f"[session-dns] task {bare} from a/lead. Answer: session-dns reply {bare} '<text>'. "
            "When finished: session-dns report --done '<summary>'.\n\njust this"))
        # Its header is what the session's history shows, so the turn that carried it ends its work there too.
        history = {"messages": [{"role": "user", "text": self.bridge.send.call_args.args[1]},
                                {"role": "assistant", "text": "done"}]}
        self.bridge.probe.return_value = {"state": "live:idle"}
        with patch.object(Service, "read", return_value=history):
            self.assertEqual(self.lead.tree("bare", live=True)["roots"][0]["in_flight"], [])
        # Spawned from no session there is no one to answer: the room says how to report, to the parent.
        self.bridge.spawn.return_value = {"status": "created", "threadId": "orphan"}
        terminal = self.anonymous()
        terminal.adapters["codex"] = self.bridge
        terminal.spawn("a/orphan", prompt="alone", parent="a/lead")
        shown = self.bridge.send.call_args.args[1]
        self.assertTrue(shown.startswith("Room a/orphan. "), shown)
        self.assertIn("When finished, run session-dns report --done '<summary>' (or --failed). ", shown)
        self.assertEqual(self.open("codex:orphan").report("ok")["dispatch"]["target_native_id"], "lead")
        # A first task too long for the queue is mail: the session reads the room with it, and can answer it.
        self.bridge.spawn.return_value = {"status": "created", "threadId": "long"}
        self.bridge.send_notice.return_value = {"status": "queued", "queue_id": "q", "clientUserMessageId": "n"}
        long = "x" * 5000
        with patch.object(Service, "_start_supervisor"):
            mailed = self.lead.spawn("a/long", prompt=long)["dispatch"]
        self.assertEqual(mailed["form"], "wake")
        message, = self.open("codex:long").check()["messages"]
        self.assertTrue(message["body"].startswith("Room a/long. "))
        self.assertTrue(message["body"].endswith("\n\n" + long))
        self.assertEqual(message["reply_command"], f"session-dns reply {mailed['dispatch_id']} '<text>'")
        # So is a first task the queue refuses while a front-end shows the session.
        self.bridge.spawn.return_value = {"status": "created", "threadId": "held"}
        self.bridge.send.side_effect = Error("bridge_failed", "thread held already has an active writer")
        self.lead.hosts = [FakeHost(located={"codex:held"})]
        with patch.object(Service, "_start_supervisor"):
            held = self.lead.spawn("a/held", prompt="short")["dispatch"]
        self.assertEqual((held["form"], held["delivery_status"]), ("wake", "queued"))
        message, = self.open("codex:held").check()["messages"]
        self.assertTrue(message["body"].startswith("Room a/held. ") and message["body"].endswith("\n\nshort"))
        self.bridge.send.side_effect = None
        # Without a prompt nothing is sent.
        self.bridge.spawn.return_value = {"status": "created", "threadId": "quiet"}
        self.assertNotIn("dispatch", self.lead.spawn("a/quiet"))

    def test_registered_members_take_a_parent(self):
        def under(ref):
            lead = next(node for node in self.lead.tree("@a")["roots"] if node["ref"] == "a/lead")
            return [node["ref"] for node in lead["children"]] if ref == "a/lead" else \
                [n["ref"] for node in lead["children"] if node["ref"] == ref for n in node["children"]]

        # join --parent places a registered session, and its report then goes to that parent.
        sub = self.lead.join("a/sub", "codex:sub", role="sub lead", parent="lead")
        self.assertEqual(sub["spawned_by"], self.lead.whoami()["self"]["id"])
        self.assertEqual(under("a/lead"), ["a/sub"])
        self.assertEqual(self.open("codex:sub").report("ready")["dispatch"]["target_native_id"], "lead")
        self.error("member_not_found", self.lead.join, "a/x", "codex:x", parent="codex:unregistered")

        # parent moves a member that is already registered, and refuses a loop.
        placed = self.lead.set_parent("worker", "a/sub")
        self.assertEqual((placed["parent"], placed["member"]["spawned_by"]), ("a/sub", sub["id"]))
        self.assertEqual(under("a/sub"), ["a/worker"])
        self.error("parent_cycle", self.lead.set_parent, "sub", "worker")
        self.error("parent_cycle", self.lead.set_parent, "sub", "sub")
        self.error("invalid_parent", self.lead.set_parent, "sub")
        self.error("invalid_parent", self.lead.set_parent, "sub", "lead", none=True)
        self.error("member_not_found", self.lead.set_parent, "codex:unregistered", "lead")

        # A session that takes over an alias keeps that alias's parent and the members under it.
        successor = self.lead.join("a/sub", "codex:sub2", replace=True)
        self.assertEqual(successor["spawned_by"], self.lead.whoami()["self"]["id"])
        self.assertEqual((under("a/lead"), under("a/sub")), (["a/sub"], ["a/worker"]))
        # So does a session that moves to another alias.
        moved = self.lead.join("a/sub-renamed", "codex:sub2", move=True)
        self.assertEqual(moved["spawned_by"], self.lead.whoami()["self"]["id"])
        self.assertEqual(under("a/sub-renamed"), ["a/worker"])
        # A member may not be placed under a session that works under the alias it replaces.
        self.error("parent_cycle", self.lead.join, "a/sub-renamed", "codex:sub3", replace=True, parent="worker")
        # A spawned replacement whose spawner works under the replaced alias leaves the spawner where it was.
        self.bridge.spawn.return_value = {"status": "created", "threadId": "sub4"}
        with patch.object(Service, "_start_supervisor"):
            fresh = self.worker.spawn("a/sub-renamed", harness="codex", replace=True, notify=False, prompt="take over")
        self.assertEqual(fresh["member"]["spawned_by"], self.worker.whoami()["self"]["id"])
        self.assertEqual(self.worker.whoami()["self"]["spawned_by"], moved["id"])
        self.assertEqual([node["ref"] for node in self.lead.tree("worker")["roots"][0]["children"]], ["a/sub-renamed"])

        cleared = self.lead.set_parent("sub-renamed", none=True)
        self.assertEqual((cleared["parent"], cleared["member"]["spawned_by"]), (None, None))
        # A parent in another group needs the same confirmation as a message to it.
        self.error("cross_group", self.lead.set_parent, "worker", "b/foreign")
        self.error("cross_group", self.lead.join, "a/y", "codex:y", parent="b/foreign")
        self.assertEqual(self.lead.set_parent("worker", "b/foreign", cross_group=True)["parent"], "b/foreign")

    def test_spawn_if_absent_reuses_a_matching_member(self):
        self.lead.join("a/sub", "codex:sub", role="sub lead", parent="lead")
        with patch.object(Service, "_start_supervisor"):
            made = self.lead.spawn("a/helper", role="helper", parent="sub", if_absent=True, prompt="start")
        self.assertEqual((made["spawn"], made["member"]["spawned_by"]),
                         ("created", self.open("codex:sub").whoami()["self"]["id"]))
        sends = self.bridge.send.call_count
        # The same request again creates nothing and sends nothing.
        again = self.lead.spawn("a/helper", role="helper", parent="sub", if_absent=True, prompt="start")
        self.assertEqual((again["spawn"], again["member"]["id"]), ("reused", made["member"]["id"]))
        self.assertEqual((self.bridge.spawn.call_count, self.bridge.send.call_count), (1, sends))
        self.assertEqual(self.lead.spawn("a/helper", if_absent=True)["spawn"], "reused")
        # What differs from the member that is there is named, and nothing changes.
        for options, differs in (({"role": "other"}, ["role"]), ({"harness": "agy"}, ["harness"]),
                                 ({"parent": "lead"}, ["parent"]), ({"scopes": [self.path / "a" / "x"]}, ["scope"])):
            self.lead_bridge.supports_spawn = True
            details = self.error("spawn_conflict", self.lead.spawn, "a/helper", if_absent=True, **options)
            self.assertEqual(details["differs"], differs)
        self.error("invalid_argument", self.lead.spawn, "a/helper", if_absent=True, replace=True)
        self.error("alias_exists", self.lead.spawn, "a/helper")

    def worktree_room(self):
        """Room a's folder as a repository with a tracked subfolder pkg; returns its HEAD commit."""
        # Never the repository the tests run in, whatever folder holds the scratch space.
        os.environ["GIT_CEILING_DIRECTORIES"] = str(self.path)
        os.environ.pop("SESSION_DNS_WORKTREE_ROOT", None)
        root = self.path / "a"
        (root / "pkg").mkdir()
        (root / "pkg" / "x.txt").write_text("x\n", encoding="utf-8")
        repository(root)
        git(root, "add", "pkg")
        git(root, "commit", "-q", "-m", "pkg")
        return git(root, "rev-parse", "HEAD")

    def spawn_quietly(self, ref, **options):
        with patch.object(Service, "_start_supervisor"):
            return self.lead.spawn(ref, **options)

    def test_spawn_worktree_gives_a_member_its_own_branch(self):
        head = self.worktree_room()
        root, place = self.path / "a", self.path / "a.worktrees" / "a-be"
        self.bridge.spawn.return_value = {"status": "created", "threadId": "be"}
        made = self.spawn_quietly("a/be", cwd=root / "pkg", worktree=True, scopes=[root / "pkg"], prompt="go")
        self.assertEqual(made["worktree"], {"path": str(place), "branch": "a/be", "base": "HEAD", "created": True,
                                            "base_commit": head})
        # The session works in the same subfolder of the worktree, and its scopes moved there with it.
        self.assertEqual(self.bridge.spawn.call_args.args[0], str(place / "pkg"))
        self.assertEqual(made["member"]["scopes"], [str(place / "pkg")])
        self.assertEqual(git(place, "rev-parse", "--abbrev-ref", "HEAD"), "a/be")
        # The room covers the worktree, so check-scope matches there.
        self.assertEqual(self.lead.group_show("a")["group"]["scopes"], [str(root), str(place)])
        self.assertEqual(self.open("codex:be").check_scope(paths=[str(place / "pkg" / "new.py")])["verdict"], "match")
        self.assertIn(f"Scopes: {place / 'pkg'}.", self.bridge.send.call_args.args[1])

        # Again for the same alias: the worktree is found, not made.
        self.bridge.spawn.return_value = {"status": "created", "threadId": "be2"}
        again = self.spawn_quietly("a/be", worktree=True, replace=True)
        self.assertEqual(again["worktree"], {"path": str(place), "branch": "a/be", "base": "HEAD", "created": False})
        self.assertEqual(self.bridge.spawn.call_args.args[0], str(place))
        self.assertEqual(self.lead.group_show("a")["group"]["scopes"], [str(root), str(place)])
        # A branch left without its worktree is attached again, with its commits.
        git(root, "worktree", "remove", str(place))
        self.bridge.spawn.return_value = {"status": "created", "threadId": "be3"}
        attached = self.spawn_quietly("a/be", worktree=True, replace=True)["worktree"]
        self.assertEqual((attached["created"], attached["branch"], "base_commit" in attached), (True, "a/be", False))

        # SESSION_DNS_WORKTREE_ROOT is the parent folder; an explicit path wins; base starts the branch.
        os.environ["SESSION_DNS_WORKTREE_ROOT"] = str(self.path / "trees")
        self.bridge.spawn.return_value = {"status": "created", "threadId": "ui"}
        self.assertEqual(self.spawn_quietly("a/ui", worktree=True, base="main")["worktree"]["path"],
                         str(self.path / "trees" / "a-ui"))
        self.bridge.spawn.return_value = {"status": "created", "threadId": "db"}
        self.assertEqual(self.spawn_quietly("a/db", worktree=str(self.path / "mine"))["worktree"]["path"],
                         str(self.path / "mine"))

        def reservations():
            return self.lead.group_show("a")["reservations"] + self.lead.group_show("b")["reservations"]

        # Refusals release the alias and create nothing.
        spawned = self.bridge.spawn.call_count
        self.error("not_a_repository", self.spawn_quietly, "b/x", cwd=self.path / "b", worktree=True,
                   cross_group=True)
        self.error("invalid_base", self.spawn_quietly, "a/x", worktree=True, base="no-such-ref")
        (self.path / "full").mkdir()
        (self.path / "full" / "file").write_text("", encoding="utf-8")
        self.error("worktree_conflict", self.spawn_quietly, "a/x", worktree=str(self.path / "full"))
        self.error("worktree_conflict", self.spawn_quietly, "a/x", worktree=str(place))
        self.error("invalid_argument", self.spawn_quietly, "a/x", base="main")
        self.assertEqual((reservations(), self.bridge.spawn.call_count), ([], spawned))
        self.assertEqual(git(root, "branch", "--list", "a/x"), "")

        # A session that could not be created takes back the worktree and branch made for it ...
        self.bridge.spawn.side_effect = Error("bridge_failed", "no session")
        details = self.error("bridge_failed", self.spawn_quietly, "a/gone", worktree=True)
        self.assertNotIn("worktree_kept", details)
        self.assertFalse((self.path / "trees" / "a-gone").exists())
        self.assertEqual(git(root, "branch", "--list", "a/gone"), "")
        # ... unless something was written there.
        def write_then_fail(directory, **options):
            Path(directory, "draft.txt").write_text("work\n", encoding="utf-8")
            raise Error("bridge_failed", "no session")
        self.bridge.spawn.side_effect = write_then_fail
        details = self.error("bridge_failed", self.spawn_quietly, "a/kept", worktree=True)
        self.assertEqual(details["worktree_kept"], str(self.path / "trees" / "a-kept"))
        self.assertTrue((self.path / "trees" / "a-kept" / "draft.txt").exists())
        self.assertEqual(reservations(), [])
        self.bridge.spawn.side_effect = None

    def reservations(self):
        return [row for room in ("a", "b") for row in self.lead.group_show(room)["reservations"]]

    def test_a_failed_spawn_cleans_up_under_its_reservation_and_only_what_it_made(self):
        from session_dns import worktrees
        self.worktree_room()
        root, trees = self.path / "a", self.path / "a.worktrees"
        # A second spawn of the alias while the first takes its worktree back finds the alias reserved.
        real_discard, raced = worktrees.discard, []

        def discard_with_a_second_spawn(prepared, locks):
            self.bridge.spawn.side_effect = None
            raced.append(self.error("spawn_reserved", self.spawn_quietly, "a/be", worktree=True))
            return real_discard(prepared, locks)
        self.bridge.spawn.side_effect = Error("bridge_failed", "no session")
        with patch.object(worktrees, "discard", side_effect=discard_with_a_second_spawn):
            self.error("bridge_failed", self.spawn_quietly, "a/be", worktree=True)
        self.assertEqual(len(raced), 1)
        self.assertFalse((trees / "a-be").exists())
        self.assertEqual((git(root, "branch", "--list", "a/be"), self.reservations()), ("", []))

        # The branch goes only while its tip is where spawn made it, checked as it is deleted.
        real_git = worktrees._git

        def advance_before_delete(args, cwd):
            if args[0] in ("update-ref", "branch") and "a/moved" in " ".join(args):
                tree = git(root, "rev-parse", "HEAD^{tree}")
                commit = git(root, "commit-tree", tree, "-p", "a/moved", "-m", "late work")
                git(root, "update-ref", "refs/heads/a/moved", commit)
            return real_git(args, cwd)
        self.bridge.spawn.side_effect = Error("bridge_failed", "no session")
        with patch.object(worktrees, "_git", side_effect=advance_before_delete):
            details = self.error("bridge_failed", self.spawn_quietly, "a/moved", worktree=True)
        self.assertEqual(details["branch_kept"], "a/moved")
        self.assertEqual(git(root, "log", "-1", "--format=%s", "a/moved"), "late work")

        # Ignored files are content: the worktree that holds one stays.
        (root / ".gitignore").write_text("*.cache\n", encoding="utf-8")
        git(root, "add", ".gitignore")
        git(root, "commit", "-q", "-m", "ignore caches")

        def cache_then_fail(directory, **options):
            Path(directory, "precious.cache").write_text("keep\n", encoding="utf-8")
            raise Error("bridge_failed", "no session")
        self.bridge.spawn.side_effect = cache_then_fail
        details = self.error("bridge_failed", self.spawn_quietly, "a/cache", worktree=True)
        self.assertEqual((details["worktree_kept"], details["branch_kept"]), (str(trees / "a-cache"), "a/cache"))
        self.assertTrue((trees / "a-cache" / "precious.cache").is_file())
        # A folder that was there before, even empty, is never removed.
        empty = self.path / "empty"
        empty.mkdir()
        self.bridge.spawn.side_effect = Error("bridge_failed", "no session")
        details = self.error("bridge_failed", self.spawn_quietly, "a/given", worktree=str(empty))
        self.assertEqual(details["worktree_kept"], str(empty))
        self.assertTrue(empty.is_dir())
        self.assertEqual(self.reservations(), [])

    def test_a_spawn_that_fails_unexpectedly_releases_the_alias_and_names_what_is_left(self):
        self.worktree_room()
        root, place = self.path / "a", self.path / "a.worktrees" / "a-be"
        self.bridge.spawn.side_effect = FileExistsError(17, "File exists")
        details = self.error("spawn_failed", self.spawn_quietly, "a/be", worktree=True)
        self.assertEqual((details["worktree_kept"], details["branch_kept"], details["worktree"]["path"]),
                         (str(place), "a/be", str(place)))
        self.assertEqual(self.reservations(), [])
        # Retrying reuses what was left.
        self.bridge.spawn.side_effect = None
        self.bridge.spawn.return_value = {"status": "created", "threadId": "be"}
        self.assertEqual(self.spawn_quietly("a/be", worktree=True)["worktree"]["created"], False)
        # git worktree add that fails after it made the worktree and branch (a failing hook) removes nothing it
        # cannot tell it made, and names both.
        self.post_checkout("exit 1")
        details = self.error("worktree_failed", self.spawn_quietly, "a/hooked", worktree=True)
        hooked = self.path / "a.worktrees" / "a-hooked"
        self.assertEqual((details["worktree_kept"], details["branch_kept"]), (str(hooked), "a/hooked"))
        self.assertTrue(hooked.is_dir())
        self.assertEqual((git(root, "branch", "--list", "a/hooked").strip("* +"), self.reservations()),
                         ("a/hooked", []))

    def post_checkout(self, body):
        """A post-checkout hook in room a's repository."""
        root = self.path / "a"
        hook = Path(git(root, "rev-parse", "--git-path", "hooks/post-checkout"))
        if not hook.is_absolute():
            hook = root / hook
        hook.parent.mkdir(parents=True, exist_ok=True)
        hook.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        hook.chmod(0o755)

    def test_a_failed_add_takes_back_nothing_another_spawn_made(self):
        from session_dns import worktrees
        self.worktree_room()
        root, shared = self.path / "a", self.path / "shared"
        real_git = worktrees._git
        raced = []

        def second_spawn_first(args, cwd):
            # Another spawn for another alias, at the same path, while this one is about to add its worktree.
            if args[:2] == ["worktree", "add"] and not raced:
                raced.append(self.error("worktree_conflict", self.open("agy:lead").spawn, "a/other",
                                        worktree=str(shared)))
            return real_git(args, cwd)
        self.bridge.spawn.return_value = {"status": "created", "threadId": "first"}
        with patch.object(worktrees, "_git", side_effect=second_spawn_first), patch.object(Service,
                                                                                          "_start_supervisor"):
            made = self.lead.spawn("a/first", worktree=str(shared))
        self.assertEqual((len(raced), made["worktree"]["created"]), (1, True))
        self.assertEqual(git(shared, "rev-parse", "--abbrev-ref", "HEAD"), "a/first")
        self.assertEqual(self.reservations(), [])

        # A branch of the same name and commit made elsewhere just before this add is not this spawn's to delete.
        def branch_made_elsewhere(args, cwd):
            if args[:3] == ["worktree", "add", "-b"] and args[3] == "a/late":
                git(root, "worktree", "add", "-q", "-b", "a/late", str(self.path / "elsewhere"), args[5])
            return real_git(args, cwd)
        with patch.object(worktrees, "_git", side_effect=branch_made_elsewhere):
            self.error("worktree_failed", self.spawn_quietly, "a/late", worktree=True)
        self.assertFalse((self.path / "a.worktrees" / "a-late").exists())
        self.assertEqual(git(self.path / "elsewhere", "rev-parse", "--abbrev-ref", "HEAD"), "a/late")
        self.assertEqual(self.reservations(), [])

    def test_an_add_cut_off_by_the_timeout_names_what_it_left(self):
        from session_dns import worktrees
        self.worktree_room()
        root = self.path / "a"
        self.post_checkout("sleep 2")
        with patch.object(worktrees, "TIMEOUT", 0.5):
            details = self.error("worktree_failed", self.spawn_quietly, "a/slow", worktree=True)
        slow = self.path / "a.worktrees" / "a-slow"
        self.assertEqual((details["worktree_kept"], details["branch_kept"]), (str(slow), "a/slow"))
        self.assertIn("a/slow", git(root, "branch", "--list", "a/slow"))
        self.assertEqual(self.reservations(), [])

    def test_a_start_that_may_still_come_up_keeps_its_worktree(self):
        self.worktree_room()
        root, place = self.path / "a", self.path / "a.worktrees" / "a-pane"
        self.bridge.spawn.side_effect = Error("front_not_ready", "Waiting at a prompt. Once it is ready, register "
                                              "it with session-dns join a/pane codex:pane.", pane_id="w1:p1",
                                              native="codex:pane")
        details = self.error("front_not_ready", self.spawn_quietly, "a/pane", worktree=True)
        self.assertEqual((details["worktree_kept"], details["branch_kept"]), (str(place), "a/pane"))
        self.assertTrue(place.is_dir())
        self.assertIn("a/pane", git(root, "branch", "--list", "a/pane"))
        # The reservation is released, so the join the error describes works.
        self.assertEqual(self.reservations(), [])
        self.lead.join("a/pane", "codex:pane")

    def test_spawn_checks_the_worktree_it_reuses_and_the_folder_it_starts_in(self):
        self.worktree_room()
        root, place = self.path / "a", self.path / "a.worktrees" / "a-be"
        self.bridge.spawn.return_value = {"status": "created", "threadId": "be"}
        self.spawn_quietly("a/be", worktree=True)
        # git still lists the worktree, but the folder there is another one.
        place.rename(self.path / "moved-away")
        place.mkdir()
        (place / "unrelated.txt").write_text("x\n", encoding="utf-8")
        spawned = self.bridge.spawn.call_count
        with self.assertRaises(Error) as caught:
            self.spawn_quietly("a/be", worktree=True, replace=True)
        self.assertEqual(caught.exception.code, "worktree_conflict")
        self.assertIn("worktree prune", caught.exception.message)
        self.assertEqual((caught.exception.details["path"], self.bridge.spawn.call_count, self.reservations()),
                         (str(place), spawned, []))
        # A spawn folder that is a link out of the worktree at the base is refused, and nothing is left. Git for
        # Windows checks a committed link out as a plain file (core.symlinks is off), so there is no link there.
        if os.name == "nt":
            return
        outside = self.path / "outside"
        outside.mkdir()
        git(root, "checkout", "-q", "-b", "linky")
        git(root, "rm", "-q", "-r", "pkg")
        os.symlink(outside, root / "pkg")
        git(root, "add", "pkg")
        git(root, "commit", "-q", "-m", "pkg is a link")
        git(root, "checkout", "-q", "main")
        self.error("invalid_cwd", self.spawn_quietly, "a/linked", cwd=root / "pkg", worktree=True, base="linky")
        self.assertFalse((self.path / "a.worktrees" / "a-linked").exists())
        self.assertEqual((git(root, "branch", "--list", "a/linked"), self.reservations()), ("", []))
        self.assertEqual(self.bridge.spawn.call_count, spawned)

    def test_spawn_if_absent_in_a_worktree_is_idempotent(self):
        self.worktree_room()
        root = self.path / "a"
        self.bridge.spawn.return_value = {"status": "created", "threadId": "be"}
        options = dict(cwd=root / "pkg", scopes=[root / "pkg"], worktree=True, if_absent=True, role="worker")
        self.assertEqual(self.spawn_quietly("a/be", **options)["spawn"], "created")
        self.assertEqual(self.spawn_quietly("a/be", **options)["spawn"], "reused")
        self.assertEqual(self.bridge.spawn.call_count, 1)

    def test_a_spawn_that_could_not_register_is_claimed_as_printed(self):
        self.worktree_room()
        root, place = self.path / "a", self.path / "a.worktrees" / "a-be"
        self.bridge.spawn.return_value = {"status": "created", "threadId": "be"}
        with patch.object(Service, "_membership", side_effect=Error("routing_busy", "Routing is busy.")):
            details = self.error("spawn_registration_failed", self.spawn_quietly, "a/be", cwd=root / "pkg",
                                 scopes=[root / "pkg"], worktree=True, role="worker", charter="reviewer",
                                 prompt="go")
        join = shlex.split(details["claim"][-1])
        self.assertEqual(join[:4], ["session-dns", "join", "a/be", "codex:be"])
        options, rest = {}, join[4:]
        while rest:
            flag, value = rest.pop(0), (rest.pop(0) if rest and not rest[0].startswith("--") else True)
            options.setdefault(flag, []).append(value)
        member = self.lead.join("a/be", "codex:be", role=options["--role"][0], scopes=options["--scope"],
                                parent=options["--parent"][0])
        self.assertEqual(member["scopes"], [str(place / "pkg")])
        claimed = self.open("codex:be")
        self.assertEqual(claimed.check_scope(paths=[str(place / "pkg" / "new.py")])["verdict"], "match")
        self.assertEqual((claimed.charter()["charter"], claimed.charter()["source"]), ("reviewer", "spawn"))

    def test_spawn_puts_the_role_charter_before_the_first_task(self):
        from session_dns import charter as charters
        self.bridge.spawn.return_value = {"status": "created", "threadId": "child"}
        made = self.spawn_quietly("a/child", role="worker", prompt="build it")
        self.assertEqual(made["charter"], "worker")
        shown = self.bridge.send.call_args.args[1]
        worker = (ROOT / "src/session_dns/charters/worker.md").read_text(encoding="utf-8").strip()
        notes = (ROOT / "src/session_dns/charters/harness/codex.md").read_text(encoding="utf-8").strip()
        # After the room lines and before the task, the charter with this harness's notes, then how to re-read it.
        self.assertIn("When a [session-dns] notice line arrives, run session-dns check.\n\n"
                      f"{worker}\n\n{notes}\nRe-read this any time with: session-dns charter\n\nbuild it", shown)
        child = self.open("codex:child")
        given = child.charter()
        self.assertEqual((given["ref"], given["charter"], given["source"]), ("a/child", "worker", "spawn"))
        self.assertEqual(given["text"], f"{worker}\n\n{notes}")
        self.assertEqual(child.whoami()["self"]["charter"], "worker")
        self.assertEqual(self.lead.charter("a/child")["charter"], "worker")
        self.assertEqual(sorted(item["name"] for item in self.lead.charter(listing=True)["charters"]),
                         ["principal", "reviewer", "root", "secretary", "worker"])

        # --role root picks the root charter, which has no harness notes either.
        self.bridge.spawn.return_value = {"status": "created", "threadId": "top"}
        self.assertEqual(self.spawn_quietly("a/top", role="root", prompt="lead the rooms")["charter"], "root")
        root = (ROOT / "src/session_dns/charters/root.md").read_text(encoding="utf-8").strip()
        self.assertTrue(root.startswith("You are the root of this hierarchy"))
        self.assertIn(f"\n\n{root}\nRe-read this any time with: session-dns charter\n\nlead the rooms",
                      self.bridge.send.call_args.args[1])
        self.assertEqual(self.open("codex:top").charter()["text"], root)
        for rule in ("session-dns audit ROOM --wait", "session-dns digest @ROOM --file contract|board|log|report",
                     "check --brief", "word for word", "Only the principals", "parent @ROOM PARENT"):
            self.assertIn(rule, root)

        # --charter names another built-in; only the worker charter carries harness notes.
        self.bridge.spawn.return_value = {"status": "created", "threadId": "rev"}
        self.spawn_quietly("a/rev", role="worker", charter="reviewer", prompt="look")
        reviewer = (ROOT / "src/session_dns/charters/reviewer.md").read_text(encoding="utf-8").strip()
        self.assertIn(f"\n\n{reviewer}\nRe-read this any time with: session-dns charter\n\nlook",
                      self.bridge.send.call_args.args[1])
        # --charter none, and a role without a built-in charter, give none.
        for alias, options in (("plain", {"role": "worker", "charter": "none"}), ("helper", {"role": "helper"})):
            self.bridge.spawn.return_value = {"status": "created", "threadId": alias}
            made = self.spawn_quietly(f"a/{alias}", prompt="go", **options)
            self.assertIsNone(made["charter"])
            self.assertNotIn("Re-read this", self.bridge.send.call_args.args[1])
            self.assertEqual(self.open(f"codex:{alias}").charter()["charter"], None)
            self.assertIsNone(self.open(f"codex:{alias}").whoami()["self"]["charter"])
        # A charter file is kept beside the registry: it can be read again after the file is gone.
        own = self.path / "own.md"
        own.write_text("You are the scribe.\n", encoding="utf-8")
        self.bridge.spawn.return_value = {"status": "created", "threadId": "scribe"}
        made = self.spawn_quietly("a/scribe", role="worker", charter_file=str(own), prompt="note it")
        self.assertEqual(made["charter"], str(own))
        self.assertIn("You are the scribe.\nRe-read this any time with: session-dns charter\n\nnote it",
                      self.bridge.send.call_args.args[1])
        own.unlink()
        self.assertEqual(self.open("codex:scribe").charter()["text"], "You are the scribe.")
        # A member that joined with a built-in role reads that charter too.
        self.lead.join("a/boss", "codex:boss", role="principal")
        self.assertEqual(self.open("codex:boss").charter()["source"], "role")
        self.assertEqual(self.open("codex:boss").whoami()["self"]["charter"], "principal")
        # Refused before anything is created.
        calls = self.bridge.spawn.call_count
        self.error("charter_not_found", self.spawn_quietly, "a/x", charter="nosuch", prompt="go")
        self.error("charter_unreadable", self.spawn_quietly, "a/x", charter_file=str(own), prompt="go")
        self.error("invalid_argument", self.spawn_quietly, "a/x", charter="worker", charter_file=str(own))
        self.assertEqual(self.bridge.spawn.call_count, calls)
        # --if-absent reports the charter of the member it keeps.
        self.assertEqual(self.lead.spawn("a/child", role="worker", if_absent=True)["charter"], "worker")
        # A kept copy names its session: a file left from another registry is not read as this member's.
        record = charters._path(self.config.db, "codex:child")
        self.assertTrue(record.is_file())
        record.write_text(json.dumps({"session": "codex:other", "charter": "x", "text": "y"}), encoding="utf-8")
        self.assertEqual(charters.kept(self.config.db, self.open("codex:child").whoami()["self"]), None)

    def test_tree_reports_work_in_flight_and_why_a_member_is_stuck(self):
        self.bridge.supports_turn_status = True
        self.bridge.turn_status.return_value = {"turn_id": "t1", "status": "inProgress"}
        asked = self.lead.send("worker", "do it", idempotency_key="k1")
        self.lead.set_parent("worker", "lead")
        tree = self.lead.tree("@a")
        self.assertEqual((tree["schema_version"], tree["host"]), (1, "test"))
        lead = next(node for node in tree["roots"] if node["ref"] == "a/lead")
        worker = lead["children"][0]
        self.assertEqual((worker["ref"], worker["parent"], worker["host"], lead["parent"]),
                         ("a/worker", "a/lead", "test", None))
        self.assertEqual(worker["id"], self.worker.whoami()["self"]["id"])
        flight = worker["in_flight"]
        self.assertEqual([(f["dispatch_id"], f["idempotency_key"], f["kind"], f["from"], f["stage"]) for f in flight],
                         [(asked["dispatch_id"], "k1", "task", "a/lead", "queued")])
        self.assertNotIn("body", flight[0])
        self.assertIsNone(worker["last_report"])
        # Waiting at an approval is said so; an idle session whose queued message never started a turn too.
        self.bridge.probe.return_value = {"state": "live:blocked", "reason": "waiting on approval"}
        blocked = self.lead.tree("worker", live=True)["roots"][0]["blocked"]
        self.assertEqual((blocked["reason_code"], blocked["evidence"]), ("needs-input", "waiting on approval"))
        self.bridge.probe.return_value = {"state": "live:idle", "source": "codex"}
        idle = self.lead.tree("worker", live=True)["roots"][0]
        self.assertIsNone(idle["blocked"])
        self.assertEqual((idle["state"], idle["source"]), ("live:idle", "codex"))
        self.assertIn("last_active", idle)
        with patch("session_dns.service._QUEUED_GRACE", 0):
            # A look that could not say whether a turn carries the message proves nothing.
            self.bridge.turn_status.return_value = None
            self.assertIsNone(self.lead.tree("worker", live=True)["roots"][0]["blocked"])
            self.bridge.turn_status.return_value = {"turn_id": None, "status": "absent"}
            stuck = self.lead.tree("worker", live=True)["roots"][0]["blocked"]
            self.assertEqual(self.bridge.turn_status.call_args.kwargs["timeout"], 5)
            # Old messages are not looked up again on every refresh.
            with patch("session_dns.service._QUEUED_WINDOW", -1):
                self.assertIsNone(self.lead.tree("worker", live=True)["roots"][0]["blocked"])
        self.assertEqual(stuck["reason_code"], "queued-not-started")
        self.assertIn(asked["dispatch_id"], stuck["evidence"])
        # A parent outside the selection is still named.
        self.worker.set_parent("self", "b/foreign", cross_group=True)
        self.assertEqual(self.lead.tree("@a")["roots"][-1]["parent"], "b/foreign")
        self.lead.set_parent("worker", "lead")
        # A report closes what was asked before it.
        self.worker.report("did it", handoff="check the log")
        worker = self.lead.tree("worker")["roots"][0]
        self.assertEqual(worker["in_flight"], [])
        self.assertEqual((worker["last_report"]["kind"], worker["last_report"]["handoff"]), ("done", True))

    def history(self, *after, question=True, cut=False, full=False):
        """A read of the worker's history: the newest delivered question, then `after` as (role, text) pairs.

        A (role, text, kind) triple is a row of another kind. `full` fills the window, as a long history does.
        """
        def read(ref, last=None, **_):
            sent = [call.args[1] for call in self.bridge.send.call_args_list
                    if call.args[1].startswith("[session-dns] question")]
            asked = [("user", sent[-1])] if question and sent else []
            said = [("assistant", "earlier")] * (last if full else 1) + asked + list(after)
            if full:
                said = said[-last:]
            rows = []
            for i, (role, text, *kind) in enumerate(said):
                # A long message arrives in pieces that share its index.
                for piece in (text if isinstance(text, tuple) else (text,)):
                    rows.append({"role": role, "kind": kind[0] if kind else "message", "text": piece, "index": i,
                                 "continued": piece is not (text[0] if isinstance(text, tuple) else text)})
            # As session-view cuts a read that is too large: the older messages stay and the newest go.
            return {"truncated": last > 20 and cut, "messages": rows[:1 if last > 20 and cut else None]}
        return patch.object(Service, "read", side_effect=read)

    def test_ask_returns_the_answer_bound_to_its_dispatch(self):
        clock = [0.0]
        self.lead.clock, self.lead.sleep = (lambda: clock[0]), (lambda s: clock.__setitem__(0, clock[0] + s))
        self.bridge.probe.return_value = {"state": "live:idle"}
        self.bridge.supports_turn_status = True
        self.bridge.turn_status.return_value = None
        # Markers and tool rows are no part of the turn, and a long final message is read whole.
        with self.history(("assistant", "looking"), ("user", "summary", "compaction"),
                          ("assistant", ("ma", "in"))):
            first = self.lead.ask("worker", "Which branch?", idempotency_key="q1", timeout=30)
            again = self.lead.ask("worker", "Which branch?", idempotency_key="q1", timeout=30)
        sent = self.bridge.send.call_args.args[1]
        self.assertTrue(sent.startswith(f"[session-dns] question from a/lead (message {first['dispatch_id']})."))
        self.assertIn("final message of this turn", sent)
        self.assertNotIn("session-dns reply", sent)
        self.assertEqual((first["status"], first["answer"], first["answer_source"], first["turn_state"]),
                         ("answered", "main", "turn", "ended"))
        self.assertEqual((first["schema_version"], first["retryable"], first["target"]["ref"],
                          first["target"]["native_id"], first["client_user_message_id"]),
                         (1, False, "a/worker", "worker", "m"))
        # An answered question is no longer in flight.
        self.assertEqual(self.lead.tree("worker")["roots"][0]["in_flight"], [])
        # The same key sends nothing again and returns the same answer.
        self.assertEqual(self.bridge.send.call_count, 1)
        self.assertEqual((again["deduplicated"], again["dispatch_id"], again["answer"]),
                         (True, first["dispatch_id"], "main"))
        self.error("idempotency_conflict", self.lead.ask, "worker", "Another question", idempotency_key="q1")

        # A reply to the message wins over what the turn said, also when looked at again later.
        self.worker.reply(first["dispatch_id"], "use release")
        with self.history(("assistant", "main")):
            looked = self.lead.ask(dispatch=first["dispatch_id"])
        self.assertEqual((looked["status"], looked["answer"], looked["answer_source"]),
                         ("answered", "use release", "reply"))
        self.assertIsNotNone(looked["reply_id"])

    def test_ask_does_not_take_a_turn_that_is_not_over_for_the_answer(self):
        clock = [0.0]
        self.lead.clock, self.lead.sleep = (lambda: clock[0]), (lambda s: clock.__setitem__(0, clock[0] + s))
        self.bridge.supports_turn_status = True
        self.bridge.probe.return_value = {"state": "live:idle"}

        def ask(key, **options):
            return self.lead.ask("worker", "Ready?", idempotency_key=key, timeout=20, **options)

        # The harness still runs the question's turn although the session looked idle a moment ago.
        self.bridge.turn_status.return_value = {"turn_id": "t1", "status": "inProgress"}
        with self.history(("assistant", "first words")):
            early = ask("early")
        self.assertEqual((early["status"], early["reason_code"], early["answer"], early["partial_answer"],
                          early["turn_state"]), ("stalled", "turn-end-missing", None, "first words", "running"))
        self.assertEqual(early["retryable"], True)
        self.bridge.turn_status.return_value = {"turn_id": "t1", "status": "completed"}
        with self.history(("assistant", "first words"), ("assistant", "all of it")):
            self.assertEqual(ask("early")["answer"], "all of it")
        # The history grew between two reads: a turn began while this looked.
        self.bridge.turn_status.return_value = None
        reads = []

        def read(ref, last=None, **_):
            reads.append(last)
            sent = [c.args[1] for c in self.bridge.send.call_args_list if "question" in c.args[1]][-1]
            rows = [("user", sent)] + ([("assistant", "ha")] if len(reads) > 1 else [])
            return {"truncated": False, "messages": [
                {"role": role, "kind": "message", "text": text, "index": i} for i, (role, text) in enumerate(rows)]}
        with patch.object(Service, "read", side_effect=read):
            moved = ask("moved")
        # Two reads that differ are followed by two that agree, in the wait and again for the result.
        self.assertGreaterEqual(len(reads), 6)
        self.assertEqual((moved["status"], moved["answer"]), ("answered", "ha"))
        # The turn is done by the harness's record, but the question is beyond the history that was read.
        self.bridge.turn_status.return_value = {"turn_id": "t2", "status": "completed"}
        with self.history(question=False, full=True):
            far = ask("far")
        self.assertEqual((far["status"], far["reason_code"], far["retryable"]),
                         ("unknown", "question-not-in-recent-history", True))
        self.bridge.turn_status.return_value = None
        with self.history(question=False, full=True):
            self.assertEqual(ask("far")["reason_code"], "question-not-in-recent-history")
        # A hand-off the harness did not confirm may still have been queued: not a failure.
        self.bridge.send.side_effect = Error("timeout", "No answer.", unconfirmed=True)
        with self.history(question=False):
            unsure = ask("unsure")
        self.bridge.send.side_effect = None
        self.assertEqual((unsure["status"], unsure["reason_code"], unsure["retryable"], unsure["delivery_status"]),
                         ("unknown", "delivery-unconfirmed", True, "unknown"))
        self.error("invalid_target", self.lead.ask, "lead", "Ready?")

    def test_ask_reads_the_question_as_each_harness_records_it(self):
        clock = [0.0]
        self.worker.clock, self.worker.sleep = (lambda: clock[0]), (lambda s: clock.__setitem__(0, clock[0] + s))
        self.lead_bridge.probe.return_value = {"state": "live:idle"}

        def recorded(wrap, quoted=""):
            def read(ref, last=None, **_):
                sent = [c.args[1] for c in self.lead_bridge.send.call_args_list][-1]
                rows = [("user", quoted), ("assistant", "about the quote")] if quoted else []
                rows += [("user", wrap(sent)), ("assistant", "from agy")]
                return {"truncated": False, "messages": [
                    {"role": role, "kind": "message", "text": text, "index": i}
                    for i, (role, text) in enumerate(rows)]}
            return patch.object(Service, "read", side_effect=read)

        # agy keeps a prompt inside a request tag and appends metadata of its own.
        wrapped = lambda text: f"<USER_REQUEST>\n{text}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nx\n</ADDITIONAL_METADATA>"
        with recorded(wrapped):
            asked = self.worker.ask("lead", "Ready?", idempotency_key="agy", timeout=20)
        self.assertEqual((asked["status"], asked["answer"]), ("answered", "from agy"))
        # Text that only quotes a delivered message further down is not that message.
        with recorded(lambda text: "see below", quoted="<USER_REQUEST>\nearlier words\n[session-dns] question"):
            quoting = self.worker.ask("lead", "Again?", idempotency_key="agy2", timeout=20)
        self.assertEqual((quoting["status"], quoting["reason_code"]), ("stalled", "queued-not-started"))
        from session_dns.service import _delivered_header
        self.assertEqual(_delivered_header("codex", "<USER_REQUEST>\n[session-dns] question x"), "")
        self.assertEqual(_delivered_header("agy", "[session-dns] task 1 from a\nbody"), "[session-dns] task 1 from a")

    def test_ask_does_not_take_text_from_a_turn_the_host_ended_early(self):
        clock = [0.0]
        self.lead.clock, self.lead.sleep = (lambda: clock[0]), (lambda s: clock.__setitem__(0, clock[0] + s))
        self.bridge.supports_turn_status = True
        self.bridge.probe.return_value = {"state": "live:idle"}
        # As a DSH host reports a turn the user stopped: the session is idle and the transcript holds text.
        self.bridge.turn_status.return_value = {"turn_id": "4", "status": "aborted"}
        with self.history(("assistant", "half an answer")):
            stopped = self.lead.ask("worker", "Ready?", idempotency_key="stop", timeout=20)
        self.assertEqual((stopped["status"], stopped["reason_code"], stopped["answer"], stopped["partial_answer"],
                          stopped["turn_id"], stopped["retryable"]),
                         ("failed", "turn-aborted", None, "half an answer", "4", False))

    def test_ask_by_mail_waits_for_the_question_to_be_read(self):
        clock = [0.0]
        self.lead.clock, self.lead.sleep = (lambda: clock[0]), (lambda s: clock.__setitem__(0, clock[0] + s))
        self.bridge.probe.return_value = {"state": "live:idle"}
        long = "Ready? " + "x" * 4000
        # Too long to queue: the worker reads it from its mail, and a turn that ended before that says nothing.
        unread = self.lead.ask("worker", long, idempotency_key="long", timeout=20)
        self.assertEqual((unread["form"], unread["status"], unread["reason_code"], unread["retryable"]),
                         ("wake", "stalled", "no-reply-yet", True))
        self.assertEqual(len(self.lead.tree("worker")["roots"][0]["in_flight"]), 1)
        self.assertEqual(len(self.worker.check()["messages"]), 1)
        read = self.lead.ask("worker", long, idempotency_key="long", timeout=20)
        self.assertEqual((read["status"], read["reason_code"]), ("settled-no-reply", "no-reply"))
        # Someone else looking at the question does not close it.
        other = self.lead.ask("worker", long, idempotency_key="other", timeout=20)
        self.assertEqual(self.worker.ask(dispatch=other["dispatch_id"])["status"], "stalled")
        self.worker.check()
        self.assertEqual(self.worker.ask(dispatch=other["dispatch_id"])["status"], "settled-no-reply")
        self.assertEqual(len(self.lead.tree("worker")["roots"][0]["in_flight"]), 1)

    def test_report_goes_to_the_parent_after_a_question_was_answered(self):
        clock = [0.0]
        self.lead.clock, self.lead.sleep = (lambda: clock[0]), (lambda s: clock.__setitem__(0, clock[0] + s))
        self.bridge.probe.return_value = {"state": "live:idle"}
        sub = self.open("codex:sub")
        sub.join("a/sub")
        self.worker.set_parent("self", "sub")
        with self.history(("assistant", "yes")):
            self.assertEqual(self.lead.ask("worker", "Ready?", idempotency_key="q")["status"], "answered")
        self.worker.report("all done")
        self.assertEqual([m["kind"] for m in sub.inbox()["messages"]], ["done"])
        self.assertEqual(self.lead.inbox()["messages"], [])
        # A question that is still open draws the report, as a task does.
        self.bridge.probe.return_value = {"state": "live:running"}
        with self.history():
            open_question = self.lead.ask("worker", "And now?", idempotency_key="q2", timeout=5)
        self.assertEqual(open_question["status"], "stalled")
        self.worker.report("here it is")
        self.assertEqual([m["reply_to"] for m in self.lead.inbox()["messages"]], [open_question["dispatch_id"]])

    def test_ask_tells_no_reply_stalled_and_failed_apart(self):
        clock = [0.0]
        self.lead.clock, self.lead.sleep = (lambda: clock[0]), (lambda s: clock.__setitem__(0, clock[0] + s))
        self.bridge.supports_turn_status = True
        self.bridge.turn_status.return_value = None

        def ask(key, **options):
            return self.lead.ask("worker", "Ready?", idempotency_key=key, timeout=20, **options)

        self.bridge.probe.return_value = {"state": "live:idle"}
        # A read cut for size is read again with a smaller window before the answer is trusted.
        with self.history(("assistant", "whole"), cut=True) as read:
            self.assertEqual(ask("cut")["answer"], "whole")
        self.assertEqual([call.kwargs["last"] for call in read.call_args_list][-2:], [60, 20])
        with self.history():
            quiet = ask("quiet")
        self.assertEqual((quiet["status"], quiet["reason_code"], quiet["answer"]),
                         ("settled-no-reply", "no-final-message", None))
        # Text is there but the turn never ends: not an answer, and the same key may look again.
        self.bridge.probe.return_value = {"state": "live:running"}
        with self.history(("assistant", "half")):
            running = ask("running")
        self.assertEqual((running["status"], running["reason_code"], running["answer"], running["partial_answer"],
                          running["retryable"], running["turn_state"]),
                         ("stalled", "turn-end-missing", None, "half", True, "running"))
        self.assertEqual([item["idempotency_key"] for item in self.lead.tree("worker")["roots"][0]["in_flight"]],
                         ["running"])
        self.bridge.probe.return_value = {"state": "live:idle"}
        with self.history(("assistant", "half"), ("assistant", "whole")):
            later = ask("running")
        self.assertEqual((later["status"], later["answer"], later["deduplicated"]), ("answered", "whole", True))
        # Waiting at an approval.
        self.bridge.probe.return_value = {"state": "live:blocked"}
        with self.history():
            blocked = ask("blocked")
        self.assertEqual((blocked["status"], blocked["reason_code"]), ("stalled", "needs-input"))
        # Accepted by the harness, never shown to the session: nothing consumed the queue.
        self.bridge.probe.return_value = {"state": "live:idle"}
        with self.history(question=False):
            queued = ask("queued")
        self.assertEqual((queued["status"], queued["reason_code"], queued["delivery_status"]),
                         ("stalled", "queued-not-started", "queued"))
        # The harness says the turn failed: what it wrote is not an answer.
        self.bridge.turn_status.return_value = {"turn_id": "t9", "status": "failed"}
        with self.history(("assistant", "half")):
            broken = ask("broken")
        self.assertEqual((broken["status"], broken["reason_code"], broken["partial_answer"], broken["turn_id"]),
                         ("failed", "turn-failed", "half", "t9"))
        # With the harness's reason, the result says why.
        self.bridge.turn_status.return_value = {"turn_id": "t10", "status": "failed", "error": {
            "message": "The 'm' model is not supported.", "code": "modelNotFound", "hint": "Check the server."}}
        with self.history(("assistant", "half")):
            unknown = ask("unknown-model")
        self.assertEqual((unknown["status"], unknown["reason_code"], unknown["error"]), ("failed", "turn-failed", {
            "code": "turn_failed", "message": "The 'm' model is not supported. (modelNotFound) Check the server."}))
        self.bridge.turn_status.return_value = None
        # The target reported a failure while the question was open.
        self.bridge.probe.return_value = {"state": "live:running"}
        with self.history():
            failing = ask("failing")
            self.assertEqual((failing["status"], failing["reason_code"]), ("stalled", "turn-running"))
            self.worker.report("cannot do it", failed=True)
            reported = self.lead.ask(dispatch=failing["dispatch_id"])
        self.bridge.probe.return_value = {"state": "live:idle"}
        self.assertEqual((reported["status"], reported["reason_code"], reported["answer"], reported["answer_source"]),
                         ("failed", "reported-failed", "cannot do it", "report"))
        # The harness refused the message.
        self.bridge.send.side_effect = Error("bridge_down", "No bridge.")
        refused = ask("refused")
        self.assertEqual((refused["status"], refused["reason_code"], refused["error"]["code"]),
                         ("failed", "delivery-failed", "bridge_down"))
        self.bridge.send.side_effect = None

    def test_ask_guards_its_target(self):
        # The history reads ask makes are ones read accepts; the tests above replace read itself.
        from session_dns import reading, service
        reading.check_paging(service._ASK_BUDGET, service._ASK_PAGES)
        self.bridge.probe.return_value = {"state": "live:idle"}
        details = self.error("binding_mismatch", self.lead.ask, "worker", "Ready?", expect_native="codex:other")
        self.assertEqual((details["bound"], details["expected"]), ("codex:worker", "codex:other"))
        self.bridge.send.assert_not_called()
        self.error("cross_group", self.lead.ask, "b/foreign", "Ready?")
        self.error("invalid_timeout", self.lead.ask, "worker", "Ready?", timeout=0)
        self.error("invalid_argument", self.lead.ask, "worker", "Ready?", dispatch="x")
        self.error("invalid_argument", self.lead.ask)
        task = self.lead.send("worker", "a task")
        self.error("not_a_question", self.lead.ask, dispatch=task["dispatch_id"])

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
        self.bridge.probe.return_value = {"state": "live:idle"}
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
        self.fake_clock(self.lead)
        self.assertEqual(self.lead.supervise(fourth["dispatch_id"], interval=0.01)["status"], "unobserved")
        anonymous = Service(self.config)
        self.addCleanup(anonymous.close)
        anonymous.adapters["codex"] = self.bridge
        fifth = anonymous.send("codex:worker", "anonymous")
        self.assertEqual(self.lead.supervise(fifth["dispatch_id"])["status"], "no_sender")

    def test_supervisor_names_a_failed_turn_and_the_harness_advice(self):
        self.bridge.supports_turn_status = True
        self.bridge.turn_status.return_value = {"turn_id": "t1", "status": "failed", "error": {
            "message": "The 'm' model is not supported.", "code": "modelNotFound"}}
        self.bridge.advice.return_value = ["The Codex App Server on /s runs Codex 0.1.0 and was not started by "
                                           "codex app-server daemon."]
        self.bridge.probe.return_value = {"state": "live:idle"}
        self.lead.view = self.worker.view
        self.lead.view.info.side_effect = None
        self.lead.view.info.return_value = {"path": None, "last_time": None}
        self.lead.view.read.return_value = {"messages": []}
        dispatch = self.lead.send("worker", "work")
        result = self.lead.supervise(dispatch["dispatch_id"], timeout=5, interval=0.01, start_grace=0)
        self.assertEqual(result["settled"]["body"], (
            f"a/worker stopped (idle) after message {dispatch['dispatch_id']}.\n"
            "Its turn failed: The 'm' model is not supported. (modelNotFound)\n"
            "Warning: The Codex App Server on /s runs Codex 0.1.0 and was not started by codex app-server daemon."))
        self.assertEqual(self.bridge.turn_status.call_args.args, ("worker", "m"))
        # A turn that completed adds nothing about the turn.
        self.bridge.turn_status.return_value = {"turn_id": "t2", "status": "completed"}
        self.bridge.advice.return_value = []
        second = self.lead.send("worker", "more")
        result = self.lead.supervise(second["dispatch_id"], timeout=5, interval=0.01, start_grace=0)
        self.assertEqual(result["settled"]["body"], f"a/worker stopped (idle) after message {second['dispatch_id']}.")

    @staticmethod
    def fake_clock(service):
        """A clock that moves only when the service sleeps."""
        clock = [0.0]
        service.clock, service.sleep = (lambda: clock[0]), (lambda s: clock.__setitem__(0, clock[0] + s))
        return clock

    def test_offline_ends_a_turn_only_after_the_target_was_seen_live(self):
        self.lead.view = MagicMock()
        self.lead.view.info.return_value = {"path": None, "last_time": None}
        # A terminal UI can host a thread its app server reports as not loaded: offline from the start proves nothing.
        dispatch = self.lead.send("worker", "work")
        self.bridge.probe.side_effect = None
        self.bridge.probe.return_value = {"state": "offline", "reason": "not loaded"}
        clock = self.fake_clock(self.lead)
        result = self.lead.supervise(dispatch["dispatch_id"], timeout=1800, interval=5, start_grace=0)
        self.assertEqual((result["status"], result["error"]["code"]), ("unobserved", "offline_unobserved"))
        # It looked for an answer for a while before it said so.
        self.assertEqual(clock[0], 900.0)
        # The sender is told once that no stop notice follows.
        self.assertEqual(result["settled"]["body"], (
            f"a/worker cannot be observed after message {dispatch['dispatch_id']}: codex reports codex:worker "
            "offline, it was not seen live, and no front-end shows it. No stop notice will follow; check with "
            "session-dns status a/worker --live or session-dns read a/worker."))
        # Seen running, then offline: the turn ended, as before.
        dispatch = self.lead.send("worker", "more work")
        states = iter([{"state": "live:running"}, {"state": "offline"}])
        self.bridge.probe.side_effect = lambda _: next(states)
        result = self.lead.supervise(dispatch["dispatch_id"], timeout=5, interval=0.01, start_grace=0)
        self.assertEqual((result["status"], result["state"]), ("settled", "offline"))
        self.assertEqual(result["settled"]["body"], f"a/worker stopped (offline) after message {dispatch['dispatch_id']}.")

    def test_hosts_wake_unreachable_sessions_and_receive_annotations(self):
        self.lead.hosts = [FakeHost(located={CLAUDE})]
        # --form auto reaches a queue-less session through a host.
        receipt = self.lead.send("claude", "task for a host-shown session")
        self.assertEqual((receipt["form"], receipt["delivery_status"]), ("wake", "queued"))
        self.assertEqual(receipt["notice"]["route"], "host:fake")
        self.assertEqual(self.lead.hosts[0].woken, [(CLAUDE, NOTICE.format(count=1, sender="a/lead"))])
        self.assertIn((CLAUDE, {"dns": "a/claude", "unread": 1, "parent": None}), self.lead.hosts[0].annotations)
        self.open(CLAUDE).check()
        # Adapter queues come first, so the host never sees a codex session.
        self.lead.send("worker", "x" * 5000)
        self.assertEqual(len(self.lead.hosts[0].woken), 1)
        # A busy host leaves the mail stored and starts a deferred waker.
        self.lead.hosts = [FakeHost(located={CLAUDE}, status="busy")]
        with patch.object(Service, "_start_waker", return_value={"status": "started"}) as waker:
            later = self.lead.send("claude", "later")
            self.assertEqual(later["delivery_status"], "stored")
            self.assertEqual(later["notice"]["deferred"], True)
            self.assertEqual(later["notice"]["waker"], {"status": "started"})
            self.assertEqual(self.lead.send("claude", "again")["notice"]["coalesced"], False)
        self.assertEqual(waker.call_count, 2)
        waker.assert_called_with(Native("claude", CLAUDE.split(":", 1)[1]))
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
            self.assertEqual([host.name for host in hosts.enabled(Config("db", "h", "v", "b", "s"))], [])
            with self.assertRaises(Error) as ctx:
                hosts.enabled(Config("db", "h", "v", "b", "s", hosts="fake, missing"))
        self.assertEqual(ctx.exception.code, "unknown_host")
        self.assertEqual(hosts.Host().wake(Native("codex", "x"), "text", {})["status"], "failed")

    def test_whoami_and_status_report_unread_mail(self):
        self.lead.send("worker", "one", form="wake")
        self.lead.send("worker", "two", form="wake")
        self.assertEqual(self.worker.whoami()["self"]["unread"], 2)
        worker_card = next(m for m in self.lead.whoami()["teammates"] if m["alias"] == "worker")
        self.assertEqual(worker_card["unread"], 2)
        self.assertEqual(self.lead.status("worker")["members"][0]["unread"], 2)
        self.worker.check()
        self.assertEqual(self.lead.status("@a")["members"][-1]["unread"], 0)

    def test_notes_are_quiet_and_wait_for_check(self):
        self.lead.hosts = [FakeHost(located={CLAUDE})]
        note = self.lead.send("worker", "build is green", kind="note")
        self.bridge.send.assert_not_called()
        self.assertEqual((note["form"], note["delivery_status"], note["wake_count"]), ("wake", "stored", 0))
        self.assertEqual(note["notice"], {"route": None, "text": None, "coalesced": False, "quiet": True})
        self.lead.send("claude", "status only", kind="note", form="wake")
        self.assertEqual(self.lead.hosts[0].woken, [])
        self.error("invalid_form", self.lead.send, "worker", "x", kind="note", form="inline")
        self.assertEqual(self.worker.whoami()["self"]["unread"], 1)
        # A question still notifies, and its notice counts the waiting note.
        question = self.lead.send("worker", "ready?", kind="question", form="wake")
        self.assertEqual(question["wake_count"], 1)
        self.bridge.send.assert_called_once_with("worker", NOTICE.format(count=2, sender="a/lead"), routing_fd=ANY)
        self.assertEqual([m["kind"] for m in self.worker.check()["messages"]], ["note", "question"])
        self.assertEqual(self.row(note["dispatch_id"])["wake_count"], 0)

    def test_deferred_waker_delivers_one_notice_when_the_target_is_free(self):
        host = FakeHost(located={CLAUDE}, status=["busy", "busy", "queued"])
        self.lead.hosts = [host]
        with patch.object(Service, "_start_waker") as waker:
            first = self.lead.send("claude", "first")
            note = self.lead.send("claude", "fyi", kind="note")
            second = self.lead.send("claude", "second")
        self.assertEqual(waker.call_count, 2)
        result = self.lead.wake_later(CLAUDE, timeout=5, interval=0.01)
        self.assertEqual((result["status"], result["route"], result["attempts"]), ("notified", "host:fake", 1))
        self.assertEqual(result["dispatches"], [first["dispatch_id"], second["dispatch_id"]])
        self.assertEqual(host.woken[-1], (CLAUDE, NOTICE.format(count=3, sender="a/lead")))
        for dispatch in (first, second):
            row = self.row(dispatch["dispatch_id"])
            self.assertEqual((row["delivery_status"], row["wake_count"]), ("queued", 1))
            self.assertIsNotNone(row["woken_at"])
        self.assertEqual((self.row(note["dispatch_id"])["delivery_status"],
                          self.row(note["dispatch_id"])["wake_count"]), ("stored", 0))
        self.assertFalse(Path(self.lead._wake_lock_path(Native("claude", CLAUDE.split(":", 1)[1]))).exists())
        # Mail announced once is not announced again; read mail ends the waker as well.
        self.assertEqual(self.lead.wake_later(CLAUDE, interval=0.01)["status"], "nothing_waiting")
        self.assertEqual(len(host.woken), 3)

        host.statuses = ["busy"]
        with patch.object(Service, "_start_waker"):
            self.lead.send("claude", "third")
        self.assertEqual(self.lead.wake_later(CLAUDE, timeout=0.05, interval=0.01)["status"], "timed_out")
        # One waker per target.
        from session_dns import portable
        lock = os.open(self.lead._wake_lock_path(Native("claude", CLAUDE.split(":", 1)[1])), os.O_CREAT | os.O_RDWR)
        self.addCleanup(os.close, lock)
        portable.flock(lock, portable.LOCK_EX)
        self.assertEqual(self.lead.wake_later(CLAUDE, interval=0.01)["status"], "duplicate")
        self.assertEqual(self.lead._start_waker(Native("claude", CLAUDE.split(":", 1)[1]))["status"], "running")
        portable.flock(lock, portable.LOCK_UN)
        host.statuses = ["unknown"]
        result = self.lead.wake_later(CLAUDE, interval=0.01)
        self.assertEqual((result["status"], result["error"]["code"]), ("unknown", "wake_unconfirmed"))
        self.open(CLAUDE).check()
        self.assertEqual(self.lead.wake_later(CLAUDE, interval=0.01)["status"], "nothing_waiting")
        self.lead.hosts = []
        with patch.object(Service, "_start_waker"):
            self.lead.send("claude", "fourth", form="wake")
        self.assertEqual(self.lead.wake_later(CLAUDE, interval=0.01)["status"], "unroutable")
        self.lead.hosts = [host]
        if os.name != "nt":  # Windows renames no file that is open, and this process holds the registry.
            os.rename(self.config.db, self.path / "moved")
            self.assertEqual(self.lead.wake_later(CLAUDE, interval=0.01)["status"], "registry_gone")

    def downgrade(self):
        """Do what an installer's rollback does to the registry: put back a version-2 file."""
        db = sqlite3.connect(self.config.db)
        db.execute("PRAGMA user_version=2")
        db.close()

    def registry(self):
        db = sqlite3.connect(self.config.db)
        try:
            return (db.execute("PRAGMA user_version").fetchone()[0],
                    db.execute("SELECT COUNT(*), TOTAL(wake_count) FROM dispatches").fetchone())
        finally:
            db.close()

    def run_helper(self, service, work):
        with contextlib.redirect_stdout(io.StringIO()) as log:
            result = _helper(service, work)
        self.assertEqual(json.loads(log.getvalue()), json.loads(json.dumps(result, default=str)))
        return result

    def test_helpers_never_upgrade_a_registry_that_was_rolled_back(self):
        # The supervisor: the registry is rolled back while it waits, so it leaves the sender no settled mail.
        dispatch = self.lead.send("worker", "work")
        before = self.registry()[1]

        def probe(_):
            if not probe.done:
                probe.done = True
                self.downgrade()
                return {"state": "live:running"}
            return {"state": "live:idle"}
        probe.done = False
        self.bridge.probe.side_effect = probe
        supervisor = Service(self.config, self_ref="agy:lead", readonly=True)
        supervisor.adapters["codex"] = self.bridge
        supervisor.view = MagicMock()
        supervisor.view.info.return_value = {"path": None, "last_time": None}
        result = self.run_helper(supervisor, lambda s: s.supervise(dispatch["dispatch_id"], timeout=5, interval=0.01,
                                                                   start_grace=0))
        self.assertEqual((result["event"], result["version"]), ("registry_changed", 2))
        self.assertEqual(self.registry(), (2, before))

        # The waker: rolled back between two busy answers.
        self.lead.close()
        os.unlink(self.config.db)
        self.lead = self.open("agy:lead")
        self.lead.group_create("a", [self.path / "a"])
        self.lead.join("a/lead")
        self.lead.join("a/claude", CLAUDE)
        test = self

        class RolledBack(FakeHost):
            def wake(self, native, text, where):
                test.downgrade()
                return super().wake(native, text, where)
        self.lead.hosts = [RolledBack(located={CLAUDE}, status="busy")]
        with patch.object(Service, "_start_waker"):
            self.lead.send("claude", "first")
        before = self.registry()[1]
        waker = self.open(CLAUDE)
        waker.hosts = self.lead.hosts
        result = self.run_helper(waker, lambda s: s.wake_later(CLAUDE, timeout=5, interval=0.01))
        self.assertEqual((result["event"], result["version"]), ("registry_changed", 2))
        self.assertEqual(self.registry(), (2, before))

        # A helper started on a registry that is already older or gone neither upgrades nor creates it.
        def late():
            helper = self.open(CLAUDE)
            helper.hosts = self.lead.hosts
            return helper
        self.assertEqual(self.run_helper(late(), lambda s: s.wake_later(CLAUDE))["version"], 2)
        self.assertEqual(self.registry()[0], 2)
        self.lead.close()
        os.unlink(self.config.db)
        gone = self.run_helper(late(), lambda s: s.wake_later(CLAUDE))
        self.assertEqual((gone["event"], gone["version"]), ("registry_changed", None))
        self.assertFalse(Path(self.config.db).exists())
        # The interactive CLI still upgrades on first write.
        self.lead = self.open("agy:lead")
        self.lead.group_list()
        self.assertEqual(self.lead.store.version, 4)

    def idle_view(self, service):
        service.view = MagicMock()
        service.view.info.return_value = {"path": None, "last_time": None}
        service.view.read.return_value = {"messages": [], "last_time": None}

    def test_a_refused_report_is_kept_as_mail_and_only_mail_that_can_reach_counts(self):
        with patch.object(Service, "_start_supervisor"):
            spawned = self.lead.spawn("a/child", prompt="do it")
        dispatch = spawned["dispatch"]["dispatch_id"]
        child = self.open("codex:child")
        self.lead_bridge.send.side_effect = Error("bridge_failed", "thread already has an active writer")
        with patch.object(Service, "_start_waker", return_value={"status": "started"}) as waker:
            report = child.report("all done, the result is 42")["dispatch"]
        # Stored as wake mail the lead reads with check; the waker announces it once the queue accepts.
        self.assertEqual((report["form"], report["delivery_status"]), ("wake", "stored"))
        self.assertEqual(report["error"], "thread already has an active writer")
        self.assertEqual((report["notice"]["deferred"], report["notice"]["refused"]["code"]), (True, "bridge_failed"))
        waker.assert_called_once_with(Native("agy", "lead"))
        message, = self.lead.check(peek=True)["messages"]
        self.assertEqual((message["kind"], message["body"]), ("done", "all done, the result is 42"))
        self.bridge.probe.return_value = {"state": "live:idle"}
        self.idle_view(self.lead)
        self.assertEqual(self.lead.supervise(dispatch, timeout=5, interval=0.01, start_grace=0)["status"], "reported")
        # An answer that failed inline and never became mail is not an answer: the sender hears of the stop.
        with self.lead.store.write() as db:
            db.execute("UPDATE dispatches SET form='inline',delivery_status='failed' WHERE dispatch_id=?",
                       (report["dispatch_id"],))
        self.lead_bridge.send.side_effect = None
        result = self.lead.supervise(dispatch, timeout=5, interval=0.01, start_grace=0)
        self.assertEqual((result["status"], result["settled"]["kind"]), ("settled", "settled"))

    def test_a_notice_the_harness_refuses_goes_through_a_front_end(self):
        refusal = Error("bridge_failed", "thread/resume: thread worker already has an active writer")
        self.bridge.send.side_effect = refusal
        host = FakeHost(located={"codex:worker"})
        self.lead.hosts = [host]
        # A terminal UI holds the thread; the pane that shows it takes the notice.
        wake = self.lead.send("worker", "review the diff", form="wake")
        self.assertEqual((wake["delivery_status"], wake["wake_count"], wake["notice"]["route"]),
                         ("queued", 1, "host:fake"))
        self.assertEqual(wake["notice"]["refused"]["message"], refusal.message)
        self.worker.check()
        # An inline task refused the same way becomes wake mail plus a notice through the pane.
        inline = self.lead.send("worker", "short task")
        self.assertEqual((inline["form"], inline["delivery_status"], inline["notice"]["route"]),
                         ("wake", "queued", "host:fake"))
        self.assertEqual(host.woken[-1], ("codex:worker", NOTICE.format(count=1, sender="a/lead")))
        self.assertEqual(self.worker.check()["messages"][0]["body"], "short task")
        # A refused task that no front-end shows may have no session at all: it fails as before.
        self.lead.hosts = []
        self.assertEqual(self.error("bridge_failed", self.lead.send, "worker", "nobody")["dispatch"]["form"], "inline")
        self.lead.hosts = [host]
        # nudge routes the same way.
        self.lead.send("worker", "more", form="wake", rewake=True)
        self.assertEqual(self.lead.nudge("worker")["route"], "host:fake")
        self.worker.check()
        # No front-end shows it either: stored, readable, the refusal kept, and the waker tries later.
        self.lead.hosts = []
        with patch.object(Service, "_start_waker", return_value={"status": "started"}) as waker:
            stored = self.lead.send("worker", "later", form="wake")
        self.assertEqual((stored["delivery_status"], stored["error"], stored["notice"]["deferred"]),
                         ("stored", refusal.message, True))
        waker.assert_called_once_with(Native("codex", "worker"))
        calls = self.bridge.send.call_count
        self.assertEqual(self.lead.wake_later("codex:worker", timeout=0.05, interval=0.01)["status"], "timed_out")
        self.assertEqual(self.bridge.send.call_count, calls + 1)  # A refusing harness is asked once a minute.
        self.bridge.send.side_effect = None
        self.assertEqual(self.lead.wake_later("codex:worker", interval=0.01)["status"], "notified")
        self.assertEqual(self.row(stored["dispatch_id"])["wake_count"], 1)
        # An unconfirmed notice may have arrived: it is not repeated by a waker.
        self.bridge.send.side_effect = Error("bridge_timeout", "no answer", unconfirmed=True)
        with patch.object(Service, "_start_waker") as waker:
            details = self.error("bridge_timeout", self.lead.send, "worker", "again", form="wake", rewake=True)
        self.assertEqual(details["dispatch"]["delivery_status"], "unknown")
        waker.assert_not_called()

    def test_a_waker_announces_mail_that_arrived_while_it_delivered(self):
        host = FakeHost(located={CLAUDE}, status=["busy", "queued", "busy", "queued"])
        self.lead.hosts = [host]
        with patch.object(Service, "_start_waker"):
            first = self.lead.send("claude", "first")
        sender = self.open("agy:lead")
        sender.hosts = [host]
        annotate = self.lead._annotate

        def meanwhile(*natives):
            # Mail sent just after the waker's notice finds the waker running and starts none.
            if len(host.woken) == 2:
                with patch.object(Service, "_start_waker", return_value={"status": "running"}):
                    sender.send("claude", "meanwhile")
            annotate(*natives)
        self.lead._annotate = meanwhile
        result = self.lead.wake_later(CLAUDE, timeout=5, interval=0.01)
        self.assertEqual(result["status"], "notified")
        self.assertEqual(len(result["dispatches"]), 2)
        self.assertEqual(result["dispatches"][0], first["dispatch_id"])
        self.assertEqual([row["wake_count"] > 0 for row in self.lead.store.db.execute(
            "SELECT wake_count FROM dispatches WHERE target_native_id=? ORDER BY rowid",
            (CLAUDE.split(":", 1)[1],))], [True, True])

    def marking(self):
        """Give the fake Codex adapter an unread marker. Returns the started read markers' targets."""
        self.bridge.supports_mark_read = True
        self.bridge.mark_read.return_value = {"status": "marked", "turns": 1}
        started = []

        def detach(service, bootstrap, job, log_path, what):
            self.assertIn("_mark_main", bootstrap)
            self.assertEqual((what, log_path.parent.name), ("the read marker", "watch"))
            started.append(job["target"])
            return {"status": "started"}
        detached = patch.object(Service, "_detach", autospec=True, side_effect=detach)
        detached.start()
        self.addCleanup(detached.stop)
        return started

    def test_wait_marks_a_turn_read_only_after_a_normal_end(self):
        started = self.marking()
        self.bridge.probe.return_value = {"state": "live:idle"}
        with patch("session_dns.service._WAIT_DISPATCH_START_GRACE", 0.0):
            sent = self.lead.send("worker", "quick", wait=True, interval=0.01)
        member, = sent["wait"]["members"]
        self.assertEqual(member["read"], {"status": "marked", "turns": 1})
        # The client message IDs of what session-dns delivered there tell its turns from the owner's.
        self.bridge.mark_read.assert_called_once_with("worker", {"m"})
        # The wait saw the end and marked it: no read marker is started.
        self.assertEqual(started, [])
        # A timeout, a blocked turn or an end not seen live is never marked.
        for state in ("live:running", "live:blocked", "offline"):
            self.bridge.probe.return_value = {"state": state}
            waited = self.lead.wait(["worker"], timeout=0.05, interval=0.01)
            self.assertNotIn("read", waited["members"][0])
        self.assertEqual(self.bridge.mark_read.call_count, 1)
        # A harness without an unread marker adds nothing.
        self.bridge.supports_mark_read = False
        self.bridge.probe.return_value = {"state": "live:idle"}
        self.assertNotIn("read", self.lead.wait(["worker"], interval=0.01)["members"][0])
        # A failing marker is reported as kept, never raised.
        self.bridge.supports_mark_read = True
        self.bridge.mark_read.side_effect = RuntimeError("socket closed")
        self.assertEqual(self.lead.wait(["worker"], interval=0.01)["members"][0]["read"],
                         {"status": "kept", "reason": "Could not mark read: socket closed"})

    def test_supervise_marks_read_after_an_idle_end_before_telling_the_sender(self):
        self.marking()
        self.idle_view(self.lead)
        with patch.object(Service, "_start_supervisor"):
            dispatch = self.lead.send("worker", "work", notify=True)
        states = iter([{"state": "live:running"}, {"state": "live:idle"}])
        self.bridge.probe.side_effect = lambda _: next(states)
        order = []
        self.bridge.mark_read.side_effect = lambda *_: order.append("read") or {"status": "marked", "turns": 1}
        self.lead_bridge.send.side_effect = lambda *_, **__: order.append("told") or {
            "status": "queued", "queue_id": "q2", "clientUserMessageId": "m2"}
        result = self.lead.supervise(dispatch["dispatch_id"], timeout=5, interval=0.01, start_grace=0)
        self.assertEqual((result["status"], result["read"]), ("settled", {"status": "marked", "turns": 1}))
        self.assertEqual(order, ["read", "told"])
        # Not on a timeout, and not while blocked.
        self.bridge.probe.side_effect = None
        for state in ("live:running", "live:blocked"):
            self.bridge.probe.return_value = {"state": state}
            with patch.object(Service, "_start_supervisor"):
                again = self.lead.send("worker", "more", notify=True)
            result = self.lead.supervise(again["dispatch_id"], timeout=0.05, interval=0.01, start_grace=0)
            self.assertEqual(result["state"], "timeout")
            self.assertNotIn("read", result)
        self.assertEqual(self.bridge.mark_read.call_count, 1)

    def test_a_read_marker_follows_mail_nobody_else_watches(self):
        started = self.marking()
        self.bridge.probe.return_value = {"state": "live:idle"}
        receipt = self.lead.send("worker", "plain")
        self.assertEqual(receipt["mark_read"]["status"], "started")
        self.assertEqual(started, ["codex:worker"])
        with patch.object(Service, "_start_supervisor"):
            spawned = self.lead.spawn("a/child", prompt="build it", notify=False)
        self.assertEqual(spawned["dispatch"]["mark_read"]["status"], "started")
        self.assertEqual(started[-1], "codex:child")
        # A report and a reply start one for the session they reach.
        child = self.open("codex:child")
        child.report("built", to="worker")
        self.assertEqual(started[-1], "codex:worker")
        message, = [m for m in self.worker.inbox()["messages"] if m["kind"] == "done"]
        self.worker.reply(message["id"], "thanks")
        self.assertEqual(started[-1], "codex:child")
        count = len(started)
        # None for a note, a duplicate, a wait that saw the end, or a send a supervisor watches.
        self.lead.send("worker", "fyi", kind="note")
        self.lead.send("worker", "plain", idempotency_key="k")
        self.lead.send("worker", "plain", idempotency_key="k")
        self.assertEqual(len(started), count + 1)
        with patch("session_dns.service._WAIT_DISPATCH_START_GRACE", 0.0):
            self.lead.send("worker", "quick", wait=True, interval=0.01)
            self.bridge.spawn.return_value = {"status": "created", "threadId": "waited"}
            self.lead.spawn("a/waited", prompt="go", wait=True, interval=0.01, notify=False)
        with patch.object(Service, "_start_supervisor", return_value={"status": "started"}):
            watched = self.lead.send("worker", "notify", notify=True)
            self.bridge.spawn.return_value = {"status": "created", "threadId": "watched"}
            self.lead.spawn("a/watched", prompt="go")
        self.assertNotIn("mark_read", watched)
        self.assertEqual(len(started), count + 1)
        # A wait that timed out leaves the turn to a read marker.
        self.worker.check()
        self.bridge.probe.return_value = {"state": "live:running"}
        self.lead.send("worker", "slow", wait=True, timeout=0.05, interval=0.01)
        self.assertEqual(len(started), count + 2)
        # SESSION_DNS_MARK_READ=0 turns it all off.
        import dataclasses
        quiet = self.open("agy:lead")
        quiet.config = dataclasses.replace(self.config, mark_read=False)
        self.assertNotIn("mark_read", quiet.send("worker", "off"))
        self.bridge.probe.return_value = {"state": "live:idle"}
        self.assertNotIn("read", quiet.wait(["worker"], interval=0.01)["members"][0])
        self.assertEqual(quiet.mark_read(["worker"])["targets"][0]["status"], "kept")
        self.assertEqual(len(started), count + 2)

    def test_the_waker_and_nudge_start_a_read_marker_after_a_notice(self):
        started = self.marking()
        self.bridge.send.side_effect = Error("bridge_failed", "thread worker already has an active writer")
        with patch.object(Service, "_start_waker", return_value={"status": "started"}):
            stored = self.lead.send("worker", "later", form="wake")
        self.assertEqual((stored["delivery_status"], started), ("stored", []))
        self.bridge.send.side_effect = None
        result = self.lead.wake_later("codex:worker", interval=0.01)
        self.assertEqual((result["status"], result["mark_read"]["status"]), ("notified", "started"))
        self.assertEqual(started, ["codex:worker"])
        self.assertEqual(self.lead.nudge("worker")["mark_read"]["status"], "started")
        self.assertEqual(started, ["codex:worker"] * 2)

    def test_one_read_marker_per_target_watches_until_deliveries_stop(self):
        self.marking()
        marker = self.anonymous(readonly=True)
        marker.adapters["codex"] = self.bridge
        marker.helper = True
        self.bridge.probe.return_value = {"state": "live:idle"}
        # The first end finds the thread active again, the second a delivery made meanwhile.
        results = iter([{"status": "kept", "reason": "active"}, {"status": "marked", "turns": 1},
                        {"status": "marked", "turns": 2}])

        def mark(native_id, ours):
            result = next(results)
            if result.get("turns") == 1:
                self.lead.send("worker", "meanwhile")
            return result
        self.bridge.mark_read.side_effect = mark
        with patch("sys.stdout", new_callable=io.StringIO) as log:
            result = marker.mark_when_done("codex:worker", timeout=5, interval=0.01, start_grace=0)
        self.assertEqual((result["status"], result["rounds"], result["read"]),
                         ("marked", 3, {"status": "marked", "turns": 2}))
        self.assertEqual([json.loads(line)["status"] for line in log.getvalue().splitlines()],
                         ["kept", "marked", "marked"])
        self.assertFalse(Path(marker._mark_lock_path(Native("codex", "worker"))).exists())
        # A running marker is enough: a second one ends at once, and a sender does not start another.
        from session_dns import portable
        lock = os.open(marker._mark_lock_path(Native("codex", "worker")), os.O_CREAT | os.O_RDWR)
        self.addCleanup(os.close, lock)
        portable.flock(lock, portable.LOCK_EX)
        self.assertEqual(marker.mark_when_done("codex:worker", interval=0.01)["status"], "duplicate")
        self.assertEqual(self.lead.send("worker", "busy")["mark_read"]["status"], "running")
        # A turn that never ends in time, or ends in a closed window, is not marked.
        portable.flock(lock, portable.LOCK_UN)
        self.bridge.probe.return_value = {"state": "live:running"}
        self.assertEqual(marker.mark_when_done("codex:worker", timeout=0.05, interval=0.01)["status"], "timeout")

    def test_a_watcher_starts_whenever_the_end_was_not_seen(self):
        self.idle_view(self.lead)
        # Delivery ends unconfirmed: the message may have arrived, so the supervisor starts all the same.
        self.lead.hosts = [FakeHost(located={CLAUDE}, status="unknown")]
        with patch.object(Service, "_start_supervisor", return_value={"status": "started"}) as supervisor:
            details = self.error("wake_unconfirmed", self.lead.send, "claude", "review", notify=True)
            self.assertEqual((details["dispatch"]["delivery_status"], details["watch"]), ("unknown", {"status": "started"}))
            supervisor.assert_called_once_with(details["dispatch"]["dispatch_id"])
            # A failed delivery reached nobody: no watcher.
            self.lead.hosts = [FakeHost(located={CLAUDE}, status="failed")]
            self.assertNotIn("watch", self.error("wake_failed", self.lead.send, "claude", "again", notify=True))
            self.assertEqual(supervisor.call_count, 1)
            # A wait that returned without seeing the end leaves the watching to the supervisor.
            with patch("session_dns.service._WAIT_DISPATCH_START_GRACE", 0.0):
                self.bridge.probe.return_value = {"state": "offline", "reason": "not loaded"}
                unseen = self.lead.send("worker", "work", notify=True, wait=True, interval=0.01)
                self.assertEqual(unseen["wait"]["members"][0]["observed"], False)
                self.assertEqual(unseen["watch"], {"status": "started"})
                self.bridge.probe.return_value = {"state": "live:blocked", "reason": "waiting on approval"}
                blocked = self.lead.send("worker", "risky", notify=True, wait=True, interval=0.01)
                self.assertEqual((blocked["wait"]["timed_out"], blocked["wait"]["members"][0]["state"]),
                                 (False, "blocked"))
                self.assertEqual(blocked["watch"], {"status": "started"})
                self.bridge.probe.return_value = {"state": "live:idle"}
                seen = self.lead.send("worker", "quick", notify=True, wait=True, interval=0.01)
                self.assertNotIn("watch", seen)
            self.assertEqual(supervisor.call_count, 3)

    def test_reply_watches_a_spawned_session_it_restarts(self):
        with patch.object(Service, "_start_supervisor", return_value={"status": "started"}) as supervisor:
            self.lead.spawn("a/child", prompt="do it", notify=False)
            child = self.open("codex:child")
            asked = child.send("lead", "which branch?", kind="question", form="wake")
            done = child.report("first part done")["dispatch"]
            self.worker.send("lead", "by the way?", kind="question", form="wake")
            other = self.lead.check()["messages"][-1]
            # An answer to a question or a report of a session the caller spawned restarts it: watched.
            self.assertEqual(self.lead.reply(asked["dispatch_id"], "main")["watch"], {"status": "started"})
            self.assertEqual(self.lead.reply(done["dispatch_id"], "now the tests")["watch"], {"status": "started"})
            self.assertNotIn("watch", self.lead.reply(done["dispatch_id"], "fyi", notify=False))
            # Another session's question is answered without a watcher, unless asked for.
            self.assertNotIn("watch", self.lead.reply(other["id"], "nothing"))
            self.assertIn("watch", self.lead.reply(other["id"], "and watch", notify=True))
        self.assertEqual(supervisor.call_count, 3)

    def test_settled_says_when_the_message_was_never_read(self):
        self.idle_view(self.lead)
        host = FakeHost(located={CLAUDE}, status="busy")
        self.lead.hosts = [host]
        with patch.object(Service, "_start_waker"):
            stored = self.lead.send("claude", "please review")["dispatch_id"]
        host.statuses = ["idle"]
        host.state = lambda native, recorded=None: "idle"
        clock = [0.0]
        self.lead.clock, self.lead.sleep = (lambda: clock[0]), (lambda s: clock.__setitem__(0, clock[0] + s))
        body = self.lead.supervise(stored, interval=5)["settled"]["body"]
        self.assertEqual(body, f"a/claude stopped (idle, observed in fake) after message {stored}. "
                               f"No notice reached it; message {stored} is unread.")
        host.statuses = ["unknown"]
        with patch.object(Service, "_start_waker"):
            unsure = self.error("wake_unconfirmed", self.lead.send, "claude", "again", rewake=True)["dispatch"]
        body = self.lead.supervise(unsure["dispatch_id"], interval=5)["settled"]["body"]
        self.assertIn(f"Its notice was not confirmed; message {unsure['dispatch_id']} is unread.", body)
        self.open(CLAUDE).check()
        host.statuses = ["queued"]
        read = self.lead.send("claude", "read me")["dispatch_id"]
        self.open(CLAUDE).check()
        self.assertTrue(self.lead.supervise(read, interval=5)["settled"]["body"].endswith(f"message {read}."))

    def test_an_approval_is_not_an_end_and_is_reported_once(self):
        self.idle_view(self.lead)
        dispatch = self.lead.send("worker", "risky change")["dispatch_id"]
        states = iter(["live:running", "live:blocked", "live:blocked", "live:running", "live:blocked", "live:idle"])
        self.bridge.probe.side_effect = lambda _: {"state": next(states), "reason": "fixture"}
        result = self.lead.supervise(dispatch, timeout=5, interval=0.01, start_grace=0)
        self.assertEqual((result["status"], result["state"]), ("settled", "idle"))
        blocked, settled = self.lead.check()["messages"]
        self.assertEqual((blocked["kind"], blocked["reply_to"], blocked["body"]), (
            "settled", dispatch, f"a/worker is waiting at an approval or question after message {dispatch}; "
                                 "still watching."))
        self.assertEqual(settled["body"], f"a/worker stopped (idle) after message {dispatch}.")
        # status --live shows it, and wait returns for it: the caller has to act.
        self.bridge.probe.side_effect = None
        self.bridge.probe.return_value = {"state": "live:blocked", "source": "codex", "reason": "approval"}
        self.assertEqual(self.lead.status("worker", live=True)["members"][0]["state"], "live:blocked")
        waited = self.lead.wait(["worker"], timeout=5, interval=0.01)
        self.assertEqual((waited["timed_out"], waited["settled"], waited["members"][0]["state"]),
                         (False, ["a/worker"], "blocked"))

    def test_settled_carries_the_last_message_whoever_saw_the_end(self):
        (self.path / "log").write_text("x")
        self.lead.view = MagicMock()
        self.lead.view.info.return_value = {"path": str(self.path / "log"), "last_time": None}
        self.lead.view.read.return_value = {"path": str(self.path / "log"), "messages": [{"text": "all  green"}]}
        host = FakeHost(located={CLAUDE})
        host.state = lambda native, recorded=None: "idle"
        self.lead.hosts = [host]
        self.lead.join("a/dsh", "dsh:worker2")
        self.lead.adapters["dsh"] = MagicMock(supports_send=True, supports_probe=True)
        self.lead.adapters["dsh"].send.return_value = {"status": "queued", "queue_id": "q", "clientUserMessageId": "m"}
        self.lead.adapters["dsh"].probe.return_value = {"state": "offline"}
        dispatch = self.lead.send("dsh", "work")["dispatch_id"]
        clock = [0.0]
        self.lead.clock, self.lead.sleep = (lambda: clock[0]), (lambda s: clock.__setitem__(0, clock[0] + s))
        host.locate = lambda native, recorded=None: {"pane_id": "1"}
        result = self.lead.supervise(dispatch, interval=5)
        self.assertEqual(result["observed"], "fake")
        self.assertTrue(result["settled"]["body"].endswith("\nLast message: all green"))

    def test_report_goes_to_whoever_gave_the_work(self):
        with patch.object(Service, "_start_supervisor"):
            self.lead.spawn("a/child", prompt="first part", notify=False)
        child = self.open("codex:child")
        # Only the spawn's own prompt so far: the spawner, as before.
        self.assertEqual(child.report("first part done")["dispatch"]["target_native_id"], "lead")
        # A newer task from another session: the report answers that one.
        foreign = self.open("codex:foreign")
        task = foreign.send("a/child", "second part", cross_group=True, form="wake")
        report = child.report("second part done")["dispatch"]
        self.assertEqual((report["target_native_id"], report["reply_to"]), ("foreign", task["dispatch_id"]))
        # A session nobody spawned reports to the sender of the newest task or question.
        self.assertIsNone(self.worker.report("nothing")["notified"])
        asked = self.lead.send("worker", "is it safe?", kind="question", form="wake")
        report = self.worker.report("yes, safe")["dispatch"]
        self.assertEqual((report["target_native_id"], report["reply_to"]), ("lead", asked["dispatch_id"]))
        # With nobody to tell, the report says so and how to send it.
        alone = self.open(CLAUDE).report("alone")
        self.assertEqual((alone["notified"], alone["dispatch"]["delivery_status"]), (None, "recorded"))
        self.assertIn("--to REF", alone["hint"])

    def test_a_report_with_nobody_to_tell_is_recorded(self):
        failed = self.worker.report("stuck", failed=True, handoff="needs a key")
        record = failed["dispatch"]
        self.assertEqual((failed["notified"], record["kind"], record["form"], record["delivery_status"]),
                         (None, "failed", "record", "recorded"))
        self.assertEqual(record["body"], "stuck\n\nHandoff: needs a key")
        self.assertIn("session-dns report --failed '<summary>' --to REF", failed["hint"])
        self.assertEqual(failed["member"]["status_note"], "Failed: stuck")
        # It is the worker's own record, not mail: no mailbox lists it and nothing announces it.
        self.assertEqual((self.worker.inbox()["messages"], self.worker.check()["messages"]), ([], []))
        self.error("not_addressee", self.worker.reply, record["dispatch_id"], "answer")
        node = self.lead.tree("worker")["roots"][0]
        self.assertEqual((node["last_report"]["kind"], node["last_report"]["id"]), ("failed", record["dispatch_id"]))
        self.assertIsNone(node["last_dispatch"])
        # A session spawned from a terminal with no parent: its report reaches nobody and is bound to nothing,
        # so its first task stays in flight until the turn that carries it ends.
        self.bridge.spawn.return_value = {"status": "created", "threadId": "orphan"}
        terminal = self.anonymous()
        terminal.adapters["codex"] = self.bridge
        orphan_task = terminal.spawn("a/orphan", prompt="alone")["dispatch"]["dispatch_id"]
        self.assertEqual(len(self.lead.tree("orphan")["roots"][0]["in_flight"]), 1)
        self.assertEqual(self.open("codex:orphan").report("done alone")["dispatch"]["form"], "record")
        node = self.lead.tree("orphan")["roots"][0]
        self.assertEqual(([item["dispatch_id"] for item in node["in_flight"]], node["status_note"],
                          node["last_report"]["kind"]), ([orphan_task], "Done: done alone", "done"))
        with self.lead.store.write() as db:
            db.execute("UPDATE dispatches SET closed_at=updated_at WHERE dispatch_id=?", (orphan_task,))
        self.assertEqual(self.lead.tree("orphan")["roots"][0]["in_flight"], [])
        # A session spawned by an unregistered caller with an identity reports to that caller.
        self.bridge.spawn.return_value = {"status": "created", "threadId": "kid"}
        loner = self.open("codex:loner")
        with patch.object(Service, "_start_supervisor"):
            first = loner.spawn("a/kid", prompt="do it")["dispatch"]["dispatch_id"]
        report = self.open("codex:kid").report("did it")["dispatch"]
        self.assertEqual((report["target_native_id"], report["reply_to"]), ("loner", first))

    def test_an_open_task_draws_the_report_before_a_newer_question(self):
        from session_dns.cli import _report_result
        with patch.object(Service, "_start_supervisor"):
            first = self.lead.spawn("a/child", prompt="build it", notify=False)["dispatch"]["dispatch_id"]
        child = self.open("codex:child")
        # A peer asks something later; the lead's task is still open.
        asked = self.worker.send("child", "which port?", kind="question", form="wake")
        report = child.report("built")
        self.assertEqual((report["dispatch"]["target_native_id"], report["dispatch"]["reply_to"]), ("lead", first))
        self.assertEqual(report["unanswered"], {"id": asked["dispatch_id"], "from": "a/worker",
                                                "reply_command": f"session-dns reply {asked['dispatch_id']} '<text>'"})
        self.assertNotIn("parent_copy", report)
        self.assertEqual(_report_result(report).splitlines()[-1],
                         f"Question {asked['dispatch_id']} from a/worker is still unanswered: "
                         f"session-dns reply {asked['dispatch_id']} '...'")
        self.assertEqual([m["kind"] for m in self.worker.inbox()["messages"]], [])
        # That task is closed now: the next report answers the question, then the parent has it.
        again = child.report("port 8080")
        self.assertEqual((again["dispatch"]["target_native_id"], again["dispatch"]["reply_to"]),
                         ("worker", asked["dispatch_id"]))
        self.assertNotIn("unanswered", again)
        self.assertEqual(again["parent_copy"]["target_native_id"], "lead")
        self.assertEqual(child.report("all done")["dispatch"]["target_native_id"], "lead")
        # A task sent later, not by spawn, beats an older question too; a reply does not close it.
        task = self.lead.send("child", "next part", form="wake")
        question = self.worker.send("child", "still 8080?", kind="question", form="wake")
        child.reply(task["dispatch_id"], "on it")
        report = child.report("next part done")
        self.assertEqual((report["dispatch"]["target_native_id"], report["dispatch"]["reply_to"]),
                         ("lead", task["dispatch_id"]))
        self.assertEqual(report["unanswered"]["id"], question["dispatch_id"])

    def test_only_letters_the_member_received_choose_its_report(self):
        from session_dns.remote import Reply
        task = self.lead.send("worker", "build it")
        # A newer task whose delivery the harness refused never reached the worker.
        self.bridge.send.side_effect = Error("bridge_failed", "refused")
        claude = self.open(CLAUDE)
        refused = self.error("bridge_failed", claude.send, "worker", "and this")["dispatch"]
        self.bridge.send.side_effect = None
        self.error("not_addressee", self.worker.check, message_id=refused["dispatch_id"])
        report = self.worker.report("built")["dispatch"]
        self.assertEqual((report["target_native_id"], report["reply_to"]), ("lead", task["dispatch_id"]))
        # A letter for a session on another machine with the same native ID is this machine's outbound copy.
        self.lead.machine_add("beta", "beta-host")
        answer = Reply(0, json.dumps({"dispatch_id": "far", "delivery_status": "queued"}), "")
        with patch("session_dns.service.remote.run", return_value=answer):
            away = claude.send("beta:codex:worker", "remote work", notify=False)
        self.assertEqual((away["form"], away["target_native_id"]), ("remote", "worker"))
        self.error("not_addressee", self.worker.check, message_id=away["dispatch_id"])
        self.assertNotIn(away["dispatch_id"], [m["id"] for m in self.worker.inbox(all=True)["messages"]])
        self.assertIsNone(self.worker.report("nothing else")["notified"])

    def test_a_report_the_recipient_refused_leaves_the_task_open(self):
        from session_dns.remote import Reply
        self.lead.machine_add("beta", "beta-host")
        self.worker.set_parent("self", "lead")
        task = self.lead.send("worker", "build there", from_host="beta", from_ref="dsh:boss", from_label="room/boss",
                              from_dispatch="far-1", form="wake")
        refusal = Reply(1, json.dumps({"error": {"code": "target_busy", "message": "not now"}}), "")
        with patch("session_dns.service.remote.run", return_value=refusal):
            self.error("target_busy", self.worker.report, "built")
        accepted = Reply(0, json.dumps({"dispatch_id": "far-2", "delivery_status": "queued"}), "")
        with patch("session_dns.service.remote.run", return_value=accepted) as run:
            report = self.worker.report("built")["dispatch"]
        self.assertEqual((report["form"], report["target_machine"], report["reply_to"]),
                         ("remote", "beta", task["dispatch_id"]))
        args = run.call_args.args[2]
        self.assertEqual(args[args.index("--reply-to") + 1], "far-1")
        # Now it is closed: the next report goes to the parent.
        self.assertEqual(self.worker.report("more")["dispatch"]["target_native_id"], "lead")

    def test_a_key_that_looks_like_a_first_task_is_refused(self):
        sub = self.open("codex:sub")
        sub.join("a/sub")
        self.worker.set_parent("self", "lead")
        for send in (lambda: sub.send("worker", "qa", idempotency_key="spawn-qa"),
                     lambda: sub.send("@a", "qa", idempotency_key="spawn-qa"),
                     lambda: sub.ask("worker", "qa?", idempotency_key="spawn-qa"),
                     lambda: self.lead.send("worker", "qa", idempotency_key="spawn-qa", from_host="beta",
                                            from_ref="dsh:boss"),
                     # Either prefix, in any case, on every entry that takes a key, spawn included.
                     lambda: sub.send("worker", "qa", idempotency_key="SPAWN-qa"),
                     lambda: sub.send("worker", "qa", idempotency_key="staff-first:qa"),
                     lambda: sub.send("@a", "qa", idempotency_key="Staff-First:a/worker:x"),
                     lambda: sub.ask("worker", "qa?", idempotency_key="STAFF-FIRST:qa"),
                     lambda: sub.spawn("a/new", prompt="go", idempotency_key="spawn-qa"),
                     lambda: sub.spawn("beta:a/new", prompt="go", idempotency_key="Spawn-qa"),
                     lambda: sub.spawn("beta:a/new", prompt="go", idempotency_key="staff-first:a/new:x"),
                     lambda: self.lead.spawn("a/new", prompt="go", idempotency_key="staff-first:x", from_host="beta",
                                             from_ref="dsh:boss"),
                     # Exactly the bare words too: a broadcast appends ":<recipient>" to its key.
                     lambda: sub.send("@a", "qa", idempotency_key="staff-first"),
                     lambda: sub.send("@a", "qa", idempotency_key="Staff-First"),
                     lambda: sub.send("worker", "qa", idempotency_key="SPAWN"),
                     lambda: sub.ask("worker", "qa?", idempotency_key="spawn")):
            with self.assertRaises(Error) as ctx:
                send()
            self.assertEqual(ctx.exception.code, "reserved_key")
            self.assertIn("reserved for the first task of a spawn", ctx.exception.message)
        # An ordinary key: the task is the sub's, and so is the report.
        task = sub.send("worker", "qa", idempotency_key="qa-1")
        report = self.worker.report("checked")["dispatch"]
        self.assertEqual((report["target_native_id"], report["reply_to"]), ("sub", task["dispatch_id"]))

    def test_a_report_to_a_named_recipient_closes_its_task(self):
        with patch.object(Service, "_start_supervisor"):
            first = self.lead.spawn("a/child", prompt="build it", notify=False)["dispatch"]["dispatch_id"]
        child = self.open("codex:child")
        # --to parent: the parent stands for the spawn's first task, which the report closes.
        report = child.report("built", to="parent")["dispatch"]
        self.assertEqual((report["target_native_id"], report["reply_to"]), ("lead", first))
        self.assertIsNone(child.report("again")["dispatch"]["reply_to"])
        # A named sender of an open task: bound to the newest one of that sender.
        older = self.lead.send("child", "part one", form="wake")
        newer = self.lead.send("child", "part two", form="wake")
        peer = self.worker.send("child", "help me", form="wake")
        report = child.report("part two done", to="a/lead")["dispatch"]
        self.assertEqual((report["target_native_id"], report["reply_to"]), ("lead", newer["dispatch_id"]))
        # Someone who gave no open task: unbound, and the tasks stay open.
        report = child.report("fyi", to="a/claude")["dispatch"]
        self.assertEqual((report["target_native_id"], report["reply_to"]), (CLAUDE.split(":", 1)[1], None))
        self.assertEqual(child.report("helped")["dispatch"]["reply_to"], peer["dispatch_id"])
        self.assertEqual(child.report("part one done", to="lead")["dispatch"]["reply_to"], older["dispatch_id"])

    def test_a_first_note_starts_a_turn_where_a_note_would_not(self):
        # Over the queue's limit: stored, with the one-line notice.
        self.bridge.spawn.return_value = {"status": "created", "threadId": "standby"}
        long = "x" * 5000
        first = self.lead.spawn("a/standby", prompt=long, first_kind="note", notify=False)["dispatch"]
        self.assertEqual((first["kind"], first["form"], first["wake_count"]), ("note", "wake", 1))
        self.assertFalse(first["notice"].get("quiet"))
        self.assertEqual(self.bridge.send.call_args.args, ("standby", NOTICE.format(count=1, sender="a/lead")))
        # A session that only a front-end shows: the notice goes there.
        host = FakeHost(located={CLAUDE})
        self.lead.hosts = [host]
        shown = self.lead._send(CLAUDE, "stand by", "staff-first:a/claude:x", True, None, kind="note",
                                starts_turn=True)
        self.assertEqual((shown["kind"], shown["form"], shown["delivery_status"]), ("note", "wake", "queued"))
        (woken, text), = host.woken
        self.assertEqual(woken, CLAUDE)
        self.assertIn("1 new message(s) from a/lead", text)
        # A notice asked for later (an agy or Claude Code runner, the Stop hook) still counts it as due.
        self.assertIn("new message(s)", Service.late_notice(self.config, CLAUDE))
        # An ordinary note still never prompts, and only a first message may.
        self.bridge.send.reset_mock()
        quiet = self.lead.send("worker", "fyi", kind="note")
        self.assertTrue(quiet["notice"]["quiet"])
        self.bridge.send.assert_not_called()
        self.assertIsNone(Service.late_notice(self.config, "codex:worker"))
        self.error("invalid_argument", self.lead._send, "worker", "x", "plain", True, None, kind="note",
                   starts_turn=True)

    def test_report_to_the_parent_and_a_copy_for_it(self):
        sub = self.open("codex:sub")
        sub.join("a/sub")
        self.worker.set_parent("self", "sub")
        # Work from another session: the report answers it, and the parent hears of it in one line.
        task = self.lead.send("worker", "fix the build", form="wake")
        report = self.worker.report("fixed the build\nand more")
        self.assertEqual((report["dispatch"]["target_native_id"], report["dispatch"]["reply_to"]),
                         ("lead", task["dispatch_id"]))
        copy = report["parent_copy"]
        self.assertEqual((copy["kind"], copy["target_native_id"]), ("note", "sub"))
        note, = sub.inbox()["messages"]
        self.assertEqual(note["body"], f"a/worker reported done to a/lead (message {report['dispatch']['dispatch_id']}): "
                                       "fixed the build")
        # --to parent names the parent; nothing is copied to the recipient itself.
        to_parent = self.worker.report("for you", to="parent")
        self.assertEqual(to_parent["dispatch"]["target_native_id"], "sub")
        self.assertNotIn("parent_copy", to_parent)
        # Any other explicit recipient is copied too.
        self.assertEqual(self.worker.report("told", to="lead")["parent_copy"]["target_native_id"], "sub")
        self.assertEqual([m["kind"] for m in sub.inbox()["messages"]], ["note", "done", "note"])
        # Without a parent, --to parent is refused.
        self.error("no_parent", self.open(CLAUDE).report, "x", to="parent")

    def test_a_letter_to_a_room_or_a_role_goes_to_each_member(self):
        sent = self.lead.send("@a", "pull main first")
        self.assertEqual((sent["broadcast"], sent["room"], sent["role"], sent["kind"], sent["sent"], sent["errors"]),
                         ("@a", "a", None, "note", 2, []))
        # Never to the sender; one note per member, each its own message.
        self.assertEqual([entry["to"] for entry in sent["results"]], ["a/claude", "a/worker"])
        self.assertEqual({(e["dispatch"]["kind"], e["dispatch"]["form"]) for e in sent["results"]}, {("note", "wake")})
        self.assertEqual(len({e["dispatch"]["dispatch_id"] for e in sent["results"]}), 2)
        self.bridge.send.assert_not_called()
        self.assertEqual([m["body"] for m in self.worker.check()["messages"]], ["pull main first"])
        # A key is derived per member, so the same broadcast again sends nothing new.
        keyed = self.lead.send("@a", "once", idempotency_key="k")
        self.assertEqual([e["dispatch"]["idempotency_key"] for e in keyed["results"]], [f"k:{CLAUDE}", "k:codex:worker"])
        again = self.lead.send("@a", "once", idempotency_key="k")
        self.assertTrue(all(e["dispatch"].get("deduplicated") for e in again["results"]))
        # @room:role picks members by role, without case; a task there is asked for explicitly.
        self.lead.join("a/rev", "codex:rev", role="Reviewer")
        task = self.lead.send("@a:reviewer", "review the diff", kind="task")
        entry, = task["results"]
        self.assertEqual((entry["to"], entry["dispatch"]["kind"], entry["dispatch"]["form"]), ("a/rev", "task", "inline"))
        self.assertEqual(self.bridge.send.call_args.args[0], "rev")
        self.error("no_recipients", self.lead.send, "@a:nobody", "hello")
        # A task to every member: one that cannot take it fails alone.
        everyone = self.lead.send("@a", "build", kind="task")
        self.assertEqual((everyone["sent"], [e["to"] for e in everyone["errors"]]), (2, ["a/claude"]))
        self.assertEqual(everyone["errors"][0]["code"], "unsupported_send")
        # Another room needs the same confirmation as a single message; one recipient options are refused.
        self.error("cross_group", self.lead.send, "@b", "hello")
        self.assertEqual(self.lead.send("@b", "hello", cross_group=True)["results"][0]["to"], "b/foreign")
        self.error("invalid_argument", self.lead.send, "@a", "hello", wait=True)
        self.error("invalid_argument", self.lead.send, "@a", "hello", notify=True)
        self.error("invalid_form", self.lead.send, "@a", "hello", form="inline")
        self.error("group_not_found", self.lead.send, "@missing", "hello")
        # A terminal is no member, so it writes to all of them.
        self.assertEqual(self.anonymous().send("@b", "from outside")["sent"], 1)

    def test_a_manager_lists_mail_as_headers_and_opens_one_letter(self):
        first = self.lead.send("worker", "\nplan the release\nwith details", form="wake")
        long = self.lead.send("worker", "y" * 300, kind="question", form="wake")
        note = self.lead.send("worker", "fyi", kind="note")
        brief = self.worker.check(brief=True)
        self.assertTrue(brief["brief"])
        self.assertEqual([(m["id"], m["kind"], m["from"]) for m in brief["messages"]],
                         [(first["dispatch_id"], "task", "a/lead"), (long["dispatch_id"], "question", "a/lead"),
                          (note["dispatch_id"], "note", "a/lead")])
        head = brief["messages"][0]
        self.assertEqual((head["first_line"], head["body_length"], head["from_ref"]),
                         ("plan the release", len("\nplan the release\nwith details"), "a/lead"))
        self.assertNotIn("body", head)
        self.assertGreaterEqual(head["age_seconds"], 0)
        self.assertEqual(brief["messages"][1]["first_line"], "y" * 99 + "…")
        # Listing marks nothing.
        self.assertEqual(self.worker.inbox()["unread"], 3)
        # Opening one returns it whole and marks only it read; peeking marks nothing.
        peeked = self.worker.check(message_id=long["dispatch_id"], peek=True)
        self.assertEqual((peeked["unread"], peeked["messages"][0]["read_at"]), (3, None))
        opened = self.worker.check(message_id=long["dispatch_id"])
        self.assertEqual((opened["opened"], opened["messages"][0]["body"], opened["unread"]),
                         (long["dispatch_id"], "y" * 300, 2))
        self.assertIsNotNone(opened["messages"][0]["read_at"])
        self.assertEqual([m["id"] for m in self.worker.check(brief=True)["messages"]],
                         [first["dispatch_id"], note["dispatch_id"]])
        # Opening it again shows it; check reads only what is left.
        self.assertEqual(self.worker.check(message_id=long["dispatch_id"])["unread"], 2)
        self.assertEqual([m["id"] for m in self.worker.check()["messages"]], [first["dispatch_id"], note["dispatch_id"]])
        self.assertEqual(self.worker.check(brief=True)["messages"], [])
        self.error("not_addressee", self.open(CLAUDE).check, message_id=first["dispatch_id"])
        self.error("dispatch_not_found", self.worker.check, message_id="missing")
        self.error("invalid_argument", self.worker.check, brief=True, message_id=first["dispatch_id"])

    def test_spawn_passes_on_the_harness_warnings(self):
        from session_dns.cli import _spawn_result
        self.bridge.spawn.return_value = {"status": "created", "threadId": "warned", "warnings": ["ran again"]}
        result = self.lead.spawn("a/warned")
        self.assertEqual(result["warnings"], ["ran again"])
        self.assertEqual(_spawn_result(result).splitlines()[1], "warning: ran again")

    def test_watchers_are_named_and_poll_as_the_job_says(self):
        from session_dns.cli import _watch_line
        self.assertEqual(_watch_line({"dispatch_id": "d", "log": "w/d.log", "status": "started"}),
                         "supervisor: started, log w/d.log")
        self.assertEqual(_watch_line({"machine": "beta", "log": "w/m.log", "status": "running"}),
                         "follower: running, log w/m.log")
        self.assertEqual(_watch_line({"machine": "beta", "log": "w/m.log", "status": "failed", "error": "no fork"}),
                         "follower: no fork")
        jobs = []
        with patch.object(Service, "_detach", side_effect=lambda boot, job, log, what: jobs.append(job) or
                          {"status": "started"}):
            with patch.dict(os.environ, {"SESSION_DNS_HELPER_INTERVAL": "0.2"}):
                self.assertEqual(self.lead._start_supervisor("d")["status"], "started")
                self.lead._start_follower("beta")
                self.lead._start_waker(Native("codex", "worker"))
            with patch.dict(os.environ, {"SESSION_DNS_HELPER_INTERVAL": "nonsense"}):
                self.lead._start_supervisor("d")
        self.assertEqual([job["interval"] for job in jobs], [0.2, 0.2, 0.2, 5.0])

    def test_check_says_where_mail_comes_from(self):
        self.lead.send("worker", "plan", form="wake")
        checked = self.worker.check()
        self.assertEqual(checked["messages"][0]["dispatch_id"], checked["messages"][0]["id"])
        self.assertEqual(checked["scope"], "Mail here is from sessions registered in this machine's registry. "
                                           "session-dns reply writes to the same registry; it does not leave "
                                           "these machines.")
        self.assertEqual(self.worker.check()["scope"], checked["scope"])

    def test_front_end_locations_are_recorded_and_shown(self):
        os.environ.update({"CODEX_THREAD_ID": "worker", "HERDR_PANE_ID": "w1:p2", "HERDR_WORKSPACE_ID": "w1",
                           "HERDR_TAB_ID": "w1:t1", "HERDR_SESSION": "work",
                           "ORCA_TERMINAL_HANDLE": "term_1", "ORCA_PANE_KEY": "tab:1"})
        self.assertEqual(self.anonymous().whoami()["self"]["alias"], "worker")
        rows = {row["frontend"]: row for row in self.lead.store.db.execute("SELECT * FROM locations")}
        self.assertEqual(set(rows), {"herdr", "orca"})
        self.assertEqual(rows["herdr"]["harness"], "codex")
        self.assertEqual(json.loads(rows["herdr"]["data"]),
                         {"pane_id": "w1:p2", "workspace_id": "w1", "tab_id": "w1:t1", "session": "work"})
        self.assertEqual(json.loads(rows["orca"]["data"]), {"terminal_handle": "term_1", "pane_key": "tab:1"})
        worker = next(node for node in self.lead.tree()["roots"] if node["ref"] == "a/worker")
        self.assertEqual(worker["shown"], "herdr w1:p2, orca term_1")
        # Hosts receive the record. A read-only command or an explicit --self records nothing.
        host = FakeHost(name="herdr")
        self.lead.hosts = [host]
        self.lead.send("claude", "x", form="wake")
        self.lead._route(MagicMock(supports_send=False), Native("codex", "worker"))
        self.assertEqual(host.recorded[-1]["pane_id"], "w1:p2")
        os.environ["HERDR_PANE_ID"] = "w2:p1"
        self.anonymous(readonly=True).whoami()
        self.anonymous(self_ref="codex:worker").whoami()
        self.assertEqual(json.loads(self.lead.store.db.execute(
            "SELECT data FROM locations WHERE frontend='herdr'").fetchone()[0])["pane_id"], "w1:p2")
        self.anonymous().whoami()
        self.assertEqual(json.loads(self.lead.store.db.execute(
            "SELECT data FROM locations WHERE frontend='herdr'").fetchone()[0])["pane_id"], "w2:p1")
        # Without a caller identity nothing is recorded.
        del os.environ["CODEX_THREAD_ID"]
        os.environ["HERDR_PANE_ID"] = "w3:p1"
        self.anonymous().group_list()
        self.assertEqual(self.lead.store.db.execute("SELECT COUNT(*) FROM locations").fetchone()[0], 2)

    def test_an_application_mailbox_stores_its_mail_and_members_answer_it_as_any_sender(self):
        asked = []
        host = FakeHost(located={"codex:worker"})
        host.locate = lambda native, recorded=None: asked.append(str(native)) or None
        host.state = lambda native, recorded=None: asked.append(str(native)) or None
        self.lead.join("a/ui", "app:hud", role="front-end")
        app = self.open("app:hud")
        for service in (app, self.worker, self.lead):
            service.hosts = [host]
        self.assertEqual(app.whoami()["self"]["alias"], "ui")
        # What a member is shown is the ordinary header, with the application's room reference as sender.
        task = app.send("worker", "status please")
        dispatch = task["dispatch_id"]
        self.bridge.send.assert_called_once_with("worker", (
            f"[session-dns] task {dispatch} from a/ui. Answer: session-dns reply {dispatch} '<text>'. "
            "When finished: session-dns report --done '<summary>'.\n\nstatus please"), routing_fd=ANY)
        self.bridge.send.reset_mock()
        # Its mail is only stored, whatever form was asked: no harness, notice or front-end takes part.
        reply = self.worker.reply(dispatch, "all green")
        self.assertEqual((reply["form"], reply["delivery_status"], reply["wake_count"]), ("wake", "stored", 0))
        self.assertEqual(reply["notice"], {"route": None, "text": None, "coalesced": False, "mailbox": True})
        inline = self.lead.send("ui", "short", form="inline")
        self.assertEqual((inline["form"], inline["delivery_status"]), ("wake", "stored"))
        report = self.worker.report("finished", to="a/ui")["dispatch"]
        self.assertEqual((report["kind"], report["delivery_status"], report["target_native_id"]),
                         ("done", "stored", "hud"))
        self.bridge.send.assert_not_called()
        self.lead_bridge.send.assert_not_called()
        self.assertEqual((host.woken, asked), ([], []))
        self.assertNotIn("app:hud", [native for native, _ in host.annotations])
        # inbox lists without marking and counts what is unread; --since gives what came after, oldest first.
        listed = app.inbox()
        self.assertEqual((listed["unread"], [m["kind"] for m in listed["messages"]]), (3, ["done", "task", "reply"]))
        answer = listed["messages"][-1]
        self.assertEqual({key: answer[key] for key in ("id", "kind", "from", "from_native", "from_ref", "to_native",
                                                        "to_ref", "room", "reply_to", "body", "read_at")},
                         {"id": reply["dispatch_id"], "kind": "reply", "from": "a/worker", "from_native": "codex:worker",
                          "from_ref": "a/worker", "to_native": "app:hud", "to_ref": "a/ui", "room": "a",
                          "reply_to": dispatch,
                          "body": "all green", "read_at": None})
        self.assertEqual([m["id"] for m in app.inbox(since=reply["dispatch_id"])["messages"]],
                         [inline["dispatch_id"], report["dispatch_id"]])
        self.assertEqual(app.inbox(since=report["dispatch_id"])["messages"], [])
        self.error("dispatch_not_found", app.inbox, since="missing")
        sent, = app.inbox(sent=True)["messages"]
        self.assertEqual((sent["to"], sent["to_native"], sent["from_native"]), ("a/worker", "codex:worker", "app:hud"))
        # check reads and marks it, as for any session.
        self.assertEqual(len(app.check()["messages"]), 3)
        self.assertEqual((app.inbox()["unread"], app.inbox()["messages"]), (0, []))
        self.assertEqual(len(app.inbox(all=True)["messages"]), 3)
        self.assertEqual(asked, [])

        # Nothing about it is a session: no notice, no turn to wait for or watch, no transcript, nothing to spawn.
        self.error("mailbox_target", self.lead.nudge, "ui")
        waited = self.lead.wait(["ui"], timeout=5, interval=0.01)
        self.assertEqual((waited["timed_out"], waited["settled"], waited["members"][0]["state"]),
                         (False, ["a/ui"], "mailbox"))
        watched = self.lead.supervise(inline["dispatch_id"], timeout=5, interval=0.01)
        self.assertEqual(watched["status"], "mailbox")
        self.assertEqual(self.lead.store.db.execute("SELECT COUNT(*) FROM dispatches WHERE kind='settled'")
                         .fetchone()[0], 0)
        node = self.lead.tree("ui", live=True)["roots"][0]
        self.assertEqual((node["state"], node["source"], node["blocked"]), ("mailbox", "app", None))
        self.assertEqual(self.lead.status("ui", live=True)["members"][0]["state"], "mailbox")
        # tree --live looks at every member; front-ends are asked about the sessions only.
        self.assertNotIn("app:hud", asked)
        refused = self.error("unsupported_spawn", self.lead.spawn, "a/other", harness="app")
        self.assertEqual(refused, {})
        self.lead.view = SessionView(self.config)
        self.error("no_transcript", self.lead.read, "ui")
        self.error("no_transcript", self.lead.search, "ui", "green")
        found = {item["alias"]: item for item in self.lead.search("@a", "green")["results"]}
        self.assertEqual(found["ui"]["error"]["code"], "no_transcript")
        # app: is never another machine's name.
        self.error("invalid_name", self.lead.machine_add, "app", "somewhere")

        # The application spawns a session and is its spawner: the report and the supervisor's letter reach it.
        with patch.object(Service, "_start_supervisor") as supervisor:
            spawned = app.spawn("a/child", prompt="build it")
        supervisor.assert_called_once_with(spawned["dispatch"]["dispatch_id"])
        self.assertEqual(spawned["member"]["spawned_by"], app.whoami()["self"]["id"])
        done = self.open("codex:child").report("built")["dispatch"]
        self.assertEqual((done["target_native_id"], done["delivery_status"]), ("hud", "stored"))
        again = app.send("worker", "one more")["dispatch_id"]
        states = iter([{"state": "live:running"}, {"state": "live:idle"}])
        self.bridge.probe.side_effect = lambda _: next(states)
        letter = app.supervise(again, timeout=5, interval=0.01, start_grace=0)["settled"]
        self.assertEqual((letter["kind"], letter["target_native_id"], letter["delivery_status"]),
                         ("settled", "hud", "stored"))

    def test_work_in_flight_ends_with_the_turn_that_carried_it(self):
        self.bridge.supports_turn_status = True
        clients = iter(["m1", "m2", "m3", "m4", "m5", "m4"])
        self.bridge.send.side_effect = lambda *_, **__: {"status": "queued", "queue_id": "q",
                                                          "clientUserMessageId": next(clients)}
        first, second, third = (self.lead.send("worker", text)["dispatch_id"] for text in ("one", "two", "three"))

        def flight():
            return [item["dispatch_id"] for item in self.lead.tree("worker")["roots"][0]["in_flight"]]
        self.assertEqual(flight(), [third, second, first])
        # The newest never started; the one before ran to its end, so it and every message queued before it are
        # past. Finding the stuck one still works, without asking about it twice.
        turns = {"m3": {"turn_id": None, "status": "absent"}, "m2": {"turn_id": "t2", "status": "completed"}}
        self.bridge.turn_status.side_effect = lambda native, client, **_: turns[client]
        self.bridge.probe.return_value = {"state": "live:idle"}
        with patch("session_dns.service._QUEUED_GRACE", 0):
            node = self.lead.tree("worker", live=True)["roots"][0]
        self.assertEqual([item["dispatch_id"] for item in node["in_flight"]], [third])
        self.assertEqual(node["blocked"]["reason_code"], "queued-not-started")
        self.assertEqual([call.args[1] for call in self.bridge.turn_status.call_args_list], ["m3", "m2"])
        # Recorded, so a plain tree, which asks no harness, agrees.
        self.assertEqual(flight(), [third])
        # A turn that is still running keeps its message in flight; a look that fails proves nothing.
        turns["m3"] = {"turn_id": "t3", "status": "inProgress"}
        self.lead.tree("worker", live=True)
        turns["m3"] = None
        self.lead.tree("worker", live=True)
        self.assertEqual(flight(), [third])
        # A wait that sees the turn end closes it too.
        turns["m3"] = {"turn_id": "t3", "status": "completed"}
        with patch("session_dns.service._WAIT_DISPATCH_START_GRACE", 0.0):
            self.lead.wait(["worker"], timeout=5, interval=0.01)
        self.assertEqual(flight(), [])
        # A message merged into an older queue entry ends with that entry, not with what was queued after it.
        fourth, fifth, merged = (self.lead.send("worker", text)["dispatch_id"] for text in ("four", "five", "six"))
        turns.update(m4={"turn_id": "t4", "status": "completed"}, m5={"turn_id": None, "status": "absent"})
        self.lead.tree("worker", live=True)
        self.assertEqual(flight(), [fifth])

    def test_without_turn_status_work_ends_once_the_idle_history_shows_it(self):
        one, two = (self.lead.send("worker", text)["dispatch_id"] for text in ("one", "two"))
        history = {"messages": [{"role": "user", "text": f"[session-dns] task {one} from a/lead.\n\none"},
                                {"role": "assistant", "text": "done"}]}
        with patch.object(Service, "read", return_value=history) as read:
            self.bridge.probe.return_value = {"state": "live:running"}
            node = self.lead.tree("worker", live=True)["roots"][0]
            read.assert_not_called()
            self.bridge.probe.return_value = {"state": "live:idle"}
            node = self.lead.tree("worker", live=True)["roots"][0]
        self.assertEqual([item["dispatch_id"] for item in node["in_flight"]], [two])
        self.assertEqual([item["dispatch_id"] for item in self.lead.tree("worker")["roots"][0]["in_flight"]], [two])

    def test_a_target_that_cannot_be_observed_has_time_to_answer_before_its_sender_is_told(self):
        self.idle_view(self.lead)
        claude = self.open(CLAUDE)
        dispatch = self.lead.send("claude", "review it", form="wake")["dispatch_id"]
        clock = [0.0]

        def sleep(seconds):
            clock[0] += seconds
            if clock[0] == 60:
                claude.reply(dispatch, "looks fine")
        self.lead.clock, self.lead.sleep = (lambda: clock[0]), sleep
        result = self.lead.supervise(dispatch, interval=5)
        self.assertEqual((result["status"], result["error"]["code"], clock[0]), ("unobserved", "unsupported_wait", 60))
        self.assertIn("report", result)
        self.assertEqual(self.lead.store.db.execute("SELECT COUNT(*) FROM dispatches WHERE kind='settled'")
                         .fetchone()[0], 0)
        # Without an answer the sender is told once, after the while.
        second = self.lead.send("claude", "and this", form="wake")["dispatch_id"]
        clock[0] = 0.0
        result = self.lead.supervise(second, interval=5)
        self.assertEqual(clock[0], 900)
        self.assertTrue(result["settled"]["body"].startswith(f"a/claude cannot be observed after message {second}"))

    def test_a_claude_code_turn_end_ends_the_work_of_the_mail_it_read(self):
        claude = self.open(CLAUDE)
        session = CLAUDE.split(":", 1)[1]
        stop = lambda: Service.hook_notice(self.config, session)
        flight = lambda: [(item["dispatch_id"], item["stage"])
                          for item in self.lead.tree("claude")["roots"][0]["in_flight"]]
        task = self.lead.send("claude", "review it", form="wake")["dispatch_id"]
        question = self.lead.send("claude", "which branch?", kind="question")["dispatch_id"]
        # The hook tells the session about its mail: the turn goes on, and nothing ends.
        self.assertIsNotNone(stop())
        self.assertEqual(len(claude.check()["messages"]), 2)
        later = self.lead.send("claude", "and the tests?", kind="question")["dispatch_id"]
        self.assertEqual(flight(), [(later, "stored"), (question, "read"), (task, "read")])
        # New mail keeps the turn going at its end: still nothing ends.
        self.assertIsNotNone(stop())
        self.assertEqual(flight(), [(later, "queued"), (question, "read"), (task, "read")])
        # The turn that read the first two ends unanswered: they stop being in flight, the unread one stays.
        self.assertIsNone(stop())
        self.assertEqual(flight(), [(later, "queued")])
        self.assertIsNone(stop())
        self.assertEqual(flight(), [(later, "queued")])
        # A later look at the read question says its turn ended without a reply; an answer still counts.
        settled = self.lead.ask(dispatch=question)
        self.assertEqual((settled["status"], settled["reason_code"], settled["turn_state"]),
                         ("settled-no-reply", "no-reply", "ended"))
        claude.reply(question, "main")
        self.assertEqual(self.lead.ask(dispatch=question)["status"], "answered")
        # The unread question is still waiting on its answer.
        self.assertEqual(self.lead.ask(dispatch=later)["retryable"], True)
        # Mail nobody read is never closed by a hook, whichever session's it is.
        Service.hook_notice(self.config, "12345678-1234-1234-1234-123456789abc")
        claude.check()
        self.assertEqual(flight(), [(later, "read")])

    def test_a_supervisor_hears_of_the_end_of_the_turn_that_read_its_mail(self):
        self.idle_view(self.lead)
        claude = self.open(CLAUDE)
        dispatch = self.lead.send("claude", "review it", form="wake")["dispatch_id"]
        clock = [0.0]

        def sleep(seconds):
            clock[0] += seconds
            if clock[0] == 30:
                claude.check()
            if clock[0] == 60:
                Service.hook_notice(self.config, CLAUDE.split(":", 1)[1])
        self.lead.clock, self.lead.sleep = (lambda: clock[0]), sleep
        result = self.lead.supervise(dispatch, interval=5)
        # Not 15 minutes later, and not "cannot be observed": what happened to the message.
        self.assertEqual((result["status"], clock[0]), ("ended", 60))
        self.assertEqual(result["settled"]["body"], f"a/claude read message {dispatch} and ended the turn that "
                                                    "read it without a reply or report.")


class FakeQueue:
    """A harness queue session-dns may edit: entries wait until start() takes the first one into a turn."""
    def __init__(self, bridge):
        self.entries, self.count, self.refuse_update = [], 0, False
        self.calls = []
        bridge.supports_queue_edit = True
        bridge.send.side_effect = self.send
        bridge.queued.side_effect = lambda native_id: [dict(entry) for entry in self.entries]
        bridge.queue_update.side_effect = self.update
        bridge.queue_delete.side_effect = self.delete

    def add(self, text):
        self.count += 1
        entry = {"queue_id": f"q{self.count}", "client_user_message_id": f"m{self.count}", "text": text}
        self.entries.append(entry)
        return entry

    def send(self, native_id, text, routing_fd=None):
        entry = self.add(text)
        return {"status": "queued", "queue_id": entry["queue_id"], "clientUserMessageId": entry["client_user_message_id"]}

    def find(self, queue_id):
        return next((entry for entry in self.entries if entry["queue_id"] == queue_id), None)

    def update(self, native_id, queue_id, text):
        self.calls.append(("update", queue_id))
        entry = self.find(queue_id)
        if entry is None or self.refuse_update:
            return False
        entry["text"] = text
        return True

    def delete(self, native_id, queue_id):
        self.calls.append(("delete", queue_id))
        entry = self.find(queue_id)
        if entry is None:
            return False
        self.entries.remove(entry)
        return True

    def start(self):
        return self.entries.pop(0)

    def texts(self):
        return [entry["text"] for entry in self.entries]


class QueueMergeTests(unittest.TestCase):
    open = MailboxTests.open
    row = MailboxTests.row
    anonymous = MailboxTests.anonymous

    def setUp(self):  # The mailbox fixture plus a queue the bridge can edit.
        MailboxTests.setUp(self)
        self.queue = FakeQueue(self.bridge)
        self.foreign = self.open("codex:foreign")

    stored = row

    def test_a_notice_is_withdrawn_when_its_mail_is_read(self):
        # A person's own queued line is never touched.
        typed = self.queue.add("typed in the app")
        first = self.lead.send("worker", "x" * 4001)
        self.assertEqual(self.queue.texts(), ["typed in the app", NOTICE.format(count=1, sender="a/lead")])
        self.assertEqual(self.worker.check()["messages"][0]["id"], first["dispatch_id"])
        self.assertEqual(self.queue.texts(), ["typed in the app"])
        self.assertEqual(self.queue.calls, [("delete", "q2")])
        # The record of the withdrawn notice is cleared: nothing waits for a turn it will never start.
        row = self.stored(first["dispatch_id"])
        self.assertEqual((row["queue_id"], row["client_user_message_id"], row["delivery_status"]),
                         (None, None, "queued"))
        # Mail after the read gets a notice of its own, and reading it removes that one too.
        self.lead.send("worker", "y" * 4001)
        self.assertEqual(self.queue.texts(), ["typed in the app", NOTICE.format(count=1, sender="a/lead")])
        self.worker.check()
        self.assertEqual(self.queue.entries, [typed])

    def test_a_notice_that_started_is_left_alone(self):
        self.lead.send("worker", "x" * 4001)
        self.queue.start()
        self.worker.check()
        self.assertEqual(self.queue.calls, [])
        # Nothing to withdraw without mail to read.
        self.worker.check()
        self.assertEqual(self.queue.calls, [])

    def test_a_second_notice_rewrites_the_waiting_one(self):
        first = self.lead.send("worker", "x" * 4001)
        again = self.foreign.send("a/worker", "from b", cross_group=True, rewake=True)
        self.assertEqual(self.bridge.send.call_count, 1)
        self.assertEqual(self.queue.texts(), [NOTICE.format(count=2, sender="a/lead, b/foreign") + " (notice #2)"])
        self.assertTrue(again["notice"]["merged"])
        self.assertEqual((again["delivery_status"], again["queue_id"], again["client_user_message_id"]),
                         ("queued", first["queue_id"], first["client_user_message_id"]))
        nudged = self.lead.nudge("worker")
        self.assertTrue(nudged["merged"])
        self.assertEqual((nudged["queue_id"], nudged["delivery_status"]), (first["queue_id"], "queued"))
        self.assertEqual(self.queue.texts(), [NOTICE.format(count=2, sender="a/lead, b/foreign") + " (notice #3)"])
        self.worker.check()
        self.assertEqual(self.queue.entries, [])
        for dispatch in (first, again):
            self.assertIsNone(self.stored(dispatch["dispatch_id"])["queue_id"])

    def test_other_waiting_notices_are_removed_when_one_is_rewritten(self):
        self.lead.send("worker", "x" * 4001)
        self.queue.refuse_update = True
        self.foreign.send("a/worker", "from b", cross_group=True, rewake=True)
        self.assertEqual(len(self.queue.entries), 2)
        self.queue.refuse_update = False
        nudged = self.lead.nudge("worker")
        self.assertTrue(nudged["merged"])
        self.assertEqual(self.queue.texts(), [NOTICE.format(count=2, sender="a/lead, b/foreign") + " (notice #3)"])
        self.assertEqual(self.queue.entries[0]["queue_id"], "q2")
        self.assertIsNone(self.lead.store.db.execute(
            "SELECT 1 FROM dispatches WHERE queue_id='q1'").fetchone())

    def test_a_notice_that_cannot_be_rewritten_is_delivered_as_before(self):
        self.lead.send("worker", "x" * 4001)
        self.queue.start()
        again = self.foreign.send("a/worker", "from b", cross_group=True, rewake=True)
        self.assertEqual(self.bridge.send.call_count, 2)
        self.assertNotIn("merged", again["notice"])
        self.assertEqual(len(self.queue.entries), 1)
        # A queue that cannot be read changes nothing either.
        self.bridge.queued.side_effect = lambda native_id: None
        self.foreign.send("a/worker", "again", cross_group=True, rewake=True)
        self.assertEqual(self.bridge.send.call_count, 3)

    def test_coalesced_mail_refreshes_the_waiting_notice(self):
        self.lead.send("worker", "x" * 4001)
        short = self.foreign.send("a/worker", "short", cross_group=True)
        self.assertEqual((short["delivery_status"], short["notice"]["coalesced"], short["notice"]["rewritten"]),
                         ("stored", True, True))
        self.assertEqual(short["notice"]["text"], NOTICE.format(count=2, sender="a/lead, b/foreign"))
        self.assertEqual(self.queue.texts(), [short["notice"]["text"]])
        self.assertEqual(self.bridge.send.call_count, 1)
        # Started already: the mail still waits for check, and the result says the notice was not rewritten.
        self.queue.start()
        later = self.lead.send("worker", "later")
        self.assertEqual((later["notice"]["coalesced"], later["notice"]["rewritten"]), (True, False))

    def test_a_sender_adds_to_its_own_waiting_message(self):
        one = self.lead.send("worker", "one")
        two = self.lead.send("worker", "two")
        self.assertEqual(self.bridge.send.call_count, 1)
        entry, = self.queue.entries
        self.assertEqual(entry["text"].count("[session-dns] task "), 2)
        self.assertIn(f"task {one['dispatch_id']} from a/lead", entry["text"])
        self.assertTrue(entry["text"].endswith(f"\n\n{_ANOTHER}\n\n"
                                              f"[session-dns] task {two['dispatch_id']} from a/lead. "
                                              f"Answer: session-dns reply {two['dispatch_id']} '<text>'. "
                                              "When finished: session-dns report --done '<summary>'.\n\ntwo"))
        self.assertEqual(two["merged_into"], one["dispatch_id"])
        self.assertNotIn("merged_into", one)
        # Both records carry the one entry's IDs, so turn tracking finds the turn by either message.
        for dispatch in (one, two):
            row = self.stored(dispatch["dispatch_id"])
            self.assertEqual((row["delivery_status"], row["queue_id"], row["client_user_message_id"], row["form"]),
                             ("queued", "q1", "m1", "inline"))
        three = self.lead.send("worker", "three")
        self.assertEqual(three["merged_into"], one["dispatch_id"])
        self.assertEqual(self.bridge.send.call_count, 1)
        self.assertEqual(self.queue.entries[0]["text"].count("[session-dns] task "), 3)

    def test_replies_and_reports_join_the_senders_waiting_message(self):
        asked = self.worker.send("lead", "which build?", kind="question")
        first = self.lead.reply(asked["dispatch_id"], "release")
        second = self.lead.reply(asked["dispatch_id"], "and tag it")
        self.assertNotIn("merged_into", first)
        self.assertEqual(second["merged_into"], first["dispatch_id"])
        done = self.lead.report("tagged", to="worker")["dispatch"]
        self.assertEqual(done["merged_into"], first["dispatch_id"])
        entry, = self.queue.entries
        self.assertEqual([entry["text"].count(f"[session-dns] {kind} from a/lead") for kind in ("reply", "done")],
                         [2, 1])
        # A reply whose turn is watched starts a turn of its own. (Its read marker is not what this test checks;
        # one left running keeps its log open past the cleanup on Windows.)
        detach = patch.object(Service, "_detach", return_value={"status": "started"})
        detach.start()
        self.addCleanup(detach.stop)
        watched = self.lead.reply(asked["dispatch_id"], "watch this", notify=True)
        self.assertNotIn("merged_into", watched)
        self.assertEqual(len(self.queue.entries), 2)

    def test_a_check_with_nothing_unread_still_removes_a_notice_left_behind(self):
        self.lead.send("worker", "x" * 5000)
        with self.worker.store.write() as db:
            db.execute("UPDATE dispatches SET read_at='2026-01-01T00:00:00.000Z' WHERE read_at IS NULL")
        self.assertEqual(len(self.queue.entries), 1)
        self.assertEqual(self.worker.check()["messages"], [])
        self.assertEqual(self.queue.entries, [])

    def test_nothing_is_appended_across_senders_or_to_what_started(self):
        self.lead.send("worker", "one")
        other = self.foreign.send("a/worker", "other", cross_group=True)
        self.assertNotIn("merged_into", other)
        self.assertEqual(self.bridge.send.call_count, 2)
        # A sender without an identity never appends.
        anonymous = self.anonymous()
        anonymous.adapters["codex"] = self.bridge
        anonymous.send("codex:worker", "a")
        anonymous.send("codex:worker", "b")
        self.assertEqual(self.bridge.send.call_count, 4)
        # The entry started or was removed: the next message is queued on its own.
        self.queue.entries.clear()
        last = self.lead.send("worker", "after")
        self.assertNotIn("merged_into", last)
        self.assertEqual(self.bridge.send.call_count, 5)
        self.assertEqual(len(self.queue.entries), 1)

    def test_an_entry_that_vanishes_during_the_rewrite_falls_back_to_a_new_one(self):
        self.lead.send("worker", "one")
        self.queue.refuse_update = True
        two = self.lead.send("worker", "two")
        self.assertNotIn("merged_into", two)
        self.assertEqual((two["delivery_status"], two["queue_id"]), ("queued", "q2"))
        self.assertEqual(len(self.queue.entries), 2)

    def test_questions_long_texts_and_watched_calls_are_not_appended(self):
        self.lead.send("worker", "one")
        question = self.lead.send("worker", "which?", kind="question")
        self.assertNotIn("merged_into", question)
        # A question already waiting is not added to either: an ask needs its header at the turn's start.
        after = self.lead.send("worker", "after the question")
        self.assertNotIn("merged_into", after)
        self.assertEqual(self.bridge.send.call_count, 3)
        self.queue.entries.clear()
        self.lead.send("worker", "start")
        # The combined text would be sent as wake mail, so it is not combined.
        big = self.lead.send("worker", "y" * 3900)
        self.assertNotIn("merged_into", big)
        self.assertEqual(len(self.queue.entries), 2)
        # Callers that watch the turn themselves (ask, spawn, send --wait) pass no merge option.
        self.queue.entries.clear()
        self.lead.send("worker", "first")
        watched = self.lead._send("worker", "second", None, False, None, kind="task", form="auto", rewake=False,
                                  mark=False)
        self.assertNotIn("merged_into", watched)
        self.assertEqual(len(self.queue.entries), 2)

    def test_adapters_without_the_capability_are_unchanged(self):
        self.bridge.supports_queue_edit = False
        self.bridge.send.side_effect = None
        self.bridge.send.return_value = {"status": "queued", "queue_id": "q", "clientUserMessageId": "m"}
        self.lead.send("worker", "one")
        two = self.lead.send("worker", "two")
        self.assertEqual(self.bridge.send.call_count, 2)
        self.assertNotIn("merged_into", two)
        long = self.lead.send("worker", "x" * 4001)
        self.assertNotIn("rewritten", long["notice"])
        self.lead.send("worker", "short")
        self.worker.check()
        self.bridge.queued.assert_not_called()
        self.bridge.queue_update.assert_not_called()
        self.bridge.queue_delete.assert_not_called()


class ReadingHost(FakeHost):
    """A front-end that waits for the session to be idle: the mail is read meanwhile. Asks due when it can."""
    def __init__(self, reader, ask=True, **options):
        super().__init__(**options)
        self.reader, self.ask, self.asked = reader, ask, []

    def wake(self, native, text, where, due=None):
        self.reader()
        if due is not None and self.ask:
            self.asked.append(due())
            if not self.asked[-1]:
                return {"status": "withdrawn"}
        return super().wake(native, text, where)


class PlainHost(FakeHost):
    """A host written before the due callback: wake takes three arguments."""
    def __init__(self, reader, **options):
        super().__init__(**options)
        self.reader = reader

    def wake(self, native, text, where):
        self.reader()
        return super().wake(native, text, where)


class FakeLate:
    """What an adapter with a late notice does: one is pending until its text is asked for."""
    def __init__(self, bridge):
        self.pending, self.calls = False, []
        bridge.supports_late_notice = True
        bridge.send.side_effect = Error("bridge_failed", "send must not carry a notice")
        bridge.send_notice.side_effect = self.send_notice

    def send_notice(self, native_id, text=None, routing_fd=None):
        merged = self.pending
        self.pending = True
        self.calls.append((native_id, text, merged))
        return {"status": "queued", "threadId": native_id, **({"merged": True} if merged else {})}


class FakeDshBridge:
    """The dsh-bridge command as a DSH host answers it: prompts wait in a queue the bridge can list and edit."""
    def __init__(self, readable=True):
        self.items, self.readable, self.calls = [], readable, []

    def __call__(self, args, text=None, routing_fd=None):
        self.calls.append(args[0])
        action, sid = args[0], args[1]
        if action == "send":
            self.items.append({"requestId": f"req-{len(self.items) + 1}-{id(text) % 1000}", "text": text})
            return {"status": "queued", "sessionId": sid, "requestId": self.items[-1]["requestId"]}
        if not self.readable:
            raise Error("bridge_failed", "Unsupported action", receipt={"status": "error", "error": "x"})
        if action == "queue":
            return {"ok": True, "sessionId": sid, "known": True, "queue": [dict(item) for item in self.items]}
        item = next((item for item in self.items if item["requestId"] == args[2]), None)
        if action == "queue-update":
            if item:
                item["text"] = text
            return {"ok": True, "sessionId": sid, "requestId": args[2], "updated": bool(item), "known": True}
        if item:
            self.items.remove(item)
        return {"ok": True, "sessionId": sid, "requestId": args[2], "deleted": bool(item), "known": True}


class DshQueueTests(unittest.TestCase):
    """A DSH-shaped adapter, with the request ID as its queue ID, gets what Codex gets from its queue."""
    open = MailboxTests.open
    row = MailboxTests.row
    anonymous = MailboxTests.anonymous

    def setUp(self):
        from session_dns.adapters.dsh import DshAdapter
        MailboxTests.setUp(self)
        self.dsh = FakeDshBridge()
        patcher = patch.object(DshAdapter, "_call_bridge", side_effect=self.dsh)
        patcher.start()
        self.addCleanup(patcher.stop)
        adapter = DshAdapter(Config(str(self.path / "db"), "test", "v", "b", "s", dsh_bridge="fake-dsh-bridge"))
        for service in (self.lead, self.worker):
            service.adapters["codex"] = adapter
        self.foreign = self.open("codex:foreign")
        self.foreign.adapters["codex"] = adapter

    def texts(self):
        return [item["text"] for item in self.dsh.items]

    def test_notices_are_rewritten_withdrawn_and_inline_text_is_appended(self):
        first = self.lead.send("worker", "x" * 4001)
        self.assertEqual(self.texts(), [NOTICE.format(count=1, sender="a/lead")])
        # The recorded queue ID is the request ID, so the entry is found again.
        self.assertEqual(self.row(first["dispatch_id"])["queue_id"], self.dsh.items[0]["requestId"])
        again = self.foreign.send("a/worker", "from b", cross_group=True, rewake=True)
        self.assertTrue(again["notice"]["merged"])
        self.assertEqual(self.texts(), [NOTICE.format(count=2, sender="a/lead, b/foreign") + " (notice #2)"])
        self.worker.check()
        self.assertEqual(self.dsh.items, [])
        self.assertIsNone(self.row(first["dispatch_id"])["queue_id"])
        # A sender adds to its own waiting message.
        one = self.lead.send("worker", "one")
        two = self.lead.send("worker", "two")
        self.assertEqual(two["merged_into"], one["dispatch_id"])
        self.assertEqual(len(self.dsh.items), 1)
        self.assertEqual(self.dsh.items[0]["text"].count("[session-dns] task "), 2)

    def test_an_unreadable_queue_delivers_as_before(self):
        self.lead.send("worker", "x" * 4001)
        self.dsh.readable = False
        again = self.foreign.send("a/worker", "from b", cross_group=True, rewake=True)
        self.assertNotIn("merged", again["notice"])
        self.assertEqual(len(self.dsh.items), 2)
        # Nothing is withdrawn, and nothing fails, when the queue cannot be read.
        self.assertEqual(len(self.worker.check()["messages"]), 2)
        self.assertEqual(len(self.dsh.items), 2)
        self.lead.send("worker", "short")
        two = self.lead.send("worker", "again")
        self.assertNotIn("merged_into", two)


class NoticeGuaranteeTests(unittest.TestCase):
    open = MailboxTests.open
    row = MailboxTests.row
    anonymous = MailboxTests.anonymous

    def setUp(self):
        MailboxTests.setUp(self)
        self.foreign = self.open("codex:foreign")
        self.key = ("test", "codex", "worker")

    def counts(self):
        return [r["wake_count"] for r in self.lead.store.db.execute(
            "SELECT wake_count FROM dispatches WHERE form='wake' ORDER BY rowid")]

    def test_a_front_end_types_nothing_when_the_mail_is_read_during_its_wait(self):
        reader = lambda: self.open(CLAUDE).check()
        host = ReadingHost(reader, located={CLAUDE})
        self.lead.hosts = [host]
        receipt = self.lead.send("claude", "task for a host-shown session")
        self.assertEqual(receipt["delivery_status"], "stored")
        self.assertTrue(receipt["notice"]["withdrawn"])
        self.assertNotIn("deferred", receipt["notice"])
        self.assertEqual((host.woken, host.asked), ([], [False]))
        # Mail still unread: it is typed, once.
        host = ReadingHost(lambda: None, located={CLAUDE})
        self.lead.hosts = [host]
        self.assertEqual(self.lead.send("claude", "again")["delivery_status"], "queued")
        self.assertEqual(host.asked, [True])
        self.assertEqual(len(host.woken), 1)

    def test_the_last_look_before_each_host_types_covers_hosts_without_the_callback(self):
        reader = lambda: self.open(CLAUDE).check()
        # The first host reads the mail and reports busy; the second must not type for read mail.
        first = PlainHost(reader, located={CLAUDE}, status="busy", name="one")
        second = FakeHost(located={CLAUDE}, name="two")
        self.lead.hosts = [first, second]
        receipt = self.lead.send("claude", "task")
        self.assertTrue(receipt["notice"]["withdrawn"])
        self.assertEqual((len(first.woken), second.woken), (1, []))
        # A host that cannot be asked still types as before.
        plain = PlainHost(lambda: None, located={CLAUDE})
        self.lead.hosts = [plain]
        self.assertEqual(self.lead.send("claude", "more")["delivery_status"], "queued")
        self.assertEqual(len(plain.woken), 1)

    def test_the_waker_types_nothing_for_mail_read_in_the_meantime(self):
        host = ReadingHost(lambda: self.open(CLAUDE).check(), located={CLAUDE}, status="busy")
        self.lead.hosts = [FakeHost(located={CLAUDE}, status="busy")]
        with patch.object(Service, "_start_waker"):
            self.lead.send("claude", "first")
        self.lead.hosts = [host]
        result = self.lead.wake_later(CLAUDE, timeout=5, interval=0.01)
        self.assertEqual(result["status"], "nothing_waiting")
        self.assertEqual(host.woken, [])

    def test_a_front_end_after_a_refusal_leaves_one_notice_pending(self):
        queue = FakeQueue(self.bridge)
        host = FakeHost(located={"codex:worker"})
        self.lead.hosts = self.foreign.hosts = [host]
        self.lead.send("worker", "x" * 4001)
        self.assertEqual(len(queue.entries), 1)
        # The queue refuses a rewrite and the new notice: our waiting one is removed before typing.
        queue.refuse_update = True
        self.bridge.send.side_effect = Error("bridge_failed", "another client holds the thread")
        again = self.foreign.send("a/worker", "from b", cross_group=True, rewake=True)
        self.assertEqual(again["notice"]["route"], "host:fake")
        self.assertEqual((queue.entries, len(host.woken)), ([], 1))
        self.assertEqual(again["notice"]["refused"]["code"], "bridge_failed")

    def test_a_late_notice_is_merged_while_pending_and_counted_when_its_text_is_made(self):
        late = FakeLate(self.bridge)
        first = self.lead.send("worker", "x" * 4001)
        self.assertEqual((first["delivery_status"], first["wake_count"], first["notice"]["late"]), ("queued", 0, True))
        second = self.foreign.send("a/worker", "from b", cross_group=True)
        self.assertTrue(second["notice"]["merged"])
        self.assertEqual(self.counts(), [0, 0])
        self.bridge.send.assert_not_called()
        self.assertEqual([call[2] for call in late.calls], [False, True])
        # The runner asks when the turn can start: one text for all unread mail, counted once.
        text = Service.late_notice(self.config, "codex:worker")
        self.assertEqual(text, NOTICE.format(count=2, sender="a/lead, b/foreign"))
        self.assertEqual(self.counts(), [1, 1])
        late.pending = False
        # One notice covers later mail until check.
        third = self.lead.send("worker", "later")
        self.assertEqual((third["delivery_status"], third["notice"]["coalesced"]), ("stored", True))
        self.assertEqual(len(late.calls), 2)
        # nudge asks for another; it counts nothing itself, and the text carries the next number.
        nudged = self.lead.nudge("worker")
        self.assertEqual((nudged["delivery_status"], len(late.calls)), ("queued", 3))
        self.assertEqual(self.counts(), [1, 1, 0])
        self.assertEqual(Service.late_notice(self.config, "codex:worker"),
                         NOTICE.format(count=3, sender="a/lead, b/foreign") + " (notice #2)")
        self.assertEqual(self.counts(), [2, 2, 1])
        late.pending = False
        # Once the mail is read nothing is due, and later mail gets a notice again.
        self.worker.check()
        self.assertIsNone(Service.late_notice(self.config, "codex:worker"))
        self.lead.send("worker", "y" * 4001)
        self.assertEqual(len(late.calls), 4)
        self.assertEqual(Service.late_notice(self.config, "codex:worker"), NOTICE.format(count=1, sender="a/lead"))

    def test_a_late_notice_never_counts_a_note_or_creates_the_registry(self):
        FakeLate(self.bridge)
        self.lead.send("worker", "fyi", kind="note")
        self.assertIsNone(Service.late_notice(self.config, "codex:worker"))
        missing = Config(str(self.path / "none"), "test", "/missing/view", "/missing/bridge", "/missing/sock")
        with self.assertRaises(BaseException):
            Service.late_notice(missing, "codex:worker")
        self.assertFalse((self.path / "none").exists())

    def test_the_hidden_late_notice_command_prints_one_json_line_and_fails_with_exit_one(self):
        from session_dns import cli
        FakeLate(self.bridge)
        self.lead.send("worker", "x" * 4001)
        with patch.dict(os.environ, {"SESSION_DNS_DB": self.config.db, "SESSION_DNS_HOST": "test"}):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(cli.main(["late-notice", "codex:worker"]), 0)
            self.assertEqual(json.loads(out.getvalue()), {"notice": NOTICE.format(count=1, sender="a/lead")})
            self.worker.check()
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(cli.main(["late-notice", "codex:worker"]), 0)
            self.assertEqual(json.loads(out.getvalue()), {"notice": None})
            self.assertEqual(cli.main(["late-notice", "not-a-session"]), 1)
        with patch.dict(os.environ, {"SESSION_DNS_DB": str(self.path / "none")}):
            self.assertEqual(cli.main(["late-notice", "codex:worker"]), 1)


if __name__ == "__main__":
    unittest.main()
