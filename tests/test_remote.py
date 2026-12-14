import dataclasses
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import ANY, MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from session_dns import portable  # noqa: E402

from session_dns import remote
from session_dns.config import Config
from session_dns.models import Error
from session_dns.service import Service, _backoff, _helper

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_claude import write_dialogue  # noqa: E402
from test_hosts import FAKE_HERDR, agent  # noqa: E402
from test_herdr_front import FAKE_HERDR as FRONT_HERDR  # noqa: E402
from test_opening import git, repository  # noqa: E402

CLI = [sys.executable, str(ROOT / "bin/session-dns")]
IDENTITY = ("CODEX_THREAD_ID", "DSH_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID", "CLAUDE_CODE_SESSION_ID",
            "HERDR_PANE_ID", "HERDR_WORKSPACE_ID", "HERDR_TAB_ID", "HERDR_SESSION", "ORCA_TERMINAL_HANDLE",
            "ORCA_PANE_KEY", "ORCA_WORKTREE_ID", "CLAUDE_CODE_MESSAGING_SOCKET")
NOTICE = "[session-dns] {count} new message(s) from {sender}. Run `session-dns check` to read and handle them."

# Stands in for ssh: runs the remote command locally in the environment of another "machine".
FAKE_SSH = '''
import json, os, subprocess, sys, time
from pathlib import Path
here = Path(__file__).resolve().parent
machines = json.loads((here / "ssh-machines.json").read_text())
args = sys.argv[1:]
with open(here / "ssh-calls.jsonl", "a") as log:
    log.write(json.dumps(args) + "\\n")
while args[:1] == ["-o"]:
    args = args[2:]
dest, separator, command = args[0], args[1], " ".join(args[2:])
assert separator == "--", args
machine = machines.get(dest)
if machine is None or machine.get("down"):
    print(f"ssh: connect to host {dest} port 22: Connection refused", file=sys.stderr)
    sys.exit(255)
env = {k: v for k, v in os.environ.items() if k not in IDENTITY}
env.update(machine["env"])
code = subprocess.run(["/bin/sh", "-c", command], env=env).returncode
if machine.get("hang"):
    time.sleep(machine["hang"])
sys.exit(code)
'''

# The other machine's DSH bridge: accepts queue requests and reports the state written in a file.
FAKE_DSH = '''
import json, sys
from pathlib import Path
here = Path(__file__).resolve().parent
if sys.argv[1] == "send":
    sys.stdin.read()
    print(json.dumps({"status": "queued", "sessionId": sys.argv[2], "requestId": "req-1"}))
elif sys.argv[1] == "new":
    count = here / "dsh-created"
    number = int(count.read_text()) + 1 if count.exists() else 1
    count.write_text(str(number))
    print(json.dumps({"status": "created", "sessionId": f"session-new-{number}"}))
else:
    state = (here / "dsh-state").read_text().strip() if (here / "dsh-state").exists() else "live:running"
    print(json.dumps({"sessionId": sys.argv[2], "state": state, "reason": "fixture"}))
'''


@unittest.skipIf(os.name == "nt", "the fake ssh runs the remote command line with /bin/sh, the shell a remote "
                 "machine would use; Windows has none to run it with")
class RemoteCase(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        for name in IDENTITY:
            os.environ.pop(name, None)
        parent = Path(os.environ.get("TMPDIR") or ROOT / "tmp")
        parent.mkdir(exist_ok=True)
        scratch = tempfile.TemporaryDirectory(dir=parent)
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name).resolve()
        (self.path / "work").mkdir()
        self.ssh = self.executable("ssh", FAKE_SSH.replace("IDENTITY", repr(IDENTITY)))
        self.command = " ".join(shlex.quote(part) for part in CLI)
        self.beta_env = {
            "SESSION_DNS_DB": str(self.path / "beta.sqlite3"), "SESSION_DNS_HOST": "beta-host",
            "SESSION_DNS_HOSTS": "", "SESSION_DNS_SSH": self.ssh, "SESSION_DNS_HELPER_INTERVAL": "0.2",
            "SESSION_DNS_DSH_BRIDGE": self.executable("dsh-bridge", FAKE_DSH),
            "SESSION_DNS_SESSION_VIEW": str(self.path / "absent-view"), "PYTHONDONTWRITEBYTECODE": "1",
        }
        self.alpha_env = {**self.beta_env, "SESSION_DNS_DB": str(self.path / "alpha.sqlite3"),
                          "SESSION_DNS_HOST": "alpha-host"}
        self.machines({})
        config = Config(str(self.path / "alpha.sqlite3"), "alpha-host", str(self.path / "absent-view"),
                        "/missing/bridge", "/missing/sock")
        self.config = dataclasses.replace(config, hosts="", ssh=self.ssh)
        self.bridge = MagicMock(supports_send=True, supports_probe=True)
        self.bridge.send.return_value = {"status": "queued", "queue_id": "q", "clientUserMessageId": "m"}
        self.lead = self.service("dsh:session-lead")
        self.lead.group_create("home", [self.path / "work"])
        self.lead.join("home/lead")
        self.beta("group", "create", "room", "--scope", self.path / "work")
        self.beta("join", "room/worker", "dsh:session-worker")
        self.lead.machine_add("beta", "beta-dest", self.command)

    def executable(self, name, source):
        path = self.path / name
        path.write_text(f"#!{sys.executable}\n{source}", encoding="utf-8")
        path.chmod(0o700)
        return str(path)

    def machines(self, overrides):
        machines = {"beta-dest": {"env": self.beta_env}, "alpha-dest": {"env": self.alpha_env}}
        for dest, values in overrides.items():
            machines[dest] = {**machines.get(dest, {"env": self.beta_env}), **values}
        (self.path / "ssh-machines.json").write_text(json.dumps(machines), encoding="utf-8")

    def ssh_calls(self):
        path = self.path / "ssh-calls.jsonl"
        lines = path.read_text().splitlines() if path.exists() else []
        path.unlink(missing_ok=True)
        return [json.loads(line) for line in lines]

    def service(self, caller):
        service = Service(self.config, self_ref=caller)
        service.adapters["dsh"] = self.bridge
        self.addCleanup(service.close)
        return service

    def beta(self, *args, identity=None, stdin=None, expected=0, extra=None):
        """Run session-dns on the other machine, as one of its sessions when identity is given."""
        env = {k: v for k, v in os.environ.items() if k not in IDENTITY}
        env.update(self.beta_env, **(extra or {}))
        if identity:
            env["DSH_SESSION_ID"] = identity
        done = subprocess.run([*CLI, *map(str, args), "--json"], env=env, input=stdin, encoding="utf-8",
                              capture_output=True, timeout=30, check=False)
        self.assertEqual(done.returncode, expected, (args, done.stdout, done.stderr))
        return json.loads(done.stdout)

    def alpha_cli(self, *args, expected=0):
        env = {k: v for k, v in os.environ.items() if k not in IDENTITY}
        env.update(self.alpha_env)
        done = subprocess.run([*CLI, *map(str, args)], env=env, encoding="utf-8", capture_output=True, timeout=30,
                              check=False)
        self.assertEqual(done.returncode, expected, (args, done.stdout, done.stderr))
        return done

    def error(self, code, method, *args, **kwargs):
        with self.assertRaises(Error) as ctx:
            method(*args, **kwargs)
        self.assertEqual(ctx.exception.code, code, ctx.exception.message)
        return ctx.exception


