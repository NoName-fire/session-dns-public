import json
import re
import subprocess
from typing import Optional

from .. import portable
from ..identity import APP, HARNESSES, native
from ..models import Error
from . import claude


_PARENT_ID_PART = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*")


def _descriptor_native(descriptor):
    if not isinstance(descriptor, dict):
        return None
    harness, native_id = descriptor.get("harness"), descriptor.get("session")
    if not isinstance(harness, str) or not isinstance(native_id, str):
        return None
    try:
        return native(f"{harness}:{native_id}")
    except Error:
        return None


def _valid_candidate(candidate):
    if _descriptor_native(candidate) is None:
        return False
    path = candidate.get("path")
    cwd = candidate.get("cwd")
    is_subagent = candidate.get("is_subagent")
    return (isinstance(path, str) and bool(path)
            and (cwd is None or isinstance(cwd, str) and "\0" not in cwd)
            and (is_subagent is None or isinstance(is_subagent, bool))
            and _valid_parent_session(candidate.get("parent_session")))


def _valid_parent_session(parent):
    if parent is None:
        return True
    if not isinstance(parent, str):
        return False
    harness, _, native_id = parent.partition(":")
    parts = native_id.split("/")
    # Discovered parent IDs can use source identifiers that DNS cannot register.
    return (harness in HARNESSES and (len(parts) == 1 or (harness == "kimi" and len(parts) == 2))
            and all(_PARENT_ID_PART.fullmatch(part) for part in parts))


def _transcript(ref):
    """The session ref names, refused when it is an application mailbox: that has no transcript to read."""
    target = native(ref)
    if target.harness == APP:
        raise Error("no_transcript", f"{target} is an application mailbox, not a session: it has no transcript.")
    return target


def _unknown_include_subagents(exc):
    if (exc.code != "session_view_failed" or exc.details.get("session_view_error") != "ARGUMENT"
            or not isinstance(exc.message, str)):
        return False
    prefix = "unknown option"
    message = exc.message.strip().casefold()
    return message.startswith(prefix) and message[len(prefix):].strip(" .'\"`:") in ("", "--include-subagents")


def _valid_lineage(lineage):
    if not isinstance(lineage, dict) or not isinstance(lineage.get("groups", []), list):
        return False
    for group in lineage.get("groups", []):
        if not isinstance(group, dict):
            return False
        heads = group.get("candidate_heads", [])
        if not isinstance(heads, list) or not all(isinstance(path, str) for path in heads):
            return False
    return True


def _valid_message(message):
    return (
        isinstance(message, dict)
        and isinstance(message.get("role"), str)
        and isinstance(message.get("text"), str)
    )


