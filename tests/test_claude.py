from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shlex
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

from session_dns.adapters import SessionView, adapters_for, claude
from session_dns.config import Config
from session_dns.models import Error
from test_opening import git, repository  # noqa: E402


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


def write_compacted(projects, session, project="-offline-compacted", earlier=True):
    """Write a conversation compacted twice, as Claude Code writes it: each compaction is a boundary row
    without a parent whose logicalParentUuid names the end of the chain before it, then a summary row.
    The first boundary names its logical parent, the second names one that is not in the file. After the
    first boundary the harness re-attaches a message verbatim. Without earlier, the file starts at a
    boundary whose history is elsewhere."""
    directory = projects / project
    directory.mkdir(parents=True, exist_ok=True)
    rows, tip, clock = [], None, iter(range(60))
    ids = {}

    def record(name, kind, content, *, parent="tip", stamp=None, **extra):
        nonlocal tip
        uid = str(uuid4())
        message = {"role": kind, "content": content if kind == "user" else [{"type": "text", "text": content}]}
        if kind == "assistant":
            message["id"] = f"msg-{name}"
        rows.append({"type": kind, "sessionId": session, "uuid": uid, "parentUuid": tip if parent == "tip" else parent,
                     "timestamp": stamp or f"2026-11-24T06:{next(clock):02d}:00.000Z", "cwd": "/offline/example",
                     "message": message, **extra})
        ids[name] = (uid, rows[-1]["timestamp"])
        tip = uid

    def boundary(name, logical, summary):
        nonlocal tip
        uid = str(uuid4())
        rows.append({"type": "system", "subtype": "compact_boundary", "sessionId": session, "uuid": uid,
                     "parentUuid": None, "logicalParentUuid": logical, "content": "Conversation compacted",
                     "timestamp": f"2026-11-24T06:{next(clock):02d}:00.000Z", "isMeta": False})
        tip = uid
        record(name, "user", "This session is being continued from a previous conversation that ran out of "
               "context. The summary below covers the earlier portion of the conversation.\n\nSummary:\n"
               + summary, isCompactSummary=True, isVisibleInTranscriptOnly=True)

    if earlier:
        record("u0", "user", "first request: build the reader")
        record("a1", "assistant", "first answer")
        record("u2", "user", "second request: add paging")
        record("a3", "assistant", "paging added")
        boundary("s1", ids["a3"][0], "1. Built the reader <system-reminder>canary-reminder</system-reminder>and "
                 "added paging.")
        record("u2-again", "user", "second request: add paging", stamp=ids["u2"][1])
        record("a4", "assistant", "after the first compaction")
        boundary("s2", str(uuid4()), "2. Paging works; compactions next.")
    else:
        boundary("s2", str(uuid4()), "2. Continued from elsewhere.")
    record("u5", "user", "latest request: read compactions")
    record("a6", "assistant", "latest answer")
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
        env = patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.home), "HOME": str(self.root / "user"),
                                      "USERPROFILE": str(self.root / "user")})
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

    def test_history_crosses_compactions_and_shows_their_summaries(self):
        from session_dns import reading
        session = str(uuid4())
        write_compacted(self.projects, session)
        info, messages = claude.history(session)
        self.assertEqual([(m["kind"], m["role"], m["text"][:14]) for m in messages], [
            ("message", "user", "first request:"), ("message", "assistant", "first answer"),
            ("message", "user", "second request"), ("message", "assistant", "paging added"),
            ("compaction", "summary", "This session i"), ("message", "assistant", "after the firs"),
            ("compaction", "summary", "This session i"), ("message", "user", "latest request"),
            ("message", "assistant", "latest answer")])
        # The re-attached message is listed once; an injected block in a summary is removed, not the summary.
        self.assertEqual(sum(m["text"] == "second request: add paging" for m in messages), 1)
        self.assertNotIn("canary", json.dumps(messages))
        self.assertTrue(messages[4]["text"].endswith("1. Built the reader and added paging."))

        def read(**options):
            return reading.read(None, f"claude:{session}", reading.selection(**options))

        outline = read(outline=True)
        self.assertEqual([row["index"] for row in outline["outline"]], list(range(9)))
        self.assertEqual(reading.outline_line(outline["outline"][4]),
                         f"   4  2026-11-24T06:04:00Z  [compaction]  {len(messages[4]['text']):>6} chars  "
                         "1. Built the reader and added paging.")
        compactions = read(compactions=True)
        self.assertEqual([(row["index"], row["preview"]) for row in compactions["outline"]],
                         [(4, "1. Built the reader and added paging."), (6, "2. Paging works; compactions next.")])
        self.assertEqual([row["index"] for row in read(compactions=True, start=5)["outline"]], [6])
        # --from on a compaction row reads its summary; --first 1 is the true first message; --last is the end.
        summary = read(start=4, count=1)
        self.assertEqual([(m["role"], m["text"]) for m in summary["messages"]], [("summary", messages[4]["text"])])
        self.assertEqual(read(first=1)["messages"][0]["text"], "first request: build the reader")
        self.assertEqual([m["text"] for m in read(last=2)["messages"]], ["latest request: read compactions",
                                                                         "latest answer"])
        # search covers the whole history, summaries included.
        self.assertEqual([m["role"] for m in claude.page("search", session, "paging")["matches"]],
                         ["user", "assistant", "summary", "summary"])

        # A boundary whose earlier history is not in the file says so in its own row.
        alone = str(uuid4())
        write_compacted(self.projects, alone, project="-offline-alone", earlier=False)
        _, rows = claude.history(alone)
        self.assertEqual([(m["kind"], m["text"][:20]) for m in rows], [
            ("gap", "[earlier history not"), ("compaction", "This session is bein"),
            ("message", "latest request: read"), ("message", "latest answer")])
        self.assertIn("[earlier history not in this transcript]",
                      reading.outline_line(reading.read(None, f"claude:{alone}",
                                                        reading.selection(outline=True))["outline"][0]))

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
        # A configuration directory reached through a link is followed once, as Claude Code does.
        linked = self.root / "linked-home"
        linked.symlink_to(self.home, target_is_directory=True)
        os.environ["CLAUDE_CONFIG_DIR"] = str(linked)
        self.assertEqual(claude.history(self.session)[0]["path"], str(linked / "projects/-offline-example" /
                                                                    self.path.name))

    def test_a_linked_home_is_followed_and_links_below_it_are_not(self):
        # The owner keeps Claude Code's data elsewhere and ~/.claude is a link to it.
        del os.environ["CLAUDE_CONFIG_DIR"]
        elsewhere = self.root / "volume" / "claude-data"
        session = str(uuid4())
        write_dialogue(elsewhere / "projects", session, ["first request", "first answer"])
        (self.root / "user").mkdir()
        (self.root / "user/.claude").symlink_to(elsewhere, target_is_directory=True)
        info, messages = claude.history(session)
        self.assertEqual(info["path"], str(self.root / "user/.claude/projects/-offline-dialogue" / f"{session}.jsonl"))
        self.assertEqual([m["text"] for m in messages], ["first request", "first answer"])
        from session_dns import reading
        outline = reading.read(None, f"claude:{session}", reading.selection(outline=True))
        self.assertEqual([row["preview"] for row in outline["outline"]], ["first request", "first answer"])

        # Below the home nothing is followed: a linked transcript is refused, a linked project is not read.
        hidden = self.root / "hidden"
        other = str(uuid4())
        write_dialogue(hidden, other, ["behind a link"], project="-real")
        (elsewhere / "projects/-linked").symlink_to(hidden / "-real", target_is_directory=True)
        self.error("session_not_found", claude.history, other)
        (elsewhere / "projects/-offline-dialogue" / f"{other}.jsonl").symlink_to(hidden / "-real" / f"{other}.jsonl")
        self.assertRegex(self.error("invalid_path", claude.history, other).message, "symbolic link")

        # A link that leads nowhere is a missing directory, not a crash.
        (self.root / "user/.claude").unlink()
        (self.root / "user/.claude").symlink_to(self.root / "unplugged", target_is_directory=True)
        self.assertRegex(self.error("session_not_found", claude.history, session).message, "does not exist")
        (self.root / "user/.claude").unlink()
        (self.root / "user/.claude").symlink_to(self.root / "user/.claude")
        self.error("invalid_path", claude.history, session)

        # A home that belongs to someone else stays refused, and says why.
        (self.root / "user/.claude").unlink()
        (self.root / "user/.claude").symlink_to(elsewhere, target_is_directory=True)
        if hasattr(os, "getuid"):  # Windows has no owner uid to compare; the reader skips that check there.
            with patch("session_dns.adapters.claude._uid", return_value=os.getuid() + 1):
                self.assertRegex(self.error("invalid_path", claude.history, session).message, "another user")
        (self.root / "user/.claude").unlink()
        (self.root / "user/.claude").write_text("not a directory")
        self.assertRegex(self.error("invalid_path", claude.history, session).message, "not a directory")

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

    def test_sessions_session_dns_did_not_create_offer_history_only(self):
        adapter = adapters_for(type("Config", (), {
            "db": str(self.root / "registry.sqlite3"), "codex_bridge": None, "socket_path": None,
            "agy_address": None, "agy_token": None,
        }))["claude"]
        self.assertFalse(adapter.supports_send or adapter.supports_probe or adapter.supports_late_notice)
        for capability in ("send", "late_notice", "probe"):
            self.assertFalse(adapter.session_supports(self.session, capability))
        self.assertEqual(adapter.probe(self.session)["state"], "unknown")
        self.error("unsupported_send", adapter.send, self.session, "prompt")
        self.error("unsupported_send", adapter.send_notice, self.session, text="notice")
        # Spawn is offered; without a claude executable it cannot run.
        self.assertTrue(adapter.supports_spawn)
        self.error("bridge_unavailable", adapter.spawn, "/repo")


