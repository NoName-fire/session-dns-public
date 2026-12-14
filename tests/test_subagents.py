import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from session_dns import cli, subagents
from session_dns.config import Config
from session_dns.models import Error
from session_dns.service import Service

SESSION = "12345678-1234-1234-1234-123456789abc"
THREAD = "01a00000-0000-7000-8000-000000000001"


def assistant(*blocks, stop="end_turn", model="claude-test-1"):
    return {"type": "assistant", "timestamp": "2026-01-02T03:04:05.000Z",
            "message": {"role": "assistant", "model": model, "stop_reason": stop, "content": list(blocks)}}


def text(value):
    return {"type": "text", "text": value}


TOOL = {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}
PROMPT = {"type": "user", "timestamp": "2026-01-02T03:00:00.000Z",
          "message": {"role": "user", "content": "Do the work."}}
RESULT = {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1"}]}}


class Scratch(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        parent = Path(os.environ.get("TMPDIR") or ROOT / "tmp")
        parent.mkdir(exist_ok=True)
        scratch = tempfile.TemporaryDirectory(dir=parent)
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name).resolve()


class ClaudeSubagentTests(Scratch):
    def setUp(self):
        super().setUp()
        self.home = self.path / "claude"
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.home)
        project = self.home / "projects" / "-work-project"
        project.mkdir(parents=True)
        (project / f"{SESSION}.jsonl").write_text(json.dumps(PROMPT) + "\n")
        self.directory = project / SESSION / "subagents"

    def agent(self, agent, records, meta=None, age=0, meta_age=None):
        self.directory.mkdir(parents=True, exist_ok=True)
        transcript = self.directory / f"agent-{agent}.jsonl"
        transcript.write_text("".join(json.dumps(record) + "\n" for record in records))
        moment = time.time() - age
        if meta is not None:
            path = self.directory / f"agent-{agent}.meta.json"
            path.write_text(json.dumps(meta))
            stamp = moment if meta_age is None else time.time() - meta_age
            os.utime(path, (stamp, stamp))
        os.utime(transcript, (moment, moment))

    def rows(self):
        result = subagents.subagents("claude", SESSION)
        return {row["id"]: row for row in result["subagents"]}, result

    def test_fields_and_states(self):
        meta = {"agentType": "general-purpose", "description": "Fix the parser", "name": "parser", "model": "opus"}
        self.agent("done", [PROMPT, assistant(TOOL, stop="tool_use"), RESULT,
                            assistant(text("All fixed.\n\nTwo files changed."))], meta, age=50)
        self.agent("hooked", [PROMPT, assistant(text("Finished.")),
                              {"type": "attachment", "attachment": {"type": "hook_success",
                                                                    "hookEvent": "SubagentStop"}}], {}, age=60)
        self.agent("stopped", [PROMPT, {"type": "user", "message": {
            "role": "user", "content": [text("[Request interrupted by user]")]}}], {}, age=70)
        self.agent("busy", [PROMPT, assistant(text("Looking."), TOOL, stop="tool_use"), RESULT,
                            {"type": "api-request", "timestamp": "2026-01-02T03:05:00.000Z"}], {}, age=10)
        self.agent("stale", [PROMPT, assistant(TOOL, stop="tool_use")], {}, age=subagents.RUNNING_SECONDS + 60)
        self.agent("killed", [PROMPT, assistant(TOOL, stop="tool_use")], {"finished": True},
                   age=subagents.RUNNING_SECONDS + 60)
        # Finished once, then resumed: the transcript grew after the meta file said finished.
        self.agent("resumed", [PROMPT, assistant(TOOL, stop="tool_use")], {"finished": True}, age=5,
                   meta_age=3600)
        rows, result = self.rows()
        self.assertNotIn("subagents_total", result)
        self.assertEqual({key: row["state"] for key, row in rows.items()},
                         {"done": "done", "hooked": "done", "stopped": "done", "busy": "running", "stale": "unknown",
                          "killed": "done", "resumed": "running"})
        done = rows["done"]
        self.assertEqual((done["name"], done["type"], done["model"]), ("parser", "general-purpose", "claude-test-1"))
        self.assertEqual(done["summary"], "All fixed. Two files changed.")
        self.assertEqual(done["started_at"], "2026-01-02T03:00:00.000Z")
        self.assertTrue(done["last_active"].endswith("Z"))
        self.assertEqual(rows["busy"]["summary"], "Looking.")
        # Newest activity first.
        self.assertEqual(result["subagents"][0]["id"], "resumed")
        self.assertEqual(set(result["subagents"][0]), {"id", "name", "type", "model", "state", "started_at",
                                                       "last_active", "summary", "depth", "parent"})
        self.assertEqual({(row["depth"], row["parent"]) for row in result["subagents"]}, {(1, None)})

    def test_description_model_fallback_and_summary_limits(self):
        long = "word " * 100
        self.agent("a", [PROMPT, assistant(text("<system-reminder>hidden</system-reminder>" + long),
                                           model="<synthetic>")],
                   {"description": "Review the change", "model": "sonnet"})
        row = self.rows()[0]["a"]
        self.assertEqual((row["name"], row["model"]), ("Review the change", "sonnet"))
        self.assertEqual(len(row["summary"]), subagents.SUMMARY_CHARS)
        self.assertNotIn("hidden", row["summary"])
        self.assertNotIn("\n", row["summary"])

    def test_large_transcript_reads_only_its_ends(self):
        big = dict(PROMPT, message={"role": "user", "content": "x" * (subagents.TAIL_BYTES + 10)})
        self.agent("big", [big, big, assistant(text("Done."))], {})
        row = self.rows()[0]["big"]
        self.assertEqual((row["state"], row["summary"]), ("done", "Done."))
        # The first line does not fit the head window, so the file's creation time (where known) stands in.
        self.assertEqual(row["started_at"] is None, not hasattr(os.stat(self.directory), "st_birthtime"))

    def test_limit_counts_the_rest(self):
        for index in range(subagents.LIMIT + 3):
            self.agent(f"n{index:02d}", [PROMPT, assistant(text("ok"))], age=1000 - index)
        rows, result = self.rows()
        self.assertEqual(len(result["subagents"]), subagents.LIMIT)
        self.assertEqual(result["subagents_total"], subagents.LIMIT + 3)
        self.assertEqual(result["subagents_truncated"], 3)
        self.assertEqual(result["subagents"][0]["id"], f"n{subagents.LIMIT + 2:02d}")

    def test_a_running_subagent_is_listed_whatever_the_limit(self):
        done = [PROMPT, assistant(text("ok"))]
        self.agent("busy", [PROMPT, assistant(TOOL, stop="tool_use")], age=300)
        for index in range(3):
            self.agent(f"d{index}", done, age=10 + index)
        with patch.object(subagents, "LIMIT", 2):
            rows, result = self.rows()
        self.assertEqual((rows["busy"]["state"], result["subagents_running"], len(rows)), ("running", 1, 2))

    def test_nesting_follows_parent_agent_id(self):
        done = [PROMPT, assistant(text("ok"))]
        self.agent("lead", done, {"agentType": "general-purpose", "spawnDepth": 1}, age=400)
        self.agent("mid", done, {"spawnDepth": 2, "parentAgentId": "lead"}, age=300)
        self.agent("leaf", done, {"spawnDepth": 3, "parentAgentId": "mid"}, age=10)
        self.agent("solo", done, {"spawnDepth": 1}, age=100)
        self.agent("other", done, {"spawnDepth": 2, "parentAgentId": "lead"}, age=200)
        # A parent whose records are gone: listed at the depth the harness recorded, naming its parent.
        self.agent("orphan", done, {"spawnDepth": 2, "parentAgentId": "gone"}, age=500)
        rows = self.rows()[1]["subagents"]
        # The subtree with the newest activity comes first; each subagent is followed by the ones it started.
        self.assertEqual([(row["id"], row["depth"], row["parent"]) for row in rows], [
            ("lead", 1, None), ("mid", 2, "lead"), ("leaf", 3, "mid"), ("other", 2, "lead"), ("solo", 1, None),
            ("orphan", 2, "gone")])

    def test_limit_keeps_ancestors_with_their_subagents(self):
        done = [PROMPT, assistant(text("ok"))]
        self.agent("a", done, {"spawnDepth": 1}, age=400)
        self.agent("b", done, {"spawnDepth": 2, "parentAgentId": "a"}, age=300)
        self.agent("c", done, {"spawnDepth": 3, "parentAgentId": "b"}, age=10)
        self.agent("d", done, {"spawnDepth": 1}, age=100)
        with patch.object(subagents, "LIMIT", 2):
            result = self.rows()[1]
        # c needs b and a, which do not fit with d; b needs a, which does not fit either.
        self.assertEqual([(row["id"], row["depth"]) for row in result["subagents"]], [("d", 1), ("a", 1)])
        self.assertEqual((result["subagents_total"], result["subagents_truncated"]), (4, 2))

    def test_loop_of_parents_ends(self):
        done = [PROMPT, assistant(text("ok"))]
        self.agent("x", done, {"spawnDepth": 2, "parentAgentId": "y"}, age=10)
        self.agent("y", done, {"spawnDepth": 2, "parentAgentId": "x"}, age=20)
        self.agent("self", done, {"spawnDepth": 1, "parentAgentId": "self"}, age=30)
        rows = self.rows()[1]["subagents"]
        self.assertEqual(sorted(row["id"] for row in rows), ["self", "x", "y"])
        self.assertEqual(next(row for row in rows if row["id"] == "self")["parent"], None)

    def test_missing_records(self):
        # No subagents directory: readable, none.
        self.assertEqual(subagents.subagents("claude", SESSION), {"subagents": [], "subagents_running": 0})
        # No transcript, an invalid ID or no configuration directory: unreadable, so no key.
        self.assertIsNone(subagents.subagents("claude", "22345678-1234-1234-1234-123456789abc"))
        self.assertIsNone(subagents.subagents("claude", "not-a-session"))
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.path / "missing")
        self.assertIsNone(subagents.subagents("claude", SESSION))
        # A harness whose records are not read, and an invalid agy ID.
        self.assertIsNone(subagents.subagents("dsh", "x"))
        self.assertIsNone(subagents.subagents("agy", "x"))

    def test_links_and_odd_entries_are_skipped(self):
        self.agent("real", [PROMPT, assistant(text("ok"))])
        outside = self.path / "outside.jsonl"
        outside.write_text(json.dumps(PROMPT) + "\n")
        (self.directory / "agent-link.jsonl").symlink_to(outside)
        (self.directory / "agent-dir.jsonl").mkdir()
        (self.directory / "notes.txt").write_text("x")
        self.assertEqual(list(self.rows()[0]), ["real"])

    def test_reads_only(self):
        self.agent("a", [PROMPT, assistant(text("ok"))], {"name": "a"})
        before = {path: path.stat().st_mtime_ns for path in self.home.rglob("*")}
        self.rows()
        self.assertEqual({path: path.stat().st_mtime_ns for path in self.home.rglob("*")}, before)


