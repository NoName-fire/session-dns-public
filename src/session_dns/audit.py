"""One audit cycle of a room: an evidence pack, a fresh secretary session, its report.

The pack (`digest.json`, `digest.md`) is written to `<reports>/<time>/`. The secretary's alias gets a new session
every time (the previous binding is retired), so no audit inherits the context of the one before; what carries
over is the previous report, named in the task. Scheduling audits is left to the caller. One staff or audit run
per room at a time.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from pathlib import Path

from . import digest, identity, staffing
from .models import Error
from .service import _WAIT_DISPATCH_START_GRACE

DEFAULT_ALIAS = "secretary"
DEFAULT_LANG = "English"
_MARKER = re.compile(r"^(?:#+\s*|\d+[.)]\s*|[-*]\s+)+")
_NAMED = re.compile(r"(?i)verdict|结论")
_AFTER_COLON = re.compile(r"^[^:：]*[:：]\s*(.*)$")


def _stamp(now):
    return now.strftime("%Y%m%dT%H%M%SZ")


def _folder(reports, now):
    """The folder this audit would use: named by its time (UTC), numbered when audits share a second."""
    base = Path(reports) / _stamp(now)
    path, number = base, 1
    while path.exists():
        number += 1
        path = base.with_name(f"{base.name}-{number}")
    return path


def _make_folder(reports, now):
    """Create this audit's folder; the name is taken when the folder is made, so two audits never share one."""
    base = Path(reports) / _stamp(now)
    base.parent.mkdir(parents=True, exist_ok=True)
    number = 1
    while True:
        path = base if number == 1 else base.with_name(f"{base.name}-{number}")
        try:
            path.mkdir()
            return path
        except FileExistsError:
            number += 1


def task(folder, contract, previous, lang):
    """The secretary's task: the pack, the contract, the previous report, where to write, in which language."""
    return "\n".join([
        f"Evidence pack: {folder / 'digest.md'} (one screen) and {folder / 'digest.json'} (everything).",
        f"Contract: {contract}",
        f"Previous report: {previous}" if previous else "Previous report: none; this is the first audit.",
        f"Write your report to: {folder / staffing.REPORT}",
        f"Language of the report: {lang}",
    ])


def verdict_text(text):
    """The verdict of a report's text. A heading that names it (Verdict, 结论) with text after a colon gives that
    text; otherwise the first line of text in that heading's section; a line of text that starts with the word
    gives the rest of it. Nothing found: None, never a line from another section."""
    lines = [line.strip() for line in (text or "").splitlines()]
    for index, line in enumerate(lines):
        if not line:
            continue
        heading = line.startswith("#")
        text = _MARKER.sub("", line).strip()
        named = _NAMED.search(text) if heading else _NAMED.match(text)
        if not named:
            continue
        after = _AFTER_COLON.search(text[named.end():])
        if after and after.group(1).strip():
            return (after.group(1).strip() if heading else text)[:300]
        if not heading:
            return text[:300]
        for following in lines[index + 1:]:
            if following.startswith("#"):
                break
            body = _MARKER.sub("", following).strip()
            if body:
                return body[:300]
    return None


def _caller_ref(service):
    try:
        found = service.resolve("self")
    except Error:
        return None
    return f"{found['group_name']}/{found['alias']}" if found.get("id") is not None else None