FAKE_CLAUDE = """\
import json, os, sys, time, uuid
from pathlib import Path

root = Path(os.environ["FAKE_CLAUDE_ROOT"])
args = sys.argv[1:]
prompt = args[args.index("--") + 1]
options = args[:args.index("--")]
session = options[options.index("--session-id") + 1] if "--session-id" in options else None
resumed = options[options.index("--resume") + 1] if "--resume" in options else None
started = time.time()
projects = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / "-fake"
known = resumed and (projects / (resumed + ".jsonl")).exists()
if session and not os.environ.get("FAKE_CLAUDE_FAIL_EARLY"):
    projects.mkdir(parents=True, exist_ok=True)
    (projects / (session + ".jsonl")).touch()
time.sleep(float(os.environ.get("FAKE_CLAUDE_SLEEP") or 0))
with (root / "calls.jsonl").open("a") as calls:
    print(json.dumps({"argv": args, "cwd": os.getcwd(), "prompt": prompt, "start": started, "end": time.time(),
                      "env": sorted(key for key in os.environ if key.startswith(("CLAUDE", "CODEX", "ANTHROPIC")))}),
          file=calls)
failed = os.environ.get("FAKE_CLAUDE_FAIL") or os.environ.get("FAKE_CLAUDE_FAIL_EARLY") or (resumed and not known)
print(json.dumps({"type": "result", "is_error": bool(failed), "session_id": session or resumed or str(uuid.uuid4()),
                  "result": "fake claude failure" if failed else "reply to " + prompt}))
sys.exit(1 if failed else 0)
"""


