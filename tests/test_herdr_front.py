import contextlib
import io
import json
import os
import shlex
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_hosts import HostCase  # noqa: E402
from test_opening import git, repository  # noqa: E402

from session_dns import cli  # noqa: E402
from session_dns.config import Config  # noqa: E402
from session_dns.hosts import herdr_front  # noqa: E402
from session_dns.models import Error  # noqa: E402
from session_dns.service import Service  # noqa: E402

# A fake herdr that keeps workspaces, tabs and agents in its state file, so spawn can be followed end to end.
FAKE_HERDR = '''
import json, sys
from pathlib import Path
here = Path(__file__).resolve().parent
path = here / "herdr-state.json"
state = json.loads(path.read_text())
argv = sys.argv[1:]
with open(here / "herdr-calls.jsonl", "a") as log:
    log.write(json.dumps(argv) + "\\n")
session = None
if argv[:1] == ["--session"]:
    session, argv = argv[1], argv[2:]
def out(kind, **result):
    print(json.dumps({"id": "cli", "result": {"type": kind, **result}}))
def fail(code):
    print(json.dumps({"error": {"code": code, "message": code}, "id": "cli"}))
    sys.exit(1)
def save():
    path.write_text(json.dumps(state))
def option(name):
    return argv[argv.index(name) + 1] if name in argv else None
workspaces = state.setdefault("workspaces", [])
agents = state.setdefault("agents", {}).setdefault(session or "main", [])
if argv == ["session", "list", "--json"]:
    print(json.dumps({"sessions": state["sessions"]}))
elif argv == ["api", "snapshot"]:
    out("snapshot", snapshot={"agents": agents, "panes": []})
elif argv == ["workspace", "list"]:
    out("workspace_list", workspaces=workspaces)
elif argv[:2] in (["workspace", "create"], ["tab", "create"]):
    if state.get("create_error"):
        fail(state["create_error"])
    state["next"] = state.get("next", 0) + 1
    if argv[0] == "workspace":
        workspace = f"w{state['next']}"
        workspaces.append({"workspace_id": workspace, "label": option("--label")})
        label = "1"
    else:
        workspace, label = option("--workspace"), option("--label")
    tab, pane = f"{workspace}:t{state['next']}", f"{workspace}:p{state['next']}"
    save()
    out(argv[0] + "_created", tab={"tab_id": tab, "label": label}, root_pane={"pane_id": pane, "tab_id": tab})
elif argv[:2] in (["tab", "rename"], ["tab", "close"]):
    out("ok")
elif argv[:2] == ["agent", "start"]:
    errors = state.get("start_errors") or []
    if errors:
        state["start_errors"] = errors[1:]
        save()
        fail(errors[0])
    native = argv[argv.index("--") + 1:]
    agents.append({"name": argv[2], "pane_id": option("--pane"), "agent": option("--kind"), "agent_status": "idle",
                   "agent_session": None, "argv": native})
    save()
    out("agent_started", agent=agents[-1])
elif argv[:2] == ["agent", "get"]:
    found = [item for item in agents if item["name"] == argv[2]]
    if not found:
        fail("agent_not_found")
    # Claude Code reports its ID as it starts; Codex once its first turn starts.
    if state.get("report_session", True) and (found[0]["argv"][:1] == ["--session-id"] or
                                              (found[0]["argv"][:1] == ["resume"] and found[0].get("prompted"))):
        found[0]["agent_session"] = {"agent": found[0]["agent"], "kind": "id", "source": "herdr:" + found[0]["agent"],
                                     "value": found[0]["argv"][1]}
        save()
    out("agent_info", agent=found[0])
elif argv[:2] == ["agent", "prompt"]:
    for item in agents:
        if item["pane_id"] == argv[2]:
            item["prompted"] = True
    save()
    out("agent_prompt")
elif argv[:2] == ["pane", "report-metadata"]:
    out("ok")
else:
    fail("unknown_command")
'''

