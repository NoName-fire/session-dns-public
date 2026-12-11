import fcntl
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
if conversation and not (root / "known" / conversation).exists():
    print(json.dumps({"status": "ERROR", "error": 'conversation "%s" not found' % conversation}))
    sys.exit(1)
conversation = conversation or str(uuid.uuid4())
(root / "known").mkdir(exist_ok=True)
(root / "known" / conversation).touch()
time.sleep(float(os.environ.get("FAKE_AGY_SLEEP") or 0))
with (root / "calls.jsonl").open("a") as calls:
    print(json.dumps({"argv": args, "cwd": os.getcwd(), "prompt": prompt, "start": started,
                      "end": time.time()}), file=calls)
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
        env = patch.dict(os.environ, {"HOME": str(self.root / "home"), "FAKE_AGY_ROOT": str(self.fake)})
        env.start()
        self.addCleanup(env.stop)
        for name in ("FAKE_AGY_FAIL", "FAKE_AGY_SLEEP", "SESSION_DNS_AGY", "ANTIGRAVITY_LS_ADDRESS",
                     "ANTIGRAVITY_CSRF_TOKEN"):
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
            fcntl.flock(holder, fcntl.LOCK_EX)
            self.error("target_busy", self.adapter.send, native, "hello")
            # A session-dns turn of our own still running makes later sends queue.
            ours = os.open(self.state / f"{native}.lock", os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(ours, fcntl.LOCK_EX)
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
            fcntl.flock(ours, fcntl.LOCK_EX)
            self.assertEqual(inside.probe(native)["source"], agy.CLI_SOURCE)
            server.assert_called_once()

    def test_executable_comes_from_the_environment_or_path(self):
        with patch.dict(os.environ, {"SESSION_DNS_AGY": "/chosen/agy", "PATH": str(self.executable.parent)}):
            self.assertEqual(Config.from_env().agy, "/chosen/agy")
            del os.environ["SESSION_DNS_AGY"]
            self.assertEqual(Config.from_env().agy, str(self.executable))
            os.environ["PATH"] = str(self.root / "empty")
            self.assertIsNone(Config.from_env().agy)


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
