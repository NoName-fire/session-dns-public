"""spawn --front herdr: start a harness's interactive CLI in a new Herdr pane instead of a headless session.

The person can watch the pane and take over. session-dns chooses the session ID, so it knows the member's native
ID before the agent starts; the pane is recorded as the member's Herdr location, and from then on mail reaches it
like any session shown in Herdr: stored, with a notice line typed when the agent is idle. No headless turn runs in
it: the adapter queues turns only into sessions it created itself.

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
    "codex": "Codex has no option to choose a new session's ID, and Herdr reports a Codex session's ID only "
             "through its Codex integration, which did not report it for a newly started Codex. session-dns "
             "would not know which member the pane is.",
    "agy": "Antigravity has no option to choose a new session's ID, and Herdr learns an agy session's ID only "
           "through its antigravity-cli integration. session-dns would not know which member the pane is.",
}
_NAME = re.compile(r"[^a-z0-9_-]+")


def check(harness, front, hosts, session=None, env=None):
    """Return (Herdr host, Herdr session name) for a spawn into front, or raise before anything is created."""
    if front not in FRONTS:
        raise Error("invalid_argument", f"Unknown front-end {front!r}. Supported: {', '.join(FRONTS)}.")
    if harness != "claude":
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
          workspace=None, sleep=time.sleep, clock=time.monotonic):
    """Open a pane for group/alias and start the agent in it. Returns a receipt with threadId and where."""
    label = workspace or group

    def herdr(*args, timeout=_TIMEOUT):
        status, output, errors = host._herdr(*args, session=session, timeout=timeout)
        result = (output or {}).get("result") if isinstance(output, dict) else None
        return status, result if isinstance(result, dict) else {}, error_code(errors, output)

    def failed(code, message, **details):
        return Error(code, message, front="herdr", herdr_session=session, **details)

    env = [item for variable in _IDENTITY for item in ("--env", f"{variable}=")]
    status, listing, code = herdr("workspace", "list")
    if status != 0:
        raise failed("front_failed", f"herdr workspace list failed ({code or status}).")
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
                     f"{group}/{alias} ({code or status}).")
    if not found and tab:
        # A new workspace comes with one tab: name it after the member, as later tabs are.
        herdr("tab", "rename", tab, alias)
    where = {"host": "herdr", "session": session, "pane_id": pane, "tab_id": tab}
    thread = str(uuid.uuid4())
    native_args = ["--session-id", thread, *(["--model", model] if model else []),
                   *(["--effort", effort] if effort else []), "-n", name or f"{group}/{alias}"]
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
        seen, reported = started.get("agent") or {}, False
        deadline = clock() + _SESSION_WAIT
        while True:
            identity = seen.get("agent_session")
            reported = isinstance(identity, dict) and str(identity.get("value", "")).lower() == thread
            if reported or clock() >= deadline:
                break
            sleep(_SHELL_POLL)
            got, info, _ = herdr("agent", "get", agent)
            seen = (info.get("agent") or {}) if got == 0 else seen
        sleep(_SETTLE)
        state = seen.get("agent_status") or "idle"
        return {"status": "created", "threadId": thread, "agent": agent, "session_reported": reported,
                "where": {**where, "agent_status": state}, **({"model": model} if model else {})}
    look = f"Look at Herdr session {session}, pane {pane} (herdr --session {session} agent read {agent})."
    if code == "agent_not_ready":
        raise failed("front_not_ready", f"{harness} in the new Herdr pane is waiting at a prompt during startup, "
                     f"for example folder trust. session-dns answers no prompts and registered nothing. {look} "
                     f"Once it is ready, register it with session-dns join {group}/{alias} {native}.",
                     pane_id=pane, agent=agent, native=native)
    if status is None:
        raise failed("front_failed", f"{harness} did not become ready in the new Herdr pane in time; nothing "
                     f"was registered. {look}", pane_id=pane, agent=agent, native=native)
    if code == "agent_pane_busy" and tab:
        # The shell never reached its prompt: the pane shows nothing worth keeping.
        herdr("tab", "close", tab)
        raise failed("front_failed", "The new Herdr pane's shell did not reach its prompt; its tab was closed and "
                     "nothing was registered.", agent=agent)
    raise failed("front_failed", f"herdr agent start failed ({code or status}); nothing was registered. {look}",
                 pane_id=pane, agent=agent, native=native)
