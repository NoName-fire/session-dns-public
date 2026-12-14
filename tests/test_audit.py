import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from session_dns import audit, charter as charters, digest, staffing
from session_dns.config import Config
from session_dns.models import Error
from session_dns.service import Service


class AuditTests(unittest.TestCase):
    def setUp(self):
        parent = Path(os.environ.get("TMPDIR") or ROOT / "tmp")
        parent.mkdir(exist_ok=True)
        scratch = tempfile.TemporaryDirectory(prefix="audit-", dir=parent)
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.project = self.root / "shop"
        (self.project / ".team").mkdir(parents=True)
        self.contract = self.project / ".team" / "CONTRACT.md"
        self.contract.write_text("AC-1 `python3 -m unittest` passes\n", encoding="utf-8")
        self.reports = self.project / ".team" / "reports"
        self.config = Config(str(self.root / "state" / "registry.sqlite3"), "test", "/missing/view",
                             "/missing/bridge", "/missing/sock")
        self.service = self.open("agy:root")
        self.service.group_create("hq", [self.root / "hq"])
        self.service.join("hq/root", role="owner")
        self.threads = 0
        self.on_send = None

        def spawn(directory, **options):
            self.threads += 1
            return {"status": "created", "threadId": f"thread-{self.threads}"}

        def send(target, text, **options):
            if self.on_send:
                self.on_send(target, text)
            return {"status": "queued", "queue_id": "q", "clientUserMessageId": "m"}
        self.bridge.probe.return_value = {"state": "live:idle"}
        self.bridge.spawn.side_effect = spawn
        self.bridge.send.side_effect = send
        manifest = {"room": "shop", "scope": [str(self.project)], "under": "hq/root", "lang": "zh",
                    "contract": str(self.contract), "reports": str(self.reports),
                    "defaults": {"harness": "codex", "model": "m", "effort": "medium"},
                    "members": [{"alias": "lead", "role": "principal"},
                                {"alias": "be", "role": "worker"},
                                {"alias": "sec", "role": "secretary", "model": "cheap"}]}
        staffing.staff(self.service, manifest)

    def open(self, caller):
        service = Service(self.config, self_ref=caller)
        self.addCleanup(service.close)
        if not hasattr(self, "bridge"):
            self.bridge = MagicMock(supports_spawn=True, supports_send=True)
        service.adapters["codex"] = self.bridge
        service.view = MagicMock()
        service.view.info.side_effect = Error("missing", "Transcript unavailable.")
        return service

    def run_audit(self, **options):
        with patch.object(Service, "_start_supervisor", return_value={"status": "started"}), \
                patch.object(Service, "_mark_after"):
            return audit.audit(self.service, "shop", **options)

    def test_dry_run_names_the_task_and_the_spawn_and_writes_nothing(self):
        now = datetime(2026, 12, 14, 18, 0, tzinfo=timezone.utc)
        result = self.run_audit(dry_run=True, now=now)
        folder = self.reports / "20261214T180000Z"
        self.assertFalse(self.reports.exists())
        self.assertEqual(result["task"], "\n".join([
            f"Evidence pack: {folder / 'digest.md'} (one screen) and {folder / 'digest.json'} (everything).",
            f"Contract: {self.contract}",
            "Previous report: none; this is the first audit.",
            f"Write your report to: {folder / 'report.md'}",
            "Language of the report: zh"]))
        self.assertEqual(result["spawn"], {"ref": "shop/sec", "harness": "codex", "model": "cheap",
                                           "effort": "medium", "role": "secretary", "cross_group": True,
                                           "parent": "hq/root", "replace": True})
        text = audit.render(result)
        self.assertIn("would spawn: shop/sec --harness codex --model cheap --effort medium --role secretary "
                      "--parent hq/root --replace", text)
        self.assertIn("  Language of the report: zh", text)

    def test_each_audit_is_a_fresh_secretary_with_the_previous_report(self):
        first = self.run_audit(now=datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc))
        folder = Path(first["folder"])
        self.assertTrue((folder / "digest.json").is_file())
        self.assertIn("digest @shop", (folder / "digest.md").read_text(encoding="utf-8"))
        pack = json.loads((folder / "digest.json").read_text(encoding="utf-8"))
        self.assertEqual(pack["team"]["contract"], {"path": str(self.contract), "exists": True})
        secretary = self.service.resolve("shop/sec")
        self.assertEqual(f"codex:{secretary['native_id']}", first["native"])
        self.assertEqual(secretary["spawned_by"], self.service.resolve("hq/root")["id"])
        # The task is the five lines, after the secretary charter.
        sent = self.bridge.send.call_args.args[1]
        self.assertIn(charters.builtin("secretary"), sent)
        self.assertTrue(sent.rstrip().endswith("Language of the report: zh"))
        self.assertIn("Previous report: none", sent)
        (folder / "report.md").write_text("# Shop audit\n1. Verdict: on track, 1 of 1 verified.\n", "utf-8")

        second = self.run_audit(now=datetime(2026, 12, 14, 18, 0, tzinfo=timezone.utc))
        self.assertEqual(second["previous_report"], str(folder / "report.md"))
        self.assertIn(f"Previous report: {folder / 'report.md'}", self.bridge.send.call_args.args[1])
        again = self.service.resolve("shop/sec")
        self.assertNotEqual(again["native_id"], secretary["native_id"])
        self.assertEqual(f"codex:{again['native_id']}", second["native"])
        self.assertEqual([m["alias"] for m in self.service.group_show("shop")["members"]].count("sec"), 1)
        # The new session finds the copy of its own charter, kept for that session.
        given = self.service.charter("shop/sec")
        self.assertEqual((given["charter"], given["source"]), ("secretary", "spawn"))
        self.assertEqual(given["text"], charters.builtin("secretary"))
        self.assertTrue(charters._path(self.config.db, f"codex:{again['native_id']}").is_file())

    def test_the_previous_report_is_one_of_this_rooms_own_audits(self):
        first = self.run_audit(now=datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc))
        ours = Path(first["folder"]) / "report.md"
        ours.write_text("## Verdict: on track\n", encoding="utf-8")
        # Newer folders that are not this room's rounds: no pack, and a pack that names another room.
        stray = self.reports / "20991231T000000Z"
        stray.mkdir()
        (stray / "report.md").write_text("## Verdict: not ours\n", encoding="utf-8")
        other = self.reports / "20991231T000001Z"
        other.mkdir()
        pack = json.loads((Path(first["folder"]) / "digest.json").read_text(encoding="utf-8"))
        (other / "digest.json").write_text(json.dumps({**pack, "target": "@elsewhere"}), encoding="utf-8")
        (other / "report.md").write_text("## Verdict: not ours either\n", encoding="utf-8")
        second = self.run_audit(dry_run=True, now=datetime(2026, 12, 14, 18, 0, tzinfo=timezone.utc))
        self.assertEqual(second["previous_report"], str(ours))

    def test_folders_that_are_not_audits_are_ignored_not_fatal(self):
        first = self.run_audit(now=datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc))
        ours = Path(first["folder"]) / "report.md"
        ours.write_text("## Verdict: on track\n", encoding="utf-8")
        # isdigit() is true for "²" and int() refuses it.
        for name in ("archive-\u00b2", "20261214T100000Z-\u00b2", "20261214T100000Z-\u0663"):
            (self.reports / name).mkdir()
        self.assertEqual(staffing.latest_report(self.reports), str(ours))
        planned = self.run_audit(dry_run=True, now=datetime(2026, 12, 14, 18, 0, tzinfo=timezone.utc))
        self.assertEqual(planned["previous_report"], str(ours))
        team = self.service.digest("@shop", git=False, live=False)["team"]
        self.assertEqual((team["previous_report"], [a["at"] for a in team["audits"]]),
                         (str(ours), [Path(first["folder"]).name]))

    def test_wait_gives_a_verdict_only_when_the_secretary_finished(self):
        def secretary_writes(target, text):
            path = next(line.split(": ", 1)[1] for line in text.splitlines()
                        if line.startswith("Write your report to: "))
            Path(path).write_text("# Report\n\n## 1. 一句话结论\n进度正常，已验证 1/1。\n", encoding="utf-8")
        self.on_send = secretary_writes
        # The real wait: the probe says the secretary is idle, so it finished.
        result = self.run_audit(wait=True, timeout=5, interval=0.05)
        self.assertEqual(result["wait"]["members"][0]["native_id"], result["native"].split(":", 1)[1])
        self.assertTrue(result["report_exists"])
        self.assertEqual(result["verdict"], "进度正常，已验证 1/1。")
        self.assertNotIn("errors", result)
        self.assertIn(f"verdict: 进度正常，已验证 1/1。 | {result['report']}", audit.render(result))
        # Stopped on an approval with a draft written: no verdict.
        self.bridge.probe.return_value = {"state": "live:blocked"}
        result = self.run_audit(wait=True, timeout=5, interval=0.05)
        self.assertNotIn("verdict", result)
        self.assertTrue(result["errors"][0].startswith("secretary_blocked:"))
        # Still running at the deadline.
        self.bridge.probe.return_value = {"state": "live:running"}
        result = self.run_audit(wait=True, timeout=0.3, interval=0.05)
        self.assertNotIn("verdict", result)
        self.assertTrue(result["errors"][0].startswith("secretary_timeout: the secretary was still working"))
        self.assertIn("a draft is at", result["errors"][0])
        # Finished without a report.
        self.bridge.probe.return_value = {"state": "live:idle"}
        self.on_send = None
        result = self.run_audit(wait=True, timeout=5, interval=0.05)
        self.assertFalse(result["report_exists"])
        self.assertEqual(result["errors"], [f"report_missing: the secretary ended without writing {result['report']}"])

    def test_wait_reads_the_report_inside_the_team_only(self):
        outside = self.root / "outside.md"
        outside.write_text("## Verdict: from outside the team\n", encoding="utf-8")
        inside = self.project / "notes" / "audit.md"
        inside.parent.mkdir()
        inside.write_text("## Verdict: inside the room's scope\r\n", encoding="utf-8")
        target = {}

        def secretary_links(to, text):
            path = next(line.split(": ", 1)[1] for line in text.splitlines()
                        if line.startswith("Write your report to: "))
            Path(path).symlink_to(target["file"])
        self.on_send = secretary_links
        # A report that resolves outside the room's scopes and reports folder is missing, and is not read.
        target["file"] = outside
        result = self.run_audit(wait=True, timeout=5, interval=0.05)
        self.assertEqual((result["report_exists"], result["refused"]), (False, "outside_team"))
        self.assertNotIn("verdict", result)
        self.assertTrue(result["errors"][0].startswith("report_missing: "), result["errors"])
        self.assertIn("outside_team", result["errors"][0])
        # One inside the room's scope is read, as digest --file reads it.
        target["file"] = inside
        result = self.run_audit(wait=True, timeout=5, interval=0.05)
        self.assertEqual((result["report_exists"], result["verdict"]), (True, "inside the room's scope"))
        self.assertNotIn("refused", result)

    def test_wait_takes_the_verdict_from_the_whole_report(self):
        written = {}

        def secretary_writes(to, text):
            path = next(line.split(": ", 1)[1] for line in text.splitlines()
                        if line.startswith("Write your report to: "))
            with open(path, "w", encoding="utf-8", newline="") as file:  # write_text has no newline before 3.10
                file.write(written["text"])
        self.on_send = secretary_writes
        # A verdict line across the 40,000 characters digest --file prints, and one after them.
        for offset in (39984, 40010):
            written["text"] = "x" * (offset - 1) + "\n## Verdict: pass only after fixes\nDetails.\n"
            result = self.run_audit(wait=True, timeout=5, interval=0.05)
            self.assertEqual(result["verdict"], "pass only after fixes", offset)
        # A file too large to be a report is not read at all, and says so.
        written["text"] = "## Verdict: pass\n" + "x" * 200
        with patch.object(digest, "WHOLE_BYTES", 100):
            result = self.run_audit(wait=True, timeout=5, interval=0.05)
        self.assertEqual((result["report_exists"], result["refused"]), (True, "too_large"))
        self.assertNotIn("verdict", result)
        self.assertTrue(result["errors"][0].startswith("report_unreadable: "), result["errors"])

    def test_digest_and_audit_pick_the_same_previous_report(self):
        first = self.run_audit(now=datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc))
        # The round's report is a link to a file inside the room's scope but outside the reports folder.
        kept = self.project / "notes" / "first-audit.md"
        kept.parent.mkdir()
        kept.write_text("## Verdict: on track\n", encoding="utf-8")
        report = Path(first["folder"]) / "report.md"
        report.symlink_to(kept)
        planned = self.run_audit(dry_run=True, now=datetime(2026, 12, 14, 18, 0, tzinfo=timezone.utc))
        team = self.service.digest("@shop", git=False, live=False)["team"]
        self.assertEqual((planned["previous_report"], team["previous_report"]), (str(report), str(report)))
        self.assertEqual(self.service.digest("@shop", file="report")["text"], "## Verdict: on track\n")

    def test_wait_follows_this_runs_session_not_the_alias(self):
        later = {}

        def rebind(*args, **kwargs):
            # Another audit takes the alias while this one waits.
            if not later:
                later["sec"] = self.service.resolve("shop/sec")["native_id"]
            return {"timed_out": False, "members": [{"native_id": args[1][0].split(":", 1)[1], "state": "live:idle",
                                                     "observed": True}]}
        with patch.object(Service, "wait", autospec=True, side_effect=rebind) as waited:
            result = self.run_audit(wait=True)
        self.assertEqual(waited.call_args.args[1], [result["native"]])

    def test_what_an_audit_needs(self):
        error = self.assertRaises
        with error(Error) as caught:
            self.run_audit(to="shop/lead", dry_run=True)
        self.assertEqual(caught.exception.code, "invalid_parent")
        self.contract.unlink()
        with error(Error) as caught:
            self.run_audit(dry_run=True)
        self.assertEqual(caught.exception.code, "contract_missing")
        self.assertIn(f"No contract at {self.contract} (from the team file", caught.exception.message)
        self.assertIn("give --contract FILE", caught.exception.message)
        other = self.root / "C.md"
        other.write_text("AC-1\n", encoding="utf-8")
        self.assertEqual(self.run_audit(dry_run=True, contract=str(other))["contract"], str(other))
        # A room without a team file: the files default to .team/ under its first scope.
        self.service.group_create("bare", [self.root / "bare"])
        with error(Error) as caught:
            audit.audit(self.service, "bare", dry_run=True)
        self.assertEqual(caught.exception.code, "contract_missing")
        self.assertIn(f"No contract at {self.root / 'bare' / '.team' / 'CONTRACT.md'} (from the default place",
                      caught.exception.message)
        with error(Error) as caught:
            audit.audit(self.service, "bare", dry_run=True, contract=str(other))
        self.assertEqual(caught.exception.code, "invalid_argument")
        result = audit.audit(self.service, "@bare", dry_run=True, contract=str(other),
                             harness="agy", model="gemini-4-hydrogen-medium", effort="medium")
        # No under and no secretary record: the caller is the parent, said out loud, as it is outside the team.
        self.assertEqual(result["spawn"], {"ref": "bare/secretary", "harness": "agy",
                                           "model": "gemini-4-hydrogen-medium", "effort": "medium",
                                           "role": "secretary", "cross_group": True, "parent": "hq/root"})
        self.assertEqual((result["lang"], result["reports"]), ("English", str(self.root / "bare" / ".team" / "reports")))
        with error(Error) as caught:
            audit.audit(self.service, "nowhere", dry_run=True)
        self.assertEqual(caught.exception.code, "group_not_found")

    def test_the_secretary_never_reports_inside_the_team(self):
        other = self.root / "C.md"
        other.write_text("AC-1\n", encoding="utf-8")
        needs = dict(dry_run=True, contract=str(other), harness="agy", model="m", effort="e")
        # A member in another room that works under the team is part of it.
        self.service.group_create("side", [self.root / "side"])
        lead = self.service.resolve("shop/lead")
        self.open("codex:helper").join("side/helper", parent="shop/lead", cross_group=True)
        self.assertEqual(self.service.resolve("side/helper")["spawned_by"], lead["id"])
        with self.assertRaises(Error) as caught:
            self.run_audit(to="side/helper", dry_run=True)
        self.assertEqual(caught.exception.code, "invalid_parent")
        self.assertIn("side/helper is part of the team of room shop", caught.exception.message)
        # Run by a member of the team, with nobody named: refused, never the caller.
        self.service.group_create("bare", [self.root / "bare"])
        inside = self.open("codex:inside")
        inside.join("bare/lead")
        with self.assertRaises(Error) as caught:
            audit.audit(inside, "bare", **needs)
        self.assertEqual(caught.exception.code, "invalid_parent")
        self.assertIn("you are bare/lead, part of it", caught.exception.message)
        self.assertEqual(audit.audit(inside, "bare", to="hq/root", **needs)["spawn"]["parent"], "hq/root")

    def test_only_the_secretary_is_replaced(self):
        other = self.root / "C.md"
        other.write_text("AC-1\n", encoding="utf-8")
        self.service.group_create("bare", [self.root / "bare"])
        self.open("codex:busy").join("bare/secretary", role="worker")
        with self.assertRaises(Error) as caught:
            audit.audit(self.service, "bare", dry_run=True, contract=str(other), harness="agy", model="m", effort="e")
        self.assertEqual(caught.exception.code, "secretary_conflict")
        self.assertIn("bare/secretary is a worker, not the secretary", caught.exception.message)

    def test_one_audit_per_room_and_each_gets_its_own_folder(self):
        with staffing.room_lock(self.config, "shop", "staff"):
            with self.assertRaises(Error) as caught:
                self.run_audit()
            self.assertEqual(caught.exception.code, "room_busy")
        now = datetime(2026, 12, 14, 18, 0, tzinfo=timezone.utc)
        folders = [Path(self.run_audit(now=now)["folder"]).name for _ in range(11)]
        self.assertEqual(folders, ["20261214T180000Z"] + [f"20261214T180000Z-{n}" for n in range(2, 12)])
        for name in folders:
            (self.reports / name / "report.md").write_text("x\n", encoding="utf-8")
        self.assertEqual(staffing.latest_report(self.reports),
                         str(self.reports / "20261214T180000Z-11" / "report.md"))

    def bare_room(self):
        other = self.root / "C.md"
        other.write_text("AC-1\n", encoding="utf-8")
        self.service.group_create("bare", [self.root / "bare"])
        return dict(contract=str(other), harness="codex", model="m", effort="e")

    def audit_room(self, service, room, **options):
        with patch.object(Service, "_start_supervisor", return_value={"status": "started"}), \
                patch.object(Service, "_mark_after"):
            return audit.audit(service, room, **options)

    def test_the_rooms_one_secretary_is_audited_under_its_own_alias(self):
        needs = self.bare_room()
        self.open("codex:by-hand").join("bare/sec", role="secretary")
        result = self.audit_room(self.service, "bare", **needs)
        self.assertEqual(result["spawn"]["ref"], "bare/sec")
        members = [m["alias"] for m in self.service.group_show("bare")["members"]]
        self.assertEqual(members, ["sec"])
        self.open("codex:second").join("bare/other", role="secretary")
        with self.assertRaises(Error) as caught:
            self.audit_room(self.service, "bare", dry_run=True, **needs)
        self.assertEqual(caught.exception.code, "secretary_conflict")
        self.assertIn("2 active secretaries (other, sec)", caught.exception.message)

    def test_the_parent_is_to_then_under_then_the_caller_and_never_inherited(self):
        team = staffing.read_team(self.config, "shop")
        # A recorded under that left is skipped: the caller follows, and the result says so.
        caller = self.open("agy:other")
        caller.join("hq/other", role="owner")
        self.service.leave("hq/root")
        result = audit.audit(caller, "shop", dry_run=True)
        self.assertEqual(result["spawn"]["parent"], "hq/other")
        self.assertIn("The team file's under (hq/root) is no longer a member; it was skipped. session-dns parent "
                      "@shop PARENT puts the team under another member.", result["warnings"])
        self.assertEqual(team["under"], "hq/root")
        # The command the warning names moves the team: the next audit's secretary is under the new root.
        moved = caller.set_parent("@shop", "hq/other")
        self.assertEqual((moved["under"], moved["previous"]["under"]), ("hq/other", "hq/root"))
        result = audit.audit(caller, "shop", dry_run=True)
        self.assertEqual(result["spawn"]["parent"], "hq/other")
        self.assertFalse(any("no longer a member" in warning for warning in result["warnings"]))
        self.assertEqual(staffing.read_team(self.config, "shop")["under"], "hq/other")
        # No identity and nobody named: no parent at all, never the old secretary's.
        needs = self.bare_room()
        self.open("codex:old-sec").join("bare/secretary", role="secretary", parent="hq/other", cross_group=True)
        nobody = self.open(None)
        anonymous = {k: v for k, v in os.environ.items() if k not in (
            "CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID", "DSH_SESSION_ID")}
        with patch.dict(os.environ, anonymous, clear=True):
            result = self.audit_room(nobody, "bare", **needs)
        self.assertNotIn("parent", result["spawn"])
        self.assertTrue(result["spawn"]["no_parent"])
        self.assertIn("The secretary has no parent: its reports go to nobody", " ".join(result["warnings"]))
        fresh = self.service.resolve("bare/secretary")
        self.assertNotEqual(fresh["native_id"], "old-sec")
        self.assertIsNone(fresh["spawned_by"])

    def test_parent_at_room_waits_for_an_audit_that_planned_the_old_upper_level(self):
        from session_dns import service as module
        other = self.open("codex:new-root")
        other.join("hq/new", role="owner")
        build, refused = digest.build, []

        def during_the_pack(*args, **kwargs):
            # The audit planned its secretary under hq/root and has not spawned it yet.
            with self.assertRaises(Error) as caught:
                other.set_parent("@shop", "hq/new")
            refused.append(caught.exception.code)
            return build(*args, **kwargs)
        with patch.object(module, "TEAM_RUN_WAIT", 0.2), patch.object(digest, "build", side_effect=during_the_pack):
            result = self.run_audit()
        self.assertEqual((refused, result["parent"]), (["room_busy"], "hq/root"))
        self.assertEqual(staffing.read_team(self.config, "shop")["under"], "hq/root")
        # Once the audit is done, the new secretary moves with the rest of the top level: none stays behind.
        moved = other.set_parent("@shop", "hq/new")
        self.assertEqual({m["ref"]: m["status"] for m in moved["members"]}, {"shop/lead": "moved", "shop/sec": "moved"})
        root = self.service.resolve("hq/new")["id"]
        self.assertEqual({a: self.service.resolve(f"shop/{a}")["spawned_by"] for a in ("lead", "sec")},
                         {"lead": root, "sec": root})

    def test_a_short_under_in_an_older_team_file_is_read_in_the_teams_room(self):
        path = staffing.team_path(self.config, "shop")
        team = json.loads(path.read_text(encoding="utf-8"))
        team.pop("under_native", None)
        # Written before under was kept as a full reference; the caller's room has a member of that name.
        path.write_text(json.dumps({**team, "under": "root"}), encoding="utf-8")
        result = self.run_audit(dry_run=True)
        self.assertIn("The team file's under (shop/root) is no longer a member; it was skipped. session-dns parent "
                      "@shop PARENT puts the team under another member.", result["warnings"])

    def test_with_no_parent_the_caller_with_an_identity_gets_the_first_report(self):
        needs = self.bare_room()
        result = self.audit_room(self.open("codex:unregistered"), "bare", dry_run=True, **needs)
        self.assertTrue(result["spawn"]["no_parent"])
        self.assertIn("The secretary has no parent: its report on this audit goes to you (codex:unregistered), who "
                      "sent its task", " ".join(result["warnings"]))
        self.assertNotIn("its reports go to nobody (they are recorded). Give", " ".join(result["warnings"]))

    def test_a_parent_that_joins_the_team_while_the_pack_is_written_stops_the_audit(self):
        outside = self.open("agy:outside")
        outside.join("hq/outside", role="owner")
        build = audit.digest.build

        def joins(service, target, **options):
            # Meanwhile hq/outside is placed below the lead: it is part of the team now.
            outside.set_parent("self", "shop/lead", cross_group=True)
            return build(service, target, **options)
        before = self.service.resolve("shop/sec")
        with patch.object(audit.digest, "build", side_effect=joins):
            with self.assertRaises(Error) as caught:
                self.run_audit(to="hq/outside")
        self.assertEqual(caught.exception.code, "invalid_parent")
        self.assertIn("hq/outside became part of the team of room shop", caught.exception.message)
        self.assertEqual(self.service.resolve("shop/sec")["native_id"], before["native_id"])

    def test_the_secretary_is_replaced_only_if_it_is_still_the_one_planned(self):
        before = self.service.resolve("shop/sec")
        build = audit.digest.build
        sec = self.open(f"codex:{before['native_id']}")

        def rebinds(service, target, **options):
            # The same session registers again under the alias, now as a worker.
            sec.join("shop/sec", role="worker", replace=True)
            return build(service, target, **options)
        with patch.object(audit.digest, "build", side_effect=rebinds):
            with self.assertRaises(Error) as caught:
                self.run_audit()
        self.assertEqual(caught.exception.code, "secretary_conflict")
        now = self.service.resolve("shop/sec")
        self.assertEqual((now["native_id"], now["role"]), (before["native_id"], "worker"))
        spawned = self.bridge.spawn.call_count
        # Between the check before the session is made and its registration: the same refusal, nothing retired,
        # and the session that was made can be claimed.
        sec.join("shop/sec", role="secretary", replace=True)
        planned = self.service.resolve("shop/sec")
        other = self.open("agy:root")

        def made(directory, **options):
            # The alias is reserved for this spawn, so the change comes from below the commands.
            with other.store.write() as db:
                db.execute("UPDATE members SET role='worker' WHERE id=?", (planned["id"],))
            return {"status": "created", "threadId": "late"}
        self.bridge.spawn.side_effect = made
        with self.assertRaises(Error) as caught:
            self.run_audit()
        self.assertEqual(caught.exception.code, "secretary_conflict")
        message = caught.exception.message
        self.assertIn("Nothing was retired: shop/sec keeps that member. The codex session codex:late was created "
                      "and is not registered. Leave it", message)
        # Nothing the error suggests would retire the member that holds the alias now.
        self.assertNotIn("--replace", message)
        self.assertFalse(any("join" in command or "--replace" in command
                             for command in caught.exception.details["claim"]))
        now = self.service.resolve("shop/sec")
        self.assertEqual((now["id"], now["role"]), (planned["id"], "worker"))
        self.assertEqual(self.bridge.spawn.call_count, spawned + 1)

    def test_wait_counts_idle_only_after_the_turn_was_seen_running(self):
        states = iter(["live:idle", "live:running", "live:idle"])
        written = {}

        def probe(*args, **kwargs):
            state = next(states, "live:idle")
            if state == "live:idle" and "running" in written:
                Path(written["path"]).write_text("## Verdict: done\n", encoding="utf-8")
            if state == "live:running":
                written["running"] = True
            return {"state": state}

        def remember(target, text):
            written["path"] = next(line.split(": ", 1)[1] for line in text.splitlines()
                                   if line.startswith("Write your report to: "))
        self.on_send = remember
        self.bridge.probe.side_effect = probe
        result = self.run_audit(wait=True, timeout=10, interval=0.05)
        self.assertNotIn("errors", result)
        self.assertEqual(result["verdict"], "done")

    def test_the_team_file_follows_the_new_secretary(self):
        result = self.run_audit()
        self.assertEqual(staffing.read_team(self.config, "shop")["members"]["sec"]["native"], result["native"])
        # So a re-run of the manifest finds the member it records.
        manifest = {"room": "shop", "defaults": {"harness": "codex", "model": "m", "effort": "medium"},
                    "members": [{"alias": "sec", "role": "secretary", "model": "cheap"}]}
        self.assertEqual(staffing.staff(self.service, manifest)["members"][0]["status"], "existing")

    def test_verdict_line(self):
        for text, expected in (("# Title\n\n1. Verdict: behind.\n", "Verdict: behind."),
                               ("## 结论\n进度落后\n", "进度落后"),
                               ("# Audit\n## 1. 一句话结论\n\n- 进度正常\n## 2. 决定\n", "进度正常"),
                               ("## Verdict: failing\n## Next steps\nDeploy\n", "failing"),
                               ("# 审计\n## 结论：进度正常，已验证 3/4\n## 下一步\n部署\n", "进度正常，已验证 3/4"),
                               ("## Verdict\n## Next steps\nDeploy\n", None),
                               ("# Title\nPlain first line\nmore\n", None),
                               ("\n\n", None)):
            self.assertEqual(audit.verdict_text(text), expected)
        self.assertEqual(audit.verdict_text("## Verdict\r\nbehind\r\n"), "behind")

    def test_cli_dry_run_is_read_only(self):
        env = {k: v for k, v in os.environ.items()
               if k not in ("CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID",
                            "DSH_SESSION_ID")}
        env.update(SESSION_DNS_DB=self.config.db, SESSION_DNS_HOST="test", SESSION_DNS_HOSTS="",
                   PYTHONDONTWRITEBYTECODE="1")
        done = subprocess.run([sys.executable, str(ROOT / "bin/session-dns"), "audit", "shop", "--dry-run", "--json"],
                              env=env, capture_output=True, encoding="utf-8", timeout=60, check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["secretary"], "shop/sec")
        self.assertFalse(self.reports.exists())
        done = subprocess.run([sys.executable, str(ROOT / "bin/session-dns"), "audit", "shop", "--timeout", "0"],
                              env=env, capture_output=True, encoding="utf-8", timeout=60, check=False)
        self.assertEqual(done.returncode, 2)


if __name__ == "__main__":
    unittest.main()
