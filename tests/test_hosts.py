import dataclasses
import json
import os
import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import ANY, MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from session_dns import hosts
from session_dns.config import Config
from session_dns.hosts.claude_inbox import ClaudeInboxHost
from session_dns.hosts.herdr import HerdrHost
from session_dns.hosts.orca import OrcaHost
from session_dns.models import Error, Native
from session_dns.service import Service, _helper

SESSION = "0a1b2c3d-1111-2222-3333-444455556666"
NATIVE = Native("claude", SESSION)

# Fake front-end CLIs. Each records its argv and answers from a JSON state file beside it.
FAKE_HERDR = '''
import json, sys
from pathlib import Path
here = Path(__file__).resolve().parent
state = json.loads((here / "herdr-state.json").read_text())
argv = sys.argv[1:]
with open(here / "herdr-calls.jsonl", "a") as log:
    log.write(json.dumps(argv) + "\\n")
session = None
if argv[:1] == ["--session"]:
    session, argv = argv[1], argv[2:]
def fail(code):
    print(json.dumps({"error": {"code": code, "message": code}, "id": "cli"}), file=sys.stderr)
    sys.exit(1)
if argv == ["session", "list", "--json"]:
    print(json.dumps({"sessions": state["sessions"]}))
elif argv == ["api", "snapshot"]:
    print(json.dumps({"id": "cli", "result": {"type": "snapshot", "snapshot": {
        "agents": state["agents"].get(session, []), "panes": []}}}))
elif argv[:2] == ["agent", "prompt"]:
    if state.get("prompt_error"):
        fail(state["prompt_error"])
    print(json.dumps({"id": "cli", "result": {"type": "agent_prompt"}}))
elif argv[:2] == ["pane", "report-metadata"]:
    print(json.dumps({"id": "cli", "result": {"type": "ok"}}))
else:
    fail("unknown_command")
'''

FAKE_ORCA = '''
import json, sys
from pathlib import Path
here = Path(__file__).resolve().parent
state = json.loads((here / "orca-state.json").read_text())
argv = sys.argv[1:]
with open(here / "orca-calls.jsonl", "a") as log:
    log.write(json.dumps(argv) + "\\n")
def fail(code):
    print(json.dumps({"ok": False, "error": {"code": code, "message": code}}))
    sys.exit(1)
step = argv[1] if argv[:1] == ["terminal"] else None
if state.get(step + "_error" if step else "x"):
    fail(state[step + "_error"])
if step == "wait":
    print(json.dumps({"ok": True, "result": {"satisfied": state.get("idle", True)}}))
elif step == "send":
    print(json.dumps({"ok": True, "result": {"accepted": True, "requestId": "req-1", "stages": state["stages"],
                                             "warnings": []}}))
else:
    fail("unknown_command")
'''


def agent(pane, status="idle", session=None, kind="claude"):
    return {"pane_id": pane, "agent": kind, "agent_status": status, "terminal_id": f"term_{pane}",
            "agent_session": {"agent": kind, "kind": "id", "source": f"herdr:{kind}", "value": session}
            if session else None}


class HostCase(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        for name in ("CODEX_THREAD_ID", "DSH_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID", "CLAUDE_CODE_SESSION_ID",
                     "HERDR_PANE_ID", "HERDR_WORKSPACE_ID", "HERDR_TAB_ID", "HERDR_SESSION",
                     "ORCA_TERMINAL_HANDLE", "ORCA_PANE_KEY", "ORCA_WORKTREE_ID", "CLAUDE_CODE_MESSAGING_SOCKET"):
            os.environ.pop(name, None)
        parent = Path(os.environ.get("TMPDIR") or ROOT / "tmp")
        parent.mkdir(exist_ok=True)
        scratch = tempfile.TemporaryDirectory(dir=parent)
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name).resolve()
        self.herdr = self.executable("herdr", FAKE_HERDR)
        self.orca = self.executable("orca", FAKE_ORCA)
        self.config = Config(str(self.path / "db"), "test", "/missing/view", "/missing/bridge", "/missing/sock",
                             herdr=self.herdr, orca=self.orca)

    def executable(self, name, source):
        path = self.path / name
        path.write_text(f"#!{sys.executable}\n{source}", encoding="utf-8")
        path.chmod(0o700)
        return str(path)

    def state(self, name, **values):
        (self.path / f"{name}-state.json").write_text(json.dumps(values), encoding="utf-8")

    def calls(self, name):
        path = self.path / f"{name}-calls.jsonl"
        lines = path.read_text().splitlines() if path.exists() else []
        path.unlink(missing_ok=True)
        return [json.loads(line) for line in lines]


