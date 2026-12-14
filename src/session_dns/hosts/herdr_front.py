"""spawn --front herdr: start a harness's interactive CLI in a new Herdr pane instead of a headless session.

The person can watch the pane and take over. session-dns knows the member's native ID before the agent starts:
it chooses a Claude Code session's ID, and it creates a Codex thread first and resumes it in the pane. The pane is
recorded as the member's Herdr location, marked as opened by spawn, and from then on mail reaches it like any
session shown in Herdr: stored, with a notice line typed when the agent is idle. No headless turn runs in it while
the pane shows it: the Claude Code adapter queues turns only into sessions it created itself, and the service
routes a Codex thread that an opened pane still shows through the pane (Service._takes_turns).

Placement: one Herdr workspace per room (label: the room name, created when absent) and one tab per member
(label: the alias), all created without focus, so the person's current workspace, tab and focus stay as they are.
"""

import os
import re
import time
import uuid

from ..models import Error
from . import error_code

FRONTS = ("herdr",)
# Harnesses whose session ID session-dns knows before their CLI starts in a pane.
HARNESSES = ("claude", "codex")
# Herdr's Claude Code integration reports the session ID when the CLI starts; its Codex integration only when the
# first turn starts (Codex runs its SessionStart hooks then), so nothing is waited for before the first notice.
_REPORTS_AT_START = ("claude",)
# After the first notice, how long spawn looks for Herdr's report of a Codex session's ID.
_CONFIRM_WAIT = 15.0
# The location field that marks a pane spawn --front opened (see Service._takes_turns).
OPENED = "opened"
# Herdr's own readiness wait for the agent, in milliseconds. The process gets a few seconds more.
_START_TIMEOUT_MS = 60000
# A new pane's shell needs a moment before it sits at its prompt; Herdr refuses agent start until then.
_SHELL_WAIT = 15.0
_SHELL_POLL = 0.5
# Herdr finds Claude Code ready while its SessionStart hooks still run, and Enter typed then is lost: the notice
# stays unsent in the input box (Herdr reports agent_prompt_stalled). Herdr's Claude Code integration reports the
# session ID from that hook, so the first notice waits until Herdr shows the ID, then a moment more. Without the
# integration the ID never shows, and the notice goes after the whole wait.
_SESSION_WAIT = 45.0
_SETTLE = 1.0
_TIMEOUT = 10
# Identity variables a pane must not inherit from the Herdr server's environment: the new session is its own
# caller, not the process that started the server.
_IDENTITY = ("CODEX_THREAD_ID", "DSH_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID", "CLAUDE_CODE_SESSION_ID",
             "CLAUDECODE")
# Harnesses whose session ID session-dns cannot learn reliably when it starts their CLI in a pane.
_REFUSALS = {
    "agy": "Antigravity has no option to choose a new session's ID, and Herdr learns an agy session's ID only "
           "through its antigravity-cli integration. session-dns would not know which member the pane is.",
}
_NAME = re.compile(r"[^a-z0-9_-]+")


def check(harness, front, hosts, session=None, env=None):
    """Return (Herdr host, Herdr session name) for a spawn into front, or raise before anything is created."""
    if front not in FRONTS:
        raise Error("invalid_argument", f"Unknown front-end {front!r}. Supported: {', '.join(FRONTS)}.")
    if harness not in HARNESSES:
        raise Error("unsupported_front", _REFUSALS.get(harness) or
                    f"{harness} sessions cannot be opened in Herdr by session-dns.", harness=harness, front=front)
    host = next((item for item in hosts if item.name == "herdr"), None)
    if host is None or not host.available(host.config):
        raise Error("front_unavailable", "The Herdr host is not enabled: herdr is not on PATH (SESSION_DNS_HERDR), "
                    "or SESSION_DNS_HOSTS leaves it out. Mail could not reach the pane.", front=front)
    status, listing, _ = host._herdr("session", "list", "--json")
    sessions = (listing or {}).get("sessions") if status == 0 and isinstance(listing, dict) else None
    if not isinstance(sessions, list):
        raise Error("front_unavailable", "Could not list Herdr sessions with herdr session list.", front=front)
    running = [item for item in sessions if isinstance(item, dict) and item.get("running")]
    if session is None:
        env = os.environ if env is None else env
        # Inside a Herdr pane, the caller's own session; otherwise Herdr's default session.
        session = env.get("HERDR_SESSION") or next(
            (item.get("name") for item in running if item.get("default")), None)
    if not session or session not in [item.get("name") for item in running]:
        raise Error("front_unavailable", f"No running Herdr session {session or '(default)'}. Start it with "
                    f"herdr{' --session ' + session if session else ''} (the TUI) or herdr"
                    f"{' --session ' + session if session else ''} server, then spawn again.",
                    front=front, herdr_session=session)
    return host, session


