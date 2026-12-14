import base64
from contextlib import contextmanager
import hashlib
import http.server
import json
import os
from pathlib import Path
import queue
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from session_dns import portable
from session_dns.adapters import SessionView, adapters_for
from session_dns.models import Error


def _run_text_as_on_posix(arguments, text, *, timeout, env=None, hold=None):
    """portable.run_text by subprocess.run, as on POSIX. The bridge tests fake subprocess.run to test how
    receipts are read; Windows starts the bridge in a job through Popen instead (tested in test_windows)."""
    stdin_options = {"input": text} if text is not None else {"stdin": subprocess.DEVNULL}
    return subprocess.run(arguments, **stdin_options, capture_output=True, encoding="utf-8", timeout=timeout,
                          check=False, env=env)


def run_bridges_by_subprocess_run(test):
    find_fakes_by_name(test)
    if portable.WINDOWS:
        patcher = patch.object(portable, "run_text", _run_text_as_on_posix)
        patcher.start()
        test.addCleanup(patcher.stop)


def find_fakes_by_name(test):
    """The fake programs below are named without a folder, and subprocess.run is faked. On Windows such a name
    is looked up on PATH before anything runs (portable.command): there they are taken as found."""
    if portable.WINDOWS:
        real = portable.which
        patcher = patch.object(portable, "which",
                               lambda name, path=None: name if str(name).startswith("fake-") else real(name, path))
        patcher.start()
        test.addCleanup(patcher.stop)


THREAD_ID = "01234567-89ab-cdef-0123-456789abcdef"
OTHER_ID = "12345678-9abc-def0-1234-56789abcdef0"


def config(**changes):
    defaults = {
        "db": "/example/state/registry.sqlite3",
        "session_view": "fake-session-view",
        "codex_bridge": "fake-bridge",
        "socket_path": "/example/socket",
        "agy_address": None,
        "agy_token": None,
        "dsh_bridge": "fake-dsh-bridge",
        "dsh_socket": "/example/dsh.sock",
    }
    return SimpleNamespace(**{**defaults, **changes})


def output(payload, code=0):
    return subprocess.CompletedProcess([], code, json.dumps(payload) if code == 0 else "",
                                       json.dumps(payload) if code else "")


def read_exact(stream, length):
    data = stream.read(length)
    if len(data) != length:
        raise EOFError("truncated client frame")
    return data


def read_frame(stream):
    first, second = read_exact(stream, 2)
    if not second & 0x80:
        raise AssertionError("expected client masking")
    length = second & 0x7F
    if length == 126:
        length, = struct.unpack(">H", read_exact(stream, 2))
    elif length == 127:
        length, = struct.unpack(">Q", read_exact(stream, 8))
    mask = read_exact(stream, 4)
    data = read_exact(stream, length)
    return first & 0xF, bytes(byte ^ mask[index % 4] for index, byte in enumerate(data))


def frame(opcode, data, final=True):
    first = (0x80 if final else 0) | opcode
    if len(data) < 126:
        return bytes((first, len(data))) + data
    return struct.pack(">BBH", first, 126, len(data)) + data


def response(request, result):
    return json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}).encode("utf-8")


UNIX_SERVER = unittest.skipUnless(hasattr(socket, "AF_UNIX"), "the stand-in server listens on an AF_UNIX socket, "
                                  "which Python's socket module does not offer on Windows; test_windows connects the "
                                  "client to a real one there")


@contextmanager
def unix_server(handler):
    tmp = Path(os.environ.get("TMPDIR") or ROOT / "tmp")
    tmp.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="ws-", dir=tmp) as directory:
        path = str(Path(directory) / "s")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(path)
            listener.listen(1)
            listener.settimeout(5)
            errors = queue.Queue()

            def accept():
                try:
                    client, _ = listener.accept()
                    with client, client.makefile("rb") as stream:
                        client.settimeout(5)
                        handler(client, stream)
                except BaseException as exc:
                    errors.put(exc)

            worker = threading.Thread(target=accept, daemon=True)
            worker.start()
            try:
                yield path
            finally:
                worker.join(6)
                if worker.is_alive():
                    raise AssertionError("mock App Server did not finish")
                if not errors.empty():
                    raise errors.get()


def websocket_upgrade(client, stream, valid=True):
    assert stream.readline() == b"GET / HTTP/1.1\r\n"
    headers = {}
    for line in iter(stream.readline, b"\r\n"):
        if not line:
            raise EOFError("truncated client handshake")
        name, value = line.strip().split(b":", 1)
        headers[name.lower()] = value.strip()
    key = headers[b"sec-websocket-key"]
    digest = hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest()
    accept = base64.b64encode(digest) if valid else b"wrong-key"
    client.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n")
    client.sendall(b"Connection: keep-alive, Upgrade\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n")


def read_request(stream):
    opcode, data = read_frame(stream)
    assert opcode == 1
    return json.loads(data)