class HerdrTests(HostCase):
    def sessions(self, agents, prompt_error=None):
        self.state("herdr", sessions=[{"name": name, "running": True, "default": name == "main"} for name in agents]
                   + [{"name": "stopped", "running": False}], agents=agents, prompt_error=prompt_error)

    def test_locate_matches_the_agent_session_id_in_every_running_session(self):
        host = HerdrHost(self.config)
        self.sessions({"main": [agent("w1:p1", session="other")],
                       "side": [agent("w2:p3", "working", SESSION.upper())]})
        self.assertEqual(host.locate(NATIVE), {"host": "herdr", "session": "side", "pane_id": "w2:p3",
                                               "agent_status": "working"})
        self.assertEqual(self.calls("herdr"), [["session", "list", "--json"], ["--session", "main", "api", "snapshot"],
                                               ["--session", "side", "api", "snapshot"]])
        # A recorded session is searched first.
        host.locate(NATIVE, {"session": "side", "pane_id": "w9:p9"})
        self.assertEqual(self.calls("herdr")[1], ["--session", "side", "api", "snapshot"])
        self.assertIsNone(host.locate(Native("claude", "absent")))

    def test_a_recorded_pane_is_only_a_hint(self):
        host = HerdrHost(self.config)
        self.sessions({"main": [agent("w1:p1", session="other"), agent("w1:p2"), agent("w1:p3", kind="codex")]})
        # Herdr reports no session ID for w1:p2, and its agent kind fits the harness.
        self.assertEqual(host.locate(NATIVE, {"pane_id": "w1:p2", "session": "main"})["pane_id"], "w1:p2")
        # A pane that shows another session, an agent of another harness or a missing pane is ignored.
        for pane in ("w1:p1", "w1:p3", "w1:p9"):
            self.assertIsNone(host.locate(NATIVE, {"pane_id": pane, "session": "main"}), pane)
        self.assertIsNone(host.locate(NATIVE, {"pane_id": "w1:p2", "session": "elsewhere"}))
        # An unusable CLI locates nothing.
        self.assertIsNone(HerdrHost(Config("db", "h", "v", "b", "s", herdr=str(self.path / "absent"))).locate(NATIVE))

    def test_wake_types_only_into_an_idle_agent_and_maps_herdr_errors(self):
        host = HerdrHost(self.config)
        self.sessions({"main": []})
        where = {"session": "main", "pane_id": "w1:p2", "agent_status": "idle"}
        self.assertEqual(host.wake(NATIVE, "notice", where), {"session": "main", "pane_id": "w1:p2",
                                                              "status": "queued"})
        self.assertEqual(self.calls("herdr"), [["--session", "main", "agent", "prompt", "w1:p2", "notice", "--wait",
                                                "--until", "working", "--timeout", "8000"]])
        self.assertEqual(host.wake(NATIVE, "notice", {**where, "agent_status": "done"})["status"], "queued")
        self.calls("herdr")
        for state in ("working", "unknown", "blocked", None):
            self.assertEqual(host.wake(NATIVE, "notice", {**where, "agent_status": state})["status"], "busy")
        self.assertIn("dialog", host.wake(NATIVE, "notice", {**where, "agent_status": "blocked"})["reason"])
        self.assertEqual(self.calls("herdr"), [])
        for code, status in (("agent_blocked", "busy"), ("agent_prompt_stalled", "unknown"), ("timeout", "unknown"),
                             ("agent_not_ready", "failed")):
            self.sessions({"main": []}, prompt_error=code)
            self.assertEqual(host.wake(NATIVE, "notice", where)["status"], status, code)

    def test_annotate_reports_tokens_and_clears_empty_ones(self):
        host = HerdrHost(self.config)
        self.sessions({"main": [agent("w1:p2", session=SESSION)]})
        host.annotate(NATIVE, {"dns": "room/lead", "unread": 2, "parent": None})
        self.assertEqual(self.calls("herdr")[-1], ["--session", "main", "pane", "report-metadata", "w1:p2",
                                                   "--source", "session-dns", "--token", "dns=room/lead",
                                                   "--token", "unread=2 new", "--clear-token", "parent"])
        host.annotate(NATIVE, {"dns": "room/lead", "unread": 0, "parent": "room/boss"})
        self.assertEqual(self.calls("herdr")[-1][-4:], ["--clear-token", "unread", "--token", "parent=room/boss"])
        host.annotate(Native("claude", "absent"), {"dns": "x"})
        self.assertNotIn("report-metadata", sum(self.calls("herdr"), []))

    def test_service_routes_a_task_through_herdr_and_defers_while_busy(self):
        lead = Service(self.config, self_ref="agy:lead")
        self.addCleanup(lead.close)
        lead.adapters["agy"] = MagicMock(supports_send=True)
        lead.group_create("room", [self.path])
        lead.join("room/lead")
        lead.join("room/claude", str(NATIVE))
        self.sessions({"main": [agent("w1:p2", "working", SESSION)]})
        with patch.object(Service, "_start_waker", return_value={"status": "started"}) as waker:
            busy = lead.send("claude", "review this")
        waker.assert_called_once_with(NATIVE)
        self.assertEqual((busy["form"], busy["delivery_status"], busy["notice"]["deferred"]), ("wake", "stored", True))
        self.assertEqual(busy["notice"]["busy"], [{"host": "herdr", "reason": "The agent is working."}])
        self.sessions({"main": [agent("w1:p2", "idle", SESSION)]})
        self.calls("herdr")
        result = lead.wake_later(str(NATIVE), timeout=5, interval=0.01)
        self.assertEqual((result["status"], result["route"]), ("notified", "host:herdr"))
        prompt = next(argv for argv in self.calls("herdr") if "prompt" in argv)
        self.assertEqual(prompt[5], "[session-dns] 1 new message(s) from room/lead. "
                                    "Run `session-dns check` to read and handle them.")
        self.assertEqual(lead.dispatches()["dispatches"][0]["delivery_status"], "queued")
        # A session no host can reach keeps the rule: a task needs a route.
        self.sessions({"main": []})
        with self.assertRaises(Error) as ctx:
            lead.send("claude", "unreachable")
        self.assertEqual(ctx.exception.code, "unsupported_send")


