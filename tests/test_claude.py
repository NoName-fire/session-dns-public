from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from session_dns.adapters import SessionView, adapters_for, claude
from session_dns.models import Error


def write_fixture(projects, session, project="-offline-example"):
    """Write a generated main conversation whose private parts all contain the word canary."""
    directory = projects / project
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (session + ".jsonl")
    rows = []
    tip = None

    def record(kind, content, *, parent=None, **extra):
        nonlocal tip
        uid = str(uuid4())
        rows.append({"type": kind, "sessionId": session, "uuid": uid, "parentUuid": parent or tip,
                     "timestamp": datetime.now(timezone.utc).isoformat(), "cwd": "/offline/example",
                     "message": {"role": kind, "content": content}, **extra})
        tip = uid
        return uid

    first = record("user", "readable fixture")
    record("assistant", "canary-discarded-branch")
    record("assistant", [{"type": "text", "text": "approved -a " + "🌲" * 500},
                         {"type": "thinking", "thinking": "canary-thinking"},
                         {"type": "tool_use", "input": {"file": "canary-tool"}}], parent=first)
    record("user", [{"type": "tool_result", "content": "canary-result"},
                    {"type": "text", "text": "canary-tool-sibling"}])
    record("user", "canary-meta", isMeta=True)
    record("assistant", [{"type": "text", "text": "<system-reminder>canary-injected"},
                         {"type": "text", "text": "<secret>canary-secret</secret>"},
                         {"type": "text", "text": "final visible"}])
    rows.append(rows[-1])
    rows.append({"type": "custom-title", "sessionId": session, "customTitle": "Fixture title"})
    record("assistant", "canary-sidechain", isSidechain=True)
    record("user", "canary-other-session", sessionId=str(uuid4()))
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def write_dialogue(projects, session, texts, project="-offline-dialogue"):
    """Write a main conversation of visible messages only, user and assistant in turn, one minute apart."""
    directory = projects / project
    directory.mkdir(parents=True, exist_ok=True)
    rows, parent = [], None
    for number, text in enumerate(texts):
        role = "user" if number % 2 == 0 else "assistant"
        uid = str(uuid4())
        content = text if role == "user" else [{"type": "text", "text": text}]
        rows.append({"type": role, "sessionId": session, "uuid": uid, "parentUuid": parent,
                     "timestamp": f"2026-11-24T05:{number:02d}:00.000Z", "cwd": "/offline/example",
                     "message": {"role": role, "content": content, **({"id": f"msg-{number}"} if number % 2 else {})}})
        parent = uid
    path = directory / (session + ".jsonl")
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


