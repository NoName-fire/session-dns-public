"""Herdr: a terminal multiplexer that recognizes coding agents in its panes. Uses only the herdr CLI."""

from . import Host, error_code, run_json

_TIMEOUT = 5
# Herdr's own wait after the text is written, in milliseconds. The process gets a few seconds more.
_PROMPT_TIMEOUT_MS = 8000
# Herdr agent kinds of the harnesses session-dns knows. DSH has no Herdr kind.
_KINDS = {"codex": "codex", "claude": "claude", "agy": "agy", "kimi": "kimi"}


class HerdrHost(Host):
    name = "herdr"
    # HERDR_SESSION is not in the Herdr skill, but Herdr 0.9.5 sets it to the session name in every pane.
    ENV = {"pane_id": "HERDR_PANE_ID", "workspace_id": "HERDR_WORKSPACE_ID", "tab_id": "HERDR_TAB_ID",
           "session": "HERDR_SESSION"}
    REQUIRED = ("pane_id",)
    WINDOW = "pane"
    # Herdr agent_status values by the state they mean.
    _STATES = {"working": "working", "idle": "idle", "done": "idle", "blocked": "blocked"}

    def __init__(self, config=None):
        super().__init__(config)
        # Sessions this host has located, so a pane that disappears later reads as gone.
        self._seen = set()

    @classmethod
    def available(cls, config):
        return bool(config.herdr)

    def _herdr(self, *args, session=None, timeout=_TIMEOUT):
        executable = self.config.herdr if self.config is not None else None
        if not executable:
            return 127, None, None
        prefix = [executable, "--session", session] if session else [executable]
        try:
            return run_json([*prefix, *args], timeout)
        except OSError:
            return 127, None, None

    def _sessions(self, recorded):
        """Running Herdr session names, the recorded one first, or None when the list could not be read."""
        status, listing, _ = self._herdr("session", "list", "--json")
        sessions = (listing or {}).get("sessions") if status == 0 and isinstance(listing, dict) else None
        if not isinstance(sessions, list):
            return None
        names = [item["name"] for item in sessions
                 if isinstance(item, dict) and item.get("running") and isinstance(item.get("name"), str)]
        hinted = (recorded or {}).get("session")
        return sorted(names, key=lambda name: name != hinted)

    def _agents(self, session):
        """The agents of one Herdr session, or None when its snapshot could not be read."""
        status, snapshot, _ = self._herdr("api", "snapshot", session=session)
        try:
            agents = snapshot["result"]["snapshot"]["agents"] if status == 0 else None
        except (KeyError, TypeError):
            return None
        return [agent for agent in agents if isinstance(agent, dict)] if isinstance(agents, list) else None

    def locate(self, native, recorded=None):
        return self._scan(native, recorded)[0]

    def _scan(self, native, recorded):
        """Return (where or None, whether every running session was read)."""
        recorded = recorded or {}
        hint = recorded.get("pane_id")
        target = native.native_id.lower()
        sessions = self._sessions(recorded)
        complete = sessions is not None
        for session in sessions or []:
            found = None
            agents = self._agents(session)
            complete = complete and agents is not None
            for agent in agents or []:
                identity = agent.get("agent_session")
                identified = isinstance(identity, dict) and identity.get("kind") == "id"
                if identified and str(identity.get("value", "")).lower() == target:
                    found = agent
                    break
                # A recorded pane counts only while it still hosts an agent of this harness without
                # another session's ID.
                if (hint and agent.get("pane_id") == hint and recorded.get("session", session) == session
                        and not identified and agent.get("agent") == _KINDS.get(native.harness)):
                    found = agent
            if found:
                self._seen.add(str(native))
                return {"host": self.name, "session": session, "pane_id": found.get("pane_id"),
                        "agent_status": found.get("agent_status")}, complete
        return None, complete

    def location(self, where):
        return {key: where[key] for key in ("pane_id", "session") if where.get(key)} or None

    def located_state(self, where):
        return self._STATES.get((where or {}).get("agent_status"))

    def state(self, native, recorded=None):
        where, complete = self._scan(native, recorded)
        if where:
            # A state Herdr does not name is not an end: keep waiting.
            return self._STATES.get(where.get("agent_status"), "working")
        # Not shown in a complete scan, though this process or the registry knew a pane for it. A fresh
        # process (a remote probe) only has the record. A watcher accepts gone only after it saw the session.
        return "gone" if complete and (str(native) in self._seen or recorded) else None

    def wake(self, native, text, where):
        state = where.get("agent_status")
        result = {"session": where.get("session"), "pane_id": where.get("pane_id")}
        if state == "blocked":
            return {**result, "status": "busy", "reason": "The agent is waiting at an approval or question dialog."}
        if state not in ("idle", "done"):
            return {**result, "status": "busy", "reason": f"The agent is {state or 'in an unknown state'}."}
        status, output, errors = self._herdr(
            "agent", "prompt", where["pane_id"], text, "--wait", "--until", "working",
            "--timeout", str(_PROMPT_TIMEOUT_MS), session=where.get("session"), timeout=_PROMPT_TIMEOUT_MS / 1000 + 4)
        if status == 0:
            return {**result, "status": "queued"}
        if status is None:
            return {**result, "status": "unknown", "reason": "herdr agent prompt did not return in time."}
        code = error_code(errors, output)
        if code == "agent_blocked":
            return {**result, "status": "busy", "reason": "The agent is waiting at an approval or question dialog."}
        if code in ("agent_prompt_stalled", "timeout"):
            # The text was written; whether a turn started is not known.
            return {**result, "status": "unknown", "code": code, "reason": f"herdr reported {code}."}
        return {**result, "status": "failed", "code": code, "reason": f"herdr agent prompt failed ({code or status})."}

    def focus(self, argv):
        """Run `herdr [--session S] agent focus PANE` (argv after the executable): (status, error text)."""
        session = argv[1] if argv[:1] == ["--session"] else None
        status, output, errors = self._herdr(*(argv[2:] if session else argv), session=session)
        return status, error_code(errors, output) or ""

    def annotate(self, native, tokens, recorded=None):
        try:
            where = self.locate(native, recorded)
            if not where or not where.get("pane_id"):
                return
            args = ["pane", "report-metadata", where["pane_id"], "--source", "session-dns"]
            for name in ("dns", "unread", "parent"):
                value = tokens.get(name)
                if value in (None, "", 0):
                    args += ["--clear-token", name]
                elif name == "unread":
                    # The sidebar shows the raw value next to the alias.
                    args += ["--token", f"unread={value} new"]
                else:
                    args += ["--token", f"{name}={value}"]
            self._herdr(*args, session=where.get("session"))
        except Exception:  # Display metadata is best effort.
            pass