class OrcaTests(HostCase):
    def test_locate_needs_the_recorded_terminal_handle(self):
        host = OrcaHost(self.config)
        self.assertIsNone(host.locate(NATIVE))
        self.assertIsNone(host.locate(NATIVE, {"pane_key": "tab:1"}))
        self.assertEqual(host.locate(NATIVE, {"terminal_handle": "term_1", "pane_key": "tab:1"}),
                         {"host": "orca", "terminal": "term_1", "pane_key": "tab:1"})
        self.assertIsNone(OrcaHost(Config("db", "h", "v", "b", "s")).locate(NATIVE, {"terminal_handle": "term_1"}))
        self.assertEqual(self.calls("orca"), [])

    def test_wake_waits_for_idle_sends_once_and_maps_receipts(self):
        host = OrcaHost(self.config)
        where = {"terminal": "term_1"}
        self.state("orca", stages=["input_accepted", "turn_started"])
        self.assertEqual(host.wake(NATIVE, "notice", where),
                         {"terminal": "term_1", "status": "queued", "request_id": "req-1"})
        self.assertEqual(self.calls("orca"), [
            ["terminal", "wait", "--terminal", "term_1", "--for", "tui-idle", "--timeout-ms", "3000", "--json"],
            ["terminal", "send", "--terminal", "term_1", "--text", "notice", "--enter", "--wait-submit", "10",
             "--json"]])
        self.state("orca", stages=["input_accepted"])
        self.assertEqual(host.wake(NATIVE, "notice", where)["status"], "unknown")
        self.assertEqual(len(self.calls("orca")), 2)
        self.state("orca", idle=False, stages=[])
        self.assertEqual(host.wake(NATIVE, "notice", where)["status"], "busy")
        self.assertEqual([argv[1] for argv in self.calls("orca")], ["wait"])
        for step, code, status in (("send", "agent_prompt_blocked", "busy"), ("send", "terminal_handle_stale", "failed"),
                                   ("send", "terminal_not_writable", "failed"), ("wait", "terminal_handle_stale", "failed"),
                                   ("wait", "timeout", "busy")):
            self.state("orca", stages=[], **{f"{step}_error": code})
            result = host.wake(NATIVE, "notice", where)
            self.assertEqual(result["status"], status, (step, code))
            if status == "failed":
                self.assertEqual(result["code"], code)
        self.calls("orca")
        host.annotate(NATIVE, {"dns": "x"})
        self.assertEqual(self.calls("orca"), [])

    def test_wake_types_nothing_when_the_notice_is_no_longer_due_after_the_idle_wait(self):
        host = OrcaHost(self.config)
        self.state("orca", stages=["input_accepted", "turn_started"])
        asked = []
        result = host.wake(NATIVE, "notice", {"terminal": "term_1"}, due=lambda: asked.append(1) or False)
        self.assertEqual((result["status"], len(asked)), ("withdrawn", 1))
        self.assertEqual([argv[1] for argv in self.calls("orca")], ["wait"])
        # Still due: typed as before.
        self.assertEqual(host.wake(NATIVE, "notice", {"terminal": "term_1"}, due=lambda: True)["status"], "queued")


