"""Hosts show sessions to people, for example in a terminal multiplexer or a desktop app.

A host can find where a session is shown, wake it with a one-line notice, and annotate its display.
Each front-end injects its own identifiers into the terminals it runs; session-dns records them as the
session's location and hands that record to the host.
"""

import json
import subprocess

from .. import portable
from ..models import Error


class Host:
    name = ""
    # Location fields read from the session's own environment: field -> variable.
    ENV = {}
    # A location is recorded only when one of these fields is present.
    REQUIRED = ()
    # Harnesses whose sessions this front-end can show; empty means any.
    HARNESSES = ()
    # An opt-in host is used, and its location recorded, only when SESSION_DNS_HOSTS names it.
    OPT_IN = False
    # What the host shows a session in, for messages such as "its pane closed".
    WINDOW = "window"

    def __init__(self, config=None):
        self.config = config

    @classmethod
    def available(cls, config):
        """Whether the default host list includes this host."""
        return False

    def locate(self, native, recorded=None):
        """Return a dict describing where the session is shown, or None. recorded is its location record."""
        return None

    def wake(self, native, text, where, due=None):
        """Type one line into the session that locate found at where.

        due, when given, says whether the notice is still due. A host that waits for the session to be idle
        calls it after the wait and types nothing when it says no, returning {"status": "withdrawn"}.
        Return {"status": "queued"|"failed"|"unknown"|"busy"|"withdrawn", ...}. busy means nothing was typed.
        A failed result with "unlocated" counts as not having located the session; "forget" also drops
        the session's recorded location for this host.
        """
        return {"status": "failed", "reason": f"{self.name or 'This host'} cannot wake sessions."}

    def annotate(self, native, tokens, recorded=None):
        """Best effort display metadata (dns, unread, parent). Never raises."""

    def location(self, where):
        """Location fields worth recording from what locate returned, or None. A wake delivered through this
        host records them, so a later process (a remote probe) can tell a closed window from one never shown."""
        return None

    def located_state(self, where):
        """The state ("working", "idle" or "blocked") that the answer of locate already shows, or None. No
        new call to the front-end."""
        return None

    def state(self, native, recorded=None):
        """Read-only: "working", "idle", "blocked" (waiting at a dialog) or "gone" (it showed the session
        earlier, in this process or by a recorded location, and no longer does), or None when this host does
        not show the session or cannot tell."""
        return None


def run_json(argv, timeout):
    """Run a front-end CLI. Returns (exit status or None on timeout, parsed stdout, parsed stderr)."""
    try:
        done = subprocess.run(portable.argv(argv), stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8",
                              timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return None, None, None

    def parse(text):
        try:
            return json.loads(text) if text and text.strip() else None
        except ValueError:
            return None

    return done.returncode, parse(done.stdout), parse(done.stderr)


def error_code(*documents):
    """The error code of a CLI's JSON error document, if any."""
    for document in documents:
        if isinstance(document, dict):
            error = document.get("error")
            if isinstance(error, dict) and isinstance(error.get("code"), str):
                return error["code"]
            if isinstance(document.get("code"), str):
                return document["code"]
    return None


# The submodules subclass Host, so they are imported after it is defined.
from .claude_inbox import ClaudeInboxHost  # noqa: E402
from .herdr import HerdrHost  # noqa: E402
from .orca import OrcaHost  # noqa: E402

# Host classes by name. Each is constructed with the Config.
HOSTS = {ClaudeInboxHost.name: ClaudeInboxHost, HerdrHost.name: HerdrHost, OrcaHost.name: OrcaHost}
# Hosts used when SESSION_DNS_HOSTS is unset, in order, each only when it is available here.
DEFAULT = (HerdrHost.name, OrcaHost.name)


def enabled(config):
    """Return the selected host instances in order."""
    if config.hosts is None:
        return [HOSTS[name](config) for name in DEFAULT if HOSTS[name].available(config)]
    names = [name.strip() for name in config.hosts.split(",") if name.strip()]
    unknown = [name for name in names if name not in HOSTS]
    if unknown:
        raise Error("unknown_host", f"Unknown host in SESSION_DNS_HOSTS: {', '.join(unknown)}.",
                    hosts=unknown, available=sorted(HOSTS))
    return [HOSTS[name](config) for name in names]


def locations(env, harness=None, selected=()):
    """Location records found in the environment of a session of harness, by front-end name.

    selected names the enabled hosts; an opt-in host's location is recorded only when it is among them.
    """
    found = {}
    for name, host in HOSTS.items():
        if getattr(host, "HARNESSES", ()) and harness not in host.HARNESSES:
            continue
        if getattr(host, "OPT_IN", False) and name not in selected:
            continue
        values = {field: env[variable] for field, variable in getattr(host, "ENV", {}).items() if env.get(variable)}
        if any(field in values for field in getattr(host, "REQUIRED", ())):
            found[name] = values
    return found


__all__ = ["DEFAULT", "HOSTS", "Host", "enabled", "locations"]