class SessionViewTests(unittest.TestCase):
    def setUp(self):
        find_fakes_by_name(self)
        self.view = SessionView(config())

    @patch("session_dns.adapters.session_view.subprocess.run")
    def test_json_and_scope(self, runner):
        payload = {"harness": "dsh", "session": f"session-{THREAD_ID}", "path": "/transcript",
                   "messages": [{"role": "user", "text": "例"}], "next_cursor": "cursor"}
        runner.return_value = output(payload)
        result = self.view.read(f"dsh:{THREAD_ID}", 2, scope="manual:test")
        self.assertEqual(result, payload)
        self.assertEqual(
            runner.call_args.args[0],
            ["fake-session-view", "read", f"dsh:session-{THREAD_ID}", "--last", "2",
             "--format", "json", "--scope", "manual:test"],
        )
        self.assertEqual(runner.call_args.kwargs["stdin"], subprocess.DEVNULL)
        runner.return_value = output({"candidates": [payload], "truncated": True})
        self.assertTrue(self.view.find("query", timeout=1.25)["truncated"])
        self.assertEqual(runner.call_args.kwargs["timeout"], 1.25)

    @patch("session_dns.adapters.session_view.subprocess.run")
    def test_mismatch_and_ambiguity(self, runner):
        runner.return_value = output({"harness": "codex", "session": THREAD_ID})
        with self.assertRaises(Error) as error:
            self.view.search("codex:01234567", "term")
        self.assertEqual(error.exception.code, "session_view_target_mismatch")
        runner.return_value = output({"error": "AMBIGUOUS_SESSION", "candidates": ["a", "b"]}, 1)
        with self.assertRaises(Error) as error:
            self.view.info(f"codex:{THREAD_ID}")
        self.assertEqual(error.exception.code, "ambiguous_session")
        self.assertEqual(error.exception.details["candidates"], ["a", "b"])

    @patch("session_dns.adapters.session_view.subprocess.run")
    def test_rejects_malformed_candidates_and_message_collections(self, runner):
        runner.return_value = output({"candidates": [{"session": THREAD_ID}]})
        with self.assertRaises(Error) as error:
            self.view.find("query")
        self.assertEqual(error.exception.code, "session_view_invalid_output")

        for payload in ({"candidates": [], "lineage": "bad"},
                        {"candidates": [], "lineage": {"groups": [{"candidate_heads": 3}]}},
                        {"candidates": [{"harness": "codex", "session": "x", "path": "/x", "cwd": 7}]}):
            runner.return_value = output(payload)
            with self.subTest(payload=payload), self.assertRaises(Error) as error:
                self.view.find("query")
            self.assertEqual(error.exception.code, "session_view_invalid_output")

        runner.return_value = output({
            "harness": "codex", "session": THREAD_ID, "matches": [{"text": "missing role"}],
        })
        with self.assertRaises(Error) as error:
            self.view.search(f"codex:{THREAD_ID}", "query")
        self.assertEqual(error.exception.code, "session_view_invalid_output")

    @patch("session_dns.adapters.session_view.subprocess.run")
    def test_rejects_option_injection(self, runner):
        with self.assertRaises(Error):
            self.view.search(f"codex:{THREAD_ID}", "--json")
        runner.assert_not_called()

    @patch("session_dns.adapters.session_view.subprocess.run")
    def test_find_timeout_and_legacy_argument_error(self, runner):
        runner.side_effect = subprocess.TimeoutExpired(["private"], 0.5)
        with self.assertRaises(Error) as failure:
            self.view.find(cwd="/repo", timeout=0.5)
        self.assertEqual(failure.exception.code, "session_view_timeout")
        self.assertEqual(runner.call_args.kwargs["timeout"], 0.5)
        runner.side_effect = None
        runner.return_value = output({"error": "ARGUMENT", "message": "Unknown option."}, 2)
        with self.assertRaises(Error) as failure:
            self.view.find(cwd="/repo")
        self.assertEqual(failure.exception.details["session_view_error"], "ARGUMENT")

    @patch("session_dns.adapters.session_view.subprocess.run")
    def test_find_distinguishes_the_legacy_subagents_option(self, runner):
        for message, code in (
            ("Unknown option.", "include_subagents_unsupported"),
            ("Unknown option '--include-subagents'.", "include_subagents_unsupported"),
            ("Unknown option '--cwd'.", "session_view_failed"),
            ("Missing option value.", "session_view_failed"),
        ):
            runner.return_value = output({"error": "ARGUMENT", "message": message}, 2)
            with self.subTest(message=message), self.assertRaises(Error) as failure:
                self.view.find("query", cwd="/repo", include_subagents=True)
            self.assertEqual(failure.exception.code, code)
        self.assertEqual(runner.call_args.args[0], [
            "fake-session-view", "find", "query", "--include-subagents", "--cwd", "/repo", "--format", "json",
        ])

    @patch("session_dns.adapters.session_view.subprocess.run")
    def test_find_validates_optional_subagent_metadata(self, runner):
        base = {"harness": "codex", "session": THREAD_ID, "path": "/transcript"}
        for metadata in ({}, {"is_subagent": None, "parent_session": None},
                         {"is_subagent": False}, {"is_subagent": True, "parent_session": "codex:parent"},
                         {"parent_session": "agy:_parent-id"}, {"parent_session": "kimi:session_parent/-agent"},
                         {"is_subagent": True, "parent_session": None}):
            candidate = {**base, **metadata}
            runner.return_value = output({"candidates": [candidate]})
            with self.subTest(metadata=metadata):
                self.assertEqual(self.view.find("query")["candidates"], [candidate])

        for metadata in ({"is_subagent": 1}, {"is_subagent": "true"}, {"parent_session": "parent"},
                         {"parent_session": []}, {"parent_session": "unrecognized:parent"},
                         {"parent_session": "codex:"}, {"parent_session": f"codex://threads/{THREAD_ID}"}):
            runner.return_value = output({"candidates": [{**base, **metadata}]})
            with self.subTest(metadata=metadata), self.assertRaises(Error) as failure:
                self.view.find("query")
            self.assertEqual(failure.exception.code, "session_view_invalid_output")


