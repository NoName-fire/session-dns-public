"""Command-line interface for the session registry and routing service."""

import argparse
from datetime import datetime, timezone
import json
import math
import sqlite3
import sys
import time
from pathlib import Path

from . import portable
from .config import Config, discovery_timeout
from .identity import APP
from .models import Error

_READONLY_OPERATIONS = frozenset({
    "group_list", "group_show", "resolve", "check_scope", "charter",
    "read", "search", "dispatches", "suggest", "wait", "inbox", "tree", "version", "machine_list", "on",
    "mark_read", "open_session", "digest",
})
_OPTIONAL_CACHE_OPERATIONS = frozenset({"whoami", "status", "check", "outbox"})


# The commands an agent uses every day, listed first in --help and alone when no command is given.
EVERYDAY = ("send", "ask", "check", "reply", "spawn", "report", "wait", "read", "whoami")
_TOPICS = (
    ("rooms and members", ("group", "join", "parent", "leave", "suggest", "checkin", "charter")),
    ("status and reading", ("status", "resolve", "search", "tree", "digest", "open", "inbox", "dispatches")),
    ("scope", ("check-scope",)),
    ("delivery", ("nudge", "mark-read", "spawn-cancel", "hook", "mcp")),
    ("other machines", ("machine", "sync", "on", "outbox", "version")),
    ("teams", ("staff", "audit")),
)
_EXAMPLES = {
    "send": """\
examples:
  session-dns send room/reviewer 'Review the diff on this branch.'
  session-dns send codex:<UUID> --task-file task.md --wait
  session-dns send room/lead 'Which branch should the fix go to?' --kind question
  session-dns send @room 'Main is merged; no answer needed.'""",
    "ask": """\
examples:
  session-dns ask room/lead 'Which branch should the fix go to?' --json
  session-dns ask room/lead --task-file question.md --idempotency-key plan-7 --timeout 300
  session-dns ask --dispatch <ID> --json""",
    "check": """\
examples:
  session-dns check
  session-dns check --brief
  session-dns check --id <ID>""",
    "reply": """\
examples:
  session-dns reply <ID> 'The migration scripts are in scripts/migrate/.'
  session-dns reply <ID> --task-file answer.md
  session-dns reply <ID> 'Run the tests first.' --no-notify""",
    "spawn": """\
examples:
  session-dns spawn room/be --cwd . --role worker --worktree --base main --task-file be.md
  session-dns spawn room/ui --model gpt-6.1-terra --effort medium --prompt 'Check the screenshots in docs/.'
  session-dns spawn room/helper --harness agy --prompt 'Summarize the open issues.' --wait
  session-dns spawn room/pair --harness claude --front herdr --prompt 'Fix the failing test.'""",
    "staff": """\
A manifest names the room and its members; staffing creates what is missing, level by level, and never
removes or rebinds anyone. Start from --template, check with --dry-run.

examples:
  session-dns staff --template > team.json
  session-dns staff team.json --dry-run
  session-dns staff team.json --jobs 4 --json""",
    "charter": """\
examples:
  session-dns charter
  session-dns charter room/lead
  session-dns charter --list""",
    "audit": """\
One audit cycle: an evidence pack under the room's reports directory, then a fresh secretary session with
the task to write report.md beside it. Scheduling audits is left to you.

examples:
  session-dns audit shop --dry-run
  session-dns audit shop --wait
  session-dns audit shop --harness agy --model gemini-4-hydrogen-medium --effort medium --lang zh""",
    "report": """\
examples:
  session-dns report --done 'The interface is changed and the unit tests pass.' --handoff 'Run the regression suite.'
  session-dns report --failed 'No access to the database.' --to room/lead""",
    "wait": """\
examples:
  session-dns wait room/backend room/qa --timeout 1800
  session-dns wait @room --any
  session-dns wait codex:<UUID> --json""",
    "read": """\
Start with --outline, then read --first N or --from INDEX. A truncated page ends with a Next: line
that runs as printed, also after `session-dns on MACHINE --`; MACHINE:REF reads a session on another
machine. A Claude Code session is read across its compactions; each one is a row whose text is the
summary, so --compactions gives a short overview. Tool calls and subagents of Codex, DSH, Kimi and
AGY sessions: session-view.

examples:
  session-dns read room/backend --outline
  session-dns read room/backend --first 2
  session-dns read room/backend --from 40 --count 3 --pages 2
  session-dns read lab:room/backend --last 3""",
    "whoami": """\
examples:
  session-dns whoami
  session-dns whoami --live --json""",
}


def _command_list(listing, everyday_only=False):
    """The command list of --help: the everyday commands first, then the rest by topic."""
    width = max(len(name) for name in listing) + 2
    sections = [("everyday commands", EVERYDAY)]
    if not everyday_only:
        sections += list(_TOPICS)
    return "\n\n".join(f"{title}:\n" + "\n".join(f"  {name:<{width}}{listing[name]}" for name in names)
                       for title, names in sections)


class UsageError(Exception):
    def __init__(self, parser, message):
        super().__init__(message)
        self.parser = parser


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise UsageError(self, message)


