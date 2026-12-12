"""Paged reading of one session's main dialogue: the outline, a chosen range, and one continuation scheme.

Claude Code conversations are read in this process (adapters/claude.py); Codex, DSH, Kimi and AGY through
session-view. Both answer in the same shape: pages of messages (or outline rows) and, when more remains,
the arguments that continue after the reference, so the caller can print `session-dns read REF ...`.
"""

from datetime import datetime, timezone
import re
import shlex

from .adapters import claude
from .models import Error

DEFAULT_BUDGET = 5000
DEFAULT_LAST = 5
MAX_PAGES = 20
PREVIEW = 100
# session-view cursor tokens are short opaque words.
_CURSOR = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:=-]{0,255}")
# A session-view outline row reads "line=N TIME ROLE chars=N | preview"; the preview follows the bar.
_ROW = re.compile(r"^line=\S+ \S+ \S+(?: chars=\d+)? \| ", re.DOTALL)


def selection(outline=False, first=None, start=None, count=None, last=None, cursor=None, offset=None,
              snapshot=None, compactions=False):
    """Check the position options together and return them in one normalized form. compactions lists only
    the compaction rows of the outline, so it implies outline."""
    outline = outline or compactions
    for value, label in ((first, "--first"), (count, "--count"), (last, "--last")):
        # After a cursor, --count 0 finishes the message the page stopped in and no more.
        least = 0 if label == "--count" and cursor is not None else 1
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < least):
            raise Error("invalid_argument", f"{label} must be a positive integer.")
    if start is not None and (isinstance(start, bool) or not isinstance(start, int) or start < 0):
        raise Error("invalid_argument", "--from must be a message index from the outline (0 or more).")
    positions = [label for value, label in ((first, "--first"), (start, "--from"), (last, "--last"))
                 if value is not None]
    if len(positions) > 1:
        raise Error("invalid_argument", f"{' and '.join(positions)} choose different messages; use one of "
                    "--first N, --from INDEX [--count N] or --last N.")
    if count is not None and start is None and cursor is None:
        raise Error("invalid_argument", "--count goes with --from INDEX (--first N already says how many).")
    if outline and (first is not None or last is not None or count is not None):
        raise Error("invalid_argument", "--outline lists every message from --from INDEX (default 0); it takes "
                    "no --first, --last or --count.")
    if outline and offset is not None:
        raise Error("invalid_argument", "--offset continues a page of messages, not the outline.")
    if cursor is not None:
        if positions or offset is not None or snapshot is not None:
            raise Error("invalid_argument", "--cursor continues a page by itself; it takes no --first, --from, "
                        "--last, --offset or --snapshot.")
        if not isinstance(cursor, str) or not _CURSOR.fullmatch(cursor):
            raise Error("invalid_argument", "--cursor takes the token printed in a Next: line.")
    if first is not None:
        start, count = 0, first
    if not outline and cursor is None and start is None and last is None:
        last = DEFAULT_LAST
    if compactions and cursor is not None:
        raise Error("invalid_argument", "--compactions lists Claude Code compactions; continue it with --from.")
    return {"outline": bool(outline), "start": start, "count": count, "last": last, "cursor": cursor,
            "offset": offset, "snapshot": snapshot, "compactions": bool(compactions)}


def check_paging(budget, pages):
    if budget is not None and (isinstance(budget, bool) or not isinstance(budget, int)
                               or not 256 <= budget <= 64000):
        raise Error("invalid_argument", "--budget-chars must be between 256 and 64000.")
    if isinstance(pages, bool) or not isinstance(pages, int) or not 1 <= pages <= MAX_PAGES:
        raise Error("invalid_argument", f"--pages must be between 1 and {MAX_PAGES}.")


def arguments(sel, budget=None, pages=1):
    """The command-line options that ask for this selection, as typed after the reference."""
    args = ["--outline"] if sel["outline"] else []
    if sel.get("compactions"):
        args.append("--compactions")
    if sel["cursor"] is not None:
        args += ["--cursor", sel["cursor"]]
    if sel["start"] is not None:
        args += ["--from", str(sel["start"])]
    if sel["count"] is not None:
        args += ["--count", str(sel["count"])]
    if sel["last"] is not None and not sel["outline"]:
        args += ["--last", str(sel["last"])]
    if sel["offset"]:
        args += ["--offset", str(sel["offset"])]
    if sel["snapshot"]:
        args += ["--snapshot", sel["snapshot"]]
    if budget is not None:
        args += ["--budget-chars", str(budget)]
    if pages != 1:
        args += ["--pages", str(pages)]
    return args


def command(action, ref, args):
    return shlex.join(["session-dns", action, ref, *args])


