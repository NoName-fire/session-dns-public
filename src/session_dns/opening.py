"""Where a session works and how to bring it back in front of the person.

`tree --live` gives each local member a `project` ({cwd, branch, repo, worktree, home, home_repo}) and an `open` plan
({kind, app, url, reason}); `session-dns open REF` carries the plan out. Everything here is read-only
except that one final step: it reads the registry, the harness's own session records and one local
`git rev-parse` per folder, and never runs a network command.

cwd is the latest folder the session's record shows; home is the folder it was started in, which does not move
when the session changes directory, so a consumer can group sessions by home_repo. repo is the name of the
repository's main working tree, the same in each of its linked worktrees (for a repository whose git folder is
elsewhere, the git folder's name without .git); worktree says whether cwd is in a linked one (spawn --worktree
makes them):
- a session session-dns spawned: the folder spawn recorded (--cwd);
- Claude Code: the desktop app's record of the session (its cwd), else the first cwd in the first 64 KiB of the
  transcript;
- Codex: the cwd of the rollout's first line (session_meta);
- otherwise, and whenever the start folder is not known, home and home_repo equal cwd and repo.

A plan is offered only where this machine shows how to reach that exact session:
- herdr: a Herdr pane shows the session; `herdr agent focus PANE` focuses it.
- url, Claude desktop app: the app's own record (claude-code-sessions/<org>/<account>/local_<id>.json) pairs
  its session ID with the Claude Code session ID (cliSessionId); the app opens claude://claude.ai/epitaxy/local_<id>.
- url, Codex Desktop: a thread whose rollout was started by an App Server client (source "vscode", which the
  desktop app is) opens with codex://threads/<id>, the link the desktop app registers (scheme codex). Its app is
  "Codex", the name people know it by, whatever the installed bundle is called (it ships as ChatGPT.app).
- none: anything else, with the reason.
"""

import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys

from . import portable
from .models import Error, Native

GIT_TIMEOUT = 2
OPEN_TIMEOUT = 10
# Records larger than this are not session records.
_MAX_RECORD = 1 << 20
# A rollout's first line (session_meta) holds the base instructions, so it can be long.
_MAX_META_LINE = 4 << 20
# A Claude Code transcript records its first cwd within its first few rows.
_MAX_HEAD = 64 << 10
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)

CLAUDE_BUNDLE = "com.anthropic.claudefordesktop"
CODEX_BUNDLE = "com.openai.codex"
# The label of a Codex Desktop plan: the bundle is named ChatGPT, but the link opens a Codex thread.
CODEX_APP = "Codex"
# Where macOS keeps applications; an app is looked up by bundle identifier in these folders.
_APP_FOLDERS = ("/Applications", "~/Applications")
# Codex rollout sources whose threads the desktop app shows: it is an App Server client ("vscode").
_CODEX_APP_SOURCES = frozenset({"vscode"})

_NO_LINK = {
    "agy": "Antigravity registers the antigravity: scheme, but it opens folders and windows, not one conversation.",
    "dsh": "The DSH desktop app has only an app-level link (dsh://open brings its window forward), not one to "
           "a session.",
}


