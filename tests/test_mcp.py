import http.client
import io
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

WORKSPACE = Path(__file__).resolve().parents[1]


def _alive(pid):
    """Whether a process is still running (a zombie is not)."""
    if os.name == "nt":
        return portable.alive(pid)
    try:
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    except OSError:
        return False
    return bool(state) and not state.startswith("Z")
sys.path.insert(0, str(WORKSPACE / "src"))

from session_dns import mcp, portable  # noqa: E402
from session_dns.models import Error  # noqa: E402

CALLER = "codex:10000000-0000-0000-0000-000000000000"
OTHER = "claude:20000000-0000-0000-0000-000000000000"

# Stands in for session-dns: prints what it was given, and exits as the first word asks.
ECHO = '''\
import json, os, sys, time
argv = sys.argv[1:]
words = [w for w in argv if not w.startswith("-")]
if "family" in words:
    import subprocess
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    with open("family.pid", "w") as record:
        record.write(str(child.pid))
if "sleep" in words or "family" in words:
    time.sleep(30)
print(json.dumps({"argv": argv, "stdin": sys.stdin.read(), "cwd": os.getcwd(),
                  "codex": os.environ.get("CODEX_THREAD_ID"), "db": os.environ.get("SESSION_DNS_DB")}))
if "warn" in words:
    print("Warning: look here", file=sys.stderr)
for word in words:
    if word.startswith("exit"):
        print("session-dns: refused: no", file=sys.stderr)
        sys.exit(int(word[4:]))
'''


def request(method, params=None, request_id=1):
    message = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


def call(name, arguments=None, **params):
    return request("tools/call", {"name": name, "arguments": arguments or {}, **params})