class SessionView:
    def __init__(self, config):
        self.executable = config.session_view

    def find(self, query: Optional[str] = None, cwd: Optional[str] = None, *, timeout=15,
             include_subagents=False) -> dict:
        if query is None and cwd is None:
            raise Error("invalid_argument", "session-view find requires a query or cwd.")
        if cwd is not None and (not isinstance(cwd, str) or not cwd.strip() or "\0" in cwd):
            raise Error("invalid_argument", "session-view --cwd must be a valid directory path.")
        values = () if query is None else (query,)
        # Older versions report an unknown option without naming it. Pass the new flag first.
        options = ("--include-subagents",) if include_subagents else ()
        if cwd is not None:
            options += ("--cwd", cwd)
        try:
            result = self._run("find", *values, options=options, timeout=timeout)
        except Error as exc:
            if include_subagents and _unknown_include_subagents(exc):
                raise Error(
                    "include_subagents_unsupported", "This session-view version rejected --include-subagents."
                ) from exc
            raise
        candidates = result.get("candidates")
        if not isinstance(candidates, list) or not all(map(_valid_candidate, candidates)):
            raise Error("session_view_invalid_output", "session-view find returned invalid candidates.")
        # JSON escapes can encode unpaired surrogates even when stdout is valid UTF-8.
        try:
            json.dumps(candidates, ensure_ascii=False).encode("utf-8")
        except UnicodeEncodeError as exc:
            raise Error("session_view_invalid_output", "session-view find returned invalid Unicode.") from exc
        if "truncated" in result and not isinstance(result["truncated"], bool):
            raise Error("session_view_invalid_output", "session-view find returned invalid pagination metadata.")
        if result.get("lineage") is not None and not _valid_lineage(result["lineage"]):
            raise Error("session_view_invalid_output", "session-view find returned invalid lineage metadata.")
        return result

    def info(self, ref: str, scope: Optional[str] = None) -> dict:
        return self._target("info", ref, scope=scope)

    def read(self, ref: str, last: int = 5, scope: Optional[str] = None, **page) -> dict:
        return self._target("read", ref, options=("--last", str(last)), scope=scope, last=last, **page)

    def page(self, ref: str, scope: Optional[str] = None, *, view=None, index=None, line=None, last=None,
             cursor=None, budget=None) -> dict:
        """One page of session-view read for ref: a position (index, line or last) or a cursor of an
        earlier page. The answer must describe ref itself."""
        options = []
        for flag, value in (("--view", view), ("--index", index), ("--line", line), ("--last", last),
                            ("--budget-chars", budget)):
            if value is not None:
                options += [flag, str(value)]
        if cursor is None:
            return self._target("read", ref, options=tuple(options), scope=scope)
        target = _transcript(ref)
        result = self._run("read", options=("--cursor", cursor, *options), scope=scope)
        if _descriptor_native(result) != target:
            raise Error("session_view_target_mismatch", f"This cursor belongs to another session than {ref}.",
                        returned_harness=result.get("harness"), returned_session=result.get("session"))
        messages = result.get("messages")
        if not isinstance(messages, list) or not all(map(_valid_message, messages)):
            raise Error("session_view_invalid_output", "session-view read returned invalid messages.")
        return result

    def search(self, ref: str, query: str, scope: Optional[str] = None, **page) -> dict:
        return self._target("search", ref, query, scope=scope, **page)

    def _target(self, action, ref, *values, options=(), scope=None, **page):
        target = _transcript(ref)
        if target.harness == "claude":
            # session-view has no Claude Code reader. The transcript is read in this
            # process on every call, without a cursor scope or a cache.
            return claude.page(action, target.native_id, *values, **page)
        if any(page.get(key) is not None for key in ("budget", "offset", "snapshot")):
            raise Error("invalid_argument",
                        "--budget-chars, --offset and --snapshot apply to Claude Code sessions only.")
        result = self._run(action, str(target), *values, options=options, scope=scope)
        if _descriptor_native(result) != target:
            raise Error(
                "session_view_target_mismatch",
                f"session-view did not return the exact session {ref}.",
                returned_harness=result.get("harness"),
                returned_session=result.get("session"),
            )
        collection = {"read": "messages", "search": "matches"}.get(action)
        if collection:
            messages = result.get(collection)
            if not isinstance(messages, list) or not all(map(_valid_message, messages)):
                raise Error("session_view_invalid_output", f"session-view {action} returned invalid {collection}.")
        return result

    def _run(self, action, *values, options=(), scope=None, timeout=15):
        # session-view recognizes options anywhere and does not implement --.
        if any(value.startswith("--") or "\0" in value for value in values):
            raise Error("invalid_argument", "session-view positional values cannot start with -- or contain NUL.")
        if not self.executable:
            raise Error("session_view_unavailable", "session-view executable is unavailable.")
        argv = [self.executable, action, *values, *options, "--format", "json"]
        if scope is not None:
            argv.extend(("--scope", scope))
        try:
            result = subprocess.run(
                portable.argv(argv), stdin=subprocess.DEVNULL, capture_output=True,
                encoding="utf-8", timeout=timeout, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise Error("session_view_timeout", f"session-view {action} timed out.") from exc
        except UnicodeDecodeError as exc:
            raise Error("session_view_invalid_output", f"session-view {action} returned non-UTF-8 output.") from exc
        except (OSError, ValueError) as exc:
            raise Error("session_view_unavailable", f"Could not execute session-view {action}.") from exc

        if result.returncode:
            try:
                failure = json.loads(result.stderr)
            except ValueError:
                failure = None
            if isinstance(failure, dict) and isinstance(failure.get("error"), str):
                code = {
                    "NOT_FOUND": "session_not_found",
                    "AMBIGUOUS_SESSION": "ambiguous_session",
                }.get(failure["error"], "session_view_failed")
                message = failure.get("message") or f"session-view {action} failed."
                details = {key: failure[key] for key in ("candidates", "truncated") if key in failure}
                raise Error(code, message, session_view_error=failure["error"], **details)
            raise Error("session_view_failed", f"session-view {action} failed.", exit_code=result.returncode)
        try:
            output = json.loads(result.stdout)
        except ValueError as exc:
            raise Error("session_view_invalid_output", f"session-view {action} returned invalid JSON.") from exc
        if not isinstance(output, dict):
            raise Error("session_view_invalid_output", f"session-view {action} returned an invalid result.")
        return output