class CodexSubagentTests(Scratch):
    def setUp(self):
        super().setUp()
        self.home = self.path / "codex"
        (self.home / "sessions").mkdir(parents=True)
        os.environ["CODEX_HOME"] = str(self.home)
        self.db = sqlite3.connect(self.home / "state_5.sqlite")
        self.addCleanup(self.db.close)
        self.db.executescript(
            "CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL, created_at INTEGER NOT NULL, "
            "updated_at INTEGER NOT NULL, title TEXT NOT NULL DEFAULT '', agent_nickname TEXT, agent_role TEXT, "
            "model TEXT, updated_at_ms INTEGER);"
            "CREATE TABLE thread_spawn_edges (parent_thread_id TEXT NOT NULL, child_thread_id TEXT NOT NULL "
            "PRIMARY KEY, status TEXT NOT NULL);")

    def child(self, thread, events, nickname=None, age=0, rollout=None, updated=0, parent=THREAD):
        path = rollout or self.home / "sessions" / f"rollout-{thread}.jsonl"
        path.write_text("".join(json.dumps({"timestamp": "2026-01-02T03:04:05.000Z", "type": kind,
                                            "payload": payload}) + "\n" for kind, payload in events))
        moment = time.time() - age
        os.utime(path, (moment, moment))
        self.db.execute("INSERT INTO threads (id, rollout_path, created_at, updated_at, agent_nickname, agent_role, "
                        "model, updated_at_ms) VALUES (?,?,?,?,?,?,?,?)",
                        (thread, str(path), 1767323045, 1767323045 + updated, nickname, "worker", "gpt-test",
                         (1767323045 + updated) * 1000))
        self.db.execute("INSERT INTO thread_spawn_edges VALUES (?,?,'open')", (parent, thread))
        self.db.commit()

    def test_children_states_and_summary(self):
        started = ("event_msg", {"type": "task_started"})
        self.child("c-done", [started, ("event_msg", {"type": "agent_message", "message": "Working."}),
                              ("event_msg", {"type": "task_complete", "last_agent_message": "Done:\nall green"})],
                   "Planck", updated=3)
        self.child("c-run", [started, ("event_msg", {"type": "agent_message", "message": "Checking."}),
                             ("response_item", {"type": "function_call"})], updated=2)
        self.child("c-old", [started], age=subagents.RUNNING_SECONDS + 60, updated=1)
        self.child("c-out", [("event_msg", {"type": "task_complete"})], rollout=self.path / "elsewhere.jsonl")
        result = subagents.subagents("codex", THREAD)
        rows = {row["id"]: row for row in result["subagents"]}
        self.assertEqual([row["id"] for row in result["subagents"]], ["c-done", "c-run", "c-old", "c-out"])
        self.assertEqual({key: row["state"] for key, row in rows.items()},
                         {"c-done": "done", "c-run": "running", "c-old": "unknown", "c-out": "unknown"})
        done = rows["c-done"]
        self.assertEqual((done["name"], done["type"], done["model"], done["summary"]),
                         ("Planck", "worker", "gpt-test", "Done: all green"))
        self.assertEqual(done["started_at"], "2026-01-02T03:04:05.000Z")
        self.assertEqual(rows["c-run"]["summary"], "Checking.")
        # A file outside CODEX_HOME is not read.
        self.assertIsNone(rows["c-out"]["summary"])
        self.assertEqual(subagents.subagents("codex", "01a00000-0000-7000-8000-000000000009"),
                         {"subagents": [], "subagents_running": 0})

    def test_grandchildren_nest_under_their_parent(self):
        done = [("event_msg", {"type": "task_complete", "last_agent_message": "ok"})]
        self.child("c1", done, updated=1)
        self.child("c2", done, updated=5, parent="c1")
        self.child("c3", done, updated=2, parent="c2")
        self.child("c4", done, updated=3)
        # Another thread's children are not this thread's.
        self.child("x1", done, updated=9, parent="01a00000-0000-7000-8000-000000000009")
        # An edge back to the member does not make it its own subagent.
        self.db.execute("INSERT INTO thread_spawn_edges VALUES ('c3', ?, 'open')", (THREAD,))
        self.db.commit()
        result = subagents.subagents("codex", THREAD)
        self.assertEqual([(row["id"], row["depth"], row["parent"]) for row in result["subagents"]], [
            ("c1", 1, None), ("c2", 2, "c1"), ("c3", 3, "c2"), ("c4", 1, None)])
        self.assertEqual(result["subagents"][2]["summary"], "ok")
        self.assertNotIn("subagents_total", result)
        with patch.object(subagents, "MAX_DEPTH", 2):
            shallow = subagents.subagents("codex", THREAD)
        self.assertEqual([row["id"] for row in shallow["subagents"]], ["c1", "c2", "c4"])
        with patch.object(subagents, "LIMIT", 2):
            capped = subagents.subagents("codex", THREAD)
        self.assertEqual([row["id"] for row in capped["subagents"]], ["c1", "c2"])
        self.assertEqual((capped["subagents_total"], capped["subagents_truncated"]), (4, 2))

    def test_running_subagents_survive_the_limit_and_are_all_counted(self):
        done, started = [("event_msg", {"type": "task_complete"})], [("event_msg", {"type": "task_started"})]
        # The oldest child has just started work; the twenty newer ones are finished.
        self.child("old-run", started, updated=0)
        for index in range(subagents.LIMIT):
            self.child(f"c{index:02d}", done, updated=10 + index)
        result = subagents.subagents("codex", THREAD)
        self.assertEqual((len(result["subagents"]), result["subagents_total"], result["subagents_running"]),
                         (subagents.LIMIT, subagents.LIMIT + 1, 1))
        self.assertIn(("old-run", "running"), [(row["id"], row["state"]) for row in result["subagents"]])
        # Counted even when the cap leaves no room to list it.
        with patch.object(subagents, "LIMIT", 0):
            self.assertEqual(subagents.subagents("codex", THREAD)["subagents_running"], 1)

    def test_a_parent_beyond_the_scan_is_listed_with_its_child(self):
        done = [("event_msg", {"type": "task_complete"})]
        self.child("p", done, updated=0)
        self.child("g", done, updated=50, parent="p")
        for index in range(3):
            self.child(f"s{index}", done, updated=10 + index)
        with patch.object(subagents, "SCAN_LIMIT", 3):
            result = subagents.subagents("codex", THREAD)
        self.assertEqual([(row["id"], row["depth"], row["parent"]) for row in result["subagents"]],
                         [("p", 1, None), ("g", 2, "p"), ("s2", 1, None), ("s1", 1, None)])

    def test_unreadable_state(self):
        self.db.execute("DROP TABLE thread_spawn_edges")
        self.db.commit()
        self.assertIsNone(subagents.subagents("codex", THREAD))
        os.environ["CODEX_HOME"] = str(self.path / "missing")
        self.assertIsNone(subagents.subagents("codex", THREAD))


