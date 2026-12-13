import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from session_dns import cli
from session_dns.config import Config
from session_dns.hosts.herdr import HerdrHost
from session_dns.models import Error
from session_dns.opening import CLAUDE_BUNDLE, CODEX_BUNDLE, Opening
from session_dns.service import Service

CLI_ID = "11111111-2222-4333-8444-555555555555"
OTHER_ID = "66666666-7777-4888-8999-000000000000"
LOCAL = "local_aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
THREAD = "01a00000-0000-7000-8000-000000000001"
APPS = {CLAUDE_BUNDLE: "Claude", CODEX_BUNDLE: "Codex"}


class FakeGit:
    def __init__(self, status=0, out="main\n/work/repo\n"):
        self.status, self.out, self.calls = status, out, []

    def __call__(self, argv, timeout):
        self.calls.append(argv)
        return self.status, self.out


class FakeOpener:
    def __init__(self, status=0):
        self.status, self.calls = status, []

    def __call__(self, argv, timeout):
        self.calls.append(argv)
        return self.status, "" if self.status == 0 else "no handler"


class Scratch(unittest.TestCase):
    def setUp(self):
        parent = Path(os.environ.get("TMPDIR") or ROOT / "tmp")
        parent.mkdir(exist_ok=True)
        scratch = tempfile.TemporaryDirectory(dir=parent)
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name).resolve()
        self.home = self.path / "home"
        self.records = self.home / "Library" / "Application Support" / "Claude" / "claude-code-sessions" / "org" / "acct"
        self.records.mkdir(parents=True)
        self.work = self.path / "work"
        self.work.mkdir()

    def record(self, stem, cli_id, **fields):
        data = {"sessionId": stem, "cliSessionId": cli_id, "cwd": str(self.work), **fields}
        (self.records / f"{stem}.json").write_text(json.dumps(data), encoding="utf-8")

    def rollout(self, source, originator="Codex Desktop"):
        path = self.path / f"rollout-{THREAD}.jsonl"
        meta = {"type": "session_meta", "payload": {"id": THREAD, "source": source, "originator": originator,
                                                    "cwd": str(self.work)}}
        path.write_text(json.dumps(meta) + "\n{}\n", encoding="utf-8")
        return str(path)

    def opening(self, **options):
        options.setdefault("git", FakeGit())
        options.setdefault("opener", FakeOpener())
        return Opening(platform=options.pop("platform", "darwin"), home=self.home, apps=options.pop("apps", APPS),
                       **options)