# Claude Code opens every compaction summary with the same sentences; a preview starts after them.
_SUMMARY_LEAD = re.compile(r"^\s*This session is being continued from a previous conversation[^\n]*\s*"
                           r"(?:Summary:\s*)?")


def preview(text):
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= PREVIEW else flat[:PREVIEW - 1] + "…"


def stamp(value):
    """A timestamp as an ISO time to the second, from epoch seconds or milliseconds or an ISO string."""
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, (int, float)):
        try:
            seconds = value / 1000 if abs(value) > 100_000_000_000 else value
            return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (OSError, OverflowError, ValueError):
            return str(value)
    text = str(value)
    match = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?(Z|[+-]00:00)$", text)
    return match.group(1) + "Z" if match else text


def outline_line(row):
    if row.get("kind") == "gap":
        return f"{row['index']:>4}  {stamp(row.get('timestamp')):<20}  [earlier history not in this transcript]"
    if row.get("kind") == "compaction":
        # A Claude Code compaction carries its summary; session-view reports only the location.
        line = f"{row['index']:>4}  {stamp(row.get('timestamp')):<20}  [compaction]"
        if isinstance(row.get("chars"), int) and row.get("preview"):
            line += f"  {row['chars']:>6} chars  {row['preview']}"
        return line
    chars = f"{row['chars']} chars" if isinstance(row.get("chars"), int) else ""
    return (f"{row['index']:>4}  {stamp(row.get('timestamp')):<20}  {row.get('role', ''):<9}  {chars:>12}  "
            f"{row.get('preview', '')}")


def read(view, target, sel, budget=None, pages=1, scope=None):
    """Up to pages consecutive pages of target. Returns the reader's descriptor keys plus messages or
    outline (all pages together), pages, truncated, next (arguments after the reference) and end."""
    if target.startswith("claude:"):
        return _claude(target.split(":", 1)[1], sel, budget, pages)
    return _viewed(view, target, sel, budget, pages, scope)


def _missing(index, count):
    return Error("invalid_index", f"There is no message {index}; the outline numbers messages 0 to {count - 1}."
                 if count else "This conversation has no messages yet.", index=index)


def _claude(session, sel, budget, pages):
    if sel["cursor"] is not None:
        raise Error("invalid_argument", "--cursor continues a session-view page. A Claude Code page continues "
                    "with --from, --offset and --snapshot.")
    budget_chars = DEFAULT_BUDGET if budget is None else budget
    info, messages = claude.history(session)
    if sel["snapshot"] and sel["snapshot"] != info["snapshot_sha256"]:
        raise Error("snapshot_changed", "Claude transcript has changed since the previous page.")
    total = len(messages)
    pin = ["--snapshot", info["snapshot_sha256"]]
    size = ["--budget-chars", str(budget)] if budget is not None else []
    result = {**info, "pages": []}
    if sel["outline"]:
        rows = [{"index": i, "timestamp": m["timestamp"], "role": m["role"], "kind": m.get("kind", "message"),
                 "chars": len(m["text"]),
                 "preview": preview(_SUMMARY_LEAD.sub("", m["text"]) if m.get("kind") == "compaction" else m["text"])}
                for i, m in enumerate(messages)]
        if sel["start"] and sel["start"] >= total:
            raise _missing(sel["start"], total)
        listed = [row for row in rows if row["index"] >= (sel["start"] or 0)
                  and (not sel["compactions"] or row["kind"] == "compaction")]
        position = 0
        for _ in range(pages):
            used, page = 0, []
            while position < len(listed):
                width = len(outline_line(listed[position])) + 1
                if page and used + width > budget_chars:
                    break
                page.append(listed[position])
                used += width
                position += 1
            result["pages"].append({"outline": page, "truncated": position < len(listed)})
            if position >= len(listed):
                break
        result["outline"] = [row for page in result["pages"] for row in page["outline"]]
        if position < len(listed):
            which = ["--outline", "--compactions"] if sel["compactions"] else ["--outline"]
            result.update(truncated=True, next=[*which, "--from", str(listed[position]["index"]), *pin, *size])
        else:
            result.update(truncated=False, end="history")
        return result

    if sel["last"] is not None:
        begin, end = max(0, total - sel["last"]), total
    else:
        begin = sel["start"]
        if begin and begin >= total:
            raise _missing(begin, total)
        end = total if sel["count"] is None else min(total, begin + sel["count"])
    selected = messages[begin:end]
    # Offset and budget count Unicode code points in the concatenated selection, as before.
    offset = sel["offset"] or 0
    length = sum(len(message["text"]) for message in selected)
    for _ in range(pages):
        output, position = [], 0
        for message in selected:
            stop = position + len(message["text"])
            first = max(0, offset - position)
            cut = min(len(message["text"]), offset + budget_chars - position)
            if first < cut:
                output.append({**message, "text": message["text"][first:cut], "char_offset": first,
                               "has_more_in_message": cut < len(message["text"])})
            position = stop
        offset += budget_chars
        result["pages"].append({"messages": output, "truncated": length > offset})
        if length <= offset:
            break
    result["messages"] = [message for page in result["pages"] for message in page["messages"]]
    if length > offset:
        # Continue at the message the page stopped in: --from that index, --offset into it.
        position = 0
        for index, message in enumerate(selected):
            if position + len(message["text"]) > offset:
                break
            position += len(message["text"])
        args = ["--from", str(begin + index)]
        if offset > position:
            args += ["--offset", str(offset - position)]
        if end < total:
            args += ["--count", str(end - begin - index)]
        result.update(truncated=True, next=[*args, *pin, *size])
    else:
        result.update(truncated=False, end="history" if end >= total else "selection")
        if end < total:
            result["more_from"] = end
    return result