class ClaudeTurnCase(unittest.TestCase):
    def setUp(self):
        parent = Path(os.environ.get("TMPDIR") or ROOT / "tmp")
        parent.mkdir(exist_ok=True)
        scratch = tempfile.TemporaryDirectory(prefix="claude-", dir=parent)
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.fake = self.root / "fake-claude"
        self.fake.mkdir()
        self.cwd = self.root / "project"
        self.cwd.mkdir()
        self.home = self.root / "claude-home"
        self.home.mkdir()
        self.state = self.root / "state" / "claude"
        self.registry = self.root / "state" / "registry.sqlite3"
        self.executable = self.root / "bin" / "claude"
        self.executable.parent.mkdir()
        self.executable.write_text(f"#!{sys.executable}\n{FAKE_CLAUDE}", encoding="utf-8")
        self.executable.chmod(0o700)
        env = patch.dict(os.environ, {"HOME": str(self.root / "user"), "USERPROFILE": str(self.root / "user"),
                                      "FAKE_CLAUDE_ROOT": str(self.fake),
                                      "CLAUDE_CONFIG_DIR": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        for name in ("FAKE_CLAUDE_FAIL", "FAKE_CLAUDE_FAIL_EARLY", "FAKE_CLAUDE_SLEEP", "SESSION_DNS_CLAUDE",
                     "CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "DSH_SESSION_ID",
                     "ANTIGRAVITY_CONVERSATION_ID"):
            os.environ.pop(name, None)

    def calls(self):
        path = self.fake / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def until(self, check, what, timeout=60):
        deadline = time.monotonic() + timeout
        while not check():
            self.assertLess(time.monotonic(), deadline, what)
            time.sleep(0.05)

    def error(self, code, method, *args, **kwargs):
        with self.assertRaises(Error) as ctx:
            method(*args, **kwargs)
        self.assertEqual(ctx.exception.code, code)
        return ctx.exception


class ClaudeTurnTests(ClaudeTurnCase):
    def setUp(self):
        super().setUp()
        self.adapter = adapters_for(Config(str(self.registry), "test", "/missing/view", "/missing/bridge",
                                           "/missing/sock", claude=str(self.executable)))["claude"]

    def settle(self, session):
        self.until(lambda: self.adapter.probe(session)["state"] != "live:running", "the fake turn did not finish")

    def spawn(self, **options):
        return self.adapter.spawn(str(self.cwd), **options)

    def open_elsewhere(self, session, pid):
        """Write the process file a Claude Code process keeps while it has session open."""
        processes = self.home / claude.PROCESSES
        processes.mkdir(exist_ok=True)
        (processes / f"{pid}.json").write_text(json.dumps({"pid": pid, "sessionId": session}), encoding="utf-8")

    def test_spawn_chooses_the_session_id_and_records_options(self):
        receipt = self.spawn(model="haiku", effort="low", name="room/worker")
        session = receipt["threadId"]
        self.assertEqual(receipt, {"status": "created", "threadId": session, "model": "haiku"})
        call, = self.calls()
        self.assertEqual(call["cwd"], str(self.cwd))
        argv = call["argv"]
        self.assertEqual(argv[:4], ["-p", "--session-id", session, "--model"])
        self.assertEqual(argv[argv.index("--effort") + 1], "low")
        self.assertEqual(argv[argv.index("-n") + 1], "room/worker")
        self.assertEqual(argv[-4:-1], ["--output-format", "json", "--"])
        self.assertIn('"room/worker"', call["prompt"])
        self.assertIn("READY", call["prompt"])
        # Nothing that changes permissions, hooks or settings.
        for option in ("--permission-mode", "--dangerously-skip-permissions", "--settings", "--bare",
                       "--setting-sources"):
            self.assertNotIn(option, argv)
        record = self.state / f"{session}.json"
        self.assertEqual(json.loads(record.read_text()), {"cwd": str(self.cwd), "model": "haiku", "effort": "low"})
        if os.name != "nt":  # Windows keeps no POSIX modes.
            self.assertEqual(stat.S_IMODE(record.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        probe = self.adapter.probe(session)
        self.assertEqual((probe["state"], probe["source"]), ("live:idle", claude.CLI_SOURCE))
        for capability in ("send", "late_notice", "probe"):
            self.assertTrue(self.adapter.session_supports(session.upper(), capability))
        self.assertNotIn("--model", self.calls()[-1]["argv"][:3])
        self.spawn()
        self.assertNotIn("-n", self.calls()[-1]["argv"])

    def test_a_charter_is_appended_to_the_system_prompt_of_every_turn(self):
        session = self.spawn(charter="Be brief.")["threadId"]
        path = self.state / f"{session}.charter.md"
        created, = self.calls()
        self.assertEqual(created["argv"][created["argv"].index("--append-system-prompt-file") + 1], str(path))
        self.assertEqual(path.read_text(encoding="utf-8"), "Be brief.\n")
        if os.name != "nt":  # Windows keeps no POSIX modes.
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(json.loads((self.state / f"{session}.json").read_text())["charter"], str(path))
        # Every later turn passes it again: after a compaction the system prompt is rendered anew.
        self.adapter.send(session, "first")
        self.until(lambda: len(self.calls()) == 2, "the turn did not run")
        self.settle(session)
        self.assertEqual(self.calls()[-1]["argv"], ["-p", "--resume", session, "--append-system-prompt-file",
                                                    str(path), "--output-format", "json", "--", "first"])
        # Without its copy a turn still runs, without the option.
        path.unlink()
        self.adapter.send(session, "second")
        self.until(lambda: len(self.calls()) == 3, "the turn did not run")
        self.settle(session)
        self.assertNotIn("--append-system-prompt-file", self.calls()[-1]["argv"])
        # A spawn that created no session leaves no copy behind.
        os.environ["FAKE_CLAUDE_FAIL_EARLY"] = "1"
        self.error("bridge_failed", self.spawn, charter="Be brief.")
        self.assertEqual(sorted(self.state.glob("*.charter.md")), [])

    def test_a_charter_that_cannot_be_written_creates_no_session(self):
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.state.write_text("not a folder", encoding="utf-8")
        self.assertIn("No session was created", self.error("bridge_unavailable", self.spawn, charter="x").message)
        self.assertEqual(self.calls(), [])

    def test_turns_queue_in_order_with_the_recorded_options(self):
        session = self.spawn(model="haiku")["threadId"]
        os.environ["FAKE_CLAUDE_SLEEP"] = "1"
        started = time.monotonic()
        first = self.adapter.send(session, "-p --model opus: first")
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual((first["status"], first["threadId"]), ("queued", session))
        self.assertEqual(self.adapter.probe(session)["state"], "live:running")
        self.assertEqual(self.adapter.send(session, "second")["status"], "queued")
        self.until(lambda: len(self.calls()) == 3, "both turns were not run")
        self.settle(session)
        one, two = self.calls()[1:]
        self.assertEqual([one["prompt"], two["prompt"]], ["-p --model opus: first", "second"])
        self.assertGreaterEqual(two["start"], one["end"])
        self.assertEqual(one["argv"], ["-p", "--resume", session, "--model", "haiku", "--output-format", "json", "--",
                                       "-p --model opus: first"])
        self.assertEqual(one["cwd"], str(self.cwd))
        log = self.state / f"{session}.log"
        self.assertIn('"reply to second"', log.read_text())
        if os.name != "nt":  # Windows keeps no POSIX modes.
            self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)

    def test_turns_do_not_inherit_the_callers_session(self):
        caller = {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": str(uuid4()), "CLAUDE_CODE_ENTRYPOINT": "cli",
                  "CLAUDE_CODE_MESSAGING_TOKEN": "fixture-token", "CLAUDE_AGENT_SDK_VERSION": "0",
                  "CLAUDE_EFFORT": "max", "CLAUDE_PID": "1", "CODEX_THREAD_ID": "fixture-thread",
                  "ANTHROPIC_BASE_URL": "http://127.0.0.1:9", "CLAUDE_CONFIG_DIR": str(self.home)}
        with patch.dict(os.environ, caller):
            session = self.spawn()["threadId"]
            self.adapter.send(session, "hello")
            self.until(lambda: len(self.calls()) == 2, "the turn did not run")
        for call in self.calls():
            self.assertLessEqual({"ANTHROPIC_BASE_URL", "CLAUDE_CONFIG_DIR"}, set(call["env"]))
            self.assertFalse(set(caller) - {"ANTHROPIC_BASE_URL", "CLAUDE_CONFIG_DIR"} & set(call["env"]))
            self.assertFalse([key for key in call["env"] if key.startswith(("CLAUDE_CODE_", "CLAUDE_AGENT_SDK_"))])

    def test_a_session_open_in_another_process_takes_no_turn(self):
        session = self.spawn()["threadId"]
        self.open_elsewhere(session, os.getpid())
        self.assertFalse(self.adapter.session_supports(session, "send"))
        self.assertFalse(self.adapter.session_supports(session, "late_notice"))
        self.assertTrue(self.adapter.session_supports(session, "probe"))
        self.assertIn("another Claude Code process", self.adapter.probe(session)["reason"])
        self.error("target_busy", self.adapter.send, session, "hello")
        self.error("target_busy", self.adapter.send_notice, session, text="notice")
        self.assertFalse((self.state / f"{session}.notice").exists())
        # A session-dns turn of our own still running makes later sends queue.
        ours = os.open(self.state / f"{session}.lock", os.O_RDWR | os.O_CREAT, 0o600)
        portable.flock(ours, portable.LOCK_EX)
        self.assertTrue(self.adapter.session_supports(session, "send"))
        self.assertEqual(self.adapter.send(session, "queued behind ours")["status"], "queued")
        os.close(ours)
        self.until(lambda: len(self.calls()) == 2, "the queued turn did not run")
        self.settle(session)
        # A process file whose process is gone does not count.
        dead = subprocess.Popen([sys.executable, "-c", ""])
        dead.wait()
        (self.home / claude.PROCESSES / f"{os.getpid()}.json").unlink()
        self.open_elsewhere(session, dead.pid)
        self.assertTrue(self.adapter.session_supports(session, "send"))

    def test_spawn_failures_keep_a_session_that_was_written(self):
        os.environ["FAKE_CLAUDE_FAIL_EARLY"] = "1"
        failure = self.error("bridge_failed", self.spawn)
        self.assertEqual((failure.message, failure.details), ("fake claude failure", {}))
        self.assertFalse(self.state.exists() and any(self.state.iterdir()))
        del os.environ["FAKE_CLAUDE_FAIL_EARLY"]
        os.environ["FAKE_CLAUDE_FAIL"] = "1"
        failure = self.error("bridge_failed", self.spawn)
        session = failure.details["receipt"]["threadId"]
        self.assertTrue((self.state / f"{session}.json").is_file())
        del os.environ["FAKE_CLAUDE_FAIL"]
        os.environ["FAKE_CLAUDE_SLEEP"] = "5"
        with patch.object(claude, "SPAWN_TIMEOUT", 0.5):
            failure = self.error("bridge_timeout", self.spawn)
        self.assertTrue(failure.details["unconfirmed"])
        self.assertTrue((self.state / f"{failure.details['receipt']['threadId']}.json").is_file())
        self.adapter.executable = None
        self.assertEqual(self.error("bridge_unavailable", self.spawn).message, "claude executable is unavailable.")
        self.assertFalse(self.adapter.session_supports(session, "send"))

    def test_a_late_notice_runs_only_when_one_is_due(self):
        session = self.spawn()["threadId"]
        marker = self.state / f"{session}.notice"
        script = self.root / "callback.py"
        script.write_text("import os, sys\nprint(open(os.environ['FAKE_CLAUDE_ROOT'] + '/answer').read())\n")
        self.adapter.notice_command = [sys.executable, str(script)]
        for answer, prompts in (('{"notice": null}', []), ('{"notice": "fresh text"}', ["fresh text"])):
            with self.subTest(answer=answer):
                (self.fake / "answer").write_text(answer)
                before = len(self.calls())
                turn = os.open(self.state / f"{session}.lock", os.O_RDWR | os.O_CREAT, 0o600)
                portable.flock(turn, portable.LOCK_EX)
                receipt = self.adapter.send_notice(session, text="given text")
                self.assertEqual(receipt, {"status": "queued", "threadId": session, "late": True})
                self.assertEqual(self.adapter.send_notice(session, text="again")["merged"], True)
                os.close(turn)
                self.until(lambda: not marker.exists() and self.adapter.probe(session)["state"] == "live:idle",
                           "the notice runner did not finish")
                self.assertEqual([call["prompt"] for call in self.calls()[before:]], prompts)
        self.assertEqual(json.loads(self.adapter._callback(session))["argv"][-1], str(Path(script)))

    def test_executable_comes_from_the_environment_or_path(self):
        with patch.dict(os.environ, {"SESSION_DNS_CLAUDE": "/chosen/claude", "PATH": str(self.executable.parent)}):
            self.assertEqual(Config.from_env().claude, "/chosen/claude")
            del os.environ["SESSION_DNS_CLAUDE"]
            if os.name == "nt":  # Windows finds a name on PATH only with a PATHEXT extension.
                stand_in = self.executable.with_name("claude.exe")
                stand_in.touch()
                self.assertEqual(os.path.normcase(Config.from_env().claude), os.path.normcase(str(stand_in)))
            else:
                self.assertEqual(Config.from_env().claude, str(self.executable))
            os.environ["PATH"] = str(self.root / "empty")
            self.assertIsNone(Config.from_env().claude)


class ClaudeProcessStateTests(ClaudeTurnCase):
    """The state of a session session-dns did not create, from the process file of the Claude Code process that
    has it open: shown by tree --live and live cards, never used to judge a turn's end."""

    def setUp(self):
        super().setUp()
        self.config = Config(str(self.registry), "test", "/missing/view", "/missing/bridge", "/missing/sock",
                             claude=str(self.executable), hosts="")
        self.adapter = adapters_for(self.config)["claude"]
        self.processes = self.home / claude.PROCESSES
        self.processes.mkdir()
        dead = subprocess.Popen([sys.executable, "-c", ""])
        dead.wait()
        self.dead = dead.pid
        self.sessions = {name: str(uuid4()) for name in ("busy", "idle", "waiting", "dead", "odd", "closed")}

    def write(self, name, pid, status, **extra):
        process = {"pid": pid, "sessionId": self.sessions[name], "kind": "interactive", "entrypoint": "cli",
                   "status": status, "statusUpdatedAt": 1000, "messagingSocketPath": "/canary/socket",
                   "name": "canary-name", "cwd": "/canary/cwd", **extra}
        (self.processes / f"{name}.json").write_text(json.dumps(process), encoding="utf-8")

    def fixtures(self):
        self.write("busy", os.getpid(), "busy", entrypoint="claude-desktop")
        self.write("idle", os.getpid(), "idle")
        self.write("waiting", os.getpid(), "waiting", waitingFor="input needed")
        self.write("dead", self.dead, "busy")
        self.write("odd", os.getpid(), "thinking")
        (self.processes / "malformed.json").write_text('{"pid": ', encoding="utf-8")
        (self.processes / "list.json").write_text("[1, 2]", encoding="utf-8")

    def test_process_files_map_to_live_states(self):
        self.fixtures()
        scan = {}
        with patch.object(claude, "_process_files", wraps=claude._process_files) as read:
            seen = {name: self.adapter.observe(session, scan) for name, session in self.sessions.items()}
        # One read of the directory for every session of the run.
        self.assertEqual(read.call_count, 1)
        self.assertEqual({name: item and item["state"] for name, item in seen.items()},
                         {"busy": "live:running", "idle": "live:idle", "waiting": "live:blocked", "dead": None,
                          "odd": None, "closed": None})
        self.assertEqual(seen["busy"]["source"], claude.PROCESS_SOURCE)
        self.assertIn("claude-desktop", seen["busy"]["reason"])
        self.assertIn("input needed", seen["waiting"]["reason"])
        self.assertNotIn("canary", json.dumps(seen))
        # Still not a probe: wait, the supervisor and delivery do not judge by it.
        self.assertFalse(self.adapter.session_supports(self.sessions["busy"], "probe"))
        self.assertEqual(self.adapter.probe(self.sessions["busy"])["state"], "unknown")
        # Two live processes with one session open: the newest status wins.
        self.write("idle", os.getpid(), "idle", statusUpdatedAt=1000, sessionId=self.sessions["busy"])
        self.assertEqual(self.adapter.observe(self.sessions["busy"], {})["state"], "live:running")
        self.write("idle", os.getpid(), "idle", statusUpdatedAt=2000, sessionId=self.sessions["busy"])
        self.assertEqual(self.adapter.observe(self.sessions["busy"], {})["state"], "live:idle")

    def test_too_many_files_or_none_say_nothing(self):
        self.assertIsNone(self.adapter.observe(self.sessions["busy"], {}))
        self.fixtures()
        with patch.object(claude, "MAX_PROCESSES", 3):
            self.assertIsNone(self.adapter.observe(self.sessions["busy"], {}))
        self.assertIsNone(self.adapter.observe("not-a-uuid", {}))
        # A session session-dns created keeps its own probe.
        session = self.adapter.spawn(str(self.cwd))["threadId"]
        self.processes.joinpath("busy.json").write_text(json.dumps(
            {"pid": os.getpid(), "sessionId": session, "status": "busy"}), encoding="utf-8")
        self.assertIsNone(self.adapter.observe(session, {}))

    def test_tree_and_cards_show_the_state_and_front_ends_fill_in(self):
        from session_dns.service import Service

        self.fixtures()
        service = Service(self.config, self_ref=f"claude:{self.sessions['idle']}")
        self.addCleanup(service.close)
        service.group_create("room", [str(self.cwd)])
        for name in ("idle", "busy", "waiting", "dead", "closed"):
            service.join(f"room/{name}", f"claude:{self.sessions[name]}")
        shown = type("Pane", (), {"name": "herdr", "WINDOW": "pane", "located_state": lambda self, where: "working",
                                  "locate": lambda self, native, recorded=None: {"pane_id": "p_1"}
                                  if native.native_id == closed else None})()
        closed = self.sessions["closed"]
        service.hosts = [shown]
        with patch.object(claude, "_process_files", wraps=claude._process_files) as read:
            rows = {node["ref"]: node for node in service.tree(live=True)["roots"]}
        self.assertEqual(read.call_count, 1)
        self.assertEqual({ref: (row["state"], row["source"]) for ref, row in rows.items()}, {
            "room/idle": ("live:idle", claude.PROCESS_SOURCE), "room/busy": ("live:running", claude.PROCESS_SOURCE),
            "room/waiting": ("live:blocked", claude.PROCESS_SOURCE), "room/dead": ("unknown", "claude"),
            "room/closed": ("live:running", "herdr")})
        self.assertEqual(rows["room/waiting"]["blocked"]["reason_code"], "needs-input")
        self.assertIn("input needed", rows["room/waiting"]["blocked"]["evidence"])
        self.assertEqual(rows["room/closed"]["shown"], "herdr p_1")
        # Live cards: status --live and whoami --live, with one read for all of them.
        with patch.object(claude, "_process_files", wraps=claude._process_files) as read:
            cards = {card["alias"]: card for card in service.status("@room", live=True)["members"]}
            mates = {card["alias"]: card for card in service.whoami(live=True)["teammates"]}
        self.assertEqual(read.call_count, 2)
        self.assertEqual((cards["busy"]["state"], cards["busy"]["source"]), ("live:running", claude.PROCESS_SOURCE))
        self.assertEqual(mates["waiting"]["state"], "live:blocked")
        self.assertNotEqual(cards["dead"]["state"], "live:running")


class ClaudeCliTests(ClaudeTurnCase):
    def cli(self, *args, expected=0, caller=None):
        env = {**os.environ, "SESSION_DNS_DB": str(self.registry), "SESSION_DNS_HOST": "fixture-host",
               "SESSION_DNS_CLAUDE": str(self.executable), "SESSION_DNS_SESSION_VIEW": str(self.root / "missing-view"),
               "SESSION_DNS_HOSTS": "", "GIT_CEILING_DIRECTORIES": str(self.root), "PYTHONDONTWRITEBYTECODE": "1"}
        for name in ("CODEX_THREAD_ID", "DSH_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID", "CLAUDE_CODE_SESSION_ID"):
            env.pop(name, None)
        if caller:
            env["CLAUDE_CODE_SESSION_ID"] = caller
        result = subprocess.run(
            [sys.executable, str(ROOT / "bin/session-dns"), "--json", *map(str, args)],
            cwd=self.cwd, env=env, encoding="utf-8", capture_output=True, timeout=60, check=False,
        )
        self.assertEqual(result.returncode, expected, (args, result.stdout, result.stderr))
        return json.loads(result.stdout)

    def test_spawn_send_wait_and_late_notice_through_the_room(self):
        self.cli("group", "create", "room", "--scope", self.cwd)
        os.environ["FAKE_CLAUDE_SLEEP"] = "0.5"
        spawned = self.cli("spawn", "room/worker", "--harness", "claude", "--model", "haiku", "--name", "Worker",
                           "--prompt", "Check the fixture", "--wait", "--interval", "0.2")
        member = spawned["member"]
        session = member["native_id"]
        self.assertEqual((member["harness"], member["model"]), ("claude", "haiku"))
        self.assertEqual(spawned["dispatch"]["delivery_status"], "queued")
        self.assertEqual((spawned["wait"]["timed_out"], spawned["wait"]["settled"]), (False, ["room/worker"]))
        created, first = self.calls()
        self.assertIn('"Worker"', created["prompt"])
        self.assertIn("Room room/worker. Identity claude:" + session, first["prompt"])
        self.assertIn("session-dns report --done", first["prompt"])

        sent = self.cli("send", "room/worker", "--task", "Summarize", "--wait", "--interval", "0.2")
        self.assertEqual((sent["delivery_status"], sent["form"]), ("queued", "inline"))
        self.assertEqual(self.calls()[-1]["prompt"], "Summarize")
        card = self.cli("status", "room/worker", "--live")["members"][0]
        self.assertEqual((card["state"], card["source"]), ("live:idle", claude.CLI_SOURCE))
        self.assertEqual(self.cli("tree", "@room", "--live")["roots"][0]["state"], "live:idle")

        # Mail sent while a turn runs waits as a late notice. Read before the turn ends, it starts no turn.
        turns = len(self.calls())
        held = os.open(self.state / f"{session}.lock", os.O_RDWR | os.O_CREAT, 0o600)
        portable.flock(held, portable.LOCK_EX)
        long = self.cli("send", "room/worker", "--task", "x" * 4500)
        self.assertEqual((long["form"], long["delivery_status"]), ("wake", "queued"))
        self.assertTrue((self.state / f"{session}.notice").exists())
        self.assertEqual(len(self.cli("check", "--self", f"claude:{session}")["messages"]), 1)
        os.close(held)
        self.until(lambda: not (self.state / f"{session}.notice").exists(), "the notice runner did not finish")
        self.until(lambda: "No notice was due" in (self.state / f"{session}.log").read_text(), "no log line")
        self.assertEqual(len(self.calls()), turns)

    def test_spawn_in_a_worktree_with_the_role_charter(self):
        repository(self.cwd)
        self.cli("group", "create", "room", "--scope", self.cwd)
        place = self.root / "project.worktrees" / "room-worker"
        spawned = self.cli("spawn", "room/worker", "--harness", "claude", "--role", "worker", "--worktree", "--base",
                           "main", "--prompt", "Check the fixture", "--wait", "--interval", "0.2")
        session = spawned["member"]["native_id"]
        self.assertEqual((spawned["worktree"]["path"], spawned["worktree"]["branch"], spawned["worktree"]["created"]),
                         (str(place), "room/worker", True))
        self.assertEqual(spawned["charter"], "worker")
        created, first = self.calls()
        self.assertEqual((created["cwd"], first["cwd"]), (str(place), str(place)))
        given = self.cli("charter", "--self", f"claude:{session}")
        self.assertEqual(given["charter"], "worker")
        self.assertTrue(given["text"].endswith((ROOT / "src/session_dns/charters/harness/claude.md")
                                               .read_text(encoding="utf-8").strip()))
        # In the first task, and appended to the system prompt of every turn.
        self.assertIn(given["text"] + "\nRe-read this any time with: session-dns charter\n\nCheck the fixture",
                      first["prompt"])
        for call in (created, first):
            copy = call["argv"][call["argv"].index("--append-system-prompt-file") + 1]
            self.assertEqual(Path(copy).read_text(encoding="utf-8").strip(), given["text"])
        self.assertEqual(self.cli("whoami", "--self", f"claude:{session}")["self"]["charter"], "worker")
        self.assertEqual(len(self.cli("charter", "--list")["charters"]), 5)
        # The worktree is the same project as the repository.
        node = self.cli("tree", "@room", "--live")["roots"][0]
        self.assertEqual((node["project"]["repo"], node["project"]["worktree"], node["project"]["branch"]),
                         ("project", True, "room/worker"))
        text = subprocess.run([sys.executable, str(ROOT / "bin/session-dns"), "charter", "--self", f"claude:{session}"],
                              cwd=self.cwd, env={**os.environ, "SESSION_DNS_DB": str(self.registry),
                                                 "SESSION_DNS_HOST": "fixture-host", "SESSION_DNS_HOSTS": ""},
                              encoding="utf-8", capture_output=True, timeout=60, check=True).stdout
        self.assertEqual(text.strip(), given["text"])
        self.assertEqual(self.cli("spawn", "room/x", "--base", "main", expected=2)["error"]["code"], "usage_error")

    def test_a_session_session_dns_did_not_create_keeps_stored_mail(self):
        self.cli("group", "create", "room", "--scope", self.cwd)
        other = str(uuid4())
        self.cli("join", "room/other", f"claude:{other}")
        refused = self.cli("send", "room/other", "--task", "Do it", expected=1)["error"]
        self.assertEqual(refused["code"], "unsupported_send")
        stored = self.cli("send", "room/other", "--task", "Do it", "--form", "wake")
        self.assertEqual(stored["delivery_status"], "stored")
        self.assertEqual(self.calls(), [])


if __name__ == "__main__":
    unittest.main()