class ClaudeHistoryTests(unittest.TestCase):
    def setUp(self):
        parent = Path(os.environ.get("TMPDIR") or ROOT / "tmp")
        parent.mkdir(exist_ok=True)
        scratch = tempfile.TemporaryDirectory(dir=parent)
        self.addCleanup(scratch.cleanup)
        # The reader refuses a configuration path that passes through a symbolic link.
        self.root = Path(scratch.name).resolve()
        self.home = self.root / "claude-home"
        env = patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.home), "HOME": str(self.root / "user")})
        env.start()
        self.addCleanup(env.stop)
        self.session = str(uuid4())
        self.projects = self.home / "projects"
        self.path = write_fixture(self.projects, self.session)

    def error(self, code, method, *args, **kwargs):
        with self.assertRaises(Error) as ctx:
            method(*args, **kwargs)
        self.assertEqual(ctx.exception.code, code)
        return ctx.exception

    def test_private_filters_pagination_and_change_detection(self):
        info, messages = claude.history(self.session)
        self.assertEqual((info["title"], info["cwd"], len(messages)), ("Fixture title", "/offline/example", 3))
        self.assertEqual((info["harness"], info["session"], info["path"]), ("claude", self.session, str(self.path)))
        self.assertEqual([m["role"] for m in messages], ["user", "assistant", "assistant"])
        self.assertEqual(info["last_time"], messages[-1]["timestamp"])
        self.assertNotIn("canary", json.dumps(messages))
        self.assertEqual(claude.page("info", self.session), info)
        self.assertEqual(claude.page("search", self.session, "canary")["matches"], [])

        result = claude.page("search", self.session, "proved", budget=256)
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["matches"][0]["text"]), 256)
        self.assertTrue(result["matches"][0]["has_more_in_message"])
        command = shlex.split(result["next_command"])
        paging = ["--budget-chars", "256", "--offset", "256", "--snapshot", info["snapshot_sha256"]]
        self.assertEqual(command, ["session-dns", "search", f"claude:{self.session}", "proved", *paging])
        rest = claude.page("search", self.session, "proved", budget=256, offset=256,
                           snapshot=info["snapshot_sha256"])
        self.assertFalse(rest["truncated"])
        self.assertNotIn("next_command", rest)
        self.assertEqual(rest["matches"][0]["char_offset"], 256)
        self.assertEqual(result["matches"][0]["text"] + rest["matches"][0]["text"], messages[1]["text"])

        page = claude.page("read", self.session, last=2, budget=256)
        self.assertEqual(shlex.split(page["next_command"]),
                         ["session-dns", "read", f"claude:{self.session}", *paging, "--last", "2"])
        # A query that looks like an option follows the options.
        dashed = shlex.split(claude.page("search", self.session, "-a", budget=256)["next_command"])
        self.assertEqual(dashed, ["session-dns", "search", *paging, "--", f"claude:{self.session}", "-a"])
        self.assertEqual([m["text"] for m in claude.page("read", self.session, last=1)["messages"]], ["final visible"])
        for options in ({"last": 0}, {"budget": 255}, {"budget": 64001}, {"offset": -1}):
            with self.subTest(options=options):
                self.error("invalid_argument", claude.page, "read", self.session, **options)
        self.error("invalid_argument", claude.page, "search", self.session, "  ")

        with self.path.open("a") as stream:
            stream.write("\n")
        self.assertRegex(self.error("snapshot_changed", claude.page, "read", self.session,
                                    snapshot=info["snapshot_sha256"]).message, "changed")

    def test_identity_collisions_and_symlinks(self):
        other = self.projects / "-other"
        other.mkdir()
        (other / str(uuid4())).write_bytes(b"irrelevant garbage")
        target = other / self.path.name
        target.symlink_to(self.path)
        self.error("invalid_path", claude.history, self.session)
        target.unlink()
        (self.projects / "-linked-project").symlink_to(other, target_is_directory=True)
        (other / "subagents").mkdir()
        (other / "subagents" / self.path.name).write_text("not a main transcript")
        claude.history(self.session)
        target.write_text("not read when resolving ambiguity")
        self.assertRegex(self.error("ambiguous_session", claude.history, self.session).message, "multiple")
        target.unlink()
        self.path.rename(other / "old")
        self.path.write_text(json.dumps({"type": "user", "uuid": str(uuid4()), "sessionId": str(uuid4())}))
        self.assertRegex(self.error("session_not_found", claude.history, self.session).message, "no matching")
        self.path.write_text("{incomplete")
        self.error("invalid_snapshot", claude.history, self.session)
        for bad in ("../../outside", self.session.upper(), "abc", None):
            with self.subTest(bad=bad):
                self.error("invalid_target", claude.history, bad)

    def test_configuration_directory_is_resolved_on_every_call(self):
        self.assertEqual(claude.history(self.session)[0]["path"], str(self.path))
        moved = self.root / "moved-home"
        moved_path = write_fixture(moved / "projects", self.session, project="-moved")
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(moved)}):
            self.assertEqual(claude.history(self.session)[0]["path"], str(moved_path))
        self.assertEqual(claude.history(self.session)[0]["path"], str(self.path))

        # Without CLAUDE_CONFIG_DIR the reader uses Claude Code's default directory.
        del os.environ["CLAUDE_CONFIG_DIR"]
        self.error("session_not_found", claude.history, self.session)
        default = write_fixture(self.root / "user/.claude/projects", self.session)
        self.assertEqual(claude.history(self.session)[0]["path"], str(default))

        os.environ["CLAUDE_CONFIG_DIR"] = "relative/home"
        self.error("invalid_path", claude.history, self.session)
        linked = self.root / "linked-home"
        linked.symlink_to(self.home, target_is_directory=True)
        os.environ["CLAUDE_CONFIG_DIR"] = str(linked)
        self.error("invalid_path", claude.history, self.session)

    def test_session_view_reads_claude_in_process(self):
        view = SessionView(type("Config", (), {"session_view": "/missing/session-view"}))
        ref = f"claude:{self.session.upper()}"
        with patch("session_dns.adapters.session_view.subprocess.run") as runner:
            self.assertEqual(view.info(ref)["session"], self.session)
            self.assertEqual([m["text"] for m in view.read(ref, last=1, scope="codex:reader")["messages"]],
                             ["final visible"])
            found = view.search(ref, "FINAL", scope="codex:reader", budget=256)
            self.assertEqual([m["text"] for m in found["matches"]], ["final visible"])
            self.error("invalid_target", view.read, "claude:abc")
            runner.assert_not_called()
            # Paging options belong to the Claude Code reader only.
            self.error("invalid_argument", view.read, "codex:other", offset=10)
            runner.assert_not_called()

    def test_adapter_offers_history_only(self):
        adapter = adapters_for(type("Config", (), {
            "db": str(self.root / "registry.sqlite3"), "codex_bridge": None, "socket_path": None,
            "agy_address": None, "agy_token": None,
        }))["claude"]
        self.assertFalse(adapter.supports_send or adapter.supports_spawn or adapter.supports_probe)
        self.assertEqual(adapter.probe(self.session)["state"], "unknown")
        self.error("unsupported_send", adapter.send, self.session, "prompt")
        self.error("unsupported_spawn", adapter.spawn, "/repo")


if __name__ == "__main__":
    unittest.main()