class BridgeTests(unittest.TestCase):
    def setUp(self):
        run_bridges_by_subprocess_run(self)
        self.adapter = adapters_for(config())["codex"]
        self.receipt = {
            "status": "queued", "threadId": THREAD_ID, "queue_id": "queue-42",
            "clientUserMessageId": "message-42", "delivery": "app-server",
        }

    @patch("session_dns.adapters.codex.subprocess.run")
    def test_send_via_stdin_and_spawn_without_prompt(self, runner):
        runner.return_value = output(self.receipt)
        self.assertEqual(self.adapter.send(THREAD_ID, "--json\n例"), self.receipt)
        argv = runner.call_args.args[0]
        self.assertEqual(argv[:4], ["fake-bridge", "send", THREAD_ID, "-"])
        self.assertIn("--no-wait", argv)
        self.assertEqual(argv[-2:], ["--socket", "/example/socket"])
        self.assertEqual(runner.call_args.kwargs["input"], "--json\n例")

        runner.return_value = output({"status": "created", "threadId": THREAD_ID})
        self.assertEqual(self.adapter.spawn("/repo", "gpt-6.3-astra", "high")["threadId"], THREAD_ID)
        argv = runner.call_args.args[0]
        self.assertEqual(argv[:6], [
            "fake-bridge", "new", "--cwd", "/repo", "--model=gpt-6.3-astra", "--effort=high",
        ])
        self.assertNotIn("input", runner.call_args.kwargs)
        self.assertEqual(runner.call_args.kwargs["stdin"], subprocess.DEVNULL)

    @patch("session_dns.adapters.codex.subprocess.run")
    def test_named_spawn_retries_legacy_cli_parse_error(self, runner):
        runner.side_effect = [output({
            "status": "error",
            "error": "Unknown option '--name'. To specify a positional argument starting with a '-', "
                     "place it at the end of the command after '--', as in '-- \"--name\"'",
        }, 1), output({"status": "created", "threadId": THREAD_ID})]
        self.assertEqual(self.adapter.spawn("/repo", "model", "high", name="标题")["threadId"], THREAD_ID)
        first, fallback = (call.args[0] for call in runner.call_args_list)
        self.assertEqual(first[6:8], ["--name", "标题"])
        self.assertEqual(fallback, first[:6] + first[8:])

    @patch("session_dns.adapters.codex.subprocess.run")
    def test_named_spawn_does_not_retry_creation_failures(self, runner):
        unknown_name = {"status": "error", "error": "Unknown option '--name'."}
        for failure in (
            output({**unknown_name, "threadId": THREAD_ID}, 1),
            output({**unknown_name, "unconfirmed": "thread/start"}, 1),
            output({"status": "error", "error": "Unknown option '--model'."}, 1),
            subprocess.CompletedProcess([], 1, '{"status":"created"}', json.dumps(unknown_name)),
            subprocess.TimeoutExpired(["fake-bridge"], 1),
        ):
            with self.subTest(failure=failure):
                runner.reset_mock()
                runner.side_effect = [failure]
                with self.assertRaises(Error):
                    self.adapter.spawn("/repo", name="标题")
                runner.assert_called_once()

    @patch("session_dns.adapters.codex.subprocess.run")
    def test_named_spawn_accepts_title_starting_with_dash(self, runner):
        runner.return_value = output({"status": "created", "threadId": THREAD_ID})
        self.adapter.spawn("/repo", name="--example title")
        self.assertIn("--name=--example title", runner.call_args.args[0])

    @patch("session_dns.adapters.codex.subprocess.run")
    def test_requires_exact_confirmed_queue_receipt(self, runner):
        for change in (
            {"threadId": OTHER_ID},
            {"queue_id": ""},
            {"clientUserMessageId": None},
            {"status": "completed"},
            {"unconfirmed": "thread/queue/add"},
        ):
            with self.subTest(change=change):
                runner.return_value = output({**self.receipt, **change})
                with self.assertRaises(Error) as error:
                    self.adapter.send(THREAD_ID, "prompt")
                self.assertEqual(error.exception.code, "bridge_invalid_receipt")
                self.assertIs(error.exception.details["unconfirmed"], True)

    @patch("session_dns.adapters.codex.subprocess.run")
    def test_failure_receipt_and_timeout_are_distinguished(self, runner):
        receipt = {"status": "timed_out", "threadId": THREAD_ID,
                   "unconfirmed": "thread/queue/add", "error": "Timed out"}
        runner.return_value = output(receipt, 1)
        with self.assertRaises(Error) as error:
            self.adapter.send(THREAD_ID, "prompt")
        self.assertEqual(error.exception.code, "bridge_failed")
        self.assertIs(error.exception.details["unconfirmed"], True)
        self.assertEqual(error.exception.details["receipt"], receipt)

        runner.side_effect = subprocess.TimeoutExpired("fake-bridge", 1)
        with self.assertRaises(Error) as error:
            self.adapter.send(THREAD_ID, "prompt")
        self.assertEqual(error.exception.code, "bridge_timeout")
        self.assertIs(error.exception.details["unconfirmed"], True)

        # Wrapper launch failure (exit 127, plain stderr) is definite failure, not unconfirmed.
        runner.side_effect = None
        runner.return_value = subprocess.CompletedProcess([], 127, "", "codex-bridge: runtime missing\n")
        with self.assertRaises(Error) as error:
            self.adapter.spawn("/repo")
        self.assertEqual(error.exception.code, "bridge_unavailable")
        self.assertIs(error.exception.details["unconfirmed"], False)
        self.assertIn("runtime missing", error.exception.details["stderr"])

    def test_other_harnesses_do_not_offer_mutation(self):
        adapters = adapters_for(config())
        for harness in ("kimi", "claude"):
            adapter = adapters[harness]
            self.assertFalse(adapter.supports_send)
            self.assertFalse(adapter.session_supports(THREAD_ID, "send"))
            with self.assertRaises(Error) as error:
                adapter.send(THREAD_ID, "prompt")
            self.assertEqual(error.exception.code, "unsupported_send")
        # Claude Code creates sessions (tests/test_claude.py); Kimi does not.
        self.assertFalse(adapters["kimi"].supports_spawn)
        with self.assertRaises(Error) as error:
            adapters["kimi"].spawn("/repo")
        self.assertEqual(error.exception.code, "unsupported_spawn")
        self.assertEqual(adapters["kimi"].probe(THREAD_ID)["state"], "unknown")