class StateTests(HostCase):
    def test_herdr_state_comes_from_the_snapshot_of_the_located_pane(self):
        host = HerdrHost(self.config)
        sessions = [{"name": "main", "running": True}]
        self.assertIsNone(host.state(NATIVE))
        for status, state in (("working", "working"), ("idle", "idle"), ("done", "idle"), ("blocked", "blocked"),
                              ("unknown", "working")):
            self.state("herdr", sessions=sessions, agents={"main": [agent("w1:p2", status, SESSION)]})
            self.assertEqual(host.state(NATIVE), state, status)
        self.calls("herdr")
        self.state("herdr", sessions=sessions, agents={"main": [agent("w1:p2", "idle", SESSION)]})
        host.state(NATIVE, {"session": "main"})
        self.assertEqual(self.calls("herdr"), [["session", "list", "--json"], ["--session", "main", "api", "snapshot"]])
        # A pane that was located and is no longer there is gone; one never located is not shown here.
        self.state("herdr", sessions=sessions, agents={"main": []})
        self.assertEqual(host.state(NATIVE), "gone")
        self.assertIsNone(HerdrHost(self.config).state(NATIVE))
        # A listing that could not be read tells nothing.
        self.state("herdr", sessions="broken", agents={})
        self.assertIsNone(host.state(NATIVE))

    def test_orca_state_waits_briefly_for_an_idle_terminal(self):
        host = OrcaHost(self.config)
        recorded = {"terminal_handle": "term_1", "pane_key": "tab:1"}
        self.assertIsNone(host.state(NATIVE))
        for values, state in (({"idle": True}, "idle"), ({"idle": False}, "working"),
                              ({"wait_error": "timeout"}, "working"), ({"wait_error": "terminal_handle_stale"}, "gone"),
                              ({"wait_error": "terminal_not_found"}, "gone"), ({"wait_error": "internal"}, None)):
            self.state("orca", **values)
            self.assertEqual(host.state(NATIVE, recorded), state, values)
        self.assertEqual(self.calls("orca")[0], ["terminal", "wait", "--terminal", "term_1", "--for", "tui-idle",
                                                 "--timeout-ms", "1000", "--json"])
        self.assertIsNone(ClaudeInboxHost(self.config).state(NATIVE, {"socket": "/missing"}))


