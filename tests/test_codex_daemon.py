import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from session_dns.adapters import adapters_for, codex
from session_dns.config import Config
from session_dns.models import Error

from test_adapters import frame, read_frame, read_request, response, unix_server, websocket_upgrade


THREAD = "20000000-0000-4000-8000-000000000002"
OTHER = "30000000-0000-4000-8000-000000000003"

FAKE_CODEX = '''\
import sys
from pathlib import Path

work = Path({work!r})
if sys.argv[1:] == ["--version"]:
    print("codex-cli " + (work / "cli-version").read_text())
    sys.exit(0)
with (work / "updates.log").open("a") as log:
    print(" ".join(sys.argv[1:]), file=log)
if (work / "update-fails").exists():
    sys.exit(3)
managed = Path({managed!r})
managed.write_text("#!/bin/sh\\necho 'codex-cli " + (work / "cli-version").read_text() + "'\\n")
'''

FAKE_BRIDGE = '''\
import json, subprocess, sys
from pathlib import Path

work = Path({work!r})
with (work / "bridge.log").open("a") as log:
    print(json.dumps(sys.argv[1:]), file=log)
managed = subprocess.run([{managed!r}, "--version"], capture_output=True, text=True).stdout.split()[-1]
if managed != (work / "cli-version").read_text():
    print(json.dumps({{"status": "error", "error": "app-server protocol mismatch"}}), file=sys.stderr)
    sys.exit(1)
if sys.argv[1] == "new":
    print(json.dumps({{"status": "created", "threadId": {thread!r}}}))
else:
    print(json.dumps({{"status": "queued", "threadId": sys.argv[2], "queue_id": "q", "clientUserMessageId": "m"}}))
'''