class DshBridgeTests(unittest.TestCase):
    def setUp(self):
        run_bridges_by_subprocess_run(self)
        self.sid = f"session-{THREAD_ID}"
        self.adapter = adapters_for(config())["dsh"]

    @patch("session_dns.adapters.dsh.subprocess.run")
    def test_dsh_spawn_send_and_probe(self, runner):
        runner.return_value = output({"status": "created", "sessionId": self.sid, "model": "deepseek-flash"})
        created = self.adapter.spawn("/repo", model="deepseek-flash", effort="high", name="自定 标题")
        self.assertEqual(created["threadId"], self.sid)
        argv = runner.call_args.args[0]
        self.assertEqual(argv[:6], ["fake-dsh-bridge", "new", "--cwd", "/repo", "--model=deepseek-flash", "--effort=high"])
        self.assertIn("--title=自定 标题", argv)
        self.assertIn("--no-wait", argv)
        self.assertEqual(argv[-2:], ["--socket", "/example/dsh.sock"])

        runner.return_value = output({"status": "queued", "sessionId": self.sid, "requestId": "req-1"})
        sent = self.adapter.send(self.sid, "hello dsh")
        self.assertEqual(sent["queue_id"], "req-1")
        self.assertEqual(sent["clientUserMessageId"], "req-1")
        self.assertEqual(runner.call_args.kwargs["input"], "hello dsh")

        runner.return_value = output({"sessionId": self.sid, "state": "live:running", "reason": "active turn"})
        probe = self.adapter.probe(self.sid)
        self.assertEqual(probe["state"], "live:running")
        self.assertEqual(probe["source"], "dsh.bridge")

        runner.return_value = subprocess.CompletedProcess([], 1, "", json.dumps({"status": "error", "error": "ENOENT"}))
        self.assertEqual(self.adapter.probe(self.sid)["state"], "unknown")

    @patch("session_dns.adapters.dsh.subprocess.run")
    def test_dsh_queue_edit_lists_updates_and_deletes_by_request_id(self, runner):
        self.assertTrue(self.adapter.supports_queue_edit)
        runner.return_value = output({"ok": True, "sessionId": self.sid, "known": True, "queue": [
            {"requestId": "req-1", "text": "one", "editable": True},
            {"requestId": "req-2", "text": "two", "editable": False}]})
        self.assertEqual(self.adapter.queued(self.sid), [
            {"queue_id": "req-1", "client_user_message_id": "req-1", "text": "one"},
            {"queue_id": "req-2", "client_user_message_id": "req-2", "text": "two"}])
        self.assertEqual(runner.call_args.args[0][:3], ["fake-dsh-bridge", "queue", self.sid])
        runner.return_value = output({"ok": True, "sessionId": self.sid, "known": True, "queue": []})
        self.assertEqual(self.adapter.queued(self.sid), [])
        # Unreadable: an unknown queue, a malformed entry, another session, an older plugin, a host that is down.
        for receipt in ({"ok": True, "sessionId": self.sid, "known": False, "queue": None},
                        {"ok": True, "sessionId": self.sid, "known": True, "queue": [{"text": "no id"}]},
                        {"ok": True, "sessionId": "session-other", "known": True, "queue": []}):
            runner.return_value = output(receipt)
            self.assertIsNone(self.adapter.queued(self.sid))
        runner.return_value = subprocess.CompletedProcess([], 1, "", json.dumps(
            {"status": "error", "error": "Unsupported action: queue", "remoteCode": "unsupported_action"}))
        self.assertIsNone(self.adapter.queued(self.sid))
        runner.side_effect = OSError("missing")
        self.assertIsNone(self.adapter.queued(self.sid))
        self.assertIsNone(self.adapter.queued("not a session"))
        runner.side_effect = None

        runner.return_value = output({"ok": True, "sessionId": self.sid, "requestId": "req-1", "updated": True,
                                      "known": True})
        self.assertTrue(self.adapter.queue_update(self.sid, "req-1", "new text"))
        self.assertEqual(runner.call_args.args[0][:5], ["fake-dsh-bridge", "queue-update", self.sid, "req-1", "-"])
        self.assertEqual(runner.call_args.kwargs["input"], "new text")
        runner.return_value = output({"ok": True, "sessionId": self.sid, "requestId": "req-1", "updated": False,
                                      "known": True})
        self.assertFalse(self.adapter.queue_update(self.sid, "req-1", "new text"))
        runner.reset_mock()
        self.assertFalse(self.adapter.queue_update(self.sid, "req-1", "  "))
        self.assertFalse(self.adapter.queue_update(self.sid, "", "text"))
        runner.assert_not_called()

        runner.return_value = output({"ok": True, "sessionId": self.sid, "requestId": "req-1", "deleted": True,
                                      "known": True})
        self.assertTrue(self.adapter.queue_delete(self.sid, "req-1"))
        self.assertEqual(runner.call_args.args[0][:4], ["fake-dsh-bridge", "queue-delete", self.sid, "req-1"])
        runner.return_value = output({"ok": True, "sessionId": self.sid, "requestId": "req-1", "deleted": False,
                                      "known": True})
        self.assertFalse(self.adapter.queue_delete(self.sid, "req-1"))
        # An answer about another entry is not a deletion of this one.
        runner.return_value = output({"ok": True, "sessionId": self.sid, "requestId": "other", "deleted": True,
                                      "known": True})
        self.assertFalse(self.adapter.queue_delete(self.sid, "req-1"))
        runner.return_value = subprocess.CompletedProcess([], 1, "", json.dumps({"status": "error", "error": "x"}))
        self.assertFalse(self.adapter.queue_delete(self.sid, "req-1"))

    @patch("session_dns.adapters.dsh.subprocess.run")
    def test_dsh_turn_status_reports_how_the_turn_ended(self, runner):
        def turn(status, **fields):
            runner.return_value = output({"ok": True, "sessionId": self.sid, "requestId": "req-1",
                                          "status": status, **fields})
            return self.adapter.turn_status(self.sid, "req-1")

        self.assertTrue(self.adapter.supports_turn_status)
        self.assertEqual(turn("completed", turn=4), {"turn_id": "4", "status": "completed"})
        self.assertEqual(runner.call_args.args[0][:4], ["fake-dsh-bridge", "turn", self.sid, "req-1"])
        self.assertEqual(turn("aborted", turn=4, error="DSH turn aborted"), {"turn_id": "4", "status": "aborted"})
        self.assertEqual(turn("running", turn=5), {"turn_id": "5", "status": "inProgress"})
        # The host cannot say: the message is not among the events it holds, or the session is not loaded.
        self.assertIsNone(turn("absent", turn=None))
        self.assertIsNone(turn("running", turn=None))
        self.assertIsNone(turn("unknown", reason="session is not loaded"))
        # A plugin older than the question, an answer about another message, and a bridge that cannot run.
        runner.return_value = subprocess.CompletedProcess([], 1, "", json.dumps({"status": "error", "error": "x"}))
        self.assertIsNone(self.adapter.turn_status(self.sid, "req-1"))
        runner.return_value = output({"ok": True, "sessionId": self.sid, "requestId": "other", "status": "completed"})
        self.assertIsNone(self.adapter.turn_status(self.sid, "req-1"))
        runner.side_effect = OSError("missing")
        self.assertIsNone(self.adapter.turn_status(self.sid, "req-1"))
        self.assertIsNone(self.adapter.turn_status("not a session", "req-1"))

    @patch("session_dns.adapters.dsh.subprocess.run")
    def test_dsh_launch_failure_and_invalid_receipt(self, runner):
        runner.return_value = subprocess.CompletedProcess([], 127, "", "dsh-bridge: runtime missing\n")
        with self.assertRaises(Error) as error:
            self.adapter.spawn("/repo")
        self.assertEqual(error.exception.code, "bridge_unavailable")
        self.assertIs(error.exception.details["unconfirmed"], False)

        runner.return_value = output({"status": "queued", "sessionId": f"session-{OTHER_ID}", "requestId": "req-1"})
        with self.assertRaises(Error) as error:
            self.adapter.send(self.sid, "hello")
        self.assertEqual(error.exception.code, "bridge_invalid_receipt")
        self.assertIs(error.exception.details["unconfirmed"], True)

        # Post-create error carrying sessionId normalizes threadId so Service.spawn keeps reservation
        runner.return_value = output({
            "status": "error", "sessionId": self.sid, "remoteCode": "session/model-unavailable",
            "error": "model unavailable",
        }, 1)
        with self.assertRaises(Error) as error:
            self.adapter.spawn("/repo", model="bad")
        self.assertEqual(error.exception.code, "bridge_failed")
        self.assertEqual(error.exception.details["receipt"]["threadId"], self.sid)

        # No bridge socket: the error says the host or its plugin is not running.
        runner.return_value = output({"status": "error", "error": "connect ENOENT /state/dsh-bridge.sock"}, 1)
        with self.assertRaises(Error) as error:
            self.adapter.spawn("/repo")
        self.assertEqual(error.exception.code, "bridge_unavailable")
        self.assertIn("not running", error.exception.message)
        self.assertIs(error.exception.details["unconfirmed"], False)