def _viewed(view, target, sel, budget, pages, scope):
    if sel.get("compactions"):
        raise Error("invalid_argument", "--compactions lists Claude Code sessions only. For other sessions "
                    "--outline marks each compaction with a [compaction] row.")
    if sel["offset"] is not None or sel["snapshot"] is not None:
        raise Error("invalid_argument", "--offset and --snapshot continue Claude Code pages only; a Next: line of "
                    "this session uses --cursor.")
    size = {"budget": budget} if budget is not None else {}

    def call(**options):
        try:
            return view.page(target, scope=scope, **options, **size)
        except Error as exc:
            if exc.details.get("session_view_error") == "NOT_IN_VIEW":
                raise Error("invalid_index", f"There is no message {sel['start']} in this session; "
                            "read --outline numbers its messages.", index=sel["start"]) from exc
            raise

    if sel["cursor"] is not None:
        answer = call(cursor=sel["cursor"])
    elif sel["outline"]:
        answer = call(view="outline", **({"index": sel["start"]} if sel["start"] else {}))
    elif sel["last"] is not None:
        answer = call(last=sel["last"])
    elif sel["start"] == 0:
        answer = call(index=0)
    else:
        # Outline indexes count compaction rows, text indexes do not: find the source line of the row.
        rows = call(view="outline", index=sel["start"])
        line = next((row.get("line") for row in rows.get("messages", [])
                     if row.get("kind", "message") == "message" and not row.get("continued")), None)
        if line is None:
            raise Error("invalid_index", f"No message follows outline row {sel['start']}.", index=sel["start"])
        answer = call(line=line)

    outline = answer.get("view") == "outline"
    left = sel["count"]
    result = {key: value for key, value in answer.items() if key not in ("messages", "next_command")}
    result["pages"] = []
    ended = False
    while True:
        rows = answer.get("messages", [])
        more = bool(answer.get("has_more", answer.get("truncated", False)))
        if outline:
            kept = [{"index": row.get("index"), "timestamp": row.get("timestamp"), "role": row.get("role"),
                     "kind": row.get("kind", "message"), "chars": row.get("message_chars"),
                     "preview": "" if row.get("kind") == "compaction" else preview(_ROW.sub("", row["text"]))}
                    for row in rows if not row.get("continued")]
            result["pages"].append({"outline": kept, "truncated": more})
        else:
            kept = []
            for message in rows:
                if not message.get("continued"):
                    if left == 0:
                        ended = True
                        break
                    if left is not None:
                        left -= 1
                kept.append(message)
            if left == 0 and kept and not kept[-1].get("has_more_in_message"):
                ended = ended or more
                more = False
            if ended:
                more = False
            result["pages"].append({"messages": kept, "truncated": more})
        cursor = answer.get("next_cursor")
        if not more or not cursor or len(result["pages"]) >= pages:
            break
        answer = call(cursor=cursor)
    key = "outline" if outline else "messages"
    result[key] = [item for page in result["pages"] for item in page[key]]
    if outline:
        # Older session-dns callers read messages; give them the rows as text too.
        result["messages"] = [{"role": row["role"], "timestamp": row["timestamp"], "text": outline_line(row)}
                              for row in result["outline"]]
    for name in ("next_cursor", "has_more"):
        if name in answer:
            result[name] = answer[name]
    if more and answer.get("next_cursor"):
        args = ["--cursor", answer["next_cursor"]]
        if left is not None:
            args += ["--count", str(left)]
        if budget is not None:
            args += ["--budget-chars", str(budget)]
        result.update(truncated=True, next=args)
    else:
        result.update(truncated=False, end="selection" if ended else "history")
    return result
