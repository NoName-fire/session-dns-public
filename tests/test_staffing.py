import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from session_dns import charter as charters, digest, staffing
from session_dns.config import Config
from session_dns.models import Error
from session_dns.service import Service

# The project the fake rooms cover, as a registered scope spells it: on Windows a rooted path gains the drive.
PROJECT = os.path.abspath("/home/user/project")


def team_path(relative):
    """A path under PROJECT, with this platform's separators."""
    return os.path.join(PROJECT, *relative.split("/"))


def scratch_dir(test):
    parent = Path(os.environ.get("TMPDIR") or ROOT / "tmp")
    parent.mkdir(exist_ok=True)
    scratch = tempfile.TemporaryDirectory(prefix="staff-", dir=parent)
    test.addCleanup(scratch.cleanup)
    return Path(scratch.name).resolve()


class FakeService:
    """The part of Service that staffing uses, recording every spawn and how many ran at once."""

    def __init__(self, root):
        self.config = SimpleNamespace(db=str(root / "state" / "registry.sqlite3"))
        self.self_ref = None
        self.rooms = {}
        self.caller = None
        self.calls, self.created = [], []
        self.senders = {}
        self.failures = {}
        self.delay = 0.0
        self.lock = threading.Lock()
        self.running = self.peak = 0
        self.ids = 0

    def fork(self, sender=None):
        service = self

        class Acting:
            def spawn(self, ref, **options):
                with service.lock:
                    service.senders[ref] = sender
                return service.spawn(ref, **options)
        return Acting()

    def add_room(self, name, scopes=(PROJECT,)):  # A registry holds scopes normalised.
        self.rooms[name] = {"group": {"name": name, "scopes": list(scopes), "archived_at": None}, "members": []}

    def add_member(self, room, alias, role, harness="codex"):
        with self.lock:
            self.ids += 1
            member = {"id": self.ids, "group_name": room, "alias": alias, "role": role, "harness": harness,
                      "native_id": f"{alias}-{self.ids}"}
        self.rooms[room]["members"].append(member)
        return member

    def resolve(self, ref):
        if ref == "self":
            if self.caller is None:
                raise Error("unregistered_self", "Join an active group or select a registered --self.")
            return self.caller
        if ":" in ref:
            harness, native_id = ref.split(":", 1)
            for room in self.rooms.values():
                for member in room["members"]:
                    if (member["harness"], member["native_id"]) == (harness, native_id):
                        return member
            return {"id": None, "harness": harness, "native_id": native_id, "group_name": None}
        name, alias = ref.split("/")
        if name not in self.rooms:
            raise Error("group_not_found", f"Group {name!r} was not found")
        for member in self.rooms[name]["members"]:
            if member["alias"] == alias:
                return member
        raise Error("member_not_found", f"No active member at {ref}.")

    def group_show(self, name):
        if name not in self.rooms:
            raise Error("group_not_found", f"Group {name!r} was not found")
        return {"group": self.rooms[name]["group"], "members": list(self.rooms[name]["members"]),
                "reservations": []}

    def group_create(self, name, scopes, description=""):
        self.created.append((name, list(scopes), description))
        self.add_room(name, scopes)
        return self.rooms[name]["group"]

    def spawn(self, ref, **options):
        with self.lock:
            self.calls.append((ref, options))
            self.running += 1
            self.peak = max(self.peak, self.running)
        try:
            time.sleep(self.delay)
            room, alias = ref.split("/")
            if alias in self.failures:
                raise self.failures[alias]
            member = self.add_member(room, alias, options.get("role", ""), options["harness"])
            made = {"charter": options.get("charter") or options.get("role")}
            if options.get("worktree"):
                made["worktree"] = {"path": f"/home/user/project.worktrees/{room}-{alias}", "branch": ref}
            return {"member": member, "spawn": "created", **made,
                    "dispatch": {"dispatch_id": f"d-{alias}", "delivery_status": "queued"}}
        finally:
            with self.lock:
                self.running -= 1


def team(**overrides):
    manifest = {
        "room": "demo",
        "scope": ["/home/user/project"],
        "defaults": {"model": "sonnet", "effort": "medium"},
        "members": [
            {"alias": "lead", "role": "principal", "harness": "codex", "model": "gpt-6.3-astra", "effort": "high",
             "task": "Write the contract."},
            {"alias": "be", "role": "worker", "harness": "claude", "count": 2, "worktree": True},
            {"alias": "ui", "role": "worker", "harness": "agy"},
            {"alias": "sec", "role": "secretary", "harness": "agy", "model": "gemini-4-hydrogen-medium"},
        ],
    }
    manifest.update(overrides)
    return manifest


class ValidationTests(unittest.TestCase):
    def setUp(self):
        self.root = scratch_dir(self)
        self.service = FakeService(self.root)

    def problems(self, manifest, **kwargs):
        with self.assertRaises(Error) as caught:
            staffing.plan(self.service, manifest, base_dir=str(self.root), **kwargs)
        self.assertEqual(caught.exception.code, "invalid_manifest")
        return {(p["member"], p["field"]) for p in caught.exception.details["problems"]}, caught.exception

    def test_errors_name_the_member_and_the_field(self):
        manifest = team(defaults={"effort": "medium"}, colour="blue")
        manifest["members"].append({"alias": "qa", "role": "reviewer", "harness": "kimi", "model": "m",
                                    "effort": "e", "extra": 1})
        found, error = self.problems(manifest)
        self.assertEqual(found, {
            (None, "colour"),
            ("members[1] (be)", "model"), ("members[2] (ui)", "model"),
            ("members[4] (qa)", "harness"), ("members[4] (qa)", "extra"),
        })
        self.assertIn("(and 4 more)", error.message)

    def test_model_and_effort_come_from_the_member_or_the_defaults(self):
        manifest = team(defaults={})
        found, _ = self.problems(manifest)
        self.assertIn(("members[1] (be)", "model"), found)
        self.assertIn(("members[1] (be)", "effort"), found)
        self.assertNotIn(("members[0] (lead)", "model"), found)

    def test_field_shapes(self):
        manifest = team(members=[
            {"alias": "Bad Alias", "role": "worker", "harness": "codex", "model": "m", "effort": "e"},
            {"alias": "a", "role": "", "harness": "codex", "model": "m", "effort": "e", "count": 0},
            {"alias": "b", "role": "worker", "harness": "codex", "model": "m", "effort": "e", "count": True,
             "task": "x", "task_file": "y"},
            {"alias": "c", "role": "worker", "harness": "codex", "model": "m", "effort": "e", "base": "main"},
            {"alias": "d", "role": "worker", "harness": "codex", "model": "m", "effort": "e", "count": 2,
             "worktree": "/home/user/wt"},
            {"alias": "e", "role": "worker", "harness": "codex", "model": "m", "effort": "e", "front": "tmux",
             "charter": "worker", "charter_file": "w.md"},
            {"alias": "g", "role": "worker", "harness": "codex", "model": "m", "effort": "e", "charter": "boss"},
            {"alias": "f", "role": "worker", "harness": "codex", "model": "m", "effort": "e",
             "task_file": "missing.md", "cwd": "nowhere"},
            {"alias": "s", "role": "secretary", "harness": "agy", "model": "m", "effort": "e", "count": 2},
        ])
        found, _ = self.problems(manifest)
        self.assertEqual(found, {
            ("members[0] (Bad Alias)", "alias"), ("members[1] (a)", "role"), ("members[1] (a)", "count"),
            ("members[2] (b)", "count"), ("members[2] (b)", "task"), ("members[3] (c)", "base"),
            ("members[4] (d)", "worktree"), ("members[5] (e)", "front"), ("members[5] (e)", "charter"),
            ("members[6] (g)", "charter"),
            ("members[7] (f)", "task_file"), ("members[7] (f)", "cwd"), ("members[8] (s)", "count"),
            (None, "members"),
        })

    def test_count_expands_and_aliases_stay_unique(self):
        manifest = team()
        manifest["members"].append({"alias": "be-2", "role": "worker", "harness": "codex"})
        found, _ = self.problems(manifest)
        self.assertEqual(found, {("members[4] (be-2)", "alias")})
        planned = staffing.plan(self.service, team(), base_dir=str(self.root))
        self.assertEqual([e["alias"] for e in planned["entries"]], ["lead", "be-1", "be-2", "ui", "sec"])
        self.assertEqual(planned["entries"][1]["options"], {"worktree": True})

    def test_a_new_room_needs_a_scope_and_an_existing_one_is_left_alone(self):
        found, _ = self.problems(team(scope=None))
        self.assertEqual(found, {(None, "scope")})
        self.service.add_room("demo", ["/home/user/other"])
        planned = staffing.plan(self.service, team(), base_dir=str(self.root))
        self.assertIn(f"do not cover {PROJECT}", planned["warnings"][0])
        self.assertEqual(staffing.plan(self.service, team(scope=None), base_dir=str(self.root))["warnings"], [])

    def test_relative_paths_start_at_the_manifest(self):
        (self.root / "tasks").mkdir()
        (self.root / "tasks" / "lead.md").write_bytes(b"Lead the room.\n")
        (self.root / "charters").mkdir()
        (self.root / "charters" / "ui.md").write_text("Be careful.\n", encoding="utf-8")
        manifest = team(contract="CONTRACT.md", reports=".team/reports", scope=["."])
        manifest["members"][0] = {"alias": "lead", "role": "principal", "harness": "codex", "task_file":
                                  "tasks/lead.md", "cwd": "tasks"}
        manifest["members"][2]["charter_file"] = "charters/ui.md"
        manifest["members"][2]["worktree"] = "../wt/ui"
        planned = staffing.plan(self.service, manifest, base_dir=str(self.root))
        settings, lead, ui = planned["settings"], planned["entries"][0], planned["entries"][3]
        self.assertEqual(settings["contract"], str(self.root / "CONTRACT.md"))
        self.assertEqual(settings["reports"], str(self.root / ".team" / "reports"))
        self.assertEqual(settings["scope"], [str(self.root)])
        self.assertEqual(lead["task_file"], str(self.root / "tasks" / "lead.md"))
        self.assertEqual(lead["_prompt_text"], "Lead the room.\n")
        self.assertEqual(lead["options"], {"cwd": str(self.root / "tasks")})
        self.assertEqual(ui["options"], {"worktree": str(self.root.parent / "wt" / "ui"),
                                         "charter_file": str(self.root / "charters" / "ui.md")})


class ParentTests(unittest.TestCase):
    def setUp(self):
        self.root = scratch_dir(self)
        self.service = FakeService(self.root)
        self.service.add_room("hq")
        self.root_member = self.service.add_member("hq", "root", "owner")

    def plan(self, manifest):
        return {e["alias"]: e for e in staffing.plan(self.service, manifest, base_dir=str(self.root))["entries"]}

    def problems(self, manifest):
        with self.assertRaises(Error) as caught:
            staffing.plan(self.service, manifest, base_dir=str(self.root))
        return caught.exception

    def test_defaults_principal_and_secretary_under_the_caller_workers_under_the_principal(self):
        self.service.caller = self.root_member
        entries = self.plan(team())
        self.assertEqual({a: e["parent"] for a, e in entries.items()}, {
            "lead": "hq/root", "be-1": "demo/lead", "be-2": "demo/lead", "ui": "demo/lead", "sec": "hq/root"})
        self.assertEqual({a: e["level"] for a, e in entries.items()},
                         {"lead": 0, "be-1": 1, "be-2": 1, "ui": 1, "sec": 0})

    def test_an_unregistered_caller_leaves_principals_without_a_parent(self):
        entries = self.plan(team())
        self.assertIsNone(entries["lead"]["parent"])
        self.assertIsNone(entries["sec"]["parent"])
        self.assertEqual(entries["ui"]["parent"], "demo/lead")

    def test_under_is_resolved_and_must_be_registered(self):
        entries = self.plan(team(under=f"codex:{self.root_member['native_id']}"))
        self.assertEqual(entries["lead"]["parent"], "hq/root")
        error = self.problems(team(under="codex:unknown"))
        self.assertEqual(error.details["problems"][0]["field"], "under")
        error = self.problems(team(under="nowhere/root"))
        self.assertIn("group_not_found", error.message)

    def test_workers_need_a_parent_when_there_is_no_single_principal(self):
        manifest = team()
        manifest["members"] = [m for m in manifest["members"] if m["role"] != "principal"]
        error = self.problems(manifest)
        self.assertIn("be-1, be-2, ui need an explicit parent: the manifest and the room have no principal",
                      error.message)
        manifest["members"].append({"alias": "a", "role": "principal", "harness": "codex"})
        manifest["members"].append({"alias": "b", "role": "principal", "harness": "codex"})
        error = self.problems(manifest)
        self.assertIn("several principals (a, b)", error.message)
        for member in manifest["members"]:
            if member["role"] == "worker":
                member["parent"] = "b"
        self.assertEqual(self.plan(manifest)["ui"]["parent"], "demo/b")

    def test_a_manifest_without_a_principal_uses_the_rooms_one(self):
        self.service.add_room("demo")
        self.service.add_member("demo", "lead", "principal")
        manifest = {"room": "demo", "defaults": {"model": "m", "effort": "e"},
                    "members": [{"alias": "qa", "role": "reviewer", "harness": "claude"}]}
        self.assertEqual(self.plan(manifest)["qa"]["parent"], "demo/lead")
        self.service.add_member("demo", "lead2", "principal")
        self.assertIn("several principals (lead, lead2)", self.problems(manifest).message)

    def test_a_second_lead_brings_its_own_workers(self):
        # The room already runs a principal; a second manifest's workers default to the manifest's own principal.
        self.service.add_room("demo")
        self.service.add_member("demo", "lead", "principal")
        self.service.caller = self.root_member
        manifest = {"room": "demo", "defaults": {"model": "m", "effort": "e"}, "members": [
            {"alias": "lead2", "role": "principal", "harness": "claude"},
            {"alias": "api", "role": "worker", "harness": "codex", "count": 2},
            {"alias": "qa", "role": "reviewer", "harness": "codex", "parent": "lead"},
        ]}
        entries = self.plan(manifest)
        self.assertEqual(entries["lead2"]["parent"], "hq/root")
        self.assertEqual(entries["api-1"]["parent"], "demo/lead2")
        self.assertEqual(entries["qa"]["parent"], "demo/lead")
        self.assertEqual(entries["qa"]["level"], 0)

    def test_explicit_parents_make_levels_and_cycles_are_refused(self):
        manifest = team()
        manifest["members"].append({"alias": "sub", "role": "principal", "harness": "codex", "parent": "lead"})
        manifest["members"].append({"alias": "deep", "role": "worker", "harness": "codex", "parent": "demo/sub"})
        manifest["members"][2]["parent"] = "be-1"
        # Two principals in the manifest: the workers name theirs.
        manifest["members"][1]["parent"] = "lead"
        entries = self.plan(manifest)
        self.assertEqual({a: e["level"] for a, e in entries.items()},
                         {"lead": 0, "be-1": 1, "be-2": 1, "ui": 2, "sec": 0, "sub": 1, "deep": 2})
        self.assertEqual(entries["deep"]["parent"], "demo/sub")
        manifest["members"][0]["parent"] = "ui"
        error = self.problems(manifest)
        self.assertIn("each other's parents: lead, be-1, be-2, ui, sub, deep", error.message)

    def test_unknown_self_and_counted_parents_are_refused(self):
        manifest = team()
        manifest["members"][2]["parent"] = "be"
        manifest["members"][3]["parent"] = "nobody"
        manifest["members"][0]["parent"] = "lead"
        found = {(p["member"], p["message"]) for p in self.problems(manifest).details["problems"]}
        self.assertEqual(found, {
            ("members[2] (ui)", "be has a count: name one of its members, such as be-1"),
            ("members[3] (sec)", "no member nobody in the manifest or in room demo"),
            ("members[0] (lead)", "a member cannot be its own parent"),
        })

    def test_the_secretary_is_never_inside_the_team(self):
        manifest = team()
        manifest["members"][3]["parent"] = "lead"
        self.assertIn("a secretary is never part of the team", self.problems(manifest).message)
        # A principal that staffs its own room cannot give itself a secretary through `under` either.
        self.service.add_room("demo")
        self.service.caller = self.service.add_member("demo", "boss", "principal")
        error = self.problems(team())
        self.assertIn("demo/boss is a member of room demo", error.message)
        self.assertEqual(self.plan(team(under="hq/root"))["sec"]["parent"], "hq/root")

    def test_nobody_works_under_the_secretary(self):
        manifest = team()
        manifest["members"][2]["parent"] = "sec"
        self.assertIn("sec is the secretary", self.problems(manifest).message)


