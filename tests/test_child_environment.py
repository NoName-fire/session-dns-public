"""Each harness process session-dns starts sees only its own harness's identity, never the caller's."""

import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from session_dns.adapters import adapters_for, base
from session_dns.config import Config

# Stands for the agy CLI, codex-bridge and dsh-bridge: records its environment, answers like each of them.
FAKE = '''\
import json, os, sys, uuid
from pathlib import Path
name = Path(sys.argv[0]).name
with open(os.environ["FAKE_ENV_LOG"], "a") as log:
    print(json.dumps({"program": name, "argv": sys.argv[1:], "env": dict(os.environ)}), file=log)
if name == "agy":
    args = sys.argv[1:]
    conversation = args[args.index("--conversation") + 1] if "--conversation" in args else str(uuid.uuid4())
    print(json.dumps({"conversation_id": conversation, "status": "SUCCESS", "response": "READY"}))
elif name == "codex":
    print("{}")
elif sys.argv[1] == "status":
    print(json.dumps({"sessionId": sys.argv[2], "state": "live:idle"}))
else:
    sys.stdin.read()
    print(json.dumps({"status": "queued", "queue_id": "q", "clientUserMessageId": "m", "requestId": "r",
                      "sessionId": sys.argv[2] if len(sys.argv) > 2 else "s",
                      "threadId": sys.argv[2] if len(sys.argv) > 2 else "s"}))
'''

# A Claude Code session in a Herdr pane runs session-dns: its identity, host connection and location.
CALLER = {"CLAUDE_CODE_SESSION_ID": "11111111-2222-4333-8444-555555555555", "CLAUDECODE": "1",
          "CLAUDE_CODE_ENTRYPOINT": "cli", "CLAUDE_CODE_MESSAGING_SOCKET": "/home/user/.claude/sock",
          "CLAUDE_PID": "1", "CLAUDE_EFFORT": "high", "CODEX_THREAD_ID": "caller-thread",
          "DSH_SESSION_ID": "session-caller", "ANTIGRAVITY_CONVERSATION_ID": "caller-conversation",
          "HERDR_PANE_ID": "w1:p1", "HERDR_SESSION": "main", "ORCA_TERMINAL_HANDLE": "t1", "ORCA_PANE_KEY": "k",
          "KEEP_ME": "yes"}


class ChildEnvironmentTests(unittest.TestCase):
    def setUp(self):
        parent = Path(os.environ.get("TMPDIR") or ROOT / "tmp")
        parent.mkdir(exist_ok=True)
        scratch = tempfile.TemporaryDirectory(prefix="env-", dir=parent)
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.log = self.root / "env.jsonl"
        for name in ("agy", "codex-bridge", "dsh-bridge", "codex"):
            path = self.root / "bin" / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(f"#!{sys.executable}\n{FAKE}", encoding="utf-8")
            path.chmod(0o700)
        (self.root / "project").mkdir()
        environment = patch.dict(os.environ, {**CALLER, "FAKE_ENV_LOG": str(self.log),
                                              "HOME": str(self.root / "home"), "USERPROFILE": str(self.root / "home")})
        environment.start()
        self.addCleanup(environment.stop)
        for name in ("SSH_CLIENT", "SSH_CONNECTION", "ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN"):
            os.environ.pop(name, None)
        config = Config(str(self.root / "state" / "registry.sqlite3"), "test", "/missing/view",
                        str(self.root / "bin" / "codex-bridge"), str(self.root / "codex.sock"),
                        dsh_bridge=str(self.root / "bin" / "dsh-bridge"), dsh_socket=str(self.root / "dsh.sock"),
                        agy=str(self.root / "bin" / "agy"))
        self.adapters = adapters_for(config)

    def started(self, count, timeout=30):
        deadline = time.monotonic() + timeout
        while True:
            lines = self.log.read_text().splitlines() if self.log.exists() else []
            if len(lines) >= count or time.monotonic() > deadline:
                return [json.loads(line) for line in lines]
            time.sleep(0.05)

    def assert_clean(self, record):
        env = record["env"]
        leaked = sorted(key for key in env if key in CALLER and key != "KEEP_ME"
                        or key.startswith(("CLAUDE_CODE_", "CLAUDE_AGENT_SDK_")))
        self.assertEqual(leaked, [], f"{record['program']} {record['argv'][:2]} inherited {leaked}")
        self.assertEqual(env.get("KEEP_ME"), "yes")

    def test_no_harness_process_inherits_the_callers_session(self):
        agy = self.adapters["agy"]
        conversation = agy.spawn(str(self.root / "project"), model="m")["threadId"]
        agy.send(conversation, "a later turn")
        self.adapters["codex"].send("019a0000-0000-7000-8000-000000000001", "hello")
        self.adapters["dsh"].send("session-1", "hello")
        self.adapters["dsh"].probe("dsh:session-1")
        records = self.started(5)
        self.assertEqual(sorted({record["program"] for record in records}), ["agy", "codex-bridge", "dsh-bridge"])
        self.assertEqual(sum(record["program"] == "agy" for record in records), 2, records)
        for record in records:
            self.assert_clean(record)

    def test_the_app_server_version_probe_does_not_inherit_the_callers_session(self):
        from session_dns.adapters import codex
        codex._running(str(self.root / "bin" / "codex"), self.root / "codex-home", dict(os.environ))
        record, = self.started(1)
        self.assertEqual(record["argv"], ["app-server", "daemon", "version"])
        self.assert_clean(record)
        self.assertEqual(record["env"]["CODEX_HOME"], str(self.root / "codex-home"))

    def test_child_environment(self):
        clean = base.child_environment({**CALLER, "PATH": "/usr/bin"})
        self.assertEqual(clean, {"KEEP_ME": "yes", "PATH": "/usr/bin"})


if __name__ == "__main__":
    unittest.main()