@UNIX_SERVER
class CodexProbeTests(unittest.TestCase):
    def test_paginated_probe_with_fragmented_response_and_interleaved_ping(self):
        def handle(client, stream):
            websocket_upgrade(client, stream)
            init = read_request(stream)
            self.assertEqual(init["method"], "initialize")
            self.assertEqual(init["params"]["capabilities"], {"experimentalApi": True})
            client.sendall(frame(1, response(init, {})))
            self.assertEqual(read_request(stream)["method"], "initialized")
            first = read_request(stream)
            self.assertEqual(first["method"], "thread/loaded/list")
            self.assertEqual(first["params"], {"limit": 100})
            payload = response(first, {"data": [OTHER_ID], "nextCursor": "a" * 150})
            client.sendall(frame(1, payload[:140], final=False))
            client.sendall(frame(9, b"ping"))
            client.sendall(frame(0, payload[140:]))
            self.assertEqual(read_frame(stream), (10, b"ping"))
            second = read_request(stream)
            self.assertEqual(second["method"], "thread/loaded/list")
            self.assertEqual(second["params"]["cursor"], "a" * 150)
            client.sendall(frame(1, response(second, {"data": [THREAD_ID], "nextCursor": None})))
            read = read_request(stream)
            self.assertEqual(read["method"], "thread/read")
            self.assertEqual(read["params"], {"threadId": THREAD_ID, "includeTurns": False})
            client.sendall(frame(1, b'{"jsonrpc":"2.0","id":100,"method":"approval/request"}'))
            client.sendall(frame(1, response(read, {"thread": {"id": THREAD_ID, "status": {"type": "idle"}}})))
            self.assertEqual(read_frame(stream), (8, b"\x03\xe8"))

        with unix_server(handle) as path:
            probe = adapters_for(config(socket_path=path))["codex"].probe(THREAD_ID)
        self.assertEqual(probe["state"], "live:idle")

    def test_rejects_bad_websocket_upgrade(self):
        with unix_server(lambda client, stream: websocket_upgrade(client, stream, valid=False)) as path:
            probe = adapters_for(config(socket_path=path))["codex"].probe(THREAD_ID)
        self.assertEqual(probe["state"], "unknown")
        self.assertIn("invalid WebSocket Upgrade", probe["reason"])

    def test_accepts_null_error_field_and_surfaces_rpc_message(self):
        def handle_null_error(client, stream):
            websocket_upgrade(client, stream)
            init = read_request(stream)
            client.sendall(frame(1, json.dumps({"jsonrpc": "2.0", "id": init["id"], "result": {}, "error": None}).encode()))
            self.assertEqual(read_request(stream)["method"], "initialized")
            listed = read_request(stream)
            client.sendall(frame(1, response(listed, {"data": [THREAD_ID], "nextCursor": None})))
            read = read_request(stream)
            client.sendall(frame(1, json.dumps({
                "jsonrpc": "2.0", "id": read["id"],
                "result": {"thread": {"id": THREAD_ID, "status": {"type": "active", "activeFlags": []}}},
                "error": None,
            }).encode()))
            self.assertEqual(read_frame(stream), (8, b"\x03\xe8"))

        with unix_server(handle_null_error) as path:
            probe = adapters_for(config(socket_path=path))["codex"].probe(THREAD_ID)
        self.assertEqual(probe["state"], "live:running")

        def handle_rpc_error(client, stream):
            websocket_upgrade(client, stream)
            init = read_request(stream)
            client.sendall(frame(1, response(init, {})))
            self.assertEqual(read_request(stream)["method"], "initialized")
            listed = read_request(stream)
            client.sendall(frame(1, json.dumps({
                "jsonrpc": "2.0", "id": listed["id"],
                "error": {"code": -32600, "message": "not ready"},
            }).encode()))
            self.assertEqual(read_frame(stream), (8, b"\x03\xe8"))

        with unix_server(handle_rpc_error) as path:
            probe = adapters_for(config(socket_path=path))["codex"].probe(THREAD_ID)
        self.assertEqual(probe["state"], "unknown")
        self.assertIn("not ready", probe["reason"])


    def test_an_active_turn_with_flags_is_blocked(self):
        from session_dns.adapters.codex import _probe_thread

        class Rpc:
            def __init__(self, status):
                self.status = status

            def request(self, method, params):
                if method == "thread/loaded/list":
                    return {"data": [THREAD_ID], "nextCursor": None}
                return {"thread": {"id": THREAD_ID, "status": self.status}}
        state, reason = _probe_thread(Rpc({"type": "active", "activeFlags": ["waitingOnApproval"]}), THREAD_ID)
        self.assertEqual((state, reason), ("live:blocked", "App Server reports an active turn waiting on "
                                                           "waitingOnApproval."))
        self.assertEqual(_probe_thread(Rpc({"type": "active", "activeFlags": []}), THREAD_ID)[0], "live:running")
        self.assertEqual(_probe_thread(Rpc({"type": "active"}), THREAD_ID)[0], "live:loaded")

    def test_a_thread_at_work_in_another_process_is_running(self):
        import time
        from session_dns.adapters._codex_rpc import RpcError
        from session_dns.adapters.codex import _probe_thread

        class Rpc:
            def __init__(self, queued=(), turn=None, refuse=()):
                self.queued, self.turn, self.refuse, self.methods = list(queued), turn, refuse, []

            def request(self, method, params):
                self.methods.append(method)
                if method in self.refuse:
                    raise RpcError(-32601, "Method not found")
                if method == "thread/loaded/list":
                    return {"data": [], "nextCursor": None}
                if method == "thread/queue/list":
                    return {"data": self.queued, "nextCursor": None}
                if method == "thread/turns/list":
                    assert params["limit"] == 1 and params["itemsView"] == "notLoaded", params
                    return {"data": [self.turn] if self.turn else [], "nextCursor": None}
                return {"thread": {"id": THREAD_ID, "status": {"type": "notLoaded"}}}

        def turn(status, started_ago, ended=False):
            started = int(time.time() - started_ago)
            return {"id": "t", "status": status, "startedAt": started, "completedAt": started + 1 if ended else None}

        rpc = Rpc(queued=[{"id": "q"}])
        self.assertEqual(_probe_thread(rpc, THREAD_ID), (
            "live:running", "A queued message waits for the process that holds the thread."))
        self.assertNotIn("thread/turns/list", rpc.methods)
        # This App Server reads a turn another process is running as interrupted, without an end time.
        for status in ("interrupted", "inProgress"):
            self.assertEqual(_probe_thread(Rpc(turn=turn(status, 30)), THREAD_ID), (
                "live:running", "Another process is running a turn in the thread."))
        for rpc in (Rpc(), Rpc(turn=turn("completed", 30, ended=True)), Rpc(turn=turn("interrupted", 30, ended=True)),
                    Rpc(turn=turn("interrupted", 2 * 86400)), Rpc(queued=[{"id": "q"}], refuse=("thread/queue/list",)),
                    Rpc(turn=turn("interrupted", 30), refuse=("thread/turns/list",))):
            self.assertEqual(_probe_thread(rpc, THREAD_ID)[0], "offline", (rpc.queued, rpc.turn, rpc.refuse))