class StaffTests(unittest.TestCase):
    def setUp(self):
        self.root = scratch_dir(self)
        self.service = FakeService(self.root)
        self.service.add_room("hq")
        self.service.caller = self.service.add_member("hq", "root", "owner")

    def staff(self, manifest, **kwargs):
        return staffing.staff(self.service, manifest, base_dir=str(self.root), **kwargs)

    def test_dry_run_touches_nothing_and_shows_the_plan(self):
        result = self.staff(team(), dry_run=True)
        self.assertEqual(self.service.calls, [])
        self.assertEqual(self.service.created, [])
        self.assertFalse(Path(result["team_file"]).parent.exists())
        self.assertEqual(result["room_status"], "create")
        self.assertEqual(result["levels"], [["lead", "sec"], ["be-1", "be-2", "ui"]])
        self.assertEqual(result["counts"], {"create": 5})
        be = result["members"][1]
        self.assertEqual(be["arguments"], {"harness": "claude", "model": "sonnet", "effort": "medium",
                                           "role": "worker", "cross_group": True, "parent": "demo/lead",
                                           "worktree": True, "first_kind": "note", "notify": False,
                                           "planned_teammates": [("lead", "principal"), ("be-2", "worker"),
                                                                 ("ui", "worker"), ("sec", "secretary")]})
        # The team's files default to .team/ under the room's first scope.
        self.assertEqual(result["files"], {
            "contract": team_path(".team/CONTRACT.md"), "board": team_path(".team/BOARD.md"),
            "decisions": team_path(".team/DECISIONS.md"), "handoffs": team_path(".team/handoffs/"),
            "reports": team_path(".team/reports")})
        self.assertEqual(be["prompt"], "standby")
        text = staffing.render(result)
        self.assertIn("Plan for room demo (dry run: nothing created)", text)
        self.assertIn("  be-1 (worker, claude sonnet medium) | under demo/lead | create | first prompt standby from "
                      "demo/lead | worktree", text)
        self.assertEqual({m["alias"]: m["sender"] for m in result["members"]},
                         {"lead": "hq/root", "be-1": "demo/lead", "be-2": "demo/lead", "ui": "demo/lead",
                          "sec": "hq/root"})
        self.assertEqual(staffing.exit_status(result), 0)

    def test_spawn_gets_only_what_a_member_sets(self):
        manifest = team()
        manifest["members"][2].update(cwd=str(self.root), charter="reviewer", name="UI", front="herdr",
                                      scope=[str(self.root)], worktree=str(self.root / "wt"), base="main")
        manifest["members"][3]["charter_file"] = __file__
        result = self.staff(manifest)
        self.assertEqual(result["room_status"], "created")
        self.assertEqual(self.service.created, [("demo", [PROJECT], "")])
        calls = dict(self.service.calls)
        self.assertEqual(set(calls), {"demo/lead", "demo/be-1", "demo/be-2", "demo/ui", "demo/sec"})
        self.assertEqual(calls["demo/lead"], {
            "harness": "codex", "model": "gpt-6.3-astra", "effort": "high", "role": "principal",
            "cross_group": True, "staff_first": True, "parent": "hq/root", "prompt": ANY,
            "planned_teammates": [("be-1", "worker"), ("be-2", "worker"), ("ui", "worker"), ("sec", "secretary")]})
        self.assertTrue(calls["demo/lead"]["prompt"].startswith("Write the contract.\n\nTeam files"))
        self.assertEqual(calls["demo/ui"], {
            "harness": "agy", "model": "sonnet", "effort": "medium", "role": "worker", "cross_group": True,
            "staff_first": True, "parent": "demo/lead", "cwd": str(self.root), "scopes": [str(self.root)],
            "worktree": str(self.root / "wt"), "base": "main", "charter": "reviewer", "front": "herdr",
            "name": "UI", "first_kind": "note", "notify": False, "planned_teammates": ANY,
            "prompt": "Standby: there is no task for you yet. This message is a note: no report or reply is "
                      "needed. demo/lead will send your first task as session-dns mail, and it starts a new turn. "
                      "Do nothing else now; end this turn."})
        self.assertEqual(calls["demo/sec"]["charter_file"], __file__)
        self.assertIn("the owner will send", calls["demo/sec"]["prompt"].replace("hq/root", "the owner"))
        self.assertEqual(result["counts"], {"created": 5})
        self.assertEqual(result["members"][0]["native"], "codex:" + self.service.resolve("demo/lead")["native_id"])
        self.assertEqual(result["members"][0]["dispatch"], {"dispatch_id": "d-lead", "delivery_status": "queued"})
        self.assertNotIn("_prompt_text", result["members"][0])

    def test_levels_run_in_order_and_siblings_at_most_jobs_at_a_time(self):
        manifest = team()
        manifest["members"][1]["count"] = 6
        self.service.delay = 0.05
        self.staff(manifest, jobs=2)
        order = [ref for ref, _ in self.service.calls]
        self.assertEqual(set(order[:2]), {"demo/lead", "demo/sec"})
        self.assertEqual(self.service.peak, 2)
        self.service.rooms.pop("demo")
        self.service.peak = 0
        self.staff(manifest, jobs=8)
        self.assertGreater(self.service.peak, 2)

    def test_a_failure_skips_its_descendants_and_not_its_siblings(self):
        manifest = team()
        manifest["members"].append({"alias": "deep", "role": "worker", "harness": "codex", "parent": "be-1"})
        self.service.failures["be-1"] = Error("bridge_failed", "refused")
        self.service.failures["ui"] = RuntimeError("boom")
        result = self.staff(manifest)
        status = {m["alias"]: (m["status"], m.get("reason")) for m in result["members"]}
        self.assertEqual(status, {
            "lead": ("created", None), "be-1": ("failed", "bridge_failed: refused"), "be-2": ("created", None),
            "ui": ("failed", "RuntimeError: boom"), "sec": ("created", None),
            "deep": ("skipped", "parent be-1 failed")})
        self.assertEqual(result["members"][1]["error"], {"code": "bridge_failed", "message": "refused"})
        self.assertNotIn("demo/deep", dict(self.service.calls))
        self.assertEqual(staffing.exit_status(result), 1)
        self.assertEqual(result["counts"], {"created": 3, "failed": 2, "skipped": 1})

    def test_rerunning_is_idempotent_and_a_difference_changes_nothing(self):
        self.staff(team())
        self.service.calls.clear()
        again = self.staff(team())
        self.assertEqual(self.service.calls, [])
        self.assertEqual(again["room_status"], "existing")
        self.assertEqual(again["counts"], {"existing": 5})
        ui = self.service.resolve("demo/ui")
        self.assertEqual(again["members"][3]["native"], f"agy:{ui['native_id']}")
        self.assertEqual(staffing.exit_status(again), 0)
        path = Path(again["team_file"])
        before = json.loads(path.read_text(encoding="utf-8"))
        changed = team()
        changed["members"][2]["harness"] = "codex"
        changed["members"][3]["role"] = "auditor"
        result = self.staff(changed)
        self.assertEqual(self.service.calls, [])
        # A difference changes nothing in the team file either.
        after = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual({k: v for k, v in after.items() if k != "updated_at"},
                         {k: v for k, v in before.items() if k != "updated_at"})
        differs = {m["alias"]: m.get("reason") for m in result["members"] if m["status"] == "differs"}
        self.assertEqual(differs, {"ui": "harness is agy, the manifest asks codex",
                                   "sec": "role is secretary, the manifest asks auditor"})
        self.assertEqual(staffing.exit_status(result), 1)

    def test_the_team_file_is_merged_across_runs(self):
        manifest = team(contract="CONTRACT.md", reports="reports", lang="zh", description="Build the demo")
        first = self.staff(manifest)
        path = Path(first["team_file"])
        self.assertEqual(path, self.root / "state" / "teams" / "demo.json")
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(saved["contract"], str(self.root / "CONTRACT.md"))
        self.assertEqual(saved["reports"], str(self.root / "reports"))
        self.assertEqual(saved["lang"], "zh")
        self.assertEqual(saved["secretary"], "sec")
        be = saved["members"]["be-1"]
        self.assertEqual(be.pop("native"), "claude:" + self.service.resolve("demo/be-1")["native_id"])
        lead = self.service.resolve("demo/lead")
        self.assertEqual(be.pop("parent_native"), f"{lead['harness']}:{lead['native_id']}")
        self.assertEqual(be, {"role": "worker", "harness": "claude", "model": "sonnet", "effort": "medium",
                              "parent": "demo/lead", "status": "created", "worktree": True, "spawned": {
                                  "charter": "worker", "worktree": {"path": "/home/user/project.worktrees/demo-be-1",
                                                                    "branch": "demo/be-1"}}})
        # Running the same manifest again keeps what the first run recorded.
        self.staff(manifest)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["members"], saved["members"] | {
            "be-1": {**be, "native": "claude:" + self.service.resolve("demo/be-1")["native_id"],
                     "parent_native": f"{lead['harness']}:{lead['native_id']}"}})
        second = {"room": "demo", "defaults": {"model": "m", "effort": "e"}, "members": [
            {"alias": "lead2", "role": "principal", "harness": "claude"},
            {"alias": "api", "role": "worker", "harness": "codex"}]}
        self.staff(second)
        merged = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(merged["contract"], str(self.root / "CONTRACT.md"))
        self.assertEqual(merged["secretary"], "sec")
        self.assertEqual(set(merged["members"]), {"lead", "be-1", "be-2", "ui", "sec", "lead2", "api"})
        self.assertEqual(merged["members"]["api"]["parent"], "demo/lead2")
        self.assertEqual(staffing.read_team(self.service.config, "demo"), merged)
        self.assertIsNone(staffing.read_team(self.service.config, "other"))

    def test_first_tasks_come_from_the_parent_unless_it_is_the_caller(self):
        manifest = team()
        manifest["members"][2]["task"] = "Build the order page.\nUse the design in docs/ui.md."
        manifest["members"].append({"alias": "qa", "role": "reviewer", "harness": "codex",
                                    "parent": "hq/root"})
        result = self.staff(manifest)
        lead = self.service.resolve("demo/lead")
        self.assertEqual(self.service.senders, {
            # The caller (hq/root) sends to the members under it; the lead sends to its own.
            "demo/lead": None, "demo/sec": None, "demo/qa": None,
            "demo/be-1": f"codex:{lead['native_id']}", "demo/be-2": f"codex:{lead['native_id']}",
            "demo/ui": f"codex:{lead['native_id']}"})
        self.assertEqual({m["alias"]: m["sender"] for m in result["members"]}, {
            "lead": "hq/root", "be-1": "demo/lead", "be-2": "demo/lead", "ui": "demo/lead", "sec": "hq/root",
            "qa": "hq/root"})

    def test_an_unregistered_caller_sends_to_principals_and_the_lead_to_workers(self):
        self.service.caller = None
        self.staff(team())
        lead = self.service.resolve("demo/lead")
        self.assertIsNone(self.service.senders["demo/lead"])
        self.assertEqual(self.service.senders["demo/ui"], f"codex:{lead['native_id']}")

    def test_an_existing_lead_sends_to_the_workers_added_under_it(self):
        self.service.add_room("demo")
        lead = self.service.add_member("demo", "lead", "principal")
        self.service.caller = lead
        manifest = {"room": "demo", "defaults": {"model": "m", "effort": "e"},
                    "members": [{"alias": "api", "role": "worker", "harness": "codex", "task": "Add /orders."}]}
        result = self.staff(manifest)
        # The lead staffs its own worker: the caller is the parent, so the task is the caller's.
        self.assertEqual(self.service.senders, {"demo/api": None})
        self.assertEqual(result["members"][0]["sender"], "demo/lead")
        self.service.caller = self.service.resolve("hq/root")
        self.staff({**manifest, "members": [{"alias": "web", "role": "worker", "harness": "codex"}]})
        self.assertEqual(self.service.senders["demo/web"], f"codex:{lead['native_id']}")

    def test_every_principal_gets_a_roster_of_its_direct_reports(self):
        self.service.add_room("demo")
        self.service.add_member("demo", "old", "worker")
        manifest = team()
        manifest["members"][2]["task"] = "\n  Build the order page.\nDetails follow."
        manifest["members"].append({"alias": "old", "role": "worker", "harness": "codex"})
        manifest["members"].append({"alias": "solo", "role": "principal", "harness": "codex",
                                    "parent": "hq/root"})
        for member in manifest["members"][1:3] + manifest["members"][4:5]:
            member["parent"] = "lead"
        self.staff(manifest)
        calls = dict(self.service.calls)
        roster = calls["demo/lead"]["prompt"].split("\n\n", 1)[1]
        self.assertEqual(roster, "\n".join([
            "Team files (absolute paths):",
            f"- Contract: {team_path('.team/CONTRACT.md')} (write it there before work starts)",
            f"- Board: {team_path('.team/BOARD.md')}",
            f"- Decision log: {team_path('.team/DECISIONS.md')}",
            f"- Handoffs: {team_path('.team/handoffs/')} (workers write their handoff files here)",
            f"- Audit reports: {team_path('.team/reports')} (the secretary's; the team does not write there)",
            "",
            "Direct reports staffed with you (session-dns staff; they are created after you, and session-dns "
            "whoami shows them once they exist):",
            "- demo/be-1 | claude sonnet | worktree yes | no first task: brief it",
            "- demo/be-2 | claude sonnet | worktree yes | no first task: brief it",
            "- demo/ui | agy sonnet | worktree no | first task: Build the order page.",
            "- demo/old | codex sonnet | worktree no | already in the room",
        ]))
        self.assertTrue(calls["demo/solo"]["prompt"].startswith("Standby: "))
        self.assertTrue(calls["demo/solo"]["prompt"].endswith("\nDirect reports staffed with you: none."))
        self.assertNotIn("Direct reports", calls["demo/ui"]["prompt"])

    def test_nothing_is_created_below_a_member_that_differs(self):
        self.service.add_room("demo")
        self.service.add_member("demo", "lead", "worker")
        result = self.staff(team())
        status = {m["alias"]: (m["status"], m.get("reason")) for m in result["members"]}
        self.assertEqual(status["lead"][0], "differs")
        self.assertEqual({a: status[a] for a in ("be-1", "be-2", "ui")},
                         {a: ("skipped", "parent lead differs") for a in ("be-1", "be-2", "ui")})
        self.assertEqual(set(dict(self.service.calls)), {"demo/sec"})
        # The plan says so before anything runs.
        planned = self.staff(team(), dry_run=True)
        self.assertEqual(planned["members"][1]["status"], "skipped")

    def test_one_secretary_per_room_across_runs(self):
        self.staff(team())
        second = {"room": "demo", "defaults": {"model": "m", "effort": "e"},
                  "members": [{"alias": "audit", "role": "secretary", "harness": "agy"}]}
        entry = self.staff(second)["members"][0]
        self.assertEqual(entry["status"], "skipped")
        self.assertIn("room demo already has the secretary demo/sec", entry["reason"])

    def test_a_failed_attempt_never_replaces_a_member_that_was_made(self):
        # Another run made sec meanwhile (recorded, not yet seen here); this run's attempt at it fails.
        manifest = team()
        manifest["members"] = manifest["members"][3:]
        path = staffing.team_path(self.service.config, "demo")
        path.parent.mkdir(parents=True)
        made = {"role": "secretary", "harness": "agy", "model": "gemini-4-hydrogen-medium", "effort": "medium",
                "parent": "hq/root", "status": "created", "native": "agy:sec-made", "spawned": {"charter": "secretary"}}
        path.write_text(json.dumps({"room": "demo", "secretary": "sec", "members": {"sec": made}}), encoding="utf-8")
        self.service.failures["sec"] = Error("spawn_reserved", "sec is being spawned")
        result = self.staff(manifest)
        self.assertEqual(result["members"][0]["status"], "failed")
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["members"]["sec"], made)

    def test_one_run_per_room_at_a_time(self):
        with staffing.room_lock(self.service.config, "demo", "audit"):
            with self.assertRaises(Error) as caught:
                self.staff(team())
            self.assertEqual(caught.exception.code, "room_busy")
            self.assertIn("Another staff, audit or parent @demo run for room demo is in progress",
                          caught.exception.message)
            # A dry run reads only and does not wait for the lock.
            self.assertEqual(self.staff(team(), dry_run=True)["counts"], {"create": 5})
        self.assertEqual(self.staff(team())["counts"], {"created": 5})

    def test_members_on_another_machine_are_refused(self):
        for manifest in (team(machine="lab"), team(room="lab:demo")):
            with self.assertRaises(Error) as caught:
                self.staff(manifest)
            self.assertIn("create the room on that machine", caught.exception.message)
            self.assertIn("session-dns spawn MACHINE:ROOM/ALIAS", caught.exception.message)
        manifest = team()
        manifest["members"][0]["machine"] = "lab"
        manifest["members"][2]["alias"] = "lab:ui"
        with self.assertRaises(Error) as caught:
            self.staff(manifest)
        found = {(p["member"], p["field"]): p["message"] for p in caught.exception.details["problems"]}
        self.assertEqual(set(found), {("members[0] (lead)", "machine"), ("members[2] (lab:ui)", "alias")})
        self.assertTrue(all("create the room on that machine" in m for m in found.values()))
        self.assertEqual(self.service.calls, [])

    def test_jobs_must_be_positive(self):
        with self.assertRaises(Error) as caught:
            self.staff(team(), jobs=0)
        self.assertEqual(caught.exception.code, "invalid_argument")

    def test_load_reports_unreadable_and_invalid_files(self):
        path = self.root / "team.json"
        path.write_text("{not json", encoding="utf-8")
        for source in (path, self.root / "missing.json"):
            with self.assertRaises(Error) as caught:
                staffing.load(str(source))
            self.assertEqual(caught.exception.code, "invalid_manifest")
        path.write_text(json.dumps(team()), encoding="utf-8")
        self.assertEqual(staffing.load(str(path)), (team(), str(self.root)))
        with self.assertRaises(Error):
            staffing.plan(self.service, [], base_dir=str(self.root))

    def test_the_template_is_a_valid_manifest(self):
        template = json.loads(json.dumps(staffing.TEMPLATE))
        template["scope"] = [str(self.root)]
        template["defaults"]["cwd"] = str(self.root)
        (self.root / "lead.md").write_text("Lead.\n", encoding="utf-8")
        template["members"][0]["task_file"] = str(self.root / "lead.md")
        self.service.add_room("hq")
        self.service.add_member("hq", "root", "owner")
        result = self.staff(template, dry_run=True)
        self.assertEqual([m["alias"] for m in result["members"]], ["lead", "be-1", "be-2", "ui", "review", "sec"])


