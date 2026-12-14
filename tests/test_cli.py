import json
import os
import shlex
import signal
import sqlite3
import subprocess
import sys
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path

from test_adapters import (UNIX_SERVER, THREAD_ID, FakeReadState, frame, read_frame, read_request, response, turn, unix_server,
                           websocket_upgrade)
from test_claude import write_dialogue, write_fixture
from test_opening import repository  # noqa: E402


WORKSPACE = Path(__file__).resolve().parents[1]
CALLER = "codex:10000000-0000-0000-0000-000000000000"
# Detached helpers and fake bridges are checked by polling for their outcome. The deadline only bounds a broken
# run, so it is generous: a loaded machine must not turn a slow helper into a failure.
PATIENCE = 60
SPAWNED = "20000000-0000-0000-0000-000000000000"
OTHER = "codex:30000000-0000-0000-0000-000000000000"

FAKE_VIEW = '''\
import json, os, sys
LONG = "70000000-0000-0000-0000-000000000007"
from datetime import datetime, timezone
from pathlib import Path

root = Path(os.environ["SESSION_DNS_TEST_ROOT"])
with (root / "view-calls.jsonl").open("a", encoding="utf-8") as log:
    print(json.dumps(sys.argv[1:]), file=log)
argv = sys.argv[1:]


def option(name):
    return argv[argv.index(name) + 1] if name in argv else None


if argv[0] == "read" and (option("--cursor") or argv[1] == "codex:" + LONG):
    # A long Codex session as session-view pages it. Outline row 3 is a compaction, so outline and text
    # indexes differ after it; cursors are "sv_VIEW_POSITION_OFFSET".
    rows = [{"index": i, "line": 10 + i, "timestamp": 1795497572397 + 60000 * i,
             "role": "event" if i == 3 else ("user" if i % 2 == 0 else "assistant"),
             "kind": "compaction" if i == 3 else "message",
             "text": "" if i == 3 else f"message {i} " + "word " * 60} for i in range(8)]
    if option("--cursor"):
        view, position, offset = option("--cursor").split("_")[1:]
        position, offset = int(position), int(offset)
    else:
        view, offset = option("--view") or "text", 0
    items = rows if view == "outline" else [dict(row, index=n) for n, row in
                                            enumerate(r for r in rows if r["kind"] == "message")]
    if not option("--cursor"):
        if option("--line"):
            found = [n for n, row in enumerate(items) if str(row["line"]) == option("--line")]
            if not found:
                print(json.dumps({"error": "NOT_IN_VIEW", "message": "No message at this source position."}),
                      file=sys.stderr)
                sys.exit(1)
            position = found[0]
        elif option("--index"):
            position = int(option("--index"))
            if position >= len(items):
                print(json.dumps({"error": "NOT_IN_VIEW", "message": "No message at this index."}),
                      file=sys.stderr)
                sys.exit(1)
        elif option("--last"):
            position = max(0, len(items) - int(option("--last")))
        else:
            position = 0 if view == "outline" else max(0, len(items) - 5)
    budget, used, page = int(option("--budget-chars") or 5000), 0, []
    while position < len(items) and used < budget:
        row = items[position]
        if view == "outline":
            text = (f"line={row['line']} 2026-11-24T05:19:32Z [compaction]" if row["kind"] == "compaction" else
                    f"line={row['line']} 2026-11-24T05:19:32Z {row['role']} chars={len(row['text'])} | "
                    + row["text"][:90] + "…")
            page.append({**row, "text": text, "message_chars": len(row["text"]), "continued": False,
                         "has_more_in_message": False})
            used += len(text)
            position += 1
            continue
        piece = row["text"][offset:offset + budget - used]
        page.append({**row, "text": piece, "offset": offset, "continued": offset > 0,
                     "has_more_in_message": offset + len(piece) < len(row["text"])})
        used += len(piece)
        offset += len(piece)
        if offset >= len(row["text"]):
            position, offset = position + 1, 0
    more = position < len(items)
    cursor = f"sv_{view}_{position}_{offset}" if more else None
    print(json.dumps({"harness": "codex", "session": LONG, "path": str(root / "long.jsonl"), "view": view,
                      "messages": page, "has_more": more, "next_cursor": cursor,
                      "next_command": f"/abs/session-view read --cursor {cursor}" if more else None}))
    sys.exit(0)
action, target = sys.argv[1:3]
if action == "find":
    result = {"candidates": [{
        "harness": "dsh", "session": "40000000-0000-0000-0000-000000000000",
        "cwd": str(root / "repo"), "title": "Unassigned peer", "path": str(root / "transcript.jsonl"),
    }], "truncated": False}
    mode = os.environ.get("SESSION_DNS_TEST_SUBAGENT")
    include_subagents = "--include-subagents" in sys.argv
    if mode == "legacy" and include_subagents:
        print(json.dumps({"error": "ARGUMENT", "message": "Unknown option."}), file=sys.stderr)
        sys.exit(2)
    if mode == "modern":
        candidate, = result["candidates"]
        if include_subagents or target == "dsh:" + candidate["session"]:
            candidate.update(is_subagent=True, parent_session="dsh:session-parent")
        else:
            result["candidates"] = []
else:
    harness, native = target.split(":", 1)
    result = {"harness": harness, "session": native, "path": str(root / "transcript.jsonl")}
    if action == "info":
        result["last_time"] = datetime.now(timezone.utc).isoformat()
    elif action == "read":
        result["messages"] = [{"role": "assistant", "timestamp": 1795497572397, "text": "Fixture transcript\\nSecond line"}]
    elif action == "search":
        result["matches"] = [{"role": "assistant", "text": "Fixture search match"}]
    else:
        raise AssertionError(action)
print(json.dumps(result))
'''

FAKE_BRIDGE = '''\
import json, os, sqlite3, sys
from pathlib import Path

root = Path(os.environ["SESSION_DNS_TEST_ROOT"])
action = sys.argv[1]
log_entry = {"argv": sys.argv[1:]}
if action == "new":
    assert "--prompt" not in sys.argv and "--task-file" not in sys.argv, sys.argv
    receipt = {"status": "created", "threadId": "20000000-0000-0000-0000-000000000000"}
elif action == "send":
    native_id = sys.argv[2]
    assert sys.argv[3] == "-", sys.argv
    with sqlite3.connect(os.environ["SESSION_DNS_DB"]) as db:
        pending, = db.execute(
            "SELECT to_member_id FROM dispatches WHERE target_native_id=? AND delivery_status='pending'",
            (native_id,),
        )
        if pending[0] is not None:
            assert db.execute(
                "SELECT 1 FROM members WHERE id=? AND native_id=? AND archived_at IS NULL",
                (pending[0], native_id),
            ).fetchone()
    log_entry["text"] = sys.stdin.read()
    receipt = {"status": "queued", "threadId": native_id, "queue_id": "queue-1",
               "clientUserMessageId": "message-1"}
else:
    raise AssertionError(action)
with (root / "bridge-calls.jsonl").open("a", encoding="utf-8") as log:
    print(json.dumps(log_entry), file=log)
print(json.dumps(receipt))
'''


