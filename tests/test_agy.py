import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from session_dns import portable  # noqa: E402

from session_dns.adapters import adapters_for, agy
from session_dns.config import Config
from session_dns.models import Error


FAKE_AGY = '''\
import json, os, sys, time, uuid
from pathlib import Path

root = Path(os.environ["FAKE_AGY_ROOT"])
args = sys.argv[1:]
prompt = [arg[3:] for arg in args if arg.startswith("-p=")]
conversation = args[args.index("--conversation") + 1] if "--conversation" in args else None
started = time.time()
if os.environ.get("FAKE_AGY_FAIL"):
    print(json.dumps({"status": "ERROR", "error": "fake agy failure"}))
    sys.exit(1)
over_ssh = bool(os.environ.get("SSH_CLIENT") or os.environ.get("SSH_CONNECTION"))
# "ssh": a desktop machine, where agy inside an ssh login cannot find its sign-in; "always": no sign-in at all.
if os.environ.get("FAKE_AGY_AUTH") == "always" or (os.environ.get("FAKE_AGY_AUTH") == "ssh" and over_ssh):
    with (root / "auth-failures").open("a") as failures:
        print(json.dumps({"ssh": over_ssh}), file=failures)
    print(json.dumps({"status": "ERROR", "error": "authentication failed or timed out"}))
    sys.exit(1)
if conversation and not (root / "known" / conversation).exists():
    print(json.dumps({"status": "ERROR", "error": 'conversation "%s" not found' % conversation}))
    sys.exit(1)
conversation = conversation or str(uuid.uuid4())
(root / "known").mkdir(exist_ok=True)
(root / "known" / conversation).touch()
time.sleep(float(os.environ.get("FAKE_AGY_SLEEP") or 0))
with (root / "calls.jsonl").open("a") as calls:
    print(json.dumps({"argv": args, "cwd": os.getcwd(), "prompt": prompt, "start": started,
                      "end": time.time(), "ssh": over_ssh}), file=calls)
print("progress line that is not JSON")
print(json.dumps({"conversation_id": conversation, "status": "SUCCESS", "response": "reply to " + prompt[0]}))
'''


class AgyCase(unittest.TestCase):
    def setUp(self):
        parent = Path(os.environ.get("TMPDIR") or ROOT / "tmp")
        parent.mkdir(exist_ok=True)
        scratch = tempfile.TemporaryDirectory(prefix="agy-", dir=parent)
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.fake = self.root / "fake-agy"
        self.fake.mkdir()
        self.cwd = self.root / "project"
        self.cwd.mkdir()
        self.state = self.root / "state" / "agy"
        self.registry = self.root / "state" / "registry.sqlite3"
        self.executable = self.root / "bin" / "agy"
        self.executable.parent.mkdir()
        self.executable.write_text(f"#!{sys.executable}\n{FAKE_AGY}", encoding="utf-8")
        self.executable.chmod(0o700)
        env = patch.dict(os.environ, {"HOME": str(self.root / "home"), "USERPROFILE": str(self.root / "home"),
                                      "FAKE_AGY_ROOT": str(self.fake)})
        env.start()
        self.addCleanup(env.stop)
        for name in ("FAKE_AGY_FAIL", "FAKE_AGY_SLEEP", "FAKE_AGY_AUTH", "SESSION_DNS_AGY", "ANTIGRAVITY_LS_ADDRESS",
                     "ANTIGRAVITY_CSRF_TOKEN", *agy.SSH_VARIABLES):
            os.environ.pop(name, None)

    def calls(self):
        path = self.fake / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