def plan(service, room, *, harness=None, model=None, effort=None, to=None, out=None, contract=None, lang=None,
         now=None):
    """Decide everything an audit does, without doing any of it."""
    room = identity.slug(room[1:] if isinstance(room, str) and room.startswith("@") else room)
    shown = service.group_show(room)
    if shown["group"].get("archived_at"):
        raise Error("group_not_found", f"Group {room!r} was not found", group=room)
    team = staffing.read_team(service.config, room) or {}
    first_scope = (shown["group"].get("scopes") or [os.getcwd()])[0]
    defaults = staffing.team_files(first_scope)
    if out:
        reports = os.path.abspath(os.path.expanduser(out))
    else:
        reports = team.get("reports") or defaults["reports"]
    if contract:
        contract, source = os.path.abspath(os.path.expanduser(contract)), "--contract"
    elif team.get("contract"):
        contract, source = team["contract"], f"the team file {staffing.team_path(service.config, room)}"
    else:
        contract, source = defaults["contract"], f"the default place under room {room}'s first scope"
    if not os.path.isfile(contract):
        raise Error("contract_missing", f"No contract at {contract} (from {source}). The principal writes it there "
                    "before work starts; if it is elsewhere, give --contract FILE.", contract=contract, source=source)
    present = {m["alias"]: m for m in shown["members"]}
    sitting_secretaries = sorted(a for a, m in present.items() if m.get("role") == staffing.SECRETARY)
    if len(sitting_secretaries) > 1:
        raise Error("secretary_conflict", f"Room {room} has {len(sitting_secretaries)} active secretaries "
                    f"({', '.join(sitting_secretaries)}): one secretary per room. Let all but one leave, then audit.",
                    secretaries=sitting_secretaries)
    alias = sitting_secretaries[0] if sitting_secretaries else team.get("secretary") or DEFAULT_ALIAS
    record = (team.get("members") or {}).get(alias) or {}
    sitting = present.get(alias)
    if sitting is not None and sitting.get("role") != staffing.SECRETARY:
        # Replacing it would retire a working member.
        raise Error("secretary_conflict", f"{room}/{alias} is a {sitting.get('role') or 'member without a role'}, "
                    "not the secretary, so audit does not replace it. Staff a secretary (role secretary) under "
                    "another alias, or free this one.", member=f"{room}/{alias}")
    chosen = {"harness": harness or record.get("harness"), "model": model or record.get("model"),
              "effort": effort or record.get("effort")}
    missing = [key for key, value in chosen.items() if not value]
    if missing:
        raise Error("invalid_argument", f"The secretary's {', '.join(missing)} {'is' if len(missing) == 1 else 'are'} "
                    f"not known: give --{' --'.join(missing)} (the team file has no secretary {alias}).")
    team_refs = staffing.subtree(service, room)
    warnings = []
    parent = None
    if to is not None:
        found = service.resolve(to)
        if found.get("id") is None:
            raise Error("member_not_found", f"{to} is not a registered member.")
        parent = f"{found['group_name']}/{found['alias']}"
    elif team.get("under"):
        # A short name in an older team file is a member of the team's own room, never of the caller's.
        recorded = staffing.qualified(team["under"], room)
        try:
            found = service.resolve(recorded)
        except Error:
            found = {}
        if found.get("id") is not None:
            parent = f"{found['group_name']}/{found['alias']}"
        else:
            warnings.append(f"The team file's under ({recorded}) is no longer a member; it was skipped. "
                            f"session-dns parent @{room} PARENT puts the team under another member.")
    if parent is None and to is None:
        # Then the caller, said out loud; never when the caller is part of what is audited.
        caller = _caller_ref(service)
        if caller in team_refs:
            raise Error("invalid_parent", f"The secretary needs a parent outside the team it audits, and you are "
                        f"{caller}, part of it. Give --to REF, or set under in the manifest.")
        parent = caller
    if parent is None:
        caller = service._caller()
        if caller is not None:
            # Report routing: a report on the first task goes to whoever sent it.
            warnings.append(f"The secretary has no parent: its report on this audit goes to you ({caller}), who sent "
                            "its task; later reports with no open task go to nobody (they are recorded). Give --to "
                            "REF to name a parent.")
        else:
            warnings.append("The secretary has no parent: its reports go to nobody (they are recorded). Give --to "
                            "REF to have them sent.")
    if parent is not None:
        if parent in team_refs:
            raise Error("invalid_parent", f"{parent} is part of the team of room {room} (its members and everyone "
                        "below them): the secretary reports to someone outside the team it audits. Give --to, or "
                        "set under in the manifest.")
    now = now or datetime.now(timezone.utc)
    folder = _folder(reports, now)
    # Only this room's own rounds: a folder audit named, whose pack names this room (digest.owned_audits).
    previous = digest.latest_report(service, room, reports)
    language = lang or team.get("lang") or DEFAULT_LANG
    arguments = {**chosen, "role": staffing.SECRETARY, "cross_group": True}
    # A replacement never takes the old secretary's parent: the parent computed here, or none.
    if parent is not None:
        arguments["parent"] = parent
    else:
        arguments["no_parent"] = True
    # The secretary charter comes with the role; a charter file of the room's own replaces it.
    for key in ("cwd", "charter_file"):
        if isinstance(record.get(key), str):
            arguments[key] = record[key]
    if sitting is not None:
        # A fresh context every time: the previous secretary's binding is retired, if it is still the one seen.
        arguments["replace"] = True
        arguments["replacing"] = {"id": sitting["id"], "native_id": sitting["native_id"],
                                  "role": staffing.SECRETARY}
    return {"room": room, "secretary": f"{room}/{alias}", "parent": parent, "folder": str(folder),
            "contract": contract, "previous_report": previous, "reports": reports, "lang": language,
            "arguments": arguments, "warnings": warnings}


