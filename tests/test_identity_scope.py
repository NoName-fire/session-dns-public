import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from session_dns import identity, scope
from session_dns.models import Error


class IdentityTests(unittest.TestCase):
    def test_multiple_environments_need_override(self):
        env = {"CODEX_THREAD_ID": "a", "DSH_SESSION_ID": "b"}
        with self.assertRaisesRegex(Error, "--self"):
            identity.caller(env=env)
        self.assertEqual(str(identity.caller("agy:x", env)), "agy:x")
        self.assertIsNone(identity.caller(env={}))
        self.assertEqual(str(identity.caller(env={"DSH_SESSION_ID": "abc"})), "dsh:session-abc")

    def test_equivalent_id_spellings(self):
        raw = "02345678-1234-1234-1234-123456789abc"
        self.assertEqual(identity.native(f"codex://threads/{raw.upper()}"), identity.native(f"codex:{raw}"))
        for harness, prefix in [("dsh", "session-"), ("kimi", "session_")]:
            canonical = identity.native(f"{harness}:{prefix}{raw}")
            self.assertEqual(identity.native(f"{harness}:{raw.upper()}"), canonical)
        self.assertEqual(identity.native("kimi:abc"), identity.native("kimi:session_abc/main"))
        child = identity.native("kimi:abc/reviewer")
        self.assertNotEqual(child, identity.native("kimi:abc"))
        self.assertRegex(identity.reader_scope(child), r"^manual:dns-[0-9a-f]{64}$")

    def test_an_application_mailbox_is_named_only_explicitly(self):
        app = identity.native("app:agent-hud")
        self.assertEqual((app.harness, app.native_id, str(app)), ("app", "agent-hud", "app:agent-hud"))
        self.assertEqual(identity.caller("app:agent-hud", env={}), app)
        for bad in ("app:", "app:Agent-HUD", "app:a/b", "app:-x"):
            with self.assertRaises(Error):
                identity.native(bad)
        # session-view takes its own harness names or a manual scope.
        self.assertEqual(identity.reader_scope(app), "manual:dns-app-agent-hud")
        self.assertIn("app", identity.PREFIXES)
        self.assertNotIn("app", identity.HARNESSES)

    def test_claude_code_caller_and_reference(self):
        raw = "02345678-1234-1234-1234-123456789abc"
        caller = identity.caller(env={"CLAUDE_CODE_SESSION_ID": raw.upper()})
        self.assertEqual((caller.harness, caller.native_id), ("claude", raw))
        self.assertEqual(identity.native(f"claude:{raw.upper()}"), caller)
        # session-view only accepts its own harness names or a manual scope.
        self.assertEqual(identity.reader_scope(caller), f"manual:dns-claude-{raw}")
        with self.assertRaises(Error) as ctx:
            identity.caller(env={"CLAUDE_CODE_SESSION_ID": raw, "CODEX_THREAD_ID": raw})
        self.assertEqual(ctx.exception.code, "ambiguous_self")
        self.assertEqual(sorted(ctx.exception.details["variables"]), ["CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"])
        self.assertEqual(identity.caller(f"claude:{raw}", {"CODEX_THREAD_ID": raw}), caller)
        for bad in ("claude:abc", "claude:", f"claude:{raw}/main", f"claude:session-{raw}", f"claude:../{raw}"):
            with self.subTest(bad=bad), self.assertRaisesRegex(Error, "claude:<UUID>"):
                identity.native(bad)

    def test_invalid_identifiers(self):
        for bad in ["", "two/rooms/here", "../qa", "room/-bad", "m ix/x"]:
            with self.subTest(bad=bad), self.assertRaises(Error):
                identity.qualified(bad)
        for bad in ["manual:x", "codex:../../x", "agy:-option", "kimi:session_", "dsh:session-",
                    "codex://threads/not-a-uuid", "codex://threads/1234/extra"]:
            with self.subTest(bad=bad), self.assertRaises(Error):
                identity.native(bad)