class CommandLines(unittest.TestCase):
    def test_each_tool_spells_one_command(self):
        cases = [
            ("whoami", {"live": True}, ["whoami", "--live"], None),
            ("check", {"brief": True, "id": "abc"}, ["check", "--brief", "--id=abc"], None),
            ("send", {"to": "room/a", "text": "-rf\nline two", "kind": "note"},
             ["send", "--kind=note", "--", "room/a", "-"], "-rf\nline two"),
            ("send", {"to": "room/a", "text": "go", "wait": True}, ["send", "--wait", "--", "room/a", "-"], "go"),
            ("ask", {"to": "room/a", "question": "which?", "timeout": 30},
             ["ask", "--timeout=30", "--", "room/a", "-"], "which?"),
            ("ask", {"dispatch": "d1"}, ["ask", "--dispatch=d1"], None),
            ("reply", {"id": "m1", "text": "yes"}, ["reply", "--", "m1", "-"], "yes"),
            ("report", {"summary": "--all done", "handoff": "next", "to": "room/lead"},
             ["report", "--done=--all done", "--handoff=next", "--to=room/lead"], None),
            ("report", {"summary": "no access", "failed": True}, ["report", "--failed=no access"], None),
            ("read", {"ref": "room/a", "outline": True}, ["read", "--outline", "--", "room/a"], None),
            ("read", {"ref": "lab:room/a", "from": 40, "count": 3},
             ["read", "--from=40", "--count=3", "--", "lab:room/a"], None),
            ("tree", {}, ["tree"], None),
            ("tree", {"root": "@room", "live": True}, ["tree", "--live", "--", "@room"], None),
            ("tree", {"all": True}, ["tree", "--all"], None),
            ("run", {"argv": ["spawn", "room/x", "--task-file", "-"], "stdin": "task"},
             ["spawn", "room/x", "--task-file", "-"], "task"),
        ]
        for tool, arguments, argv, stdin in cases:
            with self.subTest(tool=tool, arguments=arguments):
                self.assertEqual(mcp.command_line(tool, arguments), (argv, stdin))

    def test_bad_arguments_are_refused_before_anything_runs(self):
        for tool, arguments in [
            ("send", {"to": "room/a"}), ("send", {"to": "", "text": "x"}), ("send", {"to": "-", "text": "x"}),
            ("reply", {"id": "m1", "text": "  "}), ("read", {"ref": 3}), ("check", {"id": ["x"]}),
            ("run", {"argv": []}), ("run", {"argv": "version"}), ("run", {"argv": ["a", 1]}),
            ("run", {"argv": ["version"], "stdin": 3}), ("nope", {}),
        ]:
            with self.subTest(tool=tool, arguments=arguments), self.assertRaises(Error):
                mcp.command_line(tool, arguments)

    def test_commands_that_are_not_served(self):
        for argv in (["mcp"], ["hook", "claude-stop"], ["late-notice", "x"], ["mcp", "--json", "--listen", "x:1"],
                     ["tree", "--watch"], ["tree", "--watch=5"], ["status", "--db", "/x"], ["status", "--db=/x"],
                     ["status", "--host=other"],
                     # `on` hands its words to the same command on another machine.
                     ["on", "lab", "--", "tree", "--watch"], ["on", "lab", "--", "status", "--db=/x"]):
            with self.subTest(argv=argv), self.assertRaises(Error) as raised:
                mcp.admit(argv)
            self.assertEqual(raised.exception.code, "not_served")
        # After `--` the words of any other command are its arguments, such as a message.
        self.assertEqual(mcp.admit(["send", "--", "room/a", "--db"]), "send")

    def test_the_command_comes_first(self):
        """The parser can take a word as an option's value, so only the first word says which command runs."""
        for argv in (["--json", "status"], ["--self", "status", "nudge", "codex:abc"], ["--self=agy:x", "tree"],
                     ["--db", "/x", "status"], ["-h", "status"], ["tree\0", "x"], ["send", "a\0b"]):
            with self.subTest(argv=argv), self.assertRaises(Error) as raised:
                mcp.admit(argv)
            self.assertEqual(raised.exception.code, "invalid_argument")
        for argv in ([], ["--help"], ["-h"]):
            self.assertIsNone(mcp.admit(argv, read_only=True))

    def test_read_only_admits_only_commands_that_read(self):
        for argv in (["read", "--", "room/a"], ["tree", "--live"], ["group", "list"], ["group", "show", "room"],
                     ["machine", "list"], ["on", "lab", "--", "status"], ["digest", "@room", "--json"],
                     ["status", "--self", "agy:x"]):
            with self.subTest(argv=argv):
                mcp.admit(argv, read_only=True)
        for argv in (["send", "--", "room/a", "-"], ["spawn", "room/x"], ["check"], ["reply", "--", "m", "-"],
                     ["group", "create", "room"], ["group"], ["machine", "add", "lab"], ["join", "room/a", "self"],
                     ["open", "room/a"], ["mark-read", "room/a"], ["leave", "--json"], ["wait", "room/a"],
                     # A word after an option is that option's value to the parser, not the subcommand.
                     ["group", "--self", "list", "create", "evil"], ["group", "--self", "show", "archive", "evil"],
                     ["machine", "--self", "list", "add", "lab", "--ssh", "localhost"],
                     # Reading commands with an option that writes a file, here or on the other machine.
                     ["digest", "@room", "--out", "/etc/x"], ["digest", "@room", "--out=/etc/x"],
                     ["on", "lab", "--", "digest", "@room", "--out", "x"]):
            with self.subTest(argv=argv), self.assertRaises(Error) as raised:
                mcp.admit(argv, read_only=True)
            self.assertEqual(raised.exception.code, "read_only")

    def test_a_waiting_command_gets_a_deadline_inside_the_call(self):
        def bound(argv, limit=90):
            return mcp.bound(argv, limit, mcp.admit(argv))

        self.assertEqual(bound(["ask", "--", "room/a", "-"]), ["ask", "--timeout=90", "--", "room/a", "-"])
        self.assertEqual(bound(["ask", "--self", "codex:x", "--", "room/a", "-"]),
                         ["ask", "--self", "codex:x", "--timeout=90", "--", "room/a", "-"])
        self.assertEqual(bound(["wait", "room/a", "--timeout", "1800"]), ["wait", "room/a", "--timeout=90"])
        self.assertEqual(bound(["wait", "room/a", "--timeout=1800", "--any"]),
                         ["wait", "room/a", "--any", "--timeout=90"])
        self.assertEqual(bound(["send", "--wait", "--", "room/a", "-"]),
                         ["send", "--wait", "--timeout=90", "--", "room/a", "-"])
        # Already inside, not waiting, or not a number: unchanged.
        for argv in (["wait", "room/a", "--timeout=30"], ["send", "--", "room/a", "-"], ["status"],
                     ["wait", "room/a", "--timeout=soon"], ["send", "--", "room/a", "--wait"]):
            with self.subTest(argv=argv):
                self.assertEqual(bound(argv), argv)