class FrontEndSupervisorTests(HostCase):
    """A harness that cannot report its state is followed through the front-end that shows it."""

    def setUp(self):
        super().setUp()
        self.sender = MagicMock(supports_send=True)
        self.sender.send.return_value = {"status": "queued", "queue_id": "q", "clientUserMessageId": "m"}
        self.lead = Service(self.config, self_ref="agy:lead")
        self.addCleanup(self.lead.close)
        self.lead.adapters["agy"] = self.sender
        self.lead.group_create("room", [self.path])
        self.lead.join("room/lead")
        self.lead.join("room/claude", str(NATIVE))

    def shows(self, status):
        agents = [] if status == "gone" else [agent("w1:p2", status, SESSION)] if status else []
        self.state("herdr", sessions=[{"name": "main", "running": True}], agents={"main": agents})

    def dispatch(self, text="work"):
        # The target reads earlier mail, so each message gets its own notice.
        reader = Service(self.config, self_ref=str(NATIVE))
        reader.check()
        reader.close()
        self.shows("idle")
        with patch.object(Service, "_start_supervisor"):
            sent = self.lead.send("claude", text)
        self.assertEqual((sent["delivery_status"], sent["notice"]["route"]), ("queued", "host:herdr"))
        return sent["dispatch_id"]

    def supervisor(self, states, on_poll=None):
        """A supervisor whose clock moves only when it sleeps; each poll after a sleep sees the next state."""
        supervisor = Service(self.config, self_ref="agy:lead", readonly=True)
        self.addCleanup(supervisor.close)
        supervisor.adapters["agy"] = self.sender
        states = list(states)
        clock = [0.0]

        def sleep(seconds):
            clock[0] += seconds
            self.shows(states.pop(0) if len(states) > 1 else states[0])
            if on_poll:
                on_poll(clock[0])
        self.shows(states.pop(0) if len(states) > 1 else states[0])
        supervisor.clock, supervisor.sleep = (lambda: clock[0]), sleep
        self.clock = clock
        return supervisor

    def settled(self):
        return self.lead.store.db.execute("SELECT * FROM dispatches WHERE kind='settled' ORDER BY rowid").fetchall()

    def test_a_turn_seen_working_ends_on_two_idle_polls(self):
        dispatch = self.dispatch()
        supervisor = self.supervisor(["working", "working", "idle", "idle"])
        result = supervisor.supervise(dispatch, interval=5)
        self.assertEqual((result["status"], result["state"], result["observed"], self.clock[0]),
                         ("settled", "idle", "herdr", 15.0))
        row, = self.settled()
        self.assertEqual((row["reply_to"], row["from_native_id"], row["target_native_id"]), (dispatch, SESSION, "lead"))
        # The target's turn ended without check: the sender learns the message is still unread.
        self.assertEqual(row["body"], f"room/claude stopped (idle, observed in herdr) after message {dispatch}. "
                                      f"Message {dispatch} is still unread.")
        self.assertEqual(supervisor.supervise(dispatch, interval=5)["status"], "duplicate")
        self.assertEqual(len(self.settled()), 1)

    def test_a_turn_too_short_to_see_ends_after_the_grace_period(self):
        dispatch = self.dispatch()
        result = self.supervisor(["idle"]).supervise(dispatch, interval=5)
        self.assertEqual((result["status"], result["state"], self.clock[0]), ("settled", "idle", 20.0))

    def test_a_reply_or_report_means_no_settled_mail(self):
        dispatch = self.dispatch()
        target = Service(self.config, self_ref=str(NATIVE))
        self.addCleanup(target.close)
        target.adapters["agy"] = self.sender
        target.reply(dispatch, "done, see the diff")
        result = self.supervisor(["working", "idle", "idle"]).supervise(dispatch, interval=5)
        self.assertEqual(result["status"], "reported")
        self.assertEqual(self.settled(), [])

    def test_a_dialog_is_not_an_end_and_a_closed_pane_is(self):
        dispatch = self.dispatch()
        result = self.supervisor(["blocked", "blocked", "blocked", "idle", "idle", "idle"]).supervise(dispatch,
                                                                                                    interval=5)
        # Blocked at 0, 5 and 10 s, idle at 15 and 20 s: never seen working, so the grace period decides.
        self.assertEqual((result["state"], self.clock[0]), ("idle", 20.0))
        # The dialog was reported once, while the supervisor watched on.
        blocked, stopped = self.settled()
        self.assertEqual((blocked["idempotency_key"], blocked["body"]), (
            f"blocked-{dispatch}", f"room/claude is waiting at an approval or question after message {dispatch}; "
                                   "still watching."))
        self.assertEqual(stopped["idempotency_key"], f"settled-{dispatch}")
        second = self.dispatch("more")
        result = self.supervisor(["working", "gone"]).supervise(second, interval=5)
        self.assertEqual((result["status"], result["state"]), ("settled", "gone"))
        self.assertEqual(self.settled()[-1]["body"], f"room/claude is gone: its herdr pane closed after message {second}. "
                                                     f"Message {second} is still unread.")
        # The overall limit still holds.
        third = self.dispatch("long")
        result = self.supervisor(["working"]).supervise(third, timeout=12, interval=5)
        self.assertEqual((result["state"], self.settled()[-1]["body"]),
                         ("timeout", f"room/claude is still running (timeout) after message {third}. "
                                     f"Message {third} is still unread."))

    def test_a_front_end_decides_while_the_harness_reports_offline(self):
        dispatch = self.dispatch()
        supervisor = self.supervisor(["working", "idle", "idle"])
        supervisor.adapters["claude"] = MagicMock(supports_probe=True)
        supervisor.adapters["claude"].probe.return_value = {"state": "offline", "reason": "not loaded"}
        result = supervisor.supervise(dispatch, interval=5)
        self.assertEqual((result["status"], result["state"], result["observed"], self.clock[0]),
                         ("settled", "idle", "herdr", 10.0))
        self.assertEqual(self.settled()[-1]["body"],
                         f"room/claude stopped (idle, observed in herdr) after message {dispatch}. "
                         f"Message {dispatch} is still unread.")

    def test_a_session_no_front_end_shows_stays_unobserved(self):
        dispatch = self.dispatch()
        # The notice went through Herdr, which recorded the pane.
        row, = self.lead.store.db.execute("SELECT frontend, data FROM locations").fetchall()
        self.assertEqual((row["frontend"], json.loads(row["data"])), ("herdr", {"pane_id": "w1:p2", "session": "main"}))
        # That pane is gone before the supervisor ever saw it: no stop is reported, the session may have ended
        # before. The sender is told once that it cannot be observed.
        result = self.supervisor([None]).supervise(dispatch, interval=5)
        self.assertEqual((result["status"], result["error"]["code"]), ("unobserved", "closed_unobserved"))
        told, = self.settled()
        self.assertEqual(told["body"], f"room/claude cannot be observed after message {dispatch}: herdr no longer "
                                       f"shows {NATIVE}, and this watch never saw it. No stop notice will follow; "
                                       "check with session-dns status room/claude --live or session-dns read "
                                       f"room/claude. Message {dispatch} is still unread.")
        self.assertEqual(result["settled"]["dispatch_id"], told["dispatch_id"])
        # Without a record no front-end shows it at all; the sender was told already.
        with self.lead.store.write() as db:
            db.execute("DELETE FROM locations")
        result = self.supervisor([None]).supervise(dispatch, interval=5)
        self.assertEqual((result["status"], result["error"]["code"]), ("unobserved", "unsupported_wait"))
        self.assertEqual(len(self.settled()), 1)
        # A target that answered gets no such mail.
        second = self.dispatch("more")
        target = Service(self.config, self_ref=str(NATIVE))
        self.addCleanup(target.close)
        target.adapters["agy"] = self.sender
        target.reply(second, "already done")
        result = self.supervisor([None]).supervise(second, interval=5)
        self.assertEqual((result["status"], result["report"]), ("unobserved", ANY))
        self.assertEqual(len(self.settled()), 1)

    def test_herdr_answers_gone_from_a_recorded_pane_in_a_fresh_process(self):
        self.shows(None)
        self.assertIsNone(HerdrHost(self.config).state(NATIVE))
        self.assertEqual(HerdrHost(self.config).state(NATIVE, {"pane_id": "w1:p2", "session": "main"}), "gone")
        self.state("herdr", sessions="broken", agents={})
        self.assertIsNone(HerdrHost(self.config).state(NATIVE, {"pane_id": "w1:p2"}))

    def test_the_registry_guard_stops_a_supervisor_polling_a_front_end(self):
        dispatch = self.dispatch()

        def roll_back(now):
            if now == 10:
                db = sqlite3.connect(self.config.db)
                db.execute("PRAGMA user_version=2")
                db.close()
        supervisor = self.supervisor(["working"], on_poll=roll_back)
        with patch("sys.stdout"):
            result = _helper(supervisor, lambda s: s.supervise(dispatch, timeout=60, interval=5))
        self.assertEqual((result["event"], result["version"], self.clock[0]), ("registry_changed", 2, 10.0))
        db = sqlite3.connect(self.config.db)
        self.addCleanup(db.close)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM dispatches WHERE kind='settled'").fetchone()[0], 0)


