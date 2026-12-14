"""Charters: the standing instruction for a role.

A built-in charter is charters/<name>.md beside this file; the worker charter also gets the notes for the member's
harness (charters/harness/<harness>.md). spawn puts the charter in front of the first task and keeps a copy beside
the registry (members/<harness>-<hash of the session>.json), so `session-dns charter` prints what the member was
given, also for a charter from a file that has moved or changed since.
"""

import hashlib
import json
import os
from pathlib import Path

from . import portable
from .models import Error


FOLDER = Path(__file__).resolve().parent / "charters"
MAX_BYTES = 64 << 10
OFF = "none"
REREAD = "Re-read this any time with: session-dns charter"


def names():
    """The built-in charter names, sorted."""
    try:
        return sorted(path.stem for path in FOLDER.glob("*.md") if path.is_file())
    except OSError:
        return []


def builtin(name, harness=None):
    """The text of the built-in charter name for a member of harness."""
    if name not in names():
        raise Error("charter_not_found", f"No built-in charter {name}. Built-in charters: {', '.join(names())}; "
                    "give your own with --charter-file.", charters=names())
    text = (FOLDER / f"{name}.md").read_text(encoding="utf-8").strip()
    notes = FOLDER / "harness" / f"{harness}.md"
    if name == "worker" and harness and notes.is_file():
        text += "\n\n" + notes.read_text(encoding="utf-8").strip()
    return text


def from_file(path):
    """(absolute path, text) of a charter file."""
    location = os.path.abspath(os.path.expanduser(str(path)))
    try:
        with open(location, "rb") as file:
            data = file.read(MAX_BYTES + 1)
    except OSError as exc:
        raise Error("charter_unreadable", f"Cannot read the charter file {location}: {exc.strerror or exc}.") from exc
    if len(data) > MAX_BYTES:
        raise Error("charter_unreadable", f"The charter file is larger than {MAX_BYTES} bytes.")
    try:
        text = data.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise Error("charter_unreadable", "The charter file is not UTF-8 text.") from exc
    if not text:
        raise Error("charter_unreadable", "The charter file is empty.")
    return location, text


def choose(role, harness, charter=None, charter_file=None):
    """(label, text) of the charter a new member gets, or (None, None) for none.

    An explicit --charter NAME or --charter-file FILE wins; --charter none turns it off; otherwise a role that
    names a built-in charter gets it."""
    if charter is not None and charter_file is not None:
        raise Error("invalid_argument", "Give --charter or --charter-file, not both.")
    if charter_file is not None:
        return from_file(charter_file)
    if charter is not None:
        if not isinstance(charter, str) or not charter.strip():
            raise Error("invalid_argument", "--charter needs a name, or none.")
        if charter.strip() == OFF:
            return None, None
        return charter.strip(), builtin(charter.strip(), harness)
    if isinstance(role, str) and role.strip() in names():
        return role.strip(), builtin(role.strip(), harness)
    return None, None


def framed(text):
    """The charter as the preamble carries it."""
    return f"{text}\n{REREAD}"


# The copy beside the registry. spawn writes it as soon as the session exists, keyed by that session, so a session
# that spawn created but could not register keeps its charter when join claims it. The record names the session,
# so a file left from an earlier registry is not taken for another session's.

def _session(member):
    return f"{member.get('harness')}:{member.get('native_id')}"


def _path(db, session):
    digest = hashlib.sha256(session.encode("utf-8")).hexdigest()[:40]
    return Path(db).parent / "members" / f"{session.split(':', 1)[0]}-{digest}.json"


def keep(db, member, label, text, **extra):
    """Record what spawn gave a session (member: a mapping with harness and native_id): its charter (label and
    text, both None for none) and extra facts."""
    session = _session(member)
    path = _path(db, session)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with open(descriptor, "w", encoding="utf-8") as file:
        json.dump({"session": session, "charter": label, "text": text, **extra}, file, ensure_ascii=False)
    portable.replace(temporary, path)


def kept(db, member):
    """What keep recorded for member's session, or None."""
    if not member.get("harness") or not member.get("native_id"):
        return None
    session = _session(member)
    try:
        record = json.loads(_path(db, session).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("session") != session:
        return None
    return record


def of(db, member):
    """{charter, text, source} for a registered member: the kept copy (source "spawn"), else the built-in its role
    names (source "role"), else no charter (source None)."""
    record = kept(db, member)
    if record is not None and "charter" in record:
        return {"charter": record.get("charter"), "text": record.get("text"), "source": "spawn"}
    role = (member.get("role") or "").strip()
    if role in names():
        return {"charter": role, "text": builtin(role, member.get("harness")), "source": "role"}
    return {"charter": None, "text": None, "source": None}