class RealServiceTests(unittest.TestCase):
    """Staffing through the real Service: worker threads open their own registry connections."""

    def setUp(self):
        self.root = scratch_dir(self)
        self.project = self.root / "project"
        self.project.mkdir()
        self.config = Config(str(self.root / "state" / "registry.sqlite3"), "test", "/missing/view",
                             "/missing/bridge", "/missing/sock")
        self.service = Service(self.config, self_ref="agy:root")
        self.addCleanup(self.service.close)
        self.service.group_create("hq", [self.root])
        self.service.join("hq/root", role="owner")
        self.bridge = MagicMock(supports_spawn=True, supports_send=True)
        counter = iter(range(1, 100))
        self.bridge.spawn.side_effect = lambda *a, **k: {"status": "created",
                                                         "threadId": f"thread-{next(counter)}"}
        self.bridge.send.return_value = {"status": "queued", "queue_id": "q", "clientUserMessageId": "m"}
        self.service.adapters["codex"] = self.bridge
        self.service.view = MagicMock()
        self.service.view.info.side_effect = Error("missing", "Transcript unavailable.")

    def test_staff_a_room_with_the_real_service(self):
        manifest = {"room": "demo", "scope": [str(self.project)], "description": "demo team",
                    "defaults": {"harness": "codex", "model": "m", "effort": "medium"},
                    "members": [{"alias": "lead", "role": "principal", "task": "Write the contract."},
                                {"alias": "w", "role": "worker", "count": 3},
                                {"alias": "sec", "role": "secretary"}]}
        with patch.object(Service, "_start_supervisor", return_value={"status": "started"}) as supervisor:
            result = staffing.staff(self.service, manifest, jobs=3)
        self.assertEqual(result["counts"], {"created": 5}, result)
        # Only the member with a real task is watched; standby prompts are not.
        self.assertEqual(supervisor.call_count, 1)
        shown = self.service.group_show("demo")
        self.assertEqual(shown["group"]["description"], "demo team")
        self.assertEqual(shown["reservations"], [])
        members = {m["alias"]: m for m in shown["members"]}
        root_id = self.service.resolve("hq/root")["id"]
        self.assertEqual(members["lead"]["spawned_by"], root_id)
        self.assertEqual(members["sec"]["spawned_by"], root_id)
        for alias in ("w-1", "w-2", "w-3"):
            self.assertEqual(members[alias]["spawned_by"], members["lead"]["id"])
            self.assertEqual(members[alias]["role"], "worker")
        self.assertEqual(self.bridge.spawn.call_count, 5)
        self.assertEqual(self.bridge.send.call_count, 5)
        # The workers' first tasks are the lead's, so their reports return to it; the rest are the caller's.
        senders = {row["target_native_id"]: f"{row['from_harness']}:{row['from_native_id']}"
                   for row in self.service.dispatches()["dispatches"]}
        self.assertEqual({alias: senders[m["native_id"]] for alias, m in members.items()}, {
            "lead": "agy:root", "sec": "agy:root", "w-1": f"codex:{members['lead']['native_id']}",
            "w-2": f"codex:{members['lead']['native_id']}", "w-3": f"codex:{members['lead']['native_id']}"})
        again = staffing.staff(self.service, manifest)
        self.assertEqual(again["counts"], {"existing": 5})
        self.assertEqual(self.bridge.spawn.call_count, 5)
        self.assertEqual(self.bridge.send.call_count, 5)

    def test_the_lead_names_its_team_before_it_exists_and_standby_is_a_note(self):
        manifest = {"room": "demo", "scope": [str(self.project)],
                    "defaults": {"harness": "codex", "model": "m", "effort": "medium"},
                    "members": [{"alias": "lead", "role": "principal", "task": "Write the contract."},
                                {"alias": "w", "role": "worker"}]}
        with patch.object(Service, "_start_supervisor", return_value={"status": "started"}):
            staffing.staff(self.service, manifest)
        members = {m["alias"]: m for m in self.service.group_show("demo")["members"]}
        sent = {call.args[0]: call.args[1] for call in self.bridge.send.call_args_list}
        lead_prompt = sent[members["lead"]["native_id"]]
        self.assertIn("Teammates: w (worker, being created).", lead_prompt)
        self.assertIn(f"- Contract: {self.project / '.team' / 'CONTRACT.md'} (write it there", lead_prompt)
        first = {row["target_native_id"]: row for row in self.service.dispatches()["dispatches"]}
        self.assertEqual((first[members["w"]["native_id"]]["kind"], first[members["w"]["native_id"]]["form"]),
                         ("note", "inline"))
        self.assertEqual(first[members["lead"]["native_id"]]["kind"], "task")
        # Nothing binds to the standby note: the worker's report goes to its lead and answers nothing.
        worker = Service(self.config, self_ref=f"codex:{members['w']['native_id']}")
        self.addCleanup(worker.close)
        worker.adapters["codex"] = self.bridge
        report = worker.report("Ready.")
        self.assertEqual(report["dispatch"]["target_native_id"], members["lead"]["native_id"])
        self.assertIsNone(report["dispatch"]["reply_to"])

    def test_a_fresh_team_waits_only_on_its_first_tasks(self):
        manifest = {"room": "demo", "scope": [str(self.project)],
                    "defaults": {"harness": "codex", "model": "m", "effort": "medium"},
                    "members": [{"alias": "lead", "role": "principal", "task": "Write the contract."},
                                {"alias": "w", "role": "worker", "count": 2},
                                {"alias": "rev", "role": "reviewer", "task": "Review the interface."}]}
        with patch.object(Service, "_start_supervisor", return_value={"status": "started"}):
            staffing.staff(self.service, manifest)
        pack = digest.build(self.service, "@demo", git=False, live=False)
        self.assertEqual(sorted((item["waiter"], item["on"], item["first_line"]) for item in pack["waiting"]),
                         [("demo/lead", "demo/rev", "Review the interface."),
                          ("hq/root", "demo/lead", "Write the contract.")])
        self.assertEqual({item["to"] for item in pack["work"]}, {"demo/lead", "demo/rev"})
        self.assertTrue(all(item.get("first_task") for item in pack["work"]))
        self.assertEqual(pack["stalled"], [])
        # Each member finds the charter it was given, the standby workers included.
        self.assertEqual({alias: self.service.charter(f"demo/{alias}")["charter"]
                          for alias in ("lead", "w-1", "w-2", "rev")},
                         {"lead": "principal", "w-1": "worker", "w-2": "worker", "rev": "reviewer"})

    def test_a_rerun_sends_a_first_prompt_that_failed(self):
        manifest = {"room": "demo", "scope": [str(self.project)],
                    "defaults": {"harness": "codex", "model": "m", "effort": "medium"},
                    "members": [{"alias": "lead", "role": "principal", "task": "Write the contract."},
                                {"alias": "w", "role": "worker"}]}
        self.bridge.send.side_effect = [Error("bridge_failed", "refused")]
        with patch.object(Service, "_start_supervisor", return_value={"status": "started"}):
            first = staffing.staff(self.service, manifest)
        self.assertEqual({m["alias"]: m["status"] for m in first["members"]}, {"lead": "failed", "w": "skipped"})
        lead = self.service.resolve("demo/lead")
        self.assertEqual(first["members"][0]["native"], f"codex:{lead['native_id']}")
        self.bridge.send.side_effect = None
        with patch.object(Service, "_start_supervisor", return_value={"status": "started"}):
            again = staffing.staff(self.service, manifest)
        entries = {m["alias"]: m for m in again["members"]}
        self.assertEqual((entries["lead"]["status"], entries["lead"]["first_prompt"]), ("existing", "resent"))
        self.assertEqual(entries["w"]["status"], "created")
        # The lead's prompt went before the worker was made, and it carries the charter again.
        calls = self.bridge.send.call_args_list
        self.assertEqual(calls[1].args[0], lead["native_id"])
        self.assertIn("sent again", calls[1].args[1])
        self.assertIn(charters.builtin("principal"), calls[1].args[1])
        self.assertEqual(calls[2].args[0], self.service.resolve("demo/w")["native_id"])
        saved = staffing.read_team(self.config, "demo")["members"]
        self.assertEqual(saved["lead"]["status"], "created")
        # Once it arrived, a third run sends nothing.
        staffing.staff(self.service, manifest)
        self.assertEqual(self.bridge.send.call_count, 3)


    def lead_and_worker(self, **room):
        return {"room": "demo", "scope": [str(self.project)], **room,
                "defaults": {"harness": "codex", "model": "m", "effort": "medium"},
                "members": [{"alias": "lead", "role": "principal", "task": "Write the contract."},
                            {"alias": "w", "role": "worker"}]}

    def staff_now(self, manifest, service=None):
        with patch.object(Service, "_start_supervisor", return_value={"status": "started"}):
            return staffing.staff(service or self.service, manifest)

    def first_keys(self, alias):
        member = self.service.resolve(f"demo/{alias}")
        return [(row["idempotency_key"], row["delivery_status"]) for row in self.service.dispatches()["dispatches"]
                if row["target_native_id"] == member["native_id"]]

    def test_a_member_staff_did_not_make_is_never_sent_a_first_prompt(self):
        self.service.group_create("demo", [self.project])
        hand = Service(self.config, self_ref="codex:by-hand")
        self.addCleanup(hand.close)
        hand.join("demo/lead", role="principal")
        manifest = self.lead_and_worker()
        for _ in range(2):
            entries = {m["alias"]: m for m in self.staff_now(manifest)["members"]}
            self.assertEqual(entries["lead"]["status"], "existing")
            self.assertNotIn("first_prompt", entries["lead"])
        sent_to = [call.args[0] for call in self.bridge.send.call_args_list]
        self.assertNotIn("by-hand", sent_to)
        self.assertEqual(len(sent_to), 1)  # w, once.

    def test_a_run_stopped_between_registration_and_sending_is_completed_by_the_next(self):
        manifest = self.lead_and_worker()
        original = Service._send

        def stop(service, ref, text, key, *args, **kwargs):
            raise KeyboardInterrupt("stopped")
        with patch.object(Service, "_send", stop):
            with self.assertRaises(KeyboardInterrupt):
                self.staff_now(manifest)
        self.assertIsNone(staffing.read_team(self.config, "demo"))
        lead = self.service.resolve("demo/lead")
        self.assertEqual(self.first_keys("lead"), [])
        with patch.object(Service, "_send", original):
            again = {m["alias"]: m for m in self.staff_now(manifest)["members"]}
        self.assertEqual((again["lead"]["status"], again["lead"]["first_prompt"]), ("existing", "resent"))
        self.assertEqual(again["w"]["status"], "created")
        self.assertEqual(self.first_keys("lead"), [(f"staff-first:demo/lead:{lead['native_id']}", "queued")])
        self.assertEqual(staffing.read_team(self.config, "demo")["members"]["lead"]["status"], "created")
        # Arrived: a third run sends nothing.
        self.staff_now(manifest)
        self.assertEqual(len(self.first_keys("lead")), 1)

    def test_a_failed_first_prompt_is_sent_again_under_a_new_key_until_one_arrives(self):
        manifest = self.lead_and_worker()
        self.bridge.send.side_effect = [Error("bridge_failed", "refused")]
        self.staff_now(manifest)
        lead = self.service.resolve("demo/lead")
        key = f"staff-first:demo/lead:{lead['native_id']}"
        self.assertEqual(self.first_keys("lead"), [(key, "failed")])
        # Ordinary mail that arrives meanwhile does not count as the first prompt.
        self.bridge.send.side_effect = None
        self.service.send("demo/lead", "an unrelated note", idempotency_key="qa", kind="note", cross_group=True)
        self.staff_now(manifest)
        self.assertEqual(sorted(k for k, status in self.first_keys("lead") if k.startswith("staff-first:")),
                         [key, f"{key}:again-1"])

    def test_the_first_prompt_is_sent_as_the_registered_parent_whoever_runs_staff(self):
        # No under: the lead's parent is whoever runs staff, root the first time and alt the second.
        manifest = self.lead_and_worker()
        self.bridge.send.side_effect = [Error("bridge_failed", "refused")]
        self.staff_now(manifest)
        self.bridge.send.side_effect = None
        other = Service(self.config, self_ref="agy:alt")
        self.addCleanup(other.close)
        other.adapters["codex"] = self.bridge
        other.view = self.service.view
        other.join("hq/alt", role="owner")
        result = {m["alias"]: m for m in self.staff_now(manifest, other)["members"]}
        self.assertEqual((result["lead"]["first_prompt"], result["lead"]["sender"]), ("resent", "hq/root"))
        lead = self.service.resolve("demo/lead")
        resent = [row for row in self.service.dispatches()["dispatches"]
                  if row["target_native_id"] == lead["native_id"] and row["delivery_status"] == "queued"]
        self.assertEqual([(row["from_harness"], row["from_native_id"]) for row in resent], [("agy", "root")])

    def test_no_first_prompt_when_the_parent_left_or_the_alias_moved(self):
        manifest = self.lead_and_worker()
        self.bridge.send.side_effect = [Error("bridge_failed", "refused")]
        self.staff_now(manifest)
        self.bridge.send.side_effect = None
        other = Service(self.config, self_ref="agy:alt")
        self.addCleanup(other.close)
        other.adapters["codex"] = self.bridge
        other.join("hq/alt", role="owner")
        self.service.leave("hq/root")
        result = {m["alias"]: m for m in self.staff_now(manifest, other)["members"]}
        self.assertEqual(result["lead"]["status"], "skipped")
        self.assertIn("its registered parent hq/root is no longer active", result["lead"]["reason"])
        self.assertEqual(self.bridge.send.call_count, 1)
        # The alias now names another session than the team file records: differs, nothing sent.
        stranger = Service(self.config, self_ref="codex:stranger")
        self.addCleanup(stranger.close)
        stranger.join("demo/lead", role="principal", replace=True)
        result = {m["alias"]: m for m in self.staff_now(manifest, other)["members"]}
        self.assertEqual(result["lead"]["status"], "differs")
        self.assertIn("the alias is bound to codex:stranger, the team file records codex:thread-1",
                      result["lead"]["reason"])
        self.assertEqual(self.bridge.send.call_count, 1)

    def test_under_and_a_secretary_stay_outside_the_team(self):
        self.staff_now(self.lead_and_worker())
        secretary = {"room": "demo", "defaults": {"harness": "codex", "model": "m", "effort": "medium"},
                     "members": [{"alias": "sec", "role": "secretary"}]}
        self.staff_now(secretary)
        with self.assertRaises(Error) as caught:
            staffing.plan(self.service, {**self.lead_and_worker(), "room": "other", "under": "demo/sec"})
        self.assertIn("demo/sec is a secretary", caught.exception.message)
        # A session in another room that works below a member of demo is part of the team.
        self.service.group_create("side", [self.root / "side"])
        helper = Service(self.config, self_ref="codex:helper")
        self.addCleanup(helper.close)
        helper.join("side/helper", parent="demo/lead", cross_group=True)
        audited = {"room": "audited", "scope": [str(self.project)],
                   "defaults": {"harness": "codex", "model": "m", "effort": "medium"},
                   "members": [{"alias": "sec", "role": "secretary", "parent": "side/helper"}]}
        self.assertIsNotNone(staffing.plan(self.service, audited))
        with self.assertRaises(Error) as caught:
            staffing.plan(self.service, {**audited, "room": "demo", "members": [
                {"alias": "sec2", "role": "secretary", "parent": "side/helper"}]})
        self.assertTrue(any("side/helper works below a member of room demo" in problem["message"]
                            for problem in caught.exception.details["problems"]), caught.exception.details)

    def test_room_settings_stay_as_the_team_file_made_them(self):
        self.staff_now(self.lead_and_worker(lang="zh"))
        before = staffing.read_team(self.config, "demo")
        sub = self.project / "sub"
        sub.mkdir()
        later = {"room": "demo", "scope": [str(sub)], "lang": "en", "under": "hq/root",
                 "defaults": {"harness": "codex", "model": "m", "effort": "medium"},
                 "members": [{"alias": "rev", "role": "reviewer", "parent": "lead"}]}
        result = self.staff_now(later)
        self.assertEqual(result["room_settings"], {"status": "differs", "fields": [
            {"field": "under", "team": None, "manifest": "hq/root"},
            {"field": "lang", "team": "zh", "manifest": "en"}]})
        self.assertEqual(staffing.exit_status(result), 1)
        self.assertEqual(result["files"]["contract"], str(self.project / ".team" / "CONTRACT.md"))
        after = staffing.read_team(self.config, "demo")
        self.assertEqual({k: after.get(k) for k in staffing.ROOM_SETTINGS},
                         {k: before.get(k) for k in staffing.ROOM_SETTINGS})
        self.assertEqual(after["members"]["rev"]["status"], "created")
        self.assertIn("room: differs (under: team none, manifest hq/root; lang: team zh, manifest en); the team file "
                      "keeps what it was created with; session-dns parent @demo hq/root changes under",
                      staffing.render(result))

    def test_the_team_file_belongs_to_the_room_that_made_it_and_keeps_its_paths(self):
        agreed = self.root / "agreed.md"
        agreed.write_text("AC-1\n", encoding="utf-8")
        self.staff_now(self.lead_and_worker(contract=str(agreed)))
        team = staffing.read_team(self.config, "demo")
        first = self.service.group_show("demo")["group"]
        folder = self.project / ".team"
        self.assertEqual(team["room_id"], first["id"])
        self.assertEqual({key: team[key] for key in ("contract", "reports", "board", "log", "handoffs")}, {
            "contract": str(agreed), "reports": str(folder / "reports"), "board": str(folder / "BOARD.md"),
            "log": str(folder / "DECISIONS.md"), "handoffs": str(folder / "handoffs") + os.sep})
        # Another first scope does not move the files the team was told about.
        other = self.root / "other"
        other.mkdir()
        self.service.group_update("demo", scopes=[str(other), str(self.project)])
        view = digest.team_view(self.service, "demo")
        self.assertEqual((view["board"]["path"], view["log"]["path"]),
                         (str(folder / "BOARD.md"), str(folder / "DECISIONS.md")))
        # The room is archived and a new one takes its name: the old team file is not the new room's team.
        with self.service.store.write() as db:
            db.execute("UPDATE groups SET archived_at='2026-12-14T00:00:00Z' WHERE id=?", (first["id"],))
        self.service.group_create("demo", [self.project])
        self.assertIsNone(staffing.read_team(self.config, "demo"))
        self.assertIsNone(staffing.team_summary(self.config, "demo"))
        self.assertIsNone(digest.team_view(self.service, "demo"))
        from session_dns import audit
        with self.assertRaises(Error) as caught:
            audit.plan(self.service, "demo")
        self.assertEqual(caught.exception.details["contract"], str(folder / "CONTRACT.md"))
        # Staff starts the new room's own team file and keeps the old one beside it.
        self.staff_now({"room": "demo", "defaults": {"harness": "codex", "model": "m", "effort": "medium"},
                        "members": [{"alias": "solo", "role": "principal"}]})
        fresh = staffing.read_team(self.config, "demo")
        self.assertEqual(fresh["room_id"], self.service.group_show("demo")["group"]["id"])
        self.assertEqual(sorted(fresh["members"]), ["solo"])
        self.assertEqual(fresh["contract"], str(folder / "CONTRACT.md"))
        kept = staffing.team_path(self.config, "demo").with_name(f"demo.json.room-{first['id']}")
        self.assertEqual(json.loads(kept.read_text(encoding="utf-8"))["contract"], str(agreed))

    def test_under_and_parents_are_kept_as_full_references_with_their_sessions(self):
        manifest = self.lead_and_worker(under="root")
        self.staff_now(manifest)
        team = staffing.read_team(self.config, "demo")
        self.assertEqual((team["under"], team["under_native"]), ("hq/root", "agy:root"))
        lead = self.service.resolve("demo/lead")
        self.assertEqual({alias: (record["parent"], record["parent_native"])
                          for alias, record in team["members"].items()},
                         {"lead": ("hq/root", "agy:root"), "w": ("demo/lead", f"codex:{lead['native_id']}")})
        # The same short name means the same member: nothing differs.
        self.assertNotIn("room_settings", self.staff_now(manifest))
        # A short name in an older file is a member of the team's own room.
        path = staffing.team_path(self.config, "demo")
        older = {key: value for key, value in team.items() if key != "under_native"}
        path.write_text(json.dumps({**older, "under": "root"}), encoding="utf-8")
        self.assertEqual(staffing.team_summary(self.config, "demo")["under"], "demo/root")

    def test_a_secretary_whose_parent_moved_into_the_team_is_not_sent_its_first_prompt(self):
        self.staff_now(self.lead_and_worker())
        secretary = {"room": "demo", "defaults": {"harness": "codex", "model": "m", "effort": "medium"},
                     "members": [{"alias": "sec", "role": "secretary"}]}
        self.bridge.send.side_effect = [Error("bridge_failed", "refused")]
        self.assertEqual(self.staff_now(secretary)["members"][0]["status"], "failed")
        self.bridge.send.side_effect = None
        sent = self.bridge.send.call_count
        # Between the runs the secretary's parent becomes the audited lead.
        moved = Service(self.config, self_ref=f"codex:{self.service.resolve('demo/sec')['native_id']}")
        self.addCleanup(moved.close)
        moved.set_parent("self", "demo/lead")
        entry = self.staff_now(secretary)["members"][0]
        self.assertEqual(entry["status"], "skipped")
        self.assertIn("its parent demo/lead is part of the team of room demo", entry["reason"])
        self.assertEqual(self.bridge.send.call_count, sent)

    def team_under_root(self):
        """Room demo staffed under hq/root, with a secretary, and a reviewer whose parent is a member of another
        room outside the team; hq/new is a second root."""
        self.service.group_create("side", [self.root / "side"])
        helper = Service(self.config, self_ref="codex:helper")
        self.addCleanup(helper.close)
        helper.join("side/helper", parent="hq/root", cross_group=True)
        manifest = self.lead_and_worker(under="hq/root")
        manifest["members"] += [{"alias": "sec", "role": "secretary"},
                                {"alias": "rev", "role": "reviewer", "parent": "side/helper"}]
        self.staff_now(manifest)
        return self.second_root()

    def second_root(self, alias="new", session="codex:new-root"):
        newer = Service(self.config, self_ref=session)
        self.addCleanup(newer.close)
        newer.join(f"hq/{alias}", role="owner")
        return newer

    def parents(self):
        def ref(member_id):
            row = self.service.store.db.execute("SELECT m.alias, g.name FROM members m JOIN groups g ON "
                                                "g.id=m.group_id WHERE m.id=?", (member_id,)).fetchone()
            return f"{row['name']}/{row['alias']}" if row else None
        with self.service.store.snapshot():
            return {m["alias"]: ref(m["spawned_by"]) for m in self.service.group_show("demo")["members"]}

    def parent_ids(self):
        return {m["alias"]: m["spawned_by"] for m in self.service.group_show("demo")["members"]}

    @staticmethod
    def statuses(result):
        return {m["ref"].split("/", 1)[1]: m["status"] for m in result["members"]}

    def test_parent_at_room_puts_the_team_under_another_member(self):
        self.team_under_root()
        path = staffing.team_path(self.config, "demo")
        before, text = self.parents(), path.read_text(encoding="utf-8")
        self.assertEqual(before, {"lead": "hq/root", "w": "demo/lead", "sec": "hq/root", "rev": "side/helper"})
        # A dry run says what would change and changes nothing.
        plan = self.service.set_parent("@demo", "hq/new", dry_run=True)
        self.assertEqual(self.statuses(plan), {"lead": "move", "rev": "kept", "sec": "move"})
        self.assertEqual((plan["team_file"]["status"], plan["changed"]), ("update", True))
        self.assertEqual((self.parents(), path.read_text(encoding="utf-8")), (before, text))
        # The top level under the old root moves; the worker stays under its lead; the reviewer under side/helper is
        # kept and named with the commands that would move it.
        done = self.service.set_parent("@demo", "hq/new")
        native = {alias: f"codex:{self.service.resolve(f'demo/{alias}')['native_id']}" for alias in before}
        self.assertEqual(done["members"], [
            {"ref": "demo/lead", "native": native["lead"], "status": "moved", "from": "hq/root",
             "from_native": "agy:root", "to": "hq/new"},
            {"ref": "demo/rev", "native": native["rev"], "status": "kept", "parent": "side/helper",
             "parent_native": "codex:helper",
             "reason": "its parent is outside the team and is not the upper level being replaced",
             "move_with": ["session-dns parent demo/rev hq/new --cross-group",
                           "session-dns parent @demo hq/new --from side/helper"]},
            {"ref": "demo/sec", "native": native["sec"], "status": "moved", "from": "hq/root",
             "from_native": "agy:root", "to": "hq/new"}])
        self.assertEqual((done["previous"], done["replaced"]), ({"under": "hq/root", "under_native": "agy:root"},
                                                                {"session": "agy:root", "ref": "hq/root"}))
        self.assertEqual(self.parents(), {"lead": "hq/new", "w": "demo/lead", "sec": "hq/new", "rev": "side/helper"})
        team = staffing.read_team(self.config, "demo")
        self.assertEqual((team["under"], team["under_native"]), ("hq/new", "codex:new-root"))
        self.assertEqual({alias: (record["parent"], record.get("parent_native"))
                          for alias, record in team["members"].items() if alias in ("lead", "sec")},
                         {"lead": ("hq/new", "codex:new-root"), "sec": ("hq/new", "codex:new-root")})
        self.assertEqual(team["members"]["rev"]["parent"], "side/helper")
        # Running it again has nothing to change, and staff with the new under finds nothing that differs.
        again = self.service.set_parent("@demo", "hq/new")
        self.assertEqual((self.statuses(again), again["team_file"]["status"], again["changed"]),
                         ({"rev": "kept"}, "unchanged", False))
        self.assertNotIn("room_settings", self.staff_now(self.lead_and_worker(under="hq/new")))
        # --from names the upper level being replaced: the reviewer follows from side/helper.
        moved = self.service.set_parent("@demo", "hq/new", from_ref="side/helper")
        self.assertEqual(self.statuses(moved), {"rev": "moved"})
        self.assertEqual(self.parents()["rev"], "hq/new")
        # --none clears under and the top level's parents; again, nothing more.
        cleared = self.service.set_parent("@demo", none=True)
        self.assertEqual([(m["ref"], m["status"], m["to"]) for m in cleared["members"]],
                         [("demo/lead", "moved", None), ("demo/rev", "moved", None), ("demo/sec", "moved", None)])
        self.assertEqual(self.parents(), {"lead": None, "w": "demo/lead", "sec": None, "rev": None})
        team = staffing.read_team(self.config, "demo")
        self.assertNotIn("under", team)
        self.assertNotIn("under_native", team)
        self.assertEqual({alias: record["parent"] for alias, record in team["members"].items()},
                         {"lead": None, "w": "demo/lead", "sec": None, "rev": None})
        self.assertFalse(self.service.set_parent("@demo", none=True)["changed"])
        # Members without a parent follow the team under the next one.
        placed = self.service.set_parent("@demo", "hq/root")
        self.assertEqual(self.statuses(placed), {"lead": "moved", "rev": "moved", "sec": "moved"})
        self.assertEqual(self.parents()["lead"], "hq/root")

    def test_parent_at_room_checks_the_parent_as_staff_and_audit_do(self):
        self.team_under_root()
        below = Service(self.config, self_ref="codex:below")
        self.addCleanup(below.close)
        below.join("side/below", parent="demo/lead", cross_group=True)
        for parent, code, text in (
                ("demo/w", "invalid_parent", "demo/w is part of the team of room demo"),
                ("side/below", "invalid_parent", "side/below is part of the team of room demo"),
                ("demo/sec", "invalid_parent", "demo/sec is a secretary"),
                ("codex:stranger", "member_not_found", "codex:stranger is not a registered member"),
                ("@hq", "invalid_parent", "@hq is a room")):
            with self.assertRaises(Error) as caught:
                self.service.set_parent("@demo", parent)
            self.assertEqual(caught.exception.code, code, parent)
            self.assertIn(text, caught.exception.message)
        # --from names a session outside the team that the registry knows.
        for given, code, text in (
                ("side/below", "invalid_parent", "side/below is part of the team of room demo: --from names"),
                ("codex:stranger", "member_not_found", "codex:stranger is not a session the registry knows"),
                ("@hq", "invalid_parent", "--from @hq is a room")):
            with self.assertRaises(Error) as caught:
                self.service.set_parent("@demo", "hq/new", from_ref=given)
            self.assertEqual(caught.exception.code, code, given)
            self.assertIn(text, caught.exception.message)
        with self.assertRaises(Error) as caught:
            self.service.set_parent("@demo")
        self.assertEqual(caught.exception.code, "invalid_parent")
        # A room that was never staffed has no team file: parent REF PARENT places one member.
        self.service.group_create("plain", [self.root / "plain"])
        with self.assertRaises(Error) as caught:
            self.service.set_parent("@plain", "hq/new")
        self.assertEqual(caught.exception.code, "no_team")
        self.assertIn("session-dns parent REF PARENT", caught.exception.message)
        for options in ({"dry_run": True}, {"from_ref": "hq/root"}):
            with self.assertRaises(Error) as caught:
                self.service.set_parent("demo/lead", "hq/new", cross_group=True, **options)
            self.assertEqual(caught.exception.code, "invalid_argument")
        self.assertEqual(self.parents()["lead"], "hq/root")

    def test_a_member_put_under_the_new_holder_of_the_old_alias_is_kept(self):
        self.team_under_root()
        # The old root leaves, another session takes hq/root, and the reviewer is put under it by hand.
        self.service.leave("hq/root")
        holder = self.second_root("root", "codex:holder")
        holder.set_parent("demo/rev", "hq/root", cross_group=True)
        result = holder.set_parent("@demo", "hq/new")
        self.assertEqual(self.statuses(result), {"lead": "moved", "sec": "moved", "rev": "kept"})
        rev = next(m for m in result["members"] if m["ref"] == "demo/rev")
        self.assertEqual((rev["parent"], rev["parent_native"]), ("hq/root", "codex:holder"))
        self.assertEqual(self.parents(), {"lead": "hq/new", "w": "demo/lead", "sec": "hq/new", "rev": "hq/root"})

    def test_the_old_roots_session_rejoined_inside_the_team_keeps_its_workers(self):
        self.staff_now(self.lead_and_worker(under="hq/root"))
        self.second_root()
        # The old root's session leaves hq and becomes a principal in the room, with the worker under it.
        self.service.leave("hq/root")
        self.service.join("demo/boss", role="principal")
        self.service.set_parent("demo/w", "demo/boss")
        boss = self.service.resolve("demo/boss")["id"]
        result = self.service.set_parent("@demo", "hq/new")
        self.assertEqual(self.statuses(result), {"boss": "moved", "lead": "moved"})
        self.assertEqual(self.parents(), {"boss": "hq/new", "lead": "hq/new", "w": "demo/boss"})
        self.assertEqual(self.parent_ids()["w"], boss)

    def test_explicit_parents_outside_the_team_stay_through_none_twice_and_a_move(self):
        self.service.join("hq/other", "codex:other", role="owner")
        manifest = self.lead_and_worker(under="hq/root")
        manifest["members"] += [{"alias": "q", "role": "principal", "parent": "hq/other"},
                                {"alias": "sec", "role": "secretary", "parent": "hq/other"}]
        manifest["members"][1]["parent"] = "lead"
        self.staff_now(manifest)
        self.second_root()
        for attempt in range(2):
            cleared = self.service.set_parent("@demo", none=True)
            self.assertEqual(self.statuses(cleared),
                             {"lead": "moved", "q": "kept", "sec": "kept"} if attempt == 0 else
                             {"q": "kept", "sec": "kept"})
            q = next(m for m in cleared["members"] if m["ref"] == "demo/q")
            self.assertEqual(q["move_with"], ["session-dns parent demo/q --none",
                                              "session-dns parent @demo --none --from hq/other"])
        self.assertEqual(self.parents(), {"lead": None, "q": "hq/other", "sec": "hq/other", "w": "demo/lead"})
        moved = self.service.set_parent("@demo", "hq/new")
        self.assertEqual(self.statuses(moved), {"lead": "moved", "q": "kept", "sec": "kept"})
        self.assertEqual(self.parents(), {"lead": "hq/new", "q": "hq/other", "sec": "hq/other", "w": "demo/lead"})
        team = staffing.read_team(self.config, "demo")
        self.assertEqual((team["members"]["q"]["parent"], team["members"]["sec"]["parent"]), ("hq/other", "hq/other"))

    def test_members_the_team_file_does_not_list_follow_by_the_registry(self):
        self.staff_now(self.lead_and_worker(under="hq/root"))
        self.second_root()
        # Two principals that joined by hand: one without a parent, one under the old root.
        for alias, parent in (("loose", None), ("late", "hq/root")):
            session = Service(self.config, self_ref=f"codex:{alias}")
            self.addCleanup(session.close)
            session.join(f"demo/{alias}", role="principal", parent=parent, cross_group=parent is not None)
        self.assertNotIn("late", staffing.read_team(self.config, "demo")["members"])
        for target, expected in (("hq/new", "hq/new"), (None, None), ("hq/new", "hq/new")):
            result = self.service.set_parent("@demo", target, none=target is None)
            self.assertEqual(self.statuses(result), {"lead": "moved", "loose": "moved", "late": "moved"})
            self.assertEqual({alias: parent for alias, parent in self.parents().items() if alias != "w"},
                             {"lead": expected, "loose": expected, "late": expected})

    def test_a_legacy_team_file_without_under_native_whose_alias_was_reused(self):
        self.staff_now(self.lead_and_worker(under="hq/root"))
        self.second_root()
        path = staffing.team_path(self.config, "demo")
        team = json.loads(path.read_text(encoding="utf-8"))
        del team["under_native"]
        path.write_text(json.dumps(team), encoding="utf-8")
        old = self.parent_ids()["lead"]
        # The old root leaves and another session takes its alias: the lead's parent registration is retired.
        self.service.leave("hq/root")
        self.second_root("root", "codex:holder")
        result = self.service.set_parent("@demo", "hq/new")
        self.assertEqual(result["replaced"], {"session": "codex:holder", "ref": "hq/root"})
        lead = next(m for m in result["members"] if m["ref"] == "demo/lead")
        self.assertEqual((lead["status"], lead["from"], lead["from_native"]), ("moved", "hq/root", "agy:root"))
        self.assertNotEqual(self.parent_ids()["lead"], old)
        self.assertEqual(self.parents()["lead"], "hq/new")

    def test_without_under_the_principals_under_the_caller_follow_only_with_from(self):
        # Staffed without under: the principal went under the session that ran staff, which nothing records as
        # the team's upper level.
        self.staff_now(self.lead_and_worker())
        self.assertNotIn("under", staffing.read_team(self.config, "demo"))
        self.second_root()
        kept = self.service.set_parent("@demo", "hq/new")
        self.assertEqual(self.statuses(kept), {"lead": "kept"})
        self.assertEqual(kept["members"][0]["move_with"][1], "session-dns parent @demo hq/new --from hq/root")
        self.assertEqual(kept["replaced"], {"session": None, "ref": None})
        self.assertEqual(self.parents()["lead"], "hq/root")
        moved = self.service.set_parent("@demo", "hq/new", from_ref="hq/root")
        self.assertEqual((self.statuses(moved), moved["replaced"]),
                         ({"lead": "moved"}, {"session": "agy:root", "ref": "hq/root"}))
        self.assertEqual(self.parents()["lead"], "hq/new")
        # A session that has left can be named by its HARNESS:ID.
        self.service.set_parent("demo/lead", "hq/root", cross_group=True)
        self.service.leave("hq/root")
        self.assertEqual(self.statuses(self.service.set_parent("@demo", none=True, from_ref="agy:root")),
                         {"lead": "moved"})

    def test_parent_at_room_says_which_part_happened_when_the_team_file_cannot_be_written(self):
        self.team_under_root()
        with patch.object(staffing, "write_team", side_effect=PermissionError(13, "Permission denied")):
            with self.assertRaises(Error) as caught:
                self.service.set_parent("@demo", "hq/new")
        error = caught.exception
        self.assertEqual((error.code, error.details["moved"]), ("team_write_failed", ["demo/lead", "demo/sec"]))
        self.assertIn("The registry has 2 member(s) moved under hq/new (demo/lead, demo/sec), but the team file",
                      error.message)
        self.assertIn("It still records under hq/root. Run the same command again to write it.", error.message)
        self.assertEqual(self.parents()["lead"], "hq/new")
        self.assertEqual(staffing.read_team(self.config, "demo")["under"], "hq/root")
        # Running it again writes the team file and moves nothing more.
        again = self.service.set_parent("@demo", "hq/new")
        self.assertEqual((self.statuses(again), again["team_file"]["status"]), ({"rev": "kept"}, "updated"))
        self.assertEqual(staffing.read_team(self.config, "demo")["under"], "hq/new")
        self.assertFalse(self.service.set_parent("@demo", "hq/new")["changed"])

    def test_a_retry_after_a_failed_write_writes_the_file_one_run_writes(self):
        """The reviewer's case: a member put under the old root by hand, then --none, whose write fails."""
        written = {}
        for failing in (False, True):
            self.setUp()
            self.team_under_root()
            self.service.set_parent("demo/rev", "hq/root", cross_group=True)
            if failing:
                with patch.object(staffing, "write_team", side_effect=OSError(28, "No space left on device")):
                    with self.assertRaises(Error) as caught:
                        self.service.set_parent("@demo", none=True)
                self.assertEqual(caught.exception.details["moved"], ["demo/lead", "demo/rev", "demo/sec"])
                self.assertEqual(staffing.read_team(self.config, "demo")["members"]["rev"]["parent"], "side/helper")
            self.service.set_parent("@demo", none=True)
            self.assertFalse(self.service.set_parent("@demo", none=True)["changed"])
            team = staffing.read_team(self.config, "demo")
            self.assertEqual(team["members"]["rev"]["parent"], None)
            written[failing] = self.comparable(team)
            self.assertEqual(self.parents()["rev"], None)
            self.service.set_parent("@demo", "hq/new")
            self.assertEqual(self.parents()["rev"], "hq/new")
        self.assertEqual(written[True], written[False])

    def comparable(self, team):
        """A team file without what differs between two fresh setups: the time, the paths, the spawned sessions."""
        natives = {f"codex:{m['native_id']}": m["alias"] for m in self.service.group_show("demo")["members"]}
        text = json.dumps({k: v for k, v in team.items() if k not in ("updated_at", "room_id")}, sort_keys=True)
        text = text.replace(json.dumps(str(self.root))[1:-1], "ROOT")  # as JSON spells it (\\ on Windows)
        for native, alias in natives.items():
            text = text.replace(f'"{native}"', f'"session of {alias}"')
        return json.loads(text)

    def test_a_registry_failure_changes_nothing_and_says_so(self):
        self.team_under_root()
        path = staffing.team_path(self.config, "demo")
        before, text = self.parents(), path.read_bytes()
        real = self.service._team_parent_plan

        def then_fail(*args, **kwargs):
            planned = real(*args, **kwargs)
            self.service.store.db.execute("UPDATE members SET spawned_by=NULL WHERE id=?", (planned["moves"][0]["id"],))
            raise sqlite3.OperationalError("disk I/O error")
        with patch.object(self.service, "_team_parent_plan", side_effect=then_fail):
            with self.assertRaises(Error) as caught:
                self.service.set_parent("@demo", "hq/new")
        self.assertEqual(caught.exception.code, "registry_error")
        self.assertIn("Nothing changed: no member was moved (the registry rolled back) and the team file was not "
                      "written.", caught.exception.message)
        self.assertEqual((self.parents(), path.read_bytes()), (before, text))

    def test_a_team_file_with_fields_of_the_wrong_type_is_refused(self):
        self.team_under_root()
        path = staffing.team_path(self.config, "demo")
        good = json.loads(path.read_text(encoding="utf-8"))
        for change, problem in ((lambda t: t.update(under={"bad": 1}), "under is not a string"),
                                (lambda t: t.update(members=[]), "members is not an object"),
                                (lambda t: t["members"]["lead"].update(parent={"bad": 1}),
                                 "members.lead.parent is not a string"),
                                (lambda t: t["members"].update(lead="x"), "members.lead is not an object")):
            team = json.loads(json.dumps(good))
            change(team)
            path.write_text(json.dumps(team), encoding="utf-8")
            for dry_run in (True, False):
                with self.assertRaises(Error) as caught:
                    self.service.set_parent("@demo", "hq/new", dry_run=dry_run)
                self.assertEqual(caught.exception.code, "no_team")
                self.assertIn(problem, caught.exception.message)
        path.write_text("{", encoding="utf-8")
        with self.assertRaises(Error) as caught:
            self.service.set_parent("@demo", "hq/new")
        self.assertEqual(caught.exception.code, "no_team")

    def test_parent_at_room_waits_for_a_staff_or_audit_run_of_the_room(self):
        newer = self.team_under_root()
        from session_dns import service as module
        # A staff run that planned its new principal under the old root holds the room's run lock until it has
        # spawned it: parent @demo waits, then is refused, and changes nothing.
        manifest = self.lead_and_worker(under="hq/root")
        manifest["members"] = [{"alias": "second", "role": "principal", "task": "Check files."}]
        ordinary, attempts = staffing.plan, []

        def interleave(*args, **kwargs):
            planned = ordinary(*args, **kwargs)
            started = time.monotonic()
            with self.assertRaises(Error) as caught:
                newer.set_parent("@demo", "hq/new")
            attempts.append((caught.exception.code, caught.exception.message, time.monotonic() - started))
            return planned
        with patch.object(module, "TEAM_RUN_WAIT", 0.3), patch.object(staffing, "plan", side_effect=interleave):
            self.assertEqual(self.staff_now(manifest)["counts"], {"created": 1})
        code, message, waited = attempts[0]
        self.assertEqual(code, "room_busy")
        self.assertIn("so this parent @demo did not start and nothing changed", message)
        self.assertGreaterEqual(waited, 0.3)
        self.assertEqual(staffing.read_team(self.config, "demo")["under"], "hq/root")
        self.assertEqual(self.parents()["second"], "hq/root")
        # Afterwards it moves the new principal with the rest of the top level.
        self.assertEqual(self.statuses(newer.set_parent("@demo", "hq/new")),
                         {"lead": "moved", "rev": "kept", "second": "moved", "sec": "moved"})
        # A dry run takes the same lock: it waits and is refused too, and a run released meanwhile lets it through.
        with staffing.room_lock(self.config, "demo", "staff"), patch.object(module, "TEAM_RUN_WAIT", 0.1):
            with self.assertRaises(Error) as caught:
                newer.set_parent("@demo", "hq/root", dry_run=True)
        self.assertEqual(caught.exception.code, "room_busy")
        holder = threading.Thread(target=self.hold_run_lock, args=(0.3,))
        holder.start()
        time.sleep(0.05)
        self.assertTrue(newer.set_parent("@demo", "hq/root", dry_run=True)["changed"])
        holder.join()

    def hold_run_lock(self, seconds):
        with staffing.room_lock(self.config, "demo", "staff"):
            time.sleep(seconds)

    def test_a_dry_run_that_waited_for_a_change_reads_the_registry_after_it(self):
        newer = self.team_under_root()
        self.service.join("hq/third", "codex:third", role="owner")

        def plan(service):
            result = service.set_parent("@demo", "hq/third", dry_run=True)
            return result["previous"], [(m["ref"], m["status"]) for m in result["members"]]
        waited = []

        def dry_run():
            # As the CLI does: a read-only service, opened (and its snapshot taken) before the change commits.
            reader = Service(self.config, self_ref="agy:root", readonly=True)
            try:
                waited.append(plan(reader))
            finally:
                reader.close()
        ordinary, started = Service._team_parent_plan, []

        def while_changing(service, *args, **kwargs):
            planned = ordinary(service, *args, **kwargs)
            if not service.readonly and not started:
                started.append(threading.Thread(target=dry_run))
                started[0].start()
                time.sleep(0.4)  # The dry run has opened its snapshot and waits for the room's run lock.
                self.assertEqual(waited, [])
            return planned
        with patch.object(Service, "_team_parent_plan", while_changing):
            newer.set_parent("@demo", "hq/new")
        started[0].join(timeout=15)
        after = Service(self.config, self_ref="agy:root", readonly=True)
        self.addCleanup(after.close)
        self.assertEqual(waited, [plan(after)])
        self.assertEqual(waited[0][0]["under"], "hq/new")
        self.assertEqual(dict(waited[0][1]), {"demo/lead": "move", "demo/rev": "kept", "demo/sec": "move"})

    def test_a_record_of_an_earlier_holder_of_the_alias_is_left_as_it_is(self):
        newer = self.team_under_root()
        before = staffing.read_team(self.config, "demo")["members"]["w"]
        # The worker leaves; another session takes its alias, with no parent: it follows the team.
        self.service.leave("demo/w")
        self.service.join("demo/w", "codex:replacement-w", role="worker")
        moved = newer.set_parent("@demo", "hq/new")
        self.assertEqual(self.statuses(moved)["w"], "moved")
        self.assertEqual(self.parents()["w"], "hq/new")
        self.assertEqual(staffing.read_team(self.config, "demo")["members"]["w"], before)
        self.assertEqual((before["native"] != "codex:replacement-w", before["parent"]), (True, "demo/lead"))

    def test_parent_at_room_refuses_a_room_replaced_while_it_waited(self):
        self.team_under_root()
        team_file = staffing.team_path(self.config, "demo")
        answers = []

        def change(dry_run):
            # As the CLI does: a service opened (a read-only one for a dry run) before the wait.
            session = Service(self.config, self_ref="codex:new-root", readonly=dry_run)
            try:
                answers.append(session.set_parent("@demo", "hq/new", dry_run=dry_run)["changed"])
            except Error as exc:
                answers.append((exc.code, exc.message))
            finally:
                session.close()

        # Each call signals when it asks for the room's run lock: it has found the room by then.
        reached, ordinary_lock = threading.Semaphore(0), staffing.room_lock

        def signalled(config, room, what, *args, **kwargs):
            if what.startswith("parent"):
                reached.release()
            return ordinary_lock(config, room, what, *args, **kwargs)
        signalling = patch.object(staffing, "room_lock", signalled)
        signalling.start()
        self.addCleanup(signalling.stop)

        def start_waiting():
            started = [threading.Thread(target=change, args=(dry_run,)) for dry_run in (False, True)]
            for thread in started:
                thread.start()
            for _ in started:
                self.assertTrue(reached.acquire(timeout=15))
            return started
        # The room is archived and another room named demo is made and staffed while both wait.
        other = self.root / "another-project"
        other.mkdir()
        old_id, ordinary, waiting = self.service.group_show("demo")["group"]["id"], staffing.plan, []

        def replace_first(*args, **kwargs):
            waiting.extend(start_waiting())
            self.service.group_archive("demo")
            self.service.group_create("demo", [other])
            return ordinary(*args, **kwargs)
        manifest = {**self.lead_and_worker(under="hq/root"), "scope": [str(other)],
                    "members": [{"alias": "replacement", "role": "principal"}]}
        with patch.object(staffing, "plan", replace_first):
            self.assertEqual(self.staff_now(manifest)["counts"], {"created": 1})
        for thread in waiting:
            thread.join(timeout=15)
        self.assertNotEqual(self.service.group_show("demo")["group"]["id"], old_id)
        self.assertEqual([code for code, _ in answers], ["room_replaced", "room_replaced"])
        self.assertIn("Nothing changed", answers[0][1])
        self.assertEqual(self.parents(), {"replacement": "hq/root"})
        self.assertEqual(staffing.read_team(self.config, "demo")["under"], "hq/root")
        # Replaced by a room that is not staffed: no_team, and the earlier room's team file is kept as it was.
        before = team_file.read_bytes()
        answers.clear()
        with staffing.room_lock(self.config, "demo", "staff"):
            waiting = start_waiting()
            self.service.group_archive("demo")
            self.service.group_create("demo", [self.root / "third"])
        for thread in waiting:
            thread.join(timeout=15)
        self.assertEqual([code for code, _ in answers], ["no_team", "no_team"])
        self.assertEqual(team_file.read_bytes(), before)

    def test_parent_at_room_waits_for_the_first_staff_of_a_room(self):
        self.second_root()
        teams = staffing.team_path(self.config, "demo").parent
        ordinary, answers = staffing._remember, []

        def change(wait):
            with patch("session_dns.service.TEAM_RUN_WAIT", wait):
                session = Service(self.config, self_ref="codex:new-root")
                try:
                    answers.append(session.set_parent("@demo", "hq/new")["changed"])
                except Error as exc:
                    answers.append(exc.code)
                finally:
                    session.close()

        def before_the_file(*args, **kwargs):
            # The first staff of the room has made the room and its members and holds the run lock; the team file
            # is not written yet.
            for wait in (0.2, 10):
                worker = threading.Thread(target=change, args=(wait,))
                worker.start()
                if wait < 1:
                    worker.join()
                else:
                    time.sleep(0.3)
                    waiting.append(worker)
            return ordinary(*args, **kwargs)
        waiting = []
        with patch.object(staffing, "_remember", before_the_file):
            self.assertEqual(self.staff_now(self.lead_and_worker(under="hq/root"))["counts"], {"created": 2})
        waiting[0].join(timeout=15)
        # The short wait ran out; the long one went ahead once staff had written the team file.
        self.assertEqual(answers, ["room_busy", True])
        self.assertEqual(staffing.read_team(self.config, "demo")["under"], "hq/new")
        self.assertEqual(self.parents()["lead"], "hq/new")
        # An idle room never staffed: no_team at once, and no file is made.
        self.service.group_create("idle", [self.root / "idle"])
        listed = sorted(path.name for path in teams.iterdir())
        for dry_run in (True, False):
            with self.assertRaises(Error) as caught:
                self.service.set_parent("@idle", "hq/new", dry_run=dry_run)
            self.assertEqual(caught.exception.code, "no_team")
        self.assertEqual(sorted(path.name for path in teams.iterdir()), listed)
        # A run-lock file left by an earlier staff that never wrote the team file: the lock is taken, not made, and
        # with no team file once it is held the answer is no_team, still without new files.
        staffing.room_lock_path(self.config, "idle").touch()
        listed = sorted(path.name for path in teams.iterdir())
        with self.assertRaises(Error) as caught:
            self.service.set_parent("@idle", "hq/new")
        self.assertEqual(caught.exception.code, "no_team")
        self.assertEqual(sorted(path.name for path in teams.iterdir()), listed)

    def test_staff_never_makes_a_second_secretary(self):
        manifest = {**self.lead_and_worker(), "members": [*self.lead_and_worker()["members"],
                                                          {"alias": "sec", "role": "secretary"}]}
        self.staff_now(manifest)
        sec = self.service.resolve("demo/sec")
        leaver = Service(self.config, self_ref=f"codex:{sec['native_id']}")
        self.addCleanup(leaver.close)  # An open registry cannot be deleted on Windows.
        leaver.leave("self")
        newer = Service(self.config, self_ref="codex:newer")
        self.addCleanup(newer.close)
        newer.join("demo/audit", role="secretary", parent="hq/root", cross_group=True)
        spawned = self.bridge.spawn.call_count
        entries = {m["alias"]: m for m in self.staff_now(manifest)["members"]}
        self.assertEqual(entries["sec"]["status"], "skipped")
        self.assertIn("room demo already has the secretary demo/audit", entries["sec"]["reason"])
        self.assertEqual(self.bridge.spawn.call_count, spawned)
        self.assertEqual([m["alias"] for m in self.service.group_show("demo")["members"] if m["role"] == "secretary"],
                         ["audit"])

GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "Test",
           "GIT_AUTHOR_EMAIL": "test@example.invalid", "GIT_COMMITTER_NAME": "Test",
           "GIT_COMMITTER_EMAIL": "test@example.invalid"}


def git(folder, *args):
    return subprocess.run(["git", "-C", str(folder), *args], env={**os.environ, **GIT_ENV}, check=True,
                          capture_output=True, encoding="utf-8").stdout.strip()


class RealWorktreeTests(unittest.TestCase):
    """A team staffed through the real Service in a real git repository."""

    def setUp(self):
        self.root = scratch_dir(self)
        environment = patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": str(self.root)})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("SESSION_DNS_WORKTREE_ROOT", None)
        self.repo = self.root / "shop"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "start")
        self.config = Config(str(self.root / "state" / "registry.sqlite3"), "test", "/missing/view",
                             "/missing/bridge", "/missing/sock")
        self.service = Service(self.config, self_ref="agy:root")
        self.addCleanup(self.service.close)
        self.service.group_create("hq", [self.root / "hq"])
        self.service.join("hq/root", role="owner")
        self.bridge = MagicMock(supports_spawn=True, supports_send=True)
        self.created = {}

        def spawn(directory, **options):
            thread = f"thread-{len(self.created) + 1}"
            self.created[thread] = directory
            return {"status": "created", "threadId": thread}
        self.bridge.spawn.side_effect = spawn
        self.bridge.send.return_value = {"status": "queued", "queue_id": "q", "clientUserMessageId": "m"}
        self.service.adapters["codex"] = self.bridge
        self.service.view = MagicMock()
        self.service.view.info.side_effect = Error("missing", "Transcript unavailable.")

    def test_a_worker_with_worktree_lands_in_its_own_worktree_with_its_charter(self):
        manifest = {"room": "shop", "scope": [str(self.repo)], "lang": "zh",
                    "defaults": {"harness": "codex", "model": "m", "effort": "medium", "cwd": str(self.repo)},
                    "members": [{"alias": "lead", "role": "principal", "task": "Ship the order page."},
                                {"alias": "be", "role": "worker", "worktree": True, "count": 2},
                                {"alias": "sec", "role": "secretary", "charter": "none"}]}
        with patch.object(Service, "_start_supervisor", return_value={"status": "started"}):
            result = staffing.staff(self.service, manifest, jobs=2)
        self.assertEqual(result["counts"], {"created": 4}, result)
        entries = {m["alias"]: m for m in result["members"]}
        place = self.root / "shop.worktrees" / "shop-be-1"
        self.assertEqual(entries["be-1"]["worktree"]["path"], str(place))
        self.assertEqual(entries["be-1"]["worktree"]["branch"], "shop/be-1")
        self.assertEqual(git(place, "rev-parse", "--abbrev-ref", "HEAD"), "shop/be-1")
        self.assertEqual(git(self.root / "shop.worktrees" / "shop-be-2", "rev-parse", "--abbrev-ref", "HEAD"),
                         "shop/be-2")
        # The session runs in the worktree; the lead and the secretary in the repository.
        natives = {alias: entries[alias]["native"].split(":", 1)[1] for alias in entries}
        self.assertEqual(self.created[natives["be-1"]], str(place))
        self.assertEqual(self.created[natives["lead"]], str(self.repo))
        self.assertEqual({alias: entries[alias].get("charter") for alias in entries},
                         {"lead": "principal", "be-1": "worker", "be-2": "worker", "sec": None})
        given = self.service.charter("shop/be-1")
        self.assertEqual((given["charter"], given["source"]), ("worker", "spawn"))
        self.assertEqual(given["text"], charters.builtin("worker", "codex"))
        # The worker's first prompt carries its charter and comes from its lead; the lead's lists its reports.
        sent = {call.args[0]: call.args[1] for call in self.bridge.send.call_args_list}
        self.assertIn(charters.builtin("worker", "codex"), sent[natives["be-1"]])
        # A standby member's first message is a note from its lead that needs no answer.
        self.assertIn("note from shop/lead", sent[natives["be-1"]].split("\n", 1)[0])
        self.assertIn("no answer needed", sent[natives["be-1"]].split("\n", 1)[0])
        self.assertIn(f"- shop/be-1 | codex m | worktree yes | no first task: brief it", sent[natives["lead"]])
        saved = staffing.read_team(self.config, "shop")
        self.assertIs(saved["members"]["be-1"]["worktree"], True)
        self.assertEqual(saved["members"]["be-1"]["spawned"]["worktree"]["path"], str(place))
        self.assertEqual(saved["members"]["be-1"]["spawned"]["charter"], "worker")
        self.assertEqual(saved["members"]["sec"]["charter"], "none")

        # Under the report order (open task, unanswered question, parent), the worker's report reaches its lead.
        worker = Service(self.config, self_ref=f"codex:{natives['be-1']}")
        self.addCleanup(worker.close)
        worker.adapters["codex"] = self.bridge
        report = worker.report("Ready to start.")
        self.assertEqual(report["dispatch"]["target_native_id"], natives["lead"])
        self.assertIsNone(report.get("parent_copy"))

        # Running the manifest again changes nothing, the worktrees and the team file's records included.
        before = staffing.read_team(self.config, "shop")["members"]
        sends = self.bridge.send.call_count
        again = staffing.staff(self.service, manifest)
        self.assertEqual(again["counts"], {"existing": 4})
        self.assertEqual(len(self.created), 4)
        self.assertEqual(self.bridge.send.call_count, sends)
        self.assertEqual(staffing.read_team(self.config, "shop")["members"], before)


