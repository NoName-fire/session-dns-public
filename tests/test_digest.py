import contextlib
import hashlib
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from session_dns import cli, digest
from session_dns.config import Config
from session_dns.models import Error
from session_dns.service import Service

GIT_ENV = {"GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com", "GIT_COMMITTER_NAME": "Test",
           "GIT_COMMITTER_EMAIL": "test@example.com", "GIT_CONFIG_NOSYSTEM": "1"}


def git(folder, *args):
    done = subprocess.run(["git", "-C", str(folder), "-c", "init.defaultBranch=main", "-c", "commit.gpgsign=false",
                           *args], capture_output=True, encoding="utf-8", check=True,
                          env={**os.environ, **GIT_ENV})
    return done.stdout.strip()


class ExtractionTests(unittest.TestCase):
    def test_paths_and_commits_named_in_text(self):
        text = ("Done in src/parser.py:12 and /home/user/out.log, commit 3f2a9c1 (see https://example.com/a/b.py). "
                "Asked a/lead about 02345678-1234-1234-1234-123456789abc; facade, 1234567 and deadbeef are words.")
        paths, shas = digest.extract_evidence(text)
        self.assertEqual(paths, [("src/parser.py", False), ("/home/user/out.log", False), ("a/lead", True)])
        self.assertEqual(shas, ["3f2a9c1"])

    def test_counts_and_audit_names_take_ascii_digits_only(self):
        self.assertEqual((digest._number("12"), digest._number("\u00b2"), digest._number(""), digest._number(None)),
                         (12, None, None, None))
        self.assertIsNone(digest._AUDIT_NAME.fullmatch("20261214T100000Z-\u0663"))

    def test_durations_and_since(self):
        now = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(digest.parse_duration("1h30m"), 5400)
        self.assertEqual(digest.parse_duration("90"), 90)
        self.assertEqual(digest.parse_since("2h", now), now - timedelta(hours=2))
        self.assertEqual(digest.parse_since("2026-01-02T10:00:00Z", now), now - timedelta(hours=2))
        self.assertIsNone(digest.parse_since(None, now))
        for bad in ("soon", "2x", "-5m"):
            with self.assertRaises(Error):
                digest.parse_duration(bad)
        with self.assertRaises(Error) as ctx:
            digest.parse_since("yesterday", now)
        self.assertEqual(ctx.exception.code, "invalid_since")


class DigestTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        for name in ("CODEX_THREAD_ID", "DSH_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID", "CLAUDE_CODE_SESSION_ID",
                     "HERDR_PANE_ID", "HERDR_SESSION", "ORCA_TERMINAL_HANDLE", "CLAUDE_CODE_MESSAGING_SOCKET"):
            os.environ.pop(name, None)
        parent = Path(os.environ.get("TMPDIR") or ROOT / "tmp")
        parent.mkdir(exist_ok=True)
        scratch = tempfile.TemporaryDirectory(dir=parent)
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name).resolve()
        # The scratch folder can be inside an unrelated checkout.
        os.environ["GIT_CEILING_DIRECTORIES"] = str(self.path)
        os.environ.update(GIT_ENV)
        for room in ("team", "other"):
            (self.path / room).mkdir()
        self.config = Config(str(self.path / "db"), "test", "/missing/view", "/missing/bridge", "/missing/sock",
                             hosts="")
        self.bridge = MagicMock(supports_send=True, supports_probe=True)
        self.bridge.send.return_value = {"status": "queued", "queue_id": "q", "clientUserMessageId": "m"}
        self.lead_bridge = MagicMock(supports_send=True, supports_probe=True)
        self.lead_bridge.send.return_value = {"status": "queued", "queue_id": "q2", "clientUserMessageId": "m2"}
        self.folders = {}
        self.lead = self.open("agy:lead")
        self.lead.group_create("team", [self.path / "team"])
        self.lead.group_create("other", [self.path / "other"])
        self.lead.join("team/lead", role="principal")
        self.lead.join("team/w1", "codex:w1", role="worker", parent="lead")
        self.lead.join("team/w2", "codex:w2", role="worker", parent="lead")
        self.lead.join("team/sub", "codex:sub", role="worker", parent="w1")
        self.lead.join("other/x", "codex:x", role="helper", parent="team/w2", cross_group=True)
        self.lead.join("other/y", "codex:y", role="helper")
        self.repo = self.make_repo()
        self.clean = self.path / "team" / "clean"
        self.clean.mkdir()
        git(self.clean, "init", "-q")
        git(self.clean, "commit", "-q", "--allow-empty", "-m", "start")
        self.plain = self.path / "other" / "plain"
        self.plain.mkdir()
        (self.plain / "notes.txt").write_text("x", encoding="utf-8")
        self.folders = {"codex:w1": self.repo, "codex:sub": self.repo, "codex:w2": self.clean, "codex:x": self.plain}

    def make_repo(self):
        repo = self.path / "team" / "repo"
        repo.mkdir()
        git(repo, "init", "-q")
        (repo / "README.md").write_text("start\n", encoding="utf-8")
        git(repo, "add", "README.md")
        git(repo, "commit", "-q", "-m", "Start")
        git(repo, "branch", "feature")
        git(repo, "checkout", "-q", "feature")
        (repo / "src").mkdir()
        (repo / "src" / "parser.py").write_text("parse = None\n", encoding="utf-8")
        git(repo, "add", "src/parser.py")
        git(repo, "commit", "-q", "-m", "Add the parser")
        self.parser_commit = git(repo, "rev-parse", "HEAD")
        # A commit id is evidence when it has a digit and a letter: the shortest such prefix from 9 characters.
        self.parser_short = next(prefix for prefix in (self.parser_commit[:n] for n in range(9, 41))
                                 if re.search(r"\d", prefix) and re.search("[a-f]", prefix))
        (repo / "README.md").write_text("changed\n", encoding="utf-8")
        (repo / "scratch.txt").write_text("new\n", encoding="utf-8")
        return repo

    def info(self, target, scope=None):
        folder = self.folders.get(target)
        if folder is None:
            raise Error("missing", "Transcript unavailable.")
        return {"cwd": str(folder), "path": None, "last_time": "2026-01-01T00:00:00Z"}

    def open(self, caller):
        service = Service(self.config, self_ref=caller)
        service.adapters["codex"] = self.bridge
        service.adapters["agy"] = self.lead_bridge
        service.view = MagicMock()
        service.view.info.side_effect = lambda target, scope=None: self.info(target, scope)
        self.addCleanup(service.close)
        return service

    def reader(self):
        service = Service(self.config, readonly=True)
        service.adapters["codex"] = self.bridge
        service.adapters["agy"] = self.lead_bridge
        service.view = MagicMock()
        service.view.info.side_effect = lambda target, scope=None: self.info(target, scope)
        self.addCleanup(service.close)
        return service

    def ledger(self):
        db = sqlite3.connect(self.config.db)
        try:
            return hashlib.sha256(json.dumps([db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                                              for table in ("dispatches", "members", "checkins", "groups")],
                                             default=str).encode()).hexdigest()
        finally:
            db.close()

    def force(self, dispatch_id, **columns):
        db = sqlite3.connect(self.config.db)
        try:
            db.execute(f"UPDATE dispatches SET {','.join(f'{name}=?' for name in columns)} WHERE dispatch_id=?",
                       (*columns.values(), dispatch_id))
            db.commit()
        finally:
            db.close()

    def team(self):
        """Mail in every state, check-ins and reports with and without evidence. Returns the dispatch IDs."""
        w1, w2, sub, x = (self.open(f"codex:{name}") for name in ("w1", "w2", "sub", "x"))
        ids = {}
        w1.checkin("Starting the parser")
        ids["done"] = self.lead.send("team/w1", "Build the parser\nwith tests")["dispatch_id"]
        ids["answered"] = self.lead.send("team/w1", "Which branch?", kind="question")["dispatch_id"]
        w1.reply(ids["answered"], "feature")
        ids["report_w1"] = w1.report(
            f"Built it in src/parser.py, commit {self.parser_short}. Log at /missing/run.log",
            handoff="review src/other.py")["dispatch"]["dispatch_id"]
        ids["failed"] = self.lead.send("team/sub", "Port the tests")["dispatch_id"]
        ids["report_sub"] = sub.report("Could not finish", failed=True)["dispatch"]["dispatch_id"]
        ids["queued"] = w1.send("team/sub", "Second job")["dispatch_id"]
        ids["read"] = self.lead.send("team/w2", "r" * 4500)["dispatch_id"]
        w2.check()
        w2.checkin("Reading mail", handoff="nothing yet")
        ids["delivered"] = self.lead.send("team/w2", "d" * 5000)["dispatch_id"]
        ids["report_x"] = x.report("Logs surveyed, see deadbee1 and notes/summary.md")["dispatch"]["dispatch_id"]
        ids["settled"] = self.lead.send("other/x", "Survey the logs again", cross_group=True)["dispatch_id"]
        self.force(ids["settled"], closed_at="2026-01-01T00:00:00.000Z")
        ids["bad"] = self.lead.send("other/x", "Unreachable", cross_group=True)["dispatch_id"]
        self.force(ids["bad"], delivery_status="failed", error="bridge down")
        ids["question"] = w2.send("team/lead", "Need access to the logs?", kind="question")["dispatch_id"]
        # sub reported to the lead, so its parent w1 holds a copy note; read, it leaves "Tidy up" inline.
        self.assertIn("reported failed to team/lead", w1.check()["messages"][0]["body"])
        ids["ended"] = self.lead.send("team/w1", "Tidy up")["dispatch_id"]
        ids["ended_text"] = self.bridge.send.call_args.args[1]
        ids["outside"] = self.lead.send("other/y", "Unrelated", cross_group=True)["dispatch_id"]
        return ids

    def probe(self, native_id):
        return {"w1": {"state": "live:idle"}, "w2": {"state": "live:blocked", "reason": "waiting on approval"},
                "sub": {"state": "offline"}, "x": {"state": "live:idle"}}.get(native_id, {"state": "unknown"})

    def build(self, target, ids, **options):
        self.bridge.probe.side_effect = self.probe
        self.lead_bridge.probe.return_value = {"state": "live:running"}

        def read(service, ref, **_):
            # The history of team/w1 shows the turn that carried "Tidy up"; the others show nothing.
            text = ids["ended_text"] if ref == "codex:w1" else "nothing"
            return {"messages": [{"role": "user", "text": text}, {"role": "assistant", "text": "ok"}]}

        def found(harness, native_id, now=None):
            return {"subagents": [{"state": "running"}, {"state": "done"}], "subagents_total": 5,
                    "subagents_running": 3} \
                if native_id == "w1" else None

        with patch.object(Service, "read", autospec=True, side_effect=read), \
                patch("session_dns.subagents.subagents", side_effect=found):
            return digest.build(self.reader(), target, **options)

    def test_room_pack_states_evidence_waiting_and_stalled(self):
        ids = self.team()
        before = self.ledger()
        later = datetime.now(timezone.utc) + timedelta(hours=2)
        pack = self.build("@team", ids, now=later)
        # Read-only: nothing in the registry changed, not even the turn found over.
        self.assertEqual(self.ledger(), before)
        self.assertEqual(tuple(pack), digest.PACK_KEYS)
        self.assertEqual((pack["target"], pack["target_kind"], pack["since"]), ("@team", "room", None))
        json.dumps(pack)

        members = {entry["ref"]: entry for entry in pack["members"]}
        # The room and its descendants in other rooms, in tree order; other/y is not under anyone in the room.
        self.assertEqual([(entry["ref"], entry["depth"]) for entry in pack["members"]],
                         [("team/lead", 0), ("team/w1", 1), ("team/sub", 2), ("team/w2", 1), ("other/x", 2)])
        self.assertEqual((members["team/sub"]["parent"], members["other/x"]["parent"]), ("team/w1", "team/w2"))
        self.assertEqual({ref: entry["state"] for ref, entry in members.items()},
                         {"team/lead": "live:running", "team/w1": "live:idle", "team/sub": "offline",
                          "team/w2": "live:blocked", "other/x": "live:idle"})
        # Time in state: from the last activity (here its report) for a member at rest, unknown while running.
        w1_activity = members["team/w1"]["last_activity"]
        self.assertEqual((w1_activity["source"], members["team/w1"]["last_transcript_activity"]),
                         ("mail", "2026-01-01T00:00:00Z"))
        self.assertEqual((members["team/w1"]["state_since"], members["team/w1"]["state_since_basis"]),
                         (w1_activity["at"], "last_activity"))
        self.assertEqual(members["team/w1"]["state_seconds"], w1_activity["seconds"])
        self.assertIsNone(members["team/lead"]["state_since"])
        self.assertIn("time_in_state", [w["code"] for w in pack["warnings"]])
        # running counts every scanned subagent the harness records show, listed or not.
        self.assertEqual(members["team/w1"]["subagents"], {"total": 5, "listed": 2, "running": 3, "unknown": 0})
        self.assertIsNone(members["team/w2"]["subagents"])
        self.assertEqual(members["team/lead"]["unread"], 0)
        # The wake letter not yet read, and the report other/x sent to its parent.
        self.assertEqual(members["team/w2"]["unread"], 2)
        # Check-in cards, current and history (a report is a check-in too).
        card = members["team/w1"]["checkin"]
        self.assertTrue(card["note"].startswith("Done: Built it"))
        self.assertEqual([row["note"] for row in card["history"]][1:], ["Starting the parser"])
        self.assertEqual((card["history_total"], card["handoff"]), (2, "review src/other.py"))
        self.assertEqual(members["team/w2"]["checkin"]["handoff"], "nothing yet")

        # git: branch, head, dirty and untracked, last commit, commits since the fork point and the base.
        facts = members["team/w1"]["git"]
        self.assertEqual((facts["branch"], facts["head"], facts["dirty"], facts["untracked"]),
                         ("feature", self.parser_commit[:12], 1, 1))
        self.assertEqual(facts["last_commit"]["subject"], "Add the parser")
        self.assertEqual((facts["commits_basis"], facts["commits_total"]), ("fork_point", 1))
        self.assertEqual([c["subject"] for c in facts["commits"]], ["Add the parser"])
        self.assertEqual((facts["base"]["ref"], facts["base"]["source"], facts["base"]["ahead"],
                          facts["base"]["behind"]), ("main", "branch_created", 1, 0))
        self.assertIs(members["team/sub"]["git"], facts)
        clean = members["team/w2"]["git"]
        self.assertEqual((clean["branch"], clean["dirty"], clean["untracked"], clean["base"]), ("main", 0, 0, None))
        self.assertEqual(members["other/x"]["git"], {"error": "not a git repository"})
        self.assertIsNone(members["team/lead"]["git"])
        codes = [w["code"] for w in pack["warnings"]]
        self.assertIn("no_repository", codes)
        self.assertIn("no_folder", codes)

        # Work in every state, including what a member sent outside the selection.
        work = {item["id"]: item for item in pack["work"]}
        states = {name: work[ids[name]]["state"] for name in
                  ("done", "answered", "failed", "queued", "read", "delivered", "settled", "bad", "question", "ended")}
        self.assertEqual(states, {"done": "done", "answered": "answered", "failed": "failed", "queued": "queued",
                                  "read": "read", "delivered": "delivered", "settled": "settled", "bad": "failed",
                                  "question": "queued", "ended": "settled"})
        self.assertEqual((work[ids["outside"]]["to"], work[ids["outside"]]["state"]), ("other/y", "queued"))
        self.assertEqual((work[ids["done"]]["answer_id"], work[ids["done"]]["answered_via"]),
                         (ids["report_w1"], "reply_to"))
        self.assertEqual(work[ids["ended"]]["answered_via"], "turn_ended")
        # A task whose turn ended without a report is still owed; a question answered is not.
        self.assertEqual((work[ids["ended"]]["open"], work[ids["settled"]]["open"], work[ids["answered"]]["open"]),
                         (True, True, False))
        self.assertEqual(work[ids["bad"]]["reason"], "delivery failed: bridge down")
        self.assertEqual((work[ids["done"]]["first_line"], work[ids["done"]]["body_length"]),
                         ("Build the parser", len("Build the parser\nwith tests")))
        self.assertEqual((work[ids["queued"]]["from"], work[ids["queued"]]["to"]), ("team/w1", "team/sub"))

        # Reports: evidence that exists, that does not, and none at all.
        reports = {report["id"]: report for report in pack["reports"]}
        w1 = reports[ids["report_w1"]]
        self.assertEqual([(e["kind"], e["value"], e["exists"]) for e in w1["evidence"]],
                         [("path", "src/parser.py", True), ("commit", self.parser_short, True),
                          ("path", "/missing/run.log", False)])
        self.assertEqual(w1["evidence_found"], 2)
        self.assertEqual((w1["no_evidence"], w1["unverified"], w1["handoff"]), (False, False, "review src/other.py"))
        self.assertTrue(reports[ids["report_sub"]]["no_evidence"])
        x = reports[ids["report_x"]]
        # other/x works outside a repository: its commit id cannot be checked, which is not a confirmation.
        self.assertEqual(([e["exists"] for e in x["evidence"]], x["no_evidence"], x["unverified"]),
                         ([False, None], False, True))
        self.assertEqual(x["evidence"][1]["reason"], "the sender's repository is unknown")
        self.assertEqual(pack["counts"]["reports"], {"total": 3, "done": 2, "failed": 1, "with_evidence": 1,
                                                     "no_evidence": 1, "unverified": 1})

        # Who waits on whom: open work oldest first, then a task that ended without a word, and an approval.
        waiting = [(w["waiter"], w["on"], w["state"]) for w in pack["waiting"]]
        self.assertIn(("team/w2", "input", "live:blocked"), waiting)
        letters = [entry for entry in waiting if entry[1] != "input"]
        self.assertEqual(letters[:5], [("team/w1", "team/sub", "queued"), ("team/lead", "team/w2", "read"),
                                       ("team/lead", "team/w2", "delivered"), ("team/w2", "team/lead", "queued"),
                                       ("team/lead", "other/y", "queued")])
        self.assertIn(("team/lead", "other/x", "settled"), waiting)
        self.assertIn(("team/lead", "team/w1", "settled"), waiting)
        # Stalled: open work and quiet for two hours (a task whose turn ended counts); a running member is not.
        stalled = {s["ref"]: s for s in pack["stalled"]}
        self.assertEqual(set(stalled), {"team/sub", "team/w2", "team/w1", "other/x"})
        self.assertEqual({ref: s["why"] for ref, s in stalled.items()},
                         {"team/sub": "quiet", "team/w2": "blocked", "team/w1": "quiet", "other/x": "quiet"})
        self.assertTrue(stalled["team/w2"]["reason"].startswith("blocked (needs-input): waiting on approval"))
        self.assertIn("no activity for 2h", stalled["team/sub"]["reason"])
        counts = pack["counts"]
        self.assertEqual(counts["tasks"], {"open": 6, "replied": 0, "done": 1, "failed": 2, "answered": 0,
                                           "settled": 2, "total": 9})
        self.assertEqual(counts["work"]["question"]["answered"], 1)
        self.assertEqual(counts["members_by_state"]["live:idle"], 2)
        self.assertEqual(counts["unread"], 2)

        # The screen leads with what needs attention.
        text = digest.render(pack)
        order = [text.index(title) for title in ("WAITING", "STALLED", "REPORTS WITHOUT EVIDENCE", "MEMBERS",
                                                 "WORK", "REPORTS, newest")]
        self.assertEqual(order, sorted(order))
        self.assertIn("feature@" + self.parser_commit[:7] + " +1 vs main dirty 1/untracked 1", text)
        self.assertLessEqual(len(text.splitlines()), 80)

        # Not stalled when the work is young.
        self.assertEqual([s["ref"] for s in self.build("@team", ids)["stalled"]], ["team/w2"])

    def test_member_subtree_since_and_options(self):
        ids = self.team()
        pack = self.build("team/w1", ids, git=False, live=False)
        self.assertEqual([entry["ref"] for entry in pack["members"]], ["team/w1", "team/sub"])
        self.assertEqual((pack["target"], pack["target_kind"]), ("team/w1", "member"))
        self.assertEqual({entry["state"] for entry in pack["members"]}, {"not_probed"})
        self.assertIsNone(pack["members"][0]["git"])
        self.assertIn("not_probed", [w["code"] for w in pack["warnings"]])
        work = {item["id"]: item["state"] for item in pack["work"]}
        # Without the live look, the turn found over stays open.
        self.assertEqual(work[ids["ended"]], "queued")
        self.assertNotIn(ids["read"], work)
        self.assertNotIn(ids["outside"], work)
        self.assertEqual({r["id"] for r in pack["reports"]}, {ids["report_w1"], ids["report_sub"]})
        # Since: closed work and reports before it drop out; open work stays.
        future = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
        later = self.build("@team", ids, since=future, git=False, live=False)
        self.assertEqual(later["reports"], [])
        self.assertEqual({item["state"] for item in later["work"]}, {"queued", "read", "delivered", "settled"})
        self.assertTrue(all(item["open"] for item in later["work"]))
        self.assertEqual(later["members"][1]["checkin"]["history"], [])
        with patch.object(digest, "WORK_CAP", 2):
            capped = self.build("@team", ids, git=False, live=False)
        self.assertEqual((len(capped["work"]), capped["truncated"]["work"]), (2, 9))
        self.assertTrue(all(item["open"] for item in capped["work"]))
        # The other room: its own members and those under them; a parent outside is still named.
        room = self.build("@other", ids, git=False, live=False)
        self.assertEqual([(e["ref"], e["depth"], e["parent"]) for e in room["members"]],
                         [("other/x", 0, "team/w2"), ("other/y", 0, None)])
        for target, code in (("team/none", "member_not_found"), ("@missing", "group_not_found"),
                             ("codex:nobody", "member_not_found"), (" ", "invalid_target")):
            with self.assertRaises(Error) as ctx:
                self.build(target, ids)
            self.assertEqual(ctx.exception.code, code, target)

    def test_team_section_from_the_team_file(self):
        ids = self.team()
        self.assertIsNone(self.build("@team", ids)["team"])
        reports = self.path / "reports"
        for name, written in (("20260101T000000Z", True), ("20260102T000000Z", True), ("20260103T000000Z", False)):
            self.audit_round(reports, name, "Verdict.\n" if written else None)
        teams = self.path / "teams"
        teams.mkdir()
        (teams / "team.json").write_text(json.dumps({
            "room": "team", "contract": str(self.path / "CONTRACT.md"), "reports": str(reports), "lang": "zh",
            "secretary": "sec", "under": "hq/root", "members": {}}), encoding="utf-8")
        pack = self.build("@team", ids)
        self.assertEqual(tuple(pack), digest.PACK_KEYS)
        folder = self.path / "team" / ".team"
        self.assertEqual(pack["team"], {
            "room": "team", "file": str(teams / "team.json"),
            "contract": {"path": str(self.path / "CONTRACT.md"), "exists": False}, "reports": str(reports),
            "previous_report": str(reports / "20260102T000000Z" / "report.md"), "secretary": "team/sec",
            "lang": "zh", "under": "hq/root",
            "board": {"path": str(folder / "BOARD.md"), "exists": False},
            "log": {"path": str(folder / "DECISIONS.md"), "exists": False},
            "handoffs": {"path": str(folder / "handoffs") + os.sep, "exists": False},
            "files": ["contract", "board", "log", "report"],
            "audits": [{"at": name, "path": str(reports / name / "report.md"), "exists": written,
                        "verdict": "Verdict." if written else None, "verified": None}
                       for name, written in (("20260103T000000Z", False), ("20260102T000000Z", True),
                                             ("20260101T000000Z", True))]})
        self.assertIn(f"team: contract {self.path / 'CONTRACT.md'} (missing) · reports {reports} · previous report "
                      f"{reports / '20260102T000000Z' / 'report.md'} · secretary team/sec", digest.render(pack))
        # A member's pack uses its own room's team file.
        self.assertEqual(self.build("team/w1", ids)["team"]["secretary"], "team/sec")

    def audit_round(self, reports, name, text, room="team", room_id=True):
        """An audit's folder as audit makes it: its pack names the room (and its registry id), and a report."""
        folder = reports / name
        folder.mkdir(parents=True)
        pack = {"target": f"@{room}"}
        if room_id is True:
            pack["room_id"] = self.lead.store.group(room)["id"]
        elif room_id is not None:
            pack["room_id"] = room_id
        (folder / "digest.json").write_text(json.dumps(pack), encoding="utf-8")
        if text is not None:
            (folder / "report.md").write_bytes(text.encode("utf-8"))
        return folder

    def staffed(self, audits=()):
        """A team file for room team, its board and decision log, and audit folders with the given reports."""
        reports = self.path / "reports"
        for name, text in audits:
            self.audit_round(reports, name, text)
        folder = self.path / "team" / ".team"
        folder.mkdir()
        (folder / "BOARD.md").write_bytes(b"# Board\n- w1: parser\n")
        (self.path / "teams").mkdir()
        (self.path / "teams" / "team.json").write_text(json.dumps({
            "room": "team", "contract": str(folder / "CONTRACT.md"), "reports": str(reports), "lang": "en",
            "secretary": "sec", "members": {}}), encoding="utf-8")
        return reports, folder

    def test_team_audits_carry_the_verdict_and_the_secretarys_count(self):
        reports, folder = self.staffed([
            ("20261212T100000Z", "# Audit\n\n## Verdict\n\n3 of 4 items verified\n\nDetails.\n"),
            ("20261213T181309Z", "## Verdict: 17 of 17 items verified\n"),
            ("20261213T181309Z-2", None)])
        self.lead.join("team/sec", "codex:sec", role="secretary")
        sec, w1 = self.open("codex:sec"), self.open("codex:w1")
        newest = reports / "20261213T181309Z" / "report.md"
        older = reports / "20261212T100000Z" / "report.md"
        sec.report(f"3 of 4 items verified | verified 3 of 4 | {older}")
        sec.report(f"17 of 17 items verified | verified 17 of 17 | {newest}")
        # Only a secretary's line counts, and one without a count gives none.
        w1.report(f"I checked | verified 1 of 1 | {older}")
        pack = self.build("@team", {"ended_text": ""}, git=False, live=False)
        team = pack["team"]
        self.assertIn("team: audits 3 · latest 20261213T181309Z-2: no report yet", digest.render(pack))
        self.assertEqual((team["board"]["exists"], team["log"]["exists"], team["contract"]["exists"]),
                         (True, False, False))
        self.assertEqual([(a["at"], a["exists"], a["verdict"], a["verified"]) for a in team["audits"]], [
            ("20261213T181309Z-2", False, None, None),
            # audit's own rule: a heading that carries the verdict after a colon gives that text.
            ("20261213T181309Z", True, "17 of 17 items verified", {"done": 17, "total": 17}),
            ("20261212T100000Z", True, "3 of 4 items verified", {"done": 3, "total": 4})])
        for name in range(12):
            self.audit_round(reports, f"20260101T0000{name:02d}Z", None)
        self.assertEqual(len(self.build("@team", {"ended_text": ""}, git=False, live=False)["team"]["audits"]),
                         digest.AUDITS_CAP)

    def test_team_files_print_only_recorded_paths(self):
        reports, folder = self.staffed([("20261212T100000Z", "## Verdict\nold\n"),
                                        ("20261213T181309Z", "## Verdict\nnew\n" + "x" * 50000)])
        self.error_code = None
        with patch.object(self.bridge, "probe") as probe, patch("subprocess.run") as run:
            board = self.reader().digest("@team", file="board")
            report = self.reader().digest("@team", file="report")
            older = self.reader().digest("team/w1", file="report", at="20261212T100000Z")
            log = self.reader().digest("@team", file="log")
        probe.assert_not_called()
        run.assert_not_called()
        self.assertEqual({key: board[key] for key in ("kind", "path", "exists", "at", "text", "truncated")},
                         {"kind": "board", "path": str(folder / "BOARD.md"), "exists": True, "at": None,
                          "text": "# Board\n- w1: parser\n", "truncated": False})
        self.assertRegex(board["modified"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual((report["at"], report["truncated"], len(report["text"])),
                         ("20261213T181309Z", True, digest.FILE_CHARS))
        self.assertEqual((older["at"], older["text"]), ("20261212T100000Z", "## Verdict\nold\n"))
        self.assertEqual((log["exists"], log["text"], log["modified"]), (False, "", None))
        for arguments, code in ((dict(file="../db"), "invalid_argument"), (dict(file="handoffs"), "invalid_argument"),
                                (dict(file="report", at="../../teams"), "invalid_argument"),
                                (dict(file="board", at="20261212T100000Z"), "invalid_argument"),
                                (dict(at="20261212T100000Z"), "invalid_argument")):
            with self.assertRaises(Error) as ctx:
                self.reader().digest("@team", **arguments)
            self.assertEqual(ctx.exception.code, code, arguments)
        with self.assertRaises(Error) as ctx:
            self.reader().digest("@other", file="board")
        self.assertEqual(ctx.exception.code, "no_team")

    def test_only_this_rooms_own_audit_rounds_count(self):
        reports, _ = self.staffed([("20261212T100000Z", "## Verdict\nours, older\n")])
        # Another room's rounds in the same reports folder, a folder audit did not make, a round without a pack,
        # and a round of an earlier room of the same name (another registry id).
        self.audit_round(reports, "20261214T090000Z", "## Verdict\ntheirs\n", room="other")
        (reports / "archive").mkdir()
        (reports / "20261214T100000Z").mkdir()
        (reports / "20261214T100000Z" / "report.md").write_bytes(b"## Verdict\nno pack\n")
        self.audit_round(reports, "20261214T110000Z", "## Verdict\nold room\n", room_id=-1)
        self.audit_round(reports, "20261213T100000Z", "## Verdict\nours, newer\n", room_id=None)
        team = self.build("@team", {"ended_text": ""}, git=False, live=False)["team"]
        newest = str(reports / "20261213T100000Z" / "report.md")
        self.assertEqual([(a["at"], a["verdict"]) for a in team["audits"]],
                         [("20261213T100000Z", "ours, newer"), ("20261212T100000Z", "ours, older")])
        self.assertEqual(team["previous_report"], newest)
        self.assertEqual(digest.latest_report(self.lead, "team", str(reports)), newest)
        self.assertEqual(self.reader().digest("@team", file="report")["path"], newest)
        for foreign in ("20261214T090000Z", "archive", "20261214T100000Z", "20261214T110000Z"):
            with self.assertRaises(Error) as ctx:
                self.reader().digest("@team", file="report", at=foreign)
            self.assertEqual(ctx.exception.code, "invalid_argument", foreign)
        # An audit pack records the room's registry id.
        self.assertEqual(self.build("@team", {"ended_text": ""}, git=False, live=False)["room_id"],
                         self.lead.store.group("team")["id"])

    def test_team_files_are_read_only_inside_the_team(self):
        reports, folder = self.staffed([("20261212T100000Z", "## Verdict\nours\n")])
        outside = self.path / "elsewhere"
        outside.mkdir()
        (outside / "secret.md").write_text("not the team's\n", encoding="utf-8")
        (folder / "DECISIONS.md").symlink_to(outside / "secret.md")
        # A link inside the team to another team file is followed; one to a file elsewhere is refused.
        (folder / "CONTRACT.md").symlink_to(folder / "BOARD.md")
        linked = self.path / "linked-round"
        linked.mkdir()
        (linked / "digest.json").write_text(json.dumps({"target": "@team"}), encoding="utf-8")
        (linked / "report.md").write_bytes(b"## Verdict\nlinked\n")
        (reports / "20261214T000000Z").symlink_to(linked, target_is_directory=True)
        round_report = reports / "20261212T100000Z" / "report.md"
        round_report.unlink()
        round_report.symlink_to(outside / "secret.md")
        log = self.reader().digest("@team", file="log")
        self.assertEqual((log["exists"], log["refused"], log["text"], log["modified"]),
                         (False, "outside_team", "", None))
        self.assertEqual(self.reader().digest("@team", file="contract")["text"], "# Board\n- w1: parser\n")
        report = self.reader().digest("@team", file="report")
        self.assertEqual((report["at"], report["exists"], report["refused"]),
                         ("20261212T100000Z", False, "outside_team"))
        team = self.build("@team", {"ended_text": ""}, git=False, live=False)["team"]
        self.assertEqual((team["log"]["exists"], team["contract"]["exists"]), (False, True))
        self.assertEqual([(a["at"], a["exists"], a["verdict"]) for a in team["audits"]],
                         [("20261212T100000Z", False, None)])
        self.assertIsNone(team["previous_report"])

    def test_the_verified_count_is_the_secretarys_at_the_time(self):
        reports, _ = self.staffed([("20261212T100000Z", "## Verdict\nours\n")])
        path = reports / "20261212T100000Z" / "report.md"
        self.lead.join("team/sec", "codex:sec", role="secretary")
        sec = self.open("codex:sec")
        sec.report(f"2 of 3 verified | verified 2 of 3 | {path}")
        # The same session leaves and reports the same path as a worker of another room.
        self.lead.leave("team/sec")
        self.lead.join("other/sec", "codex:sec", role="worker")
        sec.report(f"all good | verified 1 of 1 | {path}")
        team = self.build("@team", {"ended_text": ""}, git=False, live=False)["team"]
        self.assertEqual(team["audits"][0]["verified"], {"done": 2, "total": 3})

    def test_team_audit_verdicts_come_from_the_whole_report(self):
        cut = "x" * 39983 + "\n## Verdict: pass only after fixes\n"
        self.staffed([("20261212T100000Z", cut), ("20261213T100000Z", "## Verdict: pass\n" + "x" * 200)])
        with patch.object(digest, "WHOLE_BYTES", 50000):
            team = self.build("@team", {"ended_text": ""}, git=False, live=False)["team"]
        self.assertEqual([(a["at"], a["verdict"], a.get("unreadable")) for a in team["audits"]],
                         [("20261213T100000Z", "pass", None),
                          ("20261212T100000Z", "pass only after fixes", None)])
        with patch.object(digest, "WHOLE_BYTES", 100):
            team = self.build("@team", {"ended_text": ""}, git=False, live=False)["team"]
        self.assertEqual([(a["verdict"], a.get("unreadable")) for a in team["audits"]],
                         [(None, "too_large"), (None, "too_large")])
        # digest --file still prints at most FILE_CHARS of it.
        read = self.reader().digest("@team", file="report", at="20261212T100000Z")
        self.assertEqual((len(read["text"]), read["truncated"]), (digest.FILE_CHARS, True))

    def test_a_secretarys_count_in_any_decimal_digits(self):
        reports, _ = self.staffed([("20261212T100000Z", "## Verdict\nours\n")])
        path = reports / "20261212T100000Z" / "report.md"
        self.lead.join("team/sec", "codex:sec", role="secretary")
        self.open("codex:sec").report(f"two of three | verified \uff12 of \u0663 | {path}")
        team = self.build("@team", {"ended_text": ""}, git=False, live=False)["team"]
        self.assertEqual(team["audits"][0]["verified"], {"done": 2, "total": 3})

    def test_a_file_other_than_report_opens_no_audit_report(self):
        self.staffed([("20261212T100000Z", "## Verdict\nours\n")])
        refuse = AssertionError("an audit report was read")
        with patch("session_dns.audit.verdict_text", side_effect=refuse), \
                patch.object(digest, "_read_checked", wraps=digest._read_checked) as read:
            for kind in ("contract", "board", "log"):
                self.assertEqual(self.reader().digest("@team", file=kind)["kind"], kind)
        self.assertFalse(any(str(call.args[0]).endswith("report.md") for call in read.call_args_list))

    def test_team_files_keep_their_own_line_endings(self):
        _, folder = self.staffed()
        (folder / "BOARD.md").write_bytes(b"AB\r\nCD\r\nlone\rend\n")
        self.assertEqual(self.reader().digest("@team", file="board")["text"], "AB\r\nCD\r\nlone\rend\n")
        os.environ.update({"SESSION_DNS_DB": self.config.db, "SESSION_DNS_HOST": "test", "SESSION_DNS_HOSTS": "",
                           "SESSION_DNS_SESSION_VIEW": str(self.path / "absent"), "HOME": str(self.path),
                           "USERPROFILE": str(self.path)})
        for extra in ((), ("--json",)):
            stdout = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", newline="")
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(["digest", "@team", "--file", "board", *extra]), 0)
            stdout.flush()
            printed = stdout.buffer.getvalue().decode("utf-8")
            text = json.loads(printed)["text"] if extra else printed
            self.assertEqual(text, "AB\r\nCD\r\nlone\rend\n", extra)

    def routed(self, pack):
        return {item["id"]: item for item in pack["work"]}, [(w["waiter"], w["on"], w["id"]) for w in pack["waiting"]]

    def test_work_closes_only_by_the_report_bound_to_it(self):
        quiet = {"ended_text": "none"}
        w1, w2 = self.open("codex:w1"), self.open("codex:w2")
        flight = lambda: [(item["dispatch_id"], item["replied"])
                          for item in self.lead.tree("w1")["roots"][0]["in_flight"]]
        one = self.lead.send("team/w1", "Task one")["dispatch_id"]
        question = w2.send("team/w1", "Which file?", kind="question")["dispatch_id"]
        ack = w1.reply(one, "On it")["dispatch_id"]
        # An acknowledgement leaves the task open, shown as replied, and its sender still waits.
        work, waiting = self.routed(self.build("@team", quiet, git=False, live=False))
        self.assertEqual((work[one]["state"], work[one]["open"], work[one]["replied"], work[one]["reply_id"]),
                         ("queued", True, True, ack))
        self.assertIn(("team/lead", "team/w1", one), waiting)
        self.assertEqual(flight(), [(question, False), (one, True)])
        # The report is bound to the task; the question from someone else stays open.
        first = w1.report("Did one")["dispatch"]
        self.assertEqual(first["reply_to"], one)
        pack = self.build("@team", quiet, git=False, live=False)
        work, waiting = self.routed(pack)
        self.assertEqual((work[one]["state"], work[one]["answer_id"]), ("done", first["dispatch_id"]))
        self.assertEqual((work[question]["state"], work[question]["open"]), ("queued", True))
        self.assertEqual([entry for entry in waiting if entry[1] == "team/w1"], [("team/w2", "team/w1", question)])
        self.assertEqual(flight(), [(question, False)])
        # One report closes one task.
        two, three = (self.lead.send("team/w1", text)["dispatch_id"] for text in ("Task two", "Task three"))
        self.assertEqual(w1.report("Did three")["dispatch"]["reply_to"], three)
        work, waiting = self.routed(self.build("@team", quiet, git=False, live=False))
        self.assertEqual((work[two]["state"], work[two]["open"], work[three]["state"]), ("queued", True, "done"))
        self.assertIn(("team/lead", "team/w1", two), waiting)
        self.assertEqual([item[0] for item in flight()], [two, question])
        # A question is closed by its answer; a letter whose delivery failed stays failed, and no report is
        # bound to it.
        w1.reply(question, "parser.py")
        four = self.lead.send("team/w1", "Task four")["dispatch_id"]
        self.force(four, delivery_status="failed", error="refused")
        self.assertEqual(w1.report("Did two")["dispatch"]["reply_to"], two)
        pack = self.build("@team", quiet, git=False, live=False)
        work, waiting = self.routed(pack)
        self.assertEqual((work[question]["state"], work[question]["open"]), ("answered", False))
        self.assertEqual((work[four]["state"], work[four]["open"], work[four]["arrived"], work[four]["reason"]),
                         ("failed", False, False, "delivery failed: refused"))
        self.assertEqual(work[two]["state"], "done")
        self.assertEqual([entry for entry in waiting if entry[1] == "team/w1"], [])
        self.assertEqual(pack["counts"]["tasks"]["open"], 0)

    def test_arrival_is_one_test_in_python_and_sql(self):
        from session_dns import service as module
        cases = []
        for form in ("wake", "inline", "outbox", "remote", "record"):
            for status in ("queued", "completed", "stored", "fetched", "pending", "unknown", "failed", "recorded"):
                for kind in ("task", "question", "reply", "done"):
                    for receipt in (None, "r1"):
                        cases.append((form, status, kind, receipt))
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.execute("CREATE TABLE dispatches(n INTEGER, form TEXT, delivery_status TEXT, kind TEXT, "
                   "remote_dispatch_id TEXT)")
        db.executemany("INSERT INTO dispatches VALUES(?,?,?,?,?)", [(n, *case) for n, case in enumerate(cases)])
        by_sql = {row["n"] for row in db.execute(f"SELECT n FROM dispatches d WHERE {module._arrival('d')}")}
        rows = db.execute("SELECT * FROM dispatches").fetchall()
        self.assertEqual(by_sql, {row["n"] for row in rows if module.arrived(row)})
        arrived = {case for n, case in enumerate(cases) if n in by_sql}
        # Stored mail arrived whatever became of its notice; a refusal before storing did not.
        self.assertIn(("wake", "failed", "task", None), arrived)
        self.assertNotIn(("inline", "failed", "done", None), arrived)
        self.assertNotIn(("inline", "unknown", "task", None), arrived)
        self.assertIn(("outbox", "stored", "done", None), arrived)
        self.assertNotIn(("remote", "failed", "done", None), arrived)
        self.assertIn(("remote", "failed", "done", "r1"), arrived)
        self.assertNotIn(("remote", "failed", "task", "r1"), arrived)
        self.assertNotIn(("record", "recorded", "done", None), arrived)
        db.close()

    def test_only_answers_that_arrived_close_work(self):
        quiet = {"ended_text": "none"}
        w1, w2 = self.open("codex:w1"), self.open("codex:w2")
        flight = lambda: [item["dispatch_id"] for item in self.lead.tree("w1")["roots"][0]["in_flight"]]
        one = self.lead.send("team/w1", "Task one")["dispatch_id"]
        question = w2.send("team/w1", "Which file?", kind="question")["dispatch_id"]
        # A report the recipient's side refused, and a refused reply, close nothing.
        refused = w1.report("Did one")["dispatch"]
        self.assertEqual(refused["reply_to"], one)
        self.force(refused["dispatch_id"], delivery_status="failed", error="target busy")
        answer = w1.reply(question, "parser.py")["dispatch_id"]
        self.force(answer, delivery_status="failed", error="target busy")
        work, waiting = self.routed(self.build("@team", quiet, git=False, live=False))
        self.assertEqual((work[one]["state"], work[one]["open"]), ("queued", True))
        self.assertEqual((work[question]["state"], work[question]["open"], work[question]["replied"]),
                         ("queued", True, False))
        self.assertIn(("team/lead", "team/w1", one), waiting)
        self.assertEqual(sorted(flight()), sorted([one, question]))
        # Routing binds the retry to the same task; of two reports the latest that arrived counts.
        retry = w1.report("Could not do one", failed=True)["dispatch"]
        self.assertEqual(retry["reply_to"], one)
        work, waiting = self.routed(self.build("@team", quiet, git=False, live=False))
        self.assertEqual((work[one]["state"], work[one]["answer_id"], work[one]["open"]),
                         ("failed", retry["dispatch_id"], False))
        self.assertEqual(flight(), [question])

    def test_wake_mail_whose_notice_failed_has_arrived(self):
        quiet = {"ended_text": "none"}
        w1 = self.open("codex:w1")
        task = self.lead.send("team/w1", "Task by mail", form="wake")["dispatch_id"]
        self.force(task, delivery_status="failed", error="no front-end")
        self.assertEqual(self.lead.tree("w1")["roots"][0]["in_flight"][0]["dispatch_id"], task)
        work, waiting = self.routed(self.build("@team", quiet, git=False, live=False))
        self.assertEqual((work[task]["state"], work[task]["open"], work[task]["arrived"], work[task]["reason"]),
                         ("delivered", True, True, "notice failed: no front-end"))
        self.assertIn(("team/lead", "team/w1", task), waiting)
        self.assertEqual([m["id"] for m in w1.check()["messages"]], [task])
        self.assertEqual(w1.report("Did it")["dispatch"]["reply_to"], task)
        work, _ = self.routed(self.build("@team", quiet, git=False, live=False))
        self.assertEqual((work[task]["state"], work[task]["open"]), ("done", False))
        self.assertEqual(self.lead.tree("w1")["roots"][0]["in_flight"], [])

    def test_one_report_closes_only_the_task_it_was_bound_to(self):
        quiet = {"ended_text": "none"}
        sub, w2 = self.open("codex:sub"), self.open("codex:w2")
        # A spawn's first task from a terminal with no identity; the parent stands for its sender.
        first = self.lead.send("team/sub", "First")["dispatch_id"]
        self.force(first, from_harness=None, from_native_id=None, from_member_id=None,
                   idempotency_key="spawn-01234567-89ab-cdef-0123-456789abcdef")
        second = w2.send("team/sub", "Second", cross_group=True)["dispatch_id"]
        self.assertEqual(sub.report("Did second")["dispatch"]["reply_to"], second)
        work, waiting = self.routed(self.build("@team", quiet, git=False, live=False))
        self.assertEqual((work[second]["state"], work[first]["state"], work[first]["open"]),
                         ("done", "queued", True))
        self.assertEqual([entry[2] for entry in waiting if entry[1] == "team/sub"], [first])
        self.assertEqual([item["dispatch_id"] for item in self.lead.tree("sub")["roots"][0]["in_flight"]], [first])
        # The next report is bound to first, and only then is first closed.
        self.assertEqual(sub.report("Did first")["dispatch"]["reply_to"], first)
        work, _ = self.routed(self.build("@team", quiet, git=False, live=False))
        self.assertEqual((work[first]["state"], work[first]["open"]), ("done", False))

    def test_evidence_counts_in_the_text_match_the_json(self):
        w1 = self.open("codex:w1")
        self.lead.send("team/w1", "Show your work")
        missing = " ".join(f"/missing/{n}.log" for n in range(digest.EVIDENCE_CAP))
        w1.report(f"Wrote {missing} and README.md")
        report, = self.build("team/w1", {"ended_text": ""}, live=False)["reports"]
        self.assertEqual((report["evidence_found"], len(report["evidence"]), report["evidence_truncated"],
                          report["unverified"]), (1, digest.EVIDENCE_CAP, 1, False))
        self.assertEqual(report["evidence"][0]["value"], "README.md")
        pack = self.build("team/w1", {"ended_text": ""}, live=False)
        text = digest.render(pack)
        self.assertIn(f"evidence 1/{digest.EVIDENCE_CAP} (+1 not listed)", text)
        self.assertNotIn("REPORTS WITHOUT EVIDENCE", text)

    def test_a_bare_file_name_in_the_senders_folder_is_evidence(self):
        w1 = self.open("codex:w1")
        self.lead.send("team/w1", "Fix the readme")
        report = w1.report("Fixed | README.md, not CHANGES.md")["dispatch"]["dispatch_id"]
        found = {r["id"]: r for r in self.build("team/w1", {"ended_text": ""}, live=False)["reports"]}[report]
        self.assertEqual([(e["value"], e["exists"], e["resolved"]) for e in found["evidence"]],
                         [("README.md", True, str(self.repo / "README.md"))])
        self.assertEqual((found["no_evidence"], found["unverified"]), (False, False))

    def test_the_pack_stays_bounded_whatever_a_report_holds(self):
        ids = self.team()
        w1 = self.open("codex:w1")
        self.lead.send("team/w1", "Write it down")
        long = "/" + "a" * 100000
        w1.report(f"Wrote {long} and " + " ".join(f"/missing/{n}.log" for n in range(500)))
        later = datetime.now(timezone.utc) + timedelta(hours=2)
        with patch.object(digest, "STALLED_CAP", 1):
            pack = self.build("@team", ids, now=later)
        report = pack["reports"][0]
        self.assertTrue(report["evidence"][0]["value_truncated"])
        self.assertLessEqual(max(len(e["value"]) for e in report["evidence"]), digest.VALUE_CHARS)
        self.assertLessEqual(max(len(e["resolved"] or "") for e in report["evidence"]), digest.VALUE_CHARS)
        self.assertEqual(len(report["evidence"]), digest.EVIDENCE_CAP)
        self.assertEqual((len(pack["stalled"]), pack["truncated"]["stalled"], pack["counts"]["stalled"]), (1, 3, 4))
        self.assertLess(len(json.dumps(pack)), 60000)

    def test_git_that_cannot_answer_is_unknown_not_clean(self):
        real = digest._git

        def silent_status(folder, *args, **options):
            return (None, "") if args[:1] == ("status",) else real(folder, *args, **options)

        with patch.object(digest, "_git", side_effect=silent_status):
            facts = digest.git_facts(str(self.repo))
        self.assertEqual((facts["dirty"], facts["untracked"]), (None, None))
        text = digest._git_text(facts)
        self.assertIn("status unknown", text)
        self.assertNotIn("clean", text)

    def test_without_git_no_git_runs(self):
        ids = self.team()
        calls, run = [], subprocess.run

        def counting(argv, *args, **options):
            # On Windows git is run by the path PATH gives it (portable.argv).
            if argv and os.path.splitext(os.path.basename(argv[0]))[0].lower() == "git":
                calls.append(argv)
            return run(argv, *args, **options)

        with patch("subprocess.run", side_effect=counting):
            pack = self.build("@team", ids, git=False, live=False)
            self.assertEqual(calls, [])
            self.assertEqual({m["git"] for m in pack["members"]}, {None})
            self.build("@team", ids, live=False)
        self.assertTrue(calls)

    def test_a_blocked_member_waits_on_input_and_stalls_as_blocked(self):
        self.lead.send("team/w2", "Look at this")
        pack = self.build("@team", {"ended_text": ""}, stale_after="1d")
        entry, = pack["stalled"]
        self.assertEqual((entry["ref"], entry["why"]), ("team/w2", "blocked"))
        self.assertTrue(entry["reason"].startswith("blocked (needs-input): waiting on approval"), entry["reason"])
        self.assertNotIn("no activity", entry["reason"])
        self.assertIn(("team/w2", "input"), [(w["waiter"], w["on"]) for w in pack["waiting"]])
        text = digest.render(pack)
        self.assertIn("STALLED (open work; blocked, or quiet > 24h)", text)

    def test_a_branch_merged_into_its_base_and_short_commit_ids(self):
        repo = self.path / "team" / "wt"
        repo.mkdir()
        git(repo, "init", "-q")
        git(repo, "commit", "-q", "--allow-empty", "-m", "A")
        # As spawn --worktree makes them: a branch created from a commit id.
        git(repo, "checkout", "-q", "-b", "member", git(repo, "rev-parse", "HEAD"))
        git(repo, "commit", "-q", "--allow-empty", "-m", "B")
        git(repo, "checkout", "-q", "main")
        git(repo, "commit", "-q", "--allow-empty", "-m", "C")
        git(repo, "checkout", "-q", "member")
        git(repo, "merge", "-q", "--no-edit", "main")
        facts = digest.git_facts(str(repo))
        base = facts["base"]
        # Compared with main, not with the commit it was cut from: main's own commit C is not the branch's.
        self.assertEqual((base["ref"], base["source"], base["ahead"], base["behind"], base["since_fork"]),
                         ("main", "branch_created", 2, 0, 3))
        self.assertIs(facts["merged"], False)
        text = digest._git_text(facts)
        self.assertIn(f"member@{facts['head'][:7]} +2 vs main", text)
        self.assertIsNone(re.search(r"[0-9a-f]{8,}", text), text)
        git(repo, "checkout", "-q", "main")
        git(repo, "merge", "-q", "--no-edit", "member")
        git(repo, "checkout", "-q", "member")
        facts = digest.git_facts(str(repo))
        self.assertIs(facts["merged"], True)
        self.assertIn(" merged ", digest._git_text(facts))

    def test_a_worktree_member_shows_its_worktree_not_the_folder_of_its_report(self):
        from session_dns import charter
        worktree = self.path / "team" / "wt-w2"
        git(self.repo, "worktree", "add", "-q", "-b", "member", str(worktree))
        git(worktree, "commit", "-q", "--allow-empty", "-m", "Work in the worktree")
        # The report names a file in the shared checkout, and the session's latest folder is that file's folder.
        handoffs = self.repo / ".team" / "handoffs"
        handoffs.mkdir(parents=True)
        (handoffs / "w2.md").write_text("handoff\n", encoding="utf-8")
        self.folders["codex:w2"] = handoffs
        # As spawn --worktree records it for the session.
        charter.keep(self.config.db, {"harness": "codex", "native_id": "w2"}, None, None,
                     worktree={"path": str(worktree), "branch": "member"})
        self.open("codex:w2").report(f"Handoff written to {handoffs / 'w2.md'}")
        pack = self.build("@team", {"ended_text": ""})
        members = {entry["ref"]: entry for entry in pack["members"]}
        w2 = members["team/w2"]
        self.assertEqual((w2["cwd"], w2["git"]["branch"]), (str(worktree), "member"))
        self.assertEqual(w2["cwd_source"], "worktree")
        self.assertEqual((members["team/w1"]["cwd"], members["team/w1"]["cwd_source"]), (str(self.repo), "session"))
        report, = [item for item in pack["reports"] if item["from"] == "team/w2"]
        self.assertTrue(report["evidence"][0]["exists"], report["evidence"])
        # A recorded worktree that is gone falls back to the session's folder.
        git(self.repo, "worktree", "remove", "--force", str(worktree))
        w2 = {entry["ref"]: entry for entry in self.build("@team", {"ended_text": ""})["members"]}["team/w2"]
        self.assertEqual((w2["cwd"], w2["cwd_source"]), (str(handoffs), "session"))

    def test_relative_evidence_is_looked_for_where_the_member_is_and_where_it_works(self):
        from session_dns import charter
        worktree = self.path / "team" / "wt-w2"
        git(self.repo, "worktree", "add", "-q", "-b", "member", str(worktree))
        (worktree / "tool").mkdir()
        (worktree / "tool" / "made.py").write_text("x\n", encoding="utf-8")
        handoffs = self.repo / ".team" / "handoffs"
        (handoffs / "notes").mkdir(parents=True)
        (handoffs / "notes" / "done.md").write_text("done\n", encoding="utf-8")
        self.folders["codex:w2"] = handoffs
        charter.keep(self.config.db, {"harness": "codex", "native_id": "w2"}, None, None,
                     worktree={"path": str(worktree), "branch": "member"})
        # One path relative to the session's latest folder, one relative to its worktree, one nowhere.
        self.open("codex:w2").report("See notes/done.md, tool/made.py and gone/lost.md")
        pack = self.build("@team", {"ended_text": ""})
        report, = [item for item in pack["reports"] if item["from"] == "team/w2"]
        found = {item["value"]: (item["exists"], item["resolved"]) for item in report["evidence"]}
        self.assertEqual(found, {"notes/done.md": (True, str(handoffs / "notes" / "done.md")),
                                 "tool/made.py": (True, str(worktree / "tool" / "made.py")),
                                 "gone/lost.md": (False, str(handoffs / "gone" / "lost.md"))})
        self.assertFalse(report["unverified"])

    def test_relative_evidence_from_the_root_of_the_checkout_the_member_sits_in(self):
        from session_dns import charter
        worktree = self.path / "team" / "wt-w2"
        git(self.repo, "worktree", "add", "-q", "-b", "member", str(worktree))
        # Only in the shared checkout, which the worktree member sits in a subfolder of.
        (self.repo / "src" / "x.py").write_text("x = 1\n", encoding="utf-8")
        handoffs = self.repo / ".team" / "handoffs"
        handoffs.mkdir(parents=True)
        self.folders["codex:w2"] = handoffs
        charter.keep(self.config.db, {"harness": "codex", "native_id": "w2"}, None, None,
                     worktree={"path": str(worktree), "branch": "member"})
        self.open("codex:w2").report("Changed src/x.py")
        pack = self.build("@team", {"ended_text": ""})
        report, = [item for item in pack["reports"] if item["from"] == "team/w2"]
        self.assertEqual([(item["value"], item["exists"], item["resolved"]) for item in report["evidence"]],
                         [("src/x.py", True, str(self.repo / "src" / "x.py"))])
        self.assertFalse(report["unverified"])

    def test_a_member_with_no_session_folder_works_in_its_cards_scope(self):
        # No worktree recorded and no folder in the session's record: the first scope it registered.
        self.lead.join("team/w3", "codex:w3", role="worker", scopes=[self.clean])
        for target in ("@team", "team/w3"):
            members = {entry["ref"]: entry for entry in self.build(target, {"ended_text": ""})["members"]}
            w3 = members["team/w3"]
            self.assertEqual((w3["cwd"], w3["cwd_source"], (w3["git"] or {}).get("branch")),
                             (str(self.clean), "card", "main"), target)

    def test_a_card_whose_first_scope_is_gone_falls_back_to_the_next_scope_that_is_a_folder(self):
        # No worktree and no session folder; three scopes on the card, the second a git repository.
        first = self.path / "team" / "first"
        last = self.path / "team" / "last"
        first.mkdir()
        last.mkdir()
        self.lead.join("team/w4", "codex:w4", role="worker", scopes=[first, self.clean, last])
        w4 = {entry["ref"]: entry for entry in self.build("@team", {"ended_text": ""})["members"]}["team/w4"]
        self.assertEqual((w4["cwd"], w4["cwd_source"]), (str(first), "card"))
        first.rmdir()
        for target in ("@team", "team/w4"):
            members = {entry["ref"]: entry for entry in self.build(target, {"ended_text": ""})["members"]}
            w4 = members["team/w4"]
            self.assertEqual((w4["cwd"], w4["cwd_source"], (w4["git"] or {}).get("branch")),
                             (str(self.clean), "card", "main"), target)

    def test_commit_since_window(self):
        facts = digest.git_facts(str(self.repo), since=datetime.now(timezone.utc) - timedelta(days=1))
        self.assertEqual((facts["commits_basis"], facts["commits_total"]), ("since", 2))
        facts = digest.git_facts(str(self.repo), since=datetime.now(timezone.utc) + timedelta(days=1))
        self.assertEqual((facts["commits_basis"], facts["commits"]), ("since", []))
        self.assertEqual(digest.git_facts(str(self.path / "absent")), {"error": "folder not found"})

    def test_cli_digest_is_read_only_and_writes_out(self):
        self.team()
        before = self.ledger()
        out = self.path / "pack" / "digest.json"
        screen = self.path / "pack" / "digest.md"
        os.environ.update({"SESSION_DNS_DB": self.config.db, "SESSION_DNS_HOST": "test", "SESSION_DNS_HOSTS": "",
                           "SESSION_DNS_SESSION_VIEW": str(self.path / "absent"), "HOME": str(self.path),
                           "USERPROFILE": str(self.path),
                           "CODEX_HOME": str(self.path / "codex-home")})

        def run(*args):
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
                status = cli.main(list(args))
            return status, stdout.getvalue()

        status, printed = run("digest", "@team", "--json", "--no-live", "--out", str(out), "--stale-after", "1h")
        self.assertEqual(status, 0)
        pack = json.loads(printed)
        self.assertEqual((pack["stale_after_seconds"], pack["options"]["live"]), (3600, False))
        self.assertEqual(json.loads(out.read_text(encoding="utf-8"))["counts"], pack["counts"])
        status, printed = run("digest", "team/w1", "--no-live", "--no-git", "--out", str(screen))
        self.assertEqual(status, 0)
        self.assertTrue(printed.startswith("digest team/w1 · "))
        self.assertTrue(screen.read_text(encoding="utf-8").startswith("digest team/w1 · "))
        self.staffed()
        status, printed = run("digest", "@team", "--file", "board")
        self.assertEqual((status, printed), (0, "# Board\n- w1: parser\n"))
        status, printed = run("digest", "@team", "--file", "log")
        self.assertEqual((status, printed), (0, ""))
        status, printed = run("digest", "@team", "--file", "report", "--json")
        self.assertEqual((status, json.loads(printed)["exists"], json.loads(printed)["at"]), (0, False, None))
        status, printed = run("digest", "@team", "--json", "--since", "soon")
        self.assertEqual((status, json.loads(printed)["error"]["code"]), (1, "invalid_since"))
        self.assertEqual(self.ledger(), before)


if __name__ == "__main__":
    unittest.main()