def _paths(planned, folder):
    folder = Path(folder)
    planned["folder"] = str(folder)
    planned["digest"] = {"json": str(folder / "digest.json"), "md": str(folder / "digest.md")}
    planned["report"] = str(folder / staffing.REPORT)
    planned["task"] = task(folder, planned["contract"], planned["previous_report"], planned["lang"])


def audit(service, room, *, harness=None, model=None, effort=None, to=None, out=None, contract=None, lang=None,
          wait=False, timeout=1800.0, interval=5.0, dry_run=False, now=None):
    """Run one audit cycle; see the module docstring."""
    options = dict(harness=harness, model=model, effort=effort, to=to, out=out, contract=contract, lang=lang, now=now)
    if dry_run:
        return _audit(service, room, options, False, timeout, interval, True)
    name = identity.slug(room[1:] if isinstance(room, str) and room.startswith("@") else room)
    with staffing.room_lock(service.config, name, "audit"):
        return _audit(service, room, options, wait, timeout, interval, False)


def _audit(service, room, options, wait, timeout, interval, dry_run):
    planned = plan(service, room, **options)
    arguments = planned.pop("arguments")
    # What spawn is given; the binding it must still find is checked there, not shown.
    planned["spawn"] = {"ref": planned["secretary"], **{k: v for k, v in arguments.items() if k != "replacing"}}
    planned["dry_run"] = dry_run
    if dry_run:
        _paths(planned, planned["folder"])
        return planned
    _paths(planned, _make_folder(planned["reports"], options["now"] or datetime.now(timezone.utc)))
    pack = digest.build(service, f"@{planned['room']}")
    digest.write(pack, planned["digest"]["json"])
    digest.write(pack, planned["digest"]["md"])
    # The team may have grown while the pack was built: the parent is checked again just before the spawn. The
    # binding being replaced is checked by spawn itself, in the transaction that retires it.
    if planned["parent"] is not None and planned["parent"] in staffing.subtree(service, planned["room"]):
        raise Error("invalid_parent", f"{planned['parent']} became part of the team of room {planned['room']} "
                    "while the evidence pack was written; nothing was started. Give --to REF outside the team.",
                    folder=planned["folder"])
    spawned = service.spawn(planned["secretary"], prompt=planned["task"], **arguments)
    member = spawned.get("member") or {}
    native = f"{member.get('harness')}:{member.get('native_id')}" if member.get("native_id") else None
    planned["native"] = native
    for key in ("dispatch", "watch", "charter"):
        if spawned.get(key) is not None:
            planned[key] = spawned[key]
    planned["warnings"] = planned["warnings"] + list(spawned.get("warnings") or ())
    if native:
        staffing.record_native(service.config, planned["room"], planned["secretary"].split("/", 1)[1], native)
    if wait and native:
        # The session this run created, not the alias: a later audit may rebind the alias meanwhile.
        # As spawn --wait does: idle counts only after a turn was seen running or the start grace has passed.
        waited = service.wait([native], mode="all", timeout=timeout, interval=interval,
                              start_grace=_WAIT_DISPATCH_START_GRACE)
        planned["wait"] = waited
        states = [m.get("state") for m in waited.get("members") or ()]
        # Read as digest --file reads it: a report that resolves outside the team's folders counts as missing.
        # Read whole, for the verdict: one cut where digest --file cuts can lose it or half a line of it.
        report = digest.read_team_file(planned["report"],
                                       digest.team_roots(service, planned["room"], planned["reports"]), limit=None)
        planned["report_exists"] = report["exists"]
        if "refused" in report:
            planned["refused"] = report["refused"]
        if waited.get("timed_out"):
            planned["errors"] = [f"secretary_timeout: the secretary was still working after {timeout:g} s; "
                                 f"{'a draft is at' if planned['report_exists'] else 'no report yet at'} "
                                 f"{planned['report']}. Wait with: session-dns wait {native}"]
        elif "blocked" in states:
            planned["errors"] = [f"secretary_blocked: the secretary stopped on an approval or a question before "
                                 f"finishing; see session-dns read {native} --last 3"]
        elif any(m.get("observed") is False for m in waited.get("members") or ()):
            planned["errors"] = [f"secretary_unobserved: the secretary could not be watched to its end; read "
                                 f"{planned['report']} once session-dns status {native} says it stopped"]
        elif report.get("refused") == "too_large":
            planned["errors"] = [f"report_unreadable: {planned['report']} is larger than {digest.WHOLE_BYTES} "
                                 "bytes, too large to be a report (too_large), so it was not read"]
        elif "refused" in report:
            planned["errors"] = [f"report_missing: {planned['report']} is not a file inside the team's folders "
                                 "(outside_team), so it was not read"]
        elif not planned["report_exists"]:
            planned["errors"] = [f"report_missing: the secretary ended without writing {planned['report']}"]
        else:
            planned["verdict"] = verdict_text(report["text"])
    return planned