THREAD = "0190aaaa-bbbb-7ccc-8ddd-eeeeeeeeeeee"
# A fake codex-bridge: new creates THREAD, send queues.
FAKE_BRIDGE = '''
import json, sys
from pathlib import Path
argv = sys.argv[1:]
with open(Path(__file__).resolve().parent / "bridge-calls.jsonl", "a") as log:
    log.write(json.dumps(argv) + "\\n")
if argv[0] == "new":
    print(json.dumps({"status": "created", "threadId": "%s", "delivery": "app-server"}))
else:
    sys.stdin.read()
    print(json.dumps({"status": "queued", "threadId": argv[1], "queue_id": "q1", "clientUserMessageId": "c1",
                      "delivery": "app-server"}))
''' % THREAD
# A fake codex-bridge whose new creates THREAD and then times out naming it.
FAKE_BRIDGE_NAMING_TIMEOUT = '''
import json, sys
print(json.dumps({"threadId": "%s", "status": "timed_out", "delivery": "app-server",
                  "error": "Timed out waiting for Codex", "unconfirmed": "thread/name/set"}))
sys.exit(1)
''' % THREAD
# A fake codex CLI whose app-server listens on the unix socket it is given until it is stopped.
FAKE_CODEX = '''
import json, socket, sys, time
from pathlib import Path
argv = sys.argv[1:]
with open(Path(__file__).resolve().parent / "codex-calls.jsonl", "a") as log:
    log.write(json.dumps(argv) + "\\n")
server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
server.bind(argv[argv.index("--listen") + 1].removeprefix("unix://"))
server.listen(4)
while True:
    time.sleep(1)
'''


def _nodes(roots):
    """Tree nodes by ref."""
    found = {}
    for node in roots:
        found[node.get("ref")] = node
        found.update(_nodes(node.get("children") or []))
    return found


@unittest.skipIf(os.name == "nt", "herdr does not run on Windows, and spawn --front is refused there "
                 "(test_windows checks the refusal)")
