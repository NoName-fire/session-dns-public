"""Orca: a desktop app that runs agents in its own terminals. Uses only the orca CLI.

The CLI cannot look up a terminal by a harness session ID, so the session's recorded
ORCA_TERMINAL_HANDLE is the only way to find it.
"""

from . import Host, error_code, run_json

_IDLE_TIMEOUT_MS = 3000
# How long a state query waits for the terminal to be idle before it counts as working.
_STATE_TIMEOUT_MS = 1000
_SUBMIT_WAIT = 10


def _find(document, key):
    """The first value stored under key anywhere in a JSON document."""
    if isinstance(document, dict):
        if key in document:
            return document[key]
        values = document.values()
    elif isinstance(document, list):
        values = document
    else:
        return None
    for value in values:
        found = _find(value, key)
        if found is not None:
            return found
    return None


class OrcaHost(Host):
    name = "orca"
    ENV = {"terminal_handle": "ORCA_TERMINAL_HANDLE", "pane_key": "ORCA_PANE_KEY",
           "worktree_id": "ORCA_WORKTREE_ID"}
    REQUIRED = ("terminal_handle", "pane_key")
    WINDOW = "terminal"

    @classmethod
    def available(cls, config):
        return bool(config.orca)

    def _orca(self, *args, timeout):
        executable = self.config.orca if self.config is not None else None
        if not executable:
            return 127, None, None
        try:
            return run_json([executable, *args], timeout)
        except OSError:
            return 127, None, None

    def locate(self, native, recorded=None):
        handle = (recorded or {}).get("terminal_handle")
        if not handle or not (self.config is not None and self.config.orca):
            return None
        return {"host": self.name, "terminal": handle, "pane_key": (recorded or {}).get("pane_key")}

    def state(self, native, recorded=None):
        where = self.locate(native, recorded)
        if not where:
            return None
        status, output, errors = self._orca("terminal", "wait", "--terminal", where["terminal"], "--for", "tui-idle",
                                            "--timeout-ms", str(_STATE_TIMEOUT_MS), "--json",
                                            timeout=_STATE_TIMEOUT_MS / 1000 + 5)
        code = error_code(errors, output)
        if code in ("terminal_handle_stale", "terminal_not_found"):
            return "gone"
        if status == 0:
            return "working" if _find(output, "satisfied") is False else "idle"
        # Not idle within the wait is working; a CLI that did not answer tells nothing.
        return "working" if code == "timeout" else None

    def wake(self, native, text, where, due=None):
        terminal = where["terminal"]
        result = {"terminal": terminal}
        status, output, errors = self._orca("terminal", "wait", "--terminal", terminal, "--for", "tui-idle",
                                            "--timeout-ms", str(_IDLE_TIMEOUT_MS), "--json",
                                            timeout=_IDLE_TIMEOUT_MS / 1000 + 5)
        code = error_code(errors, output)
        if code in ("terminal_handle_stale", "terminal_not_writable"):
            return {**result, "status": "failed", "code": code, "reason": f"orca reported {code}."}
        if status != 0 or _find(output, "satisfied") is False:
            return {**result, "status": "busy", "reason": "The terminal did not become idle in time."}
        if due is not None and not due():
            # The mail was read while the terminal was busy: nothing is typed.
            return {**result, "status": "withdrawn"}
        status, output, errors = self._orca("terminal", "send", "--terminal", terminal, "--text", text, "--enter",
                                            "--wait-submit", str(_SUBMIT_WAIT), "--json", timeout=_SUBMIT_WAIT + 10)
        code = error_code(errors, output)
        stages = _find(output, "stages")
        stages = stages if isinstance(stages, list) else []
        if status == 0 and "turn_started" in stages:
            return {**result, "status": "queued", "request_id": _find(output, "requestId")}
        if status == 0:
            # Orca accepted the input but did not see a turn start. Never resend on our own.
            return {**result, "status": "unknown", "request_id": _find(output, "requestId"),
                    "reason": "Orca accepted the input but did not observe a turn start."}
        if code == "agent_prompt_blocked":
            return {**result, "status": "busy", "reason": "The agent is waiting at a permission or trust menu."}
        if status is None:
            return {**result, "status": "unknown", "reason": "orca terminal send did not return in time."}
        return {**result, "status": "failed", "code": code, "reason": f"orca terminal send failed ({code or status})."}