def render(result):
    """The text form of an audit result."""
    lines = [("Audit plan (dry run: nothing written or started) for room " if result["dry_run"] else "Audit of room ")
             + result["room"],
             f"pack: {result['digest']['md']} | {result['digest']['json']}",
             f"contract: {result['contract']}",
             f"previous report: {result['previous_report'] or 'none'}",
             f"report: {result['report']} | language {result['lang']}"]
    spawn = result["spawn"]
    options = " ".join(f"--{key.replace('_', '-')}" + ("" if value is True else f" {value}")
                       for key, value in spawn.items() if key not in ("ref", "cross_group", "no_parent"))
    head = "would spawn" if result["dry_run"] else "spawned"
    lines.append(f"{head}: {spawn['ref']} {options}" + (f" | {result['native']}" if result.get("native") else ""))
    if result["dry_run"]:
        lines += ["task:"] + ["  " + line for line in result["task"].splitlines()]
        return "\n".join(lines)
    for warning in result.get("warnings") or ():
        lines.append(f"warning: {warning}")
    if result.get("errors"):
        lines += [f"error: {error}" for error in result["errors"]]
    elif "verdict" in result:
        lines.append(f"verdict: {result['verdict'] or '(none found)'} | {result['report']}")
    else:
        lines.append(f"Next: session-dns wait {result.get('native') or spawn['ref']}, then read {result['report']}.")
    return "\n".join(lines)