class FakeTime:
    """Stands in for the service module's time: monotonic moves only when the service sleeps."""

    def __init__(self, on_sleep=None):
        self.now, self.on_sleep, self.sleeps = 0.0, on_sleep, []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds
        if self.on_sleep:
            self.on_sleep(len(self.sleeps))

    def __getattr__(self, name):
        import time
        return getattr(time, name)


class WaitTests(HostCase):
    """wait follows the same end-of-turn rule as the supervisor."""

    def setUp(self):
        super().setUp()
        self.lead = Service(self.config, self_ref="agy:lead")
        self.addCleanup(self.lead.close)
        self.lead.group_create("room", [self.path])
        self.lead.join("room/lead")
        self.lead.join("room/claude", str(NATIVE))

    def shows(self, status):
        agents = [agent("w1:p2", status, SESSION)] if status else []
        self.state("herdr", sessions=[{"name": "main", "running": True}], agents={"main": agents})

    def wait(self, states, **options):
        states = list(states)
        self.shows(states.pop(0) if len(states) > 1 else states[0])
        clock = FakeTime(lambda n: self.shows(states.pop(0) if len(states) > 1 else states[0]))
        with patch("session_dns.service.time", clock):
            result = self.lead.wait(["room/claude"], timeout=options.pop("timeout", 600), interval=5, **options)
        return result, result["members"][0], clock

    def test_a_refused_delivery_is_not_reported_as_a_busy_target(self):
        from session_dns.cli import _nudge_result, _receipt
        refused = {"route": "adapter", "status": "failed", "code": "bridge_failed",
                   "message": "thread/resume: thread 01\nalready has an active writer"}
        sent = _receipt({"dispatch_id": "d1", "delivery_status": "stored", "form": "wake",
                         "target_harness": "codex", "target_native_id": "01",
                         "notice": {"deferred": True, "refused": refused}})
        self.assertIn("harness refused (bridge_failed: thread/resume: thread 01 already has an active writer), "
                      "notice deferred", sent)
        self.assertNotIn("target busy", sent)
        nudged = _nudge_result({"target": "codex:01", "delivery_status": "stored", "deferred": True,
                                "refused": refused, "unread": 2})
        self.assertIn("harness refused (bridge_failed", nudged)
        self.assertNotIn("\n", nudged)
        busy = _nudge_result({"target": "codex:01", "delivery_status": "stored", "deferred": True, "unread": 2})
        self.assertIn("target busy, notice deferred", busy)
        long = _nudge_result({"target": "codex:01", "delivery_status": "stored", "deferred": True, "unread": 0,
                              "refused": {"code": "bridge_failed", "message": "x" * 400}})
        self.assertLess(len(long), 260)

    def test_a_session_only_a_front_end_shows_is_waitable(self):
        result, card, clock = self.wait(["working", "working", "idle", "idle"])
        self.assertEqual((result["settled"], result["timed_out"], clock.now), (["room/claude"], False, 15.0))
        self.assertEqual((card["state"], card["observed"], card["source"]), ("idle", "herdr", "herdr"))
        from session_dns.cli import _wait_result
        self.assertIn("room/claude: idle, observed in herdr", _wait_result(result))
        # A closed pane ends the wait as gone.
        result, card, _ = self.wait(["working", None])
        self.assertEqual((card["state"], card["observed"]), ("gone", "herdr"))
        # Idle from the start ends after the front-end grace period.
        _, card, clock = self.wait(["idle"])
        self.assertEqual((card["state"], clock.now), ("idle", 20.0))

    def test_no_probe_and_no_front_end_cannot_be_waited_on(self):
        with self.assertRaises(Error) as ctx:
            self.wait([None])
        self.assertEqual(ctx.exception.code, "unsupported_wait")
        self.assertIn("room/claude", ctx.exception.message)
        self.assertIn("no front-end shows it", ctx.exception.message)

    def test_offline_never_seen_live_returns_but_says_so(self):
        adapter = MagicMock(supports_probe=True)
        adapter.probe.return_value = {"state": "offline", "source": "claude", "reason": "not loaded"}
        self.lead.adapters["claude"] = adapter
        result, card, _ = self.wait([None])
        self.assertEqual((result["settled"], card["state"], card["observed"]), (["room/claude"], "offline", False))
        from session_dns.cli import _wait_result
        self.assertIn("room/claude: not seen live; a session hosted in a terminal outside Herdr and Orca may still "
                      "be working", _wait_result(result))
        # Offline while a front-end shows it working: the front-end decides.
        result, card, clock = self.wait(["working", "idle", "idle"])
        self.assertEqual((card["state"], card["observed"], clock.now), ("idle", "herdr", 10.0))
        # Seen running, then offline: the turn ended, observed by the harness.
        states = iter([{"state": "live:running", "source": "claude", "reason": "busy"},
                       {"state": "offline", "source": "claude", "reason": "unloaded"}])
        adapter.probe.side_effect = lambda _: next(states)
        self.lead.hosts = hosts.enabled(self.config)  # Hosts that never showed this session.
        _, card, _ = self.wait([None])
        self.assertEqual(card["state"], "offline")
        self.assertNotIn("observed", card)