class AgyAdapterTests(AgyCase):
    def setUp(self):
        super().setUp()
        self.adapter = self.build()

    def build(self, executable=None, **changes):
        config = Config(str(self.registry), "test", "/missing/view", "/missing/bridge", "/missing/sock",
                        agy=str(executable or self.executable), **changes)
        return adapters_for(config)["agy"]

    def settle(self, native, timeout=60):
        deadline = time.monotonic() + timeout
        while self.adapter.probe(native)["state"] == "live:running":
            self.assertLess(time.monotonic(), deadline, "the fake turn did not finish")
            time.sleep(0.05)

    def spawn(self, **options):
        return self.adapter.spawn(str(self.cwd), **options)

    def error(self, code, method, *args, **kwargs):
        with self.assertRaises(Error) as ctx:
            method(*args, **kwargs)
        self.assertEqual(ctx.exception.code, code)
        return ctx.exception

    def test_spawn_records_conversation_and_options(self):
        self.assertTrue(self.adapter.supports_spawn and self.adapter.supports_send and self.adapter.supports_probe)
        receipt = self.spawn(model="fake-model", effort="high", name="room/worker")
        native = receipt["threadId"]
        self.assertEqual(receipt, {"status": "created", "threadId": native, "model": "fake-model"})
        call, = self.calls()
        self.assertEqual(call["cwd"], str(self.cwd))
        argv = call["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], "fake-model")
        self.assertEqual(argv[argv.index("--effort") + 1], "high")
        self.assertNotIn("--conversation", argv)
        self.assertNotIn("-p", argv)
        self.assertEqual(argv[-1], "-p=" + call["prompt"][0])
        self.assertIn("session-dns", call["prompt"][0])
        self.assertIn('"room/worker"', call["prompt"][0])
        self.assertIn("READY", call["prompt"][0])
        record = self.state / f"{native}.json"
        self.assertEqual(json.loads(record.read_text()), {"cwd": str(self.cwd), "model": "fake-model", "effort": "high"})
        if os.name != "nt":  # Windows keeps no POSIX modes.
            self.assertEqual(stat.S_IMODE(record.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        self.assertEqual(self.adapter.probe(native)["state"], "live:idle")
        self.assertEqual(self.spawn()["status"], "created")
        self.assertNotIn("--model", self.calls()[-1]["argv"])

    def test_send_queues_while_the_turn_runs(self):
        native = self.spawn()["threadId"]
        os.environ["FAKE_AGY_SLEEP"] = "2"
        started = time.monotonic()
        text = "Do the task.\nSecond line with -p=tricky 'quotes' 例"
        receipt = self.adapter.send(native.upper(), text)
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual((receipt["status"], receipt["threadId"]), ("queued", native))
        self.assertNotEqual(receipt["queue_id"], receipt["clientUserMessageId"])
        self.assertEqual(self.adapter.probe(native)["state"], "live:running")
        self.settle(native)
        probe = self.adapter.probe(native)
        self.assertEqual((probe["state"], probe["source"]), ("live:idle", agy.CLI_SOURCE))
        call = self.calls()[-1]
        self.assertEqual(call["argv"][:2], ["--conversation", native])
        self.assertEqual(call["argv"][-1], "-p=" + text)
        self.assertEqual(call["cwd"], str(self.cwd))
        log = self.state / f"{native}.log"
        self.assertIn("reply to " + text.splitlines()[0], log.read_text())
        if os.name != "nt":  # Windows keeps no POSIX modes.
            self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)

    def test_sends_to_one_conversation_run_in_order(self):
        native = self.spawn(model="fake-model")["threadId"]
        os.environ["FAKE_AGY_SLEEP"] = "1"
        self.assertEqual(self.adapter.send(native, "first")["status"], "queued")
        self.assertEqual(self.adapter.send(native, "second")["status"], "queued")
        deadline = time.monotonic() + 60
        while len(self.calls()) < 3:
            self.assertLess(time.monotonic(), deadline, "both turns were not delivered")
            time.sleep(0.05)
        self.settle(native)
        first, second = self.calls()[1:]
        self.assertEqual({first["prompt"][0], second["prompt"][0]}, {"first", "second"})
        self.assertGreaterEqual(second["start"], first["end"])
        # Later turns keep the model the conversation was created with.
        self.assertEqual(second["argv"][2:4], ["--model", "fake-model"])

    def test_unrecorded_conversation_uses_the_caller_directory(self):
        native = str(uuid4())
        record = Path(os.environ["HOME"]) / agy.CONVERSATIONS / f"{native}.db"
        record.parent.mkdir(parents=True)
        record.touch()
        (self.fake / "known").mkdir()
        (self.fake / "known" / native).touch()
        self.assertEqual(self.adapter.probe(native)["state"], "live:idle")
        caller = self.root / "caller"
        caller.mkdir()
        previous = os.getcwd()
        os.chdir(caller)
        try:
            self.adapter.send(native, "hello")
        finally:
            os.chdir(previous)
        deadline = time.monotonic() + 60
        while not self.calls():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        self.settle(native)
        self.assertEqual(self.calls()[-1]["cwd"], str(caller))

    def test_conversation_open_in_another_agy_process_is_busy(self):
        native = self.spawn()["threadId"]
        presence = Path(os.environ["HOME"]) / agy.PRESENCE / f"{native}.lock"
        presence.parent.mkdir(parents=True)
        holder = os.open(presence, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            portable.flock(holder, portable.LOCK_EX)
            self.error("target_busy", self.adapter.send, native, "hello")
            # A session-dns turn of our own still running makes later sends queue.
            ours = os.open(self.state / f"{native}.lock", os.O_RDWR | os.O_CREAT, 0o600)
            portable.flock(ours, portable.LOCK_EX)
            self.assertEqual(self.adapter.send(native, "queued behind ours")["status"], "queued")
            self.assertEqual(self.adapter.probe(native)["state"], "live:running")
            os.close(ours)
        finally:
            os.close(holder)
        deadline = time.monotonic() + 60
        while len(self.calls()) < 2:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        self.settle(native)
        self.assertEqual(self.calls()[-1]["prompt"], ["queued behind ours"])
        self.assertEqual(len(self.calls()), 2)

    def test_errors(self):
        for ref in ("not-a-uuid", "agy:" + str(uuid4()), ""):
            with self.subTest(ref=ref):
                self.error("invalid_ref", self.adapter.send, ref, "hello")
        self.assertEqual(self.adapter.probe("not-a-uuid")["state"], "unknown")
        native = self.spawn()["threadId"]
        self.error("invalid_argument", self.adapter.send, native, "  \n")
        unknown = str(uuid4())
        self.assertEqual(self.adapter.probe(unknown)["state"], "offline")
        self.assertIn("not found", self.error("bridge_failed", self.adapter.send, unknown, "hello").message)
        os.environ["FAKE_AGY_FAIL"] = "1"
        failure = self.error("bridge_failed", self.spawn)
        self.assertEqual((failure.message, failure.details), ("fake agy failure", {}))
        del os.environ["FAKE_AGY_FAIL"]

        self.adapter.executable = None
        for action in (self.spawn, lambda: self.adapter.send(native, "hello")):
            with self.subTest(action=action):
                self.assertEqual(self.error("bridge_unavailable", action).message, "agy executable is unavailable.")
        self.adapter = self.build(self.root / "missing-agy")
        self.assertEqual(self.error("bridge_unavailable", self.spawn).message, "Could not execute agy.")
        self.assertEqual(len(self.calls()), 1)

    def auth_failures(self):
        path = self.fake / "auth-failures"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_over_ssh_on_a_desktop_agy_is_retried_once_without_the_ssh_variables(self):
        os.environ.update({"SSH_CLIENT": "192.0.2.1 50000 22", "SSH_CONNECTION": "192.0.2.1 50000 192.0.2.2 22",
                           "FAKE_AGY_AUTH": "ssh"})
        receipt = self.spawn()
        native = receipt["threadId"]
        warning, = receipt["warnings"]
        self.assertIn("authentication failed or timed out", warning)
        self.assertIn("run again without them", warning)
        self.assertEqual(self.auth_failures(), [{"ssh": True}])
        self.assertEqual([call["ssh"] for call in self.calls()], [False])
        self.assertTrue(json.loads((self.state / f"{native}.json").read_text())["without_ssh"])
        # Later turns of that conversation run without them too.
        self.adapter.send(native, "next turn")
        deadline = time.monotonic() + 60
        while len(self.calls()) < 2:
            self.assertLess(time.monotonic(), deadline, "the turn did not run")
            time.sleep(0.05)
        self.settle(native)
        self.assertEqual([call["ssh"] for call in self.calls()], [False, False])
        self.assertEqual(len(self.auth_failures()), 1)

    def test_a_server_over_ssh_keeps_the_ssh_variables(self):
        os.environ["SSH_CONNECTION"] = "192.0.2.1 50000 192.0.2.2 22"
        receipt = self.spawn()
        self.assertNotIn("warnings", receipt)
        self.assertEqual([call["ssh"] for call in self.calls()], [True])
        self.assertNotIn("without_ssh", json.loads((self.state / f"{receipt['threadId']}.json").read_text()))

    def test_an_authentication_failure_is_retried_only_over_ssh_and_only_once(self):
        os.environ["FAKE_AGY_AUTH"] = "always"
        failure = self.error("bridge_failed", self.spawn)
        self.assertEqual((failure.message, failure.details), ("authentication failed or timed out", {}))
        self.assertEqual(self.auth_failures(), [{"ssh": False}])
        os.environ["SSH_CLIENT"] = "192.0.2.1 50000 22"
        failure = self.error("bridge_failed", self.spawn)
        self.assertTrue(failure.message.endswith("(also after a retry without the ssh variables)"), failure.message)
        self.assertEqual(len(failure.details["warnings"]), 1)
        self.assertEqual(self.auth_failures()[1:], [{"ssh": True}, {"ssh": False}])
        self.assertEqual(self.calls(), [])

    def test_spawn_timeout_is_unconfirmed(self):
        os.environ["FAKE_AGY_SLEEP"] = "5"
        with patch.object(agy, "SPAWN_TIMEOUT", 0.5):
            failure = self.error("bridge_timeout", self.spawn)
        self.assertTrue(failure.details["unconfirmed"])

    def test_language_server_answers_when_no_turn_of_ours_runs(self):
        native = self.spawn()["threadId"]
        inside = self.build(agy_address="127.0.0.1:9", agy_token="token")
        with patch.object(type(inside), "_probe_server", return_value={"state": "live:running"}) as server:
            self.assertEqual(inside.probe(native.upper()), {"state": "live:running"})
            server.assert_called_once_with(native)
            ours = os.open(self.state / f"{native}.lock", os.O_RDWR | os.O_CREAT, 0o600)
            self.addCleanup(os.close, ours)
            portable.flock(ours, portable.LOCK_EX)
            self.assertEqual(inside.probe(native)["source"], agy.CLI_SOURCE)
            server.assert_called_once()

    def test_executable_comes_from_the_environment_or_path(self):
        with patch.dict(os.environ, {"SESSION_DNS_AGY": "/chosen/agy", "PATH": str(self.executable.parent)}):
            self.assertEqual(Config.from_env().agy, "/chosen/agy")
            del os.environ["SESSION_DNS_AGY"]
            if os.name == "nt":  # Windows finds a name on PATH only with a PATHEXT extension.
                stand_in = self.executable.with_name("agy.exe")
                stand_in.touch()
                self.assertEqual(os.path.normcase(Config.from_env().agy), os.path.normcase(str(stand_in)))
            else:
                self.assertEqual(Config.from_env().agy, str(self.executable))
            os.environ["PATH"] = str(self.root / "empty")
            self.assertIsNone(Config.from_env().agy)

    # Late notices: the runner asks session-dns what is due once it owns the turn lock.

    CALLBACK = ("import os, sys\nfrom pathlib import Path\n"
                "answer = (Path(os.environ['FAKE_AGY_ROOT']) / 'notice-answer')\n"
                "text = answer.read_text() if answer.exists() else ''\n"
                "if text.startswith('exit'):\n    sys.exit(3)\n"
                "print(text)\n")

    def callback(self, answer):
        script = self.root / "callback.py"
        script.write_text(self.CALLBACK, encoding="utf-8")
        (self.fake / "notice-answer").write_text(answer, encoding="utf-8")
        self.adapter.notice_command = [sys.executable, str(script)]

    def hold(self, native):
        """Hold the conversation's turn lock, as a running turn does; release by closing the descriptor."""
        descriptor = os.open(self.state / f"{native}.lock", os.O_RDWR | os.O_CREAT, 0o600)
        portable.flock(descriptor, portable.LOCK_EX)
        return descriptor

    def finish(self, native, marker):
        deadline = time.monotonic() + 60
        while marker.exists() or self.adapter.probe(native)["state"] == "live:running":
            self.assertLess(time.monotonic(), deadline, "the notice runner did not finish")
            time.sleep(0.05)

    def test_a_late_notice_starts_a_turn_with_the_text_session_dns_gives(self):
        native = self.spawn()["threadId"]
        marker = self.state / f"{native}.notice"
        self.callback('{"notice": "fresh text"}')
        turn = self.hold(native)
        receipt = self.adapter.send_notice(native, text="given text")
        self.assertTrue(self.adapter.supports_late_notice)
        self.assertEqual(receipt, {"status": "queued", "threadId": native, "late": True})
        # Pending while the runner waits for the turn lock; nothing has started.
        self.assertTrue(marker.exists() and agy._locked(marker))
        self.assertEqual(len(self.calls()), 1)
        os.close(turn)
        self.finish(native, marker)
        self.assertEqual([call["prompt"] for call in self.calls()[1:]], [["fresh text"]])
        self.assertFalse(marker.exists())

    def test_a_late_notice_starts_no_turn_when_nothing_is_due(self):
        native = self.spawn()["threadId"]
        marker = self.state / f"{native}.notice"
        self.callback('{"notice": null}')
        turn = self.hold(native)
        self.adapter.send_notice(native, text="given text")
        os.close(turn)
        self.finish(native, marker)
        self.assertEqual(len(self.calls()), 1)
        self.assertIn("No notice was due", (self.state / f"{native}.log").read_text())

    def test_a_late_notice_sends_the_given_text_when_the_look_fails(self):
        native = self.spawn()["threadId"]
        marker = self.state / f"{native}.notice"
        for answer in ("exit", "not json", '{"other": 1}', '{"notice": ""}'):
            with self.subTest(answer=answer):
                self.callback(answer)
                before = len(self.calls())
                turn = self.hold(native)
                self.adapter.send_notice(native, text="given text")
                os.close(turn)
                self.finish(native, marker)
                self.assertEqual(self.calls()[before:][0]["prompt"], ["given text"])
                self.assertIn("callback failed", (self.state / f"{native}.log").read_text())
        # A callback that cannot be run at all fails open too.
        self.adapter.notice_command = [str(self.root / "missing-command")]
        turn = self.hold(native)
        self.adapter.send_notice(native, text="still given")
        os.close(turn)
        self.finish(native, marker)
        self.assertEqual(self.calls()[-1]["prompt"], ["still given"])

    def test_a_second_late_notice_while_one_is_pending_starts_nothing(self):
        native = self.spawn()["threadId"]
        marker = self.state / f"{native}.notice"
        self.callback('{"notice": "fresh text"}')
        turn = self.hold(native)
        self.adapter.send_notice(native, text="one")
        again = self.adapter.send_notice(native, text="two")
        self.assertEqual(again, {"status": "queued", "threadId": native, "late": True, "merged": True})
        os.close(turn)
        self.finish(native, marker)
        self.assertEqual([call["prompt"] for call in self.calls()[1:]], [["fresh text"]])
        # Nothing is pending afterwards: the next one starts a runner of its own.
        self.assertNotIn("merged", self.adapter.send_notice(native, text="three"))
        self.finish(native, marker)
        self.assertEqual(len(self.calls()), 3)

    def test_a_marker_nobody_holds_is_not_pending(self):
        native = self.spawn()["threadId"]
        marker = self.state / f"{native}.notice"
        marker.touch()
        self.callback('{"notice": "fresh text"}')
        self.assertNotIn("merged", self.adapter.send_notice(native, text="one"))
        self.finish(native, marker)
        self.assertEqual(self.calls()[-1]["prompt"], ["fresh text"])

    def test_a_late_notice_that_cannot_start_leaves_no_marker(self):
        native = self.spawn()["threadId"]
        marker = self.state / f"{native}.notice"
        self.error("invalid_ref", self.adapter.send_notice, "not-a-uuid", text="x")
        self.error("bridge_failed", self.adapter.send_notice, str(uuid4()), text="x")
        presence = Path(os.environ["HOME"]) / agy.PRESENCE / f"{native}.lock"
        presence.parent.mkdir(parents=True)
        holder = os.open(presence, os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, holder)
        portable.flock(holder, portable.LOCK_EX)
        self.error("target_busy", self.adapter.send_notice, native, text="x")
        self.assertFalse(marker.exists())
        self.assertEqual(len(self.calls()), 1)

    def test_the_default_callback_asks_session_dns_for_the_registry_it_was_started_with(self):
        command = json.loads(self.adapter._callback("c"))
        self.assertEqual(command["env"], {"SESSION_DNS_DB": str(self.registry), "SESSION_DNS_HOST": "test"})
        self.assertEqual(command["argv"][-1], "agy:c")
        self.assertEqual(command["argv"][:len(portable.python()) + 2], [*portable.python(), "-I", "-B"])


class AgyCliTests(AgyCase):
    def cli(self, *args, expected=0):
        env = {**os.environ, "SESSION_DNS_DB": str(self.registry), "SESSION_DNS_HOST": "fixture-host",
               "SESSION_DNS_AGY": str(self.executable), "SESSION_DNS_SESSION_VIEW": str(self.root / "missing-view"),
               "GIT_CEILING_DIRECTORIES": str(self.root), "PYTHONDONTWRITEBYTECODE": "1"}
        for name in ("CODEX_THREAD_ID", "DSH_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID", "CLAUDE_CODE_SESSION_ID"):
            env.pop(name, None)
        result = subprocess.run(
            [sys.executable, str(ROOT / "bin/session-dns"), "--json", *map(str, args)],
            cwd=self.cwd, env=env, encoding="utf-8", capture_output=True, timeout=60, check=False,
        )
        self.assertEqual(result.returncode, expected, (args, result.stdout, result.stderr))
        return json.loads(result.stdout)

    def test_spawn_task_send_and_wait_through_the_room(self):
        self.cli("group", "create", "room", "--scope", self.cwd)
        os.environ["FAKE_AGY_SLEEP"] = "0.5"
        spawned = self.cli("spawn", "room/worker", "--harness", "agy", "--role", "Reviewer", "--model", "fake-model",
                           "--name", "Review", "--prompt", "Check the fixture", "--wait", "--interval", "0.2")
        member = spawned["member"]
        native = member["native_id"]
        self.assertEqual((member["harness"], member["model"]), ("agy", "fake-model"))
        self.assertEqual((spawned["dispatch"]["delivery_status"], spawned["dispatch"]["target_native_id"]),
                         ("queued", native))
        self.assertEqual((spawned["wait"]["timed_out"], spawned["wait"]["settled"]), (False, ["room/worker"]))
        created, first = self.calls()
        self.assertIn('"Review"', created["prompt"][0])
        self.assertIn("Room room/worker. Identity agy:" + native, first["prompt"][0])
        self.assertTrue(first["prompt"][0].endswith("Check the fixture"))

        sent = self.cli("send", f"agy:{native}", "--task", "Summarize", "--wait", "--interval", "0.2")
        self.assertEqual((sent["delivery_status"], sent["to_member_id"]), ("queued", member["id"]))
        self.assertTrue(sent["queue_id"] and sent["client_user_message_id"])
        self.assertEqual(self.calls()[-1]["prompt"], ["Summarize"])
        card = self.cli("status", "room/worker", "--live")["members"][0]
        self.assertEqual((card["state"], card["source"]), ("live:idle", agy.CLI_SOURCE))
        missing = self.cli("send", f"agy:{uuid4()}", "--task", "Nobody", expected=1)["error"]
        self.assertEqual((missing["code"], missing["details"]["dispatch"]["delivery_status"]), ("bridge_failed", "failed"))


if __name__ == "__main__":
    unittest.main()