class MachineTests(RemoteCase):
    def test_machine_add_check_list_and_remove(self):
        for name in ("Beta", "codex", "self", "-x", "a" * 64):
            self.error("invalid_name", self.lead.machine_add, name, "dest")
        self.error("invalid_argument", self.lead.machine_add, "gamma", "-oProxyCommand=x")
        self.error("invalid_argument", self.lead.machine_add, "gamma", "two words")
        self.error("machine_exists", self.lead.machine_add, "beta", "beta-dest")
        self.ssh_calls()

        checked = self.lead.machine_check("beta")
        self.assertEqual((checked["reachable"], checked["remote_host"], checked["schema"], checked["missing"]),
                         (True, "beta-host", 4, []))
        self.assertEqual(self.ssh_calls(), [["-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "beta-dest", "--",
                                             f"{self.command} version --json"]])
        self.assertEqual(self.lead.machine_list()["machines"][0]["remote_host"], "beta-host")

        # A build from before this round has no version command.
        old = self.executable("old-session-dns", "import sys\nprint('usage: session-dns', file=sys.stderr)\n"
                                                  "sys.exit(2)\n")
        self.lead.machine_add("old", "beta-dest", old)
        self.assertEqual(self.lead.machine_check("old")["missing"], ["remote-send", "outbox", "remote-spawn"])
        self.lead.machine_add("bare", "beta-dest", str(self.path / "absent" / "session-dns"))
        self.error("remote_command_missing", self.lead.machine_check, "bare")
        self.lead.machine_add("down", "down-dest")
        error = self.error("machine_unreachable", self.lead.machine_check, "down")
        self.assertEqual(error.message, "ssh: connect to host down-dest port 22: Connection refused")

        self.assertEqual([m["name"] for m in self.lead.machine_list()["machines"]], ["bare", "beta", "down", "old"])
        self.assertEqual(self.lead.machine_remove("old")["removed"]["name"], "old")
        self.error("machine_not_found", self.lead.machine_remove, "old")
        self.error("machine_not_found", self.lead.machine_check, "old")