def _run_git(argv, timeout):
    """(exit status or None, stdout). Never prompts, never takes optional locks."""
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}
    try:
        done = subprocess.run(portable.argv(argv), stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8",
                              errors="replace", timeout=timeout, check=False, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return None, ""
    return done.returncode, done.stdout


def _run_opener(argv, timeout):
    """(exit status or None, error text) of the platform opener."""
    try:
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8",
                              errors="replace", timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, str(exc)
    return done.returncode, (done.stderr or "").strip()[-300:]


def _none(reason, app=None):
    return {"kind": "none", "app": app, "url": None, "reason": reason}


class Opening:
    """One run's worth of lookups: git answers, the Claude desktop records and installed apps are read once.

    git(argv, timeout) and opener(argv, timeout) run commands; home is the user's home folder; apps maps a bundle
    identifier to its display name, or None for an app that is not installed. All are replaceable in tests."""

    def __init__(self, git=None, opener=None, platform=None, home=None, apps=None):
        self.git = git or _run_git
        self.opener = opener or _run_opener
        self.platform = platform or sys.platform
        self.home = Path(home) if home is not None else None
        self._apps = dict(apps) if apps is not None else {}
        self._branches = {}
        self._claude = None
        self._starts = {}
        self._codex = {}

    def _home(self):
        return self.home or Path(os.environ.get("HOME") or Path.home())

    # Project

    def project(self, cwd, home=None):
        """{cwd, branch, repo, worktree, home, home_repo} for an absolute folder, or None. One git call per folder
        per run.

        home is the folder the session started in; when it is not a known absolute folder it is cwd."""
        if not isinstance(cwd, str) or not os.path.isabs(cwd):
            return None
        branch, repo, linked = self._git_answer(cwd)
        if not isinstance(home, str) or not os.path.isabs(home):
            home = cwd
        return {"cwd": cwd, "branch": branch, "repo": repo, "worktree": linked, "home": home,
                "home_repo": repo if home == cwd else self._git_answer(home)[1]}

    def _git_answer(self, folder):
        """(branch, repo, worktree) of a folder: each None when git cannot say, worktree True in a linked
        worktree."""
        if folder not in self._branches:
            branch = repo = linked = None
            if os.path.isdir(folder):
                status, out = self.git(["git", "-C", folder, "rev-parse", "--abbrev-ref", "HEAD", "--show-toplevel",
                                        "--git-common-dir", "--git-dir"], GIT_TIMEOUT)
                lines = out.splitlines() if status == 0 else []
                if len(lines) >= 2:
                    # A detached HEAD has no branch.
                    branch = lines[0].strip() if lines[0].strip() not in ("", "HEAD") else None
                    top = lines[1].strip().rstrip("/")
                    repo = os.path.basename(top) or None
                if len(lines) >= 4 and repo:
                    # Relative to folder when git prints them relative.
                    common, own = (os.path.realpath(os.path.join(folder, line.strip())) for line in lines[2:4])
                    linked = common != own
                    name = os.path.basename(common)
                    if name == ".git":
                        # Every worktree names the repository after its main working tree.
                        repo = os.path.basename(os.path.dirname(common)) or repo
                    elif name:
                        # The git folder is elsewhere (git init --separate-git-dir, a bare repository): no folder
                        # records the main working tree, so every worktree takes the git folder's name.
                        repo = (name[:-4] if name.endswith(".git") and len(name) > 4 else name) or repo
            self._branches[folder] = (branch, repo, linked)
        return self._branches[folder]

    def first_cwd(self, path):
        """The first absolute cwd a Claude Code transcript records, read from its first 64 KiB only, or None."""
        if not isinstance(path, str) or not path.endswith(".jsonl"):
            return None
        if path not in self._starts:
            found = None
            try:
                with open(path, "rb") as file:
                    head = file.read(_MAX_HEAD)
            except OSError:
                head = b""
            # Complete rows only: the last one may be cut by the limit or still being written.
            for line in head.split(b"\n")[:-1]:
                if b'"cwd"' not in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                cwd = row.get("cwd") if isinstance(row, dict) else None
                if isinstance(cwd, str) and os.path.isabs(cwd):
                    found = cwd
                    break
            self._starts[path] = found
        return self._starts[path]

    # Claude desktop app

    def claude_desktop(self, session):
        """The desktop app's record {"id": "local_<uuid>", "cwd"} of a Claude Code session, or None.

        The app's record names the Claude Code session it runs as cliSessionId; a session the app resumed under a
        new ID lists the earlier ones in priorCliSessionIds. Archived records and ambiguous matches count as none."""
        if not isinstance(session, str) or not _UUID.fullmatch(session):
            return None
        if self._claude is None:
            self._claude = self._claude_records()
        needle = session.lower().encode()
        current, prior = [], []
        for stem, data in self._claude:
            if needle not in data.lower():
                continue
            try:
                record = json.loads(data)
            except ValueError:
                continue
            if not isinstance(record, dict) or record.get("sessionId") != stem or record.get("isArchived") is True:
                continue
            found = {"id": stem, "cwd": record.get("cwd") if isinstance(record.get("cwd"), str) else None}
            if str(record.get("cliSessionId", "")).lower() == session.lower():
                current.append(found)
            elif session.lower() in (str(item).lower() for item in record.get("priorCliSessionIds") or []
                                     if isinstance(record.get("priorCliSessionIds"), list)):
                prior.append(found)
        matches = current or prior
        return matches[0] if len(matches) == 1 else None

    def _claude_records(self):
        """(stem, bytes) of every <root>/<organization>/<account>/local_<uuid>.json; links are not followed."""
        root = self._home() / "Library" / "Application Support" / "Claude" / "claude-code-sessions"
        found = []

        def folders(path):
            try:
                return [entry for entry in os.scandir(path) if entry.is_dir(follow_symlinks=False)]
            except OSError:
                return []

        for organization in folders(root):
            for account in folders(organization.path):
                try:
                    entries = list(os.scandir(account.path))
                except OSError:
                    continue
                for entry in entries:
                    stem, suffix = os.path.splitext(entry.name)
                    if suffix != ".json" or not stem.startswith("local_") or not _UUID.fullmatch(stem[6:]):
                        continue
                    try:
                        if not entry.is_file(follow_symlinks=False) or entry.stat().st_size > _MAX_RECORD:
                            continue
                        with open(entry.path, "rb") as file:
                            found.append((stem, file.read(_MAX_RECORD + 1)))
                    except OSError:
                        continue
        return found

    # Installed apps

    def app(self, bundle):
        """Display name of an installed app with this bundle identifier, or None."""
        if bundle not in self._apps:
            self._apps[bundle] = None
            if self.platform == "darwin":
                for folder in _APP_FOLDERS:
                    try:
                        entries = sorted(os.scandir(os.path.expanduser(folder)), key=lambda entry: entry.name)
                    except OSError:
                        continue
                    for entry in entries:
                        if not entry.name.endswith(".app"):
                            continue
                        try:
                            with open(os.path.join(entry.path, "Contents", "Info.plist"), "rb") as file:
                                info = plistlib.load(file)
                        except (OSError, ValueError, plistlib.InvalidFileException):
                            continue
                        if info.get("CFBundleIdentifier") == bundle:
                            self._apps[bundle] = (info.get("CFBundleDisplayName") or info.get("CFBundleName")
                                                  or entry.name[:-4])
                            break
                    if self._apps[bundle]:
                        break
        return self._apps[bundle]

    # Plans

    def plan(self, harness, native_id, metadata=None, located=(), mailbox=False, owned=False):
        """How to bring a session in front of the person: {kind, app, url, reason}. Acts on nothing.

        metadata is what the registry read of the session's transcript (path, cwd); located lists (host name,
        where) of the front-ends that show it now; owned says session-dns runs its turns headlessly."""
        if mailbox:
            return _none("An application mailbox: not a session, nothing to open.")
        for name, where in located:
            if name == "herdr" and where.get("pane_id"):
                return {"kind": "herdr", "app": "Herdr", "url": None, "reason": None}
        if harness == "claude":
            record = self.claude_desktop(native_id)
            if record:
                app = self.app(CLAUDE_BUNDLE)
                if app:
                    return {"kind": "url", "app": app, "url": f"claude://claude.ai/epitaxy/{record['id']}",
                            "reason": None}
                return _none("The Claude desktop app holds this session but is not installed here.")
        elif harness == "codex":
            source, originator, _ = self.codex_meta((metadata or {}).get("path"))
            if source in _CODEX_APP_SOURCES and _UUID.fullmatch(native_id or ""):
                # Installed under any name; the plan names it Codex.
                if self.app(CODEX_BUNDLE):
                    return {"kind": "url", "app": CODEX_APP, "url": f"codex://threads/{native_id}", "reason": None}
                return _none("Codex Desktop is not installed here.")
            if source is not None:
                return self._elsewhere(located, f"The thread ran as Codex {source} ({originator or 'unknown client'}), "
                                                "not in Codex Desktop; no link to it is verified.")
            return self._elsewhere(located, "The thread's rollout could not be read, so its client is not known.")
        if harness in _NO_LINK:
            return self._elsewhere(located, _NO_LINK[harness])
        if owned:
            return self._elsewhere(located, "session-dns runs this session's turns headlessly; no window shows it.")
        return self._elsewhere(located, f"No front-end that session-dns can bring forward shows this {harness} "
                                        "session (a CLI in a terminal, or closed).")

    @staticmethod
    def _elsewhere(located, reason):
        for name, where in located:
            place = where.get("terminal") or where.get("terminal_handle") or where.get("pane_id")
            if name != "herdr":
                return {"kind": "terminal", "app": name.capitalize(), "url": None,
                        "reason": f"Shown in {name} {place or ''}".rstrip() + "; session-dns cannot focus it."}
        return _none(reason)

    def codex_meta(self, path):
        """codex_start of a rollout, read once per run."""
        if path not in self._codex:
            self._codex[path] = self.codex_start(path)
        return self._codex[path]

    @staticmethod
    def codex_origin(path):
        """(source, originator) from the first line (session_meta) of a Codex rollout, or (None, None)."""
        return Opening.codex_start(path)[:2]

    @staticmethod
    def codex_start(path):
        """(source, originator, cwd) from the first line (session_meta) of a Codex rollout, each None if unknown.

        cwd is the folder the thread started in; later turns may record another."""
        if not isinstance(path, str) or not path.endswith(".jsonl"):
            return None, None, None
        try:
            with open(path, "rb") as file:
                line = file.readline(_MAX_META_LINE)
            meta = json.loads(line)
        except (OSError, ValueError):
            return None, None, None
        payload = meta.get("payload") if isinstance(meta, dict) and meta.get("type") == "session_meta" else None
        if not isinstance(payload, dict):
            return None, None, None
        source, originator, cwd = payload.get("source"), payload.get("originator"), payload.get("cwd")
        return (source if isinstance(source, str) else ("subagent" if source else None),
                originator if isinstance(originator, str) else None,
                cwd if isinstance(cwd, str) and os.path.isabs(cwd) else None)

    # Acting

    def action(self, plan, where=None):
        """The command that carries out plan, as argv, or raise when there is none."""
        if plan["kind"] == "url":
            if self.platform != "darwin":
                raise Error("open_unsupported", f"Opening links is supported on macOS only. Open {plan['url']} "
                            "in the app yourself.", url=plan["url"])
            bundle = CLAUDE_BUNDLE if plan["url"].startswith("claude:") else CODEX_BUNDLE
            # By bundle identifier: another installed app may also claim the scheme.
            return ["open", "-b", bundle, plan["url"]]
        if plan["kind"] == "herdr" and where and where.get("pane_id"):
            session = ["--session", where["session"]] if where.get("session") else []
            return ["herdr", *session, "agent", "focus", where["pane_id"]]
        raise Error("open_unsupported", plan.get("reason") or "Nothing can bring this session forward.",
                    kind=plan["kind"], app=plan.get("app"))

    def perform(self, argv, herdr=None):
        """Run the action. herdr is the Herdr host, whose own executable and session focus the pane."""
        if argv[0] == "herdr":
            if herdr is None:
                raise Error("open_failed", "Herdr is not enabled here.")
            status, error = herdr.focus(argv[1:])
        else:
            status, error = self.opener(argv, OPEN_TIMEOUT)
        if status != 0:
            raise Error("open_failed", f"{argv[0]} did not succeed ({'timed out' if status is None else status})"
                        + (f": {error}" if error else "."), argv=argv)


def describe(service, member, metadata, located, opening):
    """project and open of one registry member, for tree --live and open."""
    adapter = service.adapters.get(member["harness"])
    mailbox = getattr(adapter, "mailbox", False) is True
    if mailbox:
        return None, opening.plan(member["harness"], member["native_id"], mailbox=True)
    metadata = metadata or {}
    if member["harness"] != "claude" and "path" not in metadata:
        # A metadata cache entry written before these fields existed, or none at all.
        try:
            info = service.view.info(f"{member['harness']}:{member['native_id']}", scope=service._reader())
            metadata = {**metadata, "cwd": info.get("cwd"), "path": info.get("path")}
        except Exception:  # noqa: BLE001 - a session-view failure leaves the folder unknown.
            pass
    record = None
    reader = getattr(adapter, "_record", None)
    if callable(reader):
        try:
            record = reader(member["native_id"])
        except Exception:  # noqa: BLE001 - a missing or unreadable spawn record says nothing.
            record = None
    desktop = opening.claude_desktop(member["native_id"]) if member["harness"] == "claude" else None
    spawned = record.get("cwd") if isinstance(record, dict) else None
    cwd = metadata.get("cwd") or (desktop or {}).get("cwd") or spawned
    # Where the session started (see the module notes); project() falls back to cwd.
    home = spawned
    if not home and member["harness"] == "claude":
        home = (desktop or {}).get("cwd") or opening.first_cwd(metadata.get("path"))
    elif not home and member["harness"] == "codex":
        home = opening.codex_meta(metadata.get("path"))[2]
    plan = opening.plan(member["harness"], member["native_id"], metadata, located, owned=isinstance(record, dict))
    return opening.project(cwd or home, home), plan


def open_member(service, ref, print_only=False):
    """session-dns open: bring the session at ref in front of the person, or with print_only say how."""
    with service.store.snapshot():
        member = service._resolve(ref)
    if member.get("host") not in (None, service.config.host):
        raise Error("open_unsupported", "The session is on another machine.")
    native = Native(member["harness"], member["native_id"])
    opening = service.opening()
    try:
        metadata = service._metadata(member, service._reader()) if member.get("id") is not None else {}
    except (Error, OSError, ValueError):
        metadata = {}
    located, herdr = [], None
    for host in service._hosts_for(native):
        if host.name == "herdr":
            herdr = host
        try:
            where = host.locate(native, recorded=service._recorded(native, host.name))
        except Exception:  # noqa: BLE001 - a host is best effort.
            where = None
        if where:
            located.append((host.name, where))
    project, plan = describe(service, member, metadata, located, opening)
    where = next((where for name, where in located if name == "herdr"), None) if plan["kind"] == "herdr" else None
    result = {"ref": f"{member['group_name']}/{member['alias']}" if member.get("group_name") else str(native),
              "native": str(native), "project": project, "open": plan, "argv": None, "performed": False}
    if plan["kind"] in ("url", "herdr"):
        result["argv"] = opening.action(plan, where)
    if print_only:
        return result
    argv = result["argv"] or opening.action(plan, where)
    opening.perform(argv, herdr=herdr)
    result["performed"] = True
    return result