def _build_parser():
    common = Parser(add_help=False, argument_default=argparse.SUPPRESS, allow_abbrev=False)
    common.add_argument("--db", metavar="FILE", help="override the registry database path")
    common.add_argument("--host", help="override the local host name")
    common.add_argument("--self", dest="self_ref", metavar="HARNESS:ID", help="override caller identity")
    common.add_argument("--json", action="store_true", help="emit a JSON result or error")
    parser = Parser(
        prog="session-dns",
        description="Register, inspect, and route work between agent sessions.",
        parents=[common],
        allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = parser.add_subparsers(title="commands", dest="command", required=True, metavar="command",
                                     help="one of the commands listed below")
    listing = {}

    def command(parent, name, help_text, operation=None):
        options = {"help": help_text}
        if parent is commands:
            # Listed by topic in the epilog instead of argparse's own alphabet-free list.
            listing[name] = help_text
            options = {}
        if name in _EXAMPLES and parent is commands:
            options.update(epilog=_EXAMPLES[name], formatter_class=argparse.RawDescriptionHelpFormatter)
        child = parent.add_parser(
            name, description=help_text, parents=[common], allow_abbrev=False, **options,
        )
        if operation is not None:
            child.set_defaults(operation=operation, usage_parser=child)
        return child

    def scopes(child, required=False):
        child.add_argument(
            "--scope", dest="scopes", metavar="PATH", action="append", required=required,
            help="bound directory or repository (repeat to specify multiple paths)",
        )

    def paging(child):
        continued = child.add_argument_group("page size, and continuing a Claude Code page")
        continued.add_argument("--budget-chars", dest="budget", type=int, metavar="N",
                               help="characters per page, 256 to 64000 (default: 5000)")
        continued.add_argument("--offset", type=int, metavar="N", help="characters already shown")
        continued.add_argument("--snapshot", metavar="SHA256", help="fail if the transcript changed since that page")

    group = command(commands, "group", "Manage session groups")
    group_commands = group.add_subparsers(title="commands", dest="group_command", required=True)

    create = command(group_commands, "create", "Create a group", "group_create")
    create.add_argument("name")
    scopes(create, required=True)
    create.add_argument("--description", default="")

    update = command(group_commands, "update", "Update a group's scopes or description", "group_update")
    update.add_argument("name")
    scopes(update)
    update.add_argument("--description")

    show = command(group_commands, "show", "Show a group and its members", "group_show")
    show.add_argument("name")

    group_list = command(group_commands, "list", "List groups", "group_list")
    group_list.add_argument("--archived", action="store_true", help="include archived groups")

    archive = command(group_commands, "archive", "Archive a group", "group_archive")
    archive.add_argument("name")

    join = command(commands, "join", "Bind a session to a group alias", "join")
    join.add_argument("ref", metavar="GROUP/ALIAS")
    join.add_argument("target", nargs="?", default="self", metavar="self|HARNESS:ID")
    join.add_argument("--role", default="")
    join.add_argument("--model", default="")
    scopes(join)
    join.add_argument("--note", default="")
    join.add_argument("--replace", action="store_true", help="retire an existing member at this alias")
    join.add_argument("--move", action="store_true", help="move a session already bound to an alias")
    join.add_argument("--parent", metavar="REF", help="the member this session works under; reports go to it "
                      "and tree shows the session beneath it")
    join.add_argument("--cross-group", action="store_true", help="allow a parent in another group")

    parent = command(commands, "parent", "Put a member, or a room's team, under another member", "set_parent")
    parent.add_argument("ref", metavar="REF|@ROOM",
                        help="the member to place, or self; @ROOM: the room's team (its team file's under and the "
                             "members at its top level)")
    parent.add_argument("parent", nargs="?", metavar="PARENT", help="the member it works under")
    parent.add_argument("--none", action="store_true",
                        help="clear the parent (with @ROOM: the team's under and its top level's parents)")
    parent.add_argument("--cross-group", action="store_true",
                        help="allow a parent in another group (implied with @ROOM)")
    parent.add_argument("--from", dest="from_ref", metavar="REF",
                        help="@ROOM only: the upper level being replaced (default: the team file's under); its "
                             "members at the team's top level follow the team")
    parent.add_argument("--dry-run", action="store_true", help="@ROOM only: print what would change; change nothing")

    leave = command(commands, "leave", "Retire an active member binding", "leave")
    leave.add_argument("ref", nargs="?", default="self")

    suggest = command(commands, "suggest", "Discover matching groups and unassigned sessions", "suggest")
    suggest.add_argument("query", nargs="?")
    suggest.add_argument("--cwd", metavar="DIR")
    suggest.add_argument("--include-subagents", action="store_true", help="include subagents in session discovery")
    suggest.add_argument("--timeout", type=float, default=15.0, metavar="SECONDS",
                         help="total session discovery budget in seconds (default: 15)")

    spawn = command(commands, "spawn", "Create and register a new session", "spawn")
    spawn.add_argument("ref", metavar="GROUP/ALIAS")
    spawn.add_argument("--harness", default="codex", help="session harness (default: codex)")
    spawn.add_argument("--cwd", metavar="DIR")
    spawn.add_argument("--model")
    spawn.add_argument("--effort")
    spawn.add_argument("--role", default="")
    spawn.add_argument("--name", help="session title (Codex default: GROUP/ALIAS · ROLE)")
    scopes(spawn)
    initial_task = spawn.add_mutually_exclusive_group()
    initial_task.add_argument("--prompt", help="initial prompt to queue after registration")
    initial_task.add_argument("--task-file", metavar="FILE", help="read the initial prompt from a UTF-8 file, or - for standard input")
    spawn.add_argument("--no-preamble", dest="preamble", action="store_false",
                       help="leave out the room and identity lines before the first task")
    spawn.add_argument("--replace", action="store_true", help="retire an existing member at this alias")
    spawn.add_argument("--if-absent", action="store_true",
                       help="reuse a member already at this alias when its harness, role, scope and parent "
                            "match what is asked, and send it nothing; refuse when they differ")
    spawn.add_argument("--parent", metavar="REF", help="the member the new session works under (default: the caller)")
    spawn.add_argument("--cross-group", action="store_true", help="allow dispatch to another group")
    spawn.add_argument("--wait", action="store_true", help="wait until the spawned session finishes its turn")
    spawn.add_argument("--timeout", type=float, default=1800.0, metavar="SECONDS", help="wait deadline in seconds (default: 1800)")
    spawn.add_argument("--interval", type=float, default=5.0, metavar="SECONDS", help="live probe polling interval in seconds (default: 5)")
    spawn.add_argument("--notify", action=argparse.BooleanOptionalAction, default=None,
                       help="tell the caller when the new session stops (default: when the caller has an identity)")
    spawn.add_argument("--front", choices=("herdr",),
                       help="open the session's interactive CLI in a new Herdr pane instead of headless (claude)")
    spawn.add_argument("--herdr-session", metavar="NAME",
                       help="Herdr session for --front herdr (default: the caller's, else Herdr's default)")
    spawn.add_argument("--herdr-workspace", metavar="LABEL",
                       help="Herdr workspace label for --front herdr (default: the room name)")
    spawn.add_argument("--worktree", nargs="?", const=True, default=False, metavar="PATH",
                       help="work in a git worktree of the repository at --cwd, on branch ROOM/ALIAS "
                            "(default path: <repository>.worktrees/ROOM-ALIAS)")
    spawn.add_argument("--base", metavar="REF", help="where the --worktree branch starts (default: HEAD)")
    charter = spawn.add_mutually_exclusive_group()
    charter.add_argument("--charter", metavar="NAME",
                         help="built-in charter to put before the first task (default: the one --role names; "
                              "none for no charter)")
    charter.add_argument("--charter-file", metavar="FILE", help="your own charter, from a UTF-8 file")
    spawn.add_argument("--idempotency-key", metavar="KEY",
                       help="for MACHINE:GROUP/ALIAS: retrying with the same key creates the session there once; "
                            "on this machine it is refused, use --if-absent")
    # Plumbing that another machine's session-dns uses to spawn for one of its sessions.
    spawn.add_argument("--from-host", help=argparse.SUPPRESS)
    spawn.add_argument("--from", dest="from_ref", help=argparse.SUPPRESS)
    spawn.add_argument("--from-label", help=argparse.SUPPRESS)
    spawn.add_argument("--from-dispatch", help=argparse.SUPPRESS)

    staff = command(commands, "staff", "Create a room and its members from a manifest", "staff")
    staff.add_argument("manifest", nargs="?", metavar="MANIFEST|-", help="JSON manifest file, or '-' to read stdin")
    staff.add_argument("--template", action="store_true", help="print an example manifest")
    staff.add_argument("--dry-run", action="store_true", help="print the plan; create nothing")
    staff.add_argument("--jobs", type=int, default=3, metavar="N",
                       help="members created at the same time within a level (default: 3)")

    audit = command(commands, "audit", "Audit a room with a fresh secretary session and its report", "audit")
    audit.add_argument("room", metavar="ROOM")
    audit.add_argument("--harness", help="the secretary's harness (default: from the team file)")
    audit.add_argument("--model", help="the secretary's model (default: from the team file)")
    audit.add_argument("--effort", help="the secretary's effort (default: from the team file)")
    audit.add_argument("--to", metavar="REF", help="the secretary's parent, outside the room (default: the team's under)")
    audit.add_argument("--out", metavar="DIR", help="reports directory (default: the team file's, else .team/reports in the room's first scope)")
    audit.add_argument("--contract", metavar="FILE", help="acceptance contract (default: the team file's, else .team/CONTRACT.md in the room's first scope)")
    audit.add_argument("--lang", help="language of the report (default: the team file's lang, else English)")
    audit.add_argument("--wait", action="store_true", help="wait for the secretary, then print the verdict line")
    audit.add_argument("--timeout", type=float, default=1800.0, metavar="SECONDS",
                       help="--wait deadline in seconds (default: 1800)")
    audit.add_argument("--dry-run", action="store_true", help="print the task and the spawn; write and start nothing")

    spawn_cancel = command(commands, "spawn-cancel", "Release an interrupted spawn reservation", "spawn_cancel")
    spawn_cancel.add_argument("ref", metavar="GROUP/ALIAS")
    spawn_cancel.add_argument("--token", required=True, help="reservation token from group show")

    charter_command = command(commands, "charter", "Print the standing instruction of the caller's role", "charter")
    charter_command.add_argument("ref", nargs="?", metavar="REF", help="another member (default: the caller)")
    charter_command.add_argument("--list", dest="listing", action="store_true", help="list the built-in charters")

    whoami = command(commands, "whoami", "Show caller identity and nearby groups", "whoami")
    whoami.add_argument("--live", action="store_true", help="probe the harness for live state")

    status = command(commands, "status", "Show member status cards", "status")
    status.add_argument("ref", nargs="?", metavar="REF|@GROUP", help="session or group reference")
    status.add_argument("--live", action="store_true", help="probe the harness for live state")

    check_scope = command(commands, "check-scope", "Check paths or text against registered scopes", "check_scope")
    check_scope.add_argument("--path", dest="paths", metavar="PATH", action="append", nargs="+")
    check_scope.add_argument("--text")

    checkin = command(commands, "checkin", "Record a status or handoff for the caller", "checkin")
    checkin.add_argument("note")
    checkin.add_argument("--handoff")

    resolve = command(commands, "resolve", "Resolve a session reference", "resolve")
    resolve.add_argument("ref")

    read = command(commands, "read", "Read a session's main dialogue page by page: its last messages, "
                                     "its outline, or any range", "read")
    read.add_argument("ref", help="session to read; MACHINE:REF reads on another machine")
    position = read.add_argument_group("what to read (one of)")
    position.add_argument("--outline", action="store_true",
                          help="one line per message: index, time, role, length and a preview")
    position.add_argument("--compactions", action="store_true",
                          help="the outline's compaction rows only, each with its summary's length and preview "
                               "(Claude Code sessions; --from INDEX reads a summary)")
    position.add_argument("--last", type=int, metavar="N", help="the last N messages (default: 5)")
    position.add_argument("--first", type=int, metavar="N", help="the first N messages")
    position.add_argument("--from", dest="start", type=int, metavar="INDEX",
                          help="messages from this outline index (with --outline: rows from it)")
    position.add_argument("--count", type=int, metavar="N", help="with --from: at most N messages")
    read.add_argument("--pages", type=int, default=1, metavar="K",
                      help="up to K consecutive pages in one answer, 1 to 20 (default: 1)")
    read.add_argument("--cursor", metavar="TOKEN", help="continue a page (as printed in a Next: line)")
    paging(read)

    search = command(commands, "search", "Search a session or all active members of a group", "search")
    search.add_argument("ref", metavar="REF|@GROUP")
    search.add_argument("query")
    paging(search)

    send = command(commands, "send", "Queue a message at a turn boundary", "send")
    send.add_argument("ref", help="member alias, group/alias, a native HARNESS:ID reference, or @ROOM[:ROLE] for "
                                  "one letter to each member of a room (or each with that role)")
    message = send.add_mutually_exclusive_group(required=True)
    message.add_argument("text", nargs="?", metavar="TEXT|-", help="message text, or '-' to read stdin")
    message.add_argument("--task", help="message text")
    message.add_argument("--task-file", metavar="FILE", help="read the message from a UTF-8 file, or - for standard input")
    send.add_argument("--idempotency-key", metavar="KEY")
    send.add_argument("--cross-group", action="store_true", help="allow dispatch to another group")
    send.add_argument("--wait", action="store_true", help="wait until the target finishes its turn")
    send.add_argument("--timeout", type=float, default=1800.0, metavar="SECONDS", help="wait deadline in seconds (default: 1800)")
    send.add_argument("--interval", type=float, default=5.0, metavar="SECONDS", help="live probe polling interval in seconds (default: 5)")
    send.add_argument("--form", choices=("auto", "inline", "wake"), default="auto",
                      help="inline queues the whole text; wake stores it and queues a one-line notice (default: auto)")
    send.add_argument("--kind", choices=("task", "note", "question", "reply", "done", "failed", "settled"),
                      default=None, metavar="{task,note,question}",
                      help="message kind (default: task; note for @ROOM, where a task must be asked for)")
    send.add_argument("--rewake", action="store_true", help="deliver a notice even if an earlier one is still unread")
    send.add_argument("--notify", action=argparse.BooleanOptionalAction, default=None,
                      help="tell the caller when the target stops (default: on for another machine, else off)")
    # Plumbing that another machine's session-dns uses to send for one of its sessions.
    send.add_argument("--from-host", help=argparse.SUPPRESS)
    send.add_argument("--from", dest="from_ref", help=argparse.SUPPRESS)
    send.add_argument("--from-label", help=argparse.SUPPRESS)
    send.add_argument("--from-dispatch", help=argparse.SUPPRESS)
    send.add_argument("--reply-to", help=argparse.SUPPRESS)

    ask = command(commands, "ask", "Ask a session a question and return its answer", "ask")
    ask.description += (". Exit status: 0 answered, 3 settled-no-reply, 4 stalled, 5 failed, 6 unknown, "
                        "1 not sent, 2 usage")
    ask.add_argument("ref", nargs="?", help="member alias, group/alias, or a native HARNESS:ID reference")
    ask.add_argument("text", nargs="?", metavar="TEXT|-", help="the question, or '-' to read stdin")
    ask.add_argument("--task-file", metavar="FILE", help="read the question from a UTF-8 file, or - for standard input")
    ask.add_argument("--idempotency-key", metavar="KEY",
                     help="a repeated key sends nothing and looks at the earlier question again")
    ask.add_argument("--timeout", type=float, default=120.0, metavar="SECONDS",
                     help="how long to wait for the turn to end (default: 120)")
    ask.add_argument("--interval", type=float, default=5.0, metavar="SECONDS",
                     help="live probe polling interval in seconds (default: 5)")
    ask.add_argument("--expect-native", metavar="HARNESS:ID",
                     help="refuse to send unless the target is bound to this session")
    ask.add_argument("--cross-group", action="store_true", help="allow a question to another group")
    ask.add_argument("--dispatch", metavar="ID", help="look at an earlier ask again without sending")

    nudge = command(commands, "nudge", "Deliver the mail notice again to a session with unread mail", "nudge")
    nudge.add_argument("ref", help="member alias, group/alias, or a native HARNESS:ID reference")

    check = command(commands, "check", "Read the caller's new mail and mark it read", "check")
    check.add_argument("--peek", action="store_true", help="show new mail without marking it read")
    check.add_argument("--brief", action="store_true",
                       help="one line per unread message (id, sender, kind, age, first line, length); marks nothing")
    check.add_argument("--id", dest="message_id", metavar="ID",
                       help="show this one message whole and mark only it read")

    inbox = command(commands, "inbox", "List the caller's mail without marking it", "inbox")
    inbox.add_argument("--sent", action="store_true", help="list messages the caller sent")
    inbox.add_argument("--all", action="store_true", help="include mail already read with check")
    inbox.add_argument("--limit", type=int, default=20, metavar="N", help="maximum number of messages (default: 20)")
    inbox.add_argument("--since", metavar="ID", help="only messages written after this one, oldest first")
    inbox.add_argument("--full", action="store_true", help="with --sent: whole bodies instead of one-line previews")

    reply = command(commands, "reply", "Answer a message addressed to the caller", "reply")
    reply.add_argument("message_id", metavar="ID", help="message ID from check or inbox")
    answer = reply.add_mutually_exclusive_group(required=True)
    answer.add_argument("text", nargs="?", metavar="TEXT|-", help="reply text, or '-' to read stdin")
    answer.add_argument("--task-file", metavar="FILE", help="read the reply from a UTF-8 file, or - for standard input")
    reply.add_argument("--notify", action=argparse.BooleanOptionalAction, default=None,
                       help="tell the caller when the answered session stops (default: on when answering a "
                            "question, settled or done from a session the caller spawned)")

    report = command(commands, "report", "Report the caller's result to whoever gave it the work", "report")
    outcome = report.add_mutually_exclusive_group(required=True)
    outcome.add_argument("--done", metavar="SUMMARY", help="the work is finished")
    outcome.add_argument("--failed", metavar="SUMMARY", help="the work could not be finished")
    report.add_argument("--handoff", metavar="TEXT", help="next step for whoever continues")
    report.add_argument("--to", metavar="REF",
                        help="recipient instead of the default (the sender of the newest open task, else of the "
                             "newest unanswered question, else the parent); 'parent' names the caller's parent. "
                             "The report closes that recipient's newest open task, if it has one")

    tree = command(commands, "tree", "Show active members by who spawned them", "tree")
    tree.add_argument("ref", nargs="?", metavar="REF|@GROUP", help="subtree root or group")
    tree.add_argument("--live", action="store_true", help="probe the harness for live state")
    tree.add_argument("--all", dest="everything", action="store_true",
                      help="also show rooms with no activity for a week (left out and named below the tree "
                           "when no REF is given)")
    tree.add_argument("--subagents", action="store_true",
                      help="also list each member's subagents from its harness's records (read-only)")
    tree.add_argument("--watch", nargs="?", type=float, const=3.0, metavar="SECONDS",
                      help="redraw every SECONDS (default: 3) until interrupted")

    digest = command(commands, "digest", "Summarize a member's subtree or a room as evidence for an audit "
                                         "(read-only)", "digest")
    digest.add_argument("target", metavar="REF|@GROUP", help="subtree root or group")
    digest.add_argument("--since", metavar="TIME", help="ISO time (local without an offset) or a duration such "
                                                        "as 2h; closed work and reports before it are left out")
    digest.add_argument("--stale-after", metavar="DURATION", default="30m",
                        help="quiet time with open work after which a member is stalled (default: 30m)")
    digest.add_argument("--no-git", dest="git", action="store_false", help="skip the git facts")
    digest.add_argument("--no-live", dest="live", action="store_false", help="skip the live probe of each member")
    digest.add_argument("--out", metavar="FILE", help="also write the pack to FILE (text when it ends in .md or "
                                                      ".txt, else JSON)")
    digest.add_argument("--file", metavar="KIND", help="print one team file of the room instead: contract, board, "
                                                       "log or report (the newest audit report)")
    digest.add_argument("--at", metavar="TIMESTAMP", help="with --file report: the audit of that time (its `at`)")

    opener = command(commands, "open", "Bring a session in front of you in its app or terminal", "open_session")
    opener.add_argument("ref", metavar="REF", help="member reference or harness:id")
    opener.add_argument("--print", dest="print_only", action="store_true", help="only say what would be done")

    wait = command(commands, "wait", "Wait until one or more sessions finish running", "wait")
    wait.add_argument("refs", nargs="+", metavar="REF|@GROUP", help="session or @group references to wait on")
    wait_mode = wait.add_mutually_exclusive_group()
    wait_mode.add_argument("--all", dest="mode", action="store_const", const="all", help="wait until every target settles (default)")
    wait_mode.add_argument("--any", dest="mode", action="store_const", const="any", help="return as soon as any target settles")
    wait.set_defaults(mode="all")
    wait.add_argument("--timeout", type=float, default=1800.0, metavar="SECONDS", help="wait deadline in seconds (default: 1800)")
    wait.add_argument("--interval", type=float, default=5.0, metavar="SECONDS", help="live probe polling interval in seconds (default: 5)")

    mark_read = command(commands, "mark-read", "Mark sessions read in their harness when session-dns started "
                                               "every unread turn", "mark_read")
    mark_read.add_argument("refs", nargs="+", metavar="REF|@GROUP", help="session or @group references")

    dispatches = command(commands, "dispatches", "List dispatch receipts", "dispatches")
    dispatches.add_argument("--limit", type=int, metavar="N", help="maximum number of receipts to show")

    command(commands, "version", "Show this host's name, schema version and features", "version")

    hook = command(commands, "hook", "Claude Code hook: tell the session about new mail (reads the hook JSON "
                                     "on stdin, never fails a turn)", "hook")
    hook.add_argument("event", choices=("claude-stop",))
    # Listed for --help only: main() hands `mcp` to session_dns.mcp before this parser runs.
    command(commands, "mcp", "Serve these commands as MCP tools, on standard input/output or a local HTTP port "
                             "(session-dns mcp --help)", "mcp")

    machine = command(commands, "machine", "Manage other machines reached through ssh")
    machine_commands = machine.add_subparsers(title="commands", dest="machine_command", required=True)
    machine_add = command(machine_commands, "add", "Register a machine", "machine_add")
    machine_add.add_argument("name")
    machine_add.add_argument("--ssh", required=True, metavar="DEST", help="ssh destination, such as a Host alias")
    machine_add.add_argument("--command", dest="remote_command", default="session-dns", metavar="CMD",
                             help="how to run session-dns there (default: session-dns)")
    command(machine_commands, "list", "List machines", "machine_list")
    machine_remove = command(machine_commands, "remove", "Remove a machine", "machine_remove")
    machine_remove.add_argument("name")
    machine_check = command(machine_commands, "check", "Check that a machine runs a compatible session-dns",
                            "machine_check")
    machine_check.add_argument("name")

    outbox = command(commands, "outbox", "List or acknowledge mail stored here for another host", "outbox")
    outbox.add_argument("--for-host", required=True, metavar="HOST", help="host name of the fetching machine")
    outbox.add_argument("--ack", action="append", metavar="ID", help="mark a message fetched (repeatable)")
    outbox.add_argument("--probe", action="append", metavar="HARNESS:ID", help="also report a session's live state")

    sync = command(commands, "sync", "Fetch mail other machines hold for sessions here", "sync")
    sync.add_argument("machines", nargs="*", metavar="MACHINE",
                      help="machines to fetch from (default: every registered machine)")

    on = command(commands, "on", "Run a read-only command on another machine", "on")
    on.add_argument("machine")
    on.add_argument("args", nargs=argparse.REMAINDER, metavar="-- COMMAND ...")
    parser.epilog = _command_list(listing) + "\n\nRun `session-dns COMMAND --help` for a command's options."
    parser.everyday = _command_list(listing, everyday_only=True)
    return parser


def _prepare_arguments(parser, args):
    if args.operation == "read":
        from .reading import MAX_PAGES, selection
        if args.last is not None and args.last < 1:
            parser.error("--last must be a positive integer")
        if not 1 <= args.pages <= MAX_PAGES:
            parser.error(f"--pages must be between 1 and {MAX_PAGES}")
        try:
            selection(args.outline, args.first, args.start, args.count, args.last, args.cursor, args.offset,
                      args.snapshot, args.compactions)
        except Error as exc:
            parser.error(exc.message)
    if args.operation in ("read", "search"):
        if args.budget is not None and not 256 <= args.budget <= 64000:
            parser.error("--budget-chars must be between 256 and 64000")
        if args.offset is not None and args.offset < 0:
            parser.error("--offset must not be negative")
    if args.operation in ("dispatches", "inbox") and args.limit is not None and args.limit < 1:
        parser.error("--limit must be a positive integer")
    if args.operation == "suggest":
        try:
            discovery_timeout(args.timeout)
        except Error as exc:
            parser.error(exc.message)
    if args.operation in ("wait", "spawn", "send"):
        if not math.isfinite(args.timeout) or args.timeout <= 0:
            parser.error("--timeout must be a positive finite number")
        if not math.isfinite(args.interval) or args.interval <= 0:
            parser.error("--interval must be a positive finite number")
    if args.operation == "tree" and args.watch is not None and (not math.isfinite(args.watch) or args.watch <= 0):
        parser.error("--watch must be a positive finite number of seconds")
    if args.operation == "spawn" and args.wait and args.prompt is None and args.task_file is None:
        parser.error("spawn --wait requires --prompt or --task-file")
    if args.operation == "spawn" and args.front is None and (args.herdr_session or args.herdr_workspace):
        parser.error("--herdr-session and --herdr-workspace need --front herdr")
    if args.operation == "spawn" and args.base is not None and not args.worktree:
        parser.error("--base needs --worktree")
    if args.operation == "set_parent" and (args.dry_run or args.from_ref is not None) and not args.ref.startswith("@"):
        parser.error("--dry-run and --from are for parent @ROOM")
    if args.operation == "charter" and args.listing and args.ref is not None:
        parser.error("charter --list takes no member")

    if args.operation == "audit" and (not math.isfinite(args.timeout) or args.timeout <= 0):
        parser.error("--timeout must be a positive finite number")
    if args.operation == "staff":
        if args.template == (args.manifest is not None):
            parser.error("staff needs a manifest file, '-', or --template")
        if args.jobs < 1:
            parser.error("--jobs must be a positive integer")

    if args.operation == "check_scope":
        if args.paths is None and args.text is None:
            parser.error("check-scope requires --path or --text")
        if args.paths is not None:
            args.paths = [path for paths in args.paths for path in paths]

    if args.operation in ("send", "spawn"):
        task_file = vars(args).pop("task_file")
        if args.operation == "send":
            task = vars(args).pop("task")
        if task_file is not None:
            text = _task_text(task_file)
            if args.operation == "send":
                args.text = text
            else:
                args.prompt = text
        elif args.operation == "send":
            if task is not None:
                args.text = task
            elif args.text == "-":
                args.text = sys.stdin.read()
        if args.operation == "send" and not args.text.strip():
            parser.error("send requires a nonempty message")
        if args.operation == "spawn" and args.prompt is not None and not args.prompt.strip():
            parser.error("spawn requires a nonempty initial prompt when one is supplied")

    if args.operation == "ask":
        task_file = vars(args).pop("task_file")
        if args.dispatch is not None:
            if args.ref is not None or args.text is not None or task_file is not None:
                parser.error("ask --dispatch takes no target or question")
        else:
            if args.ref is None:
                parser.error("ask requires a target, or --dispatch ID")
            if task_file is not None:
                if args.text is not None:
                    parser.error("give the question as text or with --task-file, not both")
                args.text = _task_text(task_file)
            elif args.text == "-":
                args.text = sys.stdin.read()
            if args.text is None or not args.text.strip():
                parser.error("ask requires a nonempty question")

    if args.operation == "reply":
        task_file = vars(args).pop("task_file")
        if task_file is not None:
            args.text = _task_text(task_file)
        elif args.text == "-":
            args.text = sys.stdin.read()
        if not args.text.strip():
            parser.error("reply requires a nonempty message")

    if args.operation == "report":
        done = vars(args).pop("done")
        failed = vars(args).pop("failed")
        args.summary = done if done is not None else failed
        args.failed = failed is not None
        if not args.summary.strip():
            parser.error("report requires a nonempty summary")


def _one_line(value):
    return " ".join(str(value).split())


def _scopes_text(scopes):
    return ", ".join(scopes) or "—"


def _group_line(group):
    archived = " [archived]" if group.get("archived_at") else ""
    return f"{group['name']}{archived} -> {_scopes_text(group.get('scopes', []))}"


def _member_ref(member):
    group = member.get("group_name") or member.get("group")
    alias = member.get("alias")
    if group and alias:
        return f"{group}/{alias}"
    return alias or member.get("ref")


def _native_ref(member):
    harness = member.get("harness")
    native_id = member.get("native_id") or member.get("session")
    return f"{harness}:{native_id}" if harness and native_id else member.get("native_ref")


def _binding_line(member):
    parts = [_member_ref(member), _native_ref(member) or member.get("harness")]
    if member.get("id") is None and not member.get("group_name") and not member.get("alias"):
        parts.append("[unregistered]")
    if member.get("archived_at"):
        parts.append("[retired]")
    if member.get("role"):
        parts.append(_one_line(member["role"]))
    if member.get("scopes"):
        parts.append(_scopes_text(member["scopes"]))
    return " | ".join(part for part in parts if part)


def _state_text(member):
    state = member.get("state", "unknown")
    source = member.get("source")
    reason = member.get("reason")
    if source and reason:
        state = f"{state} ({source}: {_one_line(reason)})"
    elif source or reason:
        state = f"{state} ({_one_line(source or reason)})"
    return state


def _status_line(member, alias_only=False):
    parts = [
        member.get("alias") if alias_only else _member_ref(member),
        member.get("harness"),
        _state_text(member),
        member.get("role"),
        member.get("status_note"),
        member.get("last_active"),
    ]
    line = " | ".join(_one_line(part) if part else "—" for part in parts)
    return f"{line} | unread {member['unread']}" if member.get("unread") else line


def _binding_result(result):
    return _binding_line(result.get("member", result)) or _json(result, indent=2)


# ask's exit status says how the question ended, so a script need not parse the result to branch on it.
ASK_EXIT = {"answered": 0, "settled-no-reply": 3, "stalled": 4, "failed": 5, "unknown": 6}


def _ask_result(result):
    target = result["target"]
    head = [target["ref"] or f"{target['harness']}:{target['native_id']}", result["status"]]
    if result["reason_code"]:
        head.append(result["reason_code"])
    if result["answer_source"]:
        head.append(f"from {result['answer_source']}")
    head.append(f"message {result['dispatch_id']}")
    lines = [" | ".join(head)]
    if result.get("error"):
        lines.append(_one_line(result["error"].get("message") or ""))
    text = result["answer"] if result["answer"] is not None else result["partial_answer"]
    if text:
        if result["answer"] is None:
            lines.append("Written so far, not a final answer:")
        lines += ["", text]
    return "\n".join(lines)


def _parent_result(result):
    if "room" not in result:
        return f"{_binding_line(result['member'])} | under {result['parent'] or 'nobody'}"
    # parent @ROOM: one line per member moved or kept, one for the team file.
    lines = [f"Plan for room {result['room']} (dry run: nothing changed)"] if result["dry_run"] else []
    def who(ref, native):
        # The session too: an alias can be bound to another session than the one meant.
        return f"{ref} ({native})" if ref and native and ref != native else ref or native

    for member in result["members"]:
        if member["status"] == "kept":
            lines.append(f"{member['ref']}: kept under {who(member['parent'], member['parent_native'])}; to move "
                         f"it: {member['move_with'][0]}, or with the team: {member['move_with'][1]}")
        else:
            verb = "would move" if result["dry_run"] else "moved"
            lines.append(f"{member['ref']}: {verb} from {who(member['from'], member.get('from_native')) or 'nobody'} "
                         f"to {member['to'] or 'nobody'}")
    team_file, previous = result["team_file"], result["previous"]
    after = who(result["under"], result.get("under_native")) or "none"
    if (previous["under"], previous.get("under_native")) == (result["under"], result.get("under_native")):
        line = f"team file {team_file['path']}: under {after}, unchanged"
        if team_file["status"] != "unchanged":
            line += "; would update its members' parents" if result["dry_run"] else "; its members' parents updated"
    else:
        before = who(previous["under"], previous.get("under_native")) or "none"
        line = f"team file {team_file['path']}: {'would set' if result['dry_run'] else 'under'} {before} -> {after}"
    if not result["changed"]:
        line += "; nothing to change"
    lines.append(line)
    return "\n".join(lines)


def _leave_result(result):
    return f"{result['retired']} | retired"


def _group_result(result):
    group = result.get("group", result)
    lines = [_group_line(group)]
    if group.get("description"):
        lines.append(_one_line(group["description"]))
    lines.extend(_binding_line(member) for member in result.get("members", []))
    for reservation in result.get("reservations", []):
        parts = [reservation.get("alias"), "spawn pending", reservation.get("token")]
        lines.append(" | ".join(part for part in parts if part))
    return "\n".join(lines)


def _list_groups(result):
    return "\n".join(_group_line(group) for group in result["groups"]) or "No groups"


def _whoami(result):
    member = result.get("self")
    lines = [f"Self: {_binding_line(member)}" if member else f"Self: {result['caller']} | in no room"]
    if not member:
        if result.get("unread"):
            lines.append(f"  Unread: {result['unread']} (run session-dns check)")
        lines.append("  Mail reaches this address as it is. To join a room: session-dns join ROOM/ALIAS self")
    if member and member.get("state"):
        lines[0] += f" | {_state_text(member)}"
    if member and member.get("charter"):
        lines[0] += f" | charter {member['charter']}"
    if member and member.get("status_note"):
        lines.append(f"  Status: {_one_line(member['status_note'])}")
    if member and member.get("handoff_note"):
        lines.append(f"  Handoff: {_one_line(member['handoff_note'])}")
    if member and member.get("unread"):
        lines.append(f"  Unread: {member['unread']} (run session-dns check)")
    teammates = result.get("teammates", [])
    if teammates:
        lines.append("Teammates")
        lines.extend(_status_line(teammate, alias_only=True) for teammate in teammates)
    other_groups = result.get("other_groups", [])
    if other_groups:
        lines.append("Other groups")
        lines.extend(_group_line(group) for group in other_groups)
    return "\n".join(lines)


def _status(result):
    lines = []
    for member in result["members"]:
        lines.append(_status_line(member))
        if member.get("handoff_note"):
            lines.append(f"  Handoff: {_one_line(member['handoff_note'])}")
        if member.get("snippet"):
            lines.append(f"  Recent: {_one_line(member['snippet'])}")
    return "\n".join(lines) or "No active members"


def _scope_result(result):
    lines = [result["verdict"]]
    conflicts = set(result.get("conflicts", []))
    for match in result["matches"]:
        name = match["group"]
        conflict = " [other group]" if name in conflicts else ""
        scope = _scopes_text(match["scopes"]) if match["scopes"] else "matched by name"
        lines.append(f"{name}{conflict} -> {scope}")
        lines.extend(f"  {_binding_line(member)}" for member in match.get("teammates", []))
    return "\n".join(lines)


def _suggest_result(result):
    lines = [f"Discovery: {result['cwd']}"]
    lines.extend(_group_line(group) for group in result["groups"])
    for session in result["sessions"]:
        groups = ", ".join(session.get("matched_groups", []))
        reference = _native_ref(session)
        if session.get("is_subagent") is True:
            reference += " [subagent]"
        parts = [reference, session.get("title"), session.get("cwd"), groups]
        lines.append(" | ".join(_one_line(part) for part in parts if part))
    if len(lines) == 1 and result["discovery_complete"]:
        lines.append("No matching groups or unassigned sessions")
    if result.get("truncated"):
        lines.append("Session discovery truncated")
    for warning in result["warnings"]:
        lines.append(f"Warning: incomplete session discovery ({warning['source']} {warning['stage']}, "
                     f"{warning['code']}). {warning['message']}")
    return "\n".join(lines)


def _checkin_result(result):
    member = result.get("member", result)
    lines = [_binding_line(member)]
    if member.get("status_note"):
        lines.append(_one_line(member["status_note"]))
    if member.get("handoff_note"):
        lines.append(f"Handoff: {_one_line(member['handoff_note'])}")
    return "\n".join(lines)


def _format_timestamp(value):
    if isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        try:
            stamp = value / 1000 if abs(value) > 100_000_000_000 else value
            return datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (OSError, OverflowError, ValueError):
            return str(value)
    return str(value)


def _transcript(result, collection):
    messages = result.get(collection)
    if messages is None:
        return _json(result, indent=2)
    lines = []
    for message in messages:
        parts = []
        if message.get("role"):
            parts.append(str(message["role"]))
        if message.get("timestamp") is not None and message.get("timestamp") != "":
            parts.append(_format_timestamp(message["timestamp"]))
        heading = " ".join(part for part in parts if part)
        lines.append(f"{heading}\n{message.get('text', '')}" if heading else message.get("text", ""))
    if not lines:
        lines.append(f"No {collection}")
    if result.get("next_command"):
        lines.append(f"Next: {result['next_command']}")
    return "\n\n".join(lines)


def _read_result(result):
    from .reading import outline_line
    pages = result.get("pages")
    if not isinstance(pages, list):
        # An answer without pages, from an older session-dns on another machine.
        transcript = _transcript(result, "messages")
    else:
        parts = []
        for number, page in enumerate(pages, 1):
            if len(pages) > 1:
                parts.append(f"--- page {number} ---")
            if "outline" in page:
                parts.append("\n".join(outline_line(row) for row in page["outline"]) or "No rows to list")
            else:
                parts.append(_transcript({"messages": page["messages"]}, "messages"))
        ref = result.get("ref")
        if result.get("next_command"):
            parts.append(f"Next: {result['next_command']}")
        elif result.get("end") == "selection" and result.get("more_from") is not None:
            parts.append(f"End of the requested messages. Later ones: session-dns read {ref} "
                         f"--from {result['more_from']}")
        elif result.get("end") == "selection":
            parts.append(f"End of the requested messages. Later ones are listed by session-dns read {ref} --outline")
        elif result.get("end") == "history":
            parts.append("End of history: nothing follows.")
        transcript = "\n\n".join(parts)
    ref = _native_ref(result)
    if ref and result.get("machine"):
        ref = f"{result['machine']}:{ref}"
    return f"{ref}\n\n{transcript}" if ref else transcript


def _search_result(result):
    lines = []
    for entry in result["results"]:
        target = entry["target"]
        if entry.get("alias"):
            target = f"{entry['alias']} | {target}"
        if "result" in entry:
            lines.append(f"{target}\n\n{_transcript(entry['result'], 'matches')}")
        else:
            error = entry["error"]
            lines.append(f"{target} | {error['code']}: {error['message']}")
    return "\n\n".join(lines) or "No sessions to search"


def _next_after_send(result):
    """The Next: line after a task or question was sent, or None when nothing follows from it."""
    if (result.get("wait") or result.get("deduplicated") or result.get("kind") not in (None, "task", "question")
            or result.get("delivery_status") not in ("queued", "completed", "stored")):
        return None
    # Mail comes back only to a sender with an identity; a terminal can only wait.
    sender = bool(result.get("from_native_id"))
    if result.get("kind") == "question":
        return "Next: the answer arrives as mail; run session-dns check when its notice comes." if sender else None
    mail = "its report arrives as mail (session-dns check)"
    if (result.get("notice") or {}).get("mailbox"):
        # An application has no turn to wait for: it answers, if at all, by mail.
        return "Next: an answer arrives as mail (session-dns check)." if sender else None
    if result.get("form") in ("remote", "outbox"):
        return f"Next: {mail}." if sender else None
    target = f"{result['target_harness']}:{result['target_native_id']}"
    return f"Next: session-dns wait {target}" + (f", or carry on: {mail}." if sender else "")


def _receipt(result, next_line=True):
    dispatch_id = result.get("dispatch_id", result.get("id"))
    parts = [f"{dispatch_id} | {result['delivery_status']}"]
    if result.get("form") == "remote":
        parts.append(f"{result['target_machine']}:{result['target_ref']}")
        if result.get("remote_dispatch_id"):
            parts.append(f"remote {result['remote_dispatch_id']}")
    elif result.get("form") == "outbox":
        parts.append(f"{result['target_host']}:{result['target_harness']}:{result['target_native_id']} | in the outbox")
    elif result.get("target_harness") and result.get("target_native_id"):
        parts.append(f"{result['target_harness']}:{result['target_native_id']}")
    if result.get("form") == "wake":
        parts.append("form=wake")
    if result.get("kind") not in (None, "task"):
        parts.append(f"kind={result['kind']}")
    notice = result.get("notice") or {}
    if notice.get("coalesced"):
        parts.append("notice already delivered")
    elif notice.get("quiet"):
        parts.append("quiet note, no notice")
    elif notice.get("deferred"):
        waker = notice.get("waker") or {}
        parts.append(_deferred(notice.get("refused") or result.get("refused"))
                     + (f" (log {waker['log']})" if waker.get("log") else ""))
    elif notice.get("mailbox") or result.get("target_harness") == APP:
        # A listed row carries no notice: its target says it is a mailbox.
        parts.append("stored in the application's mailbox")
    elif result.get("form") == "wake":
        if notice.get("route"):
            parts.append(f"notice via {notice['route']}")
        elif result.get("target_harness") == "claude":
            # A Claude Code session reads it through its Stop hook or a check, without a front-end.
            parts.append("stored; the recipient reads it at its next turn end or check")
        else:
            parts.append("no notice route")
    for key in ("queue_id", "turn_id", "client_user_message_id", "idempotency_key", "error"):
        if result.get(key):
            parts.append(f"{key}={_one_line(result[key])}")
    if result.get("deduplicated"):
        parts.append("duplicate")
    line = " | ".join(parts)
    if result.get("watch"):
        line += "\n" + _watch_line(result["watch"])
    if result.get("wait"):
        return f"{line}\n{_wait_result(result['wait'])}"
    following = _next_after_send(result) if next_line else None
    return f"{line}\n{following}" if following else line


def _send_result(result):
    if "broadcast" not in result:
        return _receipt(result)
    # One line per member: who, then its receipt or its error.
    lines = []
    for entry in result["results"]:
        if entry.get("error"):
            lines.append(f"{entry['to']} | {entry['error']['code']}: {_one_line(entry['error']['message'])}")
        else:
            lines.append(f"{entry['to']} | {_receipt(entry['dispatch'], next_line=False)}")
    summary = f"{result['sent']} of {len(result['results'])} sent to {result['broadcast']} as {result['kind']}"
    lines.append(summary + (f", {len(result['errors'])} failed." if result["errors"] else "."))
    if result["kind"] in ("task", "question") and result["sent"]:
        lines.append(f"Next: session-dns wait @{result['room']}, or carry on: answers arrive as mail "
                     "(session-dns check).")
    return "\n".join(lines)


def _watch_line(watch):
    # A remote dispatch is watched by the follower of its machine, a local one by its own supervisor.
    name = "follower" if watch.get("machine") else "supervisor"
    if watch.get("error"):
        return f"{name}: {_one_line(watch['error'])}"
    return f"{name}: {watch.get('status') or 'started'}, log {watch['log']}"


# How much of a body a preview line of sent mail shows.
_PREVIEW = 100


def _preview(body):
    """The first line of a body, shortened to one line of _PREVIEW characters at most."""
    text = (body or "").strip()
    line = _one_line(text.split("\n", 1)[0])
    if len(line) > _PREVIEW:
        return line[:_PREVIEW - 1] + "…"
    return line + (" …" if "\n" in text else "")


def _message_text(message, sent=False, full=True):
    peer = f"to {message['to']}" if sent else f"from {message.get('from') or 'terminal'}"
    heading = f"[{message['kind']}] {peer} at {message['created_at']} | id {message['id']}"
    if message.get("reply_to"):
        heading += f" | re {message['reply_to']}"
    if sent or message.get("form") == "inline":
        heading += f" | {message['form']}, {message['delivery_status']}"
    if message.get("read_at"):
        heading += f" | read {message['read_at']}"
    if message.get("body") is None:
        body = "(body not stored)"
    else:
        body = message["body"] if full else _preview(message["body"])
    lines = [heading, body]
    if not sent and message.get("reply_command"):
        lines.append(f"Reply: {message['reply_command']}")
    return "\n".join(lines)


def _age(seconds):
    if seconds is None:
        return "?"
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if seconds >= size:
            return f"{seconds // size}{unit}"
    return f"{max(seconds, 0)}s"


def _check_result(result):
    messages = result["messages"]
    if result.get("brief"):
        if not messages:
            return f"No new messages for {result['self']}."
        lines = [f"{len(messages)} unread message(s) for {result['self']}, oldest first; none marked read. "
                 "Open one: session-dns check --id ID"]
        lines += [f"{m['id']} | {m['kind']} | from {m['from'] or 'terminal'} | {_age(m['age_seconds'])} ago | "
                  f"{m['body_length']} chars | {_one_line(m['first_line'])}" for m in messages]
        return "\n".join(lines)
    if result.get("opened"):
        return "\n\n".join([_message_text(messages[0]), f"{result['unread']} unread message(s) left."])
    if not messages:
        return f"No new messages for {result['self']}."
    header = f"{len(messages)} new message(s) for {result['self']}."
    scope = [result["scope"]] if result.get("scope") else []
    return "\n\n".join([header, *(_message_text(message) for message in messages), *scope])


def _deferred(refused):
    """Say why a notice waits: the target is busy, or its harness refused the delivery."""
    if not isinstance(refused, dict):
        return "target busy, notice deferred"
    code = " ".join(str(refused.get("code") or "refused").split())
    message = " ".join(str(refused.get("message") or "").split())
    if len(message) > 160:
        message = message[:157] + "..."
    return f"harness refused ({code}" + (f": {message}" if message else "") + "), notice deferred"


def _inbox_result(result, full=False):
    messages = result["messages"]
    if not messages:
        return "No messages"
    sent = result.get("sent")
    # Sent mail is the caller's own text: one line each is enough to find a message again.
    text = ("\n" if sent and not full else "\n\n").join(
        _message_text(message, sent=sent, full=full or not sent) for message in messages)
    return text + ("\n\nWhole bodies: session-dns inbox --sent --full, or --json." if sent and not full else "")


def _nudge_result(result):
    route = f"via {result['route']}" if result.get("route") else "no notice route"
    if result.get("deferred"):
        route = _deferred(result.get("refused"))
    return f"{result['target']} | {result['delivery_status']} | {route} | unread {result['unread']}"


def _report_result(result):
    lines = [_checkin_result(result["member"])] if result.get("member") else []
    if result.get("hint"):
        # Nobody received it: the ledger row is no delivery, so only the hint is shown.
        lines.append(f"{result['dispatch']['dispatch_id']} | recorded, nobody notified")
        lines.append(result["hint"])
        return "\n".join(lines)
    lines.append(_receipt(result["dispatch"]))
    question = result.get("unanswered")
    if question:
        lines.append(f"Question {question['id']} from {question['from'] or 'terminal'} is still unanswered: "
                     f"session-dns reply {question['id']} '...'")
    copy = result.get("parent_copy")
    if copy and copy.get("error"):
        lines.append(f"parent copy failed: {copy['error']['code']}: {_one_line(copy['error']['message'])}")
    elif copy:
        lines.append(f"parent told in a note: {copy['target_harness']}:{copy['target_native_id']}")
    return "\n".join(lines)


def _tree_result(result):
    lines = []

    def walk(node, depth):
        parts = [node["ref"], node["native"], node.get("role"), node.get("status_note")]
        if node.get("unread"):
            parts.append(f"unread {node['unread']}")
        if node.get("shown"):
            parts.append(f"shown {node['shown']}")
        if node.get("last_dispatch"):
            parts.append(f"last {node['last_dispatch']}")
        if node.get("in_flight"):
            parts.append(f"in flight {len(node['in_flight'])}")
        if node.get("state"):
            parts.append(node["state"])
        if node.get("blocked"):
            parts.append(f"blocked {node['blocked']['reason_code']}")
        lines.append("  " * depth + " | ".join(_one_line(part) for part in parts if part))
        lines.extend(_subagent_lines(node, depth + 1))
        for child in node["children"]:
            walk(child, depth + 1)

    for root in result["roots"]:
        walk(root, 0)
    quiet = result.get("quiet") or []
    hidden = []
    if quiet:
        names = ", ".join(f"{room['group']} (last {(room.get('last_activity') or 'never')[:10]})" for room in quiet)
        hidden = [f"Not shown, no activity for a week: {names}. Show them: session-dns tree --all. "
                  "End one that is finished: session-dns group archive <name>"]
    if not lines:
        return "\n".join(["No active members", *hidden])
    lines.extend(hidden)
    lines.append("History of a node: session-dns read <ref> --outline, then --first N or --from INDEX")
    return "\n".join(lines)


def _subagent_lines(node, depth):
    """One line per subagent under its member, marked so it is not taken for a member, indented by its depth
    below the member. A row whose parent is not listed names it."""
    rows = node.get("subagents") or []
    listed = {row.get("id") for row in rows}
    lines = []
    for row in rows:
        level = row.get("depth")
        level = level if isinstance(level, int) and not isinstance(level, bool) and level >= 1 else 1
        parent = row.get("parent")
        parts = [row.get("name") or row["id"], row.get("type"), row.get("model"), row.get("state"),
                 f"under {parent}" if parent and parent not in listed else None, row.get("summary")]
        line = "  " * (depth + level - 1) + "~ subagent " + " | ".join(
            _one_line(part) for part in parts if part)
        lines.append(line if len(line) <= 160 else line[:159] + "\u2026")
    more = (node.get("subagents_total") or 0) - len(rows)
    if more > 0:
        lines.append("  " * depth + f"~ {more} more subagent(s)")
    return lines


def _open_result(result):
    plan = result["open"]
    project = result.get("project") or {}
    where = " | ".join(part for part in (project.get("cwd"), project.get("branch")) if part)
    lines = [f"{result['ref']} | {result['native']}" + (f" | {where}" if where else "")]
    if plan["kind"] == "none" or not result.get("argv"):
        lines.append(f"{plan['kind']}: {plan.get('reason') or 'nothing to open'}")
    else:
        lines.append(f"{'opened' if result['performed'] else 'would run'}: {' '.join(result['argv'])}")
    return "\n".join(lines)


def _watch_tree(config, self_ref, arguments, interval, json_output):
    """Redraw the tree until interrupted. Each frame reads a fresh snapshot of the registry."""
    from .service import Service

    clear = sys.stdout.isatty() and not json_output
    try:
        while True:
            try:
                service = Service(config, self_ref=self_ref, readonly=True)
                try:
                    result = service.tree(**arguments)
                finally:
                    service.close()
                body = _json(result) if json_output else _tree_result(result)
            except Error as error:
                body = _json({"error": {"code": error.code, "message": error.message}}) if json_output else \
                    f"error: {error.code}: {error.message}"
            except (OSError, sqlite3.Error) as error:
                body = _json({"error": {"code": "registry_error", "message": str(error)}}) if json_output else \
                    f"error: registry_error: {error}"
            if json_output:
                print(body, flush=True)
            else:
                stamp = datetime.now().strftime("%H:%M:%S")
                # Clear and redraw in place on a terminal. Piped output gets one frame after another.
                frame = f"session-dns tree, every {interval:g}s, updated {stamp}. Ctrl-C stops.\n\n{body}"
                sys.stdout.write(("\x1b[H\x1b[2J" + frame + "\n") if clear else (frame + "\n\n"))
                sys.stdout.flush()
            time.sleep(interval)
    except KeyboardInterrupt:
        return 0


def _wait_result(result):
    status = "timed_out" if result.get("timed_out") else "settled"
    header = f"wait: {status} ({result.get('elapsed_seconds', 0)}s, mode={result.get('mode', 'all')})"
    settled = result.get("settled") or []
    pending = result.get("pending") or []
    if settled:
        header += f" | settled={', '.join(settled)}"
    if pending:
        header += f" | pending={', '.join(pending)}"
    cards = _status({"members": result.get("members", [])})
    for member in result.get("members", []):
        ref = _member_ref(member) or _native_ref(member)
        if member.get("state") == "blocked":
            cards += f"\n  {ref}: blocked, waiting at an approval or a question; it continues only after an answer"
        elif member.get("observed") is False:
            cards += f"\n  {ref}: not seen live; a session hosted in a terminal outside Herdr and Orca may still be working"
        elif member.get("observed"):
            cards += f"\n  {ref}: {member.get('state')}, observed in {member['observed']}"
        if member.get("read"):
            cards += f"\n  {ref}: {_read_text(member['read'])}"
    # Neither a member waiting for an answer nor an application mailbox has a turn to read.
    blocked = {_member_ref(m) or _native_ref(m) for m in result.get("members", [])
               if m.get("state") in ("blocked", "mailbox")}
    readable = [ref for ref in settled if ref not in blocked]
    if result.get("timed_out") and pending:
        following = f"Next: session-dns wait {' '.join(pending)}, or session-dns read {pending[0]} --last 3"
    elif len(readable) == 1:
        following = f"Next: session-dns read {readable[0]} --last 3"
    elif readable:
        following = f"Next: session-dns read REF --last 3, for REF in {', '.join(readable)}"
    else:
        following = None
    text = f"{header}\n{cards}" if cards else header
    return f"{text}\n{following}" if following else text


def _read_text(read):
    """A mark-read outcome: marked (n turns), read, unsupported, or kept with its reason."""
    text = read["status"]
    if read.get("turns") is not None:
        text += f" ({read['turns']} turn{'s' if read['turns'] != 1 else ''})"
    if read.get("reason"):
        text += f", {read['reason']}"
    return text


def _mark_read_result(result):
    lines = []
    for entry in result["targets"]:
        lines.append(f"{entry['target']}: {_read_text(entry)}")
    return "\n".join(lines)


def _spawn_result(result):
    if result.get("machine"):
        return _remote_spawn_result(result)
    lines = [_binding_result(result)]
    if result.get("spawn") == "reused":
        return lines[0] + " | reused, nothing sent"
    ref = _member_ref(result["member"]) or _native_ref(result["member"])
    lines.extend(_spawn_extras(result))
    if result.get("front"):
        front = result["front"]
        lines.append(f"Herdr session {front['session']} | pane {front['pane_id']} | agent {front['agent']}")
    if result.get("dispatch"):
        lines.append(_receipt(result["dispatch"], next_line=False))
    if result.get("wait"):
        lines.append(_wait_result(result["wait"]))
    if result.get("watch"):
        lines.append(_watch_line(result["watch"]))
    if not result.get("dispatch"):
        lines.append(f"Next: session-dns send {ref} '<task>'")
    elif not result.get("wait"):
        lines.append(f"Next: session-dns wait {ref}, or carry on: it reports with session-dns report, "
                     "which arrives as mail (session-dns check).")
    return "\n".join(lines)


def _spawn_extras(result):
    lines = []
    worktree = result.get("worktree")
    if worktree:
        lines.append(f"Worktree {worktree['path']} | branch {worktree['branch']} | "
                     + (f"created from {worktree['base']}" if worktree.get("created") else "reused"))
    if result.get("charter"):
        lines.append(f"Charter {result['charter']} (session-dns charter {_member_ref(result['member'])})")
    lines.extend(f"warning: {warning}" for warning in result.get("warnings") or ())
    return lines


def _charter_result(result):
    if "charters" in result:
        return "\n".join(f"{item['name']} | {item['summary']}" for item in result["charters"]) or "No charters"
    if not result.get("text"):
        return f"{result['ref']} has no charter."
    return result["text"]


def _remote_spawn_result(result):
    """A session another machine created: its reference there, then the first task as a remote dispatch."""
    member = result["member"]
    head = [member["ref"], f"{member['harness']}:{member['native_id']}"]
    if member.get("role"):
        head.append(_one_line(member["role"]))
    lines = [" | ".join([" ".join(head), result.get("spawn") or "created"])]
    if result.get("spawn") == "reused":
        return lines[0] + ", nothing sent"
    if result.get("front"):
        front = result["front"]
        lines.append(f"Herdr session {front['session']} | pane {front['pane_id']} | agent {front['agent']} "
                     f"| on {result['machine']}")
    if result.get("worktree"):
        worktree = result["worktree"]
        lines.append(f"Worktree {worktree['path']} | branch {worktree['branch']} | on {result['machine']}")
    if result.get("charter"):
        lines.append(f"Charter {result['charter']}")
    if result.get("dispatch"):
        lines.append(_receipt(result["dispatch"], next_line=False))
    if result.get("watch"):
        lines.append(_watch_line(result["watch"]))
    lines.append(f"Next: carry on: it reports with session-dns report, which arrives as mail (session-dns check). "
                 f"Read it with session-dns read {member['ref']}.")
    return "\n".join(lines)


def _spawn_cancel_result(result):
    return f"{result['released']} | reservation released"


def _digest_result(result):
    from .digest import render
    return render(result)


def _dispatches(result):
    # A listing is a record, not a send just made: no row gets a next step.
    return "\n".join(_receipt(receipt, next_line=False) for receipt in result["dispatches"]) or "No dispatches"


def _version_result(result):
    return f"{result['host']} | schema {result['schema']} | {', '.join(result['features'])}"


def _machine_line(machine):
    parts = [machine["name"], f"ssh {machine['ssh']}", machine["command"]]
    if machine.get("remote_host"):
        parts.append(f"host {machine['remote_host']}")
    return " | ".join(parts)


def _machine_check_result(result):
    parts = [result["machine"], "reachable", f"host {result.get('remote_host') or 'unknown'}",
             f"schema {result['schema']}" if result.get("schema") else "schema unknown"]
    parts.append(f"missing {', '.join(result['missing'])}" if result["missing"] else "compatible")
    return " | ".join(parts)


def _outbox_result(result):
    lines = [f"[{m['kind']}] {m['id']} from {m['from'] or 'terminal'} to {m['to']}: {_one_line(m['body'])}"
             for m in result["messages"]]
    return "\n".join(lines) or f"No mail waiting on {result['host']}"


def _sync_result(result):
    lines = []
    for item in result["machines"]:
        if item.get("error"):
            lines.append(f"{item['machine']} | error {item['error']['code']}: {item['error']['message']}")
            continue
        line = f"{item['machine']} | imported {len(item['imported'])} | already imported {item['duplicates']}"
        lines.append(line + "".join(f" | {e['id']}: {e['code']}" for e in item["errors"]))
    return "\n".join(lines) or "No machines to fetch from"


def _staff_result(result):
    from .staffing import render
    return render(result)


def _audit_result(result):
    from .audit import render
    return render(result)


def _call(service, operation, arguments):
    if operation == "audit":
        from .audit import audit
        return audit(service, **arguments)
    if operation == "staff":
        from . import staffing
        manifest, base = staffing.load(arguments.pop("manifest"))
        arguments.pop("template")
        return staffing.staff(service, manifest, base_dir=base, **arguments)
    return getattr(service, operation)(**arguments)


def _json(value, indent=None):
    return json.dumps(value, ensure_ascii=False, indent=indent)


_FORMATTERS = {
    "group_create": _group_result,
    "group_update": _group_result,
    "group_list": _list_groups,
    "group_show": _group_result,
    "group_archive": _group_result,
    "join": _binding_result,
    "set_parent": _parent_result,
    "ask": _ask_result,
    "leave": _leave_result,
    "suggest": _suggest_result,
    "spawn": _spawn_result,
    "spawn_cancel": _spawn_cancel_result,
    "staff": _staff_result,
    "audit": _audit_result,
    "charter": _charter_result,
    "whoami": _whoami,
    "status": _status,
    "check_scope": _scope_result,
    "checkin": _checkin_result,
    "resolve": _binding_result,
    "read": _read_result,
    "search": _search_result,
    "send": _send_result,
    "nudge": _nudge_result,
    "check": _check_result,
    "inbox": _inbox_result,
    "reply": _receipt,
    "report": _report_result,
    "tree": _tree_result,
    "digest": _digest_result,
    "open_session": _open_result,
    "wait": _wait_result,
    "mark_read": _mark_read_result,
    "dispatches": _dispatches,
    "version": _version_result,
    "machine_add": _machine_line,
    "machine_list": lambda result: "\n".join(_machine_line(m) for m in result["machines"]) or "No machines",
    "machine_remove": lambda result: f"removed {_machine_line(result['removed'])}",
    "machine_check": _machine_check_result,
    "outbox": _outbox_result,
    "sync": _sync_result,
}


def _print_error(code, message, details, json_output, advice=()):
    if json_output:
        error = {"code": code, "message": message}
        if details:
            error["details"] = details
        print(_json({"error": error, **({"advice": list(advice)} if advice else {})}))
    else:
        print(f"session-dns: {code}: {message}", file=sys.stderr)
        if details:
            print(_json(details, indent=2), file=sys.stderr)
        for line in advice:
            print(f"session-dns: warning: {line}", file=sys.stderr)


def _hook(args):
    """A Claude Code hook. The session is the hook's session_id on stdin, never --self or the environment.
    It must never fail a turn: any problem prints nothing and exits 0."""
    try:
        event = args[0] if args else None
        # Only Stop: a prompt hook's context can be ignored by the turn it starts, and every prompt ends in a Stop.
        if event != "claude-stop":
            return 0
        payload = json.loads(sys.stdin.read() or "null")
        session = payload.get("session_id") if isinstance(payload, dict) else None
        if not isinstance(session, str) or not session:
            return 0
        from .service import Service
        text = Service.hook_notice(Config.from_env(), session)
        if not text:
            return 0
        sys.stdout.write(json.dumps({"decision": "block", "reason": text}) + "\n")
    except BaseException:  # noqa: B902 - including a registry the helper guard refused.
        pass
    return 0


def _late_notice(args):
    """Hidden: the notice due now for one session, as one JSON line {"notice": text or null}. An adapter's
    detached runner asks this when its turn can start. A failure exits 1 so the runner sends its own text."""
    try:
        from .service import Service
        print(json.dumps({"notice": Service.late_notice(Config.from_env(), args[0])}))
    except BaseException:  # noqa: B902 - the runner fails open on any problem.
        return 1
    return 0


def _task_text(path):
    """The text of --task-file: a UTF-8 file, or standard input for `-`, the same in every command."""
    return sys.stdin.read() if path == "-" else Path(path).read_bytes().decode("utf-8")


def main(argv=None):
    portable.utf8_stdio()
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["late-notice"] and len(argv) == 2:
        return _late_notice(argv[1:])
    if argv[:1] == ["hook"]:
        # Before any option parsing: a hook runs with whatever arguments and environment the session has.
        return _hook(argv[1:])
    if argv[:1] == ["mcp"]:
        # A server with its own options; it runs every other command as a child process.
        from .mcp import main as serve
        return serve(argv[1:])
    option_args = argv[:argv.index("--")] if "--" in argv else argv
    json_output = "--json" in option_args
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
        json_output = getattr(args, "json", False)
        _prepare_arguments(vars(args).pop("usage_parser"), args)
    except UsageError as error:
        if not json_output and error.parser is parser and "required: command" in str(error):
            # No command at all: the everyday commands, not an error message.
            parser.print_usage(sys.stderr)
            print(f"\n{parser.everyday}\n\nRun `session-dns --help` for all commands.", file=sys.stderr)
            return 2
        if not json_output:
            error.parser.print_usage(sys.stderr)
        _print_error("usage_error", str(error), None, json_output)
        return 2
    except (OSError, UnicodeError) as error:
        _print_error("input_error", str(error), None, json_output)
        return 1

    from .service import Service

    arguments = vars(args)
    operation = arguments.pop("operation")
    if operation == "mcp":
        # The server has its own options, so its word comes first (see the top of this function).
        _print_error("usage_error", "Put mcp first: session-dns mcp [--db FILE] [--host HOST] ... "
                     "(session-dns mcp --help).", None, json_output)
        return 2
    db = arguments.pop("db", None)
    host = arguments.pop("host", None)
    self_ref = arguments.pop("self_ref", None)
    for key in ("command", "group_command", "machine_command", "json"):
        arguments.pop(key, None)
    if operation == "on":
        arguments["json_output"] = json_output
    if operation == "staff" and arguments["template"]:
        from .staffing import TEMPLATE
        print(_json(TEMPLATE, indent=2))
        return 0
    watch = arguments.pop("watch", None)
    full = arguments.pop("full", False)
    if watch is not None:
        try:
            config = Config.from_env(db=db, host=host)
        except Error as error:
            _print_error(error.code, error.message, error.details, json_output)
            return 1
        return _watch_tree(config, self_ref, arguments, watch, json_output)

    advice = []
    try:
        config = Config.from_env(db=db, host=host)
        readonly = operation in _READONLY_OPERATIONS or (
            operation in _OPTIONAL_CACHE_OPERATIONS and not Path(config.db).expanduser().exists()
        ) or (operation in ("staff", "audit", "set_parent") and arguments["dry_run"])
        service = Service(config, self_ref=self_ref, readonly=readonly)
        try:
            result = _call(service, operation, arguments)
        finally:
            # A harness service the command used and that needs attention (an out-of-date Codex App Server)
            # is named even when the command failed: the failure may be its symptom.
            advice = service.advice()
            service.close()
    except Error as error:
        _print_error(error.code, error.message, error.details, json_output, advice)
        return 1
    except (OSError, sqlite3.Error) as error:
        _print_error("registry_error", str(error), None, json_output, advice)
        return 1

    if operation == "on":
        # The other machine's output and exit status, unchanged.
        sys.stdout.write(result["stdout"])
        sys.stderr.write(result["stderr"])
        return result["returncode"]
    if json_output:
        if advice and isinstance(result, dict):
            result = {**result, "advice": advice}
        print(_json(result))
    else:
        format_result = _FORMATTERS.get(operation)
        if operation == "inbox":
            print(_inbox_result(result, full=full))
        elif operation == "digest" and "schema_version" not in result:
            # One team file (--file): its text exactly as it is, nothing added.
            sys.stdout.write(result["text"])
        else:
            print(format_result(result) if format_result else _json(result, indent=2))
        for line in advice:
            print(f"Warning: {line}")

    if operation == "ask":
        return ASK_EXIT[result["status"]]
    if operation == "staff":
        from .staffing import exit_status
        return exit_status(result)
    receipt = result.get("dispatch", result)
    failed_delivery = bool(receipt and receipt.get("delivery_status") in {"pending", "unknown", "failed"})
    wait_timed_out = bool(result.get("timed_out") or (result.get("wait") or {}).get("timed_out"))
    return int(failed_delivery or wait_timed_out or bool(result.get("errors")))