class MailTests(RemoteCase):
    def test_send_out_reply_through_the_outbox_sync_and_reply_back(self):
        sent = self.lead.send("beta:room/worker", "please review", form="wake", notify=False)
        self.assertEqual((sent["form"], sent["delivery_status"], sent["target_machine"], sent["target_ref"]),
                         ("remote", "queued", "beta", "room/worker"))
        self.assertEqual((sent["target_harness"], sent["target_native_id"]), ("dsh", "session-worker"))
        self.assertEqual(self.lead.machine_list()["machines"][0]["remote_host"], "beta-host")
        call = self.ssh_calls()[-1]
        self.assertIn("--from-host alpha-host --from dsh:session-lead --from-dispatch", call[-1])
        self.assertIn("--from-label home/lead", call[-1])
        self.assertNotIn("please review", call[-1])  # The body travels on stdin.

        # The other machine stores it like local mail from a foreign identity.
        message, = self.beta("check", identity="session-worker")["messages"]
        self.assertEqual((message["from"], message["body"], message["kind"]), ("alpha-host:dsh:session-lead",
                                                                               "please review", "task"))
        self.assertEqual(message["remote_dispatch_id"], sent["dispatch_id"])
        self.assertEqual(message["reply_command"], f"session-dns reply {message['id']} '<text>'")
        self.assertEqual(sent["remote_dispatch_id"], message["id"])

        # Its reply cannot reach this machine, so it waits in the outbox until this side fetches it.
        reply = self.beta("reply", message["id"], "looks good", identity="session-worker")
        self.assertEqual((reply["form"], reply["delivery_status"], reply["target_host"]),
                         ("outbox", "stored", "alpha-host"))
        waiting, = self.beta("outbox", "--for-host", "alpha-host")["messages"]
        self.assertEqual((waiting["to"], waiting["from"], waiting["from_identity"], waiting["reply_to"]),
                         ("dsh:session-lead", "room/worker", "dsh:session-worker", message["id"]))

        # Importing twice is a no-op: one pull without acknowledging, then a sync.
        beta = self.lead._machine("beta")
        first = self.lead._pull(beta)
        self.assertEqual((len(first["imported"]), first["ack"]), (1, [waiting["id"]]))
        synced = self.lead.sync()
        self.assertEqual(synced["machines"], [{"machine": "beta", "imported": [], "duplicates": 1, "errors": []}])
        self.assertEqual(self.beta("outbox", "--for-host", "alpha-host")["messages"], [])
        self.assertEqual(self.beta("inbox", "--sent", identity="session-worker")["messages"][0]["delivery_status"],
                         "fetched")
        self.assertEqual(self.lead.sync()["machines"][0]["imported"], [])
        self.bridge.send.assert_called_once_with("session-lead", NOTICE.format(count=1, sender="beta:room/worker"),
                                                 routing_fd=ANY)

        imported, = self.lead.check()["messages"]
        self.assertEqual((imported["kind"], imported["from"], imported["body"], imported["reply_to"]),
                         ("reply", "beta:room/worker", "looks good", sent["dispatch_id"]))

        # A reply to imported mail goes back through ssh and names the message it answers there.
        back = self.lead.reply(imported["id"], "thanks, merging")
        self.assertEqual((back["form"], back["kind"], back["delivery_status"]), ("remote", "reply", "queued"))
        # Short mail to a session with an empty mailbox is queued inline, so inbox rather than check shows it.
        answer = self.beta("inbox", identity="session-worker")["messages"][0]
        self.assertEqual((answer["kind"], answer["form"], answer["reply_to"], answer["body"]),
                         ("reply", "inline", reply["dispatch_id"], "thanks, merging"))

        # Where the origin host is a registered machine, mail from it is labelled MACHINE:alias, and replies
        # go there directly instead of waiting in the outbox.
        self.beta("machine", "add", "home", "--ssh", "alpha-dest", "--command", self.command)
        self.assertEqual(self.beta("machine", "check", "home")["remote_host"], "alpha-host")
        self.assertEqual(self.beta("inbox", "--all", identity="session-worker")["messages"][0]["from"],
                         "home:home/lead")
        direct = self.beta("reply", answer["id"], "done", identity="session-worker")
        self.assertEqual((direct["form"], direct["delivery_status"]), ("remote", "queued"))
        last = self.lead.inbox()["messages"][0]
        self.assertEqual((last["from"], last["body"], last["reply_to"]), ("beta:room/worker", "done", back["dispatch_id"]))

        # tree shows the remote target as a leaf of the session that sent to it.
        lead = next(node for node in self.lead.tree()["roots"] if node["ref"] == "home/lead")
        leaf, = lead["children"]
        self.assertEqual((leaf["ref"], leaf["native"], leaf["remote"], leaf["last_dispatch"]),
                         ("beta:room/worker", "beta:dsh:session-worker", True, "queued"))

    def test_ssh_failures_and_retries_with_the_same_key(self):
        self.machines({"beta-dest": {"down": True}})
        error = self.error("machine_unreachable", self.lead.send, "beta:room/worker", "first", idempotency_key="k1",
                           notify=False)
        self.assertEqual(error.message, "ssh: connect to host beta-dest port 22: Connection refused")
        self.assertEqual(error.details["dispatch"]["delivery_status"], "failed")
        self.machines({})
        retried = self.lead.send("beta:room/worker", "first", idempotency_key="k1", notify=False)
        self.assertEqual((retried["dispatch_id"], retried["delivery_status"]),
                         (error.details["dispatch"]["dispatch_id"], "queued"))
        self.assertTrue(self.lead.send("beta:room/worker", "first", idempotency_key="k1", notify=False)["deduplicated"])

        # A timeout after the command started is unknown; the other machine delivers a retry once.
        self.machines({"beta-dest": {"hang": 3}})
        with patch.object(remote, "TIMEOUT", 1):
            error = self.error("remote_unconfirmed", self.lead.send, "beta:room/worker", "second",
                               idempotency_key="k2", notify=False)
        self.assertEqual(error.details["dispatch"]["delivery_status"], "unknown")
        # It may have arrived: a caller that asked to be told still gets a follower.
        with patch.object(remote, "TIMEOUT", 1), \
                patch.object(Service, "_start_follower", return_value={"status": "patched"}) as follower:
            error = self.error("remote_unconfirmed", self.lead.send, "beta:room/worker", "third", idempotency_key="k3")
        follower.assert_called_once_with("beta")
        self.assertEqual(error.details["watch"], {"status": "patched"})
        self.machines({})
        self.assertEqual(self.lead.send("beta:room/worker", "second", idempotency_key="k2",
                                        notify=False)["delivery_status"], "queued")
        bodies = [m["body"] for m in self.beta("inbox", "--all", identity="session-worker")["messages"]]
        self.assertEqual(sorted(bodies), ["first", "second", "third"])

        # The other machine refused the message: its error code, and nothing stored there.
        refused = self.error("member_not_found", self.lead.send, "beta:room/nobody", "x", notify=False)
        self.assertEqual(refused.details["dispatch"]["delivery_status"], "failed")
        self.error("unsupported_wait", self.lead.send, "beta:room/worker", "x", wait=True)
        self.error("unsupported_wait", self.lead.spawn, "beta:room/child", prompt="x", wait=True)
        self.error("remote_ref", self.lead.status, "beta:room/worker")
        # nudge and wait do not reach another machine at all; on would not help.
        for method in (self.lead.nudge, self.lead.wait):
            refused = self.error("remote_ref", method, "beta:room/worker")
            self.assertEqual(refused.message, f"{method.__name__} is not available for a session on another "
                                              "machine (beta:room/worker).")
        self.error("unknown_machine", self.lead.send, "gamma:room/worker", "x")
        self.error("idempotency_conflict", self.lead.send, "beta:room/worker", "other", idempotency_key="k1",
                   notify=False)

    def test_an_answer_to_a_machine_that_cannot_be_reached_waits_in_the_outbox(self):
        # sync without arguments asks every registered machine, open dispatches or not.
        self.assertEqual(self.lead.sync()["machines"], [{"machine": "beta", "imported": [], "duplicates": 0,
                                                         "errors": []}])
        sent = self.lead.send("beta:room/worker", "please review", form="wake", notify=False)
        message, = self.beta("check", identity="session-worker")["messages"]
        # Both sides registered each other, but this machine is asleep when the answer is pushed.
        self.beta("machine", "add", "home", "--ssh", "alpha-dest", "--command", self.command)
        self.beta("machine", "check", "home")
        self.machines({"alpha-dest": {"down": True}})
        reply = self.beta("reply", message["id"], "looks good", identity="session-worker")
        self.assertEqual((reply["form"], reply["delivery_status"], reply["target_host"]),
                         ("outbox", "stored", "alpha-host"))
        self.assertIn("Connection refused", reply["error"])
        self.assertEqual(reply["notice"]["push"]["code"], "machine_unreachable")
        # The origin fetches it like any outbox mail.
        self.assertEqual(len(self.lead.sync()["machines"][0]["imported"]), 1)
        checked = self.lead.check()
        answer, = checked["messages"]
        self.assertEqual((answer["kind"], answer["body"], answer["reply_to"]), ("reply", "looks good",
                                                                                 sent["dispatch_id"]))
        self.assertEqual(checked["scope"], "Mail here is from sessions registered in this machine's registry or on "
                                           "machines registered with session-dns machine add. session-dns reply "
                                           "writes to the same registry; it does not leave these machines.")
        # With the machine back, the push is the fast path again.
        self.machines({})
        back = self.lead.reply(answer["id"], "thanks")
        direct = self.beta("reply", back["remote_dispatch_id"], "welcome", identity="session-worker")
        self.assertEqual((direct["form"], direct["delivery_status"]), ("remote", "queued"))

    def test_read_and_search_a_session_there_and_continue_from_here(self):
        session = "60000000-0000-4000-8000-000000000006"
        texts = [f"turn {n} " + "y" * 300 for n in range(4)]
        write_dialogue(self.path / "beta-claude" / "projects", session, texts)
        self.beta_env["CLAUDE_CONFIG_DIR"] = str(self.path / "beta-claude")
        self.machines({})
        there = f"beta:claude:{session}"
        page = self.lead.read(there, first=2, budget=256)
        self.assertEqual((page["ref"], page["machine"], page["messages"][0]["text"]), (there, "beta", texts[0][:256]))
        words = shlex.split(page["next_command"])
        self.assertEqual(words[:5], ["session-dns", "read", there, "--from", "0"])
        # The Next: line runs here as printed and reads the following page there.
        self.lead.close()
        text = self.alpha_cli(*words[1:]).stdout
        self.assertTrue(text.startswith(f"beta:claude:{session}\n\n"))
        self.assertIn(texts[0][256:], text)
        self.assertIn(f"Next: session-dns read {there} --from 1 --offset ", text)
        outline = json.loads(self.alpha_cli("--json", "read", there, "--outline").stdout)
        self.assertEqual([row["index"] for row in outline["outline"]], [0, 1, 2, 3])
        # Through on, the Next: line names the session as that machine does, so it runs after on again.
        shown = self.alpha_cli("on", "beta", "--", "read", f"claude:{session}", "--first", "2",
                               "--budget-chars", "256").stdout
        line, = [line for line in shown.splitlines() if line.startswith("Next: ")]
        again = shlex.split(line[len("Next: "):])
        self.assertEqual(again[:3], ["session-dns", "read", f"claude:{session}"])
        self.assertIn(texts[0][256:], self.alpha_cli("on", "beta", "--", *again[1:]).stdout)
        # search works the same way, and so does its continuation.
        found = self.service("dsh:session-lead").search(there, "turn", budget=256)["results"][0]
        self.assertEqual(found["target"], there)
        words = shlex.split(found["result"]["next_command"])
        self.assertEqual(words[:4], ["session-dns", "search", there, "turn"])
        rest = json.loads(self.alpha_cli("--json", *words[1:]).stdout)["results"][0]["result"]
        self.assertEqual(rest["matches"][0]["char_offset"], 256)
        missing = self.error("invalid_index", self.service("dsh:session-lead").read, there, start=9)
        self.assertEqual(missing.details["machine"], "beta")

    def test_on_runs_only_read_only_commands_there(self):
        self.lead.close()
        tree = self.alpha_cli("on", "beta", "--", "tree")
        self.assertIn("room/worker | dsh:session-worker", tree.stdout)
        as_json = json.loads(self.alpha_cli("--json", "on", "beta", "--", "tree").stdout)
        self.assertEqual(as_json["roots"][0]["ref"], "room/worker")
        missing = self.alpha_cli("on", "beta", "--", "resolve", "room/nobody", expected=1)
        self.assertIn("member_not_found", missing.stderr)
        # The read-only team commands run there too; a digest's --out would write there, so it is refused.
        self.assertIn("room/worker has no charter.", self.alpha_cli("on", "beta", "--", "charter", "room/worker").stdout)
        pack = json.loads(self.alpha_cli("on", "beta", "--", "digest", "@room", "--no-live", "--json").stdout)
        self.assertEqual(pack["members"][0]["ref"], "room/worker")
        for args in (["send", "room/worker", "x"], ["machine", "list"], ["check"], [],
                     ["digest", "@room", "--out", "/tmp/x.md"], ["digest", "@room", "--out=x.json"]):
            refused = self.alpha_cli("--json", "on", "beta", "--", *args, expected=1)
            self.assertEqual(json.loads(refused.stdout)["error"]["code"], "not_remote_readable")
        self.assertIn("not_remote_readable", self.alpha_cli("on", "beta", "--", "join", "x/y", expected=1).stderr)
        self.alpha_cli("machine", "add", "down", "--ssh", "down-dest")
        self.assertIn("Connection refused", self.alpha_cli("on", "down", "--", "tree", expected=1).stderr)