class OpeningTests(Scratch):
    def test_project_asks_git_once_per_folder_and_reads_branch_and_repo(self):
        git = FakeGit(out=f"feature/x\n{self.work}\n")
        opening = self.opening(git=git)
        self.assertEqual(opening.project(str(self.work)), {"cwd": str(self.work), "branch": "feature/x", "repo": "work"})
        opening.project(str(self.work))
        self.assertEqual(len(git.calls), 1)
        self.assertEqual(git.calls[0][:3], ["git", "-C", str(self.work)])
        self.assertIsNone(opening.project("relative/path"))
        self.assertIsNone(opening.project(None))

    def test_project_without_git_answer_or_on_detached_head(self):
        self.assertEqual(self.opening(git=FakeGit(status=128, out="")).project(str(self.work)),
                         {"cwd": str(self.work), "branch": None, "repo": None})
        self.assertEqual(self.opening(git=FakeGit(out=f"HEAD\n{self.work}\n")).project(str(self.work))["branch"], None)
        missing = str(self.path / "gone")
        git = FakeGit()
        self.assertEqual(self.opening(git=git).project(missing), {"cwd": missing, "branch": None, "repo": None})
        self.assertEqual(git.calls, [])

    def test_claude_desktop_record_maps_session_to_desktop_link(self):
        self.record(LOCAL, CLI_ID)
        opening = self.opening()
        self.assertEqual(opening.claude_desktop(CLI_ID), {"id": LOCAL, "cwd": str(self.work)})
        self.assertEqual(opening.plan("claude", CLI_ID),
                         {"kind": "url", "app": "Claude", "url": f"claude://claude.ai/epitaxy/{LOCAL}", "reason": None})
        self.assertEqual(opening.action(opening.plan("claude", CLI_ID)),
                         ["open", "-b", CLAUDE_BUNDLE, f"claude://claude.ai/epitaxy/{LOCAL}"])

    def test_claude_desktop_record_by_earlier_id_archived_and_ambiguous(self):
        self.record(LOCAL, OTHER_ID, priorCliSessionIds=[CLI_ID])
        self.assertEqual(self.opening().claude_desktop(CLI_ID)["id"], LOCAL)
        self.record(LOCAL, OTHER_ID, priorCliSessionIds=[CLI_ID], isArchived=True)
        self.assertIsNone(self.opening().claude_desktop(CLI_ID))
        self.record(LOCAL, CLI_ID)
        self.record("local_aaaaaaaa-bbbb-4ccc-8ddd-ffffffffffff", CLI_ID)
        self.assertIsNone(self.opening().claude_desktop(CLI_ID))
        # A record whose name and sessionId disagree, or a stray file, is not a record.
        for path in self.records.iterdir():
            path.unlink()
        self.record("local_aaaaaaaa-bbbb-4ccc-8ddd-ffffffffffff", CLI_ID, sessionId=LOCAL)
        (self.records / "notes.json").write_text(json.dumps({"cliSessionId": CLI_ID}), encoding="utf-8")
        self.assertIsNone(self.opening().claude_desktop(CLI_ID))

    def test_claude_without_desktop_record(self):
        opening = self.opening()
        plan = opening.plan("claude", CLI_ID)
        self.assertEqual((plan["kind"], plan["url"]), ("none", None))
        self.assertIn("CLI", plan["reason"])
        self.assertIn("headlessly", opening.plan("claude", CLI_ID, owned=True)["reason"])
        self.record(LOCAL, CLI_ID)
        self.assertEqual(self.opening(apps={}, platform="linux").plan("claude", CLI_ID)["kind"], "none")

    def test_codex_thread_opens_in_desktop_only_when_an_app_client_started_it(self):
        opening = self.opening()
        plan = opening.plan("codex", THREAD, {"path": self.rollout("vscode")})
        self.assertEqual(plan, {"kind": "url", "app": "Codex", "url": f"codex://threads/{THREAD}", "reason": None})
        self.assertEqual(opening.action(plan), ["open", "-b", CODEX_BUNDLE, f"codex://threads/{THREAD}"])
        plan = opening.plan("codex", THREAD, {"path": self.rollout("exec", "codex_exec")})
        self.assertEqual(plan["kind"], "none")
        self.assertIn("exec", plan["reason"])
        self.assertEqual(opening.plan("codex", THREAD, {})["kind"], "none")
        self.assertEqual(Opening.codex_origin(self.rollout("cli", "codex_cli_rs")), ("cli", "codex_cli_rs"))
        self.assertEqual(Opening.codex_origin(str(self.path / "missing.jsonl")), (None, None))
        self.assertEqual(self.opening(apps={CODEX_BUNDLE: None}).plan(
            "codex", THREAD, {"path": self.rollout("vscode")})["kind"], "none")

    def test_herdr_comes_first_and_other_harnesses_have_reasons(self):
        self.record(LOCAL, CLI_ID)
        opening = self.opening()
        where = {"host": "herdr", "session": "main", "pane_id": "p_1"}
        plan = opening.plan("claude", CLI_ID, located=[("herdr", where)])
        self.assertEqual(plan, {"kind": "herdr", "app": "Herdr", "url": None, "reason": None})
        self.assertEqual(opening.action(plan, where), ["herdr", "--session", "main", "agent", "focus", "p_1"])
        for harness in ("agy", "dsh", "kimi"):
            plan = opening.plan(harness, "x")
            self.assertEqual(plan["kind"], "none")
            self.assertTrue(plan["reason"])
        self.assertEqual(opening.plan("agy", "x", located=[("orca", {"terminal": "t1"})])["kind"], "terminal")
        self.assertEqual(opening.plan("app", "hud", mailbox=True)["kind"], "none")

    def test_action_and_perform(self):
        opener = FakeOpener()
        opening = self.opening(opener=opener)
        url = {"kind": "url", "app": "Codex", "url": f"codex://threads/{THREAD}", "reason": None}
        opening.perform(opening.action(url))
        self.assertEqual(opener.calls, [["open", "-b", CODEX_BUNDLE, f"codex://threads/{THREAD}"]])
        with self.assertRaises(Error) as ctx:
            self.opening(platform="linux").action(url)
        self.assertEqual(ctx.exception.code, "open_unsupported")
        with self.assertRaises(Error) as ctx:
            opening.action({"kind": "none", "app": None, "url": None, "reason": "closed"})
        self.assertEqual((ctx.exception.code, ctx.exception.message), ("open_unsupported", "closed"))
        with self.assertRaises(Error) as ctx:
            self.opening(opener=FakeOpener(status=1)).perform(opening.action(url))
        self.assertEqual(ctx.exception.code, "open_failed")
        herdr = MagicMock()
        herdr.focus.return_value = (0, "")
        opening.perform(["herdr", "--session", "main", "agent", "focus", "p_1"], herdr=herdr)
        herdr.focus.assert_called_once_with(["--session", "main", "agent", "focus", "p_1"])

    def test_herdr_host_focus_runs_its_own_executable(self):
        host = HerdrHost(MagicMock(herdr="/fake/herdr"))
        host._herdr = MagicMock(return_value=(0, None, None))
        self.assertEqual(host.focus(["--session", "main", "agent", "focus", "p_1"]), (0, ""))
        host._herdr.assert_called_once_with("agent", "focus", "p_1", session="main")


