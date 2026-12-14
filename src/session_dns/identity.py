import hashlib
import os
import re

from .models import Error, Native

HARNESSES = {"codex", "agy", "dsh", "kimi", "claude"}
# app:<name> is the mailbox of an application, such as a desktop front-end: not a session of any harness.
# It is only ever named with --self or as a target; no environment variable selects it.
APP = "app"
# Prefixes of a local reference, which therefore can never name another machine.
PREFIXES = HARNESSES | {APP}
# Each harness exports its native session ID to the commands it runs.
_ENV = {"CODEX_THREAD_ID": "codex", "DSH_SESSION_ID": "dsh",
        "ANTIGRAVITY_CONVERSATION_ID": "agy", "CLAUDE_CODE_SESSION_ID": "claude"}
SELF_VARIABLES = tuple(_ENV)
_SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,199}")
_UUID = re.compile(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}")


def slug(value):
    if not isinstance(value, str) or not _SLUG.fullmatch(value):
        raise Error("invalid_name", "Use 1–64 lowercase letters, digits, dashes or underscores, starting with a letter or digit.")
    return value


def qualified(ref):
    parts = ref.split("/")
    if len(parts) != 2:
        raise Error("invalid_ref", "Expected group/alias.")
    return slug(parts[0]), slug(parts[1])


def native(ref):
    if ref.startswith("codex://threads/"):
        thread = ref.removeprefix("codex://threads/")
        if not _UUID.fullmatch(thread):
            raise Error("invalid_target", "Expected codex://threads/<UUID>.")
        return Native("codex", thread.lower())
    harness, sep, value = ref.partition(":")
    if harness == APP:
        if not _SLUG.fullmatch(value):
            raise Error("invalid_target", "Expected app:<name>, 1-64 lowercase letters, digits, dashes or "
                        "underscores.")
        return Native(APP, value)
    if harness == "claude":
        if not _UUID.fullmatch(value):
            raise Error("invalid_target", "Expected claude:<UUID>.")
        return Native("claude", value.lower())
    parts = value.split("/")
    if not (sep and harness in HARNESSES and
            (len(parts) == 1 or (harness == "kimi" and len(parts) == 2)) and
            all(_ID.fullmatch(part) for part in parts)):
        raise Error("invalid_target", "Expected harness:native-id for codex, agy, dsh, kimi or claude, "
                    "or app:<name>.")
    prefix = {"dsh": "session-", "kimi": "session_"}.get(harness, "")
    core = parts[0][len(prefix):] if prefix and parts[0].startswith(prefix) else parts[0]
    if not core or not _ID.fullmatch(core):
        raise Error("invalid_target", "A session prefix needs a native ID.")
    value = prefix + (core.lower() if _UUID.fullmatch(core) else core)
    if len(parts) == 2 and parts[1] != "main":
        value += "/" + parts[1]
    return Native(harness, value)


def caller(override=None, env=None):
    if override is not None:
        return native(override)
    env = os.environ if env is None else env
    values = [(key, harness) for key, harness in _ENV.items() if env.get(key)]
    if len(values) > 1:
        raise Error("ambiguous_self", "Multiple caller identities are present. Pass --self harness:id.",
                    variables=[key for key, _ in values])
    if values:
        key, harness = values[0]
        return native(f"{harness}:{env[key]}")
    return None


def reader_scope(caller):
    if caller is None:
        return "manual:terminal"
    if caller.harness in ("claude", APP):
        # session-view accepts only its own harness names or a manual scope.
        return f"manual:dns-{caller.harness}-" + caller.native_id
    # session-view cursor scopes cannot contain a slash, period, or more than 160 characters.
    if re.fullmatch(r"[A-Za-z0-9_-]{1,160}", caller.native_id):
        return str(caller)
    return "manual:dns-" + hashlib.sha256(str(caller).encode()).hexdigest()