class Served(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.echo = self.root / "echo.py"
        self.echo.write_text(ECHO, encoding="utf-8")

    def runner(self, **options):
        options.setdefault("env", {**os.environ, "CODEX_THREAD_ID": "started-me"})
        return mcp.Runner(command=[sys.executable, str(self.echo)], **options)

    def result(self, runner, message, caller=None):
        return mcp.handle(runner, message, caller)["result"]

    def echoed(self, runner, message, caller=None):
        result = self.result(runner, message, caller)
        self.assertFalse(result["isError"], result)
        return json.loads(result["content"][0]["text"].splitlines()[0])


class Protocol(Served):
    def test_handshake_of_the_earlier_versions(self):
        runner = self.runner()
        result = self.result(runner, request("initialize", {"protocolVersion": "2025-06-18"}))
        self.assertEqual(result["protocolVersion"], "2025-06-18")
        self.assertEqual(result["capabilities"], {"tools": {"listChanged": False}})
        self.assertIn("check", result["instructions"])
        self.assertNotIn("resultType", result)
        # An unknown or newer version is answered with the newest version that still has a handshake.
        for asked in ("1999-01-01", "2026-07-28", None):
            self.assertEqual(self.result(runner, request("initialize", {"protocolVersion": asked}))
                             ["protocolVersion"], "2025-11-25")
        self.assertIsNone(mcp.handle(runner, {"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertEqual(self.result(runner, request("ping")), {})

    def test_requests_without_a_handshake(self):
        runner = self.runner()
        meta = {"_meta": {mcp.META_VERSION: "2026-07-28"}}
        found = self.result(runner, request("server/discover", meta))
        self.assertEqual(found["resultType"], "complete")
        self.assertEqual(found["supportedVersions"][0], "2026-07-28")
        self.assertEqual(found["_meta"][mcp.META_SERVER]["name"], "session-dns")
        self.assertEqual((found["ttlMs"] > 0, found["cacheScope"]), (True, "public"))
        listed = self.result(runner, request("tools/list", meta))
        self.assertEqual((listed["resultType"], listed["cacheScope"]), ("complete", "public"))
        called = self.result(runner, call("run", {"argv": ["version"]}, **meta))
        self.assertEqual((called["resultType"], called["isError"]), ("complete", False))
        refused = mcp.handle(runner, request("tools/list", {"_meta": {mcp.META_VERSION: "1999-01-01"}}))["error"]
        self.assertEqual(refused["code"], -32022)
        self.assertEqual(refused["data"]["requested"], "1999-01-01")
        self.assertIn("2026-07-28", refused["data"]["supported"])

    def test_tools_are_listed_with_schemas(self):
        tools = self.result(self.runner(), request("tools/list"))["tools"]
        self.assertEqual([tool["name"] for tool in tools],
                         ["whoami", "check", "send", "ask", "reply", "report", "read", "tree", "run"])
        for tool in tools:
            schema = tool["inputSchema"]
            self.assertEqual(schema["type"], "object")
            self.assertIn("self", schema["properties"])
            self.assertTrue(set(schema["required"]) <= set(schema["properties"]))
        self.assertEqual([tool["name"] for tool in tools if tool["annotations"]["readOnlyHint"]],
                         ["whoami", "read", "tree"])
        # The whole surface stays small: it is in a session's context whether or not it is used.
        self.assertLess(len(json.dumps(tools)), 8000)

    def test_protocol_errors(self):
        runner = self.runner()
        self.assertEqual(mcp.handle(runner, request("resources/list"))["error"]["code"], -32601)
        self.assertEqual(mcp.handle(runner, call("nope"))["error"]["code"], -32602)
        self.assertEqual(mcp.handle(runner, ["not", "an", "object"])["error"]["code"], -32600)
        self.assertEqual(mcp.handle(runner, {"jsonrpc": "1.0", "id": 1, "method": "ping"})["error"]["code"], -32600)
        self.assertIsNone(mcp.handle(runner, {"jsonrpc": "2.0", "id": 1, "result": {}}))


class Calls(Served):
    def test_text_goes_in_on_standard_input(self):
        seen = self.echoed(self.runner(), call("send", {"to": "room/a", "text": "$(rm -rf) 'quoted'\n--flag"}))
        self.assertEqual(seen["argv"], ["send", "--", "room/a", "-"])
        self.assertEqual(seen["stdin"], "$(rm -rf) 'quoted'\n--flag")

    def test_who_is_calling(self):
        # A server started for one session answers for it: the variables it was started with stay.
        trusted = self.runner(trust_env=True)
        self.assertEqual(self.echoed(trusted, call("whoami"))["codex"], "started-me")
        # A shared server drops them, and each call says who it is, most specific first.
        shared = self.runner(self_ref="app:board")
        self.assertIsNone(self.echoed(shared, call("whoami"))["codex"])
        self.assertEqual(self.echoed(shared, call("whoami"))["argv"], ["whoami", "--self=app:board"])
        self.assertEqual(self.echoed(shared, call("whoami"), caller=CALLER)["argv"], ["whoami", f"--self={CALLER}"])
        by_meta = call("whoami", _meta={mcp.META_SELF: OTHER})
        self.assertEqual(self.echoed(shared, by_meta, caller=CALLER)["argv"], ["whoami", f"--self={OTHER}"])
        by_argument = call("whoami", {"self": CALLER.upper().replace("CODEX", "codex")}, _meta={mcp.META_SELF: OTHER})
        self.assertEqual(self.echoed(shared, by_argument)["argv"], ["whoami", f"--self={CALLER}"])
        # --self inside argv is the caller's own choice and stays as written.
        own = call("run", {"argv": ["whoami", "--self", OTHER]})
        self.assertEqual(self.echoed(shared, own, caller=CALLER)["argv"], ["whoami", "--self", OTHER])
        # Codex names the calling thread in each call; a subagent's call carries the subagent's own thread.
        thread = "01A271CB-9949-7A72-999D-2C9F73188552"
        codex = {"threadId": thread, mcp.CODEX_META: {"thread_id": thread.lower()}}
        self.assertEqual(self.echoed(shared, call("whoami", _meta=codex), caller=OTHER)["argv"],
                         ["whoami", f"--self=codex:{thread.lower()}"])
        modern = {"threadId": thread, mcp.META_CLIENT: {"name": "codex-mcp-client"}}
        self.assertEqual(self.echoed(shared, call("whoami", _meta=modern))["argv"][1], f"--self=codex:{thread.lower()}")
        earlier = mcp.handle(shared, call("whoami", _meta={"threadId": thread}), client="codex-mcp-client")
        self.assertIn(f"--self=codex:{thread.lower()}", earlier["result"]["content"][0]["text"])
        conversation = "f4f49eb9-130e-4aa4-a81f-7f43b04472a2"
        agy = {mcp.AGY_CONVERSATION: conversation, "antigravity.google/root_conversation_id": "root"}
        self.assertEqual(self.echoed(shared, call("whoami", _meta=agy))["argv"], ["whoami", f"--self=agy:{conversation}"])
        # The same field from any other client is not an identity.
        for meta in ({"threadId": thread}, {"threadId": thread, mcp.META_CLIENT: {"name": "claude-code"}},
                     {"threadId": "not a thread", mcp.CODEX_META: {}}):
            self.assertEqual(self.echoed(shared, call("whoami", _meta=meta))["argv"], ["whoami", "--self=app:board"])
        nobody = self.runner()
        self.assertEqual(self.echoed(nobody, call("whoami"))["argv"], ["whoami"])
        bad = self.result(shared, call("whoami", {"self": "nobody"}))
        self.assertTrue(bad["isError"])
        self.assertIn("invalid_target", bad["content"][0]["text"])

    def test_failures_come_back_as_tool_errors_with_the_command_s_words(self):
        runner = self.runner()
        failed = self.result(runner, call("run", {"argv": ["exit1"]}))
        self.assertTrue(failed["isError"])
        text = failed["content"][0]["text"]
        self.assertTrue(text.startswith("session-dns: refused: no"), text)
        self.assertTrue(text.endswith("(exit 1)"), text)
        # `ask` answers "no reply yet" with exit 3 and above: an outcome, not a failed call.
        pending = self.result(runner, call("run", {"argv": ["exit3"]}))
        self.assertFalse(pending["isError"])
        self.assertTrue(pending["content"][0]["text"].endswith("(exit 3)"))
        warned = self.result(runner, call("run", {"argv": ["warn"]}))
        self.assertFalse(warned["isError"])
        self.assertTrue(warned["content"][0]["text"].endswith("Warning: look here"))
        for arguments, code in (({"argv": ["mcp"]}, "not_served"), ({"argv": ["version"], "cwd": "relative"},
                                                                    "invalid_argument")):
            refused = self.result(runner, call("run", arguments))
            self.assertTrue(refused["isError"])
            self.assertIn(code, refused["content"][0]["text"])

    def test_a_call_ends_at_its_deadline(self):
        runner = self.runner(call_timeout=1)
        late = self.result(runner, call("run", {"argv": ["sleep"]}))
        self.assertTrue(late["isError"])
        self.assertIn("call_timeout", late["content"][0]["text"])
        self.assertIn("dispatches", late["content"][0]["text"])
        # What the command had started goes with it.
        runner = self.runner(call_timeout=1, cwd=str(self.root))
        started = time.monotonic()
        self.assertIn("call_timeout", self.result(runner, call("run", {"argv": ["family"]}))["content"][0]["text"])
        self.assertLess(time.monotonic() - started, 1 + 2 * mcp._STOP_PATIENCE)
        child = int((self.root / "family.pid").read_text())
        for _ in range(50):
            if not portable.alive(child):
                break
            time.sleep(0.1)
        else:
            self.fail("the command's child outlived the call")

    def test_arguments_that_cannot_be_passed_on(self):
        runner = self.runner()
        for name, arguments, code in (
                ("send", {"to": "a\0b", "text": "x"}, "invalid_argument"),
                ("send", {"to": "room/a", "text": "x\0y"}, "invalid_argument"),
                ("run", {"argv": ["status", "x\0"]}, "invalid_argument"),
                # A misspelt argument is said, not dropped.
                ("send", {"to": "room/a", "text": "x", "kindd": "note"}, "invalid_argument"),
                ("whoami", {"argv": ["status"]}, "invalid_argument"),
                ("run", {"argv": ["--json", "status"]}, "invalid_argument")):
            with self.subTest(arguments=arguments):
                refused = self.result(runner, call(name, arguments))
                self.assertTrue(refused["isError"])
                self.assertIn(code, refused["content"][0]["text"])
        self.assertIn("kindd", self.result(runner, call("send", {"to": "a", "text": "x", "kindd": 1}))
                      ["content"][0]["text"])

    def test_waits_are_bounded_and_cwd_is_honoured(self):
        runner = self.runner(call_timeout=100)
        self.assertEqual(self.echoed(runner, call("ask", {"to": "room/a", "question": "q", "timeout": 3600}))["argv"],
                         ["ask", "--timeout=90", "--", "room/a", "-"])
        self.assertEqual(self.echoed(self.runner(), call("run", {"argv": ["wait", "room/a"]}))["argv"],
                         ["wait", "room/a", f"--timeout={mcp.DEFAULT_CALL_TIMEOUT - 10}"])
        self.assertEqual(self.echoed(runner, call("run", {"argv": ["status"], "cwd": str(self.root)}))["cwd"],
                         str(self.root))

    def test_read_only_server(self):
        runner = self.runner(read_only=True)
        self.assertEqual([tool["name"] for tool in runner.tools()], ["whoami", "read", "tree", "run"])
        self.assertEqual(self.echoed(runner, call("read", {"ref": "room/a"}))["argv"], ["read", "--", "room/a"])
        for message in (call("send", {"to": "room/a", "text": "x"}), call("check"),
                        call("run", {"argv": ["spawn", "room/x"]})):
            refused = self.result(runner, message)
            self.assertTrue(refused["isError"])
            self.assertIn("read_only", refused["content"][0]["text"])

    def test_long_output_is_cut_with_a_note(self):
        self.echo.write_text("print('x' * 200000)", encoding="utf-8")
        text = self.result(self.runner(), call("run", {"argv": ["version"]}))["content"][0]["text"]
        self.assertLess(len(text), mcp.MAX_OUTPUT + 200)
        self.assertIn("[cut at", text)


class Stdio(Served):
    def test_lines_in_lines_out(self):
        thread = "01a271cb-9949-7a72-999d-2c9f73188552"
        lines = [request("initialize", {"protocolVersion": "2025-03-26", "clientInfo": {"name": "codex-mcp-client"}}, 1),
                 {"jsonrpc": "2.0", "method": "notifications/initialized"},
                 {**call("run", {"argv": ["version"]}, _meta={"threadId": thread}), "id": 2},
                 request("ping", None, 3)]
        source = io.BytesIO(b"".join(json.dumps(line).encode() + b"\n" for line in lines) + b"\n{broken\n")
        sink = io.BytesIO()
        self.assertEqual(mcp.serve_stdio(self.runner(), source, sink), 0)
        replies = [json.loads(line) for line in sink.getvalue().splitlines()]
        self.assertEqual(sorted(str(reply.get("id")) for reply in replies), ["1", "2", "3", "None"])
        by_id = {reply.get("id"): reply for reply in replies}
        self.assertEqual(by_id[None]["error"]["code"], -32700)
        # The client named itself once, in initialize; its later calls are read as that client's.
        self.assertEqual(json.loads(by_id[2]["result"]["content"][0]["text"])["argv"],
                         ["version", f"--self=codex:{thread}"])
        # The child never reads the server's own input.
        self.assertEqual(json.loads(by_id[2]["result"]["content"][0]["text"])["stdin"], "")


@unittest.skipIf(os.name == "nt", "the HTTP server is not offered on Windows, which has no token file "
                 "(test_windows.TokenTests)")
class Http(Served):
    def setUp(self):
        super().setUp()
        self.token_file = self.root / "state" / "mcp-token"
        self.token = mcp.read_token(self.token_file)
        self.log = []
        self.server = mcp.make_http_server(self.runner(), "127.0.0.1", 0, self.token, ["box.tailnet.example"],
                                           log=self.log.append)
        self.port = self.server.server_address[1]
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def post(self, body, headers=None, token=True, path="/mcp", method="POST"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        sent = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if token:
            sent["Authorization"] = f"Bearer {self.token if token is True else token}"
        sent.update(headers or {})
        asked = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=None if method == "GET" else data,
                                       headers=sent, method=method)
        try:
            with urllib.request.urlopen(asked, timeout=30) as answer:
                raw = answer.read()
                return answer.status, json.loads(raw) if raw else None
        except urllib.error.HTTPError as error:
            raw = error.read()
            return error.code, json.loads(raw) if raw else None

    def test_token_file(self):
        self.assertEqual(stat.S_IMODE(self.token_file.stat().st_mode), 0o600)
        self.assertGreaterEqual(len(self.token), 32)
        self.assertEqual(mcp.read_token(self.token_file), self.token)
        self.token_file.chmod(0o644)
        with self.assertRaises(Error) as raised:
            mcp.read_token(self.token_file)
        self.assertEqual(raised.exception.code, "token_exposed")
        short = self.root / "short"
        short.write_text("abc\n")
        short.chmod(0o600)
        with self.assertRaises(Error) as raised:
            mcp.read_token(short)
        self.assertEqual(raised.exception.code, "token_short")
        with self.assertRaises(Error):
            mcp.read_token(self.root / "absent", create=False)

    def test_a_call_over_http(self):
        status, body = self.post(request("initialize", {"protocolVersion": "2025-06-18"}))
        self.assertEqual((status, body["result"]["protocolVersion"]), (200, "2025-06-18"))
        self.assertEqual(self.post({"jsonrpc": "2.0", "method": "notifications/initialized"}), (202, None))
        status, body = self.post(call("send", {"to": "room/a", "text": "hello"}), {mcp.SELF_HEADER: CALLER})
        self.assertEqual(status, 200)
        seen = json.loads(body["result"]["content"][0]["text"])
        self.assertEqual((seen["argv"], seen["stdin"], seen["codex"]),
                         (["send", f"--self={CALLER}", "--", "room/a", "-"], "hello", None))
        # The log names the tool and never the text.
        self.assertTrue(any("tools/call send" in line for line in self.log), self.log)
        self.assertFalse(any("hello" in line for line in self.log), self.log)
        # One message a request: batches left the protocol in 2025-06-18.
        for batch in ([request("ping", None, 1), request("ping", None, 2)], []):
            status, body = self.post(batch)
            self.assertEqual((status, body["error"]["code"]), (400, -32600))

    def test_who_may_call(self):
        ping = request("ping")
        self.assertEqual(self.post(ping, token=False)[0], 401)
        self.assertEqual(self.post(ping, token="x" * 43)[0], 401)
        # A browser page reaching the port under its own name, or from its own origin, is turned away even
        # with the token.
        self.assertEqual(self.post(ping, {"Host": "evil.example:80"})[0], 403)
        self.assertEqual(self.post(ping, {"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.post(ping, {"Origin": f"http://localhost:{self.port}"})[0], 200)
        self.assertEqual(self.post(ping, {"Host": "box.tailnet.example"})[0], 200)
        self.assertEqual(self.post(ping, {"Host": f"[::1]:{self.port}"})[0], 200)

    def test_other_requests(self):
        self.assertEqual(self.post(None, path="/healthz", method="GET", token=False), (200, {"ok": True}))
        # A page under its own name cannot tell that the service is here.
        self.assertEqual(self.post(None, {"Host": "evil.example"}, path="/healthz", method="GET", token=False)[0], 403)
        self.assertEqual(self.post(None, method="GET")[0], 405)
        self.assertEqual(self.post(request("ping"), method="DELETE")[0], 405)
        self.assertEqual(self.post(request("ping"), path="/other")[0], 404)
        status, body = self.post(b"{broken")
        self.assertEqual((status, body["error"]["code"]), (400, -32700))
        # A body over the limit is refused from its declared length, before any of it is read.
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        self.addCleanup(connection.close)
        connection.putrequest("POST", "/mcp")
        connection.putheader("Authorization", f"Bearer {self.token}")
        connection.putheader("Content-Length", str(mcp.MAX_BODY + 1))
        connection.endheaders()
        answer = connection.getresponse()
        self.assertEqual((answer.status, answer.getheader("Connection")), (413, "close"))
        # Earlier versions answer an unknown method inside a 200.
        status, body = self.post(request("resources/list"))
        self.assertEqual((status, body["error"]["code"]), (200, -32601))

    def test_headers_of_the_version_without_a_handshake(self):
        version = "2026-07-28"
        meta = {"_meta": {mcp.META_VERSION: version}}
        headers = {"MCP-Protocol-Version": version, "Mcp-Method": "tools/call", "Mcp-Name": "run"}
        status, body = self.post(call("run", {"argv": ["version"]}, **meta), headers)
        self.assertEqual((status, body["result"]["resultType"]), (200, "complete"))
        for changed, body_meta in (({"Mcp-Method": "tools/list"}, meta), ({"Mcp-Name": "send"}, meta),
                                   ({}, {"_meta": {mcp.META_VERSION: "2025-11-25"}}), ({}, {})):
            status, body = self.post(call("run", {"argv": ["version"]}, **body_meta), {**headers, **changed})
            self.assertEqual((status, body["error"]["code"]), (400, -32020), (changed, body_meta))
        # A body of this version needs the headers, whatever the header says or omits.
        for sent in ({}, {"MCP-Protocol-Version": "2025-06-18"}):
            status, body = self.post(call("run", {"argv": ["version"]}, **meta), sent)
            self.assertEqual((status, body["error"]["code"]), (400, -32020), sent)
        missing = dict(headers)
        del missing["Mcp-Name"]
        self.assertEqual(self.post(call("run", {"argv": ["version"]}, **meta), missing)[0], 400)
        status, body = self.post(request("tools/list", meta), {"MCP-Protocol-Version": "1999-01-01"})
        self.assertEqual((status, body["error"]["code"]), (400, -32022))
        status, body = self.post(request("resources/list", meta),
                                 {"MCP-Protocol-Version": version, "Mcp-Method": "resources/list"})
        self.assertEqual((status, body["error"]["code"]), (404, -32601))


class SlowClients(Served):
    def test_a_silent_connection_is_dropped(self):
        with mock.patch.object(mcp, "_SOCKET_TIMEOUT", 0.5):
            server = mcp.make_http_server(self.runner(), "127.0.0.1", 0, "t" * 43)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with socket.create_connection(("127.0.0.1", server.server_address[1]), timeout=10) as held:
            held.sendall(b"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1\r\n")
            # No more arrives: the server closes instead of keeping a thread for it.
            self.assertEqual(held.recv(1024), b"")


class RealCommands(unittest.TestCase):
    """The tools against the real command line and a registry of their own."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        env = {key: value for key, value in os.environ.items()
               if not key.startswith("SESSION_DNS_") and key not in mcp.identity.SELF_VARIABLES}
        env.update(SESSION_DNS_DB=str(root / "registry.sqlite3"), SESSION_DNS_HOST="here", SESSION_DNS_HOSTS="",
                   PYTHONDONTWRITEBYTECODE="1")
        self.runner = mcp.Runner(env=env, cwd=str(root))
        self.root = root

    def call(self, name, arguments, caller=None, failed=False):
        result = mcp.handle(self.runner, call(name, arguments), caller)["result"]
        self.assertEqual(result["isError"], failed, result)
        return result["content"][0]["text"]

    def test_a_read_only_server_changes_nothing(self):
        """The shapes that once slipped past the read-only check, against the real parser."""
        self.call("run", {"argv": ["group", "create", "room", "--scope", str(self.root)]})
        target = self.root / "kept.md"
        target.write_text("kept", encoding="utf-8")
        reader = mcp.Runner(env=self.runner.env, cwd=str(self.root), read_only=True)
        for argv in (["group", "--self", "list", "create", "evil", "--scope", str(self.root)],
                     ["group", "--self", "show", "archive", "room"],
                     ["machine", "--self", "list", "add", "lab", "--ssh", "localhost"],
                     ["--self", "status", "machine", "add", "lab", "--ssh", "localhost"],
                     ["digest", "@room", "--no-git", "--no-live", "--out", str(target)]):
            with self.subTest(argv=argv):
                result = mcp.handle(reader, call("run", {"argv": argv}))["result"]
                self.assertTrue(result["isError"], result)
        self.assertEqual(target.read_text(encoding="utf-8"), "kept")
        self.assertIn("room", self.call("run", {"argv": ["group", "list"]}))
        self.assertNotIn("evil", self.call("run", {"argv": ["group", "list", "--archived"]}))
        self.assertEqual(self.call("run", {"argv": ["machine", "list"]}), "No machines")
        # The same server still reads.
        self.assertIn("room", mcp.handle(reader, call("run", {"argv": ["group", "list"]}))["result"]["content"][0]["text"])

    def test_one_call_without_a_server(self):
        """`mcp tools` and `mcp call`: what a host that registers the tools itself (the DSH plugin) runs."""
        def once(*words, stdin=""):
            done = subprocess.run([sys.executable, str(WORKSPACE / "bin/session-dns"), "mcp", *words],
                                  env={**self.runner.env, "CODEX_THREAD_ID": "someone-else"}, input=stdin,
                                  capture_output=True, text=True, timeout=60)
            return done.returncode, done.stdout, done.stderr

        code, out, _ = once("tools")
        listed = json.loads(out)
        self.assertEqual((code, [tool["name"] for tool in listed["tools"]]), (0, [tool["name"] for tool in mcp.TOOLS]))
        self.assertIn("session-dns", listed["instructions"])
        code, out, _ = once("tools", "--read-only")
        self.assertEqual([tool["name"] for tool in json.loads(out)["tools"]], ["whoami", "read", "tree", "run"])
        # The named caller, not the session variable the host process carries.
        dsh = "dsh:session-10000000-0000-4000-8000-00000000000a"
        code, out, _ = once("call", "whoami", "--self", dsh)
        self.assertEqual((code, json.loads(out)["isError"]), (0, False))
        self.assertTrue(json.loads(out)["text"].startswith(f"Self: {dsh} | in no room"), out)
        code, out, _ = once("call", "run", "--self", dsh, stdin=json.dumps({"argv": ["mcp"]}))
        self.assertEqual((code, json.loads(out)["isError"]), (0, True))
        self.assertIn("not_served", json.loads(out)["text"])
        code, out, _ = once("call", "send", "--read-only", "--self", dsh, stdin='{"to": "a", "text": "x"}')
        self.assertIn("read_only", json.loads(out)["text"])
        # The host named the caller, so the call's own arguments cannot name another.
        other = "codex:10000000-0000-4000-8000-00000000000b"
        for stdin in (json.dumps({"self": other}), json.dumps({"self": dsh})):
            code, out, _ = once("call", "whoami", "--self", dsh, stdin=stdin)
            self.assertEqual((code, json.loads(out)["isError"]), (0, True), out)
            self.assertIn("named by the host", json.loads(out)["text"])
        for argv in (["whoami", "--self", other], ["whoami", f"--self={other}"]):
            code, out, _ = once("call", "run", "--self", dsh, stdin=json.dumps({"argv": argv}))
            self.assertIn("named by the host", json.loads(out)["text"], out)
        # Without --self the call is an ordinary one and may name its caller.
        code, out, _ = once("call", "whoami", "--identity", "none", stdin=json.dumps({"self": other}))
        self.assertTrue(json.loads(out)["text"].startswith(f"Self: {other} | in no room"), out)
        for words, stdin in ((("call",), ""), (("tools", "send"), ""), (("call", "nothing"), ""),
                             (("--read-only", "call", "whoami"), ""), (("--read-only", "tools"), ""),
                             (("call", "whoami"), "{not json"), (("call", "whoami", "--listen", "127.0.0.1:0"), "")):
            code, out, err = once(*words, stdin=stdin)
            self.assertEqual((code, out), (1, ""), (words, err))
            self.assertNotIn("Traceback", err)

    def test_a_call_that_is_ended_takes_its_command_with_it(self):
        """The host cancels a call by ending `mcp call`; the command it started must not run on."""
        with tempfile.TemporaryDirectory() as raw:
            started, survived = Path(raw) / "started", Path(raw) / "survived"
            command = ("import os, subprocess, sys, time\n"
                       "helper = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                       f"open({str(started)!r}, 'w').write(f'{{os.getpid()}} {{helper.pid}}')\n"
                       "try:\n    time.sleep(8)\nexcept KeyboardInterrupt:\n    time.sleep(8)\n"
                       f"open({str(survived)!r}, 'w').write('x')\n")
            script = ("import io, sys\n"
                      "from session_dns import mcp\n"
                      f"runner = mcp.Runner(command=[sys.executable, '-c', {command!r}], call_timeout=60)\n"
                      "sys.exit(mcp._once(runner, 'call', 'whoami', source=io.StringIO('{}')))\n")
            caller = subprocess.Popen([sys.executable, "-c", script], env={**self.runner.env, "PYTHONPATH": str(WORKSPACE / "src")},
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                deadline = time.monotonic() + 30
                while not started.exists() or not started.read_text().strip().count(" "):
                    self.assertLess(time.monotonic(), deadline, "the command never started")
                    time.sleep(0.05)
                pids = [int(word) for word in started.read_text().split()]
                caller.send_signal(signal.SIGTERM)
                # The command ignores the interrupt, so it and its helper are killed after the grace period. Windows
                # ends the caller at once (TerminateProcess, exit 1), and the job that ends with it takes them.
                self.assertEqual(caller.wait(timeout=30), 1 if os.name == "nt" else 128 + signal.SIGTERM)
            finally:
                caller.kill()
                caller.communicate()
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and any(_alive(pid) for pid in pids):
                time.sleep(0.1)
            self.assertEqual([pid for pid in pids if _alive(pid)], [])
            self.assertFalse(survived.exists())

    def test_mcp_after_a_global_option_is_a_usage_error(self):
        done = subprocess.run([sys.executable, str(WORKSPACE / "bin/session-dns"), "--json", "mcp"],
                              env=self.runner.env, capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, json.loads(done.stdout)["error"]["code"]), (2, "usage_error"))
        self.assertNotIn("Traceback", done.stderr)

    def test_a_note_and_its_reply(self):
        self.call("run", {"argv": ["group", "create", "room", "--scope", str(self.root)]})
        self.assertIn(f"Self: {CALLER} | in no room", self.call("whoami", {}, caller=CALLER))
        self.call("run", {"argv": ["join", "room/lead", "self"]}, caller=CALLER)
        self.call("run", {"argv": ["join", "room/helper", "self"]}, caller=OTHER)
        self.assertIn("room/lead", self.call("whoami", {}, caller=CALLER))
        self.assertIn("missing_self", self.call("whoami", {}, failed=True))
        sent = self.call("send", {"to": "helper", "text": "Main is merged.\n--no answer needed", "kind": "note"},
                         caller=CALLER)
        self.assertIn("stored", sent)
        mail = self.call("check", {}, caller=OTHER)
        self.assertIn("Main is merged.\n--no answer needed", mail)
        self.assertIn("room/helper", self.call("tree", {"root": "@room"}))
        self.assertIn("mcp", self.call("run", {"argv": ["version"]}))
        self.assertIn("usage: session-dns send", self.call("run", {"argv": ["send", "--help"]}))
        self.assertIn("usage_error", self.call("run", {"argv": ["send"]}, failed=True))


if __name__ == "__main__":
    unittest.main()