class ScopeTests(unittest.TestCase):
    def setUp(self):
        parent = Path(os.environ.get("TMPDIR") or ROOT / "tmp")
        parent.mkdir(exist_ok=True)
        scratch = tempfile.TemporaryDirectory(dir=parent)
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.a, self.b = self.root / "repo", self.root / "repo-backup"
        self.a.mkdir()
        self.b.mkdir()
        self.groups = [{"name": "one", "scopes": [str(self.a)]}, {"name": "two", "scopes": [str(self.b)]}]
        self.member = {"group_name": "one", "scopes": []}

    def verdict(self, *paths, text=None):
        return scope.evaluate(self.member, self.groups, paths, text)["verdict"]

    def test_symlink_and_nonexistent_suffix(self):
        link = self.a / "redirect"
        link.symlink_to(self.b, target_is_directory=True)
        self.assertEqual(self.verdict(link / "future file"), "outside_scope_known_group")
        self.assertEqual(self.verdict(self.a / "missing" / ".." / "new"), "match")
        self.assertEqual(self.verdict(self.root / "rep"), "outside_scope_unknown")
        self.assertEqual(self.verdict(self.a, self.b), "outside_scope_known_group")
        self.assertEqual(self.verdict(self.a, self.root / "unknown"), "outside_scope_unknown")

    def test_registered_directory_replaced_by_symlink(self):
        self.a.rename(self.root / "retired")
        self.a.symlink_to(self.b, target_is_directory=True)
        self.groups.pop()
        self.assertEqual(self.verdict(self.b / "new"), "outside_scope_unknown")
        self.assertEqual(self.verdict(self.a / "new"), "outside_scope_unknown")

    def test_native_case_semantics_for_nested_room(self):
        child = self.a / "Nested"
        child.mkdir()
        self.groups[1]["scopes"] = [str(child)]
        alternate = self.a / "nested"
        verdict = "outside_scope_known_group" if alternate.exists() else "match"
        self.assertEqual(self.verdict(alternate / "future"), verdict)
        self.assertEqual(self.verdict(text=f'one: run `cd {child} && make`'), "outside_scope_known_group")

        self.assertEqual(self.verdict(text=f'one: `cp {self.a}/x {child}/y`'), "outside_scope_known_group")

    def test_git_discovery_and_narrow_bounds(self):
        subprocess.run(["git", "init", "-q", str(self.a)], check=True)
        sub = self.a / "docs"
        sub.mkdir()
        self.assertEqual(scope.repo_root(sub / "new.md"), str(self.a))
        self.member["scopes"] = [str(sub)]
        self.assertEqual(self.verdict(sub / "new.md"), "match")
        self.assertEqual(self.verdict(self.a / "other"), "outside_scope_unknown")
        with self.assertRaises(Error):
            scope.narrow([self.b], [str(self.a)])

    def test_nested_or_shared_room_conflicts(self):
        child = self.a / "child"
        self.groups[1]["scopes"] = [str(child)]
        self.assertEqual(self.verdict(child), "outside_scope_known_group")
        self.member["group_name"] = "two"
        self.assertEqual(self.verdict(child), "match")
        self.groups[1]["scopes"] = [str(self.a)]
        self.assertEqual(self.verdict(child), "outside_scope_known_group")

    def test_text_and_unregistered(self):
        self.assertEqual(self.verdict(text="Review one/qa"), "match")
        self.assertEqual(self.verdict(self.a, text="Ask @two"), "outside_scope_known_group")
        self.assertEqual(self.verdict(text="twosome"), "outside_scope_unknown")
        self.assertEqual(self.verdict(text=f'edit "{self.b}/has spaces"'), "outside_scope_known_group")
        result = scope.evaluate(None, self.groups, [self.b])
        self.assertEqual((result["verdict"], result["matches"][0]["group"]), ("unregistered_self", "two"))

    def test_text_cjk_punctuation_bare_slash_and_quoted_commands(self):
        # CJK immediately before a foreign path must still extract the path and detect conflict.
        self.assertEqual(self.verdict(text=f"one: 请修改{self.b}/README.md"), "outside_scope_known_group")
        # Trailing ASCII and CJK punctuation must not corrupt path containment.
        for suffix in (".", ":", "?", "!", "，谢谢", "。顺便测试"):
            with self.subTest(suffix=suffix):
                res = scope.evaluate(self.member, self.groups, text=f"看看 {self.b}{suffix}")
                self.assertEqual(res["verdict"], "outside_scope_known_group")
                self.assertEqual(res["conflicts"], ["two"])
        # Bare slash in prose must not be treated as filesystem root.
        self.assertEqual(self.verdict(text="Fix one read / write bug"), "match")
        # Quoted commands with flags or two paths should tokenize paths instead of mangling them.
        self.assertEqual(self.verdict(text=f'run `{self.a} --help`'), "match")
        self.assertEqual(self.verdict(text=f'one: run `{self.a}/bin/tool {self.b}/app.py`'), "outside_scope_known_group")

    def test_narrow_member_scope_specificity_beats_less_specific_foreign_room(self):
        docs = self.a / "docs"
        api = docs / "api"
        api.mkdir(parents=True)
        self.groups[1]["scopes"] = [str(docs)]
        self.member["scopes"] = [str(api)]
        self.assertEqual(self.verdict(api / "v1.md"), "match")
        self.assertEqual(self.verdict(docs / "other.md"), "outside_scope_known_group")