def agent_name(group, alias):
    """A Herdr agent name: [a-z][a-z0-9_-]{0,31}, unique among live agents thanks to a random suffix."""
    base = _NAME.sub("-", f"{group}-{alias}".lower()).strip("-") or "session"
    if not base[0].isalpha():
        base = "s" + base
    return f"{base[:27]}-{uuid.uuid4().hex[:4]}"


def start(host, session, group, alias, cwd, harness="claude", model=None, effort=None, name=None,
          workspace=None, sleep=time.sleep, clock=time.monotonic, adapter=None):
    """Open a pane for group/alias and start the agent in it. Returns a receipt with threadId and where.

    adapter is the harness adapter; for Codex it creates the thread (CodexAdapter.create) before any pane opens.
    """
    label = workspace or group

    def herdr(*args, timeout=_TIMEOUT):
        status, output, errors = host._herdr(*args, session=session, timeout=timeout)
        result = (output or {}).get("result") if isinstance(output, dict) else None
        return status, result if isinstance(result, dict) else {}, error_code(errors, output)

    def failed(code, message, **details):
        return Error(code, message, front="herdr", herdr_session=session, **details)

    if harness == "codex":
        # Codex cannot be told a new session's ID: the thread is created first and the pane resumes it. The CLI
        # runs its own App Server (--no-daemon), so the managed daemon never loads the thread while the pane has
        # it, and Codex runs its hooks in the pane, where Herdr's integration can report the ID.
        try:
            created = adapter.create(cwd, model=model, effort=effort, name=name or f"{group}/{alias}")
        except Error as exc:
            # The bridge may have created the thread and then failed a later step (naming it, or confirming): the
            # start receipt goes on, so spawn keeps what the thread works in and says how to claim it.
            receipt = exc.details.get("receipt") if isinstance(exc.details.get("receipt"), dict) else {}
            started = {key: exc.details[key] for key in ("receipt", "unconfirmed") if key in exc.details}
            if receipt.get("threadId"):
                started["native"] = f"{harness}:{receipt['threadId']}"
            outcome = (f"The thread {receipt['threadId']} was created; no pane was opened and nothing was registered."
                       if receipt.get("threadId") else
                       "The thread may exist; no pane was opened and nothing was registered."
                       if exc.details.get("unconfirmed") else "Nothing was opened or registered.")
            raise failed("front_failed", f"Codex could not create the thread ({exc.code}): {exc.message} {outcome}",
                         **started) from exc
        thread = created["threadId"]
        # The thread exists from here on: a later failure names it, so spawn keeps what the thread works in and
        # says how to claim the thread.
        made = {"native": f"{harness}:{thread}"}
        kept = f" The Codex thread {thread} was created and is kept."
        native_args = ["resume", thread, "--no-daemon", *(["-m", model] if model else []),
                       *(["-c", f"model_reasoning_effort={effort}"] if effort else [])]
    else:
        thread = str(uuid.uuid4())
        made, kept = {}, ""
        native_args = ["--session-id", thread, *(["--model", model] if model else []),
                       *(["--effort", effort] if effort else []), "-n", name or f"{group}/{alias}"]
    env = [item for variable in _IDENTITY for item in ("--env", f"{variable}=")]
    status, listing, code = herdr("workspace", "list")
    if status != 0:
        raise failed("front_failed", f"herdr workspace list failed ({code or status}).{kept}", **made)
    found = next((item for item in listing.get("workspaces") or []
                  if isinstance(item, dict) and item.get("label") == label), None)
    if found:
        status, created, code = herdr("tab", "create", "--workspace", found["workspace_id"], "--cwd", cwd,
                                      "--label", alias, "--no-focus", *env)
    else:
        status, created, code = herdr("workspace", "create", "--cwd", cwd, "--label", label, "--no-focus", *env)
    pane = (created.get("root_pane") or {}).get("pane_id")
    tab = (created.get("tab") or {}).get("tab_id")
    if status != 0 or not pane:
        raise failed("front_failed", f"Herdr could not create a {'tab' if found else 'workspace'} for "
                     f"{group}/{alias} ({code or status}).{kept}", **made)
    if not found and tab:
        # A new workspace comes with one tab: name it after the member, as later tabs are.
        herdr("tab", "rename", tab, alias)
    where = {"host": "herdr", "session": session, "pane_id": pane, "tab_id": tab}
    agent = agent_name(group, alias)
    native = f"{harness}:{thread}"
    deadline = clock() + _SHELL_WAIT
    while True:
        status, started, code = herdr("agent", "start", agent, "--kind", harness, "--pane", pane,
                                      "--timeout", str(_START_TIMEOUT_MS), "--", *native_args,
                                      timeout=_START_TIMEOUT_MS / 1000 + 5)
        if status == 0 or code != "agent_pane_busy" or clock() >= deadline:
            break
        sleep(_SHELL_POLL)
    if status == 0:
        seen = started.get("agent") or {}
        reported = _waited(herdr, agent, thread, seen, _SESSION_WAIT if harness in _REPORTS_AT_START else 0,
                           sleep, clock)
        sleep(_SETTLE)
        state = seen.get("agent_status") or "idle"
        return {"status": "created", "threadId": thread, "agent": agent, "session_reported": reported,
                "where": {**where, "agent_status": state}, **({"model": model} if model else {})}
    look = f"Look at Herdr session {session}, pane {pane} (herdr --session {session} agent read {agent})."
    if code == "agent_not_ready":
        raise failed("front_not_ready", f"{harness} in the new Herdr pane is waiting at a prompt during startup, "
                     f"for example folder trust. session-dns answers no prompts and registered nothing. {look} "
                     "Once it is ready, register it with the commands that follow.",
                     pane_id=pane, agent=agent, native=native)
    if status is None:
        raise failed("front_failed", f"{harness} did not become ready in the new Herdr pane in time; nothing "
                     f"was registered. {look}", pane_id=pane, agent=agent, native=native)
    if code == "agent_pane_busy" and tab:
        # The shell never reached its prompt: the pane shows nothing worth keeping.
        herdr("tab", "close", tab)
        raise failed("front_failed", "The new Herdr pane's shell did not reach its prompt; its tab was closed and "
                     f"nothing was registered.{kept}", agent=agent, **made)
    raise failed("front_failed", f"herdr agent start failed ({code or status}); nothing was registered. {look}",
                 pane_id=pane, agent=agent, native=native)