class CodexDaemonCase(unittest.TestCase):
    def setUp(self):
        parent = Path(os.environ.get("TMPDIR") or ROOT / "tmp")
        parent.mkdir(exist_ok=True)
        scratch = tempfile.TemporaryDirectory(prefix="cd-", dir=parent)
        self.addCleanup(scratch.cleanup)
        self.work = Path(scratch.name).resolve()
        self.home = self.work / "codex-home"
        self.managed = self.home / codex._MANAGED_CODEX
        self.socket = str(self.home / codex._SOCKET)
        self.bin = self.work / "bin"
        self.bin.mkdir()
        env = patch.dict(os.environ, {"PATH": f"{self.bin}{os.pathsep}/usr/bin{os.pathsep}/bin",
                                      "CODEX_HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("SESSION_DNS_CODEX_SOCKET", None)

    def executable(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        path.chmod(0o700)
        return str(path)

    def version(self, path, version):
        return self.executable(path, f"#!/bin/sh\necho 'codex-cli {version}'\n")


class ManagedDaemonRepairTests(CodexDaemonCase):
    def setUp(self):
        super().setUp()
        (self.work / "cli-version").write_text("0.174.0")
        self.version(self.managed, "0.158.0")
        values = {"work": str(self.work), "managed": str(self.managed), "thread": THREAD}
        self.executable(self.bin / "codex", f"#!{sys.executable}\n" + FAKE_CODEX.format(**values))
        self.bridge = self.executable(self.work / "codex-bridge", f"#!{sys.executable}\n" + FAKE_BRIDGE.format(**values))
        self.adapter = self.build()

    def build(self):
        os.environ["SESSION_DNS_CODEX_BRIDGE"] = self.bridge
        self.addCleanup(os.environ.pop, "SESSION_DNS_CODEX_BRIDGE", None)
        config = Config.from_env(db=str(self.work / "registry.sqlite3"), host="test")
        self.assertEqual(config.socket_path, os.environ.get("SESSION_DNS_CODEX_SOCKET") or self.socket)
        return adapters_for(config)["codex"]

    def lines(self, name):
        path = self.work / name
        return path.read_text().splitlines() if path.exists() else []

    def send(self):
        return self.adapter.send(THREAD, "hello")

    def unrepaired(self, reason, updates, call=None):
        with self.assertRaises(Error) as ctx:
            (call or self.send)()
        message = ctx.exception.message
        self.assertEqual(ctx.exception.code, "bridge_failed")
        self.assertTrue(message.startswith("app-server protocol mismatch The managed Codex app-server is 0.158.0"))
        self.assertIn("codex app-server daemon update --from-cli It was not repaired automatically because", message)
        self.assertIn(reason, message)
        self.assertEqual(len(self.lines("updates.log")), updates)
        return ctx.exception

    def test_stale_daemon_is_updated_and_the_call_retried_once(self):
        with patch("sys.stderr") as stderr:
            receipt = self.send()
        self.assertEqual(receipt["status"], "queued")
        self.assertEqual(self.lines("updates.log"), ["app-server daemon update --from-cli --yes"])
        self.assertEqual(len(self.lines("bridge.log")), 2)
        # The bridge starts the managed daemon only when it picks the default socket itself.
        self.assertNotIn("--socket", self.lines("bridge.log")[0])
        printed = "".join(call.args[0] for call in stderr.write.call_args_list)
        self.assertIn("from 0.158.0 to 0.174.0", printed)
        self.assertEqual(self.adapter.socket_path, self.socket)
        # A current daemon is left alone.
        self.assertEqual(self.send()["status"], "queued")
        self.assertEqual(len(self.lines("updates.log")), 1)

    def test_spawn_is_repaired_the_same_way(self):
        with patch("sys.stderr"):
            receipt = self.adapter.spawn(str(self.work), name="room/worker")
        self.assertEqual(receipt["threadId"], THREAD)
        self.assertEqual(len(self.lines("updates.log")), 1)
        self.assertEqual([json.loads(line)[0] for line in self.lines("bridge.log")], ["new", "new"])

    def test_running_turn_blocks_the_update(self):
        with patch.object(codex, "_busy", return_value=True) as busy:
            self.unrepaired("a Codex turn may be running", 0)
        busy.assert_called_once_with(self.socket)
        self.assertEqual(len(self.lines("bridge.log")), 1)

    def test_failed_update_or_retry_raises_the_original_error(self):
        (self.work / "update-fails").touch()
        self.unrepaired("update failed (exit 3)", 1)
        self.assertEqual(len(self.lines("bridge.log")), 1)
        (self.work / "update-fails").unlink()
        # The update succeeds but leaves the bridge failing: exactly one retry.
        (self.work / "cli-version").write_text("0.175.0")
        with patch.object(codex, "_update_daemon", return_value=None) as update:
            failure = self.unrepaired("the call failed again after the update", 1)
        update.assert_called_once()
        self.assertEqual(len(self.lines("bridge.log")), 3)
        self.assertEqual(failure.details["receipt"]["error"], "app-server protocol mismatch")

    def test_unconfirmed_failure_is_not_retried(self):
        error = Error("bridge_timeout", "codex-bridge send timed out.", unconfirmed=True)
        with patch.object(type(self.adapter), "_send", side_effect=error) as send:
            with self.assertRaises(Error) as ctx:
                self.send()
        send.assert_called_once()
        self.assertIn("may already have taken effect", ctx.exception.message)
        self.assertTrue(ctx.exception.details["unconfirmed"])
        self.assertEqual(self.lines("updates.log"), [])

    def test_current_daemon_and_other_errors_are_raised_unchanged(self):
        (self.work / "cli-version").write_text("0.150.0")
        with self.assertRaises(Error) as ctx:
            self.send()
        self.assertEqual(ctx.exception.message, "app-server protocol mismatch")
        (self.work / "cli-version").write_text("0.174.0")
        with self.assertRaises(Error) as ctx:
            self.adapter.send("not-a-thread", "hello")
        self.assertEqual(ctx.exception.code, "invalid_ref")
        self.assertEqual(self.lines("updates.log"), [])
        self.assertEqual(len(self.lines("bridge.log")), 1)

    def test_explicit_socket_is_untouched(self):
        os.environ["SESSION_DNS_CODEX_SOCKET"] = str(self.work / "explicit.sock")
        self.adapter = self.build()
        self.assertIsNone(self.adapter.codex_home)
        with self.assertRaises(Error) as ctx:
            self.send()
        self.assertEqual(ctx.exception.message, "app-server protocol mismatch")
        self.assertEqual(self.lines("updates.log"), [])
        argv = json.loads(self.lines("bridge.log")[0])
        self.assertEqual(argv[argv.index("--socket") + 1], str(self.work / "explicit.sock"))


class AppServerInspectionTests(CodexDaemonCase):
    def report(self, **env):
        return codex.app_server_report(self.home, {"PATH": str(self.bin), **env})

    def test_older_managed_package_names_the_update(self):
        self.version(self.managed, "0.158.0-alpha.2")
        self.version(self.bin / "codex", "0.174.0")
        report = self.report()
        self.assertEqual(report, {
            "socket": self.socket, "listening": False, "cli_version": "0.174.0",
            "app_server_version": "0.158.0-alpha.2", "advice": report["advice"],
        })
        self.assertEqual(len(report["advice"]), 1)
        self.assertIn("0.158.0-alpha.2, older than the Codex CLI 0.174.0", report["advice"][0])
        self.assertTrue(report["advice"][0].endswith("codex app-server daemon update --from-cli"))

    def test_current_newer_or_absent_package_needs_no_action(self):
        self.version(self.bin / "codex", "0.174.0")
        self.assertEqual((self.report()["app_server_version"], self.report()["advice"]), (None, []))
        for version in ("0.174.0", "0.174.0-alpha.1", "0.175.2", "1.0.0"):
            with self.subTest(version=version):
                self.version(self.managed, version)
                self.assertEqual(self.report()["advice"], [])
        (self.bin / "codex").unlink()
        self.assertEqual((self.report()["cli_version"], self.report()["advice"]), (None, []))

    def test_listening_socket_and_explicit_socket(self):
        # Unix socket paths are limited to about 100 bytes, so the listener gets a short path.
        path = str(self.work / "s")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(path)
            server.listen(8)
            self.assertEqual(self.report(SESSION_DNS_CODEX_SOCKET=path),
                             {"socket": path, "listening": True, "advice": []})
        missing = self.report(SESSION_DNS_CODEX_SOCKET=str(self.work / "missing.sock"))
        self.assertFalse(missing["listening"])
        self.assertIn("SESSION_DNS_CODEX_SOCKET", missing["advice"][0])
        self.assertNotIn("cli_version", missing)
        with patch.object(codex, "_listening", return_value=True) as listening:
            self.assertTrue(self.report()["listening"])
        listening.assert_called_once_with(Path(self.socket))

    def loaded_threads(self, statuses):
        def handle(client, stream):
            websocket_upgrade(client, stream)
            client.sendall(frame(1, response(read_request(stream), {})))
            self.assertEqual(read_request(stream)["method"], "initialized")
            while True:
                opcode, data = read_frame(stream)
                if opcode == 8:
                    return
                request = json.loads(data)
                if request["method"] == "thread/loaded/list":
                    result = {"data": list(statuses), "nextCursor": None}
                else:
                    self.assertEqual(request["method"], "thread/read")
                    thread = request["params"]["threadId"]
                    result = {"thread": {"id": thread, "status": statuses[thread]}}
                client.sendall(frame(1, response(request, result)))
        return unix_server(handle)

    def test_only_idle_threads_allow_an_update(self):
        self.assertFalse(codex._busy(self.work / "missing.sock"))
        with patch.object(codex, "_listening", return_value=True):
            with self.loaded_threads({THREAD: {"type": "idle"}, OTHER: {"type": "idle"}}) as path:
                self.assertFalse(codex._busy(path))
            with self.loaded_threads({THREAD: {"type": "idle"},
                                      OTHER: {"type": "active", "activeFlags": []}}) as path:
                self.assertTrue(codex._busy(path))
            # An App Server that cannot be inspected is treated as busy.
            self.assertTrue(codex._busy(self.work / "missing.sock"))


if __name__ == "__main__":
    unittest.main()
