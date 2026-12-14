import os
from typing import Optional

from .. import identity
from ..models import Error

# Variables that tell a process which session runs it, or where a front-end shows that session. A harness
# process session-dns starts (a new session, a later turn, a bridge or app server that may start sessions) is
# not the caller's session: it inherits none of them, so each session sees only the identity its own harness
# gives it. CLAUDE_CODE_* also carries a Claude Code session's entry point and host connection (messaging socket
# and its token, the desktop app's host session); variables the owner set in settings.json come back from
# settings in a new Claude Code session.
SESSION_VARIABLES = frozenset((*identity.SELF_VARIABLES, "CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT"))
SESSION_PREFIXES = ("CLAUDE_CODE_", "CLAUDE_AGENT_SDK_")


def child_environment(env=None):
    """env (default: this process's) without the variables that name the caller's session or its location."""
    from ..hosts import HOSTS
    env = os.environ if env is None else env
    located = {variable for host in HOSTS.values() for variable in getattr(host, "ENV", {}).values()}
    return {key: value for key, value in env.items()
            if key not in SESSION_VARIABLES and key not in located and not key.startswith(SESSION_PREFIXES)}


class HarnessAdapter:
    harness = ""
    supports_probe = False
    supports_send = False
    supports_spawn = False
    # Whether mark_read can clear the harness's unread marker of a turn session-dns started.
    supports_mark_read = False
    # Whether turn_status can say how the turn that carries a delivered message ended.
    supports_turn_status = False
    # What an adapter can do about a notice that waits for a turn to start, so that a notice for mail already
    # read never starts a turn and a session never has two pending. Three levels, from best to none:
    #   supports_queue_edit: queued(), queue_update() and queue_delete() can read and edit entries
    #     session-dns queued (the harness holds the queue). Notices are rewritten or removed in place.
    #   supports_late_notice: send_notice() holds the notice itself until the turn can start and asks
    #     session-dns for its text at that moment, so a notice whose mail was read meanwhile starts nothing.
    #   neither: the notice is sent as it is. (Front-ends are a route, not an adapter: they are asked again
    #     right before they type, whatever the adapter can do.)
    supports_queue_edit = False
    supports_late_notice = False

    def session_supports(self, native_id: str, capability: str) -> bool:
        """Whether one session can use capability ("send", "late_notice", "probe", ...) now. The class flags
        say what every session of the harness can do; an adapter whose sessions differ (Claude Code takes turns
        only in sessions session-dns created) answers here for the one session."""
        return getattr(self, f"supports_{capability}", False) is True

    def advice(self) -> list:
        """Sentences the person running the command should read about the harness's own service, such as an
        out-of-date server that this command used. Empty by default; never raises."""
        return []

    def mark_read(self, native_id: str, ours) -> dict:
        return {"status": "unsupported", "reason": f"{self.harness} keeps no unread marker session-dns can clear."}

    def queued(self, native_id: str):
        return None

    def queue_update(self, native_id: str, queue_id: str, text: str) -> bool:
        return False

    def queue_delete(self, native_id: str, queue_id: str) -> bool:
        return False

    def send_notice(self, native_id: str, *, text: Optional[str] = None, routing_fd: Optional[int] = None) -> dict:
        """Start a late notice. text is the notice to send if session-dns cannot be asked at start time.
        Returns {"status": "queued", ...}; when one is already pending for this session, its receipt with
        "merged": True and nothing new started."""
        raise Error("unsupported_send", f"{self.harness} does not support late notices.")

    def probe(self, native_id: str) -> dict:
        return {
            "state": "unknown",
            "source": "session-view",
            "reason": f"{self.harness} exposes transcript metadata only.",
        }

    def observe(self, native_id: str, scan: dict):
        """A probe-shaped state for a session this adapter cannot probe, read from what the harness leaves on
        disk, or None when it cannot say. Shown by tree --live and live status cards only: wait, the supervisor
        and delivery never judge by it. scan is shared by one command's members, so a directory is read once."""
        return None

    def spawn(
        self, cwd: str, model: Optional[str] = None, effort: Optional[str] = None, *, name: Optional[str] = None
    ) -> dict:
        raise Error("unsupported_spawn", f"{self.harness} does not support spawning sessions.")

    def send(self, native_id: str, text: str, *, routing_fd: Optional[int] = None) -> dict:
        raise Error("unsupported_send", f"{self.harness} does not support queued delivery.")