class ServiceOpenTests(Scratch):
    def setUp(self):
        super().setUp()
        config = Config(str(self.path / "db"), "test", "/missing/view", "/missing/bridge", "/missing/sock", hosts="")
        self.service = Service(config, self_ref="agy:lead")
        self.addCleanup(self.service.close)
        self.service.group_create("a", [self.path])
        self.service.join("a/lead", role="lead")
        self.service.join("a/desk", f"claude:{CLI_ID}")
        self.service.join("a/thread", f"codex:{THREAD}")
        self.service.adapters["codex"] = MagicMock(supports_probe=True, supports_turn_status=False,
                                                   **{"probe.return_value": {"state": "offline"}})
        rollout = self.rollout("vscode")
        self.service.view = MagicMock()
        self.service.view.info.return_value = {"cwd": str(self.work), "path": rollout, "last_time": None}
        self.service.view.read.return_value = {"messages": [], "last_time": None, "cwd": str(self.work), "path": None}
        self.record(LOCAL, CLI_ID)
        self.git, self.opener = FakeGit(out=f"main\n{self.work}\n"), FakeOpener()
        self.service._opening = self.opening(git=self.git, opener=self.opener)

    def test_tree_live_adds_project_and_open(self):
        roots = {node["ref"]: node for node in self.service.tree(live=True)["roots"]}
        project = {"cwd": str(self.work), "branch": "main", "repo": "work"}
        self.assertEqual(roots["a/desk"]["project"], project)
        self.assertEqual(roots["a/desk"]["open"]["url"], f"claude://claude.ai/epitaxy/{LOCAL}")
        self.assertEqual(roots["a/thread"]["project"], project)
        self.assertEqual(roots["a/thread"]["open"]["url"], f"codex://threads/{THREAD}")
        self.assertEqual(roots["a/lead"]["open"]["kind"], "none")
        # One git call for the folder both sessions work in, and nothing opened.
        self.assertEqual(len(self.git.calls), 1)
        self.assertEqual(self.opener.calls, [])
        self.assertNotIn("open", self.service.tree()["roots"][0])

    def test_open_prints_then_performs(self):
        printed = self.service.open_session("a/desk", print_only=True)
        self.assertEqual(printed["argv"], ["open", "-b", CLAUDE_BUNDLE, f"claude://claude.ai/epitaxy/{LOCAL}"])
        self.assertFalse(printed["performed"])
        self.assertEqual(self.opener.calls, [])
        self.assertTrue(self.service.open_session("a/thread")["performed"])
        self.assertEqual(self.opener.calls, [["open", "-b", CODEX_BUNDLE, f"codex://threads/{THREAD}"]])
        with self.assertRaises(Error) as ctx:
            self.service.open_session("a/lead")
        self.assertEqual(ctx.exception.code, "open_unsupported")

    def test_cli_parses_open(self):
        args = cli._build_parser().parse_args(["open", "a/desk", "--print", "--json"])
        self.assertEqual((args.operation, args.ref, args.print_only, args.json), ("open_session", "a/desk", True, True))
        text = cli._open_result(self.service.open_session("a/desk", print_only=True))
        self.assertIn("would run: open -b", text)


if __name__ == "__main__":
    unittest.main()