CONVERSATION = "0a000000-0000-4000-8000-000000000001"


def conversation(number):
    return f"0a000000-0000-4000-8000-{number:012d}"


class AgySubagentTests(Scratch):
    def setUp(self):
        super().setUp()
        os.environ["HOME"] = os.environ["USERPROFILE"] = str(self.path)
        self.store = self.path / subagents.AGY_SUMMARIES
        self.store.parent.mkdir(parents=True)
        self.db = sqlite3.connect(self.store)
        self.addCleanup(self.db.close)
        # The columns agy's summary store has; text times as its Go driver writes them.
        self.db.executescript(
            "CREATE TABLE conversation_summaries (conversation_id text, title text NOT NULL DEFAULT '', "
            "preview text NOT NULL DEFAULT '', step_count integer NOT NULL DEFAULT 0, "
            "last_modified_time datetime NOT NULL, workspace_uris text NOT NULL DEFAULT '', "
            "status text NOT NULL DEFAULT '', agent_name text NOT NULL DEFAULT '', "
            "parent_conversation_id text NOT NULL DEFAULT '', nesting_depth integer NOT NULL DEFAULT 0, "
            "not_fully_idle numeric NOT NULL DEFAULT false, killed numeric NOT NULL DEFAULT false, "
            "last_user_input_time datetime NOT NULL DEFAULT '', PRIMARY KEY (conversation_id));"
            "CREATE TABLE conversation_parents (conversation_id TEXT PRIMARY KEY, parent_id TEXT NOT NULL) "
            "WITHOUT ROWID;")
        self.row(CONVERSATION, "", 0, "CASCADE_RUN_STATUS_RUNNING", age=0, title="The member")

    def row(self, conversation_id, parent, depth, status, age, agent_name="", title="", preview="", killed=0):
        moment = datetime.fromtimestamp(time.time() - age, timezone.utc)
        self.db.execute(
            "INSERT INTO conversation_summaries (conversation_id, title, preview, last_modified_time, status, "
            "agent_name, parent_conversation_id, nesting_depth, killed) VALUES (?,?,?,?,?,?,?,?,?)",
            (conversation_id, title, preview,
             f"{moment:%Y-%m-%d %H:%M:%S}.{moment.microsecond:06d}".rstrip("0").rstrip(".") + "+00:00",
             status, agent_name, parent, depth, killed))
        self.db.commit()

    def test_children_nest_with_state(self):
        idle, running = "CASCADE_RUN_STATUS_IDLE", "CASCADE_RUN_STATUS_RUNNING"
        self.row(conversation(2), CONVERSATION, 1, running, age=30, agent_name="research", preview="Reading\nfiles")
        self.row(conversation(3), conversation(2), 2, idle, age=10, agent_name="checker", title="Check links")
        self.row(conversation(4), CONVERSATION, 1, running, age=subagents.RUNNING_SECONDS + 60)
        self.row(conversation(5), CONVERSATION, 1, running, age=5, killed=1)
        self.row(conversation(6), conversation(9), 1, idle, age=1)
        result = subagents.subagents("agy", CONVERSATION.upper())
        rows = result["subagents"]
        self.assertEqual([(row["id"], row["depth"], row["parent"], row["state"]) for row in rows], [
            (conversation(5), 1, None, "done"), (conversation(2), 1, None, "running"),
            (conversation(3), 2, conversation(2), "done"), (conversation(4), 1, None, "unknown")])
        research, checker = rows[1], rows[2]
        self.assertEqual((research["name"], research["type"], research["model"], research["summary"]),
                         ("research", "research", None, "Reading files"))
        self.assertEqual((checker["name"], checker["type"], checker["started_at"]), ("Check links", "checker", None))
        self.assertTrue(checker["last_active"].endswith("Z"))
        self.assertEqual(set(research), {"id", "name", "type", "model", "state", "started_at", "last_active",
                                         "summary", "depth", "parent"})
        self.assertEqual(subagents.subagents("agy", conversation(7)), {"subagents": [], "subagents_running": 0})

    def test_missing_or_unknown_store_gives_no_key(self):
        self.assertIsNone(subagents.subagents("agy", "not-a-conversation"))
        self.db.close()
        os.rename(self.store, self.path / "moved.db")
        self.assertIsNone(subagents.subagents("agy", CONVERSATION))
        self.assertFalse(self.store.exists())
        os.symlink(self.path / "moved.db", self.store)
        self.assertIsNone(subagents.subagents("agy", CONVERSATION))
        self.store.unlink()
        other = sqlite3.connect(self.store)
        other.execute("CREATE TABLE conversation_summaries (conversation_id text)")
        other.commit()
        other.close()
        self.assertIsNone(subagents.subagents("agy", CONVERSATION))

    def test_reads_only(self):
        self.row(conversation(2), CONVERSATION, 1, "CASCADE_RUN_STATUS_IDLE", age=1)
        self.db.close()
        before = {path: path.stat().st_mtime_ns for path in self.path.rglob("*")}
        self.assertEqual(len(subagents.subagents("agy", CONVERSATION)["subagents"]), 1)
        self.assertEqual({path: path.stat().st_mtime_ns for path in self.path.rglob("*")}, before)


