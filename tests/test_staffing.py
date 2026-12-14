import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from session_dns import charter as charters, digest, staffing
from session_dns.config import Config
from session_dns.models import Error
from session_dns.service import Service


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

    def add_room(self, name, scopes=("/home/user/project",)):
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
        self.assertIn("do not cover /home/user/project", planned["warnings"][0])
        self.assertEqual(staffing.plan(self.service, team(scope=None), base_dir=str(self.root))["warnings"], [])

    def test_relative_paths_start_at_the_manifest(self):
        (self.root / "tasks").mkdir()
        (self.root / "tasks" / "lead.md").write_text("Lead the room.\n", encoding="utf-8")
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
            "contract": "/home/user/project/.team/CONTRACT.md", "board": "/home/user/project/.team/BOARD.md",
            "decisions": "/home/user/project/.team/DECISIONS.md", "handoffs": "/home/user/project/.team/handoffs/",
            "reports": "/home/user/project/.team/reports"})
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
        self.assertEqual(self.service.created, [("demo", ["/home/user/project"], "")])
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
            "- Contract: /home/user/project/.team/CONTRACT.md (write it there before work starts)",
            "- Board: /home/user/project/.team/BOARD.md",
            "- Decision log: /home/user/project/.team/DECISIONS.md",
            "- Handoffs: /home/user/project/.team/handoffs/ (workers write their handoff files here)",
            "- Audit reports: /home/user/project/.team/reports (the secretary's; the team does not write there)",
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
            self.assertIn("Another staff or audit run for room demo is in progress", caught.exception.message)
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
        self.assertIn("room: differs (under: team none, manifest hq/root; lang: team zh, manifest en)",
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

    def test_staff_never_makes_a_second_secretary(self):
        manifest = {**self.lead_and_worker(), "members": [*self.lead_and_worker()["members"],
                                                          {"alias": "sec", "role": "secretary"}]}
        self.staff_now(manifest)
        sec = self.service.resolve("demo/sec")
        Service(self.config, self_ref=f"codex:{sec['native_id']}").leave("self")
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
            "HOME": str(self.root), "GIT_CEILING_DIRECTORIES": str(self.root),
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