class RemoteSpawnTests(RemoteCase):
    """spawn MACHINE:room/alias: the other machine's session-dns creates the session and stores its first task."""

    def spawn(self, ref="beta:room/helper", **options):
        options.setdefault("harness", "dsh")
        options.setdefault("prompt", "check the logs")
        with patch.object(Service, "_start_follower", return_value={"status": "patched"}) as follower:
            result = self.lead.spawn(ref, **options)
        return result, follower

    def created(self):
        path = self.path / "dsh-created"
        return int(path.read_text()) if path.exists() else 0

    def test_spawn_there_and_hear_the_reply_and_the_report_here(self):
        self.ssh_calls()
        result, follower = self.spawn(role="helper", idempotency_key="s1")
        follower.assert_called_once_with("beta")
        member, dispatch = result["member"], result["dispatch"]
        self.assertEqual((result["machine"], result["spawn"], result["watch"]), ("beta", "created", {"status": "patched"}))
        self.assertEqual((member["ref"], member["harness"], member["native_id"], member["role"]),
                         ("beta:room/helper", "dsh", "session-new-1", "helper"))
        self.assertEqual((dispatch["form"], dispatch["delivery_status"], dispatch["target_machine"],
                          dispatch["target_ref"], dispatch["target_native_id"], dispatch["follow"]),
                         ("remote", "queued", "beta", "room/helper", "session-new-1", 1))
        # One ssh call runs spawn there; the task travels on stdin, every value as --option=value.
        call, = [c[-1] for c in self.ssh_calls()]
        self.assertTrue(call.startswith(f"{self.command} spawn room/helper --harness=dsh --role=helper "), call)
        for part in ("--task-file=-", "--idempotency-key=s1", "--from-host=alpha-host", "--from=dsh:session-lead",
                     f"--from-dispatch={dispatch['dispatch_id']}", "--from-label=home/lead"):
            self.assertIn(part, call)
        self.assertNotIn("check the logs", call)

        # The member lives in that machine's registry, a root there, its first task in flight from the caller here.
        node = next(node for node in self.beta("tree")["roots"] if node["ref"] == "room/helper")
        self.assertEqual((node["native"], node["role"], node["parent"]), ("dsh:session-new-1", "helper", None))
        self.assertEqual(node["in_flight"][0]["from"], "alpha-host:dsh:session-lead")
        task, = self.beta("inbox", identity="session-new-1")["messages"]
        self.assertEqual((task["kind"], task["from"], task["id"]), ("task", "alpha-host:dsh:session-lead",
                                                                    dispatch["remote_dispatch_id"]))
        self.assertIn("check the logs", task["body"])
        # The caller here shows it as a leaf, as for a remote send.
        lead = next(node for node in self.lead.tree()["roots"] if node["ref"] == "home/lead")
        leaf, = lead["children"]
        self.assertEqual((leaf["ref"], leaf["native"], leaf["remote"]),
                         ("beta:room/helper", "beta:dsh:session-new-1", True))

        # Its reply and its report without --to wait in that machine's outbox; the follower brings them here.
        self.beta("reply", task["id"], "found it", identity="session-new-1")
        report = self.beta("report", "--done", "logs checked", identity="session-new-1")
        self.assertEqual((report["dispatch"]["form"], report["dispatch"]["target_host"]), ("outbox", "alpha-host"))
        self.assertEqual(self.lead.follow("beta", interval=0.01)["status"], "done")
        answers = [(m["kind"], m["from"], m["body"], m["reply_to"]) for m in self.lead.check()["messages"]]
        self.assertEqual(answers, [("reply", "beta:room/helper", "found it", dispatch["dispatch_id"]),
                                   ("done", "beta:room/helper", "logs checked", dispatch["dispatch_id"])])
        self.assertIsNotNone(self.lead.store.db.execute("SELECT closed_at FROM dispatches WHERE dispatch_id=?",
                                                        (dispatch["dispatch_id"],)).fetchone()["closed_at"])
        sent, = self.lead.inbox(sent=True)["messages"]
        self.assertEqual(sent["id"], dispatch["dispatch_id"])

    def test_a_retry_with_the_same_key_returns_the_session_created_there(self):
        # The answer is lost after the other machine acted.
        self.machines({"beta-dest": {"hang": 8}})
        with patch.object(remote, "TIMEOUT", 4):
            error = self.error("remote_unconfirmed", self.lead.spawn, "beta:room/helper", harness="dsh",
                               prompt="check the logs", idempotency_key="s2", notify=False)
        first = error.details["dispatch"]
        self.assertEqual(first["delivery_status"], "unknown")
        self.assertIn("--idempotency-key s2", error.message)
        self.machines({})
        for _ in range(100):  # The command there may still be finishing.
            rows = self.beta("dispatches")["dispatches"]
            if any(row["idempotency_key"] == "from:alpha-host:s2" for row in rows):
                break
            time.sleep(0.1)
        self.assertEqual(self.created(), 1)
        again, _ = self.spawn(idempotency_key="s2", notify=False)
        self.assertEqual((again["spawn"], again["member"]["native_id"], again["dispatch"]["dispatch_id"],
                          again["dispatch"]["delivery_status"]), ("deduplicated", "session-new-1",
                                                                  first["dispatch_id"], "queued"))
        # Once delivered, a retry is answered here without asking again.
        self.ssh_calls()
        third, _ = self.spawn(idempotency_key="s2", notify=False)
        self.assertEqual((third["spawn"], third["dispatch"]["deduplicated"]), ("deduplicated", True))
        self.assertEqual(self.ssh_calls(), [])
        self.assertEqual(self.created(), 1)
        self.assertEqual(len(self.beta("inbox", identity="session-new-1")["messages"]), 1)
        self.error("idempotency_conflict", self.lead.spawn, "beta:room/helper", harness="dsh", prompt="other",
                   idempotency_key="s2", notify=False)

    def test_refusals_there_leave_nothing_behind(self):
        for code, ref, options in (("alias_exists", "beta:room/worker", {}),
                                   ("unsupported_spawn", "beta:room/other", {"harness": "nosuch"}),
                                   ("group_not_found", "beta:nowhere/x", {}),
                                   ("front_unavailable", "beta:room/pane", {"harness": "claude", "front": "herdr"})):
            error = self.error(code, self.lead.spawn, ref, **{"harness": "dsh", "prompt": "x", **options})
            self.assertTrue(error.message.startswith("beta: "), error.message)
            self.assertEqual((error.details["machine"], error.details.get("dispatch")), ("beta", None))
        self.assertEqual(self.lead.dispatches()["dispatches"], [])
        self.assertEqual(self.created(), 0)
        self.assertEqual([m["alias"] for m in self.beta("group", "show", "room")["members"]], ["worker"])
        # Refused here before anything is asked.
        self.ssh_calls()
        self.error("unsupported_wait", self.lead.spawn, "beta:room/x", harness="dsh", prompt="x", wait=True)
        self.error("invalid_argument", self.lead.spawn, "beta:room/x", harness="dsh")
        self.error("invalid_argument", self.lead.spawn, "beta:room/x", harness="dsh", prompt="x", parent="home/lead")
        self.error("invalid_argument", self.lead.spawn, "beta:room/x", harness="--rm", prompt="x")
        self.assertEqual(self.ssh_calls(), [])
        # The plumbing is not for a local spawn.
        self.error("invalid_argument", self.lead.spawn, "home/x", harness="dsh", prompt="x", idempotency_key="k")
        self.beta("spawn", "room/x", "--harness", "dsh", "--prompt", "x", "--from-host", "beta-host", expected=1)

    def test_worktree_and_charter_are_made_there(self):
        repository(self.path / "work")
        self.ssh_calls()
        result, _ = self.spawn(role="worker", worktree=True, base="main", charter="reviewer", notify=False)
        call = self.ssh_calls()[-1][-1]
        for part in ("--role=worker", "--base=main", "--charter=reviewer", "--worktree "):
            self.assertIn(part, call)
        place = self.path / "work.worktrees" / "room-helper"
        self.assertEqual((result["worktree"]["path"], result["worktree"]["branch"], result["worktree"]["created"]),
                         (str(place), "room/helper", True))
        self.assertEqual(result["charter"], "reviewer")
        self.assertEqual(git(place, "rev-parse", "--abbrev-ref", "HEAD"), "room/helper")
        given = self.beta("charter", "room/helper")
        self.assertEqual((given["charter"], given["source"]), ("reviewer", "spawn"))
        # A path travels as a path there; a charter file here does not travel.
        self.spawn("beta:room/other", worktree=str(self.path / "there"), notify=False)
        self.assertIn(f"--worktree={self.path / 'there'}", self.ssh_calls()[-1][-1])
        refused = self.error("invalid_argument", self.lead.spawn, "beta:room/x", harness="dsh", prompt="x",
                             charter_file=str(self.path / "own.md"))
        self.assertIn("run the spawn on beta itself", refused.message)
        self.assertNotIn("session-dns on", refused.message)
        self.assertEqual(self.ssh_calls(), [])

    def test_the_warnings_of_a_spawn_there_reach_the_caller(self):
        # That machine cannot keep the charter copy beside its registry: the spawn succeeds with a warning.
        (self.path / "members").write_text("not a folder", encoding="utf-8")
        result, _ = self.spawn(role="worker", notify=False)
        self.assertEqual(result["spawn"], "created")
        warning, = result["warnings"]
        self.assertIn("The charter copy for session-dns charter was not kept", warning)

    def test_a_same_key_replay_returns_the_warnings_of_the_first_result(self):
        (self.path / "members").write_text("not a folder", encoding="utf-8")
        first, _ = self.spawn(role="worker", idempotency_key="w1", notify=False)
        warning, = first["warnings"]
        # Answered here without asking again.
        self.ssh_calls()
        again, _ = self.spawn(role="worker", idempotency_key="w1", notify=False)
        self.assertEqual((again["spawn"], again["warnings"]), ("deduplicated", [warning]))
        self.assertEqual(self.ssh_calls(), [])
        # Here the answer was lost, so the retry asks there: that machine's replay carries them too.
        with sqlite3.connect(self.path / "alpha.sqlite3") as db:
            db.execute("UPDATE dispatches SET delivery_status='unknown' WHERE idempotency_key='w1'")
        (self.path / "spawn-warnings").rename(self.path / "kept-elsewhere")
        (self.path / "spawn-warnings").mkdir()
        for kept in (self.path / "kept-elsewhere").iterdir():
            if json.loads(kept.read_text(encoding="utf-8"))["key"] != "w1":
                kept.rename(self.path / "spawn-warnings" / kept.name)
        third, _ = self.spawn(role="worker", idempotency_key="w1", notify=False)
        self.assertEqual(len(self.ssh_calls()), 1)
        self.assertEqual((third["spawn"], third["warnings"]), ("deduplicated", [warning]))
        self.assertEqual(self.created(), 1)
        # A replay of a spawn that had none carries none.
        (self.path / "members").unlink()
        clean, _ = self.spawn("beta:room/other", idempotency_key="w2", notify=False)
        self.assertNotIn("warnings", clean)
        self.assertNotIn("warnings", self.spawn("beta:room/other", idempotency_key="w2", notify=False)[0])

    def test_an_older_session_dns_there_is_named_not_a_traceback(self):
        old = self.executable("old-session-dns", "import json, sys\nif any(a.startswith('--from-host') for a in "
                                                  "sys.argv):\n    print(json.dumps({'error': {'code': 'usage_error', "
                                                  "'message': 'unrecognized arguments: --from-host=alpha-host'}}))\n"
                                                  "    sys.exit(2)\n")
        self.lead.machine_add("old", "beta-dest", old)
        error = self.error("remote_spawn_unsupported", self.lead.spawn, "old:room/helper", harness="dsh",
                           prompt="x", notify=False)
        self.assertIn("old runs a session-dns that cannot create sessions for another machine", error.message)
        self.assertEqual(self.lead.dispatches()["dispatches"], [])

    def test_team_options_need_the_teams_feature_there(self):
        # A build with remote spawn but from before this round: its version lacks teams.
        older = self.executable("older-session-dns", "import json, sys\nif sys.argv[1:2] == ['version']:\n"
                                "    print(json.dumps({'host': 'beta-host', 'schema': 4, 'features': ['mailbox', "
                                "'remote-send', 'outbox', 'remote-spawn']}))\nelse:\n    sys.exit(9)\n")
        self.lead.machine_add("older", "beta-dest", older)
        self.ssh_calls()
        for options in ({"worktree": True}, {"worktree": "/srv/x", "base": "main"}, {"charter": "worker"}):
            error = self.error("remote_spawn_unsupported", self.lead.spawn, "older:room/helper", harness="dsh",
                               prompt="x", notify=False, **options)
            self.assertIn("older runs a session-dns without the teams feature", error.message)
            self.assertIn("--worktree" if "worktree" in options else "--charter", error.message)
        # Only the version was asked; nothing was spawned or recorded.
        self.assertEqual([call[-1].split()[-2:] for call in self.ssh_calls()], [["version", "--json"]] * 3)
        self.assertEqual(self.lead.dispatches()["dispatches"], [])
        self.assertIn("teams", self.lead.version()["features"])

    def test_front_herdr_is_asked_of_the_herdr_there(self):
        self.beta_env.update(SESSION_DNS_HOSTS="herdr", SESSION_DNS_HERDR=self.executable("herdr", FRONT_HERDR),
                             SESSION_DNS_CLAUDE=str(self.path / "absent-claude"),
                             CLAUDE_CONFIG_DIR=str(self.path / "claude-config"))
        self.machines({})
        (self.path / "herdr-state.json").write_text(json.dumps({"sessions": [{"name": "main", "running": True,
                                                                              "default": True}]}))
        self.ssh_calls()
        result, _ = self.spawn("beta:room/pair", harness="claude", front="herdr", herdr_session="main", notify=False)
        call = self.ssh_calls()[-1][-1]
        self.assertIn("--harness=claude --front=herdr --herdr-session=main", call)
        self.assertEqual((result["front"]["session"], result["front"]["pane_id"]), ("main", "w1:p1"))
        self.assertEqual((result["member"]["harness"], result["dispatch"]["delivery_status"]), ("claude", "queued"))
        self.assertEqual(result["dispatch"]["notice"]["remote"]["route"], "host:herdr")
        node = next(node for node in self.beta("tree")["roots"] if node["ref"] == "room/pair")
        self.assertEqual(node["native"], f"claude:{result['member']['native_id']}")
        self.assertIn("herdr w1:p1", node["shown"])
        error = self.error("front_unavailable", self.lead.spawn, "beta:room/other", harness="claude", prompt="x",
                           front="herdr", herdr_session="nope", notify=False)
        self.assertIn("No running Herdr session nope", error.message)