class TreeSubagentTests(Scratch):
    def setUp(self):
        super().setUp()
        for name in ("CODEX_THREAD_ID", "DSH_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID", "CLAUDE_CODE_SESSION_ID"):
            os.environ.pop(name, None)
        (self.path / "room").mkdir()
        config = Config(str(self.path / "db"), "test", "/missing/view", "/missing/bridge", "/missing/sock")
        self.service = Service(config, self_ref="agy:lead")
        self.addCleanup(self.service.close)
        self.service.adapters["agy"] = MagicMock(supports_send=True, supports_probe=True)
        self.service.view = MagicMock()
        self.service.view.info.side_effect = Error("missing", "Transcript unavailable.")
        self.service.group_create("room", [self.path / "room"])
        self.service.join("room/lead", role="lead")
        self.service.join("room/claude", f"claude:{SESSION}")

    def test_flag_adds_rows_only_when_asked(self):
        row = {"id": "a1", "name": "parser", "type": "general-purpose", "model": "m", "state": "running",
               "started_at": None, "last_active": None, "summary": "Line one"}

        def fake(harness, native_id):
            return {"subagents": [row], "subagents_total": 25} if harness == "claude" else None

        with patch.object(subagents, "subagents", side_effect=fake) as reader:
            plain = self.service.tree()
            reader.assert_not_called()
            result = self.service.tree(subagents=True)
        for node in plain["roots"]:
            self.assertNotIn("subagents", node)
        nodes = {node["ref"]: node for node in result["roots"]}
        self.assertEqual(nodes["room/claude"]["subagents"], [row])
        self.assertEqual(nodes["room/claude"]["subagents_total"], 25)
        self.assertNotIn("subagents", nodes["room/lead"])
        text = cli._tree_result(result)
        self.assertIn("  ~ subagent parser | general-purpose | m | running | Line one", text)
        self.assertIn("  ~ 24 more subagent(s)", text)
        self.assertEqual(cli._build_parser().parse_args(["tree", "--subagents"]).subagents, True)

    def test_text_indents_by_depth(self):
        def row(agent, depth, parent):
            return {"id": agent, "name": None, "type": None, "model": None, "state": "done", "started_at": None,
                    "last_active": None, "summary": None, "depth": depth, "parent": parent}

        rows = [row("lead", 1, None), row("mid", 2, "lead"), row("leaf", 3, "mid"), row("solo", 1, None),
                row("orphan", 2, "gone")]

        def fake(harness, native_id):
            if harness != "claude":
                return None
            return {"subagents": rows, "subagents_total": 7, "subagents_truncated": 2}

        with patch.object(subagents, "subagents", side_effect=fake):
            text = cli._tree_result(self.service.tree(subagents=True))
        lines = text.splitlines()
        member = next(index for index, line in enumerate(lines) if line.startswith("room/claude"))
        self.assertEqual(lines[member + 1:member + 7], [
            "  ~ subagent lead | done", "    ~ subagent mid | done", "      ~ subagent leaf | done",
            "  ~ subagent solo | done", "    ~ subagent orphan | done | under gone", "  ~ 2 more subagent(s)"])


if __name__ == "__main__":
    unittest.main()