def turn(number, status="completed", client=None, text="[session-dns] task"):
    """A turn as thread/turns/list returns it with full items."""
    return {"id": f"turn-{number}", "status": status, "items": [
        {"type": "userMessage", "clientId": client, "content": [{"type": "text", "text": text}]},
        {"type": "agentMessage", "text": "done"},
    ]}


class FakeReadState:
    """The App Server's read-state methods for one thread, with turns paged newest first."""

    def __init__(self, turns, first_unread, status="idle", page=2, read_state=True):
        self.turns, self.first, self.status, self.page = turns, first_unread, status, page
        self.read_state, self.revision, self.calls, self.stale = read_state, "r1", [], False

    def request(self, method, params):
        from session_dns.adapters._codex_rpc import RpcError
        self.calls.append((method, params))
        if method == "thread/read":
            result = {"thread": {"id": THREAD_ID, "status": {"type": self.status}}}
            if self.read_state:
                result["readState"] = {"firstUnread": self.first, "revision": self.revision}
            return result
        if method == "thread/turns/list":
            assert params["sortDirection"] == "desc" and params["itemsView"] == "full"
            newest = list(reversed(self.turns))
            start = int(params.get("cursor") or 0)
            end = start + self.page
            return {"data": newest[start:end], "nextCursor": str(end) if end < len(newest) else None}
        if method == "thread/readState/update":
            if self.stale or params["expectedRevision"] != self.revision:
                raise RpcError(-32600, "stale read state revision")
            self.first, self.revision = None, "r2"
            return {"readState": {"firstUnread": None, "revision": self.revision}}
        raise AssertionError(method)

    def updated(self):
        return any(method == "thread/readState/update" for method, _ in self.calls)