class CliTests(unittest.TestCase):
    def setUp(self):
        parent = Path(os.environ.get("TMPDIR") or WORKSPACE / "tmp")
        if not parent.is_dir() and (WORKSPACE / ".tmp").is_dir():
            parent = WORKSPACE / ".tmp"
        parent.mkdir(exist_ok=True)
        # The detached workers a command starts may still have their logs open when a test ends; Windows
        # removes no open file, so there what they hold is left for them.
        scratch = tempfile.TemporaryDirectory(prefix="cli-", dir=parent,
                                              **({"ignore_cleanup_errors": True} if os.name == "nt" else {}))
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.registry = self.root / "state" / "registry.sqlite3"
        self.scope = self.root / "repo"
        self.scope.mkdir()
        self.other_scope = self.root / "other"
        self.other_scope.mkdir()
        (self.root / "transcript.jsonl").write_text("{}\n", encoding="utf-8")
        self.env = os.environ.copy()
        for name in ("CODEX_THREAD_ID", "DSH_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID",
                     "ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN",
                     "CLAUDE_CODE_SESSION_ID", "CLAUDE_CONFIG_DIR", "HERDR_PANE_ID", "HERDR_WORKSPACE_ID",
                     "HERDR_TAB_ID", "HERDR_SESSION", "ORCA_TERMINAL_HANDLE", "ORCA_PANE_KEY", "ORCA_WORKTREE_ID",
                     "CLAUDE_CODE_MESSAGING_SOCKET", "SESSION_DNS_SSH"):
            self.env.pop(name, None)
        self.env.update({
            "HOME": str(self.root), "USERPROFILE": str(self.root),
            # The scratch directory can be inside an unrelated Git checkout.
            "GIT_CEILING_DIRECTORIES": str(self.root),
            "CODEX_HOME": str(self.root / "codex-home"),
            "CODEX_THREAD_ID": CALLER.split(":", 1)[1],
            "SESSION_DNS_HOST": "fixture-host",
            "SESSION_DNS_DB": str(self.registry),
            "SESSION_DNS_CODEX_SOCKET": str(self.root / "absent.sock"),
            "SESSION_DNS_DSH_SOCKET": str(self.root / "absent-dsh.sock"),
            # Never the real claude: a spawn here would start a session.
            "SESSION_DNS_CLAUDE": str(self.root / "absent-claude"),
            "SESSION_DNS_SESSION_VIEW": self.executable("fake-view", FAKE_VIEW),
            "SESSION_DNS_CODEX_BRIDGE": self.executable("fake-bridge", FAKE_BRIDGE),
            "SESSION_DNS_TEST_ROOT": str(self.root),
            # A front-end on the machine running the tests must not take part.
            "SESSION_DNS_HOSTS": "",
            # Detached helpers poll at 0.2 s, so a test waits for their outcome, not for their interval.
            "SESSION_DNS_HELPER_INTERVAL": "0.2",
            "PYTHONDONTWRITEBYTECODE": "1",
            **dict.fromkeys(("TMPDIR", "TMP", "TEMP"), str(self.root)),
        })

    def executable(self, name, source):
        path = self.root / name
        path.write_text(f"#!{sys.executable}\n{source}", encoding="utf-8")
        path.chmod(0o700)
        return str(path)

    def cli(self, *args, stdin=None, expected=0):
        result = subprocess.run(
            [sys.executable, str(WORKSPACE / "bin/session-dns"), *map(str, args)],
            cwd=self.scope, env=self.env, input=stdin, encoding="utf-8", capture_output=True,
            timeout=PATIENCE, check=False,
        )
        self.assertEqual(result.returncode, expected, (args, result.stdout, result.stderr))
        return result

    def result(self, *args, stdin=None, expected=0):
        result = self.cli(*args, "--json", stdin=stdin, expected=expected)
        self.assertEqual(result.stderr, "")
        return json.loads(result.stdout)

    def test_advice_from_a_used_harness_service_follows_the_result(self):
        """What an adapter advises (an out-of-date Codex App Server) is printed after the result or the error."""
        import contextlib, io
        from unittest.mock import patch
        from session_dns import cli
        from session_dns.service import Service

        def run(*argv):
            out, err = io.StringIO(), io.StringIO()
            with patch.dict(os.environ, self.env, clear=True), contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(err):
                code = cli.main(list(argv))
            return code, out.getvalue(), err.getvalue()

        advice = "The Codex App Server on /s runs Codex 0.1.0 and was not started by codex app-server daemon."
        with patch.object(Service, "advice", return_value=[advice]):
            code, out, err = run("group", "list")
            self.assertEqual((code, out, err), (0, f"No groups\nWarning: {advice}\n", ""))
            code, out, err = run("group", "list", "--json")
            self.assertEqual((code, json.loads(out), err), (0, {"groups": [], "advice": [advice]}, ""))
            # A failed command names it too: the failure may be its symptom.
            code, out, err = run("group", "show", "missing")
            self.assertEqual((code, out), (1, ""))
            self.assertTrue(err.endswith(f"\nsession-dns: warning: {advice}\n"), err)
            code, out, err = run("group", "show", "missing", "--json")
            self.assertEqual((code, json.loads(out)["advice"], err), (1, [advice], ""))
        code, out, err = run("group", "list", "--json")
        self.assertEqual(json.loads(out), {"groups": []})

    def create_room_and_join(self):
        self.result("group", "create", "room", "--scope", self.scope)
        return self.result("join", "room/lead", "--role", "Coordinator")

    def test_tree_leaves_out_a_room_with_no_activity_for_a_week(self):
        """Finished work nobody archived stays out of the default tree and is named below it; --all, a REF and
        new mail bring it back."""
        self.create_room_and_join()
        self.assertEqual(self.result("tree")["quiet"], [])
        self.assertTrue(self.result("tree")["roots"])
        db = sqlite3.connect(self.registry)
        with db:
            db.execute("UPDATE members SET created_at='2001-01-01T00:00:00.000Z', "
                       "updated_at='2001-01-02T00:00:00.000Z'")
            db.execute("UPDATE dispatches SET created_at='2001-01-03T00:00:00.000Z'")
        db.close()
        default = self.result("tree")
        self.assertEqual(default["roots"], [])
        self.assertEqual([room["group"] for room in default["quiet"]], ["room"])
        text = self.cli("tree").stdout
        self.assertIn("Not shown, no activity for a week: room (last 2001-01-0", text)
        self.assertIn("session-dns tree --all", text)
        self.assertTrue(self.result("tree", "--all")["roots"])
        self.assertEqual(self.result("tree", "--all")["quiet"], [])
        self.assertTrue(self.result("tree", "@room")["roots"])
        # A member that works on its own writes only its transcript; the room is not finished.
        record = Path(self.scope) / "transcript.jsonl"
        record.write_text("{}\n", encoding="utf-8")
        db = sqlite3.connect(self.registry)
        with db:
            member = db.execute("SELECT id FROM members").fetchone()[0]
            db.execute("INSERT INTO metadata_cache(path,mtime_ns,size,member_id,data) VALUES(?,0,0,?,'{}')",
                       (str(record), member))
        db.close()
        self.assertTrue(self.result("tree")["roots"])
        self.assertEqual(self.result("tree")["quiet"], [])
        os.utime(record, (978307200, 978307200))
        self.assertEqual(self.result("tree")["roots"], [])
        self.result("send", "room/lead", "Wake the room", "--kind", "note")
        self.assertTrue(self.result("tree")["roots"])

    def test_task_file_dash_is_standard_input_in_every_command(self):
        """send and spawn read `--task-file -` from standard input; ask and reply do the same."""
        for words in (("reply", "00000000-0000-4000-8000-000000000000"), ("ask", "nowhere/nobody"),
                      ("send", "nowhere/nobody")):
            refused = self.result(*words, "--task-file", "-", stdin="Text from a pipe\n", expected=1)
            # The command got as far as its target: the text was read, not looked for as a file named "-".
            self.assertNotEqual(refused["error"]["code"], "input_error", refused)
            self.assertNotIn("No such file", json.dumps(refused))

    def test_whoami_answers_a_session_in_no_room(self):
        self.result("group", "create", "room", "--scope", self.scope)
        # No room yet: the address, the unread count and the rooms here, with exit status 0.
        answer = self.result("whoami")
        self.assertEqual((answer["self"], answer["caller"], answer["unread"], answer["teammates"]),
                         (None, CALLER, 0, []))
        self.assertEqual([group["name"] for group in answer["other_groups"]], ["room"])
        self.result("join", "room/lead", OTHER, "--self", OTHER)
        self.cli("send", CALLER, "A note for a session in no room.", "--kind", "note", "--self", OTHER)
        card = self.cli("whoami").stdout.splitlines()
        self.assertEqual(card[0], f"Self: {CALLER} | in no room")
        self.assertEqual(card[1], "  Unread: 1 (run session-dns check)")
        self.assertIn("session-dns join ROOM/ALIAS self", card[2])
        self.assertEqual(card[3:5], ["Other groups", f"room -> {Path(self.scope).resolve()}"])
        # Without any identity there is nobody to describe.
        del self.env["CODEX_THREAD_ID"]
        self.assertEqual(self.result("whoami", expected=1)["error"]["code"], "missing_self")

    def stop_background(self, log):
        """End a detached worker that a failed test left running."""
        for line in log.read_text(encoding="utf-8").splitlines() if log.exists() else []:
            event = json.loads(line)
            if event.get("event") == "started" and '"finished"' not in log.read_text(encoding="utf-8"):
                try:
                    os.kill(event["pid"], signal.SIGTERM)
                except ProcessLookupError:
                    pass

    def read_log(self, name):
        return [json.loads(line) for line in (self.root / name).read_text(encoding="utf-8").splitlines()]

    def hook(self, event, payload, *extra):
        stdin = payload if isinstance(payload, str) else json.dumps(payload)
        done = self.cli("hook", event, *extra, stdin=stdin)
        self.assertEqual(done.stderr, "")
        return json.loads(done.stdout) if done.stdout else None

    def app_server(self, rpc):
        """A Codex App Server on a Unix socket that answers one connection from rpc."""
        def handle(client, stream):
            websocket_upgrade(client, stream)
            init = read_request(stream)
            client.sendall(frame(1, response(init, {})))
            self.assertEqual(read_request(stream)["method"], "initialized")
            while True:
                opcode, data = read_frame(stream)
                if opcode == 8:
                    return
                request = json.loads(data)
                client.sendall(frame(1, response(request, rpc.request(request["method"], request["params"]))))
        return unix_server(handle)

    @UNIX_SERVER
    def test_mark_read_reports_each_target_and_fails_only_on_lookup(self):
        self.create_room_and_join()
        self.result("join", "room/worker", f"codex:{THREAD_ID}")
        self.result("join", "room/claude", "claude:0c1d2e3f-4a5b-4c6d-8e7f-901234567890")
        rpc = FakeReadState([turn(1, text="owner"), turn(2)], {"type": "turn", "turnId": "turn-2"})
        with self.app_server(rpc) as socket_path:
            self.env["SESSION_DNS_CODEX_SOCKET"] = socket_path
            self.assertEqual(self.cli("mark-read", "worker").stdout, "room/worker: marked (1 turn)\n")
        self.assertEqual(rpc.calls[-1][0], "thread/readState/update")
        # The room without the caller; a thread already read is left alone, and Claude Code has no marker.
        with self.app_server(rpc) as socket_path:
            self.env["SESSION_DNS_CODEX_SOCKET"] = socket_path
            targets = self.result("mark-read", "@room")["targets"]
        self.assertEqual([(entry["target"], entry["status"]) for entry in targets],
                         [("room/claude", "unsupported"), ("room/worker", "read")])
        # Kept is an outcome, not a failure.
        rpc = FakeReadState([turn(1, text="owner")], {"type": "turn", "turnId": "turn-1"})
        with self.app_server(rpc) as socket_path:
            self.env["SESSION_DNS_CODEX_SOCKET"] = socket_path
            self.assertEqual(self.cli("mark-read", "worker").stdout,
                             "room/worker: kept, turn turn-1 was not started by session-dns\n")
        self.env["SESSION_DNS_CODEX_SOCKET"] = str(self.root / "absent.sock")
        self.assertEqual(self.result("mark-read", "worker")["targets"][0]["status"], "kept")
        self.env["SESSION_DNS_MARK_READ"] = "0"
        self.assertIn("SESSION_DNS_MARK_READ=0", self.cli("mark-read", "worker").stdout)
        del self.env["SESSION_DNS_MARK_READ"]
        # A reference that resolves to nothing, or none at all, is an error.
        self.assertEqual(self.result("mark-read", "nobody", expected=1)["error"]["code"], "alias_not_in_room")
        self.assertIn("usage: session-dns mark-read", self.cli("mark-read", expected=2).stderr)

    @UNIX_SERVER
    def test_a_detached_read_marker_marks_the_turn_a_send_started(self):
        self.create_room_and_join()
        self.result("join", "room/worker", f"codex:{THREAD_ID}")
        # The bridge reports client message ID message-1: that, not the text, identifies the turn.
        rpc = FakeReadState([turn(1, text="owner"), turn(2, client="message-1", text="no prefix")],
                            {"type": "turn", "turnId": "turn-2"})
        loaded = {"data": [THREAD_ID], "nextCursor": None}
        lock = threading.Lock()

        def answer(method, params):
            with lock:
                if method == "initialize":
                    return {}
                return loaded if method == "thread/loaded/list" else rpc.request(method, params)
        # A short directory: a Unix socket path has a small length limit.
        socket_path = Path(tempfile.mkdtemp(prefix="app-")) / "s"
        self.addCleanup(lambda: socket_path.parent.rmdir())
        self.addCleanup(lambda: socket_path.unlink(missing_ok=True))
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(socket_path))
        listener.listen(8)
        listener.settimeout(0.2)
        stop = threading.Event()

        def serve():
            while not stop.is_set():
                try:
                    client, _ = listener.accept()
                except socket.timeout:
                    continue
                with client, client.makefile("rb") as stream:
                    client.settimeout(5)
                    try:
                        websocket_upgrade(client, stream)
                        while True:
                            opcode, data = read_frame(stream)
                            if opcode == 8:
                                break
                            request = json.loads(data)
                            if "id" in request:
                                client.sendall(frame(1, response(request, answer(request["method"],
                                                                                 request.get("params")))))
                    except (OSError, EOFError, AssertionError):
                        pass
        server = threading.Thread(target=serve, daemon=True)
        server.start()
        self.addCleanup(listener.close)
        self.addCleanup(server.join, 5)
        self.addCleanup(stop.set)
        self.env["SESSION_DNS_CODEX_SOCKET"] = str(socket_path)

        receipt = self.result("send", "worker", "--task", "review it")
        marker = receipt["mark_read"]
        self.assertEqual((marker["status"], marker["target"]), ("started", f"codex:{THREAD_ID}"))
        log = Path(marker["log"])
        self.assertEqual(log.parent, self.registry.parent / "watch")
        deadline = time.monotonic() + PATIENCE
        while time.monotonic() < deadline and '"finished"' not in (log.read_text(encoding="utf-8")
                                                                   if log.exists() else ""):
            time.sleep(0.1)
        events = self.read_log(log.relative_to(self.root))
        self.assertEqual(events[-1]["status"], "marked", events)
        self.assertEqual(events[-1]["read"], {"status": "marked", "turns": 1})
        self.assertEqual([event["event"] for event in events], ["started", "read", "finished"])
        with lock:
            self.assertIsNone(rpc.first)

    def test_claude_code_hooks_tell_a_session_about_new_mail_once(self):
        session = "0c1d2e3f-4a5b-4c6d-8e7f-901234567890"
        self.create_room_and_join()
        self.result("join", "room/claude", f"claude:{session}")
        stop = {"session_id": session, "hook_event_name": "Stop", "stop_hook_active": False}
        self.assertIsNone(self.hook("claude-stop", stop))
        # No front-end can reach the session, so the mail waits.
        self.assertEqual(self.result("send", "claude", "which branch?", "--kind", "question")["delivery_status"],
                         "stored")
        # No front-end shows it: the sender learns when it is read instead of a missing route.
        self.assertIn("stored; the recipient reads it at its next turn end or check",
                      self.cli("send", "claude", "is it urgent?", "--kind", "question").stdout)
        self.result("send", "claude", "fyi", "--kind", "note")
        notice = ("[session-dns] 3 new message(s) from room/lead. "
                  "Run `session-dns check` to read and handle them.")
        self.assertEqual(self.hook("claude-stop", stop), {"decision": "block", "reason": notice})
        # The notice is counted: the next Stop passes, whether or not Claude Code says a hook is active.
        self.assertIsNone(self.hook("claude-stop", {**stop, "stop_hook_active": True}))
        self.assertIsNone(self.hook("claude-stop", stop))
        sent = {d["kind"]: d for d in self.result("dispatches")["dispatches"]}
        self.assertEqual((sent["question"]["delivery_status"], sent["question"]["wake_count"]), ("queued", 1))
        self.assertEqual((sent["note"]["delivery_status"], sent["note"]["wake_count"]), ("stored", 0))
        # New mail reaches the next turn end, numbered like a repeated notice.
        self.result("send", "claude", "and the tests?", "--kind", "question")
        self.assertEqual(self.hook("claude-stop", stop), {"decision": "block", "reason": notice.replace(
            "3 new", "4 new") + " (notice #2)"})
        # There is no prompt hook: it would count a notice the turn may ignore. Unknown events stay silent.
        self.result("send", "claude", "still there?", "--kind", "question")
        prompt = {"session_id": session, "hook_event_name": "UserPromptSubmit", "prompt": "go on"}
        self.assertIsNone(self.hook("claude-prompt", prompt))
        self.assertEqual(self.hook("claude-stop", stop)["decision"], "block")

        # The hook's stdin is the only identity, and nothing makes it fail a turn.
        self.result("send", "claude", "one more?", "--kind", "question")
        for payload in ("", "not json", "[]", {"session_id": ""}, {"session_id": "not-a-uuid"}, {"other": 1}):
            self.assertIsNone(self.hook("claude-stop", payload), payload)
        self.assertIsNone(self.hook("claude-unknown", stop))
        self.assertIsNone(self.hook("claude-stop", {"session_id": "1c1d2e3f-4a5b-4c6d-8e7f-901234567890"},
                                    "--self", f"claude:{session}"))
        self.assertEqual(self.hook("claude-stop", stop, "--bogus-flag")["decision"], "block")
        # A Stop that passes ends the turn, and the work of the mail it read: silently.
        self.assertEqual(len(self.result("tree", "claude")["roots"][0]["in_flight"]), 5)
        self.assertEqual(len(self.result("check", "--self", f"claude:{session}")["messages"]), 6)
        self.assertEqual(self.hook("claude-stop", stop), None)
        self.assertEqual(self.result("tree", "claude")["roots"][0]["in_flight"], [])

    def test_claude_code_hooks_never_create_or_upgrade_a_registry(self):
        payload = {"session_id": "0c1d2e3f-4a5b-4c6d-8e7f-901234567890"}
        self.assertIsNone(self.hook("claude-stop", payload))
        self.assertFalse(self.registry.exists())
        self.create_room_and_join()
        db = sqlite3.connect(self.registry)
        db.execute("PRAGMA user_version=2")
        db.close()
        self.assertIsNone(self.hook("claude-stop", payload))
        db = sqlite3.connect(self.registry)
        self.addCleanup(db.close)
        self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 2)

    def test_help_and_invalid_arguments_leave_registry_absent(self):
        self.assertIn("spawn-cancel", self.cli("--help").stdout)
        self.assertIn("--scope", self.cli("group", "create", "--help").stdout)
        self.assertIn("usage:", self.cli("send", "room/lead", expected=2).stderr)
        bad = self.result("check-scope", expected=2)
        self.assertEqual(bad["error"]["code"], "usage_error")
        missing_file = self.result("send", "room/lead", "--task-file", self.root / "missing", expected=1)
        self.assertEqual(missing_file["error"]["code"], "input_error")
        self.assertFalse(self.registry.parent.exists())

    def test_help_lists_everyday_commands_first_and_each_has_real_examples(self):
        sys.path.insert(0, str(WORKSPACE / "src"))
        from session_dns import cli
        parser = cli._build_parser()
        text = self.cli("--help").stdout
        listed = [line.split()[0] for line in text.split("everyday commands:", 1)[1].splitlines()
                  if line.startswith("  ") and not line.startswith("   ")]
        names = set(parser._subparsers._group_actions[0].choices)
        # Every command once, the everyday ones first.
        self.assertEqual((sorted(listed), listed[:len(cli.EVERYDAY)]), (sorted(names), list(cli.EVERYDAY)))
        # No command: only the everyday list, with today's exit code.
        bare = self.cli(expected=2)
        self.assertIn("everyday commands:", bare.stderr)
        self.assertNotIn("mark-read", bare.stderr)
        self.assertEqual(self.result(expected=2)["error"]["code"], "usage_error")
        for name in cli.EVERYDAY:
            examples = [line.strip() for line in self.cli(name, "--help").stdout.split("examples:\n", 1)[1]
                        .splitlines() if line.strip()]
            self.assertTrue(2 <= len(examples) <= 4, (name, examples))
            for example in examples:
                words = shlex.split(example.replace("<UUID>", SPAWNED).replace("<ID>", "message-id"))
                self.assertEqual(words[:2], ["session-dns", name])
                self.assertEqual(parser.parse_args(words[1:]).operation, name, example)

    def test_text_output_says_what_to_do_next(self):
        self.create_room_and_join()
        self.result("join", "room/worker", OTHER)
        self.env["SESSION_DNS_MARK_READ"] = "0"
        task = self.cli("send", "worker", "review it").stdout.splitlines()
        self.assertEqual(task[-1], f"Next: session-dns wait {OTHER}, or carry on: its report arrives as mail "
                                   "(session-dns check).")
        question = self.cli("send", "worker", "which branch?", "--kind", "question").stdout
        self.assertTrue(question.endswith("Next: the answer arrives as mail; run session-dns check when its notice "
                                          "comes.\n"), question)
        self.assertNotIn("Next:", self.cli("send", "worker", "fyi", "--kind", "note").stdout)
        # A terminal without an identity hears nothing back: it can only wait.
        del self.env["CODEX_THREAD_ID"]
        self.assertTrue(self.cli("send", OTHER, "from a terminal").stdout.endswith(f"Next: session-dns wait {OTHER}\n"))
        self.assertNotIn("Next:", self.cli("send", OTHER, "huh?", "--kind", "question").stdout)
        # JSON stays as it was.
        self.assertNotIn("Next", json.dumps(self.result("send", OTHER, "plain")))
        self.env["CODEX_THREAD_ID"] = CALLER.split(":", 1)[1]
        spawned = self.cli("spawn", "room/child", "--prompt", "build it", "--no-notify").stdout.splitlines()
        self.assertEqual(spawned[-1], "Next: session-dns wait room/child, or carry on: it reports with session-dns "
                                      "report, which arrives as mail (session-dns check).")
        self.assertEqual(sum(line.startswith("Next:") for line in spawned), 1)

        sys.path.insert(0, str(WORKSPACE / "src"))
        from session_dns.cli import _wait_result
        member = {"group_name": "room", "alias": "worker", "harness": "codex", "native_id": "w", "state": "idle"}
        settled = {"timed_out": False, "settled": ["room/worker"], "pending": [], "members": [member]}
        self.assertTrue(_wait_result(settled).endswith("\nNext: session-dns read room/worker --last 3"))
        timed_out = {**settled, "timed_out": True, "settled": [], "pending": ["room/worker"]}
        self.assertTrue(_wait_result(timed_out).endswith(
            "\nNext: session-dns wait room/worker, or session-dns read room/worker --last 3"))
        blocked = {**settled, "members": [{**member, "state": "blocked"}]}
        self.assertNotIn("Next:", _wait_result(blocked))
        self.assertNotIn("Next:", _wait_result({**settled, "members": [{**member, "state": "mailbox"}]}))

    def test_a_report_nobody_receives_succeeds_and_says_how_to_send_it(self):
        # The help names the order report follows.
        help_text = " ".join(self.cli("report", "--help").stdout.split())
        self.assertIn("the sender of the newest open task, else of the newest unanswered question, else the parent",
                      help_text)
        self.create_room_and_join()
        lines = self.cli("report", "--done", "built it").stdout.splitlines()
        self.assertTrue(lines[-2].endswith(" | recorded, nobody notified"), lines)
        self.assertTrue(lines[-1].startswith("Nobody was notified: "), lines)
        self.assertIn("session-dns report --done '<summary>' --to REF", lines[-1])
        self.assertEqual(self.result("report", "--failed", "no luck")["dispatch"]["delivery_status"], "recorded")
        self.assertEqual(self.result("report", "--done", "x", "--to", "parent", expected=1)["error"]["code"],
                         "no_parent")

    def test_a_letter_to_a_room_lists_each_member(self):
        self.create_room_and_join()
        self.result("join", "room/worker", OTHER, "--role", "Reviewer")
        self.result("join", "room/ui", "app:hud")
        lines = self.cli("send", "@room", "pull main").stdout.splitlines()
        self.assertEqual([line.split(" | ")[0] for line in lines[:-1]], ["room/ui", "room/worker"])
        self.assertTrue(all("kind=note" in line for line in lines[:-1]), lines)
        self.assertEqual(lines[-1], "2 of 2 sent to @room as note.")
        task = self.result("send", "@room:reviewer", "review it", "--kind", "task")
        self.assertEqual(([e["to"] for e in task["results"]], task["kind"]), (["room/worker"], "task"))
        self.assertEqual(self.result("send", "@room:nobody", "x", expected=1)["error"]["code"], "no_recipients")

    def test_check_lists_headers_and_opens_one_message(self):
        self.create_room_and_join()
        self.result("join", "room/ui", "app:hud")
        sent = self.result("send", "ui", "first line\nsecond line")
        lines = self.cli("check", "--brief", "--self", "app:hud").stdout.splitlines()
        self.assertTrue(lines[0].startswith("1 unread message(s) for room/ui, oldest first; none marked read."))
        self.assertRegex(lines[1], rf"^{sent['dispatch_id']} \| task \| from room/lead \| \d+s ago \| 22 chars \| "
                                   r"first line$")
        opened = self.cli("check", "--id", sent["dispatch_id"], "--self", "app:hud").stdout
        self.assertIn("first line\nsecond line", opened)
        self.assertTrue(opened.endswith("0 unread message(s) left.\n"), opened)

    def test_an_application_sends_and_reads_its_mailbox(self):
        self.create_room_and_join()
        self.result("join", "room/worker", OTHER)
        self.result("join", "room/ui", "app:hud", "--role", "front-end")
        sent = self.cli("send", "ui", "first line\nsecond line").stdout
        self.assertIn("stored in the application's mailbox", sent)
        self.assertTrue(sent.endswith("Next: an answer arrives as mail (session-dns check).\n"), sent)
        self.cli("send", "worker", "x" * 300, "--self", "app:hud", "--kind", "note")
        mail = self.result("inbox", "--self", "app:hud")
        first, = mail["messages"]
        self.assertEqual((mail["unread"], first["from_native"], first["from_ref"], first["to_ref"], first["body"]),
                         (1, CALLER, "room/lead", "room/ui", "first line\nsecond line"))
        self.assertEqual(self.result("inbox", "--self", "app:hud", "--since", first["id"])["messages"], [])
        self.assertEqual(self.result("check", "--self", "app:hud")["messages"][0]["id"], first["id"])
        self.assertEqual(self.result("inbox", "--self", "app:hud")["unread"], 0)
        # Sent mail is listed a line each; --full and --json keep the whole body.
        lines = self.cli("inbox", "--sent").stdout.splitlines()
        self.assertEqual(lines[1], "first line …")
        self.assertEqual(lines[-1], "Whole bodies: session-dns inbox --sent --full, or --json.")
        preview = self.cli("inbox", "--sent", "--self", "app:hud").stdout.splitlines()[1]
        self.assertEqual(preview, "x" * 99 + "…")
        self.assertIn("x" * 300, self.cli("inbox", "--sent", "--self", "app:hud", "--full").stdout)
        self.assertIn("second line", self.cli("inbox", "--sent", "--full").stdout)
        # The application is no session.
        refused = self.cli("nudge", "ui", expected=1).stderr
        self.assertIn("application mailbox", refused)
        self.assertIn("unsupported_spawn: app is an application mailbox, not a harness",
                      self.cli("spawn", "room/new", "--harness", "app", expected=1).stderr)
        # A room named without @ is pointed at.
        self.assertIn("@room names the whole room", self.cli("tree", "room", expected=1).stderr)

    def test_common_options_and_readonly_suggest(self):
        suggestion = self.result("suggest", "room")
        self.assertEqual(suggestion["sessions"][0]["title"], "Unassigned peer")
        self.assertTrue(suggestion["discovery_complete"])
        self.assertEqual(suggestion["warnings"], [])
        self.assertEqual(self.result("group", "list")["groups"], [])
        self.assertEqual(self.result("dispatches")["dispatches"], [])
        self.assertEqual(self.result("check-scope", "--path", self.scope)["verdict"], "unregistered_self")
        self.assertIn("[unregistered]", self.cli("resolve", OTHER).stdout)
        self.assertFalse(self.registry.parent.exists())
        alternate_db = self.root / "alternate" / "registry.sqlite3"
        record = self.cli("--json", "group", "--host", "alternate", "create", "room",
                          "--scope", self.scope, "--db", alternate_db)
        self.assertEqual(json.loads(record.stdout)["host"], "alternate")
        self.assertTrue(alternate_db.exists())
        self.assertFalse(self.registry.exists())

        self.env["DSH_SESSION_ID"] = "session-ambiguous"
        ambiguous = self.result("join", "room/lead", "--db", alternate_db, "--host", "alternate", expected=1)
        self.assertEqual(ambiguous["error"]["code"], "ambiguous_self")
        joined = self.result("join", "room/lead", "--db", alternate_db, "--host", "alternate", "--self", CALLER)
        self.assertEqual(joined["host"], "alternate")

    def test_suggest_dependency_warnings_and_empty_results(self):
        self.env["SESSION_DNS_SESSION_VIEW"] = str(self.root / "absent")
        result = self.result("suggest", "room")
        self.assertFalse(result["discovery_complete"])
        self.assertEqual(result["sessions"], [])
        warning, = result["warnings"]
        self.assertEqual(set(warning), {"source", "stage", "code", "message"})
        self.assertEqual((warning["source"], warning["stage"], warning["code"]),
                         ("session-view", "query", "session_view_unavailable"))
        report = self.cli("suggest", "room").stdout
        self.assertIn("incomplete session discovery", report)
        self.assertNotIn("No matching", report)
        self.assertFalse(self.registry.parent.exists())

        self.create_room_and_join()
        for source, code in [
            ('print("bad output")', "session_view_invalid_output"),
            ('import sys\nprint(\'{"error":"OTHER","message":"private token"}\', file=sys.stderr)\nsys.exit(1)',
             "session_view_failed"),
            ('import time\ntime.sleep(30)', "session_view_timeout"),
        ]:
            with self.subTest(code=code):
                self.env["SESSION_DNS_SESSION_VIEW"] = self.executable("bad-view", source)
                result = self.result("suggest", "room", "--timeout", "0.3" if code == "session_view_timeout" else "5")
                self.assertEqual([g["name"] for g in result["groups"]], ["room"])
                self.assertEqual(result["warnings"][0]["code"], code)
                self.assertNotIn("private token", json.dumps(result))
        self.env["SESSION_DNS_SESSION_VIEW"] = self.executable("empty-view", 'print(\'{"candidates":[]}\')')
        empty_db = self.root / "empty"
        self.assertIn("No matching", self.cli("suggest", "room", "--db", empty_db).stdout)

    def test_suggest_subagents_follow_discovery_and_exact_lookup(self):
        self.env["SESSION_DNS_TEST_SUBAGENT"] = "modern"
        target = "dsh:40000000-0000-0000-0000-000000000000"
        self.assertEqual(self.result("suggest", "room")["sessions"], [])

        explicit = self.result("suggest", "room", "--cwd", self.scope, "--include-subagents")
        exact = self.result("suggest", target)
        derived = self.result("suggest", "--cwd", self.scope, "--include-subagents")
        for result in (explicit, exact, derived):
            self.assertTrue(result["discovery_complete"])
            candidate, = result["sessions"]
            self.assertIs(candidate["is_subagent"], True)
            self.assertEqual(candidate["parent_session"], "dsh:session-parent")
        self.assertIn("[subagent] | Unassigned peer", self.cli("suggest", target).stdout)
        self.create_room_and_join()
        joined = self.result("join", "room/helper", target)
        member, = self.result("status", target)["members"]
        self.assertEqual(member["native_id"], joined["native_id"])
        self.assertIn("Fixture transcript", self.cli("read", target).stdout)

        plain, combined, by_id, by_dir, by_name, *_ = self.read_log("view-calls.jsonl")
        self.assertNotIn("--include-subagents", plain)
        self.assertEqual(combined[:5], ["find", "room", "--include-subagents", "--cwd", str(self.scope)])
        self.assertNotIn("--include-subagents", by_id)
        self.assertEqual(by_dir[:4], ["find", "--include-subagents", "--cwd", str(self.scope)])
        self.assertEqual(by_name[:3], ["find", self.scope.name, "--include-subagents"])
        for call in self.read_log("view-calls.jsonl"):
            if call[0] != "find":
                self.assertNotIn("--include-subagents", call)

    def test_suggest_legacy_subagent_option_returns_partial_discovery(self):
        self.env["SESSION_DNS_TEST_SUBAGENT"] = "legacy"
        result = self.result("suggest", "room", "--cwd", self.scope, "--include-subagents")

        candidate, = result["sessions"]
        self.assertEqual(candidate["title"], "Unassigned peer")
        self.assertNotIn("is_subagent", candidate)
        self.assertFalse(result["discovery_complete"])
        warning, = result["warnings"]
        self.assertEqual((warning["stage"], warning["code"]), ("query_cwd", "include_subagents_unsupported"))
        flagged, fallback = self.read_log("view-calls.jsonl")
        self.assertEqual([arg for arg in flagged if arg != "--include-subagents"], fallback)
        self.assertIn("--cwd", fallback)

    def test_suggest_bad_inputs_and_registry_failure_are_errors(self):
        for value in ("0", "-1", "inf", "nan", "bad", "1e8"):
            with self.subTest(value=value):
                self.assertEqual(self.result("suggest", "--timeout", value, expected=2)["error"]["code"], "usage_error")
        for query in ("", "   "):
            self.assertIn("error", self.result("suggest", query, expected=1))
        self.assertIn("error", self.result("suggest", "--cwd", "", expected=1))
        self.assertEqual(self.result("suggest", "--cwd", "/bad" + chr(0xdcff), expected=1)["error"]["code"],
                         "invalid_path")
        self.env["SESSION_DNS_SESSION_VIEW"] = str(self.root / "absent")
        for query in ("codex:", "dsh:session-", "conversation://?empty", "codex://threads/"):
            self.assertEqual(self.result("suggest", query, expected=1)["error"]["code"], "invalid_argument")
        self.registry.parent.mkdir()
        self.registry.write_text("not a registry")
        self.assertEqual(self.result("suggest", expected=1)["error"]["code"], "registry_error")

    def test_suggest_invalid_candidate_cwd_only_discards_its_page(self):
        self.create_room_and_join()
        loop = self.scope / "loop"
        loop.symlink_to(loop)
        script = '''
import json, os, sys
from pathlib import Path
scope = Path(os.environ["SESSION_DNS_TEST_ROOT"]) / "repo"
stage = "cwd" if "--cwd" in sys.argv else "query"
case = os.environ["SESSION_DNS_TEST_BAD_CWD"]
cwd = str(scope)
if case == "loop" and stage == "cwd":
    cwd = str(scope / "loop")
if case == "surrogate" and stage == "query":
    cwd = "/" + chr(0xdcff)
print(json.dumps({"candidates": [{"harness":"codex", "session":stage, "cwd":cwd, "path":"/p"}]}))
'''
        self.env["SESSION_DNS_SESSION_VIEW"] = self.executable("invalid-cwd-view", script)
        for case, bad, good in [("loop", "cwd", "query"), ("surrogate", "query", "cwd")]:
            self.env["SESSION_DNS_TEST_BAD_CWD"] = case
            with self.subTest(case=case):
                result = self.result("suggest", "--cwd", self.scope)
                self.assertFalse(result["discovery_complete"])
                self.assertEqual([g["name"] for g in result["groups"]], ["room"])
                self.assertEqual([s["session"] for s in result["sessions"]], [good])
                self.assertEqual(result["sessions"][0]["matched_groups"], ["room"])
                self.assertEqual([(w["stage"], w["code"]) for w in result["warnings"]],
                                 [(bad, "session_view_invalid_output")])
        self.assertEqual(self.result("suggest", "--cwd", loop, expected=1)["error"]["code"], "invalid_path")

    def test_registry_scope_and_transcript_cards(self):
        member = self.create_room_and_join()
        self.assertEqual(member["native_id"], CALLER.split(":", 1)[1])
        self.result("group", "create", "other", "--scope", self.other_scope)
        self.result("group", "update", "other", "--description", "Other repository")
        self.result("join", "other/peer", OTHER, "--role", "Reviewer")
        self.result("join", "room/qa", "dsh:40000000-0000-0000-0000-000000000000", "--note", "Ready")
        self.assertIn("room/lead", self.cli("resolve", "lead").stdout)
        self.assertIn("Prepare next milestone", self.cli("checkin", "Ready", "--handoff",
                                                          "Prepare next milestone").stdout)
        card = self.cli("whoami").stdout
        self.assertIn("room/lead", card)
        self.assertIn("qa | dsh", card)
        self.assertIn(f"other -> {self.other_scope}", card)
        self.assertIn("Prepare next milestone", self.cli("status", "--live").stdout)

        result = self.result("check-scope", "--path", self.scope / "a", self.scope / "b")
        self.assertEqual(result["verdict"], "match")
        wrong_room = self.cli("check-scope", "--path", self.other_scope / "index").stdout
        self.assertIn("outside_scope_known_group", wrong_room)
        self.assertIn("other [other group]", wrong_room)
        self.assertIn("peer | codex | Reviewer", wrong_room)

        read_out = self.cli("read", "lead", "--last", "2").stdout
        self.assertIn("Fixture transcript\nSecond line", read_out)
        self.assertIn("assistant 2026-11-24T05:19:32Z", read_out)
        self.assertIn("Fixture search match", self.cli("search", "@room", "Fixture").stdout)
        calls = self.read_log("view-calls.jsonl")
        read = next(call for call in calls if call[:2] == ["read", CALLER] and
                    call[call.index("--last") + 1] == "2")
        self.assertEqual(read[read.index("--scope") + 1], CALLER)
        self.assertEqual(sum(call[0] == "search" for call in calls), 2)

        self.assertIn("room/qa | retired", self.cli("leave", "qa").stdout)
        self.result("group", "archive", "other")
        self.assertEqual([g["name"] for g in self.result("group", "list")["groups"]], ["room"])
        self.assertIn("other [archived]", self.cli("group", "list", "--archived").stdout)

    def next_page(self, text):
        """The Next: line of a text page, run as printed (without its leading session-dns)."""
        line, = [line for line in text.splitlines() if line.startswith("Next: ")]
        words = shlex.split(line[len("Next: "):])
        self.assertEqual(words[:2], ["session-dns", "read"])
        return words[1:]

    def test_reading_a_claude_code_session_by_outline_range_and_pages(self):
        session = "60000000-0000-4000-8000-000000000006"
        texts = [f"request {n}: " + "alpha beta\ngamma " * 40 if n == 0 else f"turn {n} " + "x" * 300
                 for n in range(6)]
        write_dialogue(self.root / ".claude/projects", session, texts)
        self.create_room_and_join()
        self.result("join", "room/claude", f"claude:{session}")

        # The outline: index, time, role, length and a one-line preview, then the end.
        text = self.cli("read", "claude", "--outline").stdout
        lines = text.split("\n\n")[1].splitlines()
        self.assertEqual(len(lines), 6)
        self.assertTrue(lines[0].startswith("   0  2026-11-24T05:00:00Z  user "))
        self.assertIn(f"{len(texts[0])} chars  request 0: alpha beta gamma alpha", lines[0])
        self.assertTrue(lines[0].endswith("…") and len(lines[0].split("chars  ", 1)[1]) == 100)
        self.assertIn("assistant", lines[1])
        self.assertTrue(text.rstrip().endswith("End of history: nothing follows."))
        outline = self.result("read", "claude", "--outline")
        self.assertEqual([row["index"] for row in outline["outline"]], list(range(6)))
        self.assertEqual(outline["outline"][1], {"index": 1, "timestamp": "2026-11-24T05:01:00.000Z",
                                                 "role": "assistant", "kind": "message", "chars": 307,
                                                 "preview": texts[1][:99] + "…"})
        # A small page of the outline continues with --outline --from, pinned to the transcript.
        small = self.cli("read", "claude", "--outline", "--budget-chars", "256").stdout
        follow = self.next_page(small)
        self.assertEqual(follow[1:5], ["claude", "--outline", "--from", "1"])
        self.assertIn("   1  2026-11-24T05:01:00Z", self.cli(*follow).stdout)

        # The first message, a range from an outline index, and the end of a selection.
        first = self.result("read", "claude", "--first", "1")
        self.assertEqual([m["text"] for m in first["messages"]], texts[:1])
        self.assertEqual((first["end"], first["more_from"], first["truncated"]), ("selection", 1, False))
        self.assertNotIn("next_command", first)
        self.assertIn("End of the requested messages. Later ones: session-dns read claude --from 1",
                      self.cli("read", "claude", "--first", "1").stdout)
        ranged = self.result("read", "claude", "--from", "2", "--count", "2")
        self.assertEqual([m["text"] for m in ranged["messages"]], texts[2:4])
        self.assertEqual(self.result("read", "claude", "--from", "4")["end"], "history")
        self.assertEqual(self.result("read", "claude", "--from", "9", expected=1)["error"]["code"], "invalid_index")

        # Pages: each Next: line reproduces the following page; --pages K returns K of them at once.
        pages, args = [], ["read", "claude", "--from", "1", "--count", "3", "--budget-chars", "256"]
        while True:
            page = self.result(*args)
            pages.append(page["messages"])
            if not page["truncated"]:
                self.assertEqual(page["end"], "selection")
                break
            args = shlex.split(page["next_command"])[1:]
            self.assertEqual(args[:2], ["read", "claude"])
        self.assertEqual(len(pages), 4)
        joined = "".join(m["text"] for page in pages for m in page)
        self.assertEqual(joined, "".join(texts[1:4]))
        several = self.result("read", "claude", "--from", "1", "--count", "3", "--budget-chars", "256",
                              "--pages", "3")
        self.assertEqual([page["messages"] for page in several["pages"]], pages[:3])
        # The Next: line of several pages is the Next: line of the last of them.
        third = self.result("read", "claude", "--from", "1", "--count", "3", "--budget-chars", "256", "--pages", "2")
        self.assertEqual(self.result(*shlex.split(third["next_command"])[1:])["next_command"],
                         several["next_command"])
        text = self.cli("read", "claude", "--from", "1", "--count", "3", "--budget-chars", "256", "--pages", "3").stdout
        self.assertEqual(text.count("--- page "), 3)
        last = self.cli(*self.next_page(text)).stdout
        self.assertIn("End of the requested messages. Later ones: session-dns read claude --from 4", last)
        # The default reads the last five messages, as before; its continuation is a Next: line too.
        recent = self.cli("read", "claude", "--budget-chars", "256").stdout
        self.assertIn("Next: session-dns read claude --from 1 --offset ", recent)
        following = self.result(*self.next_page(recent))["messages"][0]
        self.assertEqual(following["text"], texts[1][256:256 + len(following["text"])])

        # Option conflicts are usage errors that say what to use instead.
        for options, words in ((("--first", "1", "--last", "2"), "--first and --last choose different messages"),
                               (("--outline", "--last", "2"), "--outline lists every message"),
                               (("--count", "2"), "--count goes with --from"),
                               (("--cursor", "sv_x", "--from", "1"), "--cursor continues a page by itself"),
                               (("--pages", "21"), "--pages must be between 1 and 20"),
                               (("--compactions", "--last", "2"), "--outline lists every message")):
            with self.subTest(options=options):
                error = self.result("read", "claude", *options, expected=2)["error"]
                self.assertEqual(error["code"], "usage_error")
                self.assertIn(words, error["message"])
        self.assertIn("No rows to list", self.cli("read", "claude", "--compactions").stdout)
        refused = self.result("read", "claude", "--cursor", "sv_text_1_0", expected=1)["error"]
        self.assertIn("A Claude Code page continues with --from", refused["message"])

    def test_reading_a_session_view_session_by_outline_range_and_pages(self):
        long = "codex:70000000-0000-0000-0000-000000000007"
        outline = self.result("read", long, "--outline")
        self.assertEqual([(row["index"], row["kind"]) for row in outline["outline"]][2:5],
                         [(2, "message"), (3, "compaction"), (4, "message")])
        self.assertTrue(outline["outline"][4]["preview"].startswith("message 4 word word"))
        self.assertEqual(outline["outline"][4]["chars"], len("message 4 " + "word " * 60))
        text = self.cli("read", long, "--outline").stdout
        self.assertIn("   3  2026-11-24T05:22:32Z  [compaction]", text)
        self.assertTrue(text.rstrip().endswith("End of history: nothing follows."))

        # --from takes the outline index: after the compaction, the text index differs.
        ranged = self.result("read", long, "--from", "4", "--count", "2")
        self.assertEqual([m["text"][:9] for m in ranged["messages"]], ["message 4", "message 5"])
        self.assertEqual(ranged["end"], "selection")
        calls = self.read_log("view-calls.jsonl")[-2:]
        self.assertEqual([call[call.index("--view") + 1] if "--view" in call else None for call in calls],
                         ["outline", None])
        self.assertEqual(calls[1][calls[1].index("--line") + 1], "14")
        self.assertIn("Later ones are listed by session-dns read " + long + " --outline",
                      self.cli("read", long, "--from", "4", "--count", "2").stdout)
        self.assertEqual(self.result("read", long, "--from", "8", expected=1)["error"]["code"], "invalid_index")

        # One continuation scheme: a session-dns command with the cursor, which reproduces the next page.
        first = self.result("read", long, "--first", "3", "--budget-chars", "256")
        self.assertEqual(shlex.split(first["next_command"])[:4], ["session-dns", "read", long, "--cursor"])
        self.assertNotIn("/abs/session-view", json.dumps(first["next_command"]))
        args, texts = shlex.split(first["next_command"])[1:], [first["messages"]]
        self.assertIn("--count", args)
        while True:
            page = self.result(*args)
            texts.append(page["messages"])
            if not page["truncated"]:
                break
            args = shlex.split(page["next_command"])[1:]
        self.assertEqual(page["end"], "selection")
        joined = "".join(m["text"] for page in texts for m in page)
        self.assertEqual(joined, "".join(f"message {i} " + "word " * 60 for i in (0, 1, 2)))
        several = self.result("read", long, "--first", "3", "--budget-chars", "256", "--pages", "20")
        self.assertEqual([page["messages"] for page in several["pages"]], texts)
        self.assertEqual((several["truncated"], several["end"]), (False, "selection"))
        # The last page of the history says so; JSON keeps session-view's keys and gains the session-dns form.
        recent = self.result("read", long, "--last", "1")
        self.assertEqual((recent["end"], recent["truncated"], recent["view"]), ("history", False, "text"))
        self.assertEqual(recent["ref"], long)
        self.assertEqual(self.result("read", long, "--offset", "10", expected=1)["error"]["code"],
                         "invalid_argument")
        # Only the Claude Code reader lists compactions alone; session-view marks them in the outline.
        refused = self.result("read", long, "--compactions", expected=1)["error"]
        self.assertIn("--outline marks each compaction", refused["message"])

    def test_claude_code_room_member_history_and_paging(self):
        session = "50000000-0000-4000-8000-000000000005"
        target = f"claude:{session}"
        write_fixture(self.root / ".claude/projects", session)
        self.create_room_and_join()
        # A Claude Code shell identifies its own session. Two identities stay ambiguous.
        self.env["CLAUDE_CODE_SESSION_ID"] = session.upper()
        self.assertEqual(self.result("whoami", expected=1)["error"]["code"], "ambiguous_self")
        del self.env["CODEX_THREAD_ID"]
        joined = self.result("join", "room/claude", "self", "--role", "Reviewer")
        self.assertEqual((joined["harness"], joined["native_id"]), ("claude", session))
        self.assertEqual(self.result("whoami")["self"]["alias"], "claude")
        self.assertEqual(self.result("join", "room/bad", "claude:abc", expected=1)["error"]["code"], "invalid_target")
        self.result("checkin", "Offline fixture finished", "--handoff", "Use the read result")

        room = self.result("read", "claude")
        self.assertEqual([m["role"] for m in room["messages"]], ["user", "assistant", "assistant"])
        self.assertNotIn("canary", json.dumps(room))
        text = self.cli("read", target, "--last", "1").stdout
        self.assertEqual(text.split("\n\n")[0], target)
        self.assertIn("final visible", text)
        found = self.result("search", "@room", "FINAL")["results"]
        match = next(item["result"] for item in found if item["target"] == target)
        self.assertEqual([m["text"] for m in match["matches"]], ["final visible"])
        # Peers are still read through session-view, under a scope it accepts.
        scopes = {call[call.index("--scope") + 1] for call in self.read_log("view-calls.jsonl") if "--scope" in call}
        self.assertEqual(scopes, {f"manual:dns-claude-{session}"})
        self.assertFalse(any(target in call for call in self.read_log("view-calls.jsonl")))

        first = self.result("search", "claude", "approved", "--budget-chars", "256")["results"][0]["result"]
        self.assertTrue(first["truncated"])
        command = shlex.split(first["next_command"])
        self.assertEqual(command[:2], ["session-dns", "search"])
        rest = self.result(*command[1:])["results"][0]["result"]
        self.assertFalse(rest["truncated"])
        self.assertEqual(rest["matches"][0]["char_offset"], 256)
        self.assertIn(first["next_command"], self.cli("search", "claude", "approved", "--budget-chars", "256").stdout)
        # A query that looks like an option follows "--", so --json has to precede it.
        dashed = json.loads(self.cli("search", "--json", "--budget-chars", "256", "--", "claude", "-a").stdout)
        command = shlex.split(dashed["results"][0]["result"]["next_command"])
        rest = json.loads(self.cli(command[1], "--json", *command[2:]).stdout)["results"][0]["result"]
        self.assertEqual((rest["truncated"], rest["matches"][0]["char_offset"]), (False, 256))
        page = self.result("read", "claude", "--last", "2", "--budget-chars", "256")
        self.assertEqual(self.result(*shlex.split(page["next_command"])[1:])["messages"][0]["char_offset"], 256)
        stale = self.result("read", "claude", "--offset", "256", "--snapshot", "0" * 64, expected=1)
        self.assertEqual(stale["error"]["code"], "snapshot_changed")
        self.assertEqual(self.result("read", "lead", "--offset", "256", expected=1)["error"]["code"], "invalid_argument")
        for options in (("--budget-chars", "255"), ("--offset", "-1")):
            self.assertEqual(self.result("read", "claude", *options, expected=2)["error"]["code"], "usage_error")

        card = self.result("status", "claude", "--live")["members"][0]
        self.assertEqual((card["snippet"], card["probe"]["state"], card["status_note"]),
                         ("final visible", "unknown", "Offline fixture finished"))
        with sqlite3.connect(self.registry) as db:
            cached = db.execute("SELECT data FROM metadata_cache").fetchall()
        self.assertNotIn("final visible", json.dumps(cached))
        # The configuration directory is read on every call.
        self.env["CLAUDE_CONFIG_DIR"] = str(self.root / "empty-home")
        self.assertEqual(self.result("read", "claude", expected=1)["error"]["code"], "session_not_found")
        del self.env["CLAUDE_CONFIG_DIR"]

        for code, args in (("unsupported_send", ("send", "claude", "--task", "fixture")),
                           ("unsupported_wait", ("wait", "claude")),
                           # Claude Code sessions can be created; this fixture has no claude to run.
                           ("bridge_unavailable", ("spawn", "room/new", "--harness", "claude", "--cwd", self.scope))):
            self.assertEqual(self.result(*args, expected=1)["error"]["code"], code)
        self.assertIn("room/claude | retired", self.cli("leave").stdout)

    def test_default_codex_socket_is_left_for_the_bridge_to_select(self):
        self.create_room_and_join()
        self.result("join", "room/peer", OTHER)
        self.result("send", "peer", "--task", "explicit socket")
        # Without an explicit socket the bridge selects the default one and may start the managed daemon.
        del self.env["SESSION_DNS_CODEX_SOCKET"]
        self.result("send", "peer", "--task", "managed socket")
        explicit, managed = (call["argv"] for call in self.read_log("bridge-calls.jsonl"))
        self.assertEqual(explicit[explicit.index("--socket") + 1], str(self.root / "absent.sock"))
        self.assertNotIn("--socket", managed)

    @unittest.skipIf(os.name == "nt", "Windows hands no lock to a child process (no pass_fds): there the bridge "
                     "ends with its caller (test_a_killed_sender_takes_its_bridge_with_it)")
    def test_bridge_pins_route_after_caller_process_dies(self):
        # Membership changes would wait for the delivery the helper still holds; here they fail at once.
        self.env["SESSION_DNS_ROUTING_WAIT"] = "0"
        self.create_room_and_join()
        self.result("join", "room/helper", OTHER)
        self.result("group", "create", "next", "--scope", self.other_scope)
        self.env["SESSION_DNS_CODEX_BRIDGE"] = self.executable("orphan-bridge", """
import os, time
from pathlib import Path
root = Path(os.environ["SESSION_DNS_TEST_ROOT"])
(root / "ready").touch()
deadline = time.monotonic() + 120
while time.monotonic() < deadline and not (root / "finish").exists():
    time.sleep(0.01)
(root / "finished").touch()
""")
        def await_file(name):
            deadline = time.monotonic() + PATIENCE
            while not (self.root / name).exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue((self.root / name).exists(), name)

        process = subprocess.Popen(
            [sys.executable, str(WORKSPACE / "bin/session-dns"), "send", "helper", "fixture",
             "--idempotency-key", "interrupted"], cwd=self.scope, env=self.env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            await_file("ready")
            process.kill()
            process.wait(timeout=PATIENCE)
            refusal = self.result("join", "next/helper", OTHER, "--move", expected=1)
            self.assertEqual(refusal["error"]["code"], "routing_busy")
            replay = self.result("send", "helper", "fixture", "--idempotency-key", "interrupted", expected=1)
            self.assertEqual(replay["error"]["details"]["dispatch"]["delivery_status"], "pending")
        finally:
            (self.root / "finish").touch()
            if process.poll() is None:
                process.kill()
                process.wait(timeout=PATIENCE)
            await_file("finished")
        # The helper writes its marker just before exiting and closing inherited descriptors.
        deadline = time.monotonic() + PATIENCE
        while True:
            result = subprocess.run([sys.executable, str(WORKSPACE / "bin/session-dns"), "join",
                                     "next/helper", OTHER, "--move", "--json"], cwd=self.scope, env=self.env,
                                    capture_output=True, timeout=PATIENCE)
            if result.returncode == 0 or time.monotonic() > deadline:
                break
            self.assertEqual(json.loads(result.stdout)["error"]["code"], "routing_busy")
            time.sleep(0.05)
        self.assertEqual(result.returncode, 0)

    @unittest.skipUnless(os.name == "nt", "the Windows side of test_bridge_pins_route_after_caller_process_dies")
    def test_a_killed_sender_takes_its_bridge_with_it(self):
        self.env["SESSION_DNS_ROUTING_WAIT"] = "0"
        self.create_room_and_join()
        self.result("join", "room/helper", OTHER)
        self.result("group", "create", "next", "--scope", self.other_scope)
        self.env["SESSION_DNS_CODEX_BRIDGE"] = self.executable("orphan-bridge", """
import os, time
from pathlib import Path
root = Path(os.environ["SESSION_DNS_TEST_ROOT"])
(root / "ready").touch()
deadline = time.monotonic() + 120
while time.monotonic() < deadline and not (root / "finish").exists():
    time.sleep(0.01)
(root / "finished").touch()
""")
        process = subprocess.Popen(
            [sys.executable, str(WORKSPACE / "bin/session-dns"), "send", "helper", "fixture",
             "--idempotency-key", "interrupted"], cwd=self.scope, env=self.env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + PATIENCE
            while not (self.root / "ready").exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue((self.root / "ready").exists(), "the bridge never started")
            process.kill()
            process.wait(timeout=PATIENCE)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=PATIENCE)
        # The bridge ended with its sender, in the sender's job: told to finish now, it never does.
        (self.root / "finish").touch()
        time.sleep(1)
        self.assertFalse((self.root / "finished").exists(), "the bridge outlived its sender")
        # The ledger keeps what the sender committed before the call: pending, unconfirmed.
        replay = self.result("send", "helper", "fixture", "--idempotency-key", "interrupted", expected=1)
        self.assertEqual(replay["error"]["details"]["dispatch"]["delivery_status"], "pending")
        # And the route is free once Windows has let go of the sender's lock.
        deadline = time.monotonic() + PATIENCE
        while True:
            result = subprocess.run([sys.executable, str(WORKSPACE / "bin/session-dns"), "join",
                                     "next/helper", OTHER, "--move", "--json"], cwd=self.scope, env=self.env,
                                    capture_output=True, timeout=PATIENCE)
            if result.returncode == 0 or time.monotonic() > deadline:
                break
            time.sleep(0.05)
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_fake_spawn_task_and_guarded_delivery(self):
        self.create_room_and_join()
        task = self.root / "task file.txt"
        task.write_bytes(b"Initial fixture task\nSecond line\n")
        # No supervisor: its settled mail would be one more bridge call in the counts below.
        spawned = self.result("spawn", "room/worker", "--role", "实现与审阅", "--task-file", task, "--no-notify")
        self.assertEqual(spawned["member"]["native_id"], SPAWNED)
        self.assertEqual(spawned["dispatch"]["delivery_status"], "queued")
        bridge = self.read_log("bridge-calls.jsonl")
        self.assertEqual([call["argv"][0] for call in bridge], ["new", "send"])
        self.assertEqual(bridge[0]["argv"][3:5], ["--name", "room/worker · 实现与审阅"])
        # The first task is mail like any other: the header line with its ID, then the room, then the task.
        first = spawned["dispatch"]["dispatch_id"]
        self.assertTrue(bridge[1]["text"].startswith(
            f"[session-dns] task {first} from room/lead. Answer: session-dns reply {first} '<text>'. "
            "When finished: session-dns report --done '<summary>'.\n\nRoom room/worker."), bridge[1]["text"])
        self.assertTrue(bridge[1]["text"].endswith("run session-dns check.\n\nInitial fixture task\nSecond line\n"))
        self.assertEqual(spawned["dispatch"]["body"], "Initial fixture task\nSecond line\n")

        receipt = self.result("send", "worker", "-", "--idempotency-key", "fixture-key",
                              stdin="Via stdin\nSecond line\n")
        self.assertEqual(receipt["delivery_status"], "queued")
        original_count = len(self.read_log("bridge-calls.jsonl"))
        duplicate = self.result("send", "worker", "Via stdin\nSecond line\n", "--idempotency-key", "fixture-key")
        self.assertEqual(duplicate["dispatch_id"], receipt["dispatch_id"])
        self.assertTrue(duplicate["deduplicated"])
        self.assertEqual(len(self.read_log("bridge-calls.jsonl")), original_count)

        self.result("group", "create", "other", "--scope", self.other_scope)
        self.result("join", "other/peer", OTHER)
        refusal = self.result("send", "other/peer", "Cross-room fixture", expected=1)
        self.assertIn("cross_group", refusal["error"]["code"])
        self.assertEqual(len(self.read_log("bridge-calls.jsonl")), original_count)
        self.result("send", "other/peer", "--task-file", task, "--cross-group")
        final = self.read_log("bridge-calls.jsonl")
        # A task from a session says whom to answer.
        self.assertTrue(final[-1]["text"].startswith("[session-dns] task "))
        self.assertIn(". Answer: session-dns reply ", final[-1]["text"])
        self.assertTrue(final[-1]["text"].endswith("\n\n" + task.read_text(encoding="utf-8")))
        self.assertEqual(len(self.result("dispatches")["dispatches"]), 3)
        self.assertEqual(len(self.result("dispatches", "--limit", "1")["dispatches"]), 1)

    def test_spawn_custom_name_overrides_role_title(self):
        self.create_room_and_join()
        spawned = self.result("spawn", "room/worker", "--role", "Reviewer", "--name", "自定 标题")
        self.assertEqual(spawned["member"]["role"], "Reviewer")
        calls = self.read_log("bridge-calls.jsonl")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["argv"][3:5], ["--name", "自定 标题"])

    def test_spawn_worktree_and_charter_in_text(self):
        repository(self.scope)
        self.create_room_and_join()
        place = self.root / "repo.worktrees" / "room-worker"
        shown = self.cli("spawn", "room/worker", "--role", "worker", "--worktree", "--prompt", "Go", "--no-notify")
        self.assertIn(f"\nWorktree {place} | branch room/worker | created from HEAD\n", shown.stdout)
        self.assertIn("\nCharter worker (session-dns charter room/worker)\n", shown.stdout)
        new, send = self.read_log("bridge-calls.jsonl")
        self.assertEqual(new["argv"][1:3], ["--cwd", str(place)])
        self.assertIn("\nRe-read this any time with: session-dns charter\n\nGo", send["text"])
        self.assertIn("| charter worker", self.cli("whoami", "--self", f"codex:{SPAWNED}").stdout.splitlines()[0])
        self.assertTrue(self.cli("charter", "room/worker").stdout.startswith("You are a worker in this room."))
        listed = self.cli("charter", "--list").stdout.splitlines()
        self.assertEqual([line.split(" | ")[0] for line in listed], ["principal", "reviewer", "root", "secretary", "worker"])
        self.assertEqual(self.cli("charter", "room/lead").stdout, "room/lead has no charter.\n")
        self.cli("charter", "room/lead", "--list", expected=2)
        self.cli("spawn", "room/x", "--charter", "worker", "--charter-file", "f", expected=2)

    def test_cli_wait_and_spawn_send_wait_flags(self):
        self.create_room_and_join()
        self.assertEqual(self.result("spawn", "room/bad", "--wait", expected=2)["error"]["code"], "usage_error")
        self.assertEqual(self.result("wait", "room/lead", "--timeout", "0", expected=2)["error"]["code"], "usage_error")
        self.assertEqual(self.result("wait", "room/lead", "--interval", "-1", expected=2)["error"]["code"], "usage_error")
        self.assertEqual(self.result("wait", "room/lead", "--all", "--any", expected=2)["error"]["code"], "usage_error")

        fake_dsh = '''\
import json, os, sys
from pathlib import Path

root = Path(os.environ["SESSION_DNS_TEST_ROOT"])
action = sys.argv[1]
if action == "new":
    assert not any(arg.startswith("--title") for arg in sys.argv)
    print(json.dumps({"status": "created", "sessionId": "session-50000000-0000-0000-0000-000000000000"}))
elif action == "send":
    sid = sys.argv[2]
    _ = sys.stdin.read()
    print(json.dumps({"status": "queued", "sessionId": sid, "requestId": "req-1"}))
elif action == "status":
    sid = sys.argv[2]
    counter_path = root / "dsh-status-count"
    count = int(counter_path.read_text()) if counter_path.exists() else 0
    count += 1
    counter_path.write_text(str(count))
    mode = (root / "dsh-status-mode").read_text().strip() if (root / "dsh-status-mode").exists() else "finish"
    state = "live:running" if (mode == "busy" or count == 1) else "live:idle"
    print(json.dumps({"sessionId": sid, "state": state, "reason": f"tick {count}"}))
else:
    raise AssertionError(action)
'''
        self.env["SESSION_DNS_DSH_BRIDGE"] = self.executable("fake-dsh", fake_dsh)

        # spawn --harness dsh --wait succeeds once status transitions from live:running to live:idle.
        spawned = self.result(
            "spawn", "room/dsh-worker", "--harness", "dsh", "--prompt", "run check",
            "--wait", "--timeout", "5", "--interval", "0.02",
        )
        self.assertEqual(spawned["dispatch"]["delivery_status"], "queued")
        self.assertFalse(spawned["wait"]["timed_out"])
        self.assertEqual(spawned["wait"]["settled"], ["room/dsh-worker"])

        # Standalone wait @room skips caller self and formats human-readable output cleanly.
        (self.root / "dsh-status-count").unlink()
        wait_text = self.cli("wait", "@room", "--timeout", "5", "--interval", "0.02").stdout
        self.assertIn("wait: settled", wait_text)
        self.assertIn("room/dsh-worker", wait_text)

        # Timeout returns exit code 1 with timed_out=true.
        (self.root / "dsh-status-mode").write_text("busy", encoding="utf-8")
        timed = self.result("wait", "room/dsh-worker", "--timeout", "0.05", "--interval", "0.01", expected=1)
        self.assertTrue(timed["timed_out"])
        self.assertEqual(timed["pending"], ["room/dsh-worker"])

        (self.root / "dsh-status-mode").unlink()
        (self.root / "dsh-status-count").unlink()
        direct = self.result("send", "dsh:unregistered", "--task", "run direct",
                             "--idempotency-key", "direct", "--wait", "--timeout", "5", "--interval", "0.02")
        self.assertIsNone(direct["to_member_id"])
        self.assertEqual(direct["wait"]["settled"], ["dsh:session-unregistered"])
        target = self.result("wait", "dsh:session-unregistered", "--interval", "0.02")
        self.assertEqual(target["settled"], direct["wait"]["settled"])
        self.assertIsNone(self.result("status", "dsh:unregistered", "--live")["members"][0]["id"])
        self.assertEqual(self.result("read", "dsh:unregistered")["session"], "session-unregistered")

    def test_cli_send_codex_uri_task_file_and_task_are_equivalent(self):
        task_file = self.root / "task.txt"
        task_file.write_text("direct task", encoding="utf-8")
        uri = "codex://threads/30000000-0000-0000-0000-000000000000"
        first = self.result("send", uri, "--task-file", str(task_file), "--idempotency-key", "direct")
        self.assertEqual(first["target_native_id"], OTHER.removeprefix("codex:"))
        self.assertIsNone(first["to_member_id"])
        duplicate = self.result("send", OTHER, "--task", "direct task", "--idempotency-key", "direct")
        self.assertTrue(duplicate["deduplicated"])
        self.assertEqual(duplicate["dispatch_id"], first["dispatch_id"])
        self.assertEqual(len((self.root / "bridge-calls.jsonl").read_text().splitlines()), 1)
        self.assertEqual(self.result("send", uri, "text", "--task", "duplicate", expected=2)["error"]["code"],
                         "usage_error")

    @unittest.skipIf(os.name == "nt", "herdr does not run on Windows")
    def test_deferred_waker_reaches_a_busy_herdr_agent_after_the_cli_exits(self):
        session = "50000000-0000-4000-8000-000000000006"
        state = self.root / "herdr-state.json"

        def agents(status):
            state.write_text(json.dumps([{"pane_id": "w1:p2", "agent": "claude", "agent_status": status,
                                          "agent_session": {"kind": "id", "value": session}}]), encoding="utf-8")

        agents("working")
        self.env.update({"SESSION_DNS_HOSTS": "herdr", "HERDR_PANE_ID": "w1:p1", "HERDR_SESSION": "main",
                         "SESSION_DNS_HERDR": self.executable("fake-herdr", """\
import json, os, sys
from pathlib import Path
root = Path(os.environ["SESSION_DNS_TEST_ROOT"])
with open(root / "herdr-calls.jsonl", "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
argv = sys.argv[3:] if sys.argv[1:2] == ["--session"] else sys.argv[1:]
if argv[:2] == ["session", "list"]:
    print(json.dumps({"sessions": [{"name": "main", "running": True}]}))
elif argv[:2] == ["api", "snapshot"]:
    agents = json.loads((root / "herdr-state.json").read_text())
    print(json.dumps({"result": {"snapshot": {"agents": agents}}}))
else:
    print("{}")
""")})
        self.create_room_and_join()
        self.result("join", "room/claude", f"claude:{session}")
        receipt = self.result("send", "claude", "--task", "review the diff")
        log = Path(receipt["notice"]["waker"]["log"])
        self.addCleanup(self.stop_background, log)
        self.assertEqual((receipt["form"], receipt["delivery_status"], receipt["notice"]["deferred"]),
                         ("wake", "stored", True))
        self.assertEqual(log.parent, self.registry.parent / "watch")
        # A second busy send finds the waker running instead of starting another.
        again = self.result("send", "claude", "--task", "and the tests")
        self.assertEqual(again["notice"]["waker"]["status"], "running")
        self.assertIn("target busy, notice deferred", self.cli("send", "claude", "ok?", "--kind", "question").stdout)
        self.assertIn("quiet note, no notice", self.cli("send", "claude", "fyi", "--kind", "note").stdout)
        agents("idle")
        deadline = time.monotonic() + PATIENCE
        while time.monotonic() < deadline and '"finished"' not in log.read_text(encoding="utf-8"):
            time.sleep(0.1)
        self.assertIn('"status": "notified"', log.read_text(encoding="utf-8"))
        prompts = [argv for argv in self.read_log("herdr-calls.jsonl") if "prompt" in argv]
        self.assertEqual(len(prompts), 1)
        self.assertEqual(prompts[0][:6], ["--session", "main", "agent", "prompt", "w1:p2",
                                          "[session-dns] 4 new message(s) from room/lead. "
                                          "Run `session-dns check` to read and handle them."])
        self.assertEqual([(d["kind"], d["wake_count"]) for d in self.result("dispatches")["dispatches"]],
                         [("note", 0), ("question", 1), ("task", 1), ("task", 1)])

        # The caller's own pane was recorded and shows in the tree, with the history hint.
        text = self.cli("tree").stdout
        self.assertIn("room/lead | codex:10000000-0000-0000-0000-000000000000 | Coordinator | shown herdr w1:p1",
                      text)
        self.assertTrue(text.rstrip().endswith("History of a node: session-dns read <ref> --outline, then --first N or --from INDEX"))
        self.assertEqual(self.result("tree", "--watch", "0", expected=2)["error"]["code"], "usage_error")
        # A suite started as a background job runs with SIGINT ignored, and a child inherits that: give the
        # watcher the default disposition so the Ctrl-C below reaches it.
        watcher = subprocess.Popen([sys.executable, str(WORKSPACE / "bin/session-dns"), "tree", "--watch", "0.2"],
                                   cwd=self.scope, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   encoding="utf-8", preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
        self.addCleanup(watcher.kill)
        frames = [watcher.stdout.readline() for _ in range(40)]
        watcher.send_signal(signal.SIGINT)
        out, err = watcher.communicate(timeout=PATIENCE)
        self.assertEqual((watcher.returncode, err), (0, ""))
        output = "".join(frames) + out
        self.assertGreaterEqual(output.count("session-dns tree, every 0.2s"), 2)
        self.assertNotIn("\x1b[", output)
        self.assertIn("room/claude | claude:", output)

    def test_detached_supervisor_tells_the_sender_after_the_cli_exits(self):
        self.create_room_and_join()
        self.env["SESSION_DNS_DSH_BRIDGE"] = self.executable("idle-dsh", '''\
import json, sys
if sys.argv[1] == "send":
    sys.stdin.read()
    print(json.dumps({"status": "queued", "sessionId": sys.argv[2], "requestId": "req-1"}))
else:
    print(json.dumps({"sessionId": sys.argv[2], "state": "live:idle", "reason": "idle"}))
''')
        receipt = self.result("send", "dsh:worker", "--task", "work", "--notify")
        log = Path(receipt["watch"]["log"])
        self.assertEqual(log.parent, self.registry.parent / "watch")
        # The supervisor holds no routing lock while it waits.
        self.result("join", "room/helper", OTHER)
        deadline = time.monotonic() + PATIENCE
        while time.monotonic() < deadline and '"finished"' not in log.read_text(encoding="utf-8"):
            time.sleep(0.1)
        self.assertIn('"status": "settled"', log.read_text(encoding="utf-8"))
        notice = self.read_log("bridge-calls.jsonl")[-1]
        self.assertEqual(notice["argv"][:2], ["send", CALLER.split(":", 1)[1]])
        self.assertEqual(notice["text"], "[session-dns] 1 new message(s) from dsh:session-worker. "
                                         "Run `session-dns check` to read and handle them.")
        text = self.cli("check", "--peek").stdout
        self.assertIn("[settled] from dsh:session-worker", text)
        self.assertIn(f"stopped (idle) after message {receipt['dispatch_id']}", text)
        self.assertTrue(text.rstrip().endswith("session-dns reply writes to the same registry; it does not leave "
                                               "these machines."))
        message, = self.result("check")["messages"]
        self.assertEqual(message["reply_to"], receipt["dispatch_id"])
        self.assertEqual(message["dispatch_id"], message["id"])
        self.assertEqual(receipt["watch"]["status"], "started")
        self.assertEqual(self.result("check")["messages"], [])
        self.assertEqual(self.result("whoami")["self"]["unread"], 0)