def _waited(herdr, agent, thread, seen, wait, sleep, clock):
    """Whether Herdr reports thread as the agent's session, asking again for up to wait seconds. seen is the
    agent as Herdr last showed it, updated in place."""
    deadline = clock() + wait
    while True:
        identity = seen.get("agent_session")
        if isinstance(identity, dict) and str(identity.get("value", "")).lower() == thread:
            return True
        if clock() >= deadline:
            return False
        sleep(_SHELL_POLL)
        got, info, _ = herdr("agent", "get", agent)
        if got == 0:
            seen.clear()
            seen.update(info.get("agent") or {})


def confirm(host, session, receipt, harness, sleep=time.sleep, clock=time.monotonic):
    """After the first notice: whether Herdr now reports the session ID of the agent start() opened. Codex
    reports it once that notice starts its first turn; other harnesses keep what start() saw."""
    if receipt.get("session_reported") or harness in _REPORTS_AT_START:
        return bool(receipt.get("session_reported"))

    def herdr(*args):
        status, output, _ = host._herdr(*args, session=session, timeout=_TIMEOUT)
        result = (output or {}).get("result") if isinstance(output, dict) else None
        return status, result if isinstance(result, dict) else {}, None

    return _waited(herdr, receipt["agent"], receipt["threadId"], {}, _CONFIRM_WAIT, sleep, clock)