class FollowTests(RemoteCase):
    def send(self, text):
        with patch.object(Service, "_start_follower", return_value={"status": "patched"}) as follower:
            sent = self.lead.send("beta:room/worker", text)
        follower.assert_called_once_with("beta")
        self.assertEqual((sent["follow"], sent["watch"]), (1, {"status": "patched"}))
        return sent

    def test_a_note_to_another_machine_is_not_followed(self):
        with patch.object(Service, "_start_follower", return_value={"status": "patched"}) as follower:
            sent = self.lead.send("beta:room/worker", "for your information", kind="note")
        follower.assert_not_called()
        self.assertEqual((sent["form"], sent["follow"], "watch" in sent), ("remote", 0, False))

    def test_follower_imports_a_report_and_ends(self):
        sent = self.send("build it")
        # The target reports to the foreign sender it got mail from.
        report = self.beta("report", "--done", "built", "--to", "alpha-host:dsh:session-lead", identity="session-worker")
        self.assertEqual(report["dispatch"]["form"], "outbox")
        result = self.lead.follow("beta", interval=0.01)
        self.assertEqual((result["status"], result["ended"]), ("done", []))
        done, = self.lead.check()["messages"]
        self.assertEqual((done["kind"], done["from"], done["body"]), ("done", "beta:room/worker", "built"))
        row = self.lead.store.db.execute("SELECT closed_at FROM dispatches WHERE dispatch_id=?",
                                         (sent["dispatch_id"],)).fetchone()
        self.assertIsNotNone(row["closed_at"])
        self.assertEqual(self.beta("outbox", "--for-host", "alpha-host")["messages"], [])
        # Every round is one ssh call; the last acknowledges what the earlier one imported.
        calls = [call[-1] for call in self.ssh_calls() if " outbox " in call[-1]]
        self.assertIn("--probe=dsh:session-worker", calls[0])
        self.assertIn("--ack=", calls[-1])

    def test_follower_reports_a_settled_target_and_an_unreachable_machine(self):
        sent = self.send("quick task")
        (self.path / "dsh-state").write_text("live:idle")
        result = self.lead.follow("beta", interval=0.01)
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["ended"][0]["state"], "idle")
        settled, = self.lead.check()["messages"]
        self.assertEqual((settled["kind"], settled["from"], settled["reply_to"]),
                         ("settled", "beta:room/worker", sent["dispatch_id"]))
        self.assertEqual(settled["body"], f"beta:room/worker stopped (idle) after message {sent['dispatch_id']}.")

        (self.path / "dsh-state").write_text("live:running")
        lost = self.send("long task")
        self.machines({"beta-dest": {"down": True}})
        result = self.lead.follow("beta", interval=0.01, max_failures=3)
        self.assertEqual((result["status"], result["rounds"], result["ended"][0]["state"]), ("unreachable", 3,
                                                                                             "unreachable"))
        unreachable, = self.lead.check()["messages"]
        self.assertEqual(unreachable["reply_to"], lost["dispatch_id"])
        self.assertIn("could not be reached 3 times in a row", unreachable["body"])
        self.assertIn("Connection refused", unreachable["body"])

        # One follower per machine, and a timeout ends a dispatch that never settles.
        self.machines({})
        old = self.send("forever")
        lock = os.open(self.lead._follow_lock_path("beta"), os.O_CREAT | os.O_RDWR)
        self.addCleanup(os.close, lock)
        portable.flock(lock, portable.LOCK_EX)
        self.assertEqual(self.lead.follow("beta")["status"], "duplicate")
        self.assertEqual(self.lead._start_follower("beta")["status"], "running")
        portable.flock(lock, portable.LOCK_UN)
        result = self.lead.follow("beta", timeout=0, interval=0.01)
        self.assertEqual([(e["dispatch_id"], e["state"]) for e in result["ended"]], [(old["dispatch_id"], "timeout")])
        self.assertIn("is still running (timeout)", self.lead.check()["messages"][0]["body"])

    def test_a_dispatch_followed_during_the_last_acknowledgement_is_served(self):
        first = self.send("first")
        self.beta("report", "--done", "built", "--to", "alpha-host:dsh:session-lead", identity="session-worker")
        self.dsh("live:idle")
        pull, added = Service._pull, []

        def acknowledging(service, machine, probe=(), ack=()):
            result = pull(service, machine, probe=probe, ack=ack)
            if ack and not probe and not added:
                # The lead sends again while the follower runs its last call; it finds the follower running.
                added.append(self.send("second"))
            return result
        with patch.object(Service, "_pull", acknowledging):
            result = self.lead.follow("beta", interval=0.01)
        self.assertEqual(result["status"], "done")
        self.assertEqual([(e["dispatch_id"], e["state"]) for e in result["ended"]],
                         [(added[0]["dispatch_id"], "idle")])
        self.assertEqual(self.lead._open_remote("beta"), [])
        # The report names the sender of the open task, so it is bound to that task.
        self.assertEqual([m["reply_to"] for m in self.lead.check()["messages"]],
                         [first["dispatch_id"], added[0]["dispatch_id"]])
        self.assertNotEqual(first["dispatch_id"], added[0]["dispatch_id"])

    def downgrade(self):
        db = sqlite3.connect(self.config.db)
        db.execute("PRAGMA user_version=2")
        db.close()

    def registry(self):
        db = sqlite3.connect(self.config.db)
        try:
            return db.execute("PRAGMA user_version").fetchone()[0], db.execute(
                "SELECT COUNT(*), SUM(closed_at IS NULL) FROM dispatches").fetchone()
        finally:
            db.close()

    def test_follower_stops_when_the_registry_is_rolled_back(self):
        self.send("long task")
        self.beta("report", "--done", "built", "--to", "alpha-host:dsh:session-lead", identity="session-worker")
        before = self.registry()[1]
        pull = Service._pull

        def rolled_back(service, *args, **kwargs):
            # The rollback lands while the follower talks to the other machine.
            self.downgrade()
            return pull(service, *args, **kwargs)
        follower = self.service("dsh:session-lead")
        with patch.object(Service, "_pull", rolled_back), patch("sys.stdout"):
            result = _helper(follower, lambda s: s.follow("beta", interval=0.01))
        self.assertEqual((result["event"], result["version"]), ("registry_changed", 2))
        # Nothing imported, nothing closed, and the report still waits in the other machine's outbox.
        self.assertEqual(self.registry(), (2, before))
        self.assertEqual(len(self.beta("outbox", "--for-host", "alpha-host")["messages"]), 1)

    def test_detached_follower_logs_a_rolled_back_registry(self):
        self.send("long task")
        before = self.registry()[1]
        self.downgrade()
        started = self.lead._start_follower("beta")
        log = Path(started["log"])
        deadline = time.monotonic() + 60  # Bounds a broken run only; the loop ends as soon as the log does.
        while time.monotonic() < deadline and "registry_changed" not in log.read_text(encoding="utf-8"):
            time.sleep(0.1)
        events = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([event["event"] for event in events], ["started", "registry_changed"])
        self.assertEqual(events[-1]["version"], 2)
        self.assertEqual(self.registry(), (2, before))

    def herdr_on_beta(self):
        self.beta_env.update(SESSION_DNS_HOSTS="herdr", SESSION_DNS_HERDR=self.executable("herdr", FAKE_HERDR))
        self.machines({})

    def shows(self, status):
        """What the other machine's Herdr shows of the worker: an agent status, or no pane."""
        agents = [agent("w1:p1", status, "session-worker", kind="codex")] if status else []
        (self.path / "herdr-state.json").write_text(json.dumps({"sessions": [{"name": "main", "running": True}],
                                                                "agents": {"main": agents}}))

    def dsh(self, state):
        (self.path / "dsh-state").write_text(state)

    def clocked(self, on_sleep=None):
        """Run the follower on a clock that moves only when it sleeps."""
        clock, sleeps = [0.0], []

        def sleep(seconds):
            sleeps.append(seconds)
            clock[0] += seconds
            if on_sleep:
                on_sleep(len(sleeps))
        self.lead.clock, self.lead.sleep = (lambda: clock[0]), sleep
        return sleeps

    def settled_rows(self):
        return self.lead.store.db.execute("SELECT * FROM dispatches WHERE kind='settled'").fetchall()

    def test_a_front_end_there_decides_while_the_harness_reports_offline(self):
        self.herdr_on_beta()
        self.dsh("offline")
        self.shows("working")
        sent = self.send("long task")
        seen = self.beta("outbox", "--for-host", "alpha-host", "--probe", "dsh:session-worker")
        self.assertEqual(seen["observed"]["dsh:session-worker"], {"adapter": "offline", "host": "herdr",
                                                                  "host_state": "working", "window": "pane",
                                                                  "on": "beta-host"})
        self.assertEqual(seen["states"]["dsh:session-worker"], "live:running")
        self.clocked(lambda n: self.shows("idle"))
        result = self.lead.follow("beta", interval=15)
        self.assertEqual([e["state"] for e in result["ended"]], ["idle"])
        settled, = self.settled_rows()
        self.assertEqual(settled["body"], f"beta:room/worker stopped (idle, observed in herdr on beta) after message "
                                          f"{sent['dispatch_id']}.")

    def test_a_closed_pane_there_is_reported_as_gone(self):
        self.herdr_on_beta()
        self.dsh("offline")
        self.shows("working")
        # The worker runs in a Herdr pane there, which its own commands record.
        self.beta("checkin", "on it", identity="session-worker", extra={"HERDR_PANE_ID": "w1:p1",
                                                                        "HERDR_SESSION": "main"})
        sent = self.send("long task")
        self.clocked(lambda n: self.shows(None))
        result = self.lead.follow("beta", interval=15)
        self.assertEqual([e["state"] for e in result["ended"]], ["gone"])
        self.assertEqual(self.settled_rows()[0]["body"],
                         f"beta:room/worker is gone: its herdr pane on beta closed after message {sent['dispatch_id']}.")

    def test_a_pane_already_closed_at_the_first_probe_sends_no_mail(self):
        self.herdr_on_beta()
        self.dsh("offline")
        self.shows(None)
        self.beta("checkin", "on it", identity="session-worker", extra={"HERDR_PANE_ID": "w1:p1",
                                                                        "HERDR_SESSION": "main"})
        self.send("long task")
        seen = self.beta("outbox", "--for-host", "alpha-host", "--probe", "dsh:session-worker")
        self.assertEqual(seen["observed"]["dsh:session-worker"]["host_state"], "gone")
        message = self.beta("inbox", identity="session-worker")["messages"][0]

        def later(n):
            if n == 3:
                self.beta("reply", message["id"], "was already done", identity="session-worker")
        sleeps = self.clocked(later)
        result = self.lead.follow("beta", interval=15)
        self.assertEqual(([e["state"] for e in result["ended"]], sleeps), (["answered"], [15, 15, 15]))
        self.assertEqual(self.settled_rows(), [])

    def test_settled_carries_the_last_message_there_and_an_approval_is_reported_once(self):
        transcript = self.path / "worker.jsonl"
        transcript.write_text("x")
        self.beta_env["SESSION_DNS_SESSION_VIEW"] = self.executable("session-view", f"""
import json, sys
print(json.dumps({{"harness": "dsh", "session": "session-worker", "path": {str(transcript)!r},
                  "last_time": None, "messages": [{{"role": "assistant", "text": "merged  the fix"}}]}}))
""")
        self.herdr_on_beta()
        self.dsh("offline")
        self.shows("blocked")
        sent = self.send("risky task")
        seen = self.beta("outbox", "--for-host", "alpha-host", "--probe", "dsh:session-worker")
        self.assertEqual(seen["observed"]["dsh:session-worker"]["snippet"], "merged the fix")
        self.clocked(lambda n: self.shows("idle"))
        result = self.lead.follow("beta", interval=15)
        self.assertEqual([e["state"] for e in result["ended"]], ["idle"])
        blocked, settled = self.settled_rows()
        self.assertEqual(blocked["body"], f"beta:room/worker is waiting at an approval or question after message "
                                          f"{sent['dispatch_id']}; still watching.")
        self.assertEqual(settled["body"], f"beta:room/worker stopped (idle, observed in herdr on beta) after message "
                                          f"{sent['dispatch_id']}.\nLast message: merged the fix")

    def test_an_unobservable_target_is_followed_until_it_answers(self):
        self.dsh("offline")
        sent = self.send("long task")
        message = self.beta("inbox", identity="session-worker")["messages"][0]

        def later(n):
            if n == 3:
                self.beta("reply", message["id"], "late answer", identity="session-worker")
        sleeps = self.clocked(later)
        result = self.lead.follow("beta", interval=15)
        self.assertEqual((result["status"], [e["state"] for e in result["ended"]]), ("done", ["answered"]))
        self.assertEqual(sleeps, [15, 15, 15])
        self.assertEqual(self.settled_rows(), [])
        reply, = self.lead.check()["messages"]
        self.assertEqual((reply["kind"], reply["body"], reply["reply_to"]), ("reply", "late answer", sent["dispatch_id"]))

    def test_a_reply_fetched_just_before_the_end_means_no_settled_mail(self):
        self.dsh("live:idle")
        sent = self.send("quick task")
        message = self.beta("inbox", identity="session-worker")["messages"][0]
        pull, calls = Service._pull, []

        def racing(service, *args, **kwargs):
            calls.append(kwargs.get("probe"))
            if len(calls) == 3:
                # The target replies as its turn ends, after the round that saw it stop.
                self.beta("reply", message["id"], "done", identity="session-worker")
            return pull(service, *args, **kwargs)
        self.clocked()
        with patch.object(Service, "_pull", racing):
            result = self.lead.follow("beta", interval=15)
        self.assertEqual([e["state"] for e in result["ended"]], ["answered"])
        self.assertEqual(calls[2], ["dsh:session-worker"])  # The extra fetch also asks for the last message.
        self.assertEqual(self.settled_rows(), [])
        self.assertEqual(self.lead.check()["messages"][0]["reply_to"], sent["dispatch_id"])

    def test_offline_after_running_still_ends_the_turn(self):
        self.dsh("live:running")
        sent = self.send("task")
        self.clocked(lambda n: self.dsh("offline"))
        result = self.lead.follow("beta", interval=15)
        self.assertEqual([e["state"] for e in result["ended"]], ["offline"])
        self.assertEqual(self.settled_rows()[0]["body"],
                         f"beta:room/worker stopped (offline) after message {sent['dispatch_id']}.")

    def test_an_unobservable_target_backs_off_and_says_so_once_at_the_limit(self):
        self.assertEqual([_backoff(t, 15) for t in (0, 299, 300, 3599, 3600, 90000)], [15, 15, 60, 60, 300, 300])
        sent = self.send("task")
        ref = "dsh:session-worker"
        unobservable = {"machine": "beta", "imported": [], "duplicates": 0, "ack": [], "errors": [],
                        "states": {ref: "unknown"}, "observed": {ref: {"adapter": "unknown", "host": None}}}
        sleeps = self.clocked()
        with patch.object(Service, "_pull", return_value=unobservable):
            result = self.lead.follow("beta", timeout=4000, interval=15)
        self.assertEqual(sleeps, [15] * 20 + [60] * 55 + [300] * 2)
        told, = self.settled_rows()
        self.assertEqual((result["status"], result["ended"]),
                         ("done", [{"dispatch_id": sent["dispatch_id"], "state": "unobserved",
                                    "settled": told["dispatch_id"]}]))
        # No stop is claimed; the sender learns how to look itself.
        self.assertEqual(told["body"], (
            f"beta:room/worker cannot be observed after message {sent['dispatch_id']}: for a day its harness there "
            "reported unknown and no front-end there showed it. No stop notice will follow; check with session-dns "
            "on beta -- status room/worker --live or session-dns on beta -- read room/worker."))

    def test_detached_follower_starts_and_ends_without_open_dispatches(self):
        self.lead.send("beta:room/worker", "no follow", notify=False)
        started = self.lead._start_follower("beta")
        log = Path(started["log"])
        self.assertEqual((started["status"], log.parent), ("started", self.path / "watch"))
        deadline = time.monotonic() + 60  # Bounds a broken run only; the loop ends as soon as the log does.
        while time.monotonic() < deadline and '"finished"' not in log.read_text(encoding="utf-8"):
            time.sleep(0.1)
        self.assertIn('"status": "done"', log.read_text(encoding="utf-8"))
        # An anonymous terminal cannot be told, so it does not follow by default.
        anonymous = Service(self.config)
        self.addCleanup(anonymous.close)
        self.assertEqual(anonymous.send("beta:room/worker", "x")["follow"], 0)


if __name__ == "__main__":
    unittest.main()
