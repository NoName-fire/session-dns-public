"""Path containment is component-wise. Resolve the existing prefix even for future files."""
import os
import re
import subprocess
import unicodedata
from pathlib import Path

from . import portable
from .models import Error


def normalize(path):
    if not path or not str(path).strip() or "\x00" in str(path):
        raise Error("invalid_path", "Expected a nonempty filesystem path.")
    try:
        return str(Path(path).expanduser().resolve(strict=False))
    except (ValueError, OSError, RuntimeError) as exc:
        raise Error("invalid_path", str(exc)) from exc


def within(path, root):
    target_parts, root_parts = Path(path).parts, Path(root).parts
    if len(root_parts) > len(target_parts):
        return False
    prefix = Path(*target_parts[:len(root_parts)])
    bound = Path(root)
    # Preserve case-sensitive semantics on Linux and case-insensitive APFS semantics
    # on the Mac. Missing suffix components have only lexical identity.
    if prefix == bound:
        return True
    # Component spelling may vary on native volumes. A symlink installed at a
    # registered path later must not turn an unrelated directory into that room.
    def spelling(p):
        return unicodedata.normalize("NFC", str(p)).casefold()

    if spelling(prefix) != spelling(bound) or os.path.realpath(bound) != str(bound):
        return False
    while prefix != bound:
        try:
            return prefix.samefile(bound)
        except FileNotFoundError:
            if prefix.name != bound.name:
                return False
            prefix, bound = prefix.parent, bound.parent
        except OSError:
            return False
    return True


def scopes(paths):
    return list(dict.fromkeys(normalize(p) for p in paths))


def narrow(paths, roots):
    result = scopes(paths or [])
    if any(not any(within(p, root) for root in roots) for p in result):
        raise Error("invalid_scope", "Member scopes must be inside a group scope.", scopes=result)
    return result


def repo_root(path):
    parent = Path(path)
    while not parent.is_dir() and parent != parent.parent:
        parent = parent.parent
    try:
        result = subprocess.run(portable.argv(["git", "-C", str(parent), "rev-parse", "--show-toplevel"]),
                                capture_output=True, text=True, timeout=2, check=True)
        return normalize(result.stdout.rstrip("\n"))
    except (OSError, subprocess.SubprocessError):
        return None


# Recognize explicit filesystem references. Require a path body after "/", exclude URLs and CJK punctuation.
_PATH_START = ("/", "~/", "./", "../")
_CJK_PUNCT = "，。、；：）］】》」』”’！？"
_PATH_BODY = r"[^\s,;)\]}\x22\x27\x60" + _CJK_PUNCT + r"]"
_PATH_EXPR = r"(?a:(?<![\w/:])((?:/" + _PATH_BODY + r"+|(?:~/|\.\.?/)" + _PATH_BODY + r"*)))"
_TRAILING_PUNCT = ".,:;!?"
_TOKENS = re.compile(r"""https?://[^\s]+|"([^"]+)"|'([^']+)'|`([^`]+)`|""" + _PATH_EXPR)
# On Windows also a drive path (C:\x, C:/x) and relative paths written with a backslash (.\x, ..\x, ~\x).
_WINDOWS_START = re.compile(r"[A-Za-z]:[\\/]|~[\\/]|\.\.?[\\/]|/")
_WINDOWS_PATH_EXPR = (r"(?a:(?<![\w/:\\])((?:[A-Za-z]:[\\/]" + _PATH_BODY + r"+|/" + _PATH_BODY
                      + r"+|(?:~[\\/]|\.\.?[\\/])" + _PATH_BODY + r"*)))")
_WINDOWS_TOKENS = re.compile(r"""https?://[^\s]+|"([^"]+)"|'([^']+)'|`([^`]+)`|""" + _WINDOWS_PATH_EXPR)


def _grammar():
    """(token pattern, path expression) of this platform's filesystem references."""
    return (_WINDOWS_TOKENS, _WINDOWS_PATH_EXPR) if portable.WINDOWS else (_TOKENS, _PATH_EXPR)


def _starts_path(value):
    return bool(_WINDOWS_START.match(value)) if portable.WINDOWS else value.startswith(_PATH_START)


def _strip_unquoted(value):
    stripped = value.rstrip(_TRAILING_PUNCT)
    return stripped if stripped and stripped != "/" else None


def _looks_like_command(value):
    if not any(ch.isspace() for ch in value):
        return False
    try:
        if Path(value).expanduser().exists():
            return False
    except OSError:
        pass
    if re.search(r"\s--?[A-Za-z0-9]", value):
        return True
    return sum(1 for _ in re.finditer(_grammar()[1], value)) > 1


def text_signals(text, groups):
    paths = []
    tokens = _grammar()[0]

    def extract(match):
        quoted = next((g for g in match.groups()[:3] if g is not None), None)
        if quoted is not None:
            if _starts_path(quoted) and not _looks_like_command(quoted):
                paths.append(normalize(quoted))
                return " "
            # Inspect filesystem references inside a quoted sentence, command, or code span.
            return tokens.sub(extract, quoted)
        unquoted = match.group(4)
        if unquoted is None:  # URL
            return " "
        cleaned = _strip_unquoted(unquoted)
        if cleaned:
            paths.append(normalize(cleaned))
        return " "

    rest = tokens.sub(extract, text or "")
    names = {g["name"] for g in groups if re.search(
        r"(?<![\w-])" + re.escape(g["name"]) + r"(?![\w-])", rest, re.I | re.ASCII)}
    return paths, names


def evaluate(member, groups, paths=None, text=None):
    if not paths and not (text and text.strip()):
        raise Error("missing_target", "Provide --path or --text.")
    text_paths, names = text_signals(text, groups)
    targets = list(dict.fromkeys(scopes(paths or []) + text_paths))
    own = member["group_name"] if member else None
    matches = {}
    conflicts = set(names - {own})
    outside = False

    def add(group, values):
        matches.setdefault(group, set()).update(values)

    for name in names:
        add(name, [])
    for path in targets:
        hits = {}
        for g in groups:
            roots = [r for r in g["scopes"] if within(path, r)]
            if roots:
                hits[g["name"]] = roots
                add(g["name"], roots)
        own_roots = hits.get(own, [])
        own_matched = [r for r in (member["scopes"] if member else []) if within(path, r)]
        allowed = member and own_roots and (own_matched if member["scopes"] else own_roots)
        if not allowed:
            outside = True
            conflicts.update(hits.keys() - {own})
        else:
            # A nested or equally specific foreign room needs human disambiguation.
            specificity = max(len(Path(r).parts) for r in (own_matched or own_roots))
            conflicts.update(n for n, roots in hits.items() if n != own and any(len(Path(r).parts) >= specificity for r in roots))
    if not member:
        verdict = "unregistered_self"
    elif conflicts:
        verdict = "outside_scope_known_group"
    elif outside or (not targets and own not in names):
        verdict = "outside_scope_unknown"
    else:
        verdict = "match"
    return {"verdict": verdict, "paths": targets, "conflicts": sorted(conflicts),
            "matches": [{"group": n, "scopes": sorted(roots)} for n, roots in sorted(matches.items())]}