class HerdrFrontTests(HostCase):
    def setUp(self):
        super().setUp()
        self.herdr = self.executable("herdr", FAKE_HERDR)
        self.config = Config(str(self.path / "db"), "test", "/missing/view", "/missing/bridge", "/missing/sock",
                             herdr=self.herdr, hosts="herdr")
        self.state("herdr", sessions=[{"name": "main", "running": True, "default": True},
                                      {"name": "scratch", "running": True, "default": False},
                                      {"name": "stopped", "running": False}])
        for name, value in (("_SETTLE", 0), ("_SHELL_POLL", 0), ("_SESSION_WAIT", 0.5)):
            patcher = patch.object(herdr_front, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.lead = Service(self.config, self_ref="agy:lead")
        self.addCleanup(self.lead.close)
        self.lead.adapters["agy"] = MagicMock(supports_send=True)
        self.lead.group_create("room", [self.path])
        self.lead.join("room/lead")

    def herdr_state(self):
        return json.loads((self.path / "herdr-state.json").read_text())

    def update(self, **values):
        self.state("herdr", **{**self.herdr_state(), **values})

    def test_spawn_opens_a_pane_registers_the_chosen_id_and_notifies_through_herdr(self):
        result = self.lead.spawn("room/pair", harness="claude", model="haiku", effort="low", cwd=str(self.path),
                                 prompt="Fix the test.", notify=False, front="herdr")
        calls = self.calls("herdr")
        member = result["member"]
        self.assertEqual(result["front"], {"host": "herdr", "session": "main", "pane_id": "w1:p1", "tab_id": "w1:t1",
                                           "agent_status": "idle", "agent": result["front"]["agent"],
                                           "session_reported": True})
        self.assertRegex(result["front"]["agent"], r"^room-pair-[0-9a-f]{4}$")
        # One workspace for the room, without focus, its tab named after the alias.
        create = next(argv for argv in calls if argv[2:4] == ["workspace", "create"])
        self.assertEqual(create[:10], ["--session", "main", "workspace", "create", "--cwd", str(self.path),
                                       "--label", "room", "--no-focus", "--env"])
        self.assertIn("CODEX_THREAD_ID=", create)
        self.assertIn(["--session", "main", "tab", "rename", "w1:t1", "pair"], calls)
        start = next(argv for argv in calls if argv[2:4] == ["agent", "start"])
        native = start[start.index("--") + 1:]
        self.assertEqual(native, ["--session-id", member["native_id"], "--model", "haiku", "--effort", "low",
                                  "-n", "room/pair"])
        self.assertEqual(start[5:9], ["--kind", "claude", "--pane", "w1:p1"])
        self.assertFalse(any("focus" in arg and arg != "--no-focus" for argv in calls for arg in argv))
        # The first task is stored mail with its header; the notice is typed into the new pane.
        self.assertEqual((member["harness"], result["dispatch"]["delivery_status"]), ("claude", "queued"))
        self.assertEqual(result["dispatch"]["notice"]["route"], "host:herdr")
        prompt = next(argv for argv in calls if argv[2:4] == ["agent", "prompt"])
        # The notice waits until Herdr shows the session ID, which its Claude Code hook reports once input works.
        self.assertLess(calls.index(next(argv for argv in calls if argv[2:4] == ["agent", "get"])),
                        calls.index(prompt))
        self.assertEqual(prompt[:5], ["--session", "main", "agent", "prompt", "w1:p1"])
        # No headless turn runner owns it, and the pane is its recorded location.
        self.assertFalse((self.path / "claude" / f"{member['native_id']}.json").exists())
        claude = self.lead.adapters["claude"]
        self.assertFalse(claude.session_supports(member["native_id"], "send"))
        tree = self.lead.tree("@room")
        shown = json.dumps(tree)
        self.assertIn("herdr w1:p1", shown)
        # A second member of the room gets a tab in the same workspace; another Herdr session can be named.
        second = self.lead.spawn("room/other", harness="claude", cwd=str(self.path), notify=False, front="herdr",
                                 herdr_session="scratch")
        self.assertEqual((second["front"]["session"], second["front"]["pane_id"]), ("scratch", "w1:p2"))
        tab = next(argv for argv in self.calls("herdr") if argv[2:4] == ["tab", "create"])
        self.assertEqual(tab[:11], ["--session", "scratch", "tab", "create", "--workspace", "w1", "--cwd",
                                    str(self.path), "--label", "other", "--no-focus"])

    def test_harnesses_without_a_known_id_and_missing_sessions_are_refused_before_anything_is_created(self):
        self.calls("herdr")
        for harness in ("agy",):
            with self.assertRaises(Error) as ctx:
                self.lead.spawn(f"room/{harness}", harness=harness, cwd=str(self.path), prompt="x", front="herdr")
            self.assertEqual(ctx.exception.code, "unsupported_front")
        self.assertEqual(self.calls("herdr"), [])
        for session in ("stopped", "absent"):
            with self.assertRaises(Error) as ctx:
                self.lead.spawn("room/x", harness="claude", cwd=str(self.path), front="herdr", herdr_session=session)
            self.assertEqual(ctx.exception.code, "front_unavailable")
        without = Service(Config(str(self.path / "db"), "test", "/missing/view", "/missing/bridge", "/missing/sock",
                                 herdr=self.herdr, hosts=""), self_ref="agy:lead")
        self.addCleanup(without.close)
        with self.assertRaises(Error) as ctx:
            without.spawn("room/x", harness="claude", cwd=str(self.path), front="herdr")
        self.assertEqual(ctx.exception.code, "front_unavailable")
        self.assertEqual([m["alias"] for m in self.lead.group_show("room")["members"]], ["lead"])
        self.assertFalse(any(argv[2:3] in (["workspace"], ["tab"], ["agent"]) and argv[3] != "list"
                             for argv in self.calls("herdr")))

    def test_a_blocked_start_names_the_pane_and_registers_nothing(self):
        self.update(start_errors=["agent_pane_busy", "agent_not_ready"])
        with self.assertRaises(Error) as ctx:
            self.lead.spawn("room/pair", harness="claude", cwd=str(self.path), prompt="x", front="herdr")
        error = ctx.exception
        self.assertEqual((error.code, error.details["pane_id"], error.details["herdr_session"]),
                         ("front_not_ready", "w1:p1", "main"))
        self.assertIn("w1:p1", error.message)
        self.assertEqual(len([argv for argv in self.calls("herdr") if argv[2:4] == ["agent", "start"]]), 2)
        show = self.lead.group_show("room")
        self.assertEqual([m["alias"] for m in show["members"]], ["lead"])
        self.assertFalse(show.get("reservations"))
        # The alias is free again.
        self.assertEqual(self.lead.spawn("room/pair", harness="claude", cwd=str(self.path), notify=False,
                                         front="herdr")["spawn"], "created")

    def test_without_a_reported_id_the_notice_goes_after_the_wait(self):
        self.update(report_session=False)
        result = self.lead.spawn("room/pair", harness="claude", cwd=str(self.path), prompt="x", notify=False,
                                 front="herdr")
        self.assertFalse(result["front"]["session_reported"])
        self.assertEqual(result["dispatch"]["notice"]["route"], "host:herdr")

    def test_codex_thread_is_created_first_resumed_in_a_pane_and_mailed_through_it_until_the_pane_closes(self):
        os.environ["PATH"] = f"{self.path}{os.pathsep}{os.environ.get('PATH', '')}"
        self.executable("codex", FAKE_CODEX)
        codex = self.lead.adapters["codex"]
        codex.executable = self.executable("codex-bridge", FAKE_BRIDGE)
        result = self.lead.spawn("room/cx", harness="codex", model="m1", effort="low", cwd=str(self.path),
                                 prompt="Fix the test.", notify=False, front="herdr")
        member = result["member"]
        self.assertEqual((member["harness"], member["native_id"]), ("codex", THREAD))
        # The thread comes from a private App Server of the codex CLI, which is gone once it is created.
        [new] = self.calls("bridge")
        self.assertEqual(new[:7], ["new", "--cwd", str(self.path), "--model=m1", "--effort=low", "--name", "room/cx"])
        socket = new[new.index("--socket") + 1]
        self.assertEqual(self.calls("codex"), [["app-server", "--listen", f"unix://{socket}"]])
        self.assertFalse(Path(socket).parent.exists())
        # The pane resumes it with the CLI's own App Server, so the daemon never holds it.
        calls = self.calls("herdr")
        start = next(argv for argv in calls if argv[2:4] == ["agent", "start"])
        self.assertEqual(start[5:9], ["--kind", "codex", "--pane", "w1:p1"])
        self.assertEqual(start[start.index("--") + 1:], ["resume", THREAD, "--no-daemon", "-m", "m1",
                                                         "-c", "model_reasoning_effort=low"])
        # Herdr learns a Codex session's ID when its first turn starts: the notice goes first, then spawn looks.
        prompt = next(argv for argv in calls if argv[2:4] == ["agent", "prompt"])
        self.assertFalse(any(argv[2:4] == ["agent", "get"] for argv in calls[:calls.index(prompt)]))
        self.assertTrue(result["front"]["session_reported"])
        self.assertEqual((result["dispatch"]["form"], result["dispatch"]["notice"]["route"]), ("wake", "host:herdr"))
        recorded = json.loads(self.lead.store.db.execute("SELECT data FROM locations WHERE native_id=?",
                                                         (THREAD,)).fetchone()["data"])
        self.assertEqual(recorded, {"opened": True, "pane_id": "w1:p1", "session": "main"})
        # Later mail is stored and announced in the pane: no turn through the adapter.
        later = self.lead.send("room/cx", "One more thing.")
        self.assertEqual(later["form"], "wake")
        self.assertEqual(self.calls("bridge"), [])
        # The session's own commands in that pane keep the mark; in another pane it is gone.
        for pane, kept in (("w1:p1", True), ("w9:p9", False)):
            with patch.dict(os.environ, {"CODEX_THREAD_ID": THREAD, "HERDR_PANE_ID": pane, "HERDR_SESSION": "main"}):
                inside = Service(self.config)
                inside.group_list()
                inside.close()
            data = json.loads(self.lead.store.db.execute("SELECT data FROM locations WHERE native_id=?",
                                                         (THREAD,)).fetchone()["data"])
            self.assertEqual(data.get("opened"), True if kept else None)
            if kept:
                self.assertEqual(data["pane_id"], "w1:p1")
        with self.lead.store.write() as db:
            db.execute("UPDATE locations SET data=? WHERE native_id=?", (json.dumps(recorded), THREAD))
        # The daemon has not loaded a thread the pane's CLI holds; tree --live shows what the pane shows.
        with patch.object(codex, "probe", return_value={"state": "offline", "source": "codex.app-server"}):
            nodes = _nodes(self.lead.tree("@room", live=True)["roots"])
        self.assertEqual((nodes["room/cx"]["state"], nodes["room/cx"]["source"]), ("live:idle", "herdr"))
        # The pane closed: an ordinary Codex thread again, whose mail is a turn the adapter queues.
        self.update(agents={})
        reader = Service(self.config, self_ref=f"codex:{THREAD}")
        self.addCleanup(reader.close)
        self.assertEqual(len(reader.check()["messages"]), 2)
        self.assertEqual(self.lead.send("room/cx", "After the pane.")["form"], "inline")
        self.assertEqual([argv[:2] for argv in self.calls("bridge")], [["send", THREAD]])

    def test_codex_thread_creation_failure_opens_nothing(self):
        codex = self.lead.adapters["codex"]
        codex.create = MagicMock(side_effect=Error("bridge_unavailable", "The codex CLI is not on PATH."))
        self.calls("herdr")
        with self.assertRaises(Error) as ctx:
            self.lead.spawn("room/cx", harness="codex", cwd=str(self.path), prompt="x", front="herdr")
        self.assertEqual(ctx.exception.code, "front_failed")
        self.assertFalse(any(argv[2:3] in (["workspace"], ["tab"], ["agent"]) and argv[3] != "list"
                             for argv in self.calls("herdr")))
        show = self.lead.group_show("room")
        self.assertEqual([m["alias"] for m in show["members"]], ["lead"])
        self.assertFalse(show.get("reservations"))

    def worktree_repository(self):
        """A repository with a tracked subfolder pkg inside the room's scope; returns its folder."""
        os.environ["GIT_CEILING_DIRECTORIES"] = str(self.path)
        root = repository(self.path / "repo")
        (root / "pkg").mkdir()
        (root / "pkg" / "x.txt").write_text("x\n", encoding="utf-8")
        git(root, "add", "pkg")
        git(root, "commit", "-q", "-m", "pkg")
        return root

    def claim(self, claim):
        """Run the commands a failed spawn printed to claim its session, as a shell would."""
        os.environ.update({"SESSION_DNS_DB": self.config.db, "SESSION_DNS_HOST": "test", "SESSION_DNS_HOSTS": "",
                           "HOME": str(self.path), "USERPROFILE": str(self.path),
                           "CODEX_HOME": str(self.path / "codex-home")})
        for command in claim:
            argv = shlex.split(command)
            self.assertEqual(argv[0], "session-dns")
            errors = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(errors):
                self.assertEqual(cli.main(argv[1:]), 0, errors.getvalue())

    def assert_claimed(self, place):
        """The thread is the member room/cx, scoped to pkg in its worktree, and the scope check finds it there."""
        member = next(m for m in self.lead.group_show("room")["members"] if m["alias"] == "cx")
        self.assertEqual((member["native_id"], member["role"], member["scopes"]),
                         (THREAD, "worker", [str(place / "pkg")]))
        claimed = Service(self.config, self_ref=f"codex:{THREAD}")
        self.addCleanup(claimed.close)
        self.assertEqual(claimed.check_scope(paths=[str(place / "pkg" / "new.py")])["verdict"], "match")

    def test_a_codex_thread_whose_pane_herdr_cannot_make_keeps_its_worktree_for_join(self):
        # The thread exists before Herdr makes the pane: it was started, so its worktree and branch stay, named.
        root = self.worktree_repository()
        place = self.path / "repo.worktrees" / "room-cx"
        codex = self.lead.adapters["codex"]
        codex.create = MagicMock(return_value={"status": "created", "threadId": THREAD})
        self.lead.join("room/cx", "codex:0190aaaa-bbbb-7ccc-8ddd-000000000000", role="worker")
        self.update(create_error="workspace_create_failed")
        with self.assertRaises(Error) as ctx:
            self.lead.spawn("room/cx", harness="codex", cwd=str(root / "pkg"), scopes=[str(root / "pkg")],
                            role="worker", worktree=True, replace=True, prompt="x", notify=False, front="herdr")
        error = ctx.exception
        self.assertEqual((error.code, error.details["native"]), ("front_failed", f"codex:{THREAD}"))
        self.assertEqual((error.details["worktree_kept"], error.details["branch_kept"]), (str(place), "room/cx"))
        self.assertEqual(codex.create.call_args.args[0], str(place / "pkg"))
        self.assertTrue(place.is_dir())
        self.assertEqual(git(root, "rev-parse", "refs/heads/room/cx"), git(root, "rev-parse", "HEAD"))
        self.assertFalse(self.lead.group_show("room").get("reservations"))
        # The join printed asks for what the spawn asked: role, the scope moved into the worktree, --replace.
        [join] = error.details["claim"]
        self.assertIn(join, error.message)
        self.assertEqual(shlex.split(join), ["session-dns", "join", "room/cx", f"codex:{THREAD}", "--role", "worker",
                                             "--scope", str(place / "pkg"), "--replace", "--parent", "room/lead"])
        self.claim(error.details["claim"])
        self.assert_claimed(place)

    def test_a_codex_thread_the_bridge_made_before_a_step_timed_out_keeps_its_worktree(self):
        # The bridge returns the thread, then times out naming it: the start receipt is passed on, as without Herdr.
        os.environ["PATH"] = f"{self.path}{os.pathsep}{os.environ.get('PATH', '')}"
        self.executable("codex", FAKE_CODEX)
        codex = self.lead.adapters["codex"]
        codex.executable = self.executable("codex-bridge", FAKE_BRIDGE_NAMING_TIMEOUT)
        root = self.worktree_repository()
        place = self.path / "repo.worktrees" / "room-cx"
        self.calls("herdr")
        with self.assertRaises(Error) as ctx:
            self.lead.spawn("room/cx", harness="codex", cwd=str(root / "pkg"), scopes=[str(root / "pkg")],
                            role="worker", worktree=True, prompt="x", notify=False, front="herdr")
        error = ctx.exception
        self.assertEqual((error.code, error.details["native"], error.details["receipt"]["threadId"]),
                         ("front_failed", f"codex:{THREAD}", THREAD))
        self.assertEqual((error.details["worktree_kept"], error.details["branch_kept"]), (str(place), "room/cx"))
        self.assertTrue(place.is_dir())
        self.assertEqual(git(root, "rev-parse", "refs/heads/room/cx"), git(root, "rev-parse", "HEAD"))
        # No pane was opened. The reservation stays, as for an unconfirmed start; the claim releases it first.
        self.assertFalse(any(argv[2:3] in (["workspace"], ["tab"], ["agent"]) and argv[3] != "list"
                             for argv in self.calls("herdr")))
        self.assertEqual([item["alias"] for item in self.lead.group_show("room")["reservations"]], ["cx"])
        cancel, join = error.details["claim"]
        self.assertEqual(shlex.split(cancel), ["session-dns", "spawn-cancel", "room/cx", "--token",
                                               error.details["reservation"]])
        self.assertIn(f"{cancel} && {join}", error.message)
        self.claim(error.details["claim"])
        self.assert_claimed(place)

    def test_cli_options(self):
        with patch.object(sys, "stderr"):
            self.assertEqual(cli.main(["spawn", "room/x", "--harness", "claude", "--herdr-session", "main"]), 2)
            self.assertEqual(cli.main(["spawn", "room/x", "--front", "tmux"]), 2)


if __name__ == "__main__":
    unittest.main()