class Inbox:
    """A Unix socket server standing in for a Claude Code session's inbox."""

    def __init__(self, path):
        self.path = path
        self.lines = []
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(path)
        self.server.listen()
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        while True:
            try:
                connection, _ = self.server.accept()
            except OSError:
                return
            with connection:
                data = b""
                while chunk := connection.recv(65536):
                    data += chunk
            self.lines.extend(data.decode("utf-8").splitlines())

    def wait(self, count):
        for _ in range(200):
            if len(self.lines) >= count:
                return self.lines
            threading.Event().wait(0.01)
        return self.lines

    def close(self):
        self.server.close()


class Located(hosts.Host):
    name = "next"

    def __init__(self):
        super().__init__()
        self.woken = []

    def locate(self, native, recorded=None):
        return {"pane_id": "p1"}

    def wake(self, native, text, where):
        self.woken.append(text)
        return {"status": "queued"}


@unittest.skipUnless(hasattr(socket, "AF_UNIX"), "the Claude Code inbox host is off where Python has no AF_UNIX "
                     "sockets (Windows), and its stand-in inbox is one")
class ClaudeInboxTests(HostCase):
    def setUp(self):
        super().setUp()
        # Unix socket paths are limited to about a hundred bytes.
        base = tempfile.gettempdir() if len(tempfile.gettempdir()) < 60 else "/tmp"
        self.sockets = tempfile.mkdtemp(prefix="sdns-", dir=base)
        self.addCleanup(shutil.rmtree, self.sockets, True)
        self.socket = os.path.join(self.sockets, "inbox.sock")
        self.config = dataclasses.replace(self.config, hosts="claude-inbox")
        os.environ.update({"CLAUDE_CODE_SESSION_ID": SESSION, "CLAUDE_CODE_MESSAGING_SOCKET": self.socket,
                           "CLAUDE_CODE_MESSAGING_TOKEN": "token-that-must-stay-private"})
        target = Service(self.config)
        self.addCleanup(target.close)
        target.group_create("room", [self.path])
        target.join("room/claude")
        del os.environ["CLAUDE_CODE_SESSION_ID"]
        self.lead = Service(self.config, self_ref="agy:lead")
        self.addCleanup(self.lead.close)
        self.lead.adapters["agy"] = MagicMock(supports_send=True)
        self.lead.join("room/lead")
        self.target = Service(self.config, self_ref=str(NATIVE))
        self.addCleanup(self.target.close)

    def test_a_claude_caller_records_only_its_socket_path(self):
        row, = self.lead.store.db.execute("SELECT * FROM locations").fetchall()
        self.assertEqual((row["harness"], row["frontend"], json.loads(row["data"])),
                         ("claude", "claude-inbox", {"socket": self.socket}))
        self.lead.close()
        for name in os.listdir(self.path):
            if name.startswith("db"):
                self.assertNotIn(b"token-that-must-stay-private", (self.path / name).read_bytes(), name)
        # Another harness's session does not record a Claude Code socket.
        os.environ["CODEX_THREAD_ID"] = "other"
        codex = Service(self.config)
        self.addCleanup(codex.close)
        codex.group_list()
        codex.join("room/codex")
        self.assertEqual(codex.store.db.execute("SELECT COUNT(*) FROM locations").fetchone()[0], 1)
        codex.close()
        # By default the host is off, and a Claude Code session records nothing about its socket.
        del os.environ["CODEX_THREAD_ID"]
        os.environ["CLAUDE_CODE_SESSION_ID"] = "0b5c6f2e-1d3a-4e8f-9a7b-2c4d6e8f0a1b"
        default = Service(dataclasses.replace(self.config, hosts=None, herdr=None, orca=None))
        self.addCleanup(default.close)
        default.join("room/other")
        self.assertEqual(default.store.db.execute("SELECT COUNT(*) FROM locations").fetchone()[0], 1)

    def test_locate_needs_a_claude_session_and_a_live_socket(self):
        host = ClaudeInboxHost(self.config)
        self.assertIsNone(host.locate(NATIVE, {"socket": self.socket}))  # Nothing listens yet.
        inbox = Inbox(self.socket)
        self.addCleanup(inbox.close)
        self.assertEqual(host.locate(NATIVE, {"socket": self.socket}), {"host": "claude-inbox", "socket": "inbox.sock"})
        self.assertIsNone(host.locate(Native("codex", "x"), {"socket": self.socket}))
        self.assertIsNone(host.locate(NATIVE, {"socket": str(self.path / "db")}))
        self.assertIsNone(host.locate(NATIVE))

    def test_wake_writes_one_line_and_a_dead_inbox_falls_through(self):
        inbox = Inbox(self.socket)
        self.addCleanup(inbox.close)
        sent = self.lead.send("claude", "review the diff")
        self.assertEqual((sent["form"], sent["delivery_status"], sent["notice"]["route"], sent["notice"]["receipt"]),
                         ("wake", "queued", "host:claude-inbox", "none"))
        self.assertNotIn(self.sockets, json.dumps(sent))
        notice = "[session-dns] 1 new message(s) from room/lead. Run `session-dns check` to read and handle them."
        line, = inbox.wait(1)
        self.assertEqual(json.loads(line), {
            "type": "user", "from": "session-dns",
            "message": {"role": "user", "content": f'<cross-session-message from-name="session-dns">\n{notice}\n'
                                                   "</cross-session-message>"}})
        # A notice sent again for the same unread mail differs, so Claude Code does not drop it as a repeat.
        self.lead.nudge("claude")
        self.assertIn(notice + " (notice #2)", json.loads(inbox.wait(2)[1])["message"]["content"])
        self.target.check()

        # The session ended: its socket file stays but refuses connections. The location is dropped and the
        # next host that located the session tries.
        inbox.close()
        following = Located()
        self.lead.hosts = [ClaudeInboxHost(self.config), following]
        moved = self.lead.send("claude", "second")
        self.assertEqual((moved["delivery_status"], moved["notice"]["route"]), ("queued", "host:next"))
        self.assertEqual(len(following.woken), 1)
        self.assertEqual(self.lead.store.db.execute("SELECT COUNT(*) FROM locations").fetchone()[0], 0)
        self.target.check()

        # With no other host the mail is stored for check, not failed.
        self.lead.store.db.execute("INSERT INTO locations(host,harness,native_id,frontend,data) VALUES(?,?,?,?,?)",
                                   ("test", "claude", SESSION, "claude-inbox", json.dumps({"socket": self.socket})))
        self.lead.hosts = [ClaudeInboxHost(self.config)]
        stored = self.lead.send("claude", "third")
        self.assertEqual((stored["delivery_status"], stored["notice"]["route"]), ("stored", None))
        self.assertEqual(self.target.check()["messages"][0]["body"], "third")