@UNIX_SERVER
class CodexMarkReadTests(unittest.TestCase):
    def mark(self, rpc, ours=()):
        from session_dns.adapters.codex import _mark_read
        return _mark_read(rpc, THREAD_ID, frozenset(ours))

    def test_only_codex_can_mark_read(self):
        adapters = adapters_for(config())
        self.assertEqual({name for name, adapter in adapters.items() if adapter.supports_mark_read}, {"codex"})
        for name in ("agy", "dsh", "claude"):
            self.assertEqual(adapters[name].mark_read("x", set())["status"], "unsupported")

    def test_a_read_thread_is_left_alone(self):
        rpc = FakeReadState([turn(1)], None)
        self.assertEqual(self.mark(rpc), {"status": "read"})
        self.assertEqual([method for method, _ in rpc.calls], ["thread/read"])

    def test_marks_the_unread_turns_session_dns_started(self):
        # Turn 1 is the owner's and already read; turns 2 and 3 came from session-dns, by client ID or by text.
        turns = [turn(1, text="owner"), turn(2, client="m2", text="spawn prompt"), turn(3)]
        rpc = FakeReadState(turns, {"type": "turn", "turnId": "turn-2"})
        self.assertEqual(self.mark(rpc, {"m2"}), {"status": "marked", "turns": 2})
        method, params = rpc.calls[-1]
        self.assertEqual((method, params), ("thread/readState/update", {
            "threadId": THREAD_ID, "operation": {"type": "read"}, "expectedRevision": "r1"}))

    def test_keeps_a_turn_the_owner_started(self):
        rpc = FakeReadState([turn(1), turn(2, text="owner"), turn(3)], {"type": "turn", "turnId": "turn-1"})
        result = self.mark(rpc)
        self.assertEqual(result, {"status": "kept", "reason": "turn turn-2 was not started by session-dns"})
        self.assertFalse(rpc.updated())
        # A client ID session-dns did not record is not enough on its own.
        rpc = FakeReadState([turn(1, client="other", text="owner")], {"type": "turn", "turnId": "turn-1"})
        self.assertEqual(self.mark(rpc, {"m1"})["status"], "kept")

    def test_keeps_a_failed_or_interrupted_turn(self):
        for status in ("failed", "interrupted"):
            rpc = FakeReadState([turn(1), turn(2, status=status)], {"type": "turn", "turnId": "turn-1"})
            self.assertEqual(self.mark(rpc), {"status": "kept", "reason": f"turn turn-2 is {status}"})
            self.assertFalse(rpc.updated())

    def test_keeps_an_active_thread(self):
        rpc = FakeReadState([turn(1)], {"type": "turn", "turnId": "turn-1"}, status="active")
        self.assertEqual(self.mark(rpc), {"status": "kept", "reason": "active"})
        self.assertEqual([method for method, _ in rpc.calls], ["thread/read"])

    def test_a_stale_revision_is_kept_without_a_retry(self):
        rpc = FakeReadState([turn(1)], {"type": "turn", "turnId": "turn-1"})
        rpc.stale = True
        result = self.mark(rpc)
        self.assertEqual(result["status"], "kept")
        self.assertIn("stale read state revision", result["reason"])
        self.assertEqual([method for method, _ in rpc.calls].count("thread/readState/update"), 1)

    def test_an_app_server_without_read_state_is_unsupported(self):
        rpc = FakeReadState([turn(1)], None, read_state=False)
        self.assertEqual(self.mark(rpc)["status"], "unsupported")

    def test_pages_back_until_the_first_unread_turn(self):
        turns = [turn(n, text="owner") for n in range(1, 4)] + [turn(n) for n in range(4, 9)]
        rpc = FakeReadState(turns, {"type": "turn", "turnId": "turn-4"}, page=2)
        self.assertEqual(self.mark(rpc), {"status": "marked", "turns": 5})
        listed = [params for method, params in rpc.calls if method == "thread/turns/list"]
        # Three pages hold turns 8 to 3; the read owner turns before turn 4 are never checked.
        self.assertEqual([params.get("cursor") for params in listed], [None, "2", "4"])
        rpc = FakeReadState([turn(1), turn(2)], {"type": "turn", "turnId": "turn-9"})
        self.assertEqual(self.mark(rpc), {"status": "kept", "reason": "the first unread turn was not found"})

    def test_thread_start_checks_every_turn(self):
        rpc = FakeReadState([turn(1, client="m1", text="first prompt"), turn(2), turn(3)], {"type": "threadStart"})
        self.assertEqual(self.mark(rpc, {"m1"}), {"status": "marked", "turns": 3})
        rpc = FakeReadState([turn(1, text="owner"), turn(2), turn(3)], {"type": "threadStart"})
        self.assertEqual(self.mark(rpc)["status"], "kept")
        self.assertEqual(self.mark(FakeReadState([], {"type": "threadStart"})),
                         {"status": "kept", "reason": "the thread has no turns"})

    def test_turn_status_finds_the_turn_that_carries_a_message(self):
        from session_dns.adapters.codex import _turn_status
        now = time.time()
        turns = [dict(turn(n, client=f"m{n}"), startedAt=now - 1000 + n, completedAt=now - 999 + n)
                 for n in range(1, 8)]
        # A message queued behind another one sits in that message's turn, not at its start.
        turns[4]["items"].insert(1, {"type": "userMessage", "clientId": "queued", "content": []})
        rpc = FakeReadState(turns, None)
        self.assertEqual(_turn_status(rpc, THREAD_ID, "m7"), {"turn_id": "turn-7", "status": "completed"})
        self.assertEqual(_turn_status(rpc, THREAD_ID, "queued"), {"turn_id": "turn-5", "status": "completed"})
        self.assertEqual(_turn_status(rpc, THREAD_ID, "m1"), {"turn_id": "turn-1", "status": "completed"})
        # Every turn was read and none carries it; with a send time the look stops at the turns before it.
        self.assertEqual(_turn_status(rpc, THREAD_ID, "none"), {"turn_id": None, "status": "absent"})
        rpc.calls.clear()
        self.assertEqual(_turn_status(rpc, THREAD_ID, "none", since=now), {"turn_id": None, "status": "absent"})
        self.assertEqual(len(rpc.calls), 1)
        # Further back than it reads: it cannot say.
        with patch("session_dns.adapters.codex._TURN_STATUS_PAGES", 2):
            self.assertIsNone(_turn_status(rpc, THREAD_ID, "m1"))
        # A thread another process holds shows its running turn as interrupted with no end time.
        held = dict(turn(9, status="interrupted", client="m9"), startedAt=now - 30, completedAt=None)
        self.assertEqual(_turn_status(FakeReadState([held], None), THREAD_ID, "m9")["status"], "inProgress")
        held.update(completedAt=now - 10)
        self.assertEqual(_turn_status(FakeReadState([held], None), THREAD_ID, "m9")["status"], "interrupted")
        held.update(completedAt=None, startedAt=now - 90000)
        self.assertEqual(_turn_status(FakeReadState([held], None), THREAD_ID, "m9")["status"], "interrupted")
        # A failed turn carries the App Server's own words and error name; a missing model also gets a hint.
        failed = dict(turn(10, status="failed", client="m10"), startedAt=now - 20, completedAt=now - 10, error={
            "message": "The 'new-model' model is not supported. ", "codexErrorInfo": "modelNotFound",
            "additionalDetails": None})
        self.assertEqual(_turn_status(FakeReadState([failed], None), THREAD_ID, "m10"), {
            "turn_id": "turn-10", "status": "failed", "error": {
                "message": "The 'new-model' model is not supported.", "code": "modelNotFound",
                "hint": "If the model should be available, the App Server that ran the turn may be older than the "
                        "Codex CLI: compare cliVersion and appServerVersion in codex app-server daemon version."}})
        failed["error"] = {"message": "stream disconnected", "codexErrorInfo": {"responseStreamDisconnected": {}}}
        self.assertEqual(_turn_status(FakeReadState([failed], None), THREAD_ID, "m10")["error"],
                         {"message": "stream disconnected", "code": "responseStreamDisconnected"})
        failed["error"] = {"message": " "}
        self.assertNotIn("error", _turn_status(FakeReadState([failed], None), THREAD_ID, "m10"))
        adapters = adapters_for(config(socket_path="/nonexistent/absent.sock"))
        self.assertEqual({name for name, adapter in adapters.items() if adapter.supports_turn_status},
                         {"codex", "dsh"})
        self.assertIsNone(adapters["codex"].turn_status(THREAD_ID, "m1"))

    def test_mark_read_over_the_socket_never_raises(self):
        def handle(client, stream):
            websocket_upgrade(client, stream)
            init = read_request(stream)
            client.sendall(frame(1, response(init, {})))
            self.assertEqual(read_request(stream)["method"], "initialized")
            read = read_request(stream)
            client.sendall(frame(1, response(read, {"thread": {"id": THREAD_ID, "status": {"type": "notLoaded"}},
                                                     "readState": {"firstUnread": {"type": "turn", "turnId": "t"},
                                                                   "revision": "r"}})))
            listed = read_request(stream)
            self.assertEqual(listed["params"]["threadId"], THREAD_ID)
            client.sendall(frame(1, response(listed, {"data": [turn("x")], "nextCursor": None})))
            self.assertEqual(read_frame(stream), (8, b"\x03\xe8"))

        with unix_server(handle) as path:
            result = adapters_for(config(socket_path=path))["codex"].mark_read(THREAD_ID, set())
        self.assertEqual(result, {"status": "kept", "reason": "the first unread turn was not found"})
        codex = adapters_for(config(socket_path="/nonexistent/absent.sock"))["codex"]
        self.assertEqual(codex.mark_read(THREAD_ID, set())["status"], "kept")
        self.assertEqual(codex.mark_read("not-a-thread", set())["status"], "kept")


class FakeQueueRpc:
    """A fake App Server queue: pages of two entries, and the not-found error of an entry that started."""
    def __init__(self, entries, fail=None):
        self.entries, self.fail, self.calls = entries, fail, []

    def __call__(self, path, timeout=3):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def request(self, method, params):
        from session_dns.adapters._codex_rpc import RpcError
        self.calls.append((method, params))
        if self.fail:
            raise self.fail
        found = [entry for entry in self.entries if entry["id"] == params.get("queuedSubmissionId")]
        if method == "thread/queue/list":
            start = int(params.get("cursor") or 0)
            page = self.entries[start:start + 2]
            return {"data": page, "nextCursor": str(start + 2) if start + 2 < len(self.entries) else None}
        if method == "thread/queue/update":
            if not found:
                raise RpcError(-32600, f"queued submission not found: {params['queuedSubmissionId']}")
            found[0]["input"] = params["input"]
            return {"queuedSubmission": found[0]}
        if method == "thread/queue/delete":
            if found:
                self.entries.remove(found[0])
            return {"deleted": bool(found)}
        raise AssertionError(method)