class WorktreeRaceTests(unittest.TestCase):
    """Several members of one repository get their worktrees at once (staff runs a level on threads; another
    staff or spawn may run in another process). git is not safe for concurrent `git worktree add` in one
    repository, so worktrees.prepare takes the repository's lock beside the registry."""

    MAKE = """\
import json, sys
sys.path.insert(0, sys.argv[1])
from session_dns import worktrees
from session_dns.models import Error
planned = worktrees.plan(sys.argv[2], "shop", sys.argv[4])
try:
    made = worktrees.prepare(planned, sys.argv[3])
except Error as exc:
    print(json.dumps({"error": exc.message}))
else:
    print(json.dumps({"path": made["path"]}))
"""
    # A git that holds every `git worktree add` for a moment and logs when it ran.
    SLOW_GIT = """\
import json, os, subprocess, sys, time
real = os.environ["SESSION_DNS_TEST_REAL_GIT"]
if sys.argv[3:5] == ["worktree", "add"]:
    start = time.time()
    time.sleep(0.3)
    status = subprocess.call([real, *sys.argv[1:]])
    with open(os.environ["SESSION_DNS_TEST_GIT_LOG"], "a", encoding="utf-8") as log:
        log.write(json.dumps([start, time.time()]) + "\\n")
    sys.exit(status)
os.execv(real, [real, *sys.argv[1:]])
"""

    def setUp(self):
        self.root = scratch_dir(self)
        environment = patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": str(self.root), **GIT_ENV})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("SESSION_DNS_WORKTREE_ROOT", None)
        self.repo = self.root / "shop"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "start")
        self.locks = self.root / "state" / "worktrees"

    def make_all(self, threads, processes, prefix=""):
        """Start `processes` separate processes and `threads` threads making one worktree each, all at once.
        Returns {alias: error or None}."""
        from session_dns import worktrees
        running = {f"{prefix}p{n}": subprocess.Popen(
            [sys.executable, "-c", self.MAKE, str(ROOT / "src"), str(self.repo), str(self.locks), f"{prefix}p{n}"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8") for n in range(processes)}
        start = threading.Barrier(threads)
        results = {}

        def make(alias):
            planned = worktrees.plan(str(self.repo), "shop", alias)
            start.wait()
            try:
                worktrees.prepare(planned, str(self.locks))
            except Error as exc:
                return exc.message
            return None
        aliases = [f"{prefix}t{n}" for n in range(threads)]
        with ThreadPoolExecutor(max_workers=threads) as pool:
            results.update(zip(aliases, pool.map(make, aliases)))
        for alias, process in running.items():
            out, err = process.communicate(timeout=120)
            self.assertEqual(process.returncode, 0, err)
            results[alias] = json.loads(out).get("error")
        return results

    def test_many_worktrees_of_one_repository_at_once_all_succeed(self):
        results = self.make_all(threads=8, processes=4)
        self.assertEqual({alias: error for alias, error in results.items() if error}, {})
        for alias in results:
            place = self.root / "shop.worktrees" / f"shop-{alias}"
            self.assertEqual(git(place, "rev-parse", "--abbrev-ref", "HEAD"), f"shop/{alias}")
        # The lock is beside the registry, one per repository, and nothing of it is in the repository.
        self.assertEqual(len(list(self.locks.glob("repository-*.lock"))), 1)
        self.assertEqual([p for p in (self.repo / ".git").rglob("*") if "repository-" in p.name], [])

    def slow_git(self):
        import shutil
        folder = self.root / "bin"
        folder.mkdir()
        wrapper = folder / "git"
        wrapper.write_text(f"#!{sys.executable}\n{self.SLOW_GIT}", encoding="utf-8")
        wrapper.chmod(0o755)
        log = self.root / "adds.jsonl"
        environment = patch.dict(os.environ, {"PATH": f"{folder}{os.pathsep}{os.environ['PATH']}",
                                              "SESSION_DNS_TEST_REAL_GIT": shutil.which("git"),
                                              "SESSION_DNS_TEST_GIT_LOG": str(log)})
        environment.start()
        self.addCleanup(environment.stop)
        return log

    @staticmethod
    def overlapping(log):
        runs = sorted(json.loads(line) for line in log.read_text(encoding="utf-8").splitlines())
        return [(a, b) for a, b in zip(runs, runs[1:]) if b[0] < a[1]]

    @unittest.skipIf(os.name == "nt", "the slow git stand-in is a script named git on PATH, which Windows does not "
                     "start as git (test_many_worktrees_of_one_repository_at_once_all_succeed runs there)")
    def test_no_two_git_worktree_add_in_one_repository_overlap(self):
        log = self.slow_git()
        results = self.make_all(threads=4, processes=3)
        self.assertEqual({alias: error for alias, error in results.items() if error}, {})
        self.assertEqual(len(log.read_text(encoding="utf-8").splitlines()), 7)
        self.assertEqual(self.overlapping(log), [])
        # Without the repository's lock the same adds overlap: the claim on each path does not cover them.
        from contextlib import nullcontext
        from session_dns import worktrees
        log.unlink()
        with patch.object(worktrees, "_repository_locked", lambda locks, common: nullcontext()):
            self.make_all(threads=4, processes=0, prefix="unlocked-")
        self.assertNotEqual(self.overlapping(log), [])


    @unittest.skipIf(os.name == "nt", "the slow git stand-in is a script named git on PATH, which Windows does not "
                     "start as git (test_many_worktrees_of_one_repository_at_once_all_succeed runs there)")
    def test_two_spellings_of_one_repository_share_its_lock(self):
        from session_dns import worktrees
        other = self.root / "SHOP"
        if not other.exists() or not os.path.samefile(other, self.repo):
            self.skipTest("the file system is case-sensitive")
        log = self.slow_git()
        first, second = worktrees.plan(str(self.repo), "shop", "x"), worktrees.plan(str(other), "shop", "y")
        self.assertNotEqual(first["common"], second["common"])
        start = threading.Barrier(2)

        def make(planned):
            start.wait()
            return worktrees.prepare(planned, str(self.locks))["created"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(make, (first, second))), [True, True])
        self.assertEqual(len(list(self.locks.glob("repository-*.lock"))), 1)
        self.assertEqual(self.overlapping(log), [])

    def test_a_hooks_background_process_does_not_keep_the_repository_locked(self):
        # A post-checkout hook that starts a background job and returns at once: the job outlives git, and must
        # not hold the repository lock, or every later worktree of the repository would wait for it.
        from session_dns import worktrees
        flag, done = self.root / "job-started", self.root / "job-may-end"
        hook = self.repo / ".git" / "hooks" / "post-checkout"
        hook.parent.mkdir(exist_ok=True)
        job = self.root / "job.py"
        job.write_text(f"import os, time\nopen({str(flag)!r}, 'w').close()\nend = time.time() + 20\n"
                       f"while not os.path.exists({str(done)!r}) and time.time() < end:\n    time.sleep(0.02)\n",
                       encoding="utf-8")
        hook.write_text(f"#!/bin/sh\n'{sys.executable}' '{job}' </dev/null >/dev/null 2>&1 &\nexit 0\n",
                        encoding="utf-8")
        hook.chmod(0o755)
        self.addCleanup(done.touch)
        self.assertTrue(worktrees.prepare(worktrees.plan(str(self.repo), "shop", "first"), str(self.locks))["created"])
        deadline = time.monotonic() + 10
        while not flag.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(flag.exists())
        hook.unlink()
        # The job is still running; the next worktree of the repository is made at once.
        with patch.object(worktrees, "LOCK_WAIT", 0.3):
            made = worktrees.prepare(worktrees.plan(str(self.repo), "shop", "second"), str(self.locks))
        self.assertTrue(made["created"])
        self.assertFalse(done.exists())


class CliTests(unittest.TestCase):
    FAKE_BRIDGE = '''\
import json, os, sys, uuid
from pathlib import Path
action = sys.argv[1]
if action == "new":
    receipt = {"status": "created", "threadId": str(uuid.uuid4())}
elif action == "send":
    sys.stdin.read()
    receipt = {"status": "queued", "threadId": sys.argv[2], "queue_id": "q", "clientUserMessageId": "m"}
else:
    raise AssertionError(action)
with (Path(os.environ["SESSION_DNS_TEST_ROOT"]) / "bridge.jsonl").open("a", encoding="utf-8") as log:
    print(json.dumps(sys.argv[1:]), file=log)
print(json.dumps(receipt))
'''

    def setUp(self):
        self.root = scratch_dir(self)
        self.project = self.root / "project"
        self.project.mkdir()
        bridge = self.root / "fake-bridge"
        bridge.write_text(f"#!{sys.executable}\n{self.FAKE_BRIDGE}", encoding="utf-8")
        bridge.chmod(0o700)
        self.env = {key: value for key, value in os.environ.items()
                    if key not in ("CODEX_THREAD_ID", "DSH_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID",
                                   "CLAUDE_CODE_SESSION_ID", "HERDR_PANE_ID", "HERDR_SESSION", "SESSION_DNS_SSH")}
        self.env.update({
            "HOME": str(self.root), "USERPROFILE": str(self.root), "GIT_CEILING_DIRECTORIES": str(self.root),
            "CODEX_HOME": str(self.root / "codex-home"), "SESSION_DNS_HOST": "fixture-host",
            "SESSION_DNS_DB": str(self.root / "state" / "registry.sqlite3"),
            "SESSION_DNS_CODEX_SOCKET": str(self.root / "absent.sock"),
            "SESSION_DNS_CODEX_BRIDGE": str(bridge), "SESSION_DNS_SESSION_VIEW": str(self.root / "absent-view"),
            "SESSION_DNS_CLAUDE": str(self.root / "absent-claude"), "SESSION_DNS_AGY": str(self.root / "absent"),
            "SESSION_DNS_HOSTS": "", "SESSION_DNS_MARK_READ": "0", "SESSION_DNS_TEST_ROOT": str(self.root),
            "PYTHONDONTWRITEBYTECODE": "1",
        })
        self.manifest = self.root / "team.json"
        self.manifest.write_text(json.dumps({
            "room": "demo", "scope": ["project"], "defaults": {"harness": "codex", "model": "m", "effort": "e"},
            "members": [{"alias": "lead", "role": "principal"}, {"alias": "w", "role": "worker", "count": 2}],
        }), encoding="utf-8")

    def cli(self, *args, stdin=None, expected=0):
        result = subprocess.run([sys.executable, str(ROOT / "bin/session-dns"), *map(str, args)], cwd=self.root,
                                env=self.env, input=stdin, encoding="utf-8", capture_output=True, timeout=60,
                                check=False)
        self.assertEqual(result.returncode, expected, (args, result.stdout, result.stderr))
        return result

    def test_template_dry_run_and_run(self):
        template = json.loads(self.cli("staff", "--template").stdout)
        self.assertEqual(template["room"], "demo")
        plan = json.loads(self.cli("staff", self.manifest, "--dry-run", "--json").stdout)
        self.assertEqual(plan["levels"], [["lead"], ["w-1", "w-2"]])
        self.assertFalse((self.root / "state").exists())
        text = self.cli("staff", "-", "--jobs", "2", stdin=self.manifest.read_text(encoding="utf-8")).stdout
        self.assertIn("room demo: created", text)
        self.assertIn("  w-2 (worker, codex m e) | under demo/lead | created | codex:", text)
        self.assertIn(f"team file: {self.root / 'state' / 'teams' / 'demo.json'}", text)
        tree = json.loads(self.cli("tree", "@demo", "--json").stdout)
        self.assertIn("w-1", json.dumps(tree))
        rerun = json.loads(self.cli("staff", self.manifest, "--json").stdout)
        self.assertEqual(rerun["counts"], {"existing": 3})
        sent = [json.loads(line) for line in (self.root / "bridge.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([call[0] for call in sent].count("new"), 3)

    def test_parent_at_room_in_text_and_json(self):
        self.cli("staff", self.manifest)
        self.cli("group", "create", "hq", "--scope", self.root)
        self.cli("join", "hq/root", "codex:root-session", "--role", "owner")
        self.cli("join", "hq/other", "codex:other-session", "--role", "owner")
        team = self.root / "state" / "teams" / "demo.json"
        # Staffed by a caller without an identity: the lead has no parent. One worker is put under hq/other by hand.
        self.cli("parent", "demo/w-1", "hq/other", "--cross-group")
        plan = self.cli("parent", "@demo", "hq/root", "--dry-run").stdout
        kept = ("demo/w-1: kept under hq/other (codex:other-session); to move it: session-dns parent demo/w-1 hq/root "
                "--cross-group, or with the team: session-dns parent @demo hq/root --from hq/other")
        self.assertEqual(plan.splitlines(), [
            "Plan for room demo (dry run: nothing changed)",
            "demo/lead: would move from nobody to hq/root",
            kept,
            f"team file {team}: would set none -> hq/root (codex:root-session)"])
        done = self.cli("parent", "@demo", "hq/root").stdout
        self.assertEqual(done.splitlines(), [
            "demo/lead: moved from nobody to hq/root",
            kept,
            f"team file {team}: under none -> hq/root (codex:root-session)"])
        again = json.loads(self.cli("parent", "@demo", "hq/root", "--json").stdout)
        self.assertEqual(([m["status"] for m in again["members"]], again["team_file"], again["changed"]),
                         (["kept"], {"path": str(team), "status": "unchanged"}, False))
        self.assertEqual(self.cli("parent", "@demo", "hq/root").stdout.splitlines()[-1],
                         f"team file {team}: under hq/root (codex:root-session), unchanged; nothing to change")
        # --from takes the kept worker along.
        taken = self.cli("parent", "@demo", "hq/root", "--from", "hq/other").stdout
        self.assertEqual(taken.splitlines(), [
            "demo/w-1: moved from hq/other (codex:other-session) to hq/root",
            f"team file {team}: under hq/root (codex:root-session), unchanged; its members' parents updated"])
        tree = json.loads(self.cli("tree", "@demo", "--json").stdout)
        self.assertIn("hq/root", json.dumps(tree))
        cleared = json.loads(self.cli("parent", "@demo", "--none", "--json").stdout)
        self.assertEqual([(m["ref"], m["status"], m["from"], m["from_native"], m["to"]) for m in cleared["members"]],
                         [("demo/lead", "moved", "hq/root", "codex:root-session", None),
                          ("demo/w-1", "moved", "hq/root", "codex:root-session", None)])
        self.cli("parent", "demo/w-1", "demo/lead", "--dry-run", expected=2)
        self.cli("parent", "demo/w-1", "demo/lead", "--from", "hq/root", expected=2)
        self.cli("group", "create", "plain", "--scope", self.project)
        error = json.loads(self.cli("parent", "@plain", "hq/root", "--json", expected=1).stdout)["error"]
        self.assertEqual(error["code"], "no_team")
        # A team file with a field of the wrong type is an error in text and JSON, never a traceback.
        good = team.read_text(encoding="utf-8")
        team.write_text(json.dumps({**json.loads(good), "under": {"bad": 1}}), encoding="utf-8")
        error = json.loads(self.cli("parent", "@demo", "hq/root", "--dry-run", "--json", expected=1).stdout)["error"]
        self.assertEqual(error["code"], "no_team")
        shown = self.cli("parent", "@demo", "hq/root", expected=1)
        self.assertIn("session-dns: no_team:", shown.stderr)
        self.assertNotIn("Traceback", shown.stderr)
        team.write_text(good, encoding="utf-8")
        usage = " ".join(self.cli("parent", "--help").stdout.split())
        for text in ("REF|@ROOM", "@ROOM only: the upper level being replaced", "@ROOM only: print what would change"):
            self.assertIn(text, usage)

    def test_spawn_help_says_the_idempotency_key_is_for_another_machine(self):
        text = " ".join(self.cli("spawn", "--help").stdout.split())
        self.assertIn("on this machine it is refused, use --if-absent", text)

    def test_usage_and_manifest_errors(self):
        self.cli("staff", expected=2)
        self.cli("staff", self.manifest, "--template", expected=2)
        self.cli("staff", self.manifest, "--jobs", "0", expected=2)
        broken = self.root / "broken.json"
        broken.write_text(json.dumps({"room": "demo", "members": [{"alias": "x"}]}), encoding="utf-8")
        error = json.loads(self.cli("staff", broken, "--json", expected=1).stdout)["error"]
        self.assertEqual(error["code"], "invalid_manifest")
        self.assertIn({"member": "members[0] (x)", "field": "harness",
                       "message": "required (on the member or in defaults): one of codex, claude, agy, dsh"},
                      error["details"]["problems"])
        self.assertIn("staff", self.cli("--help").stdout)


if __name__ == "__main__":
    unittest.main()