class DefaultHostTests(HostCase):
    @unittest.skipIf(os.name == "nt", "the fake herdr and orca are found on PATH without an extension; Windows "
                     "finds only names with a PATHEXT one, and neither front end runs there")
    def test_default_hosts_are_the_front_ends_that_are_installed(self):
        self.assertEqual([h.name for h in hosts.enabled(self.config)], ["herdr", "orca"])
        self.assertEqual([h.name for h in hosts.enabled(Config("db", "h", "v", "b", "s", orca="/bin/orca"))],
                         ["orca"])
        # The Claude Code inbox is used only when named.
        self.assertEqual([h.name for h in hosts.enabled(Config("db", "h", "v", "b", "s", hosts="claude-inbox,orca"))],
                         ["claude-inbox", "orca"])
        self.assertEqual(hosts.enabled(Config("db", "h", "v", "b", "s", hosts="", herdr="/bin/herdr")), [])
        self.assertEqual([h.name for h in hosts.enabled(Config("db", "h", "v", "b", "s", hosts="orca"))], ["orca"])
        with patch.dict(os.environ, {"SESSION_DNS_HERDR": self.herdr, "SESSION_DNS_ORCA": "", "PATH": str(self.path),
                                     "SESSION_DNS_HOSTS": "herdr,orca"}):
            config = Config.from_env()
        self.assertEqual((config.herdr, config.orca, config.hosts), (self.herdr, self.orca, "herdr,orca"))

    def test_locations_come_from_documented_variables(self):
        self.assertEqual(hosts.locations({"HERDR_PANE_ID": "w1:p1", "HERDR_WORKSPACE_ID": "w1", "OTHER": "x"}),
                         {"herdr": {"pane_id": "w1:p1", "workspace_id": "w1"}})
        self.assertEqual(hosts.locations({"HERDR_WORKSPACE_ID": "w1", "ORCA_WORKTREE_ID": "wt"}), {})
        self.assertEqual(hosts.locations({"ORCA_PANE_KEY": "tab:1"}), {"orca": {"pane_key": "tab:1"}})


if __name__ == "__main__":
    unittest.main()