class CodexQueueTests(unittest.TestCase):
    def setUp(self):
        self.codex = adapters_for(config())["codex"]

    def entries(self, count=3):
        return [{"id": f"q{n}", "clientUserMessageId": f"m{n}",
                 "input": [{"type": "text", "text": f"one {n}"}, {"type": "text", "text": " two"}]}
                for n in range(1, count + 1)]

    def test_only_codex_and_dsh_edit_the_queue(self):
        adapters = adapters_for(config())
        self.assertEqual({name for name, adapter in adapters.items() if adapter.supports_queue_edit}, {"codex", "dsh"})
        for name in ("agy", "claude"):
            self.assertIsNone(adapters[name].queued("x"))
            self.assertFalse(adapters[name].queue_update("x", "q", "t"))
            self.assertFalse(adapters[name].queue_delete("x", "q"))

    def test_lists_every_page_in_queue_order(self):
        rpc = FakeQueueRpc(self.entries())
        with patch("session_dns.adapters.codex.AppServerRpc", rpc):
            queued = self.codex.queued(THREAD_ID)
        self.assertEqual(queued, [{"queue_id": f"q{n}", "client_user_message_id": f"m{n}", "text": f"one {n} two"}
                                  for n in (1, 2, 3)])
        self.assertEqual([call[1].get("cursor") for call in rpc.calls], [None, "2"])
        self.assertEqual(rpc.calls[0][1]["threadId"], THREAD_ID)

    def test_an_unreadable_queue_is_none_and_never_raises(self):
        from session_dns.adapters._codex_rpc import ProtocolError, RpcError
        for failure in (RpcError(-32601, "unknown method"), ProtocolError("bad"), OSError("gone")):
            with patch("session_dns.adapters.codex.AppServerRpc", FakeQueueRpc(self.entries(), fail=failure)):
                self.assertIsNone(self.codex.queued(THREAD_ID))
                self.assertFalse(self.codex.queue_update(THREAD_ID, "q1", "t"))
                self.assertFalse(self.codex.queue_delete(THREAD_ID, "q1"))
        # A page that is not a list, an entry without an ID, and a cursor that repeats are not trusted.
        for page in ({"data": None}, {"data": [{"input": []}]}, {"data": [], "nextCursor": "c"}):
            rpc = FakeQueueRpc([])
            rpc.request = lambda method, params, page=page: page
            with patch("session_dns.adapters.codex.AppServerRpc", rpc):
                self.assertIsNone(self.codex.queued(THREAD_ID))
        self.assertIsNone(self.codex.queued("not-a-thread"))
        self.assertIsNone(adapters_for(config(socket_path=None))["codex"].queued(THREAD_ID))

    def test_update_and_delete_report_whether_the_entry_was_still_there(self):
        rpc = FakeQueueRpc(self.entries(2))
        with patch("session_dns.adapters.codex.AppServerRpc", rpc):
            self.assertTrue(self.codex.queue_update(THREAD_ID, "q1", "new text"))
            self.assertEqual(rpc.entries[0]["input"], [{"type": "text", "text": "new text"}])
            self.assertEqual(rpc.calls[-1][1], {"threadId": THREAD_ID, "queuedSubmissionId": "q1",
                                                "input": [{"type": "text", "text": "new text"}]})
            self.assertTrue(self.codex.queue_delete(THREAD_ID, "q1"))
            # Gone already: the update is refused with -32600, the delete says deleted: false.
            self.assertFalse(self.codex.queue_update(THREAD_ID, "q1", "again"))
            self.assertFalse(self.codex.queue_delete(THREAD_ID, "q1"))
            self.assertFalse(self.codex.queue_update(THREAD_ID, "q2", "  "))


class AgyProbeTests(unittest.TestCase):
    def test_uses_documented_loopback_api_and_ignores_proxy(self):
        calls = queue.Queue()

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                calls.put((self.path, self.headers, json.loads(body)))
                payload = json.dumps({
                    "id": THREAD_ID, "state": {"runState": "RUN_STATE_CANCELLING"},
                }).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        with http.server.HTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = threading.Thread(target=server.handle_request, daemon=True)
            worker.start()
            port = server.server_port
            with patch.dict(os.environ, {"http_proxy": "http://127.0.0.1:1", "no_proxy": ""}):
                probe = adapters_for(config(agy_address=f"127.0.0.1:{port}", agy_token="test-token"))[
                    "agy"
                ].probe(THREAD_ID)
            worker.join(4)
        self.assertEqual(probe["state"], "live:running")
        self.assertIn("cancelling", probe["reason"])
        path, headers, body = calls.get_nowait()
        self.assertEqual(path, "/product.v1.ConversationService/GetConversation")
        self.assertEqual(headers["x-antigravity-csrf-token"], "test-token")
        self.assertEqual(headers["Connect-Protocol-Version"], "1")
        self.assertEqual(body, {"conversationId": THREAD_ID})

    @patch("session_dns.adapters.agy.http.client.HTTPConnection")
    def test_does_not_follow_redirects_or_contact_remote_address(self, connection):
        adapter = adapters_for(config(agy_address="example.com:80", agy_token="test-token"))["agy"]
        self.assertEqual(adapter.probe(THREAD_ID)["state"], "unknown")
        connection.assert_not_called()

        connection.return_value.getresponse.return_value.status = 302
        adapter = adapters_for(config(agy_address="127.0.0.1:80", agy_token="test-token"))["agy"]
        self.assertEqual(adapter.probe(THREAD_ID)["state"], "unknown")
        connection.assert_called_once_with("127.0.0.1", 80, timeout=3)
        connection.return_value.request.assert_called_once()

    @patch("session_dns.adapters.agy.http.client.HTTPConnection")
    def test_localhost_falls_back_to_ipv6_loopback_and_handles_404(self, connection):
        fail_conn = unittest.mock.MagicMock()
        fail_conn.request.side_effect = ConnectionRefusedError()
        ok_conn = unittest.mock.MagicMock()
        ok_resp = ok_conn.getresponse.return_value
        ok_resp.status = 404
        ok_resp.read.return_value = json.dumps({"code": "not_found"}).encode()
        connection.side_effect = [fail_conn, ok_conn]
        adapter = adapters_for(config(agy_address="localhost:61044", agy_token="t"))["agy"]
        probe = adapter.probe(THREAD_ID)
        self.assertEqual(probe["state"], "offline")
        self.assertEqual(connection.call_args_list[0].args, ("127.0.0.1", 61044))
        self.assertEqual(connection.call_args_list[1].args, ("::1", 61044))


if __name__ == "__main__":
    unittest.main()
